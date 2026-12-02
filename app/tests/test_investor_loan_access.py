"""Real route/ORM coverage for facility grants, ledger reads, and loan documents."""

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.capital_partners import router_loans
from app.capital_partners.loan_models import CpLoanAccess, CpLoanFile
from app.capital_partners.models import CpMember
from app.capital_partners.services import loans, storage
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.activity import Activity
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanLateFee
from app.models.loan_economics import ServicingClientCredit
from app.models.payments import ServicingInstallment, ServicingManualPayment
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.models.servicing_contract import ServicingContract
from app.models.user import User
from app.schemas.bucket import BucketFileUploadInitResponse
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "investor_loans")


class Harness:
    def __init__(self, db):
        self.db = db
        self.current = None
        self.app = FastAPI()
        self.app.include_router(router_loans.router, prefix="/api/v1")
        self.app.include_router(router_loans.admin_router, prefix="/api/v1")
        self.app.dependency_overrides[get_current_user] = lambda: self.current
        self.app.dependency_overrides[get_db] = lambda: db
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def user(self, role=Role.CAPITAL_PARTNER, status="approved"):
        user = User(id=uuid4(), clerk_id=f"user_{uuid4()}", email=f"{uuid4()}@example.com", name="Investor", role=role)
        self.db.add(user)
        if role != Role.CAPITAL_PARTNER:
            await self.db.flush()
            return user
        member = CpMember(id=uuid4(), user_id=user.id, status=status, display_name="Investor",
                          waiting_period_ends_at=datetime.now(UTC) - timedelta(days=1))
        self.db.add(member)
        await self.db.flush()
        return user, member

    async def facility(self, profile=None, **changes):
        if profile is None:
            bucket = Bucket(id=uuid4(), name="Shared bucket")
            profile = ApplicationProfile(id=uuid4(), primary_bucket_id=bucket.id)
            self.db.add_all([bucket, profile])
        facility = CoverageClosing(id=uuid4(), profile_id=profile.id, term_kind="application_term_sheet",
            term_sheet_id=uuid4(), term_sheet_version=1, offer_item_id=uuid4(),
            decision_at=datetime.now(UTC), terms={"amount": "1200", "rate_pct": 5}, payoffs=[],
            status="closed", revision=1, closing_date=date(2026, 1, 1), first_payment_date=date(2026, 2, 1),
            **changes)
        self.db.add(facility)
        await self.db.flush()
        return facility, profile

    async def file(self, bucket_id, **changes):
        file = BucketFile(id=uuid4(), bucket_id=bucket_id, file_name="loan.pdf", s3_key=f"sealed/{uuid4()}",
                          size_bytes=100, content_type="application/pdf", **changes)
        self.db.add(file)
        await self.db.flush()
        return file

    async def grant(self, facility, member):
        self.db.add(CpLoanAccess(facility_id=facility.id, member_id=member.id, active=True, granted_at=datetime.now(UTC)))
        await self.db.flush()


@pytest.fixture
async def h(database, tmp_path):
    async with sqlite_session(database, tmp_path) as db:
        harness = Harness(db)
        async with harness.client:
            yield harness


async def test_assignment_limits_lists_details_and_repeated_writes_are_audited_once(h):
    admin = await h.user(Role.SUPER_ADMIN)
    investor, member = await h.user()
    other, other_member = await h.user()
    loan, profile = await h.facility()
    sibling, _ = await h.facility(profile)
    h.current = admin
    base = f"/api/v1/capital/admin/loans/{loan.id}/investors/{member.id}"
    assert (await h.client.put(base, json={"active": True})).json()["assigned"]
    assert (await h.client.put(base, json={"active": True})).status_code == 200
    assert await h.db.scalar(select(func.count()).select_from(Activity)) == 1
    h.current = investor
    page = await h.client.get("/api/v1/capital/loans")
    assert page.status_code == 200 and page.headers["cache-control"] == "private, no-store"
    assert page.json()["total"] == 1 and page.json()["items"][0]["id"] == str(loan.id)
    assert page.json()["summary"]["loan_count"] == 1
    detail = (await h.client.get(f"/api/v1/capital/loans/{loan.id}")).json()
    assert not {"profile_id", "client_id", "file", "contact", "terms", "bucket"}.intersection(detail)
    for endpoint in ("", "/payments", "/documents"):
        assert (await h.client.get(f"/api/v1/capital/loans/{sibling.id}{endpoint}")).status_code == 404
    h.current = other
    assert (await h.client.get("/api/v1/capital/loans")).json()["total"] == 0
    h.current = admin
    await h.client.put(base, json={"active": False})
    h.current = investor
    assert (await h.client.get(f"/api/v1/capital/loans/{loan.id}")).status_code == 404
    assert (await h.client.get("/api/v1/capital/loans")).json()["total"] == 0


