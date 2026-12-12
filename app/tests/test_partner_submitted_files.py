"""Exact firm submission reads and supplemental room evidence."""
# ruff: noqa: F811

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import func, select

from app.dealer_os.router import _ingest_bucket_file_core
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile, BucketNote
from app.models.partner_client_authority import PartnerClientAuthority
from app.models.partner_file_comment import PartnerFileComment
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.tax_partner_application import TaxPartnerApplicationDraft, TaxPartnerConsent
from app.routers import buckets, dealer_ai_intake
from app.schemas.bucket import BucketUploadComplete
from app.schemas.partner_client_authority import AuthorityEvidenceWrite
from app.services import (
    bucket_ai,
    partner_client_authority,
    partner_submitted_files,
    partner_workspace,
    tax_partner_applications,
    upload_validation,
)
from app.tests.test_partner_workspace import (  # noqa: F401
    client,
    db,
    firm,
    lead,
    person,
    template_database,
)


async def _file(db, user):
    intake = await lead(db, user)
    link = await partner_workspace.register_created_file(db, intake, user)
    profile = ApplicationProfile(intake_id=intake.id, primary_bucket_id=intake.bucket_id, financial_plan={})
    db.add(profile)
    await db.flush()
    return intake, link, profile


async def _grant(db, profile, user, *scopes):
    await partner_client_authority.record_evidence(db, profile, AuthorityEvidenceWrite(
        idempotency_key=uuid4(), scopes=list(scopes), purpose="Review this financing request",
        recipient="Qualified Commercial", source_reference="Synthetic client authority evidence", authority_attested=True,
    ), user)


def _upload_payload(**fields):
    return {
        "file_name": "Statement.pdf", "content_type": "application/pdf",
        "size_bytes": 144, "idempotency_key": str(uuid4()), "source_confirmed": True,
        "includes_tax_information": False, **fields,
    }


def _supplement(db, intake, company, *, name="Supplement.pdf", kind="dealer_partner", detail=None):
    file = BucketFile(
        id=uuid4(), bucket_id=intake.bucket_id, file_name=name, s3_key="private/synthetic",
        content_type="application/pdf", size_bytes=20, status="uploaded", source_kind=kind,
        source_detail=detail or partner_submitted_files.supplement_source(intake.id, company.id),
    )
    db.add(file)
    return file


async def test_submission_receipt_contains_only_exact_firm_material(db):
    company, outside_company = await firm(db, "Accountants"), await firm(db, "Other accountants")
    owner = await person(db, company, admin=True)
    teammate, outsider = await person(db, company), await person(db, outside_company, admin=True)
    desk = await person(db, role=Role.SUPER_ADMIN)
    intake, link, profile = await _file(db, owner)
    same_firm_other, _, _ = await _file(db, owner)
    await _grant(db, profile, owner, "view_financial_documents", "upload_financial_documents")
    submitted_at = intake.created_at.isoformat()
    draft = TaxPartnerApplicationDraft(
        id=uuid4(), company_id=company.id, created_by_user_id=owner.id, status="submitted",
        created_at=intake.created_at, updated_at=intake.created_at, expires_at=intake.created_at,
        client={}, fields={}, submission={"intake_id": str(intake.id), "submitted_at": submitted_at},
        idempotency_key=uuid4(), request_fingerprint="synthetic",
    )
    db.add(draft)
    await db.flush()
    intake.intake_state = {**intake.intake_state, "partner_application_submission": {
        "draft_id": str(draft.id), "submitted_business_name": "Business at submission",
        "submitted_copy": {
            "contact_name": "Contact at submission", "email": "original@client.test", "phone": None,
            "program_name": "Original program", "requested_amount": 12100, "loan_purpose": "Original purpose",
        },
    }}
    initial = _supplement(db, intake, company, name="Submitted PDF", detail=f"tax_application:{draft.id};archive:{uuid4()}")
    appended = _supplement(db, intake, company)
    _supplement(db, intake, outside_company, name="Wrong recipient")
    _supplement(db, intake, company, name="Internal evidence", kind="internal_upload")
    _supplement(db, intake, company, name="Other document", detail=f"tax_application:{uuid4()}")
    _supplement(db, same_firm_other, company, name="Other file")
    db.add_all([
        BucketNote(bucket_id=intake.bucket_id, content="QC private conversation", author_name="Staff",
                   author_role="super_admin", visibility="shared"),
        PartnerFileComment(intake_id=intake.id, company_id=company.id, author_user_id=desk.id,
                           author_name="QC review", body="Please provide February", idempotency_key=uuid4(),
                           created_at=partner_workspace.now()),
        PartnerFileComment(intake_id=intake.id, company_id=outside_company.id, author_user_id=desk.id,
                           author_name="QC review", body="Previously routed to other firm", idempotency_key=uuid4(),
                           created_at=partner_workspace.now()),
    ])
    await db.commit()

    path = f"/partner-workspace/files/{intake.id}"
    async with client(db, owner) as http:
        response = await http.get(path)
        assert response.status_code == 200, response.text
    body = response.json()
    assert body["business_name"] == "Business at submission"
    assert body["submission"]["contact_name"] == "Contact at submission"
    assert body["submission"]["requested_amount"] == 12100
    assert body["can_upload_documents"] is True
    assert {item["id"] for item in body["documents"]} == {str(initial.id), str(appended.id)}
    assert [item["body"] for item in body["qc_comments"]] == ["Please provide February"]
    assert "private" not in response.text
    assert "profile_id" not in body and "intake_state" not in body
    for denied in (teammate, outsider):
        async with client(db, denied) as http:
            assert (await http.get(path)).status_code == 404
    link.collaborator_ids = [str(teammate.id)]
    await db.commit()
    async with client(db, teammate) as http:
        assert (await http.get(path)).status_code == 200
        intake.archived_at = partner_workspace.now()
        await db.commit()
        assert (await http.get(path)).status_code == 404
        listed = (await http.get("/partner-workspace/files")).json()
        assert not any(item["id"] == str(intake.id) for item in listed["items"])


