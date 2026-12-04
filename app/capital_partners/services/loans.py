"""Read-only assigned loans. Grants and documents are scoped to a closed facility."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, or_, select

from app.enums import Role
from app.models.activity import Activity
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanLateFee
from app.models.payments import ServicingInstallment, ServicingManualPayment
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.models.servicing_contract import ServicingContract
from app.models.user import User
from app.services import loan_servicing_payments as ledger
from app.services import servicing_portfolio as portfolio
from app.services import term_ledger_documents
from app.services.loan_dates import firm_today

from ..loan_models import CpLoanAccess, CpLoanFile
from ..models import CpMember
from . import members, storage

ROW_FIELDS = (
    "id", "business_name", "borrower_name", "closed_on", "maturity_date",
    "original_principal_cents", "outstanding_principal_cents", "rate_pct", "status",
    "next_due_on", "next_due_cents", "past_due_cents", "days_past_due",
    "due_this_month_cents", "refinanced_by_id", "refinanced_on", "closing_reference", "creditor_name",
)


def audit(db, actor_id, facility_id, kind, **payload):
    db.add(Activity(actor_id=actor_id, kind=f"capital.loan.{kind}",
                    summary=f"Investor loan {kind.replace('_', ' ')}",
                    payload=jsonable_encoder({"facility_id": facility_id, **payload})))


async def load_facility(db, facility_id, *, member_id=None, lock=False):
    stmt = select(CoverageClosing).where(CoverageClosing.id == facility_id, CoverageClosing.status == "closed")
    if member_id is not None:
        stmt = stmt.where(select(CpLoanAccess.id).where(
            CpLoanAccess.facility_id == CoverageClosing.id,
            CpLoanAccess.member_id == member_id, CpLoanAccess.active.is_(True),
        ).exists())
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    facility = (await db.scalars(stmt)).one_or_none()
    if facility is None:
        raise HTTPException(404, "Loan not found")
    profile = await db.get(ApplicationProfile, facility.profile_id)
    if profile is None:
        raise HTTPException(404, "Loan not found")
    return facility, profile


def safe_row(identity, summary, today):
    row = portfolio._row(identity, summary, today)
    return {key: row[key] for key in ROW_FIELDS}


async def list_loans(db, member_id, q, status, offset, limit):
    stmt = portfolio.facility_identities(q).where(select(CpLoanAccess.id).where(
        CpLoanAccess.facility_id == CoverageClosing.id,
        CpLoanAccess.member_id == member_id, CpLoanAccess.active.is_(True),
    ).exists())
    identities = (await db.execute(stmt)).all()
    today = firm_today()
    summaries = await ledger.servicing_summaries(db, [r[0] for r in identities], as_of=today)
    # Keep internal identity columns only while computing aggregates; never serialize them.
    rows = [portfolio._row(r, summaries[r[0].id], today) for r in identities]
    page = portfolio.portfolio_page(rows, today, status, offset, limit)
    page["items"] = [{key: r[key] for key in ROW_FIELDS} for r in page["items"]]
    return page


async def detail(db, facility, *, summary=None, today=None):
    identity = (await db.execute(portfolio.facility_identities().where(CoverageClosing.id == facility.id))).one()
    today = today or firm_today()
    if summary is None:
        summary = (await ledger.servicing_summaries(db, [facility], as_of=today))[facility.id]
    return {**safe_row(identity, summary, today), "as_of": today,
            "currency": facility.terms.get("currency") or "USD"}


async def payments(db, facility):
    today = firm_today()
    views, entries = await ledger._views(db, [facility], today)
    history = []
    for group in entries.values():
        for entry in group:
            allowed = {k: entry[k] for k in (
                "id", "installment_id", "method", "amount_cents", "credited_cents", "status", "date", "refunded_cents"
            ) if k in entry}
            if entry["method"] != "plaid_ach":
                allowed["reference"] = entry.get("reference")
            if entry["method"] == "client_credit":
                allowed.update(reason=entry.get("reference"), effective_on=entry["date"])
            history.append(allowed)
    history.sort(key=lambda r: (r["date"], str(r["id"])), reverse=True)
    rows = views[facility.id]
    installment_fields = ("id", "sequence", "due_date", "amount_cents", "principal_cents", "paid_cents",
                          "remaining_cents", "refinanced_cents", "status", "days_past_due")
    installments = [{key: row[key] for key in installment_fields} for row in rows]
    budget = facility.terms.get("deal_budget_snapshot") or {}
    charges = [{k: row.get(k) for k in (
        "id", "label", "method", "value", "timing", "payer", "recipient_role", "basis", "total_amount"
    )} for row in budget.get("rows", []) if row.get("enabled", True)]
    late_fees = (await db.scalars(select(LoanLateFee).where(LoanLateFee.facility_id == facility.id)
                                 .order_by(LoanLateFee.assessed_on.desc(), LoanLateFee.id))).all()
    return {
        "as_of": today, "currency": facility.terms.get("currency") or "USD",
        "summary": ledger._summary(rows, today, facility), "installments": installments, "history": history,
        "cash_received_cents": sum(r["credited_cents"] for r in history if r["method"] != "client_credit"),
        "noncash_credits_cents": sum(r["credited_cents"] for r in history if r["method"] == "client_credit"),
        "charges": charges,
        "late_fees": [{k: getattr(row, k) for k in (
            "id", "installment_id", "amount_cents", "assessed_on", "status", "waived_at", "waiver_reason"
        )} for row in late_fees],
    }


def available_file():
    return (BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None))


async def linked_files(db, facility_id):
    return (await db.execute(select(CpLoanFile, BucketFile).join(BucketFile, BucketFile.id == CpLoanFile.bucket_file_id)
        .join(CoverageClosing, CoverageClosing.id == CpLoanFile.facility_id)
        .join(ApplicationProfile, ApplicationProfile.id == CoverageClosing.profile_id)
        .where(CpLoanFile.facility_id == facility_id, CpLoanFile.active.is_(True),
               BucketFile.bucket_id == ApplicationProfile.primary_bucket_id, *available_file()))).all()


async def accepted_item(db, facility):
    item, delivery = ApplicationOfferDeliveryItem, ApplicationOfferDelivery
    return (await db.scalars(select(item).join(delivery, delivery.id == item.delivery_id).where(
        item.id == facility.offer_item_id, delivery.profile_id == facility.profile_id,
        item.kind == facility.term_kind, item.source_id == facility.term_sheet_id,
        item.source_version == facility.term_sheet_version, item.decision_status == "accepted",
    ))).one_or_none()


async def exact_agreements(db, facility):
    p, r = ProductionPackage, ProductionPackageRevision
    terms = p.term_sheet_id == facility.term_sheet_id if facility.term_kind == "production_term_sheet" else and_(
        p.term_sheet_id == facility.servicing_agreement_id,
        r.id == facility.servicing_agreement_package_revision_id,
        p.executed_pdf_sha256 == facility.servicing_agreement_sha256,
    )
    if facility.term_kind != "production_term_sheet" and not facility.servicing_agreement_id:
        return []
    expected_version = (facility.term_sheet_version if facility.term_kind == "production_term_sheet"
                        else facility.servicing_agreement_version)
    return (await db.scalars(select(p).join(r, and_(r.id == p.frozen_revision_id, r.package_id == p.id))
        .join(ProductionTermSheet, ProductionTermSheet.id == p.term_sheet_id).where(
        ProductionTermSheet.profile_id == facility.profile_id, ProductionTermSheet.version == expected_version,
        p.profile_id == facility.profile_id, p.status == "executed", p.voided_at.is_(None),
        p.executed_at.is_not(None), p.executed_pdf_s3_key.is_not(None), terms,
    ))).all()


async def documents(db, facility, *, admin=False):
    prefix = f"/capital/{'admin/' if admin else ''}loans/{facility.id}/documents"
    items = []
    def add(key, kind, title, filename, *, size=None, saved=None, signed=False, unlink=False, file_id=None):
        item = dict(id=key, kind=kind, title=title, file_name=filename, content_type="application/pdf",
                    size_bytes=size, created_at=saved, download_kind="signed_url" if signed else "pdf",
                    download_path=f"{prefix}/{key}/{'url' if signed else 'content'}")
        if admin:
            item.update(can_unlink=unlink, bucket_file_id=file_id)
        items.append(item)
        return item
    for _link, file in await linked_files(db, facility.id):
        item = add(f"bucket:{file.id}", "bucket", file.file_name, file.file_name, size=file.size_bytes,
                   saved=file.created_at, signed=True, unlink=True, file_id=file.id)
        item["content_type"] = file.content_type
    for row in (await db.scalars(select(ServicingContract).where(ServicingContract.facility_id == facility.id))).all():
        add(f"contract:{row.id}", "contract", row.title, f"{row.title}.pdf", saved=row.executed_on)
    receipts = (await db.scalars(select(ServicingManualPayment).join(
        ServicingInstallment, ServicingInstallment.id == ServicingManualPayment.installment_id
    ).where(ServicingInstallment.facility_id == facility.id))).all()
    for row in receipts:
        add(f"receipt:{row.id}", "receipt", f"Payment receipt · {row.received_on}", "payment-receipt.pdf", saved=row.received_on)
    accepted = await accepted_item(db, facility)
    if accepted is not None:
        add(f"accepted_terms:{accepted.id}", "accepted_terms", "Accepted loan terms", accepted.file_name,
            saved=facility.closing_date)
    for doc in await term_ledger_documents.for_loan(db, facility):
        add(f"{doc['kind']}:{facility.term_sheet_id}", doc["kind"], doc["title"], doc["filename"], saved=doc.get("saved_at"))
    for package in await exact_agreements(db, facility):
        add(f"agreement:{package.id}", "contract", "Executed servicing agreement", "executed-servicing-agreement.pdf",
            saved=package.executed_at, signed=True)
    return items


async def document_file(db, facility, key):
    # Check against the exact same catalog as the listing; no fallback to profile/bucket scope.
    catalog = {item["id"]: item for item in await documents(db, facility)}
    if key not in catalog:
        raise HTTPException(404, "Loan document not found")
    return catalog[key]


async def document_url(db, facility, key, download):
    item = await document_file(db, facility, key)
    if item["download_kind"] != "signed_url":
        raise HTTPException(404, "Loan document URL not found")
    kind, identity = key.split(":", 1)
    if kind == "bucket":
        file = await db.get(BucketFile, UUID(identity))
        url = storage.presign_get(file.s3_key, content_type=file.content_type, download_filename=file.file_name,
                                  disposition="attachment" if download else "inline", version_id=file.s3_version_id)
    else:
        package = await db.get(ProductionPackage, UUID(identity))
        url = storage.presign_get(package.executed_pdf_s3_key, content_type="application/pdf",
                                  download_filename=item["file_name"], disposition="attachment" if download else "inline")
    if not url:
        raise HTTPException(503, "Document storage is temporarily unavailable")
    return {"url": url, "expires_in_seconds": storage.DOCUMENT_URL_TTL_SECONDS}


async def document_content(db, facility, key):
    from app.services import application_offer_deliveries as offers
    from app.services import servicing_documents
    item = await document_file(db, facility, key)
    kind, identity = key.split(":", 1)
    if item["download_kind"] != "pdf":
        raise HTTPException(404, "Retained loan document not found")
    if kind == "contract":
        data = await servicing_documents.filed_contract_pdf(db, facility.id, UUID(identity))
    elif kind == "receipt":
        data = await ledger.manual_proof(db, facility, UUID(identity))
    elif kind == "accepted_terms":
        data = await offers.snapshot_bytes(await accepted_item(db, facility))
    else:
        response = await term_ledger_documents.pdf_response(db, facility.profile_id, facility.term_kind,
            facility.term_sheet_id, kind, expected_version=facility.term_sheet_version)
        data = response.body
    return data, item["file_name"]


def investor_row(member, user, access):
    return {"member_id": member.id, "user_id": user.id, "name": member.display_name or user.name,
            "email": user.email, "status": member.status, "cleared": members.is_cleared(member),
            "assigned": bool(access and access.active), "granted_at": access.granted_at if access else None,
            "revoked_at": access.revoked_at if access else None}


async def investors(db, facility_id, q=""):
    stmt = select(CpMember, User, CpLoanAccess).join(User, User.id == CpMember.user_id).outerjoin(
        CpLoanAccess, and_(CpLoanAccess.member_id == CpMember.id, CpLoanAccess.facility_id == facility_id)
    ).where(User.role == Role.CAPITAL_PARTNER)
    if q.strip():
        needle = q.strip().lower()
        from sqlalchemy import func
        stmt = stmt.where(or_(func.lower(User.email).contains(needle, autoescape=True),
                             func.lower(User.name).contains(needle, autoescape=True),
                             func.lower(CpMember.display_name).contains(needle, autoescape=True)))
    return [investor_row(m, u, a) for m, u, a in (await db.execute(stmt.order_by(User.name, User.id))).all()]


async def set_investor(db, facility, member_id, active, actor_id):
    member = await db.get(CpMember, member_id)
    user = await db.get(User, member.user_id) if member else None
    if not member or not user or user.role != Role.CAPITAL_PARTNER:
        raise HTTPException(404, "Marketplace investor not found")
    if active and (member.status == "suspended" or user.account_status != "active" or user.deleted_at is not None):
        raise HTTPException(409, "Reactivate this investor's account and membership before assigning a loan")
    access = await db.scalar(select(CpLoanAccess).where(CpLoanAccess.facility_id == facility.id, CpLoanAccess.member_id == member_id))
    if access is None and active:
        access = CpLoanAccess(facility_id=facility.id, member_id=member_id, active=True,
                              granted_at=datetime.now(UTC), granted_by_id=actor_id)
        db.add(access)
        audit(db, actor_id, facility.id, "assigned", member_id=member_id)
    elif access is not None and access.active != active:
        access.active = active
        if active:
            access.granted_at, access.granted_by_id = datetime.now(UTC), actor_id
            access.revoked_at = access.revoked_by_id = None
        else:
            access.revoked_at, access.revoked_by_id = datetime.now(UTC), actor_id
        audit(db, actor_id, facility.id, "assigned" if active else "revoked", member_id=member_id)
    await db.flush()
    return investor_row(member, user, access)


async def set_file(db, facility, profile, file_id, active, actor_id, *, upload=False):
    link = await db.scalar(select(CpLoanFile).where(CpLoanFile.facility_id == facility.id, CpLoanFile.bucket_file_id == file_id))
    if upload and link is not None and not link.active:
        raise HTTPException(409, "This upload was unlinked. Link it explicitly or start a new upload")
    file = await db.get(BucketFile, file_id)
    if active and (not file or file.bucket_id != profile.primary_bucket_id or file.deleted_at is not None
                   or (file.status != "uploaded" and not (upload and file.status == "uploading"))):
        raise HTTPException(404, "Choose an uploaded document from this loan's bucket")
    if link is None and active:
        link = CpLoanFile(facility_id=facility.id, bucket_file_id=file_id, active=True, upload_created=upload,
                          linked_by_id=actor_id, linked_at=datetime.now(UTC))
        db.add(link)
        audit(db, actor_id, facility.id, "document_linked", file_id=file_id, upload=upload)
    elif link is not None and link.active != active:
        link.active = active
        if active:
            link.linked_by_id, link.linked_at = actor_id, datetime.now(UTC)
            link.removed_by_id = link.removed_at = None
        else:
            link.removed_by_id, link.removed_at = actor_id, datetime.now(UTC)
        audit(db, actor_id, facility.id, "document_linked" if active else "document_unlinked", file_id=file_id)
    await db.flush()
    return link


async def candidates(db, facility, profile, q, offset, limit, sort="newest"):
    stmt = select(BucketFile, CpLoanFile.active).outerjoin(CpLoanFile, and_(
        CpLoanFile.bucket_file_id == BucketFile.id, CpLoanFile.facility_id == facility.id,
    )).where(BucketFile.bucket_id == profile.primary_bucket_id, *available_file())
    if q.strip():
        from sqlalchemy import func
        stmt = stmt.where(func.lower(BucketFile.file_name).contains(q.strip().lower(), autoescape=True))
    rows = (await db.execute(stmt.order_by(
        BucketFile.created_at.asc() if sort == "oldest" else BucketFile.created_at.desc(), BucketFile.id,
    ).offset(offset).limit(limit + 1))).all()
    return {"items": [{"id": f.id, "file_name": f.file_name, "content_type": f.content_type,
                        "size_bytes": f.size_bytes, "created_at": f.created_at, "linked": bool(active),
                        "preview_path": f"/buckets/admin/{profile.primary_bucket_id}/files/{f.id}/url"}
                       for f, active in rows[:limit]], "has_more": len(rows) > limit}
