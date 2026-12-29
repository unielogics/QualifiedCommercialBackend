"""Synthetic borrower privacy checks; no provider, email or live storage traffic."""

# ruff: noqa: F811
from datetime import UTC, date, datetime
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from sqlalchemy import func, select, update

from app.capital_partners import router_loans
from app.enums import Role
from app.models.activity import Activity
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_document_release import LoanCustomerDocumentRelease
from app.models.loan_portal import LoanSupportMessage
from app.models.payments import (
    AchMandate,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.models.servicing_contract import ServicingContract
from app.services import loan_document_release as release
from app.services import loan_portal_records as records
from app.tests.test_loan_portal_api import db, portal, template  # noqa: F401

SECRET = "Private Investor Zephyr Holdings"


def pdf(text):
    buffer = BytesIO()
    page = canvas.Canvas(buffer)
    page.drawString(40, 750, text)
    page.save()
    return buffer.getvalue()


def pdf_text(response):
    assert response.status_code == 200, response.text
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(response.content)).pages)


async def filed(p, *, title=SECRET, content=None, facility=None):
    facility = facility or p.loan
    profile = await p.db.get(ApplicationProfile, facility.profile_id)
    if profile.primary_bucket_id is None:
        bucket = Bucket(id=uuid4(), name="Synthetic business bucket")
        p.db.add(bucket)
        profile.primary_bucket_id = bucket.id
    raw = content or pdf("Signed borrower agreement")
    source = BucketFile(
        id=uuid4(),
        bucket_id=profile.primary_bucket_id,
        file_name=SECRET + ".pdf",
        s3_key="synthetic/never-fetched.pdf",
        status="uploaded",
        size_bytes=len(raw),
        content_type="application/pdf",
    )
    contract = ServicingContract(
        id=uuid4(),
        facility_id=facility.id,
        source_file_id=source.id,
        title=title,
        executed_on=date(2026, 1, 1),
        sha256=sha256(raw).hexdigest(),
        document_bytes=raw,
    )
    p.db.add_all([source, contract])
    await p.db.commit()
    return contract, source, raw


async def staff_rows(p):
    p.user = p.staff
    response = await p.api.get(p.review + "/customer-documents")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()["items"]


async def share(p, row, shared=True):
    p.user = p.staff
    return await p.api.put(
        p.review + "/customer-documents/" + row["key"],
        json={"shared": shared, "version": row["version"]},
    )


async def test_private_documents_and_internal_references_are_absent_from_customer_reads(portal):
    p = portal
    contract, _, _ = await filed(p, content=pdf(SECRET))
    p.loan.closing_reference = SECRET + " / internal allocation"
    p.loan.creditor_name = SECRET
    p.staff.name = SECRET
    p.db.add(
        LoanSupportMessage(
            facility_id=p.loan.id,
            customer_id=p.customer.id,
            sender_id=p.staff.id,
            body="Your payment was received.",
            sent_at=datetime.now(UTC),
        )
    )
    await p.db.commit()
    expected = records.customer_reference(p.loan)
    for path in ("/loan-portal/loans", p.path, "/loan-portal/messages", p.path + "/messages"):
        response = await p.api.get(path)
        assert response.status_code == 200, response.text
        assert SECRET not in response.text
        assert "creditor_name" not in response.text and "sender_id" not in response.text
    detail = (await p.api.get(p.path)).json()
    assert detail["closing_reference"] == expected and len(expected) == 21
    assert {item["title"] for item in detail["documents"]} == {
        "Current payment schedule",
        "Original payment schedule",
    }
    assert (await p.api.get(p.path + f"/documents/filed-{contract.id}")).status_code == 404
    for key in ("current", "original"):
        text = pdf_text(await p.api.get(p.path + "/documents/" + key))
        assert expected in text and SECRET not in text
    text = pdf_text(await p.api.get(p.path + "/statement?start=2026-01-01&end=2026-02-01"))
    assert expected in text and SECRET not in text


