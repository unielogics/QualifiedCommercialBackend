"""Screening creation, saved evidence identity, revisions and legacy capability gates."""
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app.enums import Role
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers.public_blueprints import ChangeType, Save, Start
from app.services import blueprint_capabilities as capabilities
from app.services import blueprint_sessions as service
from app.services import intake_lifecycle
from app.services.pilot_campaign_attribution import intake_acquisition


def request(path="/api/v1/public/resources/blueprint/start", params=None):
    return Request({"type": "http", "method": "POST", "path": path, "headers": [],
                    "path_params": params or {}, "client": ("192.0.2.52", 1234)})


def result(value=None, rows=None):
    return SimpleNamespace(scalar_one_or_none=lambda: value,
                           scalars=lambda: SimpleNamespace(all=lambda: rows or [], first=lambda: value))


def payload(**overrides):
    return Start.model_validate({"idempotency_key": str(uuid4()),
        "contact": {"name": "Example Owner", "email": "owner@example.com", "phone": "2125550123"},
        "privacy_acknowledged": True, "terms_accepted": True,
        "answers": {"has_term_loans": None, "more_than_two_mcas": None}, **overrides})


def session():
    identifier, bucket_id = uuid4(), uuid4()
    intake = SimpleNamespace(id=identifier, bucket_id=bucket_id, client_id=uuid4(), bucket_upload_link_id=uuid4(),
        full_name="Owner", email="owner@example.com", phone="+12125550123", business_name=None,
        variant="main_street_v1", preferred_language="en", archived_at=None,
        intake_state={"experience_mode": "blueprint", "blueprint": {"revision": 2, "answers": {"tax_income": 10000},
            "token_nonce": "random", "token_expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()}},
        token_hash="")
    profile = SimpleNamespace(id=uuid4(), intake_id=identifier, primary_bucket_id=bucket_id,
        underwriting_status="screening", loan_id=None, deal_id=None, classification_revision=1)
    link = SimpleNamespace(id=intake.bucket_upload_link_id, bucket_id=bucket_id, token="private-room",
        status="active", expires_at=None, completed_at=None, allow_multiple_sessions=True,
        passcode_set_by_client_at=None, passcode_hash="hash")
    return intake, profile, link


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    service._STARTS.clear()
    service._RESUMES.clear()
    monkeypatch.setattr(service.resource_assessments, "_secret", lambda: b"test-blueprint-secret")
    monkeypatch.setattr(service.blueprint_verification, "_secret", lambda: b"test-blueprint-secret")


@pytest.mark.parametrize("changes", [{"terms_accepted": False}, {"privacy_acknowledged": False},
                                     {"sms_transactional_consent": "yes"}])
def test_delivery_requires_valid_contact_and_explicit_choices(changes):
    with pytest.raises(ValidationError):
        payload(**changes)


@pytest.mark.parametrize("version, expected_step, email_choice", [(3, 4, False)])
@pytest.mark.parametrize("ad_fields", [{}, {
    "site_source": "ig", "campaign_id": "55256", "adset_id": "31101", "ad_id": "712340987612345678",
}])
async def test_start_creates_normal_screening_file_once_without_application_event(
    monkeypatch, version, expected_step, email_choice, ad_fields,
):
    from app.routers import dealer_ai_intake as core
    from app.routers import public_blueprints
    monkeypatch.setattr(service.blueprint_verification, "configuration", lambda: {"enabled": True})
    monkeypatch.setattr(service.blueprint_verification, "require_waf_origin", lambda request: None)
    profile = SimpleNamespace(id=uuid4(), underwriting_status="collecting_docs")
    provision = AsyncMock(return_value=profile)
    monkeypatch.setattr(core.profiles_service, "provision_profile_for_intake", provision)
    monkeypatch.setattr("app.services.payment_authorization.primary_super_admin", AsyncMock(return_value=None))
    monkeypatch.setattr("app.services.onboarding_consent.record_choices", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.services.email_marketing.enroll", AsyncMock())
    monkeypatch.setattr(core.client_room, "_store_passcode", lambda link, pin: setattr(link, "passcode_hash", "hash"))
    sms = AsyncMock()
    monkeypatch.setattr("app.services.sms.send_sms_checked", sms)
    db = Mock(get=AsyncMock(return_value=None), flush=AsyncMock(), commit=AsyncMock(),
              execute=AsyncMock(side_effect=[result(), result(), result(), result()]))
    labels = {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap"}
    raw = {**labels, **ad_fields}
    stored = {**labels, **({"ad_metadata": ad_fields} if ad_fields else {})}
    data = payload(attribution=raw)
    if version == 3:
        data = payload(answers={**data.answers, "public_flow_version": version, "business_age_band": "2_to_4"},
                       email_delivery_requested=email_choice, attribution=raw)
    background = BackgroundTasks()
    receipt = uuid4()
    queue = AsyncMock(return_value=receipt)
    monkeypatch.setattr(service.working_capital_alerts, "queue_playbook", queue)

    def commit():
        queue.assert_awaited_once()
        assert not background.tasks

    db.commit.side_effect = commit
    response = await public_blueprints.start(data, request(), background, db)
    intake = next(c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], PublicUnderwritingIntake))
    db.commit.assert_awaited_once()
    queue.assert_awaited_once_with(db, intake.id)
    task, = background.tasks
    assert task.func is service.working_capital_alerts.deliver_receipt and task.args == (receipt,)
    assert str(receipt) not in str(response)
    assert intake.variant == "main_street_v1" and intake.status == "collecting"
    assert intake.outcome_status == profile.underwriting_status == "screening"
    assert intake.intake_state["experience_mode"] == "blueprint"
    assert intake.intake_state["signup_attribution"] == stored
    if ad_fields:
        assert intake_acquisition(intake)["source"] == "instagram"
        assert ad_fields["ad_id"] not in str(response)
    assert "client_application_submitted_at" not in intake.intake_state
    assert intake.intake_state["legal_acceptance"]["credit_pull_authorized"] is False
    assert response["blueprint_token"] == service.token_for(intake)
    assert response["room_pin_setup_required"] is True
    assert response["current_step"] == expected_step
    assert intake.intake_state["legal_acceptance"]["blueprint_delivery_requested"] is email_choice
    assert response["answers"]["has_term_loans"] is None
    assert all(getattr(c.args[0], "kind", "") != "application_submitted" for c in db.add.call_args_list)
    sms.assert_not_awaited()
    # The same request resumes the same file rather than creating more CRM objects.
    monkeypatch.setattr(service, "authorize", AsyncMock(return_value=(intake, profile, provision.await_args.args[1] and next(
        c.args[0] for c in db.add.call_args_list if c.args[0].__class__.__name__ == "BucketUploadLink"))))
    db.get = AsyncMock(return_value=intake)
    db.execute = AsyncMock(return_value=result())
    before = db.add.call_count
    repeated = await public_blueprints.start(data.model_copy(update={"attribution": labels}), request(), background, db)
    assert repeated["intake_id"] == response["intake_id"]
    assert db.add.call_count == before
    assert intake.intake_state["signup_attribution"] == stored
    with pytest.raises(HTTPException) as changed:
        await service.start(db, data.model_copy(update={"attribution": {**labels, "utm_content": "tax_filing"}}), request())
    assert changed.value.status_code == 409
    assert db.add.call_count == before
    queue.assert_awaited_once()
    assert len(background.tasks) == 1


@pytest.mark.parametrize("key", ["utm_source", "utm_medium", "utm_campaign", "utm_content"])
@pytest.mark.parametrize("content", ["earnings_gap", "tax_filing"])
def test_playbook_pilot_uses_exact_original_tags(key, content):
    context = {"source": "public_site", "page": "/funding-playbook", "campaign": "funding_playbook"}
    tags = {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "underwriting_secrets",
            "utm_content": content}
    raw = {**context, **tags, "utm_term": "unused", "gbraid": "discard", "gclid": "discard"}
    assert service._signup_attribution(raw) == {**context, **tags}
    for value in (" " + tags[key], tags[key] + "\t"):
        assert service._signup_attribution({**raw, key: value}) == context
    assert service._signup_attribution({**raw, "utm_content": "video_a"}) == context
    assert service._signup_attribution({**raw, "utm_source": None}) == context
    legacy = {**raw, "utm_campaign": "funding_playbook"}
    assert service._signup_attribution(legacy) == service.resource_assessments.safe_attribution(legacy)


async def test_save_merges_partial_answers_keeps_unknown_and_preserves_file_identity(monkeypatch):
    intake, profile, link = session()
    authorize = AsyncMock(return_value=(intake, profile, link))
    monkeypatch.setattr(service, "authorize", authorize)
    db = Mock(commit=AsyncMock())
    saved = await service.save(db, Save(blueprint_token="a" * 97, expected_revision=2,
        answers={"has_term_loans": True, "more_than_two_mcas": None, "monthly_debt_service": None}, current_step=3), request())
    assert saved["revision"] == 3 and saved["current_step"] == 3
    assert saved["answers"]["tax_income"] == 10000
    assert saved["answers"]["monthly_debt_service"] is None
    assert saved["intake_id"] == str(intake.id) and saved["profile_id"] == str(profile.id)
    assert authorize.await_args.kwargs["lock"] is True
    assert all(not isinstance(c.args[0], (Client, PublicUnderwritingIntake)) for c in db.add.call_args_list)


async def test_stale_autosave_cannot_overwrite_newer_answers(monkeypatch):
    intake, profile, link = session()
    monkeypatch.setattr(service, "authorize", AsyncMock(return_value=(intake, profile, link)))
    db = Mock(commit=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await service.save(db, Save(blueprint_token="a" * 97, expected_revision=1, answers={"tax_income": 0}), request())
    assert error.value.status_code == 409
    assert error.value.detail["current_revision"] == 2
    assert service.blueprint_data(intake)["answers"]["tax_income"] == 10000
    db.commit.assert_not_awaited()


@pytest.mark.parametrize("tamper", ["token", "expired", "bucket"])
async def test_capability_cannot_cross_file_or_expiry(tamper):
    intake, profile, link = session()
    token = service.token_for(intake)
    intake.token_hash = hashlib.sha256(token.encode()).hexdigest()
    if tamper == "token":
        token = token[:-1] + ("f" if token[-1] != "f" else "a")
    elif tamper == "expired":
        service.blueprint_data(intake)["token_expires_at"] = datetime.now(UTC).isoformat()
    else:
        link.bucket_id = uuid4()
    db = Mock(execute=AsyncMock(side_effect=[result(intake), result(profile)]),
              get=AsyncMock(side_effect=[link, SimpleNamespace(archived_at=None)]))
    with pytest.raises(HTTPException):
        await service.authorize(db, token)


async def test_room_requires_client_pin_choice_before_handoff(monkeypatch):
    from app.routers import dealer_ai_intake as core
    from app.routers.public_blueprints import Room
    intake, profile, link = session()
    monkeypatch.setattr(service, "authorize", AsyncMock(return_value=(intake, profile, link)))
    monkeypatch.setattr(core, "_load_admin_dealer_lead", AsyncMock(return_value=intake))
    handoff = AsyncMock()
    monkeypatch.setattr(core, "_secure_room_handoff", handoff)
    with pytest.raises(HTTPException) as error:
        await service.room(Mock(), Room(blueprint_token="a" * 97), request())
    assert error.value.status_code == 422
    handoff.assert_not_awaited()


@pytest.mark.parametrize("ad_fields", [{}, {"site_source": "fb", "ad_id": "712340987612345678"}])
async def test_type_change_reuses_every_identity_and_keeps_screening(monkeypatch, ad_fields):
    from app.services import application_profiles as profiles
    intake, profile, link = session()
    labels = {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap"}
    stored = service._signup_attribution({**labels, **ad_fields})
    intake.intake_state["signup_attribution"] = stored
    acquisition = intake_acquisition(intake)
    bucket = SimpleNamespace(id=intake.bucket_id)
    monkeypatch.setattr(profiles, "resolve_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(profiles, "log_profile_action", AsyncMock())
    previous_selection = SimpleNamespace(removed_at=None, removed_by_user_id=None)
    original_evidence = SimpleNamespace(name="Existing tax", required=True)
    db = Mock(execute=AsyncMock(side_effect=[result(profile), result(intake), result(rows=[previous_selection]), result(rows=[original_evidence])]),
              get=AsyncMock(return_value=bucket), commit=AsyncMock())
    ids = intake.id, profile.id, intake.bucket_id, link.id
    response = await service.change_type(db, intake.id, ChangeType(target_type="real_estate", expected_revision=2,
        reason="Owner wants property financing"), request(), SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC))
    assert (intake.id, profile.id, intake.bucket_id, link.id) == ids
    assert response["variant"] == "real_estate_dscr_v1"
    assert profile.underwriting_status == response["lifecycle"] == "screening"
    assert response["mode"] == "application"
    assert intake.intake_state["signup_attribution"] == stored
    assert intake_acquisition(intake) == acquisition
    assert acquisition["source"] == ("facebook" if ad_fields else "meta")
    assert acquisition["funnel"] == "playbook"
    if ad_fields:
        assert acquisition["ad_id"] == ad_fields["ad_id"]
        assert ad_fields["ad_id"] not in str(response)
    assert original_evidence.required is False and previous_selection.removed_at is not None
    assert all(not isinstance(c.args[0], (PublicUnderwritingIntake, Client)) for c in db.add.call_args_list)


@pytest.mark.parametrize("action", ["credit-invite", "agreements", "offers", "payments", "pipeline-move", "application"])
async def test_old_write_paths_cannot_bypass_blueprint_boundary(action):
    intake, profile, _link = session()
    db = Mock(get=AsyncMock(side_effect=[profile, intake]))
    with pytest.raises(HTTPException) as error:
        await capabilities.guard(request(f"/api/v1/application-profiles/{profile.id}/{action}", {"profile_id": str(profile.id)}), db)
    assert error.value.status_code == 403
    assert error.value.detail["code"] == "blueprint_capability_restricted"


async def test_bank_and_blueprint_report_remain_available():
    db = Mock(get=AsyncMock())
    await capabilities.guard(request("/api/v1/application-profiles/public/room/abc/plaid/link-token"), db)
    await capabilities.guard(request("/api/v1/public/resources/blueprint/room/report"), db)
    db.get.assert_not_awaited()


def test_screening_does_not_overwrite_ai_processing_axis():
    intake = SimpleNamespace(status="reviewed", outcome_status="submitted")
    intake_lifecycle.sync_intake_from_underwriting(intake, "screening")
    assert intake.status == "collecting" and intake.outcome_status == "screening"
    assert intake_lifecycle.intake_workspace_state(bucket_archived_at=None, intake_status="reviewed",
        outcome_status="screening", underwriting_status="screening") == ("active", None)


def test_full_application_submit_advances_converted_screening_file_only():
    from app.schemas.client_application import ClientApplicationFields
    from app.services.client_application import apply_application
    intake, profile, link = session()
    intake.requested_loan_amount = None
    intake.asset_rows = []
    intake.status, intake.outcome_status = "collecting", "screening"
    intake.intake_state["experience_mode"] = "application"
    profile.vertical, profile.funding_category = "dealer", None
    values = ClientApplicationFields(full_name="Owner", email="owner@example.com", phone="2125550123")
    apply_application(intake, profile, link, None, values, submit=False)
    assert profile.underwriting_status == intake.outcome_status == "screening"
    apply_application(intake, profile, link, None, values, submit=True)
    assert profile.underwriting_status == intake.outcome_status == "submitted"
    assert intake.intake_state["client_application_submitted_at"]


def test_direct_submission_service_cannot_bypass_blueprint_mode():
    from app.services.client_application import apply_application
    intake, profile, link = session()
    with pytest.raises(HTTPException) as error:
        apply_application(intake, profile, link, None, None, submit=True)
    assert error.value.status_code == 403
    assert profile.underwriting_status == "screening"


async def test_saved_bank_rows_must_match_the_current_selected_source(monkeypatch):
    intake, profile, link = session()
    rows = [{"month": "2026-11", "deposits": 30000, "complete_month": True}]
    lookup = AsyncMock(return_value={"suggested_answers": {"bank_months": rows}, "selected_bank_account_key": "selected"})
    monkeypatch.setattr("app.services.blueprint_reports.suggested_evidence", lookup)
    db = Mock(commit=AsyncMock())
    request_args = dict(blueprint_token="a" * 97, expected_revision=2)
    fabricated = [{**rows[0], "deposits": 99999}]
    with pytest.raises(HTTPException) as mismatched:
        await service.save_authorized(db, intake, profile, link, Save(**request_args,
            answers={"bank_months": fabricated, "bank_account_key": "selected"}))
    assert mismatched.value.status_code == 422
    db.commit.assert_not_awaited()
    saved = await service.save_authorized(db, intake, profile, link, Save(**request_args,
        answers={"bank_months": rows, "bank_account_key": "selected"}))
    assert saved["answers"]["bank_months"] == rows
    assert lookup.await_args.kwargs["answers"]["bank_account_key"] == "selected"
