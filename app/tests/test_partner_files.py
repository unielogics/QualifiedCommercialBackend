from datetime import timedelta
from uuid import uuid4

from sqlalchemy import delete, select

from app.enums import ContractSubjectType, Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketRequestedDocument
from app.models.contract_agreement import ContractAgreement
from app.models.professional_partner_application import ProfessionalPartnerApplication
from app.models.submission_batch import LenderSubmission, SubmissionBatch
from app.models.tax_partner_application import (
    TaxPartnerApplicationDraft,
    TaxPartnerConsent,
    TaxPartnerStagedFile,
)
from app.schemas.tax_partner_application import DraftCreate
from app.services import partner_workspace, tax_partner_applications
from app.tests.test_partner_workspace import client, firm, lead, person
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import template_database as template_database
from app.tests.test_tax_partner_applications import authority


def professional_application(company, firm_type, *, status="approved", days_ago=1, name=None):
    return ProfessionalPartnerApplication(
        company_name=name or company.name, firm_type=firm_type, status=status,
        promoted_company_id=company.id, reviewed_at=partner_workspace.now() - timedelta(days=days_ago),
        contact_name="Sample Firm Contact", contact_email="contact@example.com",
        contact_phone="+14075551212", consent=True,
    )


async def test_workspace_branding_uses_the_latest_approved_exact_company_application(db):
    accountancy = await firm(db, "Example certified accountants")
    brokerage = await firm(db, "Example mortgage agency")
    unknown = await firm(db, "Unknown business")
    employee = await person(db, accountancy)
    broker_employee = await person(db, brokerage)
    unknown_employee = await person(db, unknown)
    db.add_all([
        professional_application(accountancy, "mortgage_brokerage", days_ago=3),
        professional_application(accountancy, "tax_preparer", days_ago=2),
        professional_application(accountancy, "other", status="pending"),
        professional_application(brokerage, "mortgage_brokerage"),
        professional_application(accountancy, "cpa_firm", days_ago=4, name=unknown.name),
    ])
    await db.commit()

    for member, company, expected in (
        (employee, accountancy, "accountant"),
        (broker_employee, brokerage, "broker"),
        (unknown_employee, unknown, "partner"),
    ):
        async with client(db, member) as api:
            response = await api.get("/partner-workspace/me")
            assert response.status_code == 200
            assert response.json()["company"] == {
                "id": str(company.id), "name": company.name, "portal_type": expected,
            }


async def test_workspace_broker_branding_without_application_requires_an_established_active_admin(db):
    company = await firm(db, "Established legacy firm")
    employee = await person(db, company)
    await person(db, company, role=Role.BROKER)  # A full broker employee alone does not classify the firm.
    admin = await person(db, company, admin=True, role=Role.BROKER)
    await db.commit()

    async with client(db, employee) as api:
        async def current_type():
            return (await api.get("/partner-workspace/me")).json()["company"]["portal_type"]

        assert await current_type() == "broker"
        admin.account_status = "suspended"
        await db.commit()
        assert await current_type() == "partner"
        admin.account_status = "active"
        await db.execute(delete(ContractAgreement).where(
            ContractAgreement.subject_id == admin.id, ContractAgreement.subject_type == ContractSubjectType.USER,
        ))
        await db.commit()
        assert await current_type() == "partner"


async def draft(db, owner, name):
    return await tax_partner_applications.create(db, owner, DraftCreate(
        idempotency_key=uuid4(),
        client={
            "full_name": "Example Client",
            "business_name": name,
            "phone": "+14075551212",
            "email": f"{uuid4().hex}@example.com",
        },
        authority=authority(),
    ))


async def submitted_file(db, owner, name, **changes):
    row = await lead(db, owner, **changes)
    row.business_name = name
    await partner_workspace.register_created_file(db, row, owner)
    return row