async def test_append_seals_document_and_retries_without_another_intake(db, monkeypatch):
    company = await firm(db, "Accounting staff")
    owner, colleague = await person(db, company, admin=True), await person(db, company, admin=True)
    intake, _, profile = await _file(db, owner)
    different, _, different_profile = await _file(db, owner)
    for target in (profile, different_profile):
        await _grant(db, target, owner, "view_financial_documents", "upload_financial_documents")
    await db.commit()
    connection = await db.connection()
    await connection.run_sync(lambda conn: conn.connection.dbapi_connection.create_function(
        "pg_advisory_xact_lock", 1, lambda _key: None,
    ))
    monkeypatch.setattr(buckets, "_bucket_storage_config", lambda: ("fake-bucket", "fake-prefix", ""))
    monkeypatch.setattr(buckets, "_upload_url", lambda key, typ, *, size_bytes: ("https://uploads.example.test", {"Content-Type": typ}))
    seal = AsyncMock(return_value=("private/sealed", "sealed-version"))
    validate = AsyncMock(return_value="sealed-version")
    monkeypatch.setattr(upload_validation, "seal_s3_upload", seal)
    monkeypatch.setattr(upload_validation, "validate_s3_pdf_upload", validate)
    analysis = AsyncMock()
    monkeypatch.setattr(bucket_ai, "_lock_analysis_scope", analysis)
    path = f"/partner-workspace/files/{intake.id}/files"
    payload = _upload_payload()
    async with client(db, owner) as http:
        init = await http.post(path + "/upload-init", json=payload)
        assert init.status_code == 200, init.text
        file_id = init.json()["file_id"]
        assert "s3_key" not in init.json()
        assert (await http.post(path + "/upload-init", json=payload)).json()["file_id"] == file_id
        assert (await http.post(path + "/upload-init", json={**payload, "size_bytes": 145})).status_code == 409
        assert (await http.post(path + "/upload-init", json={**payload, "replaces_file_id": file_id})).status_code == 422
        assert (await http.post(path + "/upload-init", json={**payload, "source_confirmed": False})).status_code == 422
        assert (await http.post(f"/partner-workspace/files/{different.id}/files/complete", json={"file_id": file_id})).status_code == 404
        with pytest.raises(HTTPException, match="404"):
            await dealer_ai_intake._complete_upload(
                db, intake, dealer_ai_intake.DealerUploadComplete(file_id=UUID(file_id)), None,
                actor_name=owner.name, actor_email=owner.email,
            )
    async with client(db, colleague) as http:
        assert (await http.post(path + "/complete", json={"file_id": file_id})).status_code == 404
    async with client(db, owner) as http:
        accepted = await http.post(path + "/complete", json={"file_id": file_id})
        assert accepted.status_code == 200, accepted.text
        assert (await http.post(path + "/complete", json={"file_id": file_id})).json() == accepted.json()
        assert (await http.post(path + "/upload-init", json=payload)).json()["already_uploaded"] is True
        assert validate.await_count == 1
        assert seal.await_count == 1
        detail = await http.get(f"/partner-workspace/files/{intake.id}")
        assert [item["id"] for item in detail.json()["documents"]] == [file_id]
    saved = await db.scalar(select(BucketFile).where(BucketFile.bucket_id == intake.bucket_id))
    assert saved.uploaded_by_user_id == owner.id
    assert (saved.s3_key, saved.s3_version_id) == ("private/sealed", "sealed-version")
    assert await db.scalar(select(func.count()).select_from(Intake)) == 2
    assert await bucket_ai.analyze_bucket_file(db, saved) is None
    analysis.assert_not_awaited()
    with pytest.raises(HTTPException, match="404"):
        await _ingest_bucket_file_core(db, SimpleNamespace(bucket_id=intake.bucket_id), saved.id)