@pytest.mark.parametrize("role,status", [
    (Role.SUPER_ADMIN, "approved"), (Role.LOAN_EXEC, "approved"), (Role.CLIENT, "approved"),
    (Role.CAPITAL_PARTNER, "suspended"), (Role.CAPITAL_PARTNER, "requested"),
    (Role.CAPITAL_PARTNER, "waiting"),
])
async def test_investor_reads_reject_preview_other_roles_and_uncleared_members(h, role, status):
    identity = await h.user(role, status)
    h.current = identity[0] if isinstance(identity, tuple) else identity
    if isinstance(identity, tuple) and status == "waiting":
        identity[1].waiting_period_ends_at = datetime.now(UTC) + timedelta(days=30)
        await h.db.flush()
    assert (await h.client.get("/api/v1/capital/loans")).status_code == 403


async def test_all_write_routes_require_superadmin(h):
    loan, _ = await h.facility()
    investor, member = await h.user()
    for user in (investor, await h.user(Role.LOAN_EXEC)):
        h.current = user
        base = f"/api/v1/capital/admin/loans/{loan.id}"
        assert (await h.client.get(f"{base}/investors")).status_code == 403
        assert (await h.client.put(f"{base}/investors/{member.id}", json={"active": True})).status_code == 403
        assert (await h.client.put(f"{base}/documents/{uuid4()}", json={"active": True})).status_code == 403
        assert (await h.client.post(f"{base}/documents/upload-init", json={"file_name": "a.pdf", "size_bytes": 100})).status_code == 403


async def test_shared_bucket_documents_are_explicit_and_revocable(h, monkeypatch):
    admin = await h.user(Role.SUPER_ADMIN)
    investor, member = await h.user()
    loan, profile = await h.facility()
    sibling, _ = await h.facility(profile)
    await h.grant(loan, member)
    first = await h.file(profile.primary_bucket_id, s3_version_id="sealed-v1")
    hidden = await h.file(profile.primary_bucket_id)
    stranger, stranger_profile = await h.facility()
    wrong = await h.file(stranger_profile.primary_bucket_id)
    h.current = admin
    route = f"/api/v1/capital/admin/loans/{loan.id}/documents"
    assert (await h.client.put(f"{route}/{wrong.id}", json={"active": True})).status_code == 404
    await h.client.put(f"{route}/{first.id}", json={"active": True})
    await h.client.put(f"/api/v1/capital/admin/loans/{sibling.id}/documents/{hidden.id}", json={"active": True})
    calls = []
    monkeypatch.setattr(storage, "presign_get", lambda *a, **kw: calls.append((a, kw)) or "https://example.com/sealed")
    h.current = investor
    docs_route = f"/api/v1/capital/loans/{loan.id}/documents"
    docs = (await h.client.get(docs_route)).json()["items"]
    assert [d["id"] for d in docs] == [f"bucket:{first.id}"]
    assert not {"s3_key", "can_unlink", "bucket_file_id", "uploaded_by_email"}.intersection(docs[0])
    assert (await h.client.post(docs[0]["download_path"])).status_code == 404  # needs API prefix
    assert (await h.client.post("/api/v1" + docs[0]["download_path"])).json()["expires_in_seconds"] == 60
    assert calls[0][1]["version_id"] == "sealed-v1"
    assert (await h.client.post(f"{docs_route}/bucket:{hidden.id}/url")).status_code == 404
    original_bucket = first.bucket_id
    first.bucket_id = stranger_profile.primary_bucket_id
    await h.db.flush()
    assert (await h.client.post(f"{docs_route}/bucket:{first.id}/url")).status_code == 404
    first.bucket_id = original_bucket
    profile.primary_bucket_id = stranger_profile.primary_bucket_id
    await h.db.flush()
    assert (await h.client.get(docs_route)).json()["items"] == []
    profile.primary_bucket_id = original_bucket
    await h.db.flush()
    h.current = admin
    await h.client.put(f"{route}/{first.id}", json={"active": False})
    h.current = investor
    assert (await h.client.post(f"{docs_route}/bucket:{first.id}/url")).status_code == 404
    assert first.deleted_at is None
    h.current = admin
    await h.client.put(f"{route}/{first.id}", json={"active": True})
    first.deleted_at = datetime.now(UTC)
    await h.db.flush()
    h.current = investor
    assert (await h.client.get(docs_route)).json()["items"] == []