async def test_files_rescope_before_search_counts_and_pagination(db):
    first = await firm(db, "Directory firm")
    admin = await person(db, first, admin=True)
    employee = await person(db, first)
    colleague = await person(db, first)
    outsider = await person(db, await firm(db, "Other firm"), admin=True)
    owned = await submitted_file(db, employee, "Alpha Manufacturing")
    shared = await submitted_file(db, colleague, "Alpha Holdings")
    (await partner_workspace.file_link(db, shared, admin)).collaborator_ids = [str(employee.id)]
    hidden = await submitted_file(db, colleague, "Alpha Distribution")
    foreign = await submitted_file(db, outsider, "Alpha Foods")
    foreign.broker_id = employee.id  # A stale mutable owner cannot change the actual firm.
    sponsor_only = await lead(db, employee)
    sponsor_only.business_name = "Alpha Sponsor Only"
    sponsor_only.referral_partner_company_id = None
    old = await lead(db, employee)
    old.business_name = "Alpha Explicit Legacy"
    visible_draft = await draft(db, employee, "Alpha draft")
    hidden_draft = await draft(db, colleague, "Alpha private draft")
    await db.commit()

    async with client(db, employee) as api:
        first_page = await api.get("/partner-workspace/files", params={"q": "alpha", "limit": 2})
        assert first_page.status_code == 200
        assert first_page.headers["cache-control"] == "private, no-store"
        payload = first_page.json()
        assert payload["counts"] == {"all": 4, "draft": 1, "with_lender": 0, "needs_info": 0, "decided": 0}
        assert (payload["offset"], payload["limit"], payload["total"]) == (0, 2, 4)
        second_page = (await api.get("/partner-workspace/files", params={"q": "Alpha", "offset": 2})).json()
        assert {row["id"] for row in payload["items"] + second_page["items"]} == {
            str(visible_draft["id"]), str(owned.id), str(shared.id), str(old.id),
        }
        assert second_page["counts"] == payload["counts"]
        assert len({row["id"] for row in payload["items"] + second_page["items"]}) == 4
        for row in payload["items"] + second_page["items"]:
            assert set(row) == {
                "id", "kind", "reference", "business_name", "created_at", "profile_id", "document_progress", "status", "approved_amount",
            }
            assert row["approved_amount"] is None
        by_id = (await api.get("/partner-workspace/files", params={"q": str(owned.id).upper()})).json()
        assert [row["reference"] for row in by_id["items"]] == [str(owned.id)]
        for invisible in hidden.id, foreign.id, sponsor_only.id, hidden_draft["id"]:
            assert (await api.get("/partner-workspace/files", params={"q": str(invisible)})).json()["total"] == 0
        assert (await api.get("/partner-workspace/files", params={"q": "%"})).json()["total"] == 0

    async with client(db, admin) as api:
        assert (await api.get("/partner-workspace/files", params={"q": "Alpha"})).json()["total"] == 6
    employee.account_status = "suspended"
    async with client(db, employee) as api:
        assert (await api.get("/partner-workspace/files")).status_code == 403


async def add_dispatch(db, profile, *, status, timestamp=None):
    batch = SubmissionBatch(profile_id=profile.id, idempotency_key=uuid4().hex, request_fingerprint="a" * 64)
    db.add(batch)
    await db.flush()
    db.add(LenderSubmission(
        batch_id=batch.id, lender_id=uuid4(), lender_name="Example lender", status=status,
        source_fingerprint="b" * 64, fit_status="recommended", token_hash=uuid4().hex,
        encrypted_token="synthetic", expires_at=partner_workspace.now() + timedelta(days=7),
        sent_at=timestamp,
    ))