@pytest.mark.parametrize("public", [True, False])
async def test_room_completion_cannot_complete_a_pending_firm_supplement(monkeypatch, public):
    bucket_id = uuid4()
    link = SimpleNamespace(id=uuid4(), bucket_id=bucket_id, recipient_name="Client", recipient_email="client@example.test")
    file = SimpleNamespace(
        id=uuid4(), bucket_id=bucket_id, upload_link_id=link.id if public else None, deleted_at=None, status="uploading",
        source_detail=partner_submitted_files.supplement_source(uuid4(), uuid4()),
    )
    session = SimpleNamespace(get=AsyncMock(return_value=file), commit=AsyncMock())
    validate = AsyncMock()
    monkeypatch.setattr(buckets, "_validate_completed_bucket_file", validate)
    monkeypatch.setattr(buckets, "_log", AsyncMock())
    monkeypatch.setattr(buckets, "_load_upload_link_or_404", AsyncMock(return_value=link))
    monkeypatch.setattr(buckets, "_load_bucket_or_404", AsyncMock())
    monkeypatch.setattr("app.services.arf_channel.require_bucket_hosted_permission", AsyncMock())
    payload = BucketUploadComplete(file_id=file.id)
    with pytest.raises(HTTPException, match="404"):
        if public:
            await buckets.request_upload_complete("test", payload, BackgroundTasks(), None, session)
        else:
            await buckets.admin_upload_complete(bucket_id, payload, BackgroundTasks(), None, SimpleNamespace(), session)
    validate.assert_not_awaited()
    assert file.status == "uploading"


async def test_tax_upload_checks_exact_current_consent_again_at_completion(db, monkeypatch):
    company = await firm(db, "Tax preparer")
    owner = await person(db, company, admin=True)
    intake, _, profile = await _file(db, owner)
    await _grant(db, profile, owner, "view_financial_documents", "upload_financial_documents")
    path = f"/partner-workspace/files/{intake.id}/files"
    payload = _upload_payload(includes_tax_information=True)
    async with client(db, owner) as http:
        blocked = await http.post(path + "/upload-init", json=payload)
        assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "tax_information_consent_required"
    now = partner_workspace.now()
    consent = TaxPartnerConsent(
        intake_id=intake.id, profile_id=profile.id, company_id=company.id, version=1, identity_digest="a" * 64,
        profile_identity_digest=await tax_partner_applications.profile_identity(db, profile), recorded_by_user_id=owner.id,
        recorded_by_role=str(owner.role), created_at=now, snapshot={
            "consent_version": tax_partner_applications.CONSENT_VERSION, "attested": True,
            "use_authorized": True, "disclosure_authorized": True, "source_reference": "Exact synthetic consent",
            "purpose": "File review", "recipient": "Qualified Commercial", "data_categories": ["synthetic tax file"],
            "consent_obtained_at": now.isoformat(), "tax_information_included": True,
            "tax_consent_reference": "Exact externally held synthetic tax consent",
            "scopes": ["upload_financial_documents", "submit_to_qc"],
        },
    )
    db.add(consent)
    await db.commit()
    connection = await db.connection()
    await connection.run_sync(lambda conn: conn.connection.dbapi_connection.create_function(
        "pg_advisory_xact_lock", 1, lambda _key: None,
    ))
    monkeypatch.setattr(buckets, "_bucket_storage_config", lambda: ("fake-bucket", "fake-prefix", ""))
    monkeypatch.setattr(buckets, "_upload_url", lambda key, typ, *, size_bytes: ("https://uploads.example.test", {}))
    validate = AsyncMock()
    monkeypatch.setattr(buckets, "_validate_completed_bucket_file", validate)
    async with client(db, owner) as http:
        init = await http.post(path + "/upload-init", json=payload)
        assert init.status_code == 200, init.text
        consent.revoked_at = partner_workspace.now()
        await db.commit()
        blocked = await http.post(path + "/complete", json={"file_id": init.json()["file_id"]})
        assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "tax_information_consent_required"
    validate.assert_not_awaited()


async def test_revoked_or_missing_authority_cannot_add_documents(db):
    company = await firm(db, "Restricted accountant")
    owner = await person(db, company, admin=True)
    intake, _, profile = await _file(db, owner)
    _supplement(db, intake, company)
    await _grant(db, profile, owner, "view_financial_documents", "upload_financial_documents")
    grant = await db.scalar(select(PartnerClientAuthority).where(PartnerClientAuthority.profile_id == profile.id))
    grant.revoked_at = partner_workspace.now()
    await db.commit()

    async with client(db, owner) as http:
        path = f"/partner-workspace/files/{intake.id}"
        read = await http.get(path)
        assert read.status_code == 200 and read.json()["documents"] == []
        assert read.json()["can_upload_documents"] is False
        response = await http.post(path + "/files/upload-init", json=_upload_payload())
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "partner_client_authority_required"