async def test_native_contracts_receipts_and_ledger_are_exact_to_facility(h):
    investor, member = await h.user()
    loan, profile = await h.facility()
    sibling, _ = await h.facility(profile)
    await h.grant(loan, member)
    proof = await h.file(profile.primary_bucket_id)
    data = b"%PDF retained contract"
    contract = ServicingContract(id=uuid4(), facility_id=loan.id, source_file_id=proof.id,
        title="Executed loan", executed_on=date(2026, 1, 1), sha256=sha256(data).hexdigest(), document_bytes=data)
    sibling_contract = ServicingContract(id=uuid4(), facility_id=sibling.id, source_file_id=proof.id,
        title="Other loan", executed_on=date(2026, 1, 1), sha256=sha256(data).hexdigest(), document_bytes=data)
    first = ServicingInstallment(id=uuid4(), facility_id=loan.id, sequence=1, due_date=date(2026, 2, 1), amount_cents=10000, principal_cents=10000)
    other_installment = ServicingInstallment(id=uuid4(), facility_id=sibling.id, sequence=1, due_date=date(2026, 2, 1), amount_cents=10000, principal_cents=10000)
    receipt = ServicingManualPayment(id=uuid4(), installment_id=first.id, amount_cents=2000, received_on=date(2026, 2, 1),
        reference="Wire received", pdf_bucket_file_id=proof.id, pdf_sha256="a" * 64, idempotency_key=uuid4())
    h.db.add_all([contract, sibling_contract, first, other_installment, receipt,
        ServicingClientCredit(facility_id=loan.id, installment_id=first.id, idempotency_key=uuid4(), amount_cents=1000,
                              reason="Courtesy credit", effective_on=date(2026, 2, 2)),
        LoanLateFee(facility_id=loan.id, installment_id=first.id, policy_revision=1, amount_cents=250,
                    basis_cents=10000, assessed_on=date(2026, 2, 5), policy_snapshot={}, status="waived", waiver_reason="Desk approved")])
    await h.db.flush()
    h.current = investor
    route = f"/api/v1/capital/loans/{loan.id}"
    payments = (await h.client.get(f"{route}/payments")).json()
    assert payments["cash_received_cents"] == 2000 and payments["noncash_credits_cents"] == 1000
    assert payments["summary"]["paid_cents"] == 3000 and payments["installments"][0]["remaining_cents"] == 7000
    assert not {"ach", "can_record_manual", "manual_blocker"}.intersection(payments["installments"][0])
    credit = next(r for r in payments["history"] if r["method"] == "client_credit")
    assert credit["reason"] == "Courtesy credit" and credit["effective_on"] == "2026-02-02"
    assert payments["late_fees"][0]["status"] == "waived"
    docs = (await h.client.get(f"{route}/documents")).json()["items"]
    assert {r["id"] for r in docs} == {f"contract:{contract.id}", f"receipt:{receipt.id}"}
    response = await h.client.get(f"{route}/documents/contract:{contract.id}/content")
    assert response.content == data and response.headers["cache-control"] == "private, no-store"
    assert (await h.client.get(f"{route}/documents/contract:{sibling_contract.id}/content")).status_code == 404