async def test_review_release_revocation_preserve_original_bytes_and_hide_internal_titles(portal):
    p = portal
    contract, _, raw = await filed(p)
    (row,) = await staff_rows(p)
    assert row["title"] == SECRET and row["shared"] is False
    preview = await p.api.get(p.review + "/customer-documents/" + row["key"])
    assert preview.status_code == 200 and preview.content == raw
    response = await share(p, row)
    assert response.status_code == 200 and response.json()["items"][0]["shared"] is True
    assert (await share(p, row)).status_code == 200
    assert (
        await p.db.scalar(
            select(func.count())
            .select_from(Activity)
            .where(Activity.kind == "loan_portal.document_released")
        )
        == 1
    )
    p.user = p.customer
    detail = await p.api.get(p.path)
    assert SECRET not in detail.text
    document = next(
        item for item in detail.json()["documents"] if "filed-" in item["download_path"]
    )
    assert document["title"] == "Filed loan agreement · 2026-01-01"
    response = await p.api.get(document["download_path"])
    assert response.status_code == 200 and response.content == raw
    assert response.headers["cache-control"] == "private, no-store"
    assert (await share(p, row, False)).status_code == 200
    p.user = p.customer
    assert (await p.api.get(document["download_path"])).status_code == 404
    await p.db.refresh(contract, ["document_bytes"])
    assert contract.document_bytes == raw


async def test_source_change_and_hash_corruption_require_new_review(portal):
    p = portal
    contract, _, _ = await filed(p)
    (row,) = await staff_rows(p)
    assert (await share(p, row)).status_code == 200
    contract.document_bytes = pdf(SECRET)
    await p.db.commit()
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 409
    # A newly recorded version does not inherit the old release.
    contract.sha256 = sha256(contract.document_bytes).hexdigest()
    await p.db.commit()
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 404
    (changed,) = await staff_rows(p)
    assert not changed["shared"] and changed["version"] != row["version"]
    assert (await share(p, row)).status_code == 409


@pytest.mark.parametrize("role", [Role.CLIENT, Role.DEALER, Role.LOAN_EXEC, Role.CAPITAL_PARTNER])
async def test_customer_document_review_is_super_admin_only(portal, role):
    p = portal
    contract, _, _ = await filed(p)
    p.staff.role = role
    p.user = p.staff
    path = p.review + f"/customer-documents/filed-{contract.id}"
    assert (await p.api.get(p.review + "/customer-documents")).status_code == 403
    assert (await p.api.get(path)).status_code == 403
    assert (await p.api.put(path, json={"shared": True, "version": "a" * 64})).status_code == 403


async def test_release_is_exact_to_facility_source_and_terms_version(portal):
    p = portal
    contract, _, _ = await filed(p, facility=p.other)
    assert await staff_rows(p) == []
    response = await p.api.put(
        p.review + f"/customer-documents/filed-{contract.id}",
        json={"shared": True, "version": "a" * 64},
    )
    assert response.status_code == 404
    raw = pdf("Borrower accepted terms")
    delivery = ApplicationOfferDelivery(
        id=uuid4(),
        profile_id=p.loan.profile_id,
        idempotency_key=uuid4(),
        request_fingerprint="a" * 64,
        room_token_hash="b" * 64,
        access_passcode_hash="synthetic",
        to_contact_id="primary",
        recipient_emails=["borrower@example.test"],
        subject="Offer",
        personal_message="",
        body="Offer",
        body_html="Offer",
        provider_correlation_id=f"offer-{uuid4()}",
        provider="desk",
    )
    item = ApplicationOfferDeliveryItem(
        id=p.loan.offer_item_id,
        delivery_id=delivery.id,
        item_key="terms",
        kind=p.loan.term_kind,
        source_id=p.loan.term_sheet_id,
        source_version=p.loan.term_sheet_version,
        label=SECRET,
        title=SECRET,
        file_name=SECRET + ".pdf",
        content_type="application/pdf",
        size_bytes=len(raw),
        sha256=sha256(raw).hexdigest(),
        document_bytes=raw,
        decision_status="accepted",
    )
    p.db.add_all([delivery, item])
    await p.db.commit()
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/terms")).status_code == 404
    (row,) = await staff_rows(p)
    assert row["key"] == "terms" and not row["shared"]
    assert (await share(p, row)).status_code == 200
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/terms")).content == raw
    item.source_version += 1
    await p.db.commit()
    assert (await p.api.get(p.path + "/documents/terms")).status_code == 404


