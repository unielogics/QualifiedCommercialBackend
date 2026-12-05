"""Real-ORM isolation and explicit preparer/client authority, without delivery."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import get_db
from app.deps import get_current_user
from app.enums import ContractSubjectType, ContractType, Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.broker import Broker
from app.models.bucket import Bucket, BucketFile, BucketUploadLink
from app.models.client import Client
from app.models.contract_agreement import ContractAgreement
from app.models.dealer_intake_login import DealerIntakeLoginChallenge
from app.models.file_event import FileEvent
from app.models.partner_client_authority import PartnerClientAuthority
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.user import User
from app.routers import application_profiles as profile_routes
from app.routers import brokers, buckets
from app.routers import dealer_ai_intake as intake_routes
from app.routers import file_requests as request_routes
from app.routers import financial_workspace as workspace_routes
from app.routers import operating_plan as operating_routes
from app.routers import partner_client_authority as routes
from app.schemas.partner_client_authority import AuthorityClientDecision, AuthorityEvidenceWrite
from app.services import application_profiles, partner_room
from app.services import partner_client_authority as authority
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_opening_performance import (
    response_context as response_context_fixture,  # noqa: F401
)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "partner_client_security")


@pytest.fixture
async def scenario(template, tmp_path, monkeypatch):
    async with sqlite_session(template, tmp_path) as db:
        company = ReferralPartnerCompany(name="Example CPA firm")
        other_company = ReferralPartnerCompany(name="Other CPA firm")
        db.add_all([company, other_company])
        await db.flush()
        partner = User(email="preparer@example.com", name="Preparer", role=Role.DEALER_PARTNER,
            referral_partner_company_id=company.id, referral_partner_company_admin=True)
        other = User(email="other@example.com", name="Other Preparer", role=Role.DEALER_PARTNER,
            referral_partner_company_id=other_company.id, referral_partner_company_admin=True)
        client = Client(name="Client", email="client@example.com", lead_intake={"private": "unchanged"})
        bucket = Bucket(name="Client file")
        db.add_all([partner, other, client, bucket])
        await db.flush()
        for person in (partner, other):
            for kind, subject, identity in (
                (ContractType.PLATFORM_ACCESS, ContractSubjectType.USER, person.id),
                (ContractType.REFERRAL_PROTECTION, ContractSubjectType.COMPANY, person.referral_partner_company_id),
            ):
                db.add(ContractAgreement(contract_type=kind, contract_number=uuid4().hex,
                    subject_type=subject, subject_id=identity, document_version="synthetic-v1",
                    document_hash="a" * 64, typed_name=person.name, esign_consent=True, signed_at=datetime.now(UTC)))
        await db.flush()
        intake = PublicUnderwritingIntake(bucket_id=bucket.id, client_id=client.id, token_hash=uuid4().hex,
            full_name="Client", email=client.email, broker_id=partner.id, referral_partner_company_id=company.id)
        db.add(intake)
        await db.flush()
        profile = ApplicationProfile(primary_bucket_id=bucket.id, client_id=client.id, intake_id=intake.id)
        db.add(profile)
        await db.flush()
        yield SimpleNamespace(db=db, partner=partner, other=other, client=client, bucket=bucket,
            intake=intake, profile=profile, company=company)


def evidence(**changes):
    return AuthorityEvidenceWrite(idempotency_key=uuid4(), scopes=["view_financial_documents", "prepare_financial_forms", "submit_to_qc"],
        purpose="Prepare financing financials", recipient="Qualified Commercial underwriting",
        source_reference="Signed client authorization retained in firm engagement records", authority_attested=True, **changes)


async def test_existing_client_email_is_not_authority_to_reuse_other_partners_relationship(scenario):
    s = scenario
    # No owned intake points at this different Client, despite matching email.
    foreign = Client(name="Other relationship", email="shared@example.com", lead_intake={"private": "retain"})
    s.db.add(foreign)
    await s.db.flush()
    rows = (await s.db.execute(intake_routes._client_candidate_query(foreign.email, s.partner))).scalars().all()
    assert rows == []
    own = (await s.db.execute(intake_routes._client_candidate_query(s.client.email, s.partner))).scalars().all()
    assert [row.id for row in own] == [s.client.id]
    assert foreign.lead_intake == {"private": "retain"}


async def test_cross_client_audit_payloads_and_desk_notes_never_enter_external_file_history(scenario):
    s = scenario
    # Legacy BROKER's broad assigned-book access still must not expose the
    # relationship Activity log through an owned intake with a reused Client.
    s.partner.role = Role.BROKER
    s.db.add_all([
        Activity(client_id=s.client.id, kind="private.history", summary="OTHER FILE SECRET", payload={"account": "private"}),
        FileEvent(profile_id=s.profile.id, kind="document.received", visibility="team", title="Own file received a document"),
        FileEvent(profile_id=s.profile.id, kind="internal.note", visibility="desk", title="DESK SECRET"),
    ])
    await s.db.flush()
    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    statements = []
    event.listen(s.db.bind.sync_engine, "before_cursor_execute", lambda *_args: statements.append(_args[2]))
    result = await profile_routes.get_application_audit(s.profile.id, s.partner, s.db)
    assert [item.summary for item in result] == ["Own file received a document"]
    assert result[0].metadata == {"target_type": None, "target_id": None}
    assert not any("from activities" in sql.lower() for sql in statements)


async def test_legacy_broker_directory_cannot_read_other_brokers_totals(scenario):
    s = scenario
    a = Broker(user_id=s.partner.id, display_name="Own", funded_total=10, balance_points=1)
    b = Broker(user_id=s.other.id, display_name="Other", funded_total=900000, balance_points=999)
    s.db.add_all([a, b])
    await s.db.flush()
    result = await brokers.list_brokers(s.db, SimpleNamespace(role=Role.BROKER, id=s.partner.id))
    assert [item.user_id for item in result] == [s.partner.id]
    assert len(await brokers.list_brokers(s.db, SimpleNamespace(role=Role.LOAN_EXEC))) == 2


async def test_authority_record_is_not_client_ack_and_read_does_not_mutate(scenario):
    s = scenario
    payload = evidence()
    state = await authority.record_evidence(s.db, s.profile, payload, s.partner)
    assert state["current"]["source"] == "partner_recorded"
    assert state["current"]["grantee"] == {"name": "Preparer", "company_name": "Example CPA firm"}
    assert state["client_acknowledged"] is False
    await authority.require_scope(s.db, s.profile, s.partner, "prepare_financial_forms")
    await s.db.flush()
    before = len((await s.db.scalars(select(PartnerClientAuthority))).all())
    await authority.state(s.db, s.profile, s.partner)
    assert not s.db.new and not s.db.dirty and not s.db.deleted
    assert len((await s.db.scalars(select(PartnerClientAuthority))).all()) == before
    replay = await authority.record_evidence(s.db, s.profile, payload, s.partner)
    assert replay["current"]["id"] == state["current"]["id"]
    with pytest.raises(HTTPException) as exc:
        await authority.record_evidence(s.db, s.profile, payload.model_copy(update={"purpose": "Different purpose"}), s.partner)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("invalid", ["expired", "identity", "revoked", "scope", "evidence_deleted"])
async def test_scope_checks_reject_stale_or_ungranted_authority(scenario, invalid):
    s = scenario
    state = await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    row = await s.db.get(PartnerClientAuthority, UUID(state["current"]["id"]))
    if invalid == "expired":
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif invalid == "identity":
        s.intake.email = "new-client@example.com"
    elif invalid == "revoked":
        await authority.revoke(s.db, s.profile, row.id, "Client revoked", actor=s.partner)
    elif invalid == "evidence_deleted":
        file = BucketFile(bucket_id=s.bucket.id, file_name="Authorization.pdf", content_type="application/pdf", size_bytes=10,
            s3_key="example/authorization.pdf", content_hash="a" * 64, status="uploaded", deleted_at=datetime.now(UTC))
        s.db.add(file)
        await s.db.flush()
        row.evidence_file_id, row.evidence_content_hash = file.id, file.content_hash
    await s.db.flush()
    with pytest.raises(HTTPException) as exc:
        await authority.require_scope(s.db, s.profile, s.partner, "upload_financial_documents" if invalid == "scope" else "view_financial_documents")
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "partner_client_authority_required"


async def test_client_acknowledgement_and_revoke_remove_all_related_grants(scenario):
    s = scenario
    state = await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "Synthetic test"})
    payload = AuthorityClientDecision(passcode="246810", authority_id=state["current"]["id"], idempotency_key=uuid4(), acknowledged=True, name="Client Owner")
    confirmed = await authority.client_decision(s.db, s.profile, payload, request)
    assert confirmed["current"]["source"] == "client_room_acknowledged"
    assert confirmed["client_acknowledged"] is True
    assert "source_reference" not in confirmed["current"]
    assert "recorded_by_user_id" not in confirmed["current"]
    assert (await authority.client_decision(s.db, s.profile, payload, request))["current"]["id"] == confirmed["current"]["id"]
    revoked = await authority.client_decision(s.db, s.profile, payload.model_copy(update={
        "authority_id": UUID(confirmed["current"]["id"]), "idempotency_key": uuid4(), "acknowledged": False,
    }), request)
    assert revoked["active_scopes"] == [] and not revoked["client_acknowledged"]
    assert all(item["status"] == "revoked" for item in revoked["history"])


async def test_authority_and_evidence_cannot_cross_profiles_or_firms(scenario):
    s = scenario
    with pytest.raises(HTTPException) as exc:
        await application_profiles.load_profile(s.db, s.profile.id, s.other, partner_scope=None)
    assert exc.value.status_code == 404
    foreign = BucketFile(bucket_id=uuid4(), file_name="Other authorization.pdf", content_type="application/pdf",
        size_bytes=1, s3_key="other/file.pdf", status="uploaded")
    s.db.add(foreign)
    await s.db.flush()
    with pytest.raises(HTTPException) as exc:
        await authority.record_evidence(s.db, s.profile, evidence(evidence_file_id=foreign.id), s.partner)
    assert exc.value.status_code == 404


async def test_real_preparer_identity_survives_managed_legacy_filing(scenario, monkeypatch):
    s = scenario
    file = SimpleNamespace(id=uuid4())
    from app.services import financial_workspace_legacy

    monkeypatch.setattr(application_profiles, "provision_profile_for_intake", AsyncMock(return_value=s.profile))
    monkeypatch.setattr(financial_workspace_legacy, "managed_snapshot", AsyncMock(return_value={"family_id": str(uuid4())}))
    save = AsyncMock(return_value={"saved_version": {"pdf_file_id": str(file.id)}})
    monkeypatch.setattr(financial_workspace_legacy, "stage_legacy_body", save)
    monkeypatch.setattr(s.db, "get", AsyncMock(return_value=file))
    await intake_routes._submit_managed_intake_financial(s.db, s.intake, "debt_schedule", {},
        actor_name=s.partner.name, actor_email=s.partner.email, actor=s.partner)
    assert save.await_args.kwargs["actor"] is s.partner
    assert save.await_args.kwargs["public"] is False
    assert save.await_args.kwargs["submit"] is True


async def test_room_reissue_revokes_prior_credentials_and_never_sends_or_reveals_old_pin(scenario, monkeypatch):
    s = scenario
    from app.dealer_os.services import client_room, consent_delivery

    old = BucketUploadLink(bucket_id=s.bucket.id, token=uuid4().hex, recipient_name="Client", status="active",
        expires_at=datetime.now(UTC) - timedelta(days=1))
    challenge = DealerIntakeLoginChallenge(intake_id=s.intake.id, email_hash="hash", code_hash="hash",
        expires_at=datetime.now(UTC) + timedelta(days=1), session_hash="session", session_expires_at=datetime.now(UTC) + timedelta(days=1))
    s.db.add_all([old, challenge])
    await s.db.flush()
    previous_hash = s.intake.token_hash
    sender = AsyncMock()
    monkeypatch.setattr(consent_delivery, "deliver_link_checked", sender)
    monkeypatch.setattr(client_room, "_store_passcode", lambda link, code: setattr(link, "passcode_hash", "new-hash"))
    monkeypatch.setattr(client_room, "_generate_passcode", lambda: "246810")
    key = uuid4()
    result = await partner_room.reissue(s.db, s.profile, actor=s.partner, idempotency_key=key)
    assert result["room_code"] == "246810" and result["replayed"] is False
    await s.db.refresh(old)
    await s.db.refresh(challenge)
    assert old.status == "revoked" and challenge.revoked_at is not None
    assert s.intake.token_hash != previous_hash
    repeat = await partner_room.reissue(s.db, s.profile, actor=s.partner, idempotency_key=key)
    assert repeat["room_url"] == result["room_url"] and repeat["room_code"] is None
    sender.assert_not_awaited()


async def test_authority_routes_require_file_acl_and_do_not_accept_spoofed_client_ack(scenario):
    s = scenario
    app = FastAPI()
    app.include_router(routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.other
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/application-profiles/{s.profile.id}/partner-authority")
        assert response.status_code == 404
        app.dependency_overrides[get_current_user] = lambda: s.partner
        response = await client.get(f"/application-profiles/{s.profile.id}/partner-authority")
        assert response.status_code == 200 and response.json()["active_scopes"] == []
        body = evidence().model_dump(mode="json")
        body["source"] = "client_room_acknowledged"
        response = await client.post(f"/application-profiles/{s.profile.id}/partner-authority", json=body)
        assert response.status_code == 422
    assert not s.db.new and not s.db.dirty


def test_blank_purpose_and_unproved_authority_are_rejected():
    with pytest.raises(ValidationError):
        evidence().model_validate({**evidence().model_dump(), "purpose": "   "})
    with pytest.raises(ValidationError):
        evidence().model_validate({**evidence().model_dump(), "source_reference": "", "evidence_file_id": None})


async def test_canonical_cockpit_cannot_bypass_authority_on_old_profile_route(scenario, monkeypatch):
    s = scenario
    loader = AsyncMock(return_value={"profile_id": s.profile.id, "generated_at": datetime.now(UTC)})
    monkeypatch.setattr(profile_routes.financial_cockpit, "load_cockpit", loader)
    with pytest.raises(HTTPException) as exc:
        await profile_routes.get_financial_cockpit(s.profile.id, s.partner, s.db)
    assert exc.value.status_code == 403
    loader.assert_not_awaited()
    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    assert (await profile_routes.get_financial_cockpit(s.profile.id, s.partner, s.db)).profile_id == s.profile.id


@pytest.mark.parametrize("kind", ["p_and_l", "balance_sheet"])
async def test_thin_preparer_can_save_canonical_form_draft_but_cannot_approve(scenario, kind):
    s = scenario
    from app.models.financial_form_version import FinancialFormDraft
    from app.services import financial_workspace

    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    app = FastAPI()
    app.include_router(workspace_routes.router)
    app.include_router(operating_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.put(f"/application-profiles/{s.profile.id}/financial-workspace/draft",
            json={"kind": kind, "expected_revision": 0, "body": financial_workspace.empty_body(kind)})
        assert result.status_code == 200, result.text
        assert result.json()["kind"] == kind and result.json()["draft"]["revision"] == 1
        rejected = await client.post(f"/application-profiles/{s.profile.id}/operating-plan/review", json={
            "family_id": result.json()["family_id"], "expected_revision": 1, "action_ids": [str(uuid4())],
            "decision": "approved", "reason": "Partner cannot approve", "context_stamp": "a" * 64,
            "idempotency_key": "review-denied-123",
        })
        assert rejected.status_code == 403
    assert len((await s.db.scalars(select(FinancialFormDraft))).all()) == 1


async def test_thin_preparer_operating_plan_draft_route_and_view_only_denial(scenario, monkeypatch):
    s = scenario
    from app.models.financial_form_version import FinancialFormDraft
    from app.schemas import earnings_plan_v2
    from app.services import earnings_plan_service

    # Response evaluation is independent of this route's real persisted draft;
    # the pure financial math has its own source/approval regression suite.
    reader = AsyncMock(return_value={"saved": True})
    monkeypatch.setattr(earnings_plan_service, "workspace", reader)
    await authority.record_evidence(s.db, s.profile, evidence().model_copy(update={"scopes": ["view_financial_documents"]}), s.partner)
    app = FastAPI()
    app.include_router(operating_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"body": earnings_plan_v2.empty_body(), "expected_revision": None}
        blocked = await client.put(f"/application-profiles/{s.profile.id}/operating-plan/v2/draft", json=body)
        assert blocked.status_code == 403
        assert not (await s.db.scalars(select(FinancialFormDraft))).all()
        await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
        response = await client.put(f"/application-profiles/{s.profile.id}/operating-plan/v2/draft", json=body)
        assert response.status_code == 200, response.text
        assert response.json() == {"saved": True}
    assert len((await s.db.scalars(select(FinancialFormDraft))).all()) == 1
    assert reader.await_args.kwargs["actor"] is s.partner


async def test_firm_admin_preview_is_exact_file_and_excludes_internal_generated_output(scenario, monkeypatch):
    s = scenario
    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    visible = BucketFile(bucket_id=s.bucket.id, file_name="Client statement.pdf", content_type="application/pdf",
        size_bytes=10, s3_key="client/statement.pdf", status="uploaded", content_hash="a" * 64)
    internal = BucketFile(bucket_id=s.bucket.id, file_name="Internal summary.pdf", content_type="application/pdf",
        size_bytes=10, s3_key="client/internal.pdf", status="uploaded", source_kind="generated",
        source_detail="package_readiness:executive_summary:v1")
    foreign = BucketFile(bucket_id=uuid4(), file_name="Other client.pdf", content_type="application/pdf",
        size_bytes=10, s3_key="other/statement.pdf", status="uploaded")
    s.db.add_all([visible, internal, foreign])
    await s.db.flush()
    signer = Mock(return_value="https://signed.example/exact-file")
    monkeypatch.setattr(buckets, "_download_url", signer)
    monkeypatch.setattr(application_profiles, "log_profile_action", AsyncMock())
    result = await profile_routes.get_application_evidence_file_url(s.profile.id, visible.id, s.partner, s.db)
    assert result["file"]["id"] == visible.id
    assert signer.call_args.args == (visible.s3_key,)
    for denied in (internal, foreign):
        with pytest.raises(HTTPException) as exc:
            await profile_routes.get_application_evidence_file_url(s.profile.id, denied.id, s.partner, s.db)
        assert exc.value.status_code == 404
    signer.assert_called_once()


@pytest.mark.parametrize("granted", [False, True])
async def test_broker_detail_shell_and_internal_output_metadata_are_safely_separated(request, monkeypatch, granted):
    db, intake, profile, _, _, cockpit, _ = request.getfixturevalue("response_context_fixture")
    user = SimpleNamespace(id=uuid4(), role=Role.DEALER_PARTNER)
    normal = SimpleNamespace(id=uuid4(), created_at=datetime.now(UTC), source_kind="client_room", source_detail="")
    internal = SimpleNamespace(id=uuid4(), created_at=datetime.now(UTC), source_kind="generated", source_detail="package_readiness:executive_summary:v1")
    monkeypatch.setattr(intake_routes, "_active_files", lambda _: [normal, internal])
    monkeypatch.setattr(authority, "state", AsyncMock(return_value={"active_scopes": ["view_financial_documents"] if granted else []}))
    monkeypatch.setattr(authority, "require_scope", AsyncMock(return_value=None) if granted else AsyncMock(side_effect=HTTPException(403, "No authority")))
    monkeypatch.setattr(intake_routes, "DealerIntakeResponse", lambda **values: SimpleNamespace(**values))
    files = AsyncMock(side_effect=lambda _db, _bucket_id, rows: list(rows))
    monkeypatch.setattr(intake_routes, "_request_uploaded_file_reads", files)
    response = await intake_routes._response(db, intake, token=None, messages=[], include_management=False, admin_thread=True, thread_user=user)
    assert response.application_profile_id == profile.id
    assert response.financial_access_available is granted
    assert [file.id for file in response.files] == ([normal.id] if granted else [])
    assert not response.artifacts
    if not granted:
        cockpit.assert_not_awaited()
        assert response.intake.result_snapshot is None and response.ai_summary is None
        assert response.messages == response.notes == []


async def test_ungranted_basic_profile_is_an_allowlist_without_internal_or_financial_state(scenario, monkeypatch):
    s = scenario
    s.profile.underwriting_current_dscr = 2
    s.profile.underwriting_notes = "QC private note"
    s.profile.classification_state = {"private": "bank identity"}
    s.profile.classification_provenance = {"payload": "private staff evidence"}
    s.profile.underwriting_updated_by_user_id = s.other.id
    s.profile.estimated_close_date = datetime.now(UTC).date()
    s.profile.program_selection_locked_by_user_id = s.other.id
    await s.db.flush()
    expensive = AsyncMock(side_effect=AssertionError("The ungranted shell must not load financial projections"))
    monkeypatch.setattr(application_profiles, "profile_read_current", expensive)
    result = await profile_routes.get_application_profile(s.profile.id, s.partner, s.db)
    assert result.id == s.profile.id and result.intake_id == s.intake.id
    for field in ("underwriting_notes", "underwriting_current_dscr", "classification_state", "classification_provenance",
                  "closing_milestone", "estimated_close_date", "underwriting_updated_by_user_id",
                  "program_selection_locked_by_user_id", "projected_fee_economics"):
        assert getattr(result, field) is None
    assert "private" not in result.model_dump_json()
    expensive.assert_not_awaited()


async def test_secure_room_pin_is_required_for_client_authority_acknowledgement(scenario):
    s = scenario
    from app.dealer_os.services import client_room

    state = await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    link = BucketUploadLink(bucket_id=s.bucket.id, token=uuid4().hex, recipient_name="Client",
        status="active", passcode_hash=client_room._hash_passcode("246810"))
    s.db.add(link)
    await s.db.flush()
    app = FastAPI()
    app.include_router(routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"passcode": "135790", "authority_id": state["current"]["id"],
                "idempotency_key": str(uuid4()), "acknowledged": True, "name": "Client Owner"}
        denied = await client.post(f"/application-rooms/{link.token}/partner-authority", json=body)
        assert denied.status_code == 403
        assert len((await s.db.scalars(select(PartnerClientAuthority))).all()) == 1
        body["passcode"] = "246810"
        confirmed = await client.post(f"/application-rooms/{link.token}/partner-authority", json=body)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["client_acknowledged"] is True
        assert confirmed.json()["current"]["acknowledged_name"] == "Client Owner"
        body.update(acknowledged=False, authority_id=confirmed.json()["current"]["id"], idempotency_key=str(uuid4()))
        revoked = await client.post(f"/application-rooms/{link.token}/partner-authority", json=body)
        assert revoked.status_code == 200 and revoked.json()["active_scopes"] == []
    rows = (await s.db.scalars(select(PartnerClientAuthority))).all()
    revoked_ack = next(row for row in rows if row.source == "client_room_acknowledged")
    assert revoked_ack.revocation_evidence["source"] == "client_secure_room"
    assert revoked_ack.revocation_evidence["name"] == "Client Owner"


async def test_partner_form_request_route_is_scoped_and_other_document_kinds_stay_restricted(scenario, monkeypatch):
    s = scenario
    from app.services import file_requests

    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    create = AsyncMock(return_value=[])
    monkeypatch.setattr(file_requests, "create_batch", create)
    monkeypatch.setattr(file_requests, "list_batches", AsyncMock(return_value={"requests": []}))
    monkeypatch.setattr(request_routes, "_require_training_live_action", AsyncMock())
    delivery = AsyncMock()
    monkeypatch.setattr(file_requests, "deliver_batch", delivery)
    app = FastAPI()
    app.include_router(request_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    path = f"/application-profiles/{s.profile.id}/file-requests"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"request_id": str(uuid4()), "notify": False,
                "items": [{"document_type": "profit_and_loss", "collection_mode": "form", "name": "Profit and loss"}]}
        assert (await client.post(path, json=body)).status_code == 200
        assert create.await_args.kwargs["user"] is s.partner
        create.reset_mock()
        body["request_id"] = str(uuid4())
        body["items"][0]["collection_mode"] = "document"
        assert (await client.post(path, json=body)).status_code == 422
        create.assert_not_awaited()
    delivery.assert_not_awaited()


def test_new_partner_authority_and_workspace_routes_are_mounted_without_losing_legacy_aliases():
    from app.main import api_prefix, app
    from app.routers import foreclosure_rescue, partner_workspace

    mounted = {(method, route.path, route.endpoint) for route in app.routes
               for method in getattr(route, "methods", []) if hasattr(route, "endpoint")}
    for router in (routes.router, partner_workspace.router, foreclosure_rescue.professional_public_router,
                   foreclosure_rescue.professional_operator_router, foreclosure_rescue.public_router,
                   foreclosure_rescue.operator_router):
        for route in router.routes:
            for method in route.methods:
                assert (method, api_prefix + route.path, route.endpoint) in mounted


async def test_existing_desk_assignment_preserves_firm_origin_in_real_orm(scenario, monkeypatch):
    s = scenario
    from app.models.partner_workspace import PartnerFileLink
    from app.routers.dealer_ai_intake_routes import admin

    colleague = User(email="colleague@example.com", name="Colleague", role=Role.DEALER_PARTNER,
        referral_partner_company_id=s.company.id)
    staff = User(email="desk@example.com", name="Desk", role=Role.SUPER_ADMIN)
    s.db.add_all([colleague, staff])
    await s.db.flush()
    original_id = s.partner.id
    monkeypatch.setattr(intake_routes, "_load_admin_dealer_lead", AsyncMock(return_value=s.intake))
    monkeypatch.setattr(intake_routes, "_response", AsyncMock(return_value="saved"))
    monkeypatch.setattr(application_profiles, "find_profile", AsyncMock(return_value=None))
    result = await admin.assign_lead_partner(s.intake.id, intake_routes.AssignPartnerRequest(broker_user_id=colleague.id),
        SimpleNamespace(headers={}, client=None), staff, s.db)
    assert result == "saved"
    link = await s.db.get(PartnerFileLink, s.intake.id)
    assert link.assigned_user_id == colleague.id and s.intake.broker_id == colleague.id
    assert link.origin_user_id == original_id and link.origin_company_id == s.company.id


async def test_legacy_originator_detachment_does_not_require_a_new_firm(scenario, monkeypatch):
    s = scenario
    from app.models.partner_workspace import PartnerFileLink
    from app.routers.dealer_ai_intake_routes import admin

    s.partner.role = Role.BROKER
    s.partner.referral_partner_company_id = None
    s.intake.referral_partner_company_id = None
    await s.db.flush()
    staff = User(email="desk@example.com", name="Desk", role=Role.SUPER_ADMIN)
    s.db.add(staff)
    await s.db.flush()
    monkeypatch.setattr(intake_routes, "_load_admin_dealer_lead", AsyncMock(return_value=s.intake))
    monkeypatch.setattr(intake_routes, "_response", AsyncMock(return_value="saved"))
    monkeypatch.setattr(application_profiles, "find_profile", AsyncMock(return_value=None))
    await admin.assign_lead_partner(s.intake.id, intake_routes.AssignPartnerRequest(broker_user_id=None),
        SimpleNamespace(headers={}, client=None), staff, s.db)
    assert s.intake.broker_id is None
    assert await s.db.get(PartnerFileLink, s.intake.id) is None


async def test_explicit_firm_denial_cannot_fall_back_to_stale_broker_client_assignment(scenario):
    s = scenario
    s.partner.role = Role.BROKER
    broker = Broker(user_id=s.partner.id, display_name=s.partner.name)
    s.db.add(broker)
    await s.db.flush()
    s.client.broker_id = broker.id
    s.partner.referral_partner_company_id = s.other.referral_partner_company_id
    await s.db.flush()
    with pytest.raises(HTTPException) as exc:
        await application_profiles.load_profile(s.db, s.profile.id, s.partner, partner_scope=None)
    assert exc.value.status_code == 404


@pytest.mark.parametrize("method,suffix,body", [
    ("POST", "financial-statements", {"body": {}}),
    ("PATCH", "financial-statements/{row}", {"body": {}}),
    ("POST", "financial-statements/{row}/submit", None),
    ("PUT", "financial-forms/debt-schedule", {"body": {}, "submit": False}),
    ("PUT", "financial-forms/p_and_l", {"body": {}, "submit": False}),
    ("POST", "sheets/cells", {"edits": []}),
    ("POST", "sheets/rows", {"sheet": "debt_schedule", "op": "insert"}),
    ("POST", "financial-forms/p_and_l/request", None),
])
async def test_view_only_grant_cannot_write_through_legacy_financial_routes(scenario, method, suffix, body):
    s = scenario
    await authority.record_evidence(s.db, s.profile, evidence().model_copy(update={"scopes": ["view_financial_documents"]}), s.partner)
    app = FastAPI()
    app.include_router(profile_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    statements = []
    event.listen(s.db.bind.sync_engine, "before_cursor_execute", lambda *_args: statements.append(_args[2]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, f"/application-profiles/{s.profile.id}/{suffix.format(row=uuid4())}", json=body)
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["scope"] == "prepare_financial_forms"
    assert not any(sql.lstrip().lower().startswith(("insert", "update", "delete")) for sql in statements)
    assert not s.db.new and not s.db.dirty


@pytest.mark.parametrize("suffix,body", [
    ("financial-statements/{row}/link", None),
    ("financial-forms/p_and_l/link", None),
    ("financial-forms/packet/link", None),
    ("worksheets/{row}/links", {"permission": "edit", "sheets": ["p_and_l"]}),
])
async def test_partner_cannot_mint_unrestricted_legacy_financial_bearer_links(scenario, suffix, body):
    s = scenario
    await authority.record_evidence(s.db, s.profile, evidence(), s.partner)
    app = FastAPI()
    app.include_router(profile_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/application-profiles/{s.profile.id}/{suffix.format(row=uuid4())}", json=body)
        assert response.status_code == 403, response.text
        assert "secure room" in response.json()["detail"]


@pytest.mark.parametrize("suffix,body", [
    ("evidence/files/upload-init", {"file_name": "Tax return.pdf", "content_type": "application/pdf", "size_bytes": 10}),
    ("evidence/files/complete", {"file_id": str(uuid4())}),
])
async def test_view_only_grant_cannot_upload_through_generic_profile_routes(scenario, monkeypatch, suffix, body):
    s = scenario
    from app.services import arf_channel

    monkeypatch.setattr(arf_channel, "require_bucket_hosted_permission", AsyncMock())
    await authority.record_evidence(s.db, s.profile, evidence().model_copy(update={"scopes": ["view_financial_documents"]}), s.partner)
    app = FastAPI()
    app.include_router(profile_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    upload = AsyncMock(side_effect=AssertionError("No upload before upload authority"))
    monkeypatch.setattr(intake_routes, "_start_upload", upload)
    monkeypatch.setattr(intake_routes, "_complete_upload", upload)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/application-profiles/{s.profile.id}/{suffix}", json=body)
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["scope"] == "upload_financial_documents"
    upload.assert_not_awaited()


async def test_prepare_only_cannot_refresh_an_already_submitted_legacy_statement(scenario, monkeypatch):
    s = scenario
    from app.models.financial_statement import FinancialStatement

    await authority.record_evidence(s.db, s.profile, evidence().model_copy(update={"scopes": ["view_financial_documents", "prepare_financial_forms"]}), s.partner)
    statement = FinancialStatement(profile_id=s.profile.id, body={"original": "unchanged"}, status="submitted")
    s.db.add(statement)
    await s.db.flush()
    refresh = AsyncMock(side_effect=AssertionError("No filed PDF refresh without submit authority"))
    monkeypatch.setattr(profile_routes.drafted_forms, "enqueue_form_refresh", refresh)
    app = FastAPI()
    app.include_router(profile_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/application-profiles/{s.profile.id}/financial-statements/{statement.id}", json={"body": {}})
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["scope"] == "submit_to_qc"
    await s.db.refresh(statement)
    assert statement.body == {"original": "unchanged"}
    refresh.assert_not_awaited()


async def test_broker_owned_intake_cannot_bypass_grant_through_generic_financial_reads(scenario, monkeypatch):
    s = scenario
    s.partner.role = Role.BROKER
    await s.db.flush()
    loader = AsyncMock(side_effect=AssertionError("No financial read before authority"))
    monkeypatch.setattr(profile_routes.financial_cockpit, "load_cockpit", loader)
    app = FastAPI()
    app.include_router(profile_routes.router)

    async def db_override():
        yield s.db

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: s.partner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for suffix in ("financial-cockpit", "intelligence", f"evidence/files/{uuid4()}/url"):
            result = await client.get(f"/application-profiles/{s.profile.id}/{suffix}")
            assert result.status_code == 403, result.text
        basic = await client.get(f"/application-profiles/{s.profile.id}")
        assert basic.status_code == 200 and basic.json()["underwriting_current_dscr"] is None
    loader.assert_not_awaited()


async def test_non_intake_broker_book_remains_compatible_without_partner_authority(scenario, monkeypatch):
    s = scenario
    from sqlalchemy.orm.attributes import set_committed_value

    s.partner.role = Role.BROKER
    broker = Broker(user_id=s.partner.id, display_name=s.partner.name)
    s.db.add(broker)
    await s.db.flush()
    set_committed_value(s.partner, "broker", broker)
    s.client.broker_id = broker.id
    s.profile.intake_id = None
    await s.db.flush()
    loader = AsyncMock(return_value={"profile_id": s.profile.id, "generated_at": datetime.now(UTC)})
    monkeypatch.setattr(profile_routes.financial_cockpit, "load_cockpit", loader)
    grants = AsyncMock(side_effect=AssertionError("Unbound legacy book does not require a new referral grant"))
    monkeypatch.setattr(authority, "_rows", grants)
    assert (await profile_routes.get_financial_cockpit(s.profile.id, s.partner, s.db)).profile_id == s.profile.id
    grants.assert_not_awaited()


@pytest.mark.parametrize("changed", ["grant_revoked", "evidence_deleted", "client_identity", "bucket"])
async def test_prepare_rechecks_held_grant_evidence_and_profile_after_concurrent_commit(scenario, changed):
    s = scenario
    file = BucketFile(bucket_id=s.bucket.id, file_name="Authorization.pdf", content_type="application/pdf",
        size_bytes=10, s3_key="client/authorization.pdf", content_hash="a" * 64, status="uploaded")
    s.db.add(file)
    await s.db.flush()
    state = await authority.record_evidence(s.db, s.profile, evidence(evidence_file_id=file.id), s.partner)
    grant_id = UUID(state["current"]["id"])
    await authority.require_scope(s.db, s.profile, s.partner, "view_financial_documents")
    held_grant = await s.db.get(PartnerClientAuthority, grant_id)
    assert held_grant.revoked_at is None and file.deleted_at is None
    # SQLite cannot model a PostgreSQL FOR UPDATE wait. End its read
    # transaction while retaining the exact identity-map objects, then commit
    # the concurrent change in a real second session before the write lock.
    await s.db.commit()
    async with async_sessionmaker(s.db.bind, expire_on_commit=False)() as concurrent:
        if changed == "grant_revoked":
            await concurrent.execute(update(PartnerClientAuthority).where(PartnerClientAuthority.id == grant_id)
                .values(revoked_at=datetime.now(UTC), revocation_reason="Client revoked during lock wait"))
        elif changed == "evidence_deleted":
            await concurrent.execute(update(BucketFile).where(BucketFile.id == file.id).values(deleted_at=datetime.now(UTC)))
        elif changed == "client_identity":
            await concurrent.execute(update(ApplicationProfile).where(ApplicationProfile.id == s.profile.id).values(client_id=uuid4()))
        else:
            await concurrent.execute(update(ApplicationProfile).where(ApplicationProfile.id == s.profile.id).values(primary_bucket_id=uuid4()))
        await concurrent.commit()
    with pytest.raises(HTTPException) as exc:
        await authority.require_scope(s.db, s.profile, s.partner, "prepare_financial_forms")
    assert exc.value.status_code == (409 if changed == "bucket" else 403)
    if changed == "grant_revoked":
        assert held_grant.revoked_at is not None
    elif changed == "evidence_deleted":
        assert file.deleted_at is not None