async def test_pending_and_failed_uploads_do_not_leak_and_completion_is_idempotent(h, monkeypatch):
    from app.routers import buckets
    admin = await h.user(Role.SUPER_ADMIN)
    investor, member = await h.user()
    loan, profile = await h.facility()
    sibling, _ = await h.facility(profile)
    await h.grant(loan, member)
    retry_files = {}
    async def init(bucket_id, body, request, user, db):
        file = retry_files.get(body.idempotency_key)
        if not file:
            file = await h.file(bucket_id, status="uploading", uploaded_by_user_id=user.id)
            retry_files[body.idempotency_key] = file
        return BucketFileUploadInitResponse(file_id=file.id, upload_url="https://example.com/put", s3_key=file.s3_key, required_headers={})
    async def complete(bucket_id, body, background, request, user, db):
        file = await db.get(BucketFile, body.file_id)
        file.status = "uploaded"
        await db.flush()
        return file
    monkeypatch.setattr(buckets, "admin_upload_init", init)
    monkeypatch.setattr(buckets, "admin_upload_complete", complete)
    body = {"file_name": "upload.pdf", "content_type": "application/pdf", "size_bytes": 100, "idempotency_key": str(uuid4())}
    base = f"/api/v1/capital/admin/loans/{loan.id}/documents"
    h.current = admin
    one = (await h.client.post(f"{base}/upload-init", json=body)).json()
    two = (await h.client.post(f"{base}/upload-init", json=body)).json()
    assert one["file_id"] == two["file_id"]
    assert await h.db.scalar(select(func.count()).select_from(CpLoanFile)) == 1
    h.current = investor
    assert (await h.client.get(f"/api/v1/capital/loans/{loan.id}/documents")).json()["items"] == []
    h.current = admin
    wrong = await h.client.post(f"/api/v1/capital/admin/loans/{sibling.id}/documents/upload-complete", json={"file_id": one["file_id"]})
    assert wrong.status_code == 404
    for _ in range(2):
        assert (await h.client.post(f"{base}/upload-complete", json={"file_id": one["file_id"]})).status_code == 200
    h.current = investor
    assert len((await h.client.get(f"/api/v1/capital/loans/{loan.id}/documents")).json()["items"]) == 1


async def test_suspended_or_inactive_investor_cannot_receive_new_grant(h):
    admin = await h.user(Role.SUPER_ADMIN)
    user, member = await h.user(status="suspended")
    loan, _ = await h.facility()
    h.current = admin
    path = f"/api/v1/capital/admin/loans/{loan.id}/investors/{member.id}"
    assert (await h.client.put(path, json={"active": True})).status_code == 409
    member.status, user.account_status = "approved", "suspended"
    await h.db.flush()
    assert (await h.client.put(path, json={"active": True})).status_code == 409
    assert (await h.client.put(path, json={"active": False})).status_code == 200