async def test_generated_receipt_omits_internal_reference_and_manual_staff_pdf(portal):
    p = portal
    _, source, _ = await filed(p, content=pdf(SECRET))
    installment = await p.db.scalar(
        select(ServicingInstallment)
        .where(ServicingInstallment.facility_id == p.loan.id)
        .order_by(ServicingInstallment.sequence)
    )
    payment = ServicingManualPayment(
        id=uuid4(),
        installment_id=installment.id,
        amount_cents=2000,
        received_on=date(2026, 2, 1),
        reference=SECRET,
        pdf_bucket_file_id=source.id,
        pdf_sha256="a" * 64,
        idempotency_key=uuid4(),
    )
    p.loan.creditor_name = p.loan.closing_reference = SECRET
    p.db.add(payment)
    await p.db.commit()
    response = await p.api.get(p.path)
    assert response.status_code == 200 and SECRET not in response.text
    entry = response.json()["history"][0]
    assert entry["reference"] is None and "proof_path" not in entry
    text = pdf_text(await p.api.get(entry["receipt_path"]))
    assert SECRET not in text and records.customer_reference(p.loan) in text


async def test_borrower_cannot_open_investor_loan_api(portal):
    p = portal
    p.api._transport.app.include_router(router_loans.router)
    p.api._transport.app.include_router(router_loans.admin_router)
    for path in (
        "/capital/loans",
        f"/capital/loans/{p.loan.id}",
        f"/capital/loans/{p.loan.id}/report.pdf",
        f"/capital/admin/loans/{p.loan.id}/investors",
    ):
        assert (await p.api.get(path)).status_code == 403


async def test_approval_identity_change_cannot_reuse_another_document_release(portal):
    p = portal
    first, _, _ = await filed(p, title="First agreement")
    second, _, _ = await filed(p, title="Second agreement")
    rows = await staff_rows(p)
    one = next(row for row in rows if str(first.id) in row["key"])
    two = next(row for row in rows if str(second.id) in row["key"])
    assert (
        await p.api.put(
            p.review + "/customer-documents/" + two["key"],
            json={"shared": True, "version": one["version"]},
        )
    ).status_code == 409
    assert await p.db.scalar(select(func.count()).select_from(LoanCustomerDocumentRelease)) == 0