async def test_files_project_current_checklists_lender_evidence_and_decisions(db):
    owner = await person(db, await firm(db, "Directory statuses"), admin=True)
    with_lender = await submitted_file(db, owner, "Sent")
    needs_info = await submitted_file(db, owner, "Needs info")
    queued = await submitted_file(db, owner, "Queued")
    approved = await submitted_file(db, owner, "Approved")
    declined = await submitted_file(db, owner, "Declined", outcome_status="denied")
    funded = await submitted_file(db, owner, "Funded", outcome_status="denied")
    archived = await submitted_file(db, owner, "Archived")
    (await partner_workspace.file_link(db, archived, owner)).archived_at = partner_workspace.now()
    profiles = {}
    for row, status in (
        (with_lender, "submitted"), (needs_info, "submitted"), (queued, "submitted"),
        (approved, "approved"), (funded, "closed_won"),
    ):
        profile = ApplicationProfile(intake_id=row.id, primary_bucket_id=row.bucket_id, underwriting_status=status)
        profiles[row.id] = profile
        db.add(profile)
    await db.flush()
    await add_dispatch(db, profiles[with_lender.id], status="sent", timestamp=partner_workspace.now())
    await add_dispatch(db, profiles[needs_info.id], status="sent", timestamp=partner_workspace.now())
    await add_dispatch(db, profiles[queued.id], status="queued")
    db.add_all([
        BucketRequestedDocument(bucket_id=with_lender.bucket_id, name="Required done", status="uploaded"),
        BucketRequestedDocument(bucket_id=with_lender.bucket_id, name="Optional", required=False),
        BucketRequestedDocument(bucket_id=with_lender.bucket_id, name="Closed ask", closed_at=partner_workspace.now()),
        BucketRequestedDocument(bucket_id=needs_info.bucket_id, name="Missing required"),
        BucketRequestedDocument(bucket_id=needs_info.bucket_id, name="Uploaded", status="uploaded"),
        BucketRequestedDocument(bucket_id=approved.bucket_id, name="Missing but already approved"),
    ])
    submitted = await draft(db, owner, "Duplicate after submission")
    original = await db.get(TaxPartnerApplicationDraft, submitted["id"])
    original.status = "submitted"
    original.submit_key = uuid4()
    original.submission = {"intake_id": str(with_lender.id)}
    await db.commit()
    async with client(db, owner) as api:
        response = await api.get("/partner-workspace/files")
        assert response.status_code == 200
        directory = response.json()
        rows = {row["id"]: row for row in directory["items"]}
        assert directory["counts"] == {"all": 6, "draft": 0, "with_lender": 1, "needs_info": 1, "decided": 3}
        assert rows[str(with_lender.id)]["status"] == "with_lender"
        assert rows[str(with_lender.id)]["document_progress"] == "1 of 1"
        assert rows[str(with_lender.id)]["profile_id"] == str(profiles[with_lender.id].id)
        assert rows[str(needs_info.id)]["status"] == "needs_info"
        assert rows[str(needs_info.id)]["document_progress"] == "1 of 2"
        assert rows[str(queued.id)]["status"] == "in_review"
        assert rows[str(approved.id)]["status"] == "approved"
        assert rows[str(declined.id)]["status"] == "declined"
        assert rows[str(funded.id)]["status"] == "funded"
        for index, key in enumerate(("with_lender", "needs_info", "decided", "draft")):
            page = (await api.get("/partner-workspace/files", params={"status": key})).json()
            assert page["total"] == (1, 1, 3, 0)[index]
            assert page["counts"] == directory["counts"]
        empty_page = (await api.get("/partner-workspace/files", params={"status": "decided", "offset": 100})).json()
        assert empty_page["items"] == [] and empty_page["total"] == 3
        assert (await api.get("/partner-workspace/files", params={"limit": 101})).status_code == 422


async def test_draft_document_count_respects_active_authority_and_current_received_sources(db):
    owner = await person(db, await firm(db, "Draft documents"))
    active = await draft(db, owner, "New business")
    expired = await draft(db, owner, "Expired draft")
    expired_row = await db.get(TaxPartnerApplicationDraft, expired["id"])
    expired_row.expires_at = partner_workspace.now() - timedelta(minutes=1)
    for upload_status, analysis_status, excluded in (
        ("received", "pending", None), ("uploading", "pending", None), ("received", "archive", None),
        ("received", "pending", partner_workspace.now()),
    ):
        db.add(TaxPartnerStagedFile(
            draft_id=active["id"], file_name="Synthetic.pdf", content_type="application/pdf", size_bytes=10,
            s3_key=f"example/{uuid4().hex}", upload_status=upload_status, analysis_status=analysis_status,
            excluded_at=excluded, uploaded_by_user_id=owner.id, created_at=partner_workspace.now(),
        ))
    await db.commit()
    async with client(db, owner) as api:
        page = (await api.get("/partner-workspace/files", params={"status": "draft"})).json()
        assert page["total"] == 1
        assert page["items"][0]["document_progress"] == "1 file"
        assert page["items"][0]["profile_id"] is None
        record = await db.scalar(select(TaxPartnerConsent).where(TaxPartnerConsent.draft_id == active["id"]))
        record.revoked_at = partner_workspace.now()
        await db.commit()
        page = (await api.get("/partner-workspace/files", params={"status": "draft"})).json()
        assert page["items"][0]["document_progress"] == "—"