async def test_ach_history_omits_provider_identifiers_and_separates_noncash(h, monkeypatch):
    loan, _ = await h.facility()
    history = [dict(id=uuid4(), installment_id=uuid4(), method=method, amount_cents=amount,
                    credited_cents=credited, status=status, date=date(2026, 2, 1), reference=reference)
        for method, amount, credited, status, reference in (
            ("plaid_ach", 1000, 800, "funds_available", "plaid-secret-transfer-id"),
            ("plaid_ach", 900, 0, "returned", "plaid-return-id"),
            ("client_credit", 100, 100, "credited", "Approved adjustment"),
        )]
    history[0]["refunded_cents"] = 200
    installment = dict(id=uuid4(), sequence=1, due_date=date(2026, 2, 1), amount_cents=1000,
                       principal_cents=1000, paid_cents=900, remaining_cents=100, refinanced_cents=0,
                       status="partial", days_past_due=1, staff_secret="future staff metadata")
    monkeypatch.setattr(loans.ledger, "_views", AsyncMock(return_value=({loan.id: [installment]}, {uuid4(): history})))
    result = await loans.payments(h.db, loan)
    assert result["cash_received_cents"] == 800 and result["noncash_credits_cents"] == 100
    assert all("reference" not in row for row in result["history"] if row["method"] == "plaid_ach")
    assert "plaid-secret" not in str(result)
    assert "staff_secret" not in result["installments"][0]


async def test_accepted_terms_require_exact_offer_item_and_version(h):
    investor, member = await h.user()
    loan, profile = await h.facility()
    await h.grant(loan, member)
    data = b"%PDF exact accepted terms"
    delivery = ApplicationOfferDelivery(id=uuid4(), profile_id=profile.id, idempotency_key=uuid4(),
        request_fingerprint="a" * 64, room_token_hash="b" * 64, access_passcode_hash="secret",
        to_contact_id="primary", recipient_emails=["borrower@example.com"], subject="Offer", personal_message="",
        body="Offer", body_html="Offer", provider_correlation_id=f"offer-{uuid4()}")
    item = ApplicationOfferDeliveryItem(id=loan.offer_item_id, delivery_id=delivery.id, item_key="terms",
        kind=loan.term_kind, source_id=loan.term_sheet_id, source_version=loan.term_sheet_version,
        label="Terms", title="Terms", file_name="accepted.pdf", content_type="application/pdf", size_bytes=len(data),
        sha256=sha256(data).hexdigest(), document_bytes=data, decision_status="accepted")
    h.db.add_all([delivery, item])
    await h.db.flush()
    h.current = investor
    path = f"/api/v1/capital/loans/{loan.id}/documents/accepted_terms:{item.id}/content"
    assert (await h.client.get(path)).content == data
    item.source_version += 1
    await h.db.flush()
    assert (await h.client.get(path)).status_code == 404
    item.source_version = loan.term_sheet_version
    item.document_bytes = b"%PDF changed"
    await h.db.flush()
    assert (await h.client.get(path)).status_code == 503


async def test_executed_agreements_require_exact_sheet_version_and_exclude_file_packages(h):
    loan, profile = await h.facility()
    loan.term_kind = "production_term_sheet"
    sheet = ProductionTermSheet(id=loan.term_sheet_id, profile_id=profile.id, version=1, status="current",
        funding_party_kind="private", funding_party_name="Investor", facility_type="term_loan",
        approved_amount=1200, min_activation_amount=1200, rate_pct=5, term_months=12, monthly_debt_service=110)
    exact = ProductionPackage(id=uuid4(), profile_id=profile.id, term_sheet_id=sheet.id, stage=2,
        status="executed", executed_at=datetime.now(UTC), executed_pdf_s3_key="exact/immutable.pdf", executed_pdf_sha256="a" * 64)
    generic = ProductionPackage(id=uuid4(), profile_id=profile.id, stage=1, status="executed",
        executed_at=datetime.now(UTC), executed_pdf_s3_key="profile/generic.pdf")
    for package in (exact, generic):
        revision = ProductionPackageRevision(id=uuid4(), package_id=package.id, revision_no=1, stage=package.stage,
            document_key="agreement", document_title="Agreement", document_version="1", content_sha256="a" * 64)
        package.frozen_revision_id = revision.id
        h.db.add_all([package, revision])
    exact.parent_package_id = generic.id
    exact.source_revision_id = generic.frozen_revision_id
    h.db.add(sheet)
    await h.db.flush()
    assert [row.id for row in await loans.exact_agreements(h.db, loan)] == [exact.id]
    loan.term_sheet_version = 2
    await h.db.flush()
    assert await loans.exact_agreements(h.db, loan) == []