@pytest.mark.parametrize("kind", ["agreement", "authorization"])
async def test_executed_and_authorization_documents_require_exact_release(
    portal, monkeypatch, kind
):
    p = portal
    raw = pdf("Customer agreement or authorization")
    digest = sha256(raw).hexdigest()
    if kind == "agreement":
        p.loan.term_kind = "production_term_sheet"
        sheet = ProductionTermSheet(
            id=p.loan.term_sheet_id,
            profile_id=p.loan.profile_id,
            version=1,
            status="current",
            funding_party_kind="private",
            funding_party_name=SECRET,
            facility_type="term_loan",
            approved_amount=100000,
            min_activation_amount=100000,
            rate_pct=9,
            term_months=3,
            monthly_debt_service=750,
        )
        parent = ProductionPackage(
            id=uuid4(), profile_id=p.loan.profile_id, stage=1, status="executed"
        )
        parent_revision = ProductionPackageRevision(
            id=uuid4(),
            package_id=parent.id,
            revision_no=1,
            stage=1,
            status="executed",
            document_key="agreement",
            document_title=SECRET,
            document_version="1",
            content_sha256=digest,
        )
        parent.frozen_revision_id = parent_revision.id
        package = ProductionPackage(
            id=uuid4(),
            profile_id=p.loan.profile_id,
            term_sheet_id=sheet.id,
            stage=2,
            parent_package_id=parent.id,
            source_revision_id=parent_revision.id,
            status="executed",
            executed_at=datetime.now(UTC),
            executed_pdf_s3_key="synthetic/executed.pdf",
            executed_pdf_sha256=digest,
        )
        revision = ProductionPackageRevision(
            id=uuid4(),
            package_id=package.id,
            revision_no=1,
            stage=2,
            status="executed",
            document_key="agreement",
            document_title=SECRET,
            document_version="1",
            content_sha256=digest,
        )
        package.frozen_revision_id = revision.id
        p.db.add_all([sheet, parent, parent_revision, package, revision])
        source = package
    else:
        contract, file, _ = await filed(p)
        file.s3_key = "synthetic/authorization.pdf"
        file.content_hash = digest
        plan = PrivateFundingPaymentPlan(
            id=uuid4(),
            application_profile_id=p.loan.profile_id,
            servicing_facility_id=p.loan.id,
            filed_contract_id=contract.id,
            agreement_sha256=contract.sha256,
            funding_party_kind="private",
            creditor_name=SECRET,
            payee_name=SECRET,
            agreement_reference=SECRET,
            version=1,
            record_version=1,
            cadence="monthly",
            total_amount_cents=75000,
            installment_count=1,
            first_due_date=date(2026, 2, 1),
            schedule_sha256="a" * 64,
        )
        mandate = AchMandate(
            id=uuid4(),
            application_profile_id=p.loan.profile_id,
            private_plan_id=plan.id,
            funding_source_id=uuid4(),
            ach_class="CCD",
            authorized_amount_cents=75000,
            authorization_text_version="test",
            obligation_sha256="a" * 64,
            funding_source_sha256="b" * 64,
            typed_name="Synthetic borrower",
            payer_name="Synthetic borrower",
            certificate_bucket_file_id=file.id,
            certificate_s3_key=file.s3_key,
            certificate_sha256=digest,
            signed_at=datetime.now(UTC),
        )
        p.db.add_all([plan, mandate])
        source = file
    await p.db.commit()
    calls = []

    def private_pdf(file, *, version_id, expected_hash):
        calls.append((file.s3_key, expected_hash))
        return raw, digest, version_id

    monkeypatch.setattr(release.servicing, "read_private_pdf", private_pdf)
    rows = await staff_rows(p)
    row = next(r for r in rows if r["key"].startswith(kind + "-"))
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 404
    assert calls == []
    assert (await share(p, row)).status_code == 200
    p.user = p.customer
    response = await p.api.get(p.path + "/documents/" + row["key"])
    assert response.status_code == 200 and response.content == raw
    assert calls and all(value == digest for _, value in calls)
    detail = await p.api.get(p.path)
    assert SECRET not in detail.text
    if kind == "agreement":
        source.voided_at = datetime.now(UTC)
    else:
        source.deleted_at = datetime.now(UTC)
    await p.db.commit()
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 404


async def test_revocation_during_pdf_read_stops_customer_response(portal, monkeypatch):
    p = portal
    await filed(p)
    (row,) = await staff_rows(p)
    assert (await share(p, row)).status_code == 200
    original = release._bytes

    async def revoke_while_reading(db, facility, candidate):
        raw = await original(db, facility, candidate)
        record = await db.scalar(
            select(LoanCustomerDocumentRelease).where(
                LoanCustomerDocumentRelease.facility_id == facility.id,
                LoanCustomerDocumentRelease.document_key == candidate.key,
            )
        )
        record.shared = False
        await db.flush()
        return raw

    monkeypatch.setattr(release, "_bytes", revoke_while_reading)
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 404


async def test_loan_identity_change_during_pdf_read_stops_customer_response(portal, monkeypatch):
    p = portal
    await filed(p)
    (row,) = await staff_rows(p)
    assert (await share(p, row)).status_code == 200
    original = release._bytes

    async def change_identity_while_reading(db, facility, candidate):
        raw = await original(db, facility, candidate)
        await db.execute(
            update(CoverageClosing)
            .where(CoverageClosing.id == facility.id)
            .values(profile_id=p.other.profile_id)
            .execution_options(synchronize_session=False)
        )
        return raw

    monkeypatch.setattr(release, "_bytes", change_identity_while_reading)
    p.user = p.customer
    assert (await p.api.get(p.path + "/documents/" + row["key"])).status_code == 404
