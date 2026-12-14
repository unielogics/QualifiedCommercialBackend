"""A read-only directory of authorized referral files and active private drafts."""

from sqlalchemy import (
    Integer,
    Numeric,
    String,
    and_,
    case,
    cast,
    func,
    literal,
    null,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.orm import aliased

from app.dealer_os.models import DealerBusiness
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketRequestedDocument
from app.models.partner_workspace import PartnerFileLink
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.referral_partner_company import KIND_REFERRAL_PARTNER, ReferralPartnerCompany
from app.models.submission_batch import LenderSubmission, SubmissionBatch
from app.models.tax_partner_application import (
    TaxPartnerApplicationDraft as Draft,
)
from app.models.tax_partner_application import (
    TaxPartnerConsent,
    TaxPartnerStagedFile,
)
from app.schemas.partner_files import PartnerFileFilter, PartnerFileItem, PartnerFilePage
from app.services import partner_cockpit, partner_workspace, tax_partner_applications
from app.services.intake_lifecycle import (
    TERMINAL_OUTCOME_STATUSES,
    TERMINAL_UNDERWRITING_STATUSES,
    UNDERWRITING_TO_INTAKE_STATUS,
)

DECIDED = ("approved", "funded", "declined", "closed")


def submitted_files(user, company_id=None):
    firm_link = aliased(PartnerFileLink)
    # Match the canonical intake owner first, then the recorded dealer handoff.
    # Selecting at most one profile keeps the file ID unique even with legacy handoffs.
    owner = aliased(ApplicationProfile)
    direct_profile = (
        select(owner.id).where(owner.intake_id == Intake.id).correlate(Intake).scalar_subquery()
    )
    handoff_profile = (
        select(owner.id)
        .join(DealerBusiness, DealerBusiness.id == owner.dealer_id)
        .where(owner.intake_id.is_(None), DealerBusiness.handoff_intake_id == Intake.id)
        .order_by(owner.id)
        .limit(1)
        .correlate(Intake)
        .scalar_subquery()
    )
    profile_id = func.coalesce(direct_profile, handoff_profile)
    required = (
        BucketRequestedDocument.bucket_id == Intake.bucket_id,
        BucketRequestedDocument.required.is_(True),
        BucketRequestedDocument.closed_at.is_(None),
    )
    required_count = select(func.count()).where(*required).correlate(Intake).scalar_subquery()
    received_count = (
        select(func.count())
        .where(*required, BucketRequestedDocument.status == "uploaded")
        .correlate(Intake)
        .scalar_subquery()
    )
    funded = (
        select(ActualFundingConfirmation.id)
        .where(
            ActualFundingConfirmation.application_profile_id == ApplicationProfile.id,
            ActualFundingConfirmation.superseded_at.is_(None),
        )
        .exists()
    )
    sent_to_lender = (
        select(LenderSubmission.id)
        .join(SubmissionBatch, SubmissionBatch.id == LenderSubmission.batch_id)
        .where(
            SubmissionBatch.profile_id == ApplicationProfile.id,
            LenderSubmission.revoked_at.is_(None),
            LenderSubmission.status.in_(("sent", "delivered", "viewed", "downloaded")),
            func.coalesce(
                LenderSubmission.sent_at, LenderSubmission.delivered_at,
                LenderSubmission.viewed_at, LenderSubmission.downloaded_at,
            ).is_not(None),
        )
        .exists()
    )
    underwriting = ApplicationProfile.underwriting_status
    fallback = or_(underwriting.is_(None), underwriting.not_in(tuple(UNDERWRITING_TO_INTAKE_STATUS)))
    status = case(
        (
            or_(funded, underwriting == "closed_won", Intake.foreclosure_rescue_status == "funded"),
            "funded",
        ),
        (underwriting.in_(TERMINAL_UNDERWRITING_STATUSES), "declined"),
        (underwriting == "approved", "approved"),
        (
            and_(fallback, or_(
                Intake.foreclosure_rescue_status == "declined",
                Intake.status.in_(("closed_lost", *TERMINAL_OUTCOME_STATUSES)),
                Intake.outcome_status.in_(TERMINAL_OUTCOME_STATUSES),
            )),
            "declined",
        ),
        (and_(fallback, or_(Intake.status == "closed", Intake.foreclosure_rescue_status == "withdrawn_expired")), "closed"),
        (and_(fallback, Intake.status == "approved"), "approved"),
        (received_count < required_count, "needs_info"),
        (sent_to_lender, "with_lender"),
        else_="in_review",
    )
    statement = (
        select(
            Intake.id, literal("file").label("kind"),
            func.coalesce(func.nullif(Intake.business_name, ""), Intake.full_name).label("business_name"),
            Intake.created_at, ApplicationProfile.id.label("profile_id"), status.label("status"),
            required_count.label("required_count"), received_count.label("received_count"),
            # Same canonical field Files shows. A term sheet, request or AI
            # estimate is not a current approval.
            case((
                and_(status.in_(("approved", "funded")), ApplicationProfile.underwriting_approved_amount > 0),
                ApplicationProfile.underwriting_approved_amount,
            )).label("approved_amount"),
        )
        .select_from(Intake)
        .join(Bucket, Bucket.id == Intake.bucket_id)
        .outerjoin(firm_link, firm_link.intake_id == Intake.id)
        .join(
            ReferralPartnerCompany,
            ReferralPartnerCompany.id == func.coalesce(firm_link.company_id, Intake.referral_partner_company_id),
        )
        .outerjoin(ApplicationProfile, ApplicationProfile.id == profile_id)
        .where(
            partner_workspace.intake_scope(user),
            ReferralPartnerCompany.kind == KIND_REFERRAL_PARTNER,
            Bucket.archived_at.is_(None),
            firm_link.archived_at.is_(None),
            Intake.archived_at.is_(None),
            Intake.delete_requested_at.is_(None),
        )
    )
    if company_id is not None:
        statement = statement.where(ReferralPartnerCompany.id == company_id)
    return statement


def active_drafts(user, company_id=None):
    return select(
        Draft.id, literal("draft").label("kind"),
        func.coalesce(
            func.nullif(Draft.fields["business_name"].as_string(), ""),
            func.nullif(Draft.client["business_name"].as_string(), ""),
            Draft.client["full_name"].as_string(),
            "Untitled business",
        ).label("business_name"),
        Draft.created_at, null().label("profile_id"), literal("draft").label("status"),
        cast(null(), Integer).label("required_count"), cast(null(), Integer).label("received_count"),
        cast(null(), Numeric(14, 2)).label("approved_amount"),
    ).where(
        tax_partner_applications.scope(user, cockpit_company_id=company_id), Draft.status == "draft",
        Draft.submit_key.is_(None), Draft.expires_at > partner_workspace.now(),
    )


async def draft_progress(db, draft_ids):
    """Count received source documents only while draft processing authority is current."""
    if not draft_ids:
        return {}
    consent_version = (
        select(func.max(TaxPartnerConsent.version))
        .where(TaxPartnerConsent.draft_id == Draft.id)
        .correlate(Draft)
        .scalar_subquery()
    )
    received = (
        select(func.count())
        .where(
            TaxPartnerStagedFile.draft_id == Draft.id, TaxPartnerStagedFile.upload_status == "received",
            TaxPartnerStagedFile.analysis_status != "archive",
            TaxPartnerStagedFile.excluded_at.is_(None), TaxPartnerStagedFile.purged_at.is_(None),
        )
        .correlate(Draft)
        .scalar_subquery()
    )
    records = await db.execute(
        select(Draft.id, Draft.client, TaxPartnerConsent.snapshot, TaxPartnerConsent.identity_digest, received)
        .join(TaxPartnerConsent, TaxPartnerConsent.draft_id == Draft.id)
        .where(
            Draft.id.in_(draft_ids), TaxPartnerConsent.version == consent_version,
            TaxPartnerConsent.revoked_at.is_(None),
        )
    )
    return {
        draft_id: f"{count} {'file' if count == 1 else 'files'}"
        for draft_id, client, snapshot, identity_digest, count in records
        if identity_digest == tax_partner_applications.identity(client) and tax_partner_applications.valid_snapshot(snapshot)
    }


async def list_files(db, user, *, query: str | None, status: PartnerFileFilter, offset: int, limit: int, company_id=None):
    if company_id is None:
        await partner_workspace.require_workspace(db, user)
        include_drafts = True
    else:
        await partner_cockpit.require_company(db, user, company_id)
        portal_type = await partner_workspace.portal_type(db, company_id)
        include_drafts = await partner_cockpit.firm_ready(db, company_id, portal_type)
    submissions = submitted_files(user, company_id)
    directory = (union_all(submissions, active_drafts(user, company_id)) if include_drafts else submissions).subquery()
    matches = select(directory)
    if search := (query or "").strip():
        business_match = directory.c.business_name.icontains(search, autoescape=True)
        if reference := search.replace("-", "").lower():
            file_id = func.replace(cast(directory.c.id, String), "-", "")
            matches = matches.where(or_(business_match, file_id.contains(reference, autoescape=True)))
        else:
            matches = matches.where(business_match)
    matches = matches.cte("matched_files")
    filters = {
        "draft": matches.c.status == "draft",
        "with_lender": matches.c.status == "with_lender",
        "needs_info": matches.c.status == "needs_info",
        "decided": matches.c.status.in_(DECIDED),
    }
    counts = select(
        func.count().label("all"),
        *(func.count().filter(condition).label(key) for key, condition in filters.items()),
    ).select_from(matches).cte("file_counts")
    page = select(matches).where(filters.get(status, true())).order_by(
        matches.c.created_at.desc(), matches.c.kind, matches.c.id,
    ).offset(offset).limit(limit).cte("file_page")
    # Counts and the current page share a snapshot, including when the page is empty.
    records = (await db.execute(
        select(page, counts)
        .select_from(counts.outerjoin(page, true()))
        .order_by(page.c.created_at.desc(), page.c.kind, page.c.id)
    )).mappings().all()
    totals = {key: records[0][key] for key in ("all", *filters)}
    progress = await draft_progress(db, [row["id"] for row in records if row["kind"] == "draft"])
    items = []
    for row in records:
        if row["id"] is None:
            continue
        summary = progress.get(row["id"], "—")
        if row["kind"] == "file" and row["required_count"]:
            summary = f"{row['received_count']} of {row['required_count']}"
        items.append(PartnerFileItem(
            id=row["id"], kind=row["kind"], reference=str(row["id"]),
            business_name=row["business_name"], created_at=row["created_at"],
            profile_id=row["profile_id"], document_progress=summary, status=row["status"], approved_amount=row["approved_amount"],
        ))
    return PartnerFilePage(items=items, counts=totals, total=totals[status], offset=offset, limit=limit)
