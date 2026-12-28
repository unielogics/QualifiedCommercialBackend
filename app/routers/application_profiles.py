from __future__ import annotations

# FastAPI dependency injection is expressed through callable defaults throughout
# this codebase. Ruff B008 is not applicable to those framework declarations.
# ruff: noqa: B008
import hashlib
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db, retry_transient_conflicts
from app.dealer_os.models import DealerBusiness, DealerOwner, DealerPlaidItem
from app.dealer_os.services import bank_consent as dealer_bank_consent
from app.dealer_os.services import client_room, consent_delivery, plaid_client
from app.deps import CurrentUser
from app.enums import LoanStage, Role
from app.models.application_profile import (
    ApplicationBankConsent,
    ApplicationExtractedFact,
    ApplicationOwner,
    ApplicationPlaidItem,
    ApplicationProfile,
    ApplicationRoomDelivery,
    ApplicationTaxonomyEntry,
    ApplicationVerificationInvitation,
    FundingCategory,
    PlaidAssetReport,
)
from app.models.bucket import (
    Bucket,
    BucketFile,
    BucketFileAnalysis,
    BucketRequestedDocument,
    BucketUploadLink,
)
from app.models.client import Client
from app.models.credit_pull import CreditPull
from app.models.financial_form_link import FinancialFormLink
from app.models.financial_statement import FinancialStatement, FinancialStatementOwner
from app.models.financial_worksheet import FinancialFormLinkSheet, FinancialWorksheet
from app.models.lender import Lender
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers.buckets import _verify_passcode
from app.schemas.application_profile import (
    ApplicationBankConnectionRead,
    ApplicationBankConsentGrant,
    ApplicationBankState,
    ApplicationDraftAnalysisStatus,
    ApplicationEvidenceRead,
    ApplicationEvidenceWorkspace,
    ApplicationIntelligenceRead,
    ApplicationPlaidExchange,
    ApplicationPlaidItemPatch,
    ApplicationPlaidLinkTokenRead,
    ApplicationPlaidRefreshRead,
    ApplicationPlaidSettingsPatch,
    ApplicationPlaidUpdateLinkRequest,
    ApplicationProfileRead,
    ApplicationProfileResolve,
    ApplicationProgramReadiness,
    ApplicationProgramsPatch,
    ApplicationRequirementAIReview,
    ApplicationRequirementAIReviewResult,
    ApplicationRequirementBatchReminder,
    ApplicationRequirementPatch,
    ApplicationRequirementReminder,
    ApplicationRoomAccess,
    ApplicationRoomConsentGrant,
    ApplicationRoomCreditInvite,
    ApplicationRoomMerchantOfferRespond,
    ApplicationRoomMerchantOfferSummary,
    ApplicationRoomOwnerCreate,
    ApplicationRoomOwnerPatch,
    ApplicationRoomPlaidExchange,
    ApplicationRoomPlaidUpdate,
    ApplicationRoomPrecallState,
    ApplicationRoomPrimaryBank,
    ApplicationRoomSignable,
    ApplicationRoomSignRequest,
    ApplicationRoomSignResult,
    ApplicationRoomState,
    ApplicationUnderwritingPatch,
    ApplicationUnderwritingRead,
    ClassificationConfirm,
    ClassificationPatch,
    ClassificationPreview,
    EvidenceDecisionOverride,
    EvidenceProcessingSummary,
    EvidenceReanalyzeResult,
    ExtractedFactRead,
    ExtractedFactReview,
    FileCreditInviteBatch,
    FileCreditInviteRead,
    FileCreditInviteRequest,
    FileOwnerCreate,
    FileOwnerPatch,
    FileOwnerRead,
    FileOwnerRequirementState,
    FileOwnerReview,
    FinancialFormPacket,
    FinancialFormSave,
    FinancialFormsRead,
    FinancialFormStatus,
    FinancialStatementOwnerLink,
    FinancialStatementRead,
    FinancialStatementWrite,
    FundingCategoryCreate,
    FundingCategoryRead,
    ManualBankOverrideRequest,
    MarketplacePublicationRead,
    MissingItemAutomationPatch,
    OwnerCreditCandidateRead,
    OwnerCreditLinkRequest,
    OwnerCreditRequirementReview,
    PlaidAssetReportCreate,
    PlaidAssetReportRead,
    ProfileCreditLinkReport,
    ProviderCreditLinkRequest,
    PublicBankVerificationRead,
    PublicFileOwnerConsentRead,
    PublicFileOwnerConsentResult,
    PublicFileOwnerConsentSubmit,
    RoomDeliveryReceipt,
    RoomInvitationStatus,
    RoomPinRotateRequest,
    RoomReminderCreate,
    RoomRequestCreate,
    RoomRequestResult,
    SecureBankFileUploadComplete,
    SecureBankFileUploadInit,
    SupportingDocumentGroupRead,
    TaxonomyContributionCreate,
    TaxonomyEntryRead,
    TaxonomyPathEntry,
    TaxonomyReviewRequest,
    TaxonomySearchRead,
    UnifiedAuditEvent,
    UnlockedCopyRequestCreate,
    UnlockedCopyRequestResult,
    UploadedStatementFigures,
    VerificationInvitationCreate,
    VerificationInvitationRead,
    WorksheetCellWrite,
    WorksheetLinkCreate,
    WorksheetRowOp,
)
from app.schemas.bucket import (
    BucketEvidenceUploadInit,
    BucketFileRead,
    BucketFileUploadInitResponse,
    BucketUploadComplete,
)
from app.schemas.business_ein import BusinessEinPatch, BusinessEinRead
from app.schemas.client_application import (
    ClientApplicationFields,
    ClientApplicationPatch,
    ClientApplicationRead,
)
from app.schemas.deal_budget import (
    DealBudgetApply,
    DealBudgetPatch,
    DealBudgetPreview,
    DealBudgetRead,
)
from app.schemas.debt_schedule_review import (
    DebtScheduleReviewRead,
    DebtScheduleReviewResult,
    DebtScheduleReviewSaved,
    DebtScheduleReviewWrite,
)
from app.schemas.fee_economics import FeePricingPatch, FeePricingRead
from app.schemas.financial_cockpit import (
    AdvanceRead,
    AdvancesRead,
    AdvancesWrite,
    BankAccountRead,
    BankAccountsRead,
    BankAccountsWrite,
    ClosingStipulationsRead,
    ClosingStipulationsWrite,
    DebtBalanceDatesWrite,
    DebtRowPatch,
    DebtScheduleVoidWrite,
    FinancialCockpitRead,
    FinancialPlanRead,
    FinancialPlanWrite,
    StatementRereadResult,
)
from app.schemas.form_answers import FormAnswerFile, FormAnswersRead
from app.schemas.funding_request import FundingRequestPatch, FundingRequestRead
from app.schemas.investor_collateral import CollateralPatch, CollateralRead
from app.schemas.investor_returns import InvestorReturnsQuery, InvestorReturnsRead
from app.schemas.requirement_library import RequirementAddWrite, RequirementLibraryRead
from app.schemas.retention import LegalHoldChange, RetentionStatusRead
from app.schemas.use_of_funds import (
    UseOfFundsPatch,
    UseOfFundsRead,
    UseOfFundsRoomAccess,
    UseOfFundsRoomPatch,
)
from app.services import application_profiles as profiles
from app.services import (
    application_programs,
    arf_channel,
    bucket_ai,
    business_statement_schema,
    business_statements,
    capital_readiness,
    closing_stipulations,
    credit_links,
    dealer_forms_pdf,
    debt_schedule_review,
    drafted_forms,
    file_events,
    financial_cockpit,
    financial_statements,
    form_answers,
    form_kinds,
    funding_programs,
    intake_lifecycle,
    intake_retention,
    locked_file_requests,
    mca_advances,
    merchant_processing,
    missing_item_automation,
    person_names,
    pfs_schema,
    plaid_lifecycle,
    plaid_policy,
    retention_holds,
    sheets,
)
from app.services.activity_log import log_activity, mark_loan_dirty
from app.services.application_plaid_sync import sync_item_background
from app.services.application_profiles import canonical_funding_category
from app.services.deal_economics import optional_float
from app.services.extracted_facts import (
    accepted_review_group_keys,
    canonical_field_key,
    fact_review_group_key,
    facts_resolved_by_review,
    pending_review_group_keys,
)
from app.services.fee_economics import accepted_earnings
from app.services.fee_economics import projection as fee_projection
from app.services.financial_workspace_legacy import managed_snapshot, stage_legacy_body
from app.services.user_access import is_audit_client, is_funding_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/application-profiles", tags=["application-profiles"])


async def _sync_dealer_plaid_item_background(item_id: UUID) -> None:
    from app.db import SessionLocal
    from app.dealer_os.services.plaid_sync import sync_item

    async with SessionLocal() as db:
        item = await db.get(DealerPlaidItem, item_id)
        if item is not None:
            await sync_item(db, item)
            await db.commit()

_TRAINING_LIVE_ACTION_HEADER = "x-qc-training-live-action"


async def _require_training_live_action(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    user: User,
    request: Request,
    action: str,
    provider: str,
    recipient: str | None,
    effect: str,
) -> None:
    if profile.dealer_id is None:
        return
    dealer = await db.get(DealerBusiness, profile.dealer_id)
    if dealer is None or not dealer.is_training:
        return
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application file not found")
    if request.headers.get(_TRAINING_LIVE_ACTION_HEADER, "").strip().lower() != "confirmed":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "training_live_action_confirmation_required",
                "action": action,
                "provider": provider,
                "recipient": recipient,
                "effect": effect,
            },
        )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "training.live_action_confirmed",
        f"Confirmed live Training action: {action}",
        metadata={
            "action": action,
            "provider": provider,
            "recipient": recipient,
            "effect": effect,
        },
    )

UNDERWRITING_TO_LOAN_STAGE: dict[str, LoanStage] = {
    "submitted": LoanStage.PREQUALIFIED,
    "collecting_docs": LoanStage.COLLECTING_DOCS,
    "in_underwriting": LoanStage.PROCESSING,
    "term_sheet_provided": LoanStage.LENDER_CONNECTED,
    "approved": LoanStage.CLOSING,
    "closed_won": LoanStage.FUNDED,
}

#: What the client reads on the file's timeline when the lifecycle moves —
#: plain words, never the desk's vocabulary. The pipeline move in
#: routers/operator_files writes the same field and borrows this.
UNDERWRITING_STATUS_TITLES: dict[str, str] = {
    "submitted": "Your file was submitted",
    "collecting_docs": "We are collecting your documents",
    "in_underwriting": "Your file moved to underwriting",
    "term_sheet_provided": "Term sheet provided",
    "approved": "Approved",
    "closed_won": "Closed and funded",
    "closed_lost": "Closed",
    "denied": "Denied",
}


def underwriting_status_title(status_value: str | None) -> str:
    key = status_value or ""
    return UNDERWRITING_STATUS_TITLES.get(key, f"Your file moved to {key.replace('_', ' ')}")


def _loan_stage_value(stage: LoanStage | str) -> str:
    """Return a stable value for both enum instances and ORM strings.

    ``Loan.stage`` uses a plain ``String`` column, so SQLAlchemy returns a
    ``str`` for persisted rows even though the model annotation is
    ``LoanStage``.  Status writes must not assume ``.value`` exists.
    """

    return stage.value if isinstance(stage, LoanStage) else str(stage)


def _normalize_label(value: str) -> str:
    return " ".join(value.casefold().strip().split())


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


def _taxonomy_read(
    row: ApplicationTaxonomyEntry,
    *,
    path: list[ApplicationTaxonomyEntry] | None = None,
) -> TaxonomyEntryRead:
    return TaxonomyEntryRead(
        id=row.id, level=row.level, code=row.code, label=row.label, parent_id=row.parent_id,
        source=row.source, taxonomy_version=row.taxonomy_version, status=row.status,
        aliases=[str(value) for value in (row.aliases or [])],
        originating_profile_id=row.originating_profile_id, canonical_entry_id=row.canonical_entry_id,
        path=[
            TaxonomyPathEntry(
                id=item.id,
                level=item.level,
                code=item.code,
                label=item.label,
                parent_id=item.parent_id,
            )
            for item in (path or [])
        ],
    )


async def _taxonomy_paths(
    db: AsyncSession, rows: list[ApplicationTaxonomyEntry]
) -> dict[UUID, list[ApplicationTaxonomyEntry]]:
    """Return root-to-leaf paths for a mixed set of taxonomy search rows."""
    by_id = {row.id: row for row in rows}
    missing_parent_ids = {row.parent_id for row in rows if row.parent_id and row.parent_id not in by_id}
    if missing_parent_ids:
        parents = list(
            (
                await db.execute(
                    select(ApplicationTaxonomyEntry).where(
                        ApplicationTaxonomyEntry.id.in_(missing_parent_ids)
                    )
                )
            ).scalars().all()
        )
        by_id.update({row.id: row for row in parents})
    missing_grandparent_ids = {
        row.parent_id for row in by_id.values() if row.parent_id and row.parent_id not in by_id
    }
    if missing_grandparent_ids:
        grandparents = list(
            (
                await db.execute(
                    select(ApplicationTaxonomyEntry).where(
                        ApplicationTaxonomyEntry.id.in_(missing_grandparent_ids)
                    )
                )
            ).scalars().all()
        )
        by_id.update({row.id: row for row in grandparents})

    result: dict[UUID, list[ApplicationTaxonomyEntry]] = {}
    for row in rows:
        path = [row]
        cursor = row
        seen = {row.id}
        while cursor.parent_id and cursor.parent_id not in seen:
            parent = by_id.get(cursor.parent_id)
            if parent is None:
                break
            path.append(parent)
            seen.add(parent.id)
            cursor = parent
        result[row.id] = list(reversed(path))
    return result


@router.get("/taxonomy/search", response_model=TaxonomySearchRead)
async def search_application_taxonomy(
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    q: str = "",
    level: int | None = None,
    parent_id: UUID | None = None,
    profile_id: UUID | None = None,
    page: int = 1,
    page_size: int = 50,
) -> TaxonomySearchRead:
    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)
    allowed = [ApplicationTaxonomyEntry.status.in_(["official", "approved"])]
    if profile_id:
        profile = await profiles.load_profile(db, profile_id, user)
        allowed.append(
            (ApplicationTaxonomyEntry.status == "pending")
            & (ApplicationTaxonomyEntry.originating_profile_id == profile.id)
        )
    stmt = select(ApplicationTaxonomyEntry).where(or_(*allowed))
    if level is not None:
        if level not in {2, 3, 6}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Taxonomy level must be 2, 3, or 6")
        stmt = stmt.where(ApplicationTaxonomyEntry.level == level)
    if parent_id:
        stmt = stmt.where(ApplicationTaxonomyEntry.parent_id == parent_id)
    query = _normalize_label(q)
    if query:
        # Match words independently: "auto dealer" also finds "Automobile
        # Dealers", and a code plus a name need not be one literal substring.
        for term in query.split()[:12]:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            stmt = stmt.where(or_(
                ApplicationTaxonomyEntry.normalized_label.ilike(like, escape="\\"),
                ApplicationTaxonomyEntry.code.ilike(like, escape="\\"),
                func.cast(ApplicationTaxonomyEntry.aliases, sa.Text).ilike(like, escape="\\"),
            ))
    total = (await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))).scalar_one()
    rows = list((await db.execute(
        stmt.order_by(
            sa.case((ApplicationTaxonomyEntry.code == query, 0), else_=1),
            ApplicationTaxonomyEntry.code.asc().nullslast(), ApplicationTaxonomyEntry.label.asc(),
        )
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all())
    paths = await _taxonomy_paths(db, rows)
    return TaxonomySearchRead(
        items=[_taxonomy_read(row, path=paths.get(row.id)) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/taxonomy/review-queue", response_model=TaxonomySearchRead)
async def taxonomy_review_queue(
    user: CurrentUser, db: AsyncSession = Depends(get_db), page: int = 1, page_size: int = 50
) -> TaxonomySearchRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may review taxonomy contributions")
    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)
    stmt = select(ApplicationTaxonomyEntry).where(ApplicationTaxonomyEntry.status == "pending")
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = list((await db.execute(stmt.order_by(ApplicationTaxonomyEntry.created_at.asc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return TaxonomySearchRead(items=[_taxonomy_read(row) for row in rows], total=total, page=page, page_size=page_size)


@router.post("/{profile_id}/taxonomy/contributions", response_model=TaxonomyEntryRead, status_code=status.HTTP_201_CREATED)
async def contribute_application_taxonomy(
    profile_id: UUID,
    payload: TaxonomyContributionCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TaxonomyEntryRead:
    profile = await profiles.load_profile(db, profile_id, user)
    if user.role in {Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This role cannot contribute file classifications")
    parent = await db.get(ApplicationTaxonomyEntry, payload.parent_id) if payload.parent_id else None
    expected_parent_level = {3: 2, 6: 3}.get(payload.level)
    if expected_parent_level and (parent is None or parent.level != expected_parent_level):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Select a valid parent classification")
    normalized = _normalize_label(payload.label)
    duplicate = (
        await db.execute(
            select(ApplicationTaxonomyEntry).where(
                ApplicationTaxonomyEntry.level == payload.level,
                ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
                or_(
                    ApplicationTaxonomyEntry.normalized_label == normalized,
                    ApplicationTaxonomyEntry.code == payload.code if payload.code else False,
                ),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if duplicate and (not payload.code or duplicate.label.casefold() == payload.label.casefold()):
        return _taxonomy_read(duplicate)
    pending_duplicate = (
        await db.execute(select(ApplicationTaxonomyEntry).where(
            ApplicationTaxonomyEntry.originating_profile_id == profile.id,
            ApplicationTaxonomyEntry.level == payload.level,
            ApplicationTaxonomyEntry.status == "pending",
            ApplicationTaxonomyEntry.normalized_label == normalized,
        ).limit(1))
    ).scalar_one_or_none()
    if pending_duplicate:
        return _taxonomy_read(pending_duplicate)
    row = ApplicationTaxonomyEntry(
        level=payload.level, code=payload.code, label=payload.label.strip(), normalized_label=normalized,
        parent_id=parent.id if parent else None, source="custom", status="pending",
        originating_profile_id=profile.id, created_by_user_id=user.id,
        canonical_entry_id=duplicate.id if duplicate else None,
    )
    db.add(row)
    await db.flush()
    field_map = {2: ("industry_entry_id", "industry"), 3: ("subindustry_entry_id", "subindustry"), 6: ("activity_entry_id", "naics_label")}
    id_field, label_field = field_map[payload.level]
    setattr(profile, id_field, row.id)
    setattr(profile, label_field, row.label)
    if payload.level == 6:
        profile.naics_code = row.code
    profile.classification_provenance = {"status": "pending", "entry_id": str(row.id), "source": "user_contribution"}
    await profiles.log_profile_action(db, profile, user, "taxonomy.contribute", f"Added pending {payload.level}-digit classification {row.label}", target_type="taxonomy", target_id=row.id)
    await db.commit()
    await db.refresh(row)
    return _taxonomy_read(row)


@router.post("/taxonomy/{entry_id}/review", response_model=TaxonomyEntryRead)
async def review_application_taxonomy(
    entry_id: UUID,
    payload: TaxonomyReviewRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> TaxonomyEntryRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may review taxonomy contributions")
    row = await db.get(ApplicationTaxonomyEntry, entry_id)
    if row is None or row.status != "pending":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pending taxonomy contribution not found")
    if payload.action in {"merge", "map"}:
        canonical = await db.get(ApplicationTaxonomyEntry, payload.canonical_entry_id) if payload.canonical_entry_id else None
        if canonical is None or canonical.status not in {"official", "approved"} or canonical.level != row.level:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose a canonical entry at the same level")
        row.status = "merged"
        row.canonical_entry_id = canonical.id
    elif payload.action == "edit":
        if payload.label:
            row.label = payload.label.strip()
            row.normalized_label = _normalize_label(row.label)
        if payload.code:
            if row.level == 6 and len(payload.code) != 6:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Activity codes must contain six digits")
            row.code = payload.code
        row.status = "approved"
    else:
        row.status = "approved" if payload.action == "approve" else "rejected"
    if row.status == "approved":
        matches = [ApplicationTaxonomyEntry.level == row.level, ApplicationTaxonomyEntry.id != row.id]
        duplicate_terms = [ApplicationTaxonomyEntry.normalized_label == row.normalized_label]
        if row.code:
            duplicate_terms.append(ApplicationTaxonomyEntry.code == row.code)
        duplicate = (
            await db.execute(
                select(ApplicationTaxonomyEntry).where(
                    *matches,
                    ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
                    or_(*duplicate_terms),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if duplicate:
            row.status = "merged"
            row.canonical_entry_id = duplicate.id
    row.reviewed_by_user_id = user.id
    row.reviewed_at = datetime.now(UTC)
    row.review_note = payload.note
    if row.originating_profile_id:
        origin = await db.get(ApplicationProfile, row.originating_profile_id)
        if origin:
            await profiles.log_profile_action(
                db,
                origin,
                user,
                "taxonomy.review",
                f"{payload.action.title()} taxonomy contribution {row.label}",
                target_type="taxonomy",
                target_id=row.id,
                metadata={
                    "action": payload.action,
                    "status": row.status,
                    "canonical_entry_id": str(row.canonical_entry_id) if row.canonical_entry_id else None,
                    "note": payload.note,
                },
            )
    await db.commit()
    await db.refresh(row)
    return _taxonomy_read(row)


@router.get("/funding-categories", response_model=list[FundingCategoryRead])
async def list_funding_categories(
    user: CurrentUser, db: AsyncSession = Depends(get_db), vertical: str | None = None, q: str = ""
) -> list[FundingCategoryRead]:
    stmt = select(FundingCategory).where(FundingCategory.status.in_(["active", "needs_configuration"]))
    if vertical:
        stmt = stmt.where(FundingCategory.vertical == vertical)
    if q.strip():
        stmt = stmt.where(FundingCategory.label.ilike(f"%{q.strip()}%"))
    rows = list((await db.execute(stmt.order_by(FundingCategory.label.asc()).limit(100))).scalars().all())
    return [FundingCategoryRead(id=row.id, vertical=row.vertical, slug=row.slug, label=row.label, status=row.status, is_system=row.is_system) for row in rows]


@router.post("/funding-categories", response_model=FundingCategoryRead, status_code=status.HTTP_201_CREATED)
async def create_funding_category(
    payload: FundingCategoryCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FundingCategoryRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may create funding categories")
    slug = _slug(payload.label)
    existing = (await db.execute(select(FundingCategory).where(FundingCategory.vertical == payload.vertical, FundingCategory.slug == slug))).scalar_one_or_none()
    if existing:
        return FundingCategoryRead(id=existing.id, vertical=existing.vertical, slug=existing.slug, label=existing.label, status=existing.status, is_system=existing.is_system)
    row = FundingCategory(vertical=payload.vertical, slug=slug, label=payload.label.strip(), status="needs_configuration", created_by_user_id=user.id, requirements={"template": "generic"})
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return FundingCategoryRead(id=row.id, vertical=row.vertical, slug=row.slug, label=row.label, status=row.status, is_system=row.is_system)


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    return (forwarded.split(",", 1)[0].strip() if forwarded else request.client.host if request.client else None)


async def _profile_plaid_display_name(db: AsyncSession, profile: ApplicationProfile) -> str:
    if profile.dealer_id:
        dealer = await db.get(DealerBusiness, profile.dealer_id)
        if dealer:
            return dealer.legal_name or dealer.name
    if profile.intake_id:
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        if intake and intake.business_name:
            return intake.business_name
    return "Business bank account"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _credit_tier(score: int | None) -> str | None:
    return credit_links.tier_for(score)


def _require_profile_bank_client(profile: ApplicationProfile, user: User) -> None:
    """A bank authorization can only be performed by the owning client."""
    allowed = is_audit_client(user) if profile.dealer_id else is_funding_client(user)
    if not allowed:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "The client must complete this bank action from their own account or secure link",
        )


def _role_value(user: User) -> str:
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def _require_underwriting_actor(user: User) -> None:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Underwriting role required",
        )


def _can_review_manual_bank_evidence(user: User) -> bool:
    return user.role in {
        Role.SUPER_ADMIN,
        Role.REGIONAL_MANAGER,
        Role.BROKER,
        Role.LOAN_EXEC,
        Role.DEALER_PARTNER,
        Role.PROFESSIONAL_REFERRAL_PARTNER,
        Role.FIELD_REP,
    }


def _underwriting_read(
    profile: ApplicationProfile,
    *,
    source_kind: str | None = None,
    source_id: UUID | None = None,
    fee_cap_review: dict[str, object] | None = None,
    financing_projection: dict | None = None,
    display: dict | None = None,
) -> ApplicationUnderwritingRead:
    fee_cap_review = fee_cap_review or {}
    earnings = accepted_earnings(profile)
    return ApplicationUnderwritingRead(
        profile_id=profile.id,
        source_kind=source_kind,  # type: ignore[arg-type]
        source_id=source_id,
        loan_id=profile.loan_id,
        underwriting_status=profile.underwriting_status,  # type: ignore[arg-type]
        approved_amount=profile.underwriting_approved_amount,
        accepted_amount=profile.underwriting_accepted_amount,
        funded_amount=profile.underwriting_funded_amount,
        term_sheet_amount=profile.underwriting_term_sheet_amount,
        current_dscr=profile.underwriting_current_dscr,
        target_dscr=profile.underwriting_target_dscr,
        approved_dscr=profile.underwriting_approved_dscr,
        financing=financing_projection or {},
        close_outcome=profile.underwriting_close_outcome,
        reviewer_notes=profile.underwriting_notes,
        forecast_fee_points=profile.forecast_fee_points,
        origination_fee_points=profile.forecast_fee_points,
        forecast_consulting_fee=profile.forecast_consulting_fee,
        forecast_origination_earnings=optional_float(earnings.origination_earnings),
        forecast_consulting_earnings=optional_float(earnings.consulting_fee),
        forecast_earnings=optional_float(earnings.total),
        fee_economics=fee_projection(profile),
        projected_fee_economics=(display or {}).get("projected_fee_economics"),
        closing_milestone=(display or {}).get("closing_milestone"),
        estimated_close_date=profile.estimated_close_date,
        accepted_at=getattr(profile, "underwriting_accepted_at", None),
        accepted_terms_ref=getattr(profile, "accepted_terms_ref", None),
        qc_fee_cap_percent=fee_cap_review.get("qc_fee_cap_percent"),  # type: ignore[arg-type]
        qc_fee_review_required=bool(fee_cap_review.get("review_required")),
        qc_fee_review_reason=fee_cap_review.get("reason"),  # type: ignore[arg-type]
        fee_label=str(fee_cap_review.get("fee_label") or "QC origination/success fee"),
        updated_by_user_id=profile.underwriting_updated_by_user_id,
        updated_at=profile.underwriting_updated_at,
    )


async def _sync_profile_loan_stage(
    db: AsyncSession,
    profile: ApplicationProfile,
    user: User,
    status_value: str,
    *,
    note: str | None = None,
) -> Loan | None:
    target = UNDERWRITING_TO_LOAN_STAGE.get(status_value)
    if target is None or profile.loan_id is None:
        return None
    loan = await db.get(Loan, profile.loan_id)
    if loan is None:
        return None
    old = loan.stage
    old_value = _loan_stage_value(old)
    target_value = _loan_stage_value(target)
    if old_value == target_value:
        return loan
    loan.stage = target
    await log_activity(
        db,
        loan_id=loan.id,
        actor_id=user.id,
        actor_label=_role_value(user),
        kind="underwriting.stage_sync",
        summary=f"Underwriting lifecycle moved loan stage {old_value} -> {target_value}",
        payload={
            "profile_id": str(profile.id),
            "underwriting_status": status_value,
            "from": old_value,
            "to": target_value,
            "note": note,
        },
    )
    await mark_loan_dirty(db, loan.id)
    return loan


async def _owner_for_profile(
    db: AsyncSession, profile: ApplicationProfile, owner_id: UUID
) -> ApplicationOwner | DealerOwner:
    model = DealerOwner if profile.dealer_id else ApplicationOwner
    predicate = (
        DealerOwner.dealer_id == profile.dealer_id
        if profile.dealer_id
        else ApplicationOwner.profile_id == profile.id
    )
    active_predicate = (
        () if profile.dealer_id else (ApplicationOwner.archived_at.is_(None),)
    )
    owner = (
        await db.execute(
            select(model).where(model.id == owner_id, predicate, *active_predicate)
        )
    ).scalar_one_or_none()
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Owner not found for this file")
    return owner


async def _assert_unique_email(
    db: AsyncSession,
    profile: ApplicationProfile,
    email: str | None,
    *,
    exclude_id: UUID | None = None,
) -> None:
    email = profiles.normalized_email(email)
    if not email:
        return
    model = DealerOwner if profile.dealer_id else ApplicationOwner
    predicate = (
        DealerOwner.dealer_id == profile.dealer_id
        if profile.dealer_id
        else ApplicationOwner.profile_id == profile.id
    )
    active_predicate = (
        () if profile.dealer_id else (ApplicationOwner.archived_at.is_(None),)
    )
    stmt = select(model.id).where(
        predicate,
        *active_predicate,
        func.lower(model.email) == email,
    )
    if exclude_id:
        stmt = stmt.where(model.id != exclude_id)
    if (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Every owner must use a different personal email",
        )


@router.post("/resolve", response_model=ApplicationProfileRead)
async def resolve_application_profile(
    payload: ApplicationProfileResolve,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProfileRead:
    async def work():
        resolved = await profiles.resolve_profile(db, payload.source_kind, payload.source_id, user)
        await db.commit()
        return resolved

    profile = await retry_transient_conflicts(db, work, label="application-profiles/resolve")
    await db.refresh(profile)
    return await profiles.profile_read_for_actor(db, profile, user)


@router.get("/{profile_id}", response_model=ApplicationProfileRead)
async def get_application_profile(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationProfileRead:
    profile = await profiles.load_profile(db, profile_id, user, partner_scope=None)
    return await profiles.profile_read_for_actor(db, profile, user)


@router.get("/{profile_id}/business-ein", response_model=BusinessEinRead)
async def get_business_ein(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> BusinessEinRead:
    from app.services import business_ein

    return await business_ein.read(db, await profiles.load_profile(db, profile_id, user))


@router.patch("/{profile_id}/business-ein", response_model=BusinessEinRead)
async def patch_business_ein(
    profile_id: UUID, payload: BusinessEinPatch, user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> BusinessEinRead:
    _require_underwriting_actor(user)
    from app.services import business_ein

    result = await business_ein.save(db, await profiles.load_profile(db, profile_id, user), user, payload.ein)
    await db.commit()
    return result


@router.get("/{profile_id}/use-of-funds", response_model=UseOfFundsRead)
async def get_application_use_of_funds(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> UseOfFundsRead:
    from app.services.use_of_funds import EDIT_ROLES, read_budget

    profile = await profiles.load_profile(db, profile_id, user)
    return (await read_budget(db, profile)).model_copy(update={"can_edit": user.role in EDIT_ROLES})


@router.get("/{profile_id}/collateral", response_model=CollateralRead)
async def get_application_collateral(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> CollateralRead:
    from app.services import investor_collateral
    investor_collateral.require_staff(user)
    return await investor_collateral.read(db, await profiles.load_profile(db, profile_id, user), user)


@router.patch("/{profile_id}/collateral", response_model=CollateralRead)
async def patch_application_collateral(profile_id: UUID, payload: CollateralPatch, user: CurrentUser,
    db: AsyncSession = Depends(get_db)) -> CollateralRead:
    from app.services import investor_collateral
    investor_collateral.require_staff(user)
    result = await investor_collateral.update(db, await profiles.load_profile(db, profile_id, user), payload, user)
    await db.commit()
    return result


@router.get("/{profile_id}/deal-budget", response_model=DealBudgetRead)
async def get_application_deal_budget(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> DealBudgetRead:
    from app.services import deal_budget
    deal_budget.require_staff(user)
    return await deal_budget.read(db, await profiles.load_profile(db, profile_id, user), user)


@router.get("/{profile_id}/investor-returns", response_model=InvestorReturnsRead)
async def get_investor_returns(profile_id: UUID, user: CurrentUser, query: InvestorReturnsQuery = Depends(),
    db: AsyncSession = Depends(get_db)) -> InvestorReturnsRead:
    from app.services import deal_budget, investor_returns
    deal_budget.require_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    return InvestorReturnsRead(**await investor_returns.staff_projection(db, profile, query=query))


@router.post("/{profile_id}/investor-returns/preview", response_model=InvestorReturnsRead)
async def preview_investor_returns(profile_id: UUID, payload: DealBudgetPreview, user: CurrentUser,
    query: InvestorReturnsQuery = Depends(), db: AsyncSession = Depends(get_db)) -> InvestorReturnsRead:
    from app.services import deal_budget, investor_returns
    deal_budget.require_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    return InvestorReturnsRead(**await investor_returns.staff_projection(db, profile, query=query, preview=payload))


@router.patch("/{profile_id}/deal-budget", response_model=DealBudgetRead)
async def patch_application_deal_budget(profile_id: UUID, payload: DealBudgetPatch, user: CurrentUser,
    db: AsyncSession = Depends(get_db)) -> DealBudgetRead:
    from app.services import deal_budget
    deal_budget.require_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = await deal_budget.update(db, profile, payload, user)
    await capital_readiness.advisory_recompute_profiles(db, [profile], event_key=f"deal-budget:{profile.id}:{result.revision}")
    await db.commit()
    return result


@router.post("/{profile_id}/deal-budget/preview", response_model=DealBudgetRead)
async def preview_application_deal_budget(profile_id: UUID, payload: DealBudgetPreview, user: CurrentUser,
    db: AsyncSession = Depends(get_db)) -> DealBudgetRead:
    from app.services import deal_budget
    deal_budget.require_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    value = payload.model_dump(mode="json", exclude={"expected_revision", "loan", "financial_plan"})
    value["revision"] = payload.expected_revision
    return await deal_budget.read(db, profile, user, budget=value, loan=payload.loan.model_dump(mode="json") if payload.loan else None,
        financial_plan=payload.financial_plan)


@router.post("/{profile_id}/deal-budget/apply-principal", response_model=DealBudgetRead)
async def apply_application_deal_budget_principal(profile_id: UUID, payload: DealBudgetApply, user: CurrentUser,
    db: AsyncSession = Depends(get_db)) -> DealBudgetRead:
    from app.services import deal_budget
    deal_budget.require_staff(user)
    try:
        profile = await profiles.load_profile(db, profile_id, user)
        result = await deal_budget.apply_principal(db, profile, payload, user)
        await capital_readiness.advisory_recompute_profiles(db, [profile], event_key=f"deal-budget-principal:{profile.id}:{result.revision}")
        await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


@router.get("/{profile_id}/funding-request", response_model=FundingRequestRead)
async def get_application_funding_request(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> FundingRequestRead:
    from app.services.funding_requests import read_request

    return await read_request(db, await profiles.load_profile(db, profile_id, user), user=user)


@router.patch("/{profile_id}/funding-request", response_model=FundingRequestRead)
async def patch_application_funding_request(
    profile_id: UUID, payload: FundingRequestPatch, user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FundingRequestRead:
    from app.services.funding_requests import require_editor, update_request

    require_editor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = await update_request(db, profile, payload, user)
    await capital_readiness.advisory_recompute_profiles(
        db, [profile], event_key=f"funding-request:{profile.id}:{result.revision}",
    )
    await db.commit()
    return result


@router.patch("/{profile_id}/use-of-funds", response_model=UseOfFundsRead)
async def patch_application_use_of_funds(
    profile_id: UUID, payload: UseOfFundsPatch, user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> UseOfFundsRead:
    from app.services.use_of_funds import require_editor, update_budget

    require_editor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = await update_budget(db, profile, payload, user)
    await capital_readiness.advisory_recompute_profiles(
        db,
        [profile],
        event_key=f"use-of-funds:{profile.id}:{profile.use_of_funds_revision}",
    )
    await db.commit()
    return result


async def _underwriting_read_current(db, profile, **kwargs):
    from app.services.file_economics_projection import for_profile
    return _underwriting_read(profile, display=await for_profile(db, profile), **kwargs)


@router.get("/{profile_id}/underwriting", response_model=ApplicationUnderwritingRead)
async def get_application_underwriting(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    include_financing: bool = True,
) -> ApplicationUnderwritingRead:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    fee_cap_review = await funding_programs.qc_fee_cap_review_for_profile(db, profile)
    from app.services.financing_projection import read as read_financing

    # The file cockpit already owns the live financial query. Its lifecycle
    # header can opt out of rebuilding the same full cockpit in this request.
    financing = await read_financing(db, profile) if include_financing else None
    return await _underwriting_read_current(db, profile, fee_cap_review=fee_cap_review, financing_projection=financing)


@router.get("/{profile_id}/marketplace-publication", response_model=MarketplacePublicationRead)
async def get_marketplace_publication(profile_id: UUID, user: CurrentUser,
    db: AsyncSession = Depends(get_db)) -> MarketplacePublicationRead:
    """Scoped publication status without granting capital-admin privileges."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    from app.capital_partners.models import CpListing
    predicates = [CpListing.profile_id == profile.id]
    if getattr(profile, "loan_id", None):
        predicates.append(CpListing.loan_id == profile.loan_id)
    listing = (await db.execute(select(CpListing).where(or_(*predicates), CpListing.status != "withdrawn")
        .order_by(CpListing.created_at.desc()).limit(1))).scalar_one_or_none()
    return MarketplacePublicationRead(profile_id=profile.id, can_manage=user.role == Role.SUPER_ADMIN,
        listing={"id": listing.id, "ref": listing.ref, "name": listing.name, "status": listing.status,
            "published_at": listing.published_at} if listing else None)


@router.get("/{profile_id}/fee-pricing", response_model=FeePricingRead)
async def read_application_fee_pricing(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    from app.services.fee_pricing_policy import read

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    return await read(db, profile)


@router.patch("/{profile_id}/fee-pricing", response_model=FeePricingRead)
async def update_application_fee_pricing(profile_id: UUID, payload: FeePricingPatch, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    from app.services.deal_budget import sync_fee_pricing
    from app.services.fee_pricing_policy import read

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    await sync_fee_pricing(db, profile, payload, user)
    result = await read(db, profile)
    await db.commit()
    return result


@router.patch("/{profile_id}/underwriting", response_model=ApplicationUnderwritingRead)
async def update_application_underwriting(
    profile_id: UUID,
    payload: ApplicationUnderwritingPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationUnderwritingRead:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    changes = payload.model_dump(exclude_unset=True)
    from app.services.financing_projection import read as read_financing

    if not changes:
        fee_cap_review = await funding_programs.qc_fee_cap_review_for_profile(db, profile)
        return await _underwriting_read_current(db, profile, fee_cap_review=fee_cap_review, financing_projection=await read_financing(db, profile))
    from app.services.coverage_closing import guard_legacy_edit

    await guard_legacy_edit(db, profile, changes)
    await apply_underwriting_changes(db, profile, user, changes)
    # Validate the exact response before committing. A response-model error
    # must never report failure after the lifecycle change already persisted.
    fee_cap_review = await funding_programs.qc_fee_cap_review_for_profile(db, profile)
    result = await _underwriting_read_current(db, profile, fee_cap_review=fee_cap_review, financing_projection=await read_financing(db, profile))
    if "current_dscr" in changes:
        await capital_readiness.advisory_recompute_profiles(
            db,
            [profile],
            event_key=(
                f"underwriting-dscr:{profile.id}:"
                f"{profile.underwriting_updated_at.isoformat()}"
            ),
        )
    await db.commit()
    return result


async def apply_underwriting_changes(
    db: AsyncSession, profile: ApplicationProfile, user: User, changes: dict
) -> Loan | None:
    """Write underwriting fields, sync the loan stage and audit. Flushes; the caller commits.
    Shared by the PATCH above and the Production Package term sheet (write-through)."""
    now = datetime.now(UTC)
    fee_pricing = changes.pop("fee_pricing", None)
    if fee_pricing is not None:
        from app.services.deal_budget import sync_fee_pricing
        await sync_fee_pricing(db, profile, fee_pricing, user, loan_amount=changes.get("accepted_amount"),
            **({"term_sheet_amount": changes["term_sheet_amount"]} if "term_sheet_amount" in changes else {}))
    before_status = profile.underwriting_status
    before_notes = profile.underwriting_notes
    if "origination_fee_points" in changes:
        alias_value = changes.pop("origination_fee_points")
        changes.setdefault("forecast_fee_points", alias_value)
    if changes.get("forecast_fee_points") is not None:
        await funding_programs.enforce_qc_fee_cap_for_profile(
            db, profile, changes["forecast_fee_points"]
        )
    status_value = changes.get("underwriting_status")
    if status_value is not None:
        if status_value == "closed_won":
            from app.routers.ultraflex_application import require_closing_check

            await require_closing_check(db, profile)
        profile.underwriting_status = status_value
        if status_value == "closed_won":
            profile.underwriting_close_outcome = "won"
        elif status_value in {"closed_lost", "denied"}:
            profile.underwriting_close_outcome = status_value
        # Keep the AI Intake queue in lockstep with the canonical underwriting
        # lifecycle.  This is a status mirror only: loss/denial must not set the
        # bucket's explicit archive flag or remove any evidence.
        intake_id = getattr(profile, "intake_id", None)
        if intake_id is not None:
            intake = await db.get(PublicUnderwritingIntake, intake_id)
            if intake is not None:
                intake_lifecycle.sync_intake_from_underwriting(intake, status_value)
    if "approved_amount" in changes:
        profile.underwriting_approved_amount = changes["approved_amount"]
    elif (
        status_value in {"approved", "closed_won"}
        and profile.underwriting_term_sheet_amount is not None
    ):
        # Client terms are the source of truth for the offer amount. Promoting
        # the lifecycle must also populate the amount consumed by operator
        # queues and funding-file summaries, even when no legacy manual amount
        # field was edited.
        profile.underwriting_approved_amount = profile.underwriting_term_sheet_amount
        changes = {
            **changes,
            "approved_amount": float(profile.underwriting_term_sheet_amount),
        }
    if "accepted_amount" in changes:
        was_accepted = profile.underwriting_accepted_amount is not None
        profile.underwriting_accepted_amount = changes["accepted_amount"]
        if changes["accepted_amount"] is None:
            profile.underwriting_accepted_at = None
            profile.accepted_terms_ref = None
        elif not was_accepted or "accepted_terms_ref" in changes:
            profile.underwriting_accepted_at = now
    if (
        "accepted_terms_ref" in changes
        and changes.get("accepted_amount", profile.underwriting_accepted_amount) is not None
    ):
        profile.accepted_terms_ref = changes["accepted_terms_ref"]
    if "funded_amount" in changes:
        profile.underwriting_funded_amount = changes["funded_amount"]
    if "term_sheet_amount" in changes:
        profile.underwriting_term_sheet_amount = changes["term_sheet_amount"]
    if "current_dscr" in changes:
        profile.underwriting_current_dscr = changes["current_dscr"]
    if "target_dscr" in changes:
        profile.underwriting_target_dscr = changes["target_dscr"]
    if "approved_dscr" in changes:
        profile.underwriting_approved_dscr = changes["approved_dscr"]
    if "close_outcome" in changes:
        profile.underwriting_close_outcome = changes["close_outcome"]
    if "reviewer_notes" in changes:
        profile.underwriting_notes = changes["reviewer_notes"]
    if "forecast_fee_points" in changes:
        from app.services.deal_budget import sync_legacy_write
        await sync_legacy_write(db, profile, changes, user)
        profile.forecast_fee_points = changes["forecast_fee_points"]
    if "forecast_consulting_fee" in changes:
        if "forecast_fee_points" not in changes:
            from app.services.deal_budget import sync_legacy_write
            await sync_legacy_write(db, profile, changes, user)
        profile.forecast_consulting_fee = changes["forecast_consulting_fee"]
    if "estimated_close_date" in changes:
        profile.estimated_close_date = changes["estimated_close_date"]
    if getattr(profile, "deal_budget", None) and {"term_sheet_amount", "accepted_amount"}.intersection(changes):
        from app.services.deal_budget import enforce_origination_cap, snapshot
        from app.services.fee_economics import pricing_loan_amount
        await enforce_origination_cap(db, profile, snapshot(profile), pricing_loan_amount(profile))
    profile.underwriting_updated_by_user_id = user.id
    profile.underwriting_updated_at = now
    if status_value in {"closed_won", "closed_lost", "denied"}:
        await intake_retention.extend_application_profile_retention(
            db,
            profile,
            anchor=now,
        )

    loan = await _sync_profile_loan_stage(
        db,
        profile,
        user,
        profile.underwriting_status,
        note=profile.underwriting_notes,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "underwriting.updated",
        f"Updated underwriting lifecycle to {profile.underwriting_status.replace('_', ' ')}",
        target_type="loan" if loan else "application_profile",
        target_id=loan.id if loan else profile.id,
        metadata={
            "changes": {
                key: (
                    value.isoformat()
                    if hasattr(value, "isoformat")
                    else float(value)
                    if isinstance(value, Decimal)
                    else value
                )
                for key, value in changes.items()
            },
            "loan_id": str(loan.id) if loan else None,
            "loan_stage": _loan_stage_value(loan.stage) if loan else None,
        },
    )
    if profile.underwriting_status != before_status:
        await file_events.emit(
            db,
            profile=profile,
            kind="status.changed",
            visibility=file_events.VISIBILITY_CLIENT,
            title=underwriting_status_title(profile.underwriting_status),
            actor=user,
            target_type="application_profile",
            target_id=profile.id,
            meta={"from": before_status, "to": profile.underwriting_status},
        )
    if "reviewer_notes" in changes and profile.underwriting_notes != before_notes:
        await file_events.emit(
            db,
            profile=profile,
            kind="note.added",
            visibility=file_events.VISIBILITY_DESK,
            title="Reviewer notes updated",
            actor=user,
            target_type="application_profile",
            target_id=profile.id,
        )
    await db.flush()
    return loan


@router.get("/{profile_id}/program-readiness", response_model=ApplicationProgramReadiness)
async def get_application_program_readiness(
    profile_id: UUID,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)

    async def work():
        loaded = await profiles.load_profile(db, profile_id, user)
        computed = await application_programs.get_program_readiness(db, loaded)
        # The first read may pin an AI-selected playbook and materialize stable
        # requirement rows. Those writes are deterministic and idempotent, so
        # they are also safe to run again when a concurrent transaction won
        # the row locks first.
        await db.commit()
        return loaded, computed

    profile, readiness = await retry_transient_conflicts(db, work, label="program-readiness")
    from app.routers.application_collection import deliver_due_profile
    background_tasks.add_task(deliver_due_profile, profile.id)
    return readiness


@router.get("/{profile_id}/evidence-workspace", response_model=ApplicationEvidenceWorkspace)
async def get_application_evidence_workspace(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationEvidenceWorkspace:
    """One canonical snapshot for requirements, files, forms, and banking."""
    _require_underwriting_actor(user)

    async def work():
        loaded = await profiles.load_profile(db, profile_id, user)
        group = await profiles.ensure_supporting_document_group(db, loaded)
        computed = await application_programs.get_program_readiness(db, loaded)
        return loaded, group, computed

    profile, supporting, readiness = await retry_transient_conflicts(db, work, label="evidence-workspace")
    verification = await profiles.verification_state(db, profile)
    banking = await _application_bank_state(db, profile, include_statement_files=True)
    forms = await financial_forms_status(profile_id, user, db)
    evidence = await profiles.evidence_state(db, profile)
    for item in evidence.files:
        item.preview_url = profiles.evidence_preview_endpoint(profile.id, item.id)

    decisions_by_file: dict[UUID, set[str]] = {}
    for requirement in readiness.requirements:
        for item in requirement.evidence_files:
            decisions_by_file.setdefault(item.file_id, set()).add(item.ai_decision)

    analyzing = accepted = needs_attention = failed = skipped = 0
    for item in evidence.files:
        decisions = decisions_by_file.get(item.id, set())
        analysis_status = item.analysis_status
        if "processing" in decisions or analysis_status in {
            "pending",
            "queued",
            "processing",
            "running",
        }:
            analyzing += 1
        elif "failed" in decisions or analysis_status == "failed":
            failed += 1
        elif decisions.intersection({"needs_more", "rejected"}):
            needs_attention += 1
        elif "accepted" in decisions:
            accepted += 1
        elif analysis_status == "skipped":
            skipped += 1

    client_summary = await profiles.client_evidence_banking_summary(
        db,
        profile,
        readiness=readiness,
        verification=verification,
        banking=banking,
    )
    bucket = await db.get(Bucket, profile.primary_bucket_id) if profile.primary_bucket_id else None
    await db.commit()
    return ApplicationEvidenceWorkspace(
        profile_id=profile.id,
        primary_bucket_id=profile.primary_bucket_id,
        primary_bucket_name=bucket.name if bucket else None,
        program_readiness=readiness,
        verification=verification,
        banking=banking,
        bank_evidence=client_summary.bank_evidence,
        forms=forms,
        evidence=evidence,
        supporting_group=(
            SupportingDocumentGroupRead(
                id=supporting.id,
                bucket_id=supporting.bucket_id,
                name=supporting.name,
                description=supporting.description,
                required=False,
                allow_multiple_files=True,
                status=supporting.status,
                file_count=client_summary.supporting_file_count,
            )
            if supporting is not None
            else None
        ),
        processing=EvidenceProcessingSummary(
            total_files=evidence.total_files,
            analyzing_files=analyzing,
            accepted_files=accepted,
            needs_attention_files=needs_attention,
            failed_files=failed,
            skipped_files=skipped,
            has_processing=analyzing > 0,
        ),
        can_manage_evidence=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC},
        can_manage_plaid_settings=user.role == Role.SUPER_ADMIN,
        can_upload=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC},
    )


@router.patch("/{profile_id}/programs", response_model=ApplicationProgramReadiness)
async def update_application_programs(
    profile_id: UUID,
    payload: ApplicationProgramsPatch,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    before = [item.program_key for item in await application_programs.active_selections(db, profile.id)]
    fee_default_change = await application_programs.set_programs(db, profile, payload, user)
    readiness = await application_programs.get_program_readiness(db, profile)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "programs.returned_to_ai" if payload.return_to_ai else "programs.selected",
        "Returned program selection to published AI criteria"
        if payload.return_to_ai
        else "Updated selected funding programs",
        target_type="application_profile",
        target_id=profile.id,
        metadata={
            "before": before,
            "after": [item.program_key for item in readiness.selections],
            "selection_mode": readiness.selection_mode,
            "reason": payload.reason,
            "working_fee_default_change": fee_default_change,
        },
    )
    await db.commit()
    from app.routers.application_collection import deliver_due_profile
    background_tasks.add_task(deliver_due_profile, profile.id)
    return readiness


@router.patch(
    "/{profile_id}/requirements/{requirement_key}",
    response_model=ApplicationProgramReadiness,
)
async def update_application_requirement(
    profile_id: UUID,
    requirement_key: str,
    payload: ApplicationRequirementPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    await application_programs.patch_requirement(db, profile, requirement_key, payload, user)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        f"requirement.{payload.action}",
        f"Updated requirement {requirement_key.replace('_', ' ')}",
        target_type="application_requirement",
        metadata={
            "requirement_key": requirement_key,
            "action": payload.action,
            "evidence_file_id": str(payload.evidence_file_id) if payload.evidence_file_id else None,
            "evidence_file_ids": [str(file_id) for file_id in payload.evidence_file_ids],
            "program_keys": payload.program_keys,
            "all_programs": payload.all_programs,
            "reason": payload.reason,
        },
    )
    readiness = await application_programs.get_program_readiness(db, profile)
    await db.commit()
    return readiness


class RequirementCollectionCompletionWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: list[UUID] = Field(default_factory=list, max_length=100)
    reason: str = Field(default="Reviewed the linked evidence for this checklist item", min_length=1, max_length=2000)
    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str = Field(min_length=8, max_length=128)


@router.post("/{profile_id}/requirements/{requirement_key}/collection-completion", response_model=ApplicationProgramReadiness)
async def complete_application_requirement_collection(
    profile_id: UUID, requirement_key: str, payload: RequirementCollectionCompletionWrite,
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    from app.services.requirement_collection_completion import complete

    result = await complete(db, profile, requirement_key, payload, user)
    await db.commit()
    return result


@router.post("/{profile_id}/requirements/{requirement_key}/credit-review", response_model=ApplicationProgramReadiness)
async def review_linked_owner_credit(
    profile_id: UUID, requirement_key: str, payload: OwnerCreditRequirementReview,
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    from app.services.owner_credit_review import review_credit_requirement

    return await review_credit_requirement(db, profile, requirement_key, payload, user)


@router.post(
    "/{profile_id}/evidence/{file_id}/reanalyze",
    response_model=EvidenceReanalyzeResult,
)
async def reanalyze_application_evidence(
    profile_id: UUID,
    file_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> EvidenceReanalyzeResult:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    evidence = await profiles.evidence_state(db, profile)
    if file_id not in {item.id for item in evidence.files}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
    file = await db.get(BucketFile, file_id)
    if file is None or file.deleted_at is not None or file.status != "uploaded":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
    await bucket_ai.enqueue_file_analysis(db, file, force=True)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "requirement.evidence.reanalysis_requested",
        f"Queued AI reanalysis for {file.file_name}",
        target_type="bucket_file",
        target_id=file.id,
    )
    await db.commit()
    return EvidenceReanalyzeResult(file_id=file.id)


@router.post(
    "/{profile_id}/evidence/{file_id}/request-unlocked-copy",
    response_model=UnlockedCopyRequestResult,
)
async def request_unlocked_application_evidence(
    profile_id: UUID,
    file_id: UUID,
    payload: UnlockedCopyRequestCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> UnlockedCopyRequestResult:
    """Ask for a password-free replacement of a confirmed locked PDF."""

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    evidence = await profiles.evidence_state(db, profile)
    if file_id not in {item.id for item in evidence.files}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")

    # This source-file lock serializes the absent replacement-request lookup in
    # locked_file_requests. Locking only a row that may not exist would not
    # prevent two first clicks from creating duplicate checklist items.
    file = (
        await db.execute(
            select(BucketFile)
            .where(
                BucketFile.id == file_id,
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
    # Re-open the current bytes through the canonical extractor before acting.
    # This discovers direct uploads without an analysis and repairs legacy rows
    # that called any encrypted PDF password-protected even when empty-password
    # decryption succeeds. True locks stop before the AI model; readable cached
    # files remain cheap.
    analysis = await bucket_ai.analyze_bucket_file(db, file, force=False)
    if not locked_file_requests.is_password_protected_file(file, analysis):
        # Persist any corrected fingerprint/analysis produced by revalidation
        # even though the requested side effect is rejected.
        await db.commit()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "evidence_not_password_protected",
                "message": "This file is not currently confirmed as password-protected.",
            },
        )

    link = await _profile_room_link(db, profile)
    _require_usable_unlocked_copy_room(link)
    recipient = await missing_item_automation.optional_recipient_for_profile(db, profile, link)
    email_suppressed = bool(
        profile.client_id and await application_programs.email_is_suppressed(db, profile.client_id)
    )
    send_email = bool(
        payload.delivery_mode == "email_if_available" and recipient and not email_suppressed
    )

    async def require_email_delivery_permission() -> None:
        await _require_training_live_action(
            db,
            profile=profile,
            user=user,
            request=request,
            action="Request an unlocked evidence copy",
            provider="email",
            recipient=recipient,
            effect=f"Ask the client to replace password-protected {file.file_name}",
        )

    delivery_note = (
        "Created for secure-room link sharing without sending an email"
        if payload.delivery_mode == "room_link_only"
        else "Created without sending because the client has opted out of email"
        if email_suppressed
        else "Created without sending; no client email is available"
    )
    try:
        outcome = await locked_file_requests.request_unlocked_copy(
            db,
            profile=profile,
            file=file,
            analysis=analysis,
            link=link,
            recipient=recipient,
            user=user,
            send_email=send_email,
            delivery_note=delivery_note,
            retry_failed=payload.retry_failed,
            before_email_delivery=(require_email_delivery_permission if send_email else None),
        )
    except locked_file_requests.StaleUnlockedCopyRequest as exc:
        # Preserve canonical reanalysis of the clicked file, but never email a
        # deep link to an obsolete/hidden replacement task.
        await db.commit()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "stale_unlocked_copy_request",
                "message": str(exc),
            },
        ) from exc
    delivery = outcome.delivery
    if not outcome.deduplicated:
        await profiles.log_profile_action(
            db,
            profile,
            user,
            (
                "evidence.unlocked_copy_requested"
                if delivery.status in {"sent", "created"}
                else "evidence.unlocked_copy_request_failed"
            ),
            f"Unlocked-copy request for {file.file_name}: {delivery.detail}",
            target_type="bucket_file",
            target_id=file.id,
            metadata={
                "requested_document_id": str(outcome.requested_document.id),
                "delivery_id": str(delivery.id),
                "delivery_status": delivery.status,
                "channel": delivery.channel,
                "attempt_number": delivery.attempt_number,
                "analysis_id": str(analysis.id) if analysis else None,
            },
        )
        if delivery.attempt_number == 1:
            await file_events.emit(
                db,
                profile=profile,
                kind="document.requested",
                visibility=file_events.VISIBILITY_CLIENT,
                title=f"We asked for an unlocked copy of {file.file_name}",
                actor=user,
                target_type="requested_document",
                target_id=outcome.requested_document.id,
            )

    provider = delivery.provider_result if isinstance(delivery.provider_result, dict) else {}
    source_file_id = outcome.source_file_id or file.id
    result = UnlockedCopyRequestResult(
        source_file_id=source_file_id,
        requested_document_id=outcome.requested_document.id,
        request_status=outcome.requested_document.status,
        delivery_id=delivery.id,
        delivery_status=delivery.status,
        requested_at=outcome.requested_document.created_at,
        last_delivery_at=delivery.created_at,
        replacement_review_state=outcome.replacement_review_state,
        room_url=outcome.room_url,
        # On a deduplicated response the newly resolved profile recipient can
        # differ from the address on the durable delivery. Report only what
        # was actually used for that delivery.
        recipient_masked=_masked_recipient(
            delivery.channel, getattr(delivery, "recipient_email", None), None
        ),
        provider_accepted=bool(provider.get("accepted")),
        deduplicated=outcome.deduplicated,
    )
    await db.commit()
    return result


@router.patch(
    "/{profile_id}/requirements/{requirement_key}/evidence/{file_id}",
    response_model=ApplicationProgramReadiness,
)
async def override_application_requirement_evidence(
    profile_id: UUID,
    requirement_key: str,
    file_id: UUID,
    payload: EvidenceDecisionOverride,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    readiness = await application_programs.override_evidence_decision(
        db,
        profile=profile,
        requirement_key=requirement_key,
        file_id=file_id,
        payload=payload,
        user=user,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        f"requirement.evidence.{payload.decision}",
        f"Overrode AI evidence decision for {requirement_key.replace('_', ' ')}",
        target_type="bucket_file",
        target_id=file_id,
        metadata={
            "requirement_key": requirement_key,
            "decision": payload.decision,
            "reason_code": payload.reason_code,
            "reason": payload.reason,
        },
    )
    await db.commit()
    return readiness


@router.post(
    "/{profile_id}/requirements/ai-review",
    response_model=ApplicationRequirementAIReviewResult,
)
async def review_application_requirement_evidence(
    profile_id: UUID,
    payload: ApplicationRequirementAIReview,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationRequirementAIReviewResult:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = await application_programs.accept_high_confidence_ai_evidence(
        db,
        profile,
        payload.requirement_keys,
        user,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "requirement.ai_review_accepted",
        f"Accepted {result['verified_file_count']} high-confidence AI evidence match(es)",
        target_type="application_requirement",
        target_id=profile.id,
        metadata={
            "requirement_keys": payload.requirement_keys,
            "reviewed_file_count": result["reviewed_file_count"],
            "verified_file_count": result["verified_file_count"],
            "already_verified_count": result["already_verified_count"],
            "retained_for_staff_count": result["retained_for_staff_count"],
            "analysis_required_count": result["analysis_required_count"],
        },
    )
    await db.commit()
    return ApplicationRequirementAIReviewResult.model_validate(result)


@router.post(
    "/{profile_id}/requirements/{requirement_key}/reminders",
    response_model=RoomDeliveryReceipt,
)
async def send_application_requirement_reminder(
    profile_id: UUID,
    requirement_key: str,
    payload: ApplicationRequirementReminder,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomDeliveryReceipt:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    delivery = await missing_item_automation.send_requirement_email(
        db,
        profile=profile,
        requirement_key=requirement_key,
        user=user,
        initiation_source="staff_requirement_request",
        retry_failed=payload.retry_failed,
    )
    await db.commit()
    return _room_delivery_read(delivery)


@router.post(
    "/{profile_id}/requirements/batch-reminders",
    response_model=RoomDeliveryReceipt,
)
@router.post(
    "/{profile_id}/requirements/batch-request",
    response_model=RoomDeliveryReceipt,
)
async def send_application_requirement_batch_reminder(
    profile_id: UUID,
    payload: ApplicationRequirementBatchReminder,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomDeliveryReceipt:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    delivery = await missing_item_automation.send_requirements_email(
        db,
        profile=profile,
        requirement_keys=payload.requirement_keys,
        user=user,
        initiation_source="staff_requirement_batch_request",
        retry_failed=payload.retry_failed,
    )
    await db.commit()
    return _room_delivery_read(delivery)


@router.patch(
    "/{profile_id}/missing-item-automation",
    response_model=ApplicationProgramReadiness,
)
async def update_missing_item_automation(
    profile_id: UUID,
    payload: MissingItemAutomationPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    profile.missing_item_email_enabled = payload.enabled
    if payload.enabled:
        profile.missing_item_email_next_send_at = datetime.now(UTC)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "missing_item_automation.enabled" if payload.enabled else "missing_item_automation.disabled",
        f"{'Enabled' if payload.enabled else 'Disabled'} missing-item email automation",
        target_type="application_profile",
        target_id=profile.id,
    )
    readiness = await application_programs.get_program_readiness(db, profile)
    await db.commit()
    return readiness


def _masked_recipient(channel: str, email: str | None, phone: str | None) -> str | None:
    if channel == "email" and email and "@" in email:
        local, domain = email.split("@", 1)
        return f"{local[:2]}***@{domain}"
    if channel == "sms" and phone:
        digits = "".join(value for value in phone if value.isdigit())
        return f"***-***-{digits[-4:]}" if len(digits) >= 4 else "***"
    return None


def _room_delivery_read(row: ApplicationRoomDelivery) -> RoomDeliveryReceipt:
    provider = row.provider_result if isinstance(row.provider_result, dict) else {}
    return RoomDeliveryReceipt(
        id=row.id,
        requested_document_id=row.requested_document_id,
        action_kind=row.action_kind,
        channel=row.channel,
        recipient_masked=_masked_recipient(
            row.channel, row.recipient_email, row.recipient_phone
        ),
        status=row.status,
        detail=row.detail,
        provider_accepted=bool(provider.get("accepted")),
        initiation_source=row.initiation_source,
        attempt_number=row.attempt_number,
        scheduled_for=row.scheduled_for,
        created_at=row.created_at,
        requirement_keys=[str(key) for key in provider.get("requirement_keys") or []],
    )


async def _profile_room_link(
    db: AsyncSession, profile: ApplicationProfile
) -> BucketUploadLink:
    if profile.primary_bucket_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This file has no application room")
    # One resolver for "which link is the room" — see client_room.active_link.
    link = await client_room.active_link(db, profile.primary_bucket_id)
    if link is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This file has no active application room")
    return link


def _require_usable_unlocked_copy_room(link: BucketUploadLink) -> None:
    """Prevent sending a replacement request to a room the client cannot open."""

    now = datetime.now(UTC)
    expires_at = getattr(link, "expires_at", None)
    expired = bool(expires_at and expires_at <= now)
    consumed = bool(
        getattr(link, "completed_at", None) and not getattr(link, "allow_multiple_sessions", True)
    )
    if getattr(link, "status", "active") != "active" or expired or consumed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "application_room_unavailable",
                "message": (
                    "The application room is inactive, expired, or already completed. "
                    "Create or reactivate a room before requesting an unlocked copy."
                ),
            },
        )
    recovered_pin = (
        client_room.read_passcode(link)
        if getattr(link, "passcode_hash", None)
        and getattr(link, "encrypted_passcode", None)
        else None
    )
    if (
        recovered_pin is None
        or len(recovered_pin) != 6
        or not recovered_pin.isascii()
        or not recovered_pin.isdigit()
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "application_room_pin_required",
                "message": (
                    "Set or rotate the application-room PIN to a recoverable six-digit code "
                    "before requesting an unlocked copy."
                ),
            },
        )


def _room_url(link: BucketUploadLink, *, query: str | None = None) -> str:
    base = f"{get_settings().frontend_app_url.rstrip('/')}/buckets/request/{link.token}"
    return f"{base}?{query}" if query else base


async def _persist_room_delivery(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    requested_document_id: UUID | None,
    action_kind: str,
    channel: str,
    recipient_email: str | None,
    recipient_phone: str | None,
    status_value: str,
    detail: str,
    accepted: bool,
    user: User,
) -> ApplicationRoomDelivery:
    row = ApplicationRoomDelivery(
        profile_id=profile.id,
        bucket_id=profile.primary_bucket_id,
        requested_document_id=requested_document_id,
        action_kind=action_kind,
        channel=channel,
        recipient_email=recipient_email,
        recipient_phone=recipient_phone,
        status=status_value,
        detail=detail,
        provider_result={"accepted": accepted},
        created_by_user_id=user.id,
    )
    db.add(row)
    await db.flush()
    return row


async def _deliver_room_request(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    user: User,
    link: BucketUploadLink,
    action_kind: str,
    purpose: str,
    query: str,
    email: str | None,
    phone: str | None,
    send_email: bool,
    send_sms: bool,
    requested_document_id: UUID | None = None,
) -> list[ApplicationRoomDelivery]:
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    if user.role in {Role.BROKER, Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
        # A delegated preparer may remind this client, not forward a room
        # credential to an arbitrary recipient supplied by the browser.
        if send_email and (intake is None or profiles.normalized_email(email) != profiles.normalized_email(intake.email)):
            raise HTTPException(422, "Partner room delivery must use the client's email on this file")
        if send_sms and (intake is None or profiles.normalized_phone(phone) != profiles.normalized_phone(intake.phone)):
            raise HTTPException(422, "Partner room delivery must use the client's phone on this file")
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    business_name = _business_label(profile, intake, client)
    path = f"/buckets/request/{link.token}?{query}"
    rows: list[ApplicationRoomDelivery] = []
    if send_email:
        delivery = await consent_delivery.deliver_link_checked(
            db,
            channel="email",
            to_email=email,
            to_phone=None,
            business_name=business_name,
            purpose=purpose,
            path=path,
            rep_name=user.name,
            origin=get_settings().frontend_app_url,
        )
        rows.append(
            await _persist_room_delivery(
                db,
                profile=profile,
                requested_document_id=requested_document_id,
                action_kind=action_kind,
                channel="email",
                recipient_email=email,
                recipient_phone=None,
                status_value="sent" if delivery.email_ok else "failed",
                detail=delivery.detail,
                accepted=delivery.email_ok,
                user=user,
            )
        )
    if send_sms:
        delivery = await consent_delivery.deliver_link_checked(
            db,
            channel="sms",
            to_email=None,
            to_phone=phone,
            business_name=business_name,
            purpose=purpose,
            path=path,
            rep_name=user.name,
            origin=get_settings().frontend_app_url,
        )
        rows.append(
            await _persist_room_delivery(
                db,
                profile=profile,
                requested_document_id=requested_document_id,
                action_kind=action_kind,
                channel="sms",
                recipient_email=None,
                recipient_phone=phone,
                status_value="sent" if delivery.sms_ok else "failed",
                detail=delivery.detail,
                accepted=delivery.sms_ok,
                user=user,
            )
        )
    if not send_email and not send_sms:
        rows.append(
            await _persist_room_delivery(
                db,
                profile=profile,
                requested_document_id=requested_document_id,
                action_kind=action_kind,
                channel="none",
                recipient_email=email,
                recipient_phone=phone,
                status_value="created",
                detail="Created without sending",
                accepted=False,
                user=user,
            )
        )
    return rows


def _delivery_overall(rows: list[ApplicationRoomDelivery]) -> str:
    attempted = [row for row in rows if row.channel != "none"]
    if not attempted:
        return "created"
    sent = sum(row.status == "sent" for row in attempted)
    if sent == len(attempted):
        return "success"
    if sent:
        return "partial"
    return "failed"


@router.get("/{profile_id}/room/deliveries", response_model=list[RoomDeliveryReceipt])
async def list_application_room_deliveries(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> list[RoomDeliveryReceipt]:
    profile = await profiles.load_profile(db, profile_id, user)
    rows = list(
        (
            await db.execute(
                select(ApplicationRoomDelivery)
                .where(
                    or_(
                        ApplicationRoomDelivery.profile_id == profile.id,
                        ApplicationRoomDelivery.bucket_id == profile.primary_bucket_id,
                    )
                )
                .order_by(ApplicationRoomDelivery.created_at.desc())
                .limit(100)
            )
        ).scalars().all()
    )
    return [_room_delivery_read(row) for row in rows]


@router.post("/{profile_id}/room/pin/rotate", response_model=RoomRequestResult)
async def rotate_application_room_pin(
    profile_id: UUID,
    payload: RoomPinRotateRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomRequestResult:
    profile = await profiles.load_profile(db, profile_id, user, partner_scope=None)
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may rotate the room PIN")
    link = await _profile_room_link(db, profile)
    # One writer keeps the hash and the recoverable copy in step; assigning the
    # hash alone left staff reading a PIN that no longer opens the room.
    client_room._store_passcode(link, payload.secure_room_pin)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "room.pin_rotated",
        "Rotated the secure application-room PIN",
        target_type="upload_link",
        target_id=link.id,
    )
    await db.commit()
    return RoomRequestResult(room_url=_room_url(link), overall_status="created")


@router.post("/{profile_id}/room/requests", response_model=RoomRequestResult)
async def create_application_room_request(
    profile_id: UUID,
    payload: RoomRequestCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomRequestResult:
    profile = await profiles.load_profile(db, profile_id, user)
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may create room requests")
    link = await _profile_room_link(db, profile)
    email = profiles.normalized_email(str(payload.recipient_email) if payload.recipient_email else link.recipient_email)
    phone = profiles.normalized_phone(payload.recipient_phone)
    channels = ", ".join(
        channel
        for channel, enabled in (("email", payload.email_room_link), ("SMS", payload.sms_reminder))
        if enabled
    ) or "secure room only"
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Create document-room request",
        provider=channels,
        recipient=email or phone,
        effect=f"Request {payload.name.strip()} from the client",
    )
    from app.schemas.file_request import FileRequestItem
    from app.services import file_requests

    file_request_id = uuid4()
    states = await file_requests.create_batch(
        db, profile=profile, request_id=file_request_id,
        items=[FileRequestItem(document_type="other", name=payload.name.strip(), instructions=payload.instructions or "")], user=user,
    )
    requested = await db.get(BucketRequestedDocument, states[0].requested_document_id)
    requested.category = (payload.category or "Other").strip()
    requested.allow_multiple_files = payload.allow_multiple_files
    await file_events.emit(
        db,
        profile=profile,
        kind="document.requested",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"We asked for {requested.name}",
        actor=user,
        target_type="requested_document",
        target_id=requested.id,
    )
    # Commit the request/task before provider delivery so a channel failure
    # cannot erase what the client still needs to provide.
    await db.commit()
    rows = await _deliver_room_request(
        db,
        profile=profile,
        user=user,
        link=link,
        action_kind="document_request",
        purpose=f"provide {requested.name}",
        query=f"tab=todo&request={requested.id}",
        email=email,
        phone=phone,
        send_email=payload.email_room_link,
        send_sms=payload.sms_reminder,
        requested_document_id=requested.id,
    )
    overall = _delivery_overall(rows)
    for delivery in rows:
        delivery.provider_result = {**(delivery.provider_result or {}), "file_request_id": str(file_request_id),
                                    "requirement_keys": [state.requirement_key for state in states]}
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "room.document_requested",
        f"Requested {requested.name}; delivery {overall}",
        target_type="requested_document",
        target_id=requested.id,
        metadata={"delivery_status": overall, "channels": [row.channel for row in rows]},
    )
    await db.commit()
    return RoomRequestResult(
        requested_document_id=requested.id,
        room_url=_room_url(link, query=f"tab=todo&request={requested.id}"),
        overall_status=overall,
        deliveries=[_room_delivery_read(row) for row in rows],
    )


def _room_reminder_copy(purpose: str) -> tuple[str, str]:
    """Where the room opens and what the message asks, per kind of request.

    The bank connection is asked for by name and first — the owner: "plaid
    needs to be the first option available" — with the six-month upload as the
    fallback in the same sentence, so the client who cannot or will not connect
    still knows what to do. The sentence is dropped into the delivery
    template as "<rep> has asked you to <purpose> for <business>".
    """
    if purpose == "invitation":
        return "tab=application", "sign in to your secure room and complete your application"
    if purpose == "bank_connect":
        return (
            "tab=banking",
            "connect the business bank through Plaid (read-only) or upload six months of bank statements",
        )
    if purpose == "business_banking":
        return "tab=banking", "connect or upload business bank statements"
    if purpose == "use_of_funds":
        return "tab=budget", "complete the itemized business use-of-funds budget"
    return "tab=todo", "complete the requested application items"


@router.get("/{profile_id}/room/invitation", response_model=RoomInvitationStatus)
async def get_application_invitation_status(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomInvitationStatus:
    from app.services.invitation_access import client_has_signed_in

    profile = await profiles.load_profile(db, profile_id, user, partner_scope=None)
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may manage invitations")
    # Availability is an ordinary read state, not an instruction to provision
    # or restore a room. Keep the strict resolver for explicit write actions.
    link = await client_room.active_link(db, profile.primary_bucket_id) if profile.primary_bucket_id else None
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    email = profiles.normalized_email(intake.email if intake else link.recipient_email if link else None)
    signed_in = await client_has_signed_in(db, profile, link) if link else False
    room_available = link is not None and client_room.link_is_usable(link)
    unavailable_reason = None
    if not profile.primary_bucket_id:
        unavailable_reason = "This file has no application room."
    elif link is None:
        unavailable_reason = "This file has no active application room."
    elif not room_available:
        unavailable_reason = "This file's application room is expired or unavailable."
    return RoomInvitationStatus(
        can_resend=bool(email and room_available and not signed_in),
        client_has_signed_in=signed_in,
        recipient_email=email,
        room_available=room_available,
        unavailable_reason=unavailable_reason,
    )


@router.post("/{profile_id}/room/reminders", response_model=RoomRequestResult)
async def send_application_room_reminder(
    profile_id: UUID,
    payload: RoomReminderCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomRequestResult:
    profile = await profiles.load_profile(db, profile_id, user, partner_scope=None)
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may send room reminders")
    link = await _profile_room_link(db, profile)
    if payload.purpose == "invitation":
        from app.services.invitation_access import client_has_signed_in

        if not client_room.link_is_usable(link):
            raise HTTPException(status.HTTP_409_CONFLICT, "This file has no usable application room")
        # Serialize resend requests for this file, and recheck authentication
        # on the server even if a stale browser still shows the menu item.
        await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
        if await client_has_signed_in(db, profile, link):
            raise HTTPException(409, "This client has already signed in. Use a room reminder instead.")
        if payload.sms_reminder or not payload.email_room_link:
            raise HTTPException(422, "Invitation resends use email delivery")
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
        recipient = profiles.normalized_email(intake.email if intake else link.recipient_email)
        if not recipient:
            raise HTTPException(422, "Add the client's email before resending their invitation")
        if payload.recipient_email and profiles.normalized_email(str(payload.recipient_email)) != recipient:
            raise HTTPException(422, "The invitation must use the email on this file")
        payload = payload.model_copy(update={"recipient_email": recipient})
        recent = (await db.execute(select(ApplicationRoomDelivery.id).where(
            ApplicationRoomDelivery.profile_id == profile.id,
            ApplicationRoomDelivery.action_kind == "invitation_reminder",
            ApplicationRoomDelivery.channel == "email",
            ApplicationRoomDelivery.status == "sent",
            ApplicationRoomDelivery.created_at >= datetime.now(UTC) - timedelta(seconds=60),
        ).limit(1))).scalar_one_or_none()
        if recent is not None:
            raise HTTPException(429, "An invitation was just sent. Please wait a minute before resending.", headers={"Retry-After": "60"})
    if payload.purpose in {"use_of_funds", "bank_connect", "business_banking"} and not client_room.link_is_usable(link):
        raise HTTPException(status.HTTP_409_CONFLICT, "This file has no usable application room")
    query, purpose = _room_reminder_copy(payload.purpose)
    if payload.purpose in {"bank_connect", "business_banking"} and profile.intake_id:
        from app.services.blueprint_verification import mobile

        if mobile(await db.get(PublicUnderwritingIntake, profile.intake_id)):
            purpose = "connect the business bank through Plaid (read-only)"
    email = profiles.normalized_email(str(payload.recipient_email) if payload.recipient_email else link.recipient_email)
    phone = profiles.normalized_phone(payload.recipient_phone)
    channels = ", ".join(
        channel
        for channel, enabled in (("email", payload.email_room_link), ("SMS", payload.sms_reminder))
        if enabled
    ) or "secure room only"
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Send application-room reminder",
        provider=channels,
        recipient=email or phone,
        effect=purpose.capitalize(),
    )
    rows = await _deliver_room_request(
        db,
        profile=profile,
        user=user,
        link=link,
        action_kind=f"{payload.purpose}_reminder",
        purpose=purpose,
        query=query,
        email=email,
        phone=phone,
        send_email=payload.email_room_link,
        send_sms=payload.sms_reminder,
    )
    overall = _delivery_overall(rows)
    link_only = not payload.email_room_link and not payload.sms_reminder
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "room.link_created" if link_only else "room.reminder_sent",
        f"Prepared {payload.purpose.replace('_', ' ')} share link without sending" if link_only
        else f"Sent {payload.purpose.replace('_', ' ')} reminder; delivery {overall}",
        target_type="upload_link",
        target_id=link.id,
        metadata={"delivery_status": overall, "channels": [row.channel for row in rows]},
    )
    await db.commit()
    return RoomRequestResult(
        room_url=_room_url(link, query=query),
        overall_status=overall,
        deliveries=[_room_delivery_read(row) for row in rows],
    )


@router.get("/{profile_id}/extracted-facts", response_model=list[ExtractedFactRead])
async def list_extracted_facts(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[ExtractedFactRead]:
    profile = await profiles.load_profile(db, profile_id, user)
    rows = list((await db.execute(select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id,
    ).order_by(ApplicationExtractedFact.created_at.desc()))).scalars().all())
    return [_extracted_fact_read(row) for row in rows]


def _extracted_fact_read(fact: ApplicationExtractedFact) -> ExtractedFactRead:
    result = ExtractedFactRead.model_validate(fact, from_attributes=True)
    return result.model_copy(
        update={"canonical_field_key": canonical_field_key(fact.field_key)}
    )


async def _apply_reviewed_profile_fact(db, profile, user, canonical_key: str, raw) -> None:
    if raw in (None, ""):
        return
    value = str(raw).strip()
    if canonical_key == "naics_code":
        entry = (await db.execute(select(ApplicationTaxonomyEntry).where(
            ApplicationTaxonomyEntry.level == 6,
            ApplicationTaxonomyEntry.code == value,
            ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
        ).limit(1))).scalar_one_or_none()
        group = await db.get(ApplicationTaxonomyEntry, entry.parent_id) if entry else None
        sector = await db.get(ApplicationTaxonomyEntry, group.parent_id) if group else None
        if not entry or not group or not sector or group.level != 3 or sector.level != 2 or any(
            row.status not in {"official", "approved"} for row in (entry, group, sector)
        ):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This code is not in the approved industry catalog. Use Edit file classification to select or request the correct business activity.")
        before = _classification_dict(profile)
        profile.naics_code, profile.naics_label = entry.code, entry.label
        profile.activity_entry_id = entry.id
        profile.subindustry_entry_id, profile.subindustry = group.id, group.label
        profile.industry_entry_id, profile.industry = sector.id, sector.label
        profile.custom_industry = None
        profile.classification_revision = (profile.classification_revision or 0) + 1
        profile.classified_at = datetime.now(UTC)
        profile.classified_by_user_id = user.id
        profile.classification_provenance = {"source": "accepted_extracted_fact", "status": "canonical"}
        profile.classification_state = {"analysis_status": "stale", "previous": before, "current": _classification_dict(profile)}
        return
    identity_field = {"industry": "industry_entry_id", "subindustry": "subindustry_entry_id", "naics_label": "activity_entry_id"}.get(canonical_key)
    if identity_field and getattr(profile, identity_field, None):
        entry = await db.get(ApplicationTaxonomyEntry, getattr(profile, identity_field))
        if not entry or value.casefold() not in {entry.label.casefold(), str(entry.code).casefold()}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This suggestion conflicts with the selected business activity. Use Edit file classification to change the complete industry classification.")
        value = entry.label
    if canonical_key in {"funding_category", "entity_type", "industry", "subindustry", "naics_label"}:
        limit = profiles.profile_field_limit(canonical_key)
        if limit is not None and len(value) > limit:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"This suggestion is {len(value)} characters and the field holds {limit}. Use Edit file classification to enter it in fewer words.",
            )
        setattr(profile, canonical_key, value)


@router.post("/{profile_id}/extracted-facts/{fact_id}/review", response_model=ExtractedFactRead)
async def review_extracted_fact(
    profile_id: UUID,
    fact_id: UUID,
    payload: ExtractedFactReview,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ExtractedFactRead:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    # Serialize extraction capture, operator review, and draft finalization on
    # the same application row so a concurrent upload cannot reopen a field
    # after the operator has accepted it.
    await db.refresh(profile, with_for_update=True)
    fact_rows = list((await db.execute(select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id,
    ).with_for_update())).scalars().all())
    fact = next((row for row in fact_rows if row.id == fact_id), None)
    if fact is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Extracted fact not found")
    requested_status = "accepted" if payload.action == "accept" else "rejected"
    if fact.status != "suggested":
        if fact.status == requested_status:
            return _extracted_fact_read(fact)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This field suggestion was already resolved",
        )
    canonical_key = canonical_field_key(fact.field_key)
    if payload.action == "accept" and fact_review_group_key(fact) in accepted_review_group_keys(
        row for row in fact_rows if row.id != fact.id
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This field already has an accepted value",
        )
    if payload.action == "accept":
        raw = fact.value.get("value") if isinstance(fact.value, dict) else None
        await _apply_reviewed_profile_fact(db, profile, user, canonical_key, raw)
    reviewed_at = datetime.now(UTC)
    resolved = facts_resolved_by_review(fact_rows, fact, payload.action)
    for row in resolved:
        row.status = (
            requested_status
            if row.id == fact.id or payload.action == "reject"
            else "superseded"
        )
        row.reviewed_by_user_id = user.id
        row.reviewed_at = reviewed_at
    if not pending_review_group_keys(fact_rows):
        profile.extraction_reviewed_at = datetime.now(UTC)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        f"extraction.{requested_status}",
        f"{requested_status.title()} extracted {canonical_key}",
        target_type="extracted_fact",
        target_id=fact.id,
        metadata={
            "canonical_field_key": canonical_key,
            "resolved_suggestion_count": len(resolved),
        },
    )
    await db.flush()
    await capital_readiness.advisory_recompute_profiles(
        db,
        [profile],
        event_key=f"fact-review:{fact.id}:{requested_status}:{reviewed_at.isoformat()}",
    )
    await db.commit()
    await db.refresh(fact)
    return _extracted_fact_read(fact)


@router.post("/{profile_id}/finalize", response_model=ApplicationProfileRead)
async def finalize_application_draft(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationProfileRead:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    await db.refresh(profile, with_for_update=True)
    draft_status = await profiles.draft_analysis_status(db, profile)
    if draft_status.processing_file_count:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Wait for {draft_status.processing_file_count} file analysis job(s) to finish",
        )
    if draft_status.failed_file_count:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Retry or review {draft_status.failed_file_count} failed file analysis job(s)",
        )
    if draft_status.suggested_fact_count:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Review {draft_status.suggested_fact_count} extracted fact(s) before finalizing this file",
        )
    profile.is_draft = False
    profile.draft_finalized_at = datetime.now(UTC)
    profile.extraction_reviewed_at = profile.extraction_reviewed_at or datetime.now(UTC)
    await profiles.log_profile_action(db, profile, user, "draft.finalize", "Finalized the extracted application draft")
    await db.commit()
    await db.refresh(profile)
    return await profiles.profile_read_current(db, profile, include_economics=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC})


@router.post(
    "/{profile_id}/legal-hold",
    response_model=RetentionStatusRead,
)
async def apply_application_legal_hold(
    profile_id: UUID,
    payload: LegalHoldChange,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Super-admin role required")
    profile = await profiles.load_profile(db, profile_id, user)
    already_held = profile.legal_hold
    await retention_holds.set_legal_hold(
        db,
        profile,
        ApplicationProfile,
        enabled=True,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "retention.legal_hold.applied",
        ("Already held; " if already_held else "") + payload.reason.strip(),
        target_type="application_profile",
        target_id=profile.id,
    )
    await db.commit()
    await db.refresh(profile)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            profile,
            resource_type="application_profile",
        )
    )


@router.get(
    "/{profile_id}/retention",
    response_model=RetentionStatusRead,
)
async def get_application_retention_status(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    """Reload the application's effective, graph-wide retention status."""

    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Super-admin role required")
    profile = await profiles.load_profile(db, profile_id, user)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            profile,
            resource_type="application_profile",
        )
    )


@router.post(
    "/{profile_id}/legal-hold/release",
    response_model=RetentionStatusRead,
)
async def release_application_legal_hold(
    profile_id: UUID,
    payload: LegalHoldChange,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Super-admin role required")
    profile = await profiles.load_profile(db, profile_id, user)
    was_held = profile.legal_hold
    await retention_holds.set_legal_hold(
        db,
        profile,
        ApplicationProfile,
        enabled=False,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "retention.legal_hold.released",
        ("Was not held; " if not was_held else "") + payload.reason.strip(),
        target_type="application_profile",
        target_id=profile.id,
    )
    await db.commit()
    await db.refresh(profile)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            profile,
            resource_type="application_profile",
        )
    )


@router.get("/{profile_id}/draft-status", response_model=ApplicationDraftAnalysisStatus)
async def get_application_draft_status(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationDraftAnalysisStatus:
    profile = await profiles.load_profile(db, profile_id, user)
    return await profiles.draft_analysis_status(db, profile)


@router.post("/{profile_id}/draft", response_model=ApplicationProfileRead)
async def mark_application_draft(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationProfileRead:
    profile = await profiles.load_profile(db, profile_id, user)
    profile.is_draft = True
    profile.draft_finalized_at = None
    await profiles.log_profile_action(db, profile, user, "draft.start", "Started a resumable evidence-first application draft")
    await db.commit()
    await db.refresh(profile)
    return await profiles.profile_read_current(db, profile, include_economics=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC})


@router.get("/{profile_id}/intelligence", response_model=ApplicationIntelligenceRead)
async def get_application_intelligence(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationIntelligenceRead:
    profile = await profiles.load_profile(db, profile_id, user)
    return await profiles.intelligence_state(db, profile)


@router.get("/{profile_id}/financial-cockpit", response_model=FinancialCockpitRead)
async def get_financial_cockpit(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FinancialCockpitRead:
    """Every figure the file supports, read without a model: bank months,
    tax years, tracked expenses, debt service, DSCR and the net-profit
    conclusion, each naming its source."""
    profile = await profiles.load_profile(db, profile_id, user)
    from app.services.partner_client_authority import require_scope

    await require_scope(db, profile, user, "view_financial_documents")
    from app.services.financial_metric_review import redact_for_external

    return FinancialCockpitRead(**redact_for_external(await financial_cockpit.load_cockpit(db, profile), user))


@router.post("/{profile_id}/financial-cockpit/reread-statements", response_model=StatementRereadResult)
async def reread_financial_cockpit_statements(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> StatementRereadResult:
    """Queue every bank statement on the file for a fresh AI read, so
    statements analyzed before recurring payments were extracted carry them."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    targets = await financial_cockpit.reread_statements(db, profile)
    if targets:
        await profiles.log_profile_action(
            db,
            profile,
            user,
            "financial_cockpit.statements_reread",
            f"Queued {len(targets)} bank statement(s) for a fresh read",
            metadata={"file_ids": [str(file.id) for file in targets]},
        )
    await db.commit()
    return StatementRereadResult(queued=len(targets), file_ids=[file.id for file in targets])


@router.get("/{profile_id}/closing-stipulations", response_model=ClosingStipulationsRead)
async def get_closing_stipulations(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ClosingStipulationsRead:
    """Stipulations to close and the estimated close date, once the client has accepted."""
    profile = await profiles.load_profile(db, profile_id, user)
    return ClosingStipulationsRead(**await closing_stipulations.read(db, profile))


@router.put("/{profile_id}/closing-stipulations", response_model=ClosingStipulationsRead)
async def put_closing_stipulations(
    profile_id: UUID,
    payload: ClosingStipulationsWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ClosingStipulationsRead:
    """The list as the desk keeps it; an item left out is kept as waived."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    block = await closing_stipulations.write(
        db, profile, [item.model_dump() for item in payload.items], by=str(getattr(user, "id", "") or "") or None
    )
    await db.commit()
    return ClosingStipulationsRead(**block)


@router.post("/{profile_id}/closing-stipulations/seed", response_model=ClosingStipulationsRead)
async def seed_closing_stipulations(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ClosingStipulationsRead:
    """Add the conditions on the accepted terms as open stipulations, once each."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    block = await closing_stipulations.seed(db, profile, by=str(getattr(user, "id", "") or "") or None)
    await db.commit()
    return ClosingStipulationsRead(**block)


@router.get("/{profile_id}/financial-plan", response_model=FinancialPlanRead)
async def get_financial_plan(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> FinancialPlanRead:
    """The plan on the file with its evaluation and the levers that would raise coverage."""
    profile = await profiles.load_profile(db, profile_id, user)
    cockpit = await financial_cockpit.load_cockpit(db, profile)
    from app.services.financial_metric_review import redact_for_external
    cockpit = redact_for_external(cockpit, user)
    return FinancialPlanRead(profile_id=profile.id, obligations=cockpit["debt"]["obligations"], **cockpit["plan"])


@router.put("/{profile_id}/financial-plan", response_model=FinancialPlanRead)
async def put_financial_plan(
    profile_id: UUID, payload: FinancialPlanWrite, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FinancialPlanRead:
    """Save the plan: which obligations the new loan pays off, which payees are
    not operating spend, and the new payment. Coverage, the simulator, the
    offer and the debt service all re-read it."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    from app.services.application_terms import lock_profile_terms
    from app.services.financial_plan import validate_plan_write

    await lock_profile_terms(db, profile.id)
    await db.refresh(profile, attribute_names=["financial_plan", "deal_budget"])
    validate_plan_write(profile.financial_plan, payload)
    from app.services import deal_budget, financial_plan_budget
    financial_plan_budget.validate_write(deal_budget.snapshot(profile), payload.expected_deal_budget_revision,
        financial_plan_budget.loan_from_plan(payload.model_dump()))
    record = payload.model_dump(exclude={"expected_updated_at", "expected_deal_budget_revision"})
    from app.services.loan_dates import preserve_plan_dates
    record = preserve_plan_dates(record, profile.financial_plan, payload.model_fields_set)
    record["updated_at"] = datetime.now(UTC).isoformat()
    record["updated_by"] = str(user.id)
    profile.financial_plan = record
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "financial_plan.updated",
        f"Plan: {len(payload.retire)} obligation(s) paid off by the new loan, {len(payload.exclude)} payee(s) not operating spend"
        + (f", new payment {payload.new_payment_monthly:,.0f}/mo" if payload.new_payment_monthly else "")
        + (f", new loan {payload.new_loan_amount:,.0f} at {payload.new_loan_rate_pct or 0:g}% over {payload.new_loan_term_months or 0} months" if payload.new_loan_amount else ""),
        metadata={"retire": payload.retire, "exclude": payload.exclude},
    )
    await capital_readiness.advisory_recompute_profiles(
        db, [profile], event_key=f"financial-plan:{profile.id}:{record['updated_at']}",
    )
    await db.commit()
    cockpit = await financial_cockpit.load_cockpit(db, profile)
    return FinancialPlanRead(profile_id=profile.id, obligations=cockpit["debt"]["obligations"], **cockpit["plan"])


@router.get("/{profile_id}/bank-accounts", response_model=BankAccountsRead)
async def get_bank_accounts(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> BankAccountsRead:
    """The checking accounts the AI found on the statements and which ones count."""
    profile = await profiles.load_profile(db, profile_id, user)
    accounts = await financial_cockpit.bank_accounts_for_profile(db, profile)
    return BankAccountsRead(profile_id=profile.id, accounts=[BankAccountRead(**a) for a in accounts], counted=list(profile.counted_bank_accounts or []), aliases=dict(profile.bank_account_aliases or {}))


@router.put("/{profile_id}/bank-accounts", response_model=BankAccountsRead)
async def put_bank_accounts(
    profile_id: UUID, payload: BankAccountsWrite, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> BankAccountsRead:
    """Choose which checking accounts count toward the statement requirement
    and which the cockpit reads by default. An empty list means every account."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    if payload.aliases is not None:
        # Keys fold into the account they belong to; a canonical key never points elsewhere.
        aliases = {str(k): str(v) for k, v in payload.aliases.items() if k and v and k != v}
        for key in list(aliases):
            aliases[key] = financial_cockpit.resolve_alias(aliases[key], aliases)
        profile.bank_account_aliases = {k: v for k, v in aliases.items() if k != v}
    accounts = await financial_cockpit.bank_accounts_for_profile(db, profile)
    known = {a["key"] for a in accounts}
    # A counted key that was just folded into another account follows it.
    aliases = dict(profile.bank_account_aliases or {})
    payload.counted = list(
        dict.fromkeys(financial_cockpit.resolve_alias(key, aliases) for key in payload.counted)
    )
    unknown = [key for key in payload.counted if key not in known]
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown account: {', '.join(unknown)}")
    profile.counted_bank_accounts = list(dict.fromkeys(payload.counted))
    from app.services.funding_opportunities import advisory_mark_dirty

    await advisory_mark_dirty(db, profile.id, reason="counted_bank_accounts_updated")
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "bank_accounts.counted",
        "Counting every account" if not payload.counted else f"Counting {len(payload.counted)} account(s): {', '.join(a['label'] for a in accounts if a['key'] in set(payload.counted))}",
        metadata={"counted": profile.counted_bank_accounts},
    )
    await db.commit()
    accounts = await financial_cockpit.bank_accounts_for_profile(db, profile)
    return BankAccountsRead(profile_id=profile.id, accounts=[BankAccountRead(**a) for a in accounts], counted=list(profile.counted_bank_accounts or []), aliases=dict(profile.bank_account_aliases or {}))


@router.post("/{profile_id}/debt-schedule/adopt-document", response_model=FinancialCockpitRead)
async def adopt_uploaded_debt_schedule(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialCockpitRead:
    """The lines the AI read off the uploaded debt schedule become the file's
    own rows (origin admin), so the schedule, the coverage and the plan read
    them like a schedule the desk entered; the desk edits them from there."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    # One adoption at a time per file: a second click waits here and then
    # meets the "already has rows" check instead of writing the rows twice.
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    cockpit = await financial_cockpit.load_cockpit(db, profile)
    document = (cockpit.get("debt") or {}).get("document")
    rows = financial_statements.debt_rows_from_body(financial_statements.document_debts_as_body(document))
    if not rows:
        raise HTTPException(status.HTTP_409_CONFLICT, "The uploaded schedule has no lines the system could read.")
    existing = (cockpit.get("debt") or {}).get("rows") or []
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "The file already has schedule rows; edit those instead of adopting the upload again.")
    if managed is not None:
        from app.services.financial_version_selection import active_debt_schedule_rows
        if active_debt_schedule_rows(managed["body"]):
            raise HTTPException(409, "The working draft already has schedule rows; review those before adopting another upload")
        body = {**managed["body"], "debts": [*managed["body"].get("debts", []), *[
            {**row, "id": row.get("id") or str(uuid4()), "origin": "admin", "status": "active"} for row in rows
        ]]}
        result = await stage_legacy_body(db, profile, managed, body, actor=user)
        await db.commit()
        cockpit = await financial_cockpit.load_cockpit(db, profile)
        cockpit["debt"].update(draft_pending=True, draft_family_id=result["family_id"], draft_revision=result["draft"]["revision"])
        return FinancialCockpitRead(**cockpit)
    await financial_statements.save_debt_rows(db, profile, rows, origin="admin")
    await profiles.log_profile_action(
        db, profile, user, "financial_form.debt_schedule_adopted",
        f"Adopted {len(rows)} obligation(s) from the uploaded debt schedule onto the file's schedule",
    )
    await db.commit()
    return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))


@router.patch("/{profile_id}/debt-schedule/rows/{row_id}", response_model=FinancialCockpitRead)
async def patch_debt_schedule_row(
    profile_id: UUID,
    row_id: UUID,
    payload: DebtRowPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialCockpitRead:
    """Edit one schedule row in place: the per-month figure, balance and
    payoff, type, whether it counts in the DSCR, the statement payee it is
    linked to, or dismiss it. The coverage, the plan and the package read the
    row as edited; the row keeps its origin."""
    from app.dealer_os.models import DealerDebt

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    if managed is not None:
        from copy import deepcopy

        from app.services.financial_debt_actions import apply_debt_action
        body = deepcopy(managed["body"])
        raw = next((row for row in body.get("debts", []) if str(row.get("id")) == str(row_id)), None)
        if raw is None:
            raise HTTPException(404, "That schedule row is not in this financial draft")
        changes = payload.model_dump(exclude_unset=True)
        if "vendor_key" in changes:
            from app.services.debt_payee_links import link_payee
            await link_payee(db, profile, row_id, changes.pop("vendor_key"), actor=user)
        requested_status = changes.pop("status", None)
        if requested_status in {"dismissed", "deleted"}:
            body = apply_debt_action(body, {"op": "delete", "row_id": str(row_id)}, actor_id=str(user.id))
        elif requested_status == "active" and raw.get("status", "active") != "active":
            body = apply_debt_action(body, {"op": "restore", "row_id": str(row_id)}, actor_id=str(user.id))
        raw = next(row for row in body["debts"] if str(row["id"]) == str(row_id))
        raw.update({"debt_type" if key == "category" else key: value for key, value in changes.items()})
        if changes or requested_status:
            result = await stage_legacy_body(db, profile, managed, body, actor=user)
        else:
            result = managed
        await db.commit()
        cockpit = await financial_cockpit.load_cockpit(db, profile)
        cockpit["debt"].update(draft_pending=result["draft"]["dirty"], draft_family_id=result["family_id"], draft_revision=result["draft"]["revision"])
        return FinancialCockpitRead(**cockpit)
    row = (
        await db.execute(
            select(DealerDebt).where(DealerDebt.id == row_id, DealerDebt.profile_id == profile.id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That schedule row is not on this file.")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))
    changed = financial_statements.apply_debt_row_patch(row, changes)
    if changed:
        await db.flush()
        from app.services.funding_opportunities import advisory_mark_dirty

        await advisory_mark_dirty(db, profile.id, reason="debt_schedule_row_updated")
        await profiles.log_profile_action(
            db, profile, user, "financial_form.debt_schedule_row_edited",
            f"Edited {row.lender} on the business debt schedule ({', '.join(changed)})",
        )
        await db.commit()
    return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))


@router.get("/{profile_id}/debt-schedule/balance-dates")
async def read_debt_balance_dates(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """The file's balances with the day each is from, where that day came from, and
    a suggestion where an uploaded schedule states the same figure."""
    from app.services import debt_balance_dates

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    return await debt_balance_dates.read(db, profile)


@router.put("/{profile_id}/debt-schedule/balance-dates", response_model=FinancialCockpitRead)
async def set_debt_balance_dates(
    profile_id: UUID,
    payload: DebtBalanceDatesWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialCockpitRead:
    """Set the day one or more balances are from. The balances themselves, the
    working draft and the saved schedule are untouched: only the day each
    stated balance is carried forward from changes, like a payee link."""
    from app.services import debt_balance_dates, debt_outlook

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    changed = await debt_balance_dates.apply(db, profile, user, [(item.row_id, item.balance_as_of) for item in payload.dates])
    if changed:
        listed = "; ".join(f"{row.lender}: {row.balance_as_of:%b} {row.balance_as_of.day}, {row.balance_as_of.year}" for row in changed[:6])
        more = f"; and {len(changed) - 6} more" if len(changed) > 6 else ""
        await profiles.log_profile_action(
            db, profile, user, "financial_form.debt_balance_dated",
            f"Set the day {len(changed)} balance(s) on the debt schedule are from ({listed}{more})",
        )
        # The desk's list of paydowns reads a weekly reading; this file's is taken again now.
        await debt_outlook.refresh_profile(db, profile.id, actor=user)
        from app.services.funding_opportunities import advisory_mark_dirty

        await advisory_mark_dirty(db, profile.id, reason="debt_balance_date_updated")
        await db.commit()
    return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))


@router.post("/{profile_id}/debt-schedule/void", response_model=FinancialCockpitRead)
async def void_debt_schedule(
    profile_id: UUID,
    payload: DebtScheduleVoidWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialCockpitRead:
    """The desk declares the business carries no debt.

    Every file carries the debt schedule requirement; this is the one way it
    is set aside. It is the requirement engine's "not applicable" with the
    declaration as its reason, so the readiness, the room and the cockpit all
    read the same decision, and the restore route undoes it.
    """
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    if managed is not None:
        from app.services.financial_version_selection import active_debt_schedule_rows
        if active_debt_schedule_rows(managed["body"]):
            raise HTTPException(409, "Remove or reconcile the active obligations before declaring no outstanding debt")
        await stage_legacy_body(db, profile, managed, {**managed["body"], "no_debt": True}, actor=user, submit=True)
        await db.commit()
        return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))
    reason = (payload.reason or "").strip() or "No debt on the business"
    try:
        await application_programs.patch_requirement(
            db,
            profile,
            financial_cockpit.DEBT_SCHEDULE_REQUIREMENT,
            ApplicationRequirementPatch(
                action="not_applicable", reason=reason, all_programs=True, confirmed=True
            ),
            user,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "This file has no debt schedule requirement to void yet; open its readiness first",
            ) from exc
        raise
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "debt_schedule.voided",
        f"Voided the debt schedule: {reason}",
        target_type="financial_form",
        target_id=profile.id,
    )
    from app.services.funding_opportunities import advisory_mark_dirty

    await advisory_mark_dirty(db, profile.id, reason="debt_schedule_voided")
    await db.commit()
    return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))


@router.post("/{profile_id}/debt-schedule/restore", response_model=FinancialCockpitRead)
async def restore_debt_schedule(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FinancialCockpitRead:
    """The business does carry debt after all: the schedule is required again."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    if managed is not None:
        result = await stage_legacy_body(db, profile, managed, {**managed["body"], "no_debt": False}, actor=user)
        await db.commit()
        cockpit = await financial_cockpit.load_cockpit(db, profile)
        cockpit["debt"].update(draft_pending=True, draft_family_id=result["family_id"], draft_revision=result["draft"]["revision"])
        return FinancialCockpitRead(**cockpit)
    await application_programs.patch_requirement(
        db,
        profile,
        financial_cockpit.DEBT_SCHEDULE_REQUIREMENT,
        ApplicationRequirementPatch(
            action="restore", reason="The debt schedule is required again", confirmed=True
        ),
        user,
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "debt_schedule.restored",
        "Restored the debt schedule requirement",
        target_type="financial_form",
        target_id=profile.id,
    )
    from app.services.funding_opportunities import advisory_mark_dirty

    await advisory_mark_dirty(db, profile.id, reason="debt_schedule_restored")
    await db.commit()
    return FinancialCockpitRead(**await financial_cockpit.load_cockpit(db, profile))


@router.get("/{profile_id}/debt-schedule/review", response_model=DebtScheduleReviewRead)
async def get_debt_schedule_review(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> DebtScheduleReviewRead:
    """Every line the file's debt schedule could carry: what the AI read off the
    uploaded schedule and the rows already on the file, so the desk can take off
    what is not a loan and answer the interest rate, the amount originally
    approved and the balance. Staff only, like the rest of the schedule."""
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    review = await debt_schedule_review.read_review(db, profile)
    review["filed"] = await _debt_schedule_filed(db, profile)
    return DebtScheduleReviewRead(**review)


@router.post("/{profile_id}/debt-schedule/review", response_model=DebtScheduleReviewResult)
async def apply_debt_schedule_review(
    profile_id: UUID,
    payload: DebtScheduleReviewWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DebtScheduleReviewResult:
    """Save the desk's decisions on the lines: the ones kept become (or update)
    the file's schedule rows with the answers given, the ones taken off are
    dismissed (kept as history, never deleted) so they do not return.

    With `file_as_schedule` the saved rows are also filed as the debt schedule on
    the checklist, the way the desk's own submit files it (one PDF per slot,
    refreshed in place). The rows are saved either way; a schedule still missing
    answers is not filed, and the answer says why in the form's own words."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    # One review at a time per file: a second click waits here and then
    # meets the rows the first one wrote instead of adding them twice.
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    saved = await debt_schedule_review.apply_review(db, profile, user, payload.lines, workspace_draft=managed) if managed is not None else await debt_schedule_review.apply_review(db, profile, user, payload.lines)
    kept = [line.lender for line in payload.lines if line.keep]
    taken_off = [line.lender for line in payload.lines if not line.keep]
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "financial_form.debt_schedule_reviewed",
        f"Reviewed the debt schedule lines: kept {saved['kept']}, took off {len(taken_off)}"
        f" ({saved['added']} added, {saved['updated']} corrected, {saved['restored']} put back)",
        target_type="financial_form",
        target_id=profile.id,
        metadata={"saved": saved, "kept": kept[:40], "removed": taken_off[:40]},
    )
    filed, filing_problem = False, None
    if payload.file_as_schedule:
        filed, filing_problem = await _file_schedule_from_rows(db, profile, user)
        if filed:
            await profiles.log_profile_action(
                db,
                profile,
                user,
                "financial_form.debt_schedule_filed",
                "Filed the reviewed debt schedule as the schedule on the checklist",
                target_type="financial_form",
                target_id=profile.id,
            )
    await db.commit()
    if not filed and managed is None:
        # A schedule filed earlier stays current with the rows: the same refresh
        # the form's draft saves queue (a no-op while nothing was ever filed).
        await drafted_forms.enqueue_form_refresh(
            db, profile, "debt_schedule", actor_name=user.name or user.email, actor_email=user.email
        )
    review = await debt_schedule_review.read_review(db, profile)
    review["filed"] = await _debt_schedule_filed(db, profile)
    return DebtScheduleReviewResult(
        review=DebtScheduleReviewRead(**review),
        saved=DebtScheduleReviewSaved(**saved),
        filed=filed,
        filing_problem=filing_problem,
    )


@router.get("/{profile_id}/advances", response_model=AdvancesRead)
async def get_advances(profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> AdvancesRead:
    """The merchant cash advances on the file's debt schedule, whoever wrote them."""
    profile = await profiles.load_profile(db, profile_id, user)
    rows = await mca_advances.advance_rows(db, profile)
    return AdvancesRead(profile_id=profile.id, rows=[AdvanceRead(**mca_advances.advance_read(row)) for row in rows])


@router.put("/{profile_id}/advances", response_model=AdvancesRead)
async def put_advances(
    profile_id: UUID, payload: AdvancesWrite, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> AdvancesRead:
    """Record the advances the client described (verbally or otherwise) as the
    desk's rows on the debt schedule; the client's typed terms and the AI's
    draft rows are shown beside them and never overwritten."""
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    rows = await mca_advances.save_advances(db, profile, [row.model_dump() for row in payload.rows], actor=user)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "advances.recorded",
        f"Recorded {len(payload.rows)} advance(s) from the client's terms",
        metadata={"lenders": [row.lender for row in payload.rows][:20]},
    )
    await db.commit()
    return AdvancesRead(profile_id=profile.id, rows=[AdvanceRead(**mca_advances.advance_read(row)) for row in rows])


@router.post("/{profile_id}/bank-invitations", response_model=VerificationInvitationRead, status_code=status.HTTP_201_CREATED)
async def create_bank_verification_invitation(
    profile_id: UUID,
    payload: VerificationInvitationCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> VerificationInvitationRead:
    profile = await profiles.load_profile(db, profile_id, user)
    await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["bank_data"])
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may send a bank verification request")
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    email = profiles.normalized_email(str(payload.recipient_email) if payload.recipient_email else (intake.email if intake else None))
    phone = profiles.normalized_phone(payload.recipient_phone or (intake.phone if intake else None))
    if payload.channel == "email" and not email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A client email is required")
    if payload.channel == "sms" and not phone:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A consented client phone is required")
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Create bank-verification invitation",
        provider=payload.channel,
        recipient=email if payload.channel == "email" else phone,
        effect="Issue a live secure-bank verification request",
    )
    token = f"bank.{secrets.token_urlsafe(32)}"
    expires_at = datetime.now(UTC) + timedelta(days=7)
    row = ApplicationVerificationInvitation(
        profile_id=profile.id, token_hash=_hash_token(token), recipient_email=email, recipient_phone=phone,
        created_by_user_id=user.id, expires_at=expires_at,
    )
    db.add(row)
    await db.flush()
    path = f"/application-verification#t={token}"
    if payload.channel == "none":
        row.delivery_status = "created"
    else:
        delivery = await consent_delivery.deliver_link_checked(
            db, channel=payload.channel, to_email=email, to_phone=phone,
            business_name=_business_label(profile, intake, client),
            purpose="connect or upload business bank statements", path=path, rep_name=user.name,
        )
        row.delivery_status = "sent" if delivery.ok else "failed"
    await profiles.log_profile_action(db, profile, user, "bank.invitation", "Sent secure business-bank verification request", target_type="verification_invitation", target_id=row.id, metadata={"channel": payload.channel, "expires_at": expires_at.isoformat()})
    await db.commit()
    await db.refresh(row)
    return VerificationInvitationRead(id=row.id, path=path, token=token, delivery_status=row.delivery_status, expires_at=row.expires_at)


@router.get("/{profile_id}/owners", response_model=list[FileOwnerRead])
async def list_application_owners(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[FileOwnerRead]:
    profile = await profiles.load_profile(db, profile_id, user)
    return await profiles.owner_reads_current(db, profile)


@router.post(
    "/{profile_id}/owners",
    response_model=FileOwnerRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_application_owner(
    profile_id: UUID,
    payload: FileOwnerCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    profile = await profiles.load_profile(db, profile_id, user)
    await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
    existing = await profiles.owner_rows(db, profile)
    if len(existing) >= profiles.MAX_OWNERS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A file may contain at most five owners")
    await _assert_unique_email(db, profile, str(payload.email) if payload.email else None)
    if payload.is_primary and any(owner.is_primary for owner in existing):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This file already has a primary owner")
    values = payload.model_dump()
    values["email"] = profiles.normalized_email(str(payload.email) if payload.email else None)
    model = DealerOwner if profile.dealer_id else ApplicationOwner
    row = model(**({"dealer_id": profile.dealer_id} if profile.dealer_id else {"profile_id": profile.id}), **values)
    db.add(row)
    await db.flush()
    await profiles.log_profile_action(
        db, profile, user, "owner.create", f"Added owner {row.full_name}", target_type="owner", target_id=row.id,
        metadata={"ownership_pct": float(row.ownership_pct or 0)},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Owner conflicts with an existing row") from exc
    await db.refresh(row)
    return await profiles.owner_read_current(db, profile, row)


def _validate_owner_name_edit(owner, patch: dict) -> None:
    if {"first_name", "last_name"}.intersection(patch) and not person_names.is_person_name_pair(
        patch.get("first_name", owner.first_name), patch.get("last_name", owner.last_name)
    ):
        raise HTTPException(422, "Enter the owner's real first and last name together.")


def _require_named_owner(owner) -> None:
    if not person_names.owner_has_person_name(owner):
        raise HTTPException(422, "Correct the owner's first and last name before continuing.")


@router.patch("/{profile_id}/owners/{owner_id}", response_model=FileOwnerRead)
async def update_application_owner(
    profile_id: UUID,
    owner_id: UUID,
    payload: FileOwnerPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    profile = await profiles.load_profile(db, profile_id, user)
    # Serialize owner edits per file so concurrent autosaves cannot pass the
    # same uniqueness check and then race each other at commit.
    await db.execute(
        select(ApplicationProfile.id)
        .where(ApplicationProfile.id == profile.id)
        .with_for_update()
    )
    owner = await _owner_for_profile(db, profile, owner_id)
    patch = payload.model_dump(exclude_unset=True)
    if not patch:
        return await profiles.owner_read_current(db, profile, owner)
    _validate_owner_name_edit(owner, patch)
    if "email" in patch:
        patch["email"] = profiles.normalized_email(str(patch["email"]) if patch["email"] else None)
        await _assert_unique_email(db, profile, patch["email"], exclude_id=owner.id)
    before = {key: getattr(owner, key) for key in patch}
    for key, value in patch.items():
        setattr(owner, key, value)
    await profiles.log_profile_action(
        db, profile, user, "owner.update", f"Updated owner {owner.full_name}", target_type="owner", target_id=owner.id,
        metadata={"before": {k: str(v) if v is not None else None for k, v in before.items()}, "after": {k: str(v) if v is not None else None for k, v in patch.items()}},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Owner conflicts with an existing row; refresh the owner list and try again",
        ) from exc
    await db.refresh(owner)
    return await profiles.owner_read_current(db, profile, owner)


@router.post("/{profile_id}/owners/{owner_id}/review", response_model=FileOwnerRead)
async def review_imported_owner(
    profile_id: UUID, owner_id: UUID, payload: FileOwnerReview,
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    from app.services.owner_credit_review import confirm_owner

    return await confirm_owner(db, profile, owner_id, payload, user)


@router.delete("/{profile_id}/owners/{owner_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_application_owner(
    profile_id: UUID,
    owner_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    profile = await profiles.load_profile(db, profile_id, user)
    owner = await _owner_for_profile(db, profile, owner_id)
    # A pending invite is not credit history for an application-owned row: the
    # soft archive below revokes its token while retaining the invitation audit
    # timestamps. Dealer owners keep their established hard-delete semantics.
    removal_is_blocked = owner.credit_pulled_at is not None or owner.credit_pull_id is not None
    if not isinstance(owner, ApplicationOwner):
        removal_is_blocked = removal_is_blocked or owner.invite_sent_at is not None
    if removal_is_blocked:
        raise HTTPException(status.HTTP_409_CONFLICT, "This owner has credit history and cannot be deleted")
    name = owner.full_name
    if isinstance(owner, ApplicationOwner):
        owner.archived_at = datetime.now(UTC)
        owner.archived_by_user_id = user.id
        owner.archive_reason = "removed_by_staff"
        owner.invite_token_hash = None
    else:
        await db.delete(owner)
    await profiles.log_profile_action(
        db, profile, user, "owner.delete", f"Removed owner {name}", target_type="owner", target_id=owner_id,
    )
    await db.commit()


@router.get("/{profile_id}/verification", response_model=FileOwnerRequirementState)
async def get_application_verification(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FileOwnerRequirementState:
    async def work() -> FileOwnerRequirementState:
        profile = await profiles.load_profile(db, profile_id, user)
        return await profiles.verification_state(db, profile)

    return await retry_transient_conflicts(db, work, label="verification")


def _business_label(profile: ApplicationProfile, intake: PublicUnderwritingIntake | None, client: Client | None) -> str:
    return (intake.business_name if intake else None) or (client.name if client else None) or "your application"


async def _mint_credit_invite(
    db: AsyncSession,
    profile: ApplicationProfile,
    owner: ApplicationOwner | DealerOwner,
    user: CurrentUser,
    channel: str,
    request: Request,
) -> FileCreditInviteRead:
    from app.services.owner_credit_review import lock_review_sources

    current_owners = await lock_review_sources(db, profile)
    owner = next((row for row in current_owners if row.id == owner.id), None)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Owner not found")
    _require_named_owner(owner)
    if owner.credit_pull_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A credit report is already linked to this owner. Review or import the existing report instead of sending another authorization.")
    await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["credit_data"], capability="credit_pull")
    verification = await profiles.verification_state(db, profile)
    if not verification.ownership_complete:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, " ".join(verification.ownership_blockers))
    if not owner.credit_required:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Credit authorization is required only for owners with 20% or more ownership")
    if not profiles.normalized_email(owner.email) or not profiles.normalized_phone(owner.phone):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This owner needs a personal email and valid phone before credit authorization can be sent")
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Create owner credit invitation",
        provider=channel,
        recipient=owner.email if channel == "email" else owner.phone,
        effect=f"Issue a live credit-authorization link for {owner.full_name}",
    )
    if profile.dealer_id:
        from app.dealer_os.services import client_room

        dealer = await db.get(DealerBusiness, profile.dealer_id)
        await client_room.ensure_room(db, dealer)
    token = secrets.token_urlsafe(32)
    public_token = token if profile.dealer_id else f"app.{token}"
    owner.invite_token_hash = _hash_token(public_token)
    owner.invite_sent_at = datetime.now(UTC)
    owner.invite_opened_at = None
    await profiles.log_profile_action(
        db, profile, user, "owner.credit_invite", f"Created a private credit link for {owner.full_name}", target_type="owner", target_id=owner.id,
    )
    await db.commit()
    path = f"/credit-consent#t={public_token}"
    if channel == "none":
        return FileCreditInviteRead(owner_id=owner.id, owner_name=owner.full_name, token=public_token, path=path, delivered=True, channel="none", detail="Link created")
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    delivery = await consent_delivery.deliver_link_checked(
        db,
        channel=channel,
        to_email=owner.email,
        to_phone=owner.phone,
        business_name=_business_label(profile, intake, client),
        purpose="authorize a soft credit check",
        path=path,
        rep_name=user.name,
    )
    await profiles.log_profile_action(
        db, profile, user, "owner.credit_invite_delivery", delivery.detail, target_type="owner", target_id=owner.id,
        metadata={"delivered": delivery.ok, "channel": delivery.channel},
    )
    await db.commit()
    return FileCreditInviteRead(owner_id=owner.id, owner_name=owner.full_name, token=public_token, path=path, delivered=delivery.ok, channel=delivery.channel, detail=delivery.detail)


@router.post("/{profile_id}/owners/{owner_id}/credit-invite", response_model=FileCreditInviteRead)
async def create_owner_credit_invite(
    profile_id: UUID,
    owner_id: UUID,
    payload: FileCreditInviteRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FileCreditInviteRead:
    profile = await profiles.load_profile(db, profile_id, user)
    owner = await _owner_for_profile(db, profile, owner_id)
    return await _mint_credit_invite(db, profile, owner, user, payload.channel, request)


@router.post("/{profile_id}/owners/credit-invites", response_model=FileCreditInviteBatch)
async def create_pending_owner_credit_invites(
    profile_id: UUID,
    payload: FileCreditInviteRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FileCreditInviteBatch:
    profile = await profiles.load_profile(db, profile_id, user)
    verification = await profiles.verification_state(db, profile)
    if not verification.ownership_complete or not verification.owner_contact_complete:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Complete the 100% ownership schedule and every required owner's personal contacts before sending")
    owners = await profiles.owner_rows(db, profile)
    from app.services.credit_requirement_sync import current_owner_collections

    collections = await current_owner_collections(db, owners)
    selected_ids = set(payload.owner_ids) if payload.owner_ids is not None else None
    if selected_ids is not None and selected_ids.difference(owner.id for owner in owners):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Owner not found")
    items = []
    for owner in owners:
        if (owner.credit_required and owner.credit_pull_id is None
                and collections.get(str(owner.id), {}).get("status") == "missing"
                and (selected_ids is None or owner.id in selected_ids)):
            items.append(await _mint_credit_invite(db, profile, owner, user, payload.channel, request))
    return FileCreditInviteBatch(items=items)


async def _public_application_owner(db: AsyncSession, token: str) -> ApplicationOwner:
    if not token.startswith("app."):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This consent link is no longer valid")
    owner = (
        await db.execute(
            select(ApplicationOwner).where(
                ApplicationOwner.invite_token_hash == _hash_token(token),
                ApplicationOwner.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This consent link is no longer valid")
    profile = await db.get(ApplicationProfile, owner.profile_id)
    if profile is not None:
        await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["credit_data"], capability="credit_pull")
    return owner


def _application_owner_only(owner: ApplicationOwner | DealerOwner) -> ApplicationOwner:
    if isinstance(owner, DealerOwner):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Dealer OS owners carry their own credit flow; link pulls from the dealer room",
        )
    return owner


@router.get("/{profile_id}/owners/{owner_id}/credit-candidates", response_model=list[OwnerCreditCandidateRead])
async def list_owner_credit_candidates(
    profile_id: UUID, owner_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[OwnerCreditCandidateRead]:
    """Completed pulls that could be this owner's, most trustworthy first."""

    profile = await profiles.load_profile(db, profile_id, user)
    owner = _application_owner_only(await _owner_for_profile(db, profile, owner_id))
    _require_named_owner(owner)
    candidates = await credit_links.candidate_pulls(db, profile, owner)
    return [OwnerCreditCandidateRead(**candidate.read()) for candidate in candidates]


def _require_provider_catalog(user):
    if _role_value(user) not in ("super_admin", "loan_exec"):
        raise HTTPException(403, "The provider-wide credit catalog is restricted to authorized internal staff")


@router.get("/{profile_id}/owners/{owner_id}/provider-applicants")
async def provider_credit_applicants(profile_id: UUID, owner_id: UUID, user: CurrentUser,
    query: str = "", page: int = 1, archived: bool = False, db: AsyncSession = Depends(get_db)):
    from app.services import isoftpull_catalog
    from app.services.isoftpull_session import IsoftpullSessionError

    _require_provider_catalog(user)
    profile = await profiles.load_profile(db, profile_id, user)
    _require_named_owner(await _owner_for_profile(db, profile, owner_id))
    if not 1 <= page <= 10000 or len(query) > 120:
        raise HTTPException(422, "Invalid search or page")
    try:
        return await isoftpull_catalog.applicants(query, page, archived)
    except IsoftpullSessionError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/{profile_id}/owners/{owner_id}/provider-applicants/{applicant_id}/reports")
async def provider_existing_reports(profile_id: UUID, owner_id: UUID, applicant_id: str,
    user: CurrentUser, pull_type: str = "soft_pull", db: AsyncSession = Depends(get_db)):
    from app.services import isoftpull_catalog
    from app.services.isoftpull_session import IsoftpullSessionError

    _require_provider_catalog(user)
    profile = await profiles.load_profile(db, profile_id, user)
    _require_named_owner(await _owner_for_profile(db, profile, owner_id))
    try:
        rows, _ = await isoftpull_catalog.reports(applicant_id, pull_type)
        return {"items": rows}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except IsoftpullSessionError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/{profile_id}/owners/{owner_id}/provider-credit-link", response_model=FileOwnerRead)
async def link_provider_credit(profile_id: UUID, owner_id: UUID, payload: ProviderCreditLinkRequest,
    user: CurrentUser, db: AsyncSession = Depends(get_db)):
    from datetime import timedelta

    from app.constants import SOFT_PULL_VALIDITY_DAYS
    from app.services import credit_report_archive, isoftpull_catalog
    from app.services.isoftpull_session import IsoftpullSessionError

    _require_provider_catalog(user)
    profile = await profiles.load_profile(db, profile_id, user)
    owner = _application_owner_only(await _owner_for_profile(db, profile, owner_id))
    _require_named_owner(owner)
    if payload.confirm_identity is not True:
        raise HTTPException(422, "Confirm that the report belongs to this owner and you are authorized to use it for this file")
    if not profile.client_id:
        raise HTTPException(409, "Link a client to the application before importing credit")
    try:
        report_id = str(payload.report_id)
        parsed, html, pulled_at = await isoftpull_catalog.retrieve(payload.applicant_id, report_id, payload.pull_type)
    except ValueError as exc:
        raise HTTPException(422, "Invalid provider report selection") from exc
    except IsoftpullSessionError as exc:
        raise HTTPException(503, str(exc)) from exc
    # Serialize imports on this file, and reuse an already imported provider report.
    await db.execute(select(ApplicationProfile).where(ApplicationProfile.id == profile.id).with_for_update())
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(report_id, 0))))
    pull = await db.scalar(select(CreditPull).where(or_(
        CreditPull.bureau_response["provider_report_id"].astext == report_id,
        *(CreditPull.bureau_response["reports"][bureau]["link"].astext.endswith("/" + report_id) for bureau in ("transunion", "equifax", "experian")),
    )).limit(1))
    if pull is None:
        name = str(parsed.get("personal_info", {}).get("name") or "").strip().split()
        pull = CreditPull(client_id=profile.client_id, status="completed", legal_first_name=name[0] if name else None,
            legal_last_name=" ".join(name[1:]) if len(name) > 1 else None, fico=parsed.get("best_score"),
            pulled_at=pulled_at, expires_at=pulled_at + timedelta(days=SOFT_PULL_VALIDITY_DAYS),
            notes="Imported existing provider report; identity and authorized file use confirmed by staff",
            bureau_response={"provider_report_id": report_id, "provider_applicant_id": payload.applicant_id, "parsed_report": parsed,
                "provider_report_url": f"/client/reports/{report_id}"})
        db.add(pull)
        await db.flush()
        archive = credit_report_archive.archive_report_html(pull.id, html)
        if archive:
            pull.bureau_response = {**pull.bureau_response, "report_s3_key": archive}
    try:
        await credit_links.link_pull(db, profile, owner, pull, actor=user, how=credit_links.HOW_MANUAL)
    except credit_links.LinkConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    await db.commit()
    await db.refresh(owner)
    return await profiles.owner_read_current(db, profile, owner)


@router.post("/{profile_id}/owners/{owner_id}/credit-link", response_model=FileOwnerRead)
async def link_owner_credit(
    profile_id: UUID,
    owner_id: UUID,
    payload: OwnerCreditLinkRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    """Attach one completed pull to this owner by hand."""

    profile = await profiles.load_profile(db, profile_id, user)
    owner = _application_owner_only(await _owner_for_profile(db, profile, owner_id))
    _require_named_owner(owner)
    pull = await db.get(CreditPull, payload.pull_id)
    if pull is None or not credit_links.is_completed(pull):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That credit pull is not on record as completed")
    if profile.client_id and pull.client_id != profile.client_id and not payload.confirm_other_client:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "This pull was run for another client. Confirm it is the same person to link it.",
        )
    try:
        await credit_links.link_pull(db, profile, owner, pull, actor=user, how=credit_links.HOW_MANUAL)
    except credit_links.LinkConflict as conflict:
        raise HTTPException(status.HTTP_409_CONFLICT, str(conflict)) from conflict
    await db.commit()
    await db.refresh(owner)
    return await profiles.owner_read_current(db, profile, owner)


@router.delete("/{profile_id}/owners/{owner_id}/credit-link", response_model=FileOwnerRead)
async def unlink_owner_credit(
    profile_id: UUID, owner_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> FileOwnerRead:
    """The owner's credit step goes back to pending; the pull itself stays."""

    profile = await profiles.load_profile(db, profile_id, user)
    owner = _application_owner_only(await _owner_for_profile(db, profile, owner_id))
    if owner.credit_pull_id is None:
        return await profiles.owner_read_current(db, profile, owner)
    await credit_links.unlink_pull(db, profile, owner, actor=user)
    await db.commit()
    await db.refresh(owner)
    return await profiles.owner_read_current(db, profile, owner)


@router.get("/{profile_id}/owners/{owner_id}/credit-report")
async def owner_credit_report(
    profile_id: UUID, owner_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> dict:
    from app.services.credit_report_import import stored_report

    if _role_value(user) not in ("super_admin", "loan_exec", "broker"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operator-only")
    profile = await profiles.load_profile(db, profile_id, user)
    owner = await _owner_for_profile(db, profile, owner_id)
    pull = await db.get(CreditPull, owner.credit_pull_id) if owner.credit_pull_id else None
    if pull is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No linked credit pull")
    return {"owner": await profiles.owner_read_current(db, profile, owner), "report": stored_report(pull.bureau_response or {})}


@router.post("/{profile_id}/owners/{owner_id}/credit-report/import")
async def import_owner_credit_report(
    profile_id: UUID, owner_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> dict:
    from app.services.credit_report_import import ReportImportUnavailable, import_existing_report

    if _role_value(user) not in ("super_admin", "loan_exec", "broker"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operator-only")
    profile = await profiles.load_profile(db, profile_id, user)
    owner = await _owner_for_profile(db, profile, owner_id)
    pull = await db.get(CreditPull, owner.credit_pull_id) if owner.credit_pull_id else None
    if pull is None or not credit_links.is_completed(pull):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No completed linked credit pull")
    try:
        report = await import_existing_report(db, pull)
    except ReportImportUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await profiles.log_profile_action(
        db, profile, user, "owner.credit_report_imported", "Imported the existing credit report; no new inquiry",
        target_type="owner", target_id=owner.id, metadata={"pull_id": str(pull.id), "score": pull.fico},
    )
    await db.commit()
    await db.refresh(owner)
    return {"owner": await profiles.owner_read_current(db, profile, owner), "report": report}


@router.post("/{profile_id}/credit-links/auto", response_model=ProfileCreditLinkReport)
async def auto_link_profile_credit(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ProfileCreditLinkReport:
    """Link every owner on this file whose pull matches exactly; say who waits."""

    profile = await profiles.load_profile(db, profile_id, user)
    if profile.dealer_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Dealer OS files link credit from the dealer room")
    report = await credit_links.auto_link_profile(db, profile, actor=user, how=credit_links.HOW_SWEEP)
    await db.commit()
    return ProfileCreditLinkReport(**report)


@router.get("/public/credit-consent/{token}", response_model=PublicFileOwnerConsentRead)
async def public_application_credit_consent(
    token: str, db: AsyncSession = Depends(get_db)
) -> PublicFileOwnerConsentRead:
    owner = await _public_application_owner(db, token)
    _require_named_owner(owner)
    profile = await db.get(ApplicationProfile, owner.profile_id)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile and profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile and profile.client_id else None
    if owner.invite_opened_at is None:
        owner.invite_opened_at = datetime.now(UTC)
        await db.commit()
    fields_needed = [field for field in ("dob", "street", "city", "state", "zip") if not getattr(owner, field)]
    from app.services.credit_requirement_sync import current_owner_collections

    collection = (await current_owner_collections(db, [owner])).get(str(owner.id), {})
    return PublicFileOwnerConsentRead(
        first_name=owner.first_name,
        last_name=owner.last_name,
        last_initial=(owner.last_name or "")[:1],
        email=owner.email or "",
        phone=owner.phone or "",
        business_name=_business_label(profile, intake, client),
        fields_needed=fields_needed,
        completed=collection.get("status") == "collected",
    )


@router.post("/public/credit-consent/{token}", response_model=PublicFileOwnerConsentResult)
async def submit_public_application_credit_consent(
    token: str,
    payload: PublicFileOwnerConsentSubmit,
    db: AsyncSession = Depends(get_db),
) -> PublicFileOwnerConsentResult:
    if not token.startswith("app."):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This consent link is no longer valid")
    token_hash = _hash_token(token)
    claimed = (
        await db.execute(
            sa_update(ApplicationOwner)
            .where(
                ApplicationOwner.invite_token_hash == token_hash,
                ApplicationOwner.archived_at.is_(None),
            )
            .values(invite_token_hash=None)
            .returning(ApplicationOwner.id)
        )
    ).scalar_one_or_none()
    if claimed is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This consent link is no longer valid")
    owner = await db.get(ApplicationOwner, claimed)

    async def release() -> None:
        owner.invite_token_hash = token_hash
        await db.commit()

    if not payload.fcra_consent:
        await release()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "FCRA permissible-purpose consent is required")
    profile = await db.get(ApplicationProfile, owner.profile_id)
    if owner.credit_pull_id is not None:
        from app.services.credit_requirement_sync import current_owner_collections

        collection = (await current_owner_collections(db, [owner])).get(str(owner.id), {})
        if collection.get("status") == "collected":
            await db.commit()
            return PublicFileOwnerConsentResult(completed=True, credit_tier=credit_links.tier_for(collection.get("score")), credit_score_band=_score_band(collection.get("score")))
        await release()
        raise HTTPException(status.HTTP_409_CONFLICT, "An existing credit report is already linked and needs review. Contact your representative; no new credit check was run.")
    state = await profiles.verification_state(db, profile)
    if not state.ownership_complete or not owner.credit_required:
        await release()
        raise HTTPException(status.HTTP_409_CONFLICT, "The ownership schedule changed; contact your representative")
    first_name = payload.first_name.strip()
    last_name = payload.last_name.strip()
    email = profiles.normalized_email(str(payload.email))
    phone = profiles.normalized_phone(payload.phone)
    if not person_names.is_person_name_pair(first_name, last_name) or email is None or phone is None:
        await release()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Confirm your first name, last name, personal email, and valid phone number",
        )
    try:
        await _assert_unique_email(db, profile, email, exclude_id=owner.id)
    except HTTPException:
        await release()
        raise
    owner.first_name = first_name
    owner.last_name = last_name
    owner.email = email
    owner.phone = phone
    for field in ("dob", "street", "city", "state", "zip"):
        value = getattr(payload, field)
        if value is not None and not getattr(owner, field):
            setattr(owner, field, value)
    missing = [field for field in ("dob", "street", "city", "state", "zip") if not getattr(owner, field)]
    if missing:
        await release()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Complete these fields: {', '.join(missing)}")
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    if client is None:
        await release()
        raise HTTPException(status.HTTP_409_CONFLICT, "This application is not ready for a credit check")
    from app.services.credit_pull_core import (
        SoftPullApplicant,
        SoftPullDenied,
        SoftPullRateLimited,
        SoftPullUnavailable,
        SoftPullValidationError,
        pull_or_reuse,
    )

    try:
        pull, reused = await pull_or_reuse(
            db,
            client=client,
            applicant=SoftPullApplicant(
                legal_first_name=owner.first_name,
                legal_last_name=owner.last_name,
                dob=owner.dob,
                street=owner.street,
                city=owner.city,
                state=owner.state,
                zip=owner.zip,
                ssn=payload.ssn,
            ),
            email=owner.email,
        )
    except (SoftPullDenied, SoftPullRateLimited, SoftPullUnavailable, SoftPullValidationError):
        await db.rollback()
        owner = await db.get(ApplicationOwner, claimed)
        owner.invite_token_hash = token_hash
        await db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We could not complete the credit check right now; please try again shortly") from None
    await credit_links.link_pull(db, profile, owner, pull, how=credit_links.HOW_REUSED if reused else credit_links.HOW_SIGNATURE)
    await profiles.log_profile_action(db, profile, None, "owner.soft_pull", f"Credit returned for {owner.full_name}" + (" (a recent soft pull was reused)" if reused else ""), target_type="owner", target_id=owner.id, metadata={"tier": owner.credit_tier, "reused": reused})
    await db.commit()
    return PublicFileOwnerConsentResult(completed=True, credit_tier=owner.credit_tier, credit_score_band=_score_band(owner.credit_score))


def _score_band(score: int | None) -> str | None:
    if score is None:
        return None
    low = (score // 50) * 50
    return f"{low}-{low + 49}"


async def _application_consent_row(
    db: AsyncSession, profile_id: UUID
) -> ApplicationBankConsent | None:
    return await plaid_policy.application_consent(db, profile_id)


async def _application_consent_granted(
    db: AsyncSession,
    profile_id: UUID,
    required_products: list[str] | tuple[str, ...] | None = None,
) -> bool:
    profile = await db.get(ApplicationProfile, profile_id)
    if profile is not None:
        await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["bank_data"])
    row = await _application_consent_row(db, profile_id)
    if row is None:
        return False
    required = set(required_products or ["assets"])
    return required.issubset(plaid_policy.products_for_consent(row.disclosure_version, row.product_scope))


async def _public_bank_invitation(
    db: AsyncSession, token: str
) -> tuple[ApplicationVerificationInvitation, ApplicationProfile]:
    if not token.startswith("bank."):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This bank verification link is not valid")
    invitation = (
        await db.execute(select(ApplicationVerificationInvitation).where(
            ApplicationVerificationInvitation.token_hash == _hash_token(token),
        ))
    ).scalar_one_or_none()
    if invitation is None or invitation.expires_at <= datetime.now(UTC):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This bank verification link has expired")
    profile = await db.get(ApplicationProfile, invitation.profile_id)
    if profile is None or profile.dealer_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This bank verification link is not valid")
    await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["bank_data"])
    return invitation, profile


async def _public_application_room(
    db: AsyncSession,
    token: str,
    passcode: str,
    request: Request,
    *,
    allow_dealer: bool = False,
) -> tuple[BucketUploadLink, ApplicationProfile]:
    link = (
        await db.execute(
            select(BucketUploadLink).where(
                BucketUploadLink.token == token,
                BucketUploadLink.status == "active",
            )
        )
    ).scalar_one_or_none()
    if link is None or not client_room.link_is_usable(link):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application room not found")
    if not _verify_passcode(
        passcode,
        link.passcode_hash,
        attempt_scope=_client_ip(request) or "unknown",
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid room PIN")
    profile = (
        await db.execute(
            select(ApplicationProfile).where(
                ApplicationProfile.primary_bucket_id == link.bucket_id
            )
        )
    ).scalar_one_or_none()
    # Banking retains the Dealer OS contract; shared budgets explicitly opt in
    # to a dealer profile bound to this exact secure room's bucket.
    if profile is None or (profile.dealer_id is not None and not allow_dealer):
        if allow_dealer:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Use of funds is not enabled for this room yet. Ask your team to open the funding file.",
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application banking is not enabled for this room")
    if getattr(profile, "intake_id", None) and getattr(profile, "underwriting_status", None) == "screening":
        from app.services.blueprint_verification import require_sms

        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        require_sms(intake)
    return link, profile


async def _application_bank_state(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    include_statement_files: bool = False,
) -> ApplicationBankState:
    policy, policy_owner = await plaid_policy.for_profile(db, profile)
    disclosure = dealer_bank_consent.disclosure(policy.selected_products)
    if profile.dealer_id:
        dealer_consent = await dealer_bank_consent.state(db, profile.dealer_id)
        consent_scope = list(dealer_consent.product_scope)
        consent_granted = await dealer_bank_consent.has_consent(
            db, profile.dealer_id, policy.selected_products
        )
    else:
        application_consent = await _application_consent_row(db, profile.id)
        consent_scope = list(application_consent.product_scope or []) if application_consent else []
        consent_granted = await _application_consent_granted(
            db, profile.id, policy.selected_products
        )
    manual_evidence = await profiles.manual_statement_evidence(db, profile)
    items = await profiles.bank_rows(db, profile)
    return ApplicationBankState(
        enabled=plaid_client.enabled(),
        environment=plaid_client.environment(),
        consent_granted=consent_granted,
        disclosure_version=str(disclosure["version"]),
        disclosure_text=str(disclosure["text"]),
        items=items,
        manual_override=profile.bank_verification_override_at is not None,
        manual_override_reason=profile.bank_verification_override_reason,
        manual_statement_months=manual_evidence.months,
        manual_statement_file_count=manual_evidence.file_count,
        manual_statement_accepted_count=manual_evidence.accepted_file_count,
        manual_statement_pending_count=manual_evidence.pending_analysis_count,
        manual_statement_rejected_count=(
            manual_evidence.needs_more_file_count + manual_evidence.rejected_file_count
        ),
        manual_statement_failed_count=manual_evidence.failed_analysis_count,
        evidence_processing_count=(
            manual_evidence.evidence_processing_count if include_statement_files else 0
        ),
        manual_statement_files=(list(manual_evidence.files) if include_statement_files else []),
        evidence_summary=profiles.application_evidence_summary(manual_evidence),
        assets_enabled=policy.assets_enabled,
        statements_enabled=policy.statements_enabled,
        statements_preferred=bool(getattr(policy_owner, "plaid_statements_enabled", policy.statements_enabled)),
        selected_products=policy.selected_products,
        available_products=policy.available_products,
        consent_product_scope=consent_scope,
        connections_requiring_client_authorization=(
            len(items)
            if items and not consent_granted
            else sum(row.authorization_state == "client_authorization_required" for row in items)
        ),
        plaid_policy_updated_at=policy_owner.plaid_policy_updated_at,
        plaid_policy_updated_by_user_id=policy_owner.plaid_policy_updated_by_user_id,
        asset_reports=[
            PlaidAssetReportRead.model_validate(row)
            for row in await plaid_lifecycle.owner_asset_reports(
                db,
                dealer_id=profile.dealer_id,
                profile_id=None if profile.dealer_id else profile.id,
            )
        ],
    )


async def _application_room_signables(
    db: AsyncSession,
    bucket_id: UUID,
    *,
    include_payment_agreements: bool = False,
) -> list[ApplicationRoomSignable]:
    rows = list(
        (
            await db.execute(
                select(BucketRequestedDocument).where(
                    BucketRequestedDocument.bucket_id == bucket_id,
                    BucketRequestedDocument.requires_signature.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    from app.services import document_signature as sig_service

    def certified_text(row: BucketRequestedDocument) -> str:
        return row.signature_document_text or (
            sig_service.credit_authorization_document_text()
            if row.signature_kind == "credit_authorization"
            else ""
        )

    return [
        ApplicationRoomSignable(
            id=row.id,
            name=row.name,
            kind=row.signature_kind,
            signed=row.status == "uploaded",
            document_text=certified_text(row),
            document_sha256=sig_service.document_hash(certified_text(row)) if certified_text(row) else None,
            # A form that ends in a signature opens its own page from the room.
            signable=bool(
                row.signature_document_text
                or row.signature_kind in {"credit_authorization", "signed_form"}
            ),
        )
        for row in rows
        if include_payment_agreements
        or row.signature_kind != "success_fee_agreement"
    ]


async def _application_room_state(
    db: AsyncSession,
    *,
    link: BucketUploadLink,
    profile: ApplicationProfile,
) -> ApplicationRoomState:
    from app.dealer_os.services import application_precall
    from app.models.booking_notification import BookingNotification

    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    blueprint_mode = bool(intake and (intake.intake_state or {}).get("experience_mode") == "blueprint")
    if not blueprint_mode:
        await application_precall.on_progress(db, profile)
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    owner_rows = await profiles.owner_rows(db, profile)
    verification = await profiles.verification_state(db, profile)
    notice = (
        await db.execute(
            select(BookingNotification)
            .where(BookingNotification.precall_intake_id == profile.intake_id)
            .order_by(BookingNotification.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none() if profile.intake_id else None
    room_precall = None
    if notice is not None:
        ready = await application_precall.readiness(db, profile)
        room_precall = ApplicationRoomPrecallState(
            status=application_precall.status_for(notice, ready, True),
            complete=ready.complete,
            done_count=ready.done_count,
            missing=ready.missing,
        )
    banking = await _application_bank_state(db, profile)
    evidence_banking_summary = await profiles.client_evidence_banking_summary(
        db,
        profile,
        verification=verification,
        banking=banking,
    )
    payment_agreements_visible = False
    from app.services import payments as payment_service

    try:
        await payment_service.assert_payment_room_identity(
            db, link=link, profile=profile
        )
    except HTTPException:
        pass
    else:
        payment_agreements_visible = True
    readiness_snapshot = None if blueprint_mode else await capital_readiness.advisory_current_snapshot(db, profile)
    return ApplicationRoomState(
        mode="blueprint" if blueprint_mode else "application",
        lifecycle=profile.underwriting_status,
        blueprint_revision=((intake.intake_state or {}).get("blueprint") or {}).get("revision") if blueprint_mode else None,
        profile_id=profile.id,
        business_name=_business_label(profile, intake, client),
        room_url=_room_url(link),
        communication_locale=(
            profile.communication_locale
            if profile.communication_locale in {"en", "es"}
            else "en"
        ),
        capital_readiness=(
            capital_readiness.read_snapshot(readiness_snapshot, client_safe=True)
            if readiness_snapshot is not None
            else None
        ),
        capabilities=(["documents", "business_banking", "blueprint"] if blueprint_mode else ["documents", "ownership", "owner_credit", "business_banking", "agreements"]
        + (["application"] if intake and (intake.intake_state or {}).get("application_completion") == "client" else [])
        + (["business_ai_review"] if intake and intake.variant == "main_street_v1"
           and (intake.intake_state or {}).get("funding_goal") == "term_loan"
           and intake.bucket_upload_link_id == link.id and link.can_use_ai_chat else [])),
        owners=await profiles.owner_reads_current(db, profile, owners=owner_rows, include_credit_risk=False),
        verification=verification,
        precall=room_precall,
        banking=banking,
        evidence_banking_summary=evidence_banking_summary,
        signable=[] if blueprint_mode else await _application_room_signables(
            db,
            link.bucket_id,
            include_payment_agreements=payment_agreements_visible,
        ),
        merchant_offer=None if blueprint_mode else await _room_merchant_offer_summary(db, profile),
    )


@router.post("/public/room/{token}/use-of-funds", response_model=UseOfFundsRead)
async def public_application_room_use_of_funds(
    token: str,
    payload: UseOfFundsRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> UseOfFundsRead:
    from app.services.use_of_funds import read_budget

    _link, profile = await _public_application_room(
        db, token, payload.passcode, request, allow_dealer=True,
    )
    budget = await read_budget(db, profile)
    # Client views need the saved budget, not the identity of a staff editor.
    return budget.model_copy(update={"can_edit": True, "updated_by_user_id": None})


@router.patch("/public/room/{token}/use-of-funds", response_model=UseOfFundsRead)
async def public_application_room_update_use_of_funds(
    token: str,
    payload: UseOfFundsRoomPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> UseOfFundsRead:
    from app.services.use_of_funds import update_client_budget

    link, profile = await _public_application_room(
        db, token, payload.passcode, request, allow_dealer=True,
    )
    budget = await update_client_budget(
        db, profile,
        UseOfFundsPatch(items=payload.items, expected_revision=payload.expected_revision),
        room_link=link,
    )
    await capital_readiness.advisory_recompute_profiles(
        db,
        [profile],
        event_key=f"use-of-funds:{profile.id}:{profile.use_of_funds_revision}",
    )
    await db.commit()
    return budget.model_copy(update={"updated_by_user_id": None})


async def _room_application_intake(db: AsyncSession, profile: ApplicationProfile, link: BucketUploadLink) -> PublicUnderwritingIntake:
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    if intake is None or intake.bucket_id != link.bucket_id or (intake.intake_state or {}).get("application_completion") != "client":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application details are unavailable for this room")
    return intake


@router.post("/public/room/{token}/application", response_model=ClientApplicationRead)
async def public_room_application(
    token: str, payload: ApplicationRoomAccess, request: Request,
    db: AsyncSession = Depends(get_db),
) -> ClientApplicationRead:
    from app.services.client_application import read_application

    link, profile = await _public_application_room(db, token, payload.passcode, request)
    intake = await _room_application_intake(db, profile, link)
    return read_application(intake, profile)


@router.patch("/public/room/{token}/application", response_model=ClientApplicationRead)
async def public_room_update_application(
    token: str, payload: ClientApplicationPatch, request: Request,
    db: AsyncSession = Depends(get_db),
) -> ClientApplicationRead:
    from pydantic import ValidationError

    from app.services.client_application import (
        apply_application,
        read_application,
        sync_main_street_documents,
        sync_seeded_owner,
        validate_submission,
    )

    link, profile = await _public_application_room(db, token, payload.passcode, request)
    # Use the same profile-first lock order as reviewed funding corrections.
    await db.refresh(profile, with_for_update=True)
    intake = await _room_application_intake(db, profile, link)
    await db.refresh(intake, with_for_update=True)
    if intake.bucket_id != link.bucket_id or (intake.intake_state or {}).get("application_completion") != "client":
        raise HTTPException(404, "Application details are unavailable for this room")
    previous = read_application(intake, profile)
    changes = payload.model_dump(exclude_unset=True, exclude={"passcode", "submit"})
    try:
        values = ClientApplicationFields.model_validate({**previous.model_dump(), **changes})
    except ValidationError as error:
        problems = "; ".join(f"{str(item['loc'][0]).replace('_', ' ')}: {item['msg']}" for item in error.errors())
        raise HTTPException(422, f"Correct the application information: {problems}") from error
    if not person_names.is_person_name(values.full_name):
        raise HTTPException(422, "Enter your full personal name to save the application.")
    if payload.submit:
        client_room.require_passcode_setup(link)
        validate_submission(values, profile.vertical)
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    apply_application(intake, profile, link, client, values, submit=payload.submit)
    from app.services import business_profile

    if business_profile.payload_fields(previous) != business_profile.payload_fields(values):
        await business_profile.rearm_unclassified_suggestion(db, intake)
    if profile.vertical == "main_street":
        await sync_main_street_documents(db, intake, previous, values)
    bucket = await db.get(Bucket, link.bucket_id)
    if bucket is not None:
        # Reuse each product's context builder so the answers reach underwriting.
        from app.routers.dealer_ai_intake import _context_fn_for

        if bucket.name_sync_mode == "linked":
            bucket.name = (intake.business_name or intake.full_name)[:180]
            bucket.client_name = bucket.name
        bucket.ai_context = {**(bucket.ai_context or {}), **_context_fn_for(intake)(intake)}
    for owner in await profiles.owner_rows(db, profile):
        # Only update the identity seeded at creation; explicit owner edits win.
        sync_seeded_owner(owner, previous, values)
    await profiles.log_profile_action(
        db, profile, None,
        "application.submitted.application_room" if payload.submit else "application.saved.application_room",
        "Client submitted application details" if payload.submit else "Client saved application details",
        target_type="intake", target_id=intake.id,
        metadata={"changed_fields": sorted(changes)},
    )
    if payload.submit and intake.bucket_upload_link_id == link.id:
        from app.services.concierge.response import ingest

        await ingest(db, intake, kind="submission")
    await db.commit()
    return read_application(intake, profile)


@router.post("/public/room/{token}/state", response_model=ApplicationRoomState)
async def public_application_room_state(
    token: str,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApplicationRoomState:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    state = await _application_room_state(db, link=link, profile=profile)
    await db.commit()
    return state


@router.post(
    "/public/room/{token}/owners",
    response_model=FileOwnerRead,
    status_code=status.HTTP_201_CREATED,
)
async def public_application_room_create_owner(
    token: str,
    payload: ApplicationRoomOwnerCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
    existing = await profiles.owner_rows(db, profile)
    if len(existing) >= profiles.MAX_OWNERS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "An application may contain at most five owners")
    values = payload.owner.model_dump()
    values["email"] = profiles.normalized_email(str(payload.owner.email) if payload.owner.email else None)
    await _assert_unique_email(db, profile, values["email"])
    if values.get("is_primary") and any(owner.is_primary for owner in existing):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This application already has a primary owner")
    row = ApplicationOwner(profile_id=profile.id, **values)
    db.add(row)
    await db.flush()
    await profiles.log_profile_action(
        db, profile, None, "owner.create.application_room", f"Client added owner {row.full_name}",
        target_type="owner", target_id=row.id,
    )
    await db.commit()
    await db.refresh(row)
    return await profiles.owner_read_current(db, profile, row, include_credit_risk=False)


@router.patch("/public/room/{token}/owners/{owner_id}", response_model=FileOwnerRead)
async def public_application_room_update_owner(
    token: str,
    owner_id: UUID,
    payload: ApplicationRoomOwnerPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> FileOwnerRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    owner = await _owner_for_profile(db, profile, owner_id)
    patch = payload.owner.model_dump(exclude_unset=True)
    _validate_owner_name_edit(owner, patch)
    if "email" in patch:
        patch["email"] = profiles.normalized_email(str(patch["email"]) if patch["email"] else None)
        await _assert_unique_email(db, profile, patch["email"], exclude_id=owner.id)
    before = {key: getattr(owner, key) for key in patch}
    for key, value in patch.items():
        setattr(owner, key, value)
    await profiles.log_profile_action(
        db, profile, None, "owner.update.application_room", f"Client updated owner {owner.full_name}",
        target_type="owner", target_id=owner.id,
        metadata={"changed_fields": sorted(patch), "previous": {k: str(v) if v is not None else None for k, v in before.items()}},
    )
    await db.commit()
    await db.refresh(owner)
    return await profiles.owner_read_current(db, profile, owner, include_credit_risk=False)


@router.delete("/public/room/{token}/owners/{owner_id}", status_code=status.HTTP_204_NO_CONTENT)
async def public_application_room_delete_owner(
    token: str,
    owner_id: UUID,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> None:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    owner = await _owner_for_profile(db, profile, owner_id)
    # Pending application-owner invitations are revoked by the soft archive;
    # preserve the stricter legacy rule for dealer owners.
    removal_is_blocked = owner.credit_pulled_at is not None or owner.credit_pull_id is not None
    if not isinstance(owner, ApplicationOwner):
        removal_is_blocked = removal_is_blocked or owner.invite_sent_at is not None
    if removal_is_blocked:
        raise HTTPException(status.HTTP_409_CONFLICT, "This owner has credit authorization history and cannot be deleted")
    name = owner.full_name
    if isinstance(owner, ApplicationOwner):
        owner.archived_at = datetime.now(UTC)
        owner.archived_by_user_id = None
        owner.archive_reason = "removed_by_client"
        owner.invite_token_hash = None
    else:
        await db.delete(owner)
    await profiles.log_profile_action(
        db, profile, None, "owner.delete.application_room", f"Client removed owner {name}",
        target_type="owner", target_id=owner_id,
    )
    await db.commit()


@router.post(
    "/public/room/{token}/owners/{owner_id}/credit-invite",
    response_model=FileCreditInviteRead,
)
async def public_application_room_credit_invite(
    token: str,
    owner_id: UUID,
    payload: ApplicationRoomCreditInvite,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> FileCreditInviteRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    owner = await _owner_for_profile(db, profile, owner_id)
    verification = await profiles.verification_state(db, profile)
    if not verification.ownership_complete:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, " ".join(verification.ownership_blockers))
    if not owner.credit_required:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Credit authorization is not required for this owner")
    if not profiles.normalized_email(owner.email) or not profiles.normalized_phone(owner.phone):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "This owner needs a personal email and valid phone before credit authorization can be sent",
        )
    public_token = f"app.{secrets.token_urlsafe(32)}"
    owner.invite_token_hash = _hash_token(public_token)
    owner.invite_sent_at = datetime.now(UTC)
    owner.invite_opened_at = None
    await profiles.log_profile_action(
        db, profile, None, "owner.credit_invite.application_room",
        f"Client requested a private credit authorization link for {owner.full_name}",
        target_type="owner", target_id=owner.id,
    )
    await db.commit()
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    delivery = await consent_delivery.deliver_link_checked(
        db,
        channel="email",
        to_email=owner.email,
        to_phone=None,
        business_name=_business_label(profile, intake, client),
        purpose="authorize a soft credit check",
        path=f"/credit-consent#t={public_token}",
        rep_name="Qualified Commercial",
    )
    await profiles.log_profile_action(
        db, profile, None, "owner.credit_invite_delivery.application_room", delivery.detail,
        target_type="owner", target_id=owner.id,
        metadata={"delivered": delivery.ok, "channel": "email"},
    )
    await db.commit()
    return FileCreditInviteRead(
        owner_id=owner.id,
        owner_name=owner.full_name,
        delivered=delivery.ok,
        channel="email",
        detail=delivery.detail,
    )


async def _room_merchant_offer_summary(
    db: AsyncSession, profile: ApplicationProfile
) -> ApplicationRoomMerchantOfferSummary | None:
    offer = await merchant_processing.current_offer(db, profile.id)
    if offer is None or offer.status not in merchant_processing.CLIENT_VISIBLE_STATUSES:
        return None
    return ApplicationRoomMerchantOfferSummary(
        id=offer.id,
        status=offer.status,
        estimated_annual_savings=float(offer.estimated_annual_savings) if offer.estimated_annual_savings is not None else None,
        client_response=offer.client_response,
    )


async def _room_visible_offer(db: AsyncSession, profile: ApplicationProfile):
    """The offer the client may see, or 404. Nothing is shown before the desk
    presses Send, so an unconfirmed read never reaches a client."""
    offer = await merchant_processing.current_offer(db, profile.id)
    if offer is None or offer.status not in merchant_processing.CLIENT_VISIBLE_STATUSES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No processing offer is waiting on this room")
    return offer


async def _room_offer_partner_name(db: AsyncSession, offer) -> str | None:
    if offer.lender_id is None:
        return None
    lender = await db.get(Lender, offer.lender_id)
    return lender.name if lender else None


@router.post("/public/room/{token}/merchant-offer")
async def public_application_room_merchant_offer(
    token: str,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The client's view of the processing offer: an allowlist built in
    services/merchant_processing.client_view, never the desk's terms."""
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    offer = await _room_visible_offer(db, profile)
    return merchant_processing.client_view(offer, partner_name=await _room_offer_partner_name(db, offer))


@router.post("/public/room/{token}/merchant-offer/respond")
async def public_application_room_merchant_offer_respond(
    token: str,
    payload: ApplicationRoomMerchantOfferRespond,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """One click. The answer is written with the same evidence a signature
    carries, audited, and committed BEFORE the partner is emailed, so a
    failed send can never undo what the client said."""
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    offer = await _room_visible_offer(db, profile)
    if offer.status != merchant_processing.STATUS_SENT:
        raise HTTPException(status.HTTP_409_CONFLICT, "already_responded")
    if payload.terms_version != offer.terms_version:
        raise HTTPException(status.HTTP_409_CONFLICT, "stale")
    accepted = payload.response == "accepted"
    now = datetime.now(UTC)
    ip = _client_ip(request)
    offer.status = merchant_processing.STATUS_ACCEPTED if accepted else merchant_processing.STATUS_DECLINED
    offer.client_response = offer.status
    offer.client_response_at = now
    offer.client_response_reason = (payload.reason or "").strip() or None
    offer.client_response_name = payload.responder_name.strip()
    offer.client_response_ip = ip
    offer.client_response_user_agent = (request.headers.get("user-agent") or "")[:500] or None
    offer.disclaimer_version = merchant_processing.DISCLAIMER_VERSION
    await merchant_processing.sync_intake_state(db, offer)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        f"merchant_offer.{offer.status}",
        (
            f"Client {'accepted' if accepted else 'declined'} the processing offer — "
            f"{offer.client_response_name} from {ip or 'unknown IP'}"
            + (f"; reason: {offer.client_response_reason}" if offer.client_response_reason else "")
        ),
        target_type="merchant_processing_offer",
        target_id=offer.id,
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="offer.answered",
        visibility=file_events.VISIBILITY_CLIENT,
        title="Processing offer accepted" if accepted else "Processing offer declined",
        actor=None,
        target_type="merchant_processing_offer",
        target_id=offer.id,
    )
    await db.commit()

    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    await merchant_processing.notify_partner(
        db, offer, profile=profile, intake=intake, business_name=_business_label(profile, intake, client)
    )
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "merchant_offer.partner_emailed" if offer.partner_email_status == "sent" else "merchant_offer.partner_email_failed",
        f"Partner email {offer.partner_email_status}" + (f": {offer.partner_email_error}" if offer.partner_email_error else ""),
        target_type="merchant_processing_offer",
        target_id=offer.id,
    )
    await db.commit()
    return merchant_processing.client_view(offer, partner_name=await _room_offer_partner_name(db, offer))


@router.post("/public/room/{token}/bank-consent", response_model=ApplicationRoomState)
async def public_application_room_consent(
    token: str,
    payload: ApplicationRoomConsentGrant,
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationRoomState:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["bank_data"])
    policy = plaid_policy.from_owner(profile)
    disclosure = dealer_bank_consent.disclosure(policy.selected_products)
    db.add(
        ApplicationBankConsent(
            profile_id=profile.id,
            granted=payload.granted,
            method="secure_room",
            disclosure_version=disclosure["version"],
            disclosure_hash=disclosure["hash"],
            disclosure_text=disclosure["text"],
            product_scope=disclosure["product_scope"],
            consenter_name=payload.consenter_name,
            ip_address=_client_ip(request),
            user_agent=(request.headers.get("user-agent") or "")[:400] or None,
        )
    )
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "bank.consent.application_room",
        "Client authorized LLC banking from the application room" if payload.granted else "Client withdrew bank access authorization",
        target_type="upload_link",
        target_id=link.id,
    )
    await db.commit()
    for item in await _profile_plaid_items(db, profile):
        if item.status == "active":
            background.add_task(sync_item_background, item.id)
    return await _application_room_state(db, link=link, profile=profile)


@router.post("/public/room/{token}/forms/{kind}/open")
async def public_application_room_open_form(
    token: str,
    kind: str,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Open the real-estate application from the PIN room: the room's PIN
    already identified the client, so the form opens without an email code."""
    if kind != "re_application":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    from app.routers import client_forms as client_forms_router

    url = await client_forms_router.hand_off(db, profile, email=link.recipient_email or (intake.email if intake else None))
    await db.commit()
    return {"url": url}


@router.post(
    "/public/room/{token}/sign",
    response_model=ApplicationRoomSignResult,
    status_code=status.HTTP_201_CREATED,
)
async def public_application_room_sign(
    token: str,
    payload: ApplicationRoomSignRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApplicationRoomSignResult:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    client = await db.get(Client, profile.client_id) if profile.client_id else None

    from types import SimpleNamespace

    from app.routers.dealer_ai_intake import (
        DealerDocumentSignRequest,
        _sign_requested_document,
    )

    requested = await db.get(BucketRequestedDocument, payload.requested_document_id)
    if requested and requested.signature_kind == "success_fee_agreement":
        from app.services import ach_fee_workflow
        from app.services import payments as payment_service

        ach_fee_workflow.require_fee_workflow_enabled()
        await payment_service.assert_payment_room_identity(
            db, link=link, profile=profile
        )

    result_file = await _sign_requested_document(
        db,
        SimpleNamespace(bucket_id=link.bucket_id, bucket_upload_link_id=link.id),
        DealerDocumentSignRequest(
            requested_document_id=payload.requested_document_id,
            typed_name=payload.typed_name,
            esign_consent=payload.esign_consent,
            signature_data_url=payload.signature_data_url,
            applicant_legal_first_name=payload.applicant_legal_first_name,
            applicant_legal_last_name=payload.applicant_legal_last_name,
            applicant_dob=payload.applicant_dob,
            applicant_street=payload.applicant_street,
            applicant_city=payload.applicant_city,
            applicant_state=payload.applicant_state,
            applicant_zip=payload.applicant_zip,
            document_sha256=payload.document_sha256,
        ),
        request,
        actor_name=payload.typed_name,
        actor_email=(
            link.recipient_email
            or (intake.email if intake else None)
            or (client.email if client else None)
            or ""
        ),
        allow_success_fee_agreement=True,
        # The room passes a stand-in for the intake; the soft pull needs the
        # file itself, and only when it is this room's own file.
        pull_intake=intake if intake is not None and intake.bucket_id == link.bucket_id else None,
    )
    if requested and requested.signature_kind == "success_fee_agreement":
        from app.services import ach_fee_workflow

        await ach_fee_workflow.finalize_success_fee_agreement(
            db,
            profile=profile,
            requested=requested,
            result_file=result_file,
        )
        await ach_fee_workflow.ensure_success_fee_agreement_copy_queued(
            db,
            profile=profile,
            requested=requested,
            result_file=result_file,
            recipient_email=(
                link.recipient_email
                or (intake.email if intake else None)
                or (client.email if client else None)
            ),
            signer_name=payload.typed_name,
        )
        await profiles.log_profile_action(
            db,
            profile,
            None,
            "document.signed.application_room",
            "Client signed an application-room document",
            target_type="requested_document",
            target_id=payload.requested_document_id,
            metadata={"signer": payload.typed_name, "file_id": str(result_file.id)},
        )
        # The executed PDF, signature evidence, governing obligation, and
        # retention metadata become durable as one transaction. Copy delivery
        # is deliberately attempted only after that commit.
        await db.commit()
        delivery_ok = await ach_fee_workflow.deliver_success_fee_agreement_copy(
            db,
            profile=profile,
            requested=requested,
            result_file=result_file,
            recipient_email=(
                link.recipient_email
                or (intake.email if intake else None)
                or (client.email if client else None)
            ),
            signer_name=payload.typed_name,
        )
    else:
        await profiles.log_profile_action(
            db,
            profile,
            None,
            "document.signed.application_room",
            "Client signed an application-room document",
            target_type="requested_document",
            target_id=payload.requested_document_id,
            metadata={"signer": payload.typed_name, "file_id": str(result_file.id)},
        )
    await db.commit()
    return ApplicationRoomSignResult(
        signed=True,
        certificate_file_id=result_file.id,
        message=(
            "Signed. Your executed copy is available and has been emailed to you."
            if requested
            and requested.signature_kind == "success_fee_agreement"
            and delivery_ok
            else "Signed. Your executed copy is available; email delivery needs attention."
            if requested and requested.signature_kind == "success_fee_agreement"
            else "Signed. A copy of the executed document has been emailed to you."
        ),
    )


@router.post("/public/room/{token}/plaid/link-token", response_model=ApplicationPlaidLinkTokenRead)
async def public_application_room_link_token(
    token: str,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApplicationPlaidLinkTokenRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Accept the bank disclosure before continuing")
    try:
        value = await plaid_client.create_link_token(
            dealer_id=str(profile.id),
            dealer_name=await _profile_plaid_display_name(db, profile),
            requested_products=policy.selected_products,
            redirect_override=plaid_client.room_redirect_uri(),
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=value)


@router.post("/public/room/{token}/plaid/exchange", response_model=ApplicationBankConnectionRead)
async def public_application_room_exchange(
    token: str,
    payload: ApplicationRoomPlaidExchange,
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bank authorization is required")
    return await _exchange_application_room_plaid(db, profile, link, policy, payload, background)


async def _exchange_application_room_plaid(db, profile, link, policy, payload, background):
    try:
        access_token, plaid_item_id = await plaid_client.exchange_public_token(payload.public_token)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    existing = (
        await db.execute(
            select(ApplicationPlaidItem).where(ApplicationPlaidItem.item_id == plaid_item_id)
        )
    ).scalar_one_or_none()
    if existing and existing.profile_id != profile.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "This bank connection belongs to another file")
    item = existing or ApplicationPlaidItem(profile_id=profile.id, item_id=plaid_item_id)
    if existing is None:
        db.add(item)
    item.institution_name = payload.institution_name
    item.encrypted_access_token = plaid_client.encrypt_token(access_token)
    item.environment = plaid_client.environment()
    item.status = "active"
    item.error = None
    item.update_mode_reason = None
    item.update_mode_account_selection = False
    item.next_refresh_at = datetime.now(UTC)
    await db.flush()
    try:
        await plaid_policy.reconcile_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        item.status = "error"
        item.error = str(exc)[:500]
    else:
        plaid_policy.mark_optional_statements_unavailable(item, policy)
    current = await profiles.bank_rows(db, profile)
    if payload.is_primary_operating or not any(row.is_primary_operating for row in current):
        await _make_primary(db, profile, item)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.connect.application_room",
        f"Client connected {payload.institution_name or 'business bank'}",
        target_type="plaid_item",
        target_id=item.id,
        metadata={"upload_link_id": str(link.id)},
    )
    from app.dealer_os.services import application_precall

    await application_precall.on_progress(db, profile, commit=False)
    await db.commit()
    from app.services.application_plaid_sync import sync_item_background

    background.add_task(sync_item_background, item.id)
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.post(
    "/public/room/{token}/plaid/{item_id}/update-link-token",
    response_model=ApplicationPlaidLinkTokenRead,
)
async def public_application_room_update_link_token(
    token: str,
    item_id: UUID,
    payload: ApplicationRoomPlaidUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApplicationPlaidLinkTokenRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Accept the current bank disclosure before continuing")
    item = await _profile_plaid_item(db, profile, item_id)
    try:
        value = await plaid_client.create_update_link_token(
            access_token=plaid_lifecycle.decrypted_access_token(item),
            client_user_id=str(profile.id),
            display_name=await _profile_plaid_display_name(db, profile),
            redirect_override=plaid_client.room_redirect_uri(),
            account_selection_enabled=(
                payload.account_selection_enabled or item.update_mode_account_selection
            ),
            add_products=plaid_policy.pending_products(item, policy),
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=value)


@router.post(
    "/public/room/{token}/plaid/{item_id}/update-complete",
    response_model=ApplicationBankConnectionRead,
)
async def public_application_room_update_complete(
    token: str,
    item_id: UUID,
    payload: ApplicationRoomAccess,
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    item = await _profile_plaid_item(db, profile, item_id)
    try:
        await plaid_lifecycle.complete_update(db, item)
    except plaid_client.PlaidUnavailable as exc:
        await db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.update_mode.completed.application_room",
        "Client refreshed the business bank accounts",
        target_type="plaid_item",
        target_id=item.id,
        metadata={"upload_link_id": str(link.id)},
    )
    await db.commit()
    from app.services.application_plaid_sync import sync_item_background

    background.add_task(sync_item_background, item.id)
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.patch(
    "/public/room/{token}/plaid/{item_id}/primary",
    response_model=ApplicationBankConnectionRead,
)
async def public_application_room_primary_bank(
    token: str,
    item_id: UUID,
    payload: ApplicationRoomPrimaryBank,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    _link, profile = await _public_application_room(db, token, payload.passcode, request)
    item = await _profile_plaid_item(db, profile, item_id)
    await _make_primary(db, profile, item)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.primary.application_room",
        "Client selected the primary operating bank",
        target_type="plaid_item",
        target_id=item.id,
    )
    await db.commit()
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.delete("/public/room/{token}/plaid/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def public_application_room_disconnect(
    token: str,
    item_id: UUID,
    payload: ApplicationRoomAccess,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> None:
    link, profile = await _public_application_room(db, token, payload.passcode, request)
    item = await _profile_plaid_item(db, profile, item_id)
    was_primary = item.is_primary_operating
    try:
        await plaid_lifecycle.disconnect_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if was_primary:
        replacement = next(
            (candidate for candidate in await _profile_plaid_items(db, profile) if candidate.id != item.id),
            None,
        )
        if replacement:
            await _make_primary(db, profile, replacement)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.disconnect.application_room",
        "Client disconnected the bank; retained evidence remains on the file",
        target_type="plaid_item",
        target_id=item.id,
        metadata={"upload_link_id": str(link.id)},
    )
    await db.commit()


@router.get("/public/bank-verification/{token}", response_model=PublicBankVerificationRead)
async def public_bank_verification(
    token: str, db: AsyncSession = Depends(get_db)
) -> PublicBankVerificationRead:
    invitation, profile = await _public_bank_invitation(db, token)
    if invitation.opened_at is None:
        invitation.opened_at = datetime.now(UTC)
        await db.commit()
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    policy = plaid_policy.from_owner(profile)
    consent_row = await _application_consent_row(db, profile.id)
    disclosure = dealer_bank_consent.disclosure(policy.selected_products)
    manual_evidence = await profiles.manual_statement_evidence(db, profile)
    return PublicBankVerificationRead(
        business_name=_business_label(profile, intake, client),
        disclosure_version=str(disclosure["version"]),
        disclosure_text=str(disclosure["text"]),
        consent_granted=await _application_consent_granted(
            db, profile.id, policy.selected_products
        ),
        items=await profiles.bank_rows(db, profile),
        manual_statement_months=manual_evidence.months,
        manual_statement_file_count=manual_evidence.file_count,
        manual_statement_accepted_count=manual_evidence.accepted_file_count,
        manual_statement_pending_count=manual_evidence.pending_analysis_count,
        manual_statement_rejected_count=(
            manual_evidence.needs_more_file_count + manual_evidence.rejected_file_count
        ),
        manual_statement_failed_count=manual_evidence.failed_analysis_count,
        evidence_summary=profiles.application_evidence_summary(manual_evidence),
        assets_enabled=policy.assets_enabled,
        statements_enabled=policy.statements_enabled,
        selected_products=policy.selected_products,
        available_products=policy.available_products,
        consent_product_scope=list(consent_row.product_scope or []) if consent_row else [],
        asset_reports=[
            PlaidAssetReportRead.model_validate(row)
            for row in await plaid_lifecycle.owner_asset_reports(db, profile_id=profile.id)
        ],
        statement_upload_enabled=bool(intake and intake.bucket_upload_link_id),
        expires_at=invitation.expires_at,
    )


@router.post("/public/bank-verification/{token}/consent", response_model=PublicBankVerificationRead)
async def public_bank_verification_consent(
    token: str,
    payload: ApplicationBankConsentGrant,
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> PublicBankVerificationRead:
    invitation, profile = await _public_bank_invitation(db, token)
    policy = plaid_policy.from_owner(profile)
    disclosure = dealer_bank_consent.disclosure(policy.selected_products)
    db.add(ApplicationBankConsent(
        profile_id=profile.id, granted=payload.granted, method="secure_room",
        disclosure_version=disclosure["version"], disclosure_hash=disclosure["hash"], disclosure_text=disclosure["text"],
        product_scope=disclosure["product_scope"],
        consenter_name=payload.consenter_name, ip_address=_client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:400] or None,
    ))
    await profiles.log_profile_action(
        db, profile, None, "bank.consent.secure_room",
        "Client authorized bank evidence from the secure verification room" if payload.granted else "Client withdrew bank access authorization",
        target_type="verification_invitation", target_id=invitation.id,
    )
    await db.commit()
    for item in await _profile_plaid_items(db, profile):
        if item.status == "active":
            background.add_task(sync_item_background, item.id)
    return await public_bank_verification(token, db)


@router.post("/public/bank-verification/{token}/link-token", response_model=ApplicationPlaidLinkTokenRead)
async def public_bank_verification_link_token(
    token: str, db: AsyncSession = Depends(get_db)
) -> ApplicationPlaidLinkTokenRead:
    _invitation, profile = await _public_bank_invitation(db, token)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Accept the bank disclosure before continuing")
    try:
        value = await plaid_client.create_link_token(
            dealer_id=str(profile.id),
            dealer_name=await _profile_plaid_display_name(db, profile),
            requested_products=policy.selected_products,
            redirect_override=plaid_client.room_redirect_uri(),
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=value)


@router.post(
    "/public/bank-verification/{token}/banks/{item_id}/update-link-token",
    response_model=ApplicationPlaidLinkTokenRead,
)
async def public_bank_verification_update_link_token(
    token: str,
    item_id: UUID,
    payload: ApplicationPlaidUpdateLinkRequest,
    db: AsyncSession = Depends(get_db),
) -> ApplicationPlaidLinkTokenRead:
    _invitation, profile = await _public_bank_invitation(db, token)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Accept the current bank disclosure before continuing")
    item = await _profile_plaid_item(db, profile, item_id)
    account_selection = payload.account_selection_enabled or item.update_mode_account_selection
    try:
        value = await plaid_client.create_update_link_token(
            access_token=plaid_lifecycle.decrypted_access_token(item),
            client_user_id=str(profile.id),
            display_name=await _profile_plaid_display_name(db, profile),
            redirect_override=plaid_client.room_redirect_uri(),
            account_selection_enabled=account_selection,
            add_products=plaid_policy.pending_products(item, policy),
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=value)


@router.post(
    "/public/bank-verification/{token}/banks/{item_id}/update-complete",
    response_model=ApplicationBankConnectionRead,
)
async def public_bank_verification_update_complete(
    token: str,
    item_id: UUID,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    invitation, profile = await _public_bank_invitation(db, token)
    item = await _profile_plaid_item(db, profile, item_id)
    try:
        await plaid_lifecycle.complete_update(db, item)
    except plaid_client.PlaidUnavailable as exc:
        await db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.update_mode.completed.secure_room",
        "Client refreshed the business bank accounts",
        target_type="plaid_item",
        target_id=item.id,
        metadata={"invitation_id": str(invitation.id)},
    )
    await db.commit()
    from app.services.application_plaid_sync import sync_item_background

    background.add_task(sync_item_background, item.id)
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.delete(
    "/public/bank-verification/{token}/banks/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def public_bank_verification_disconnect(
    token: str,
    item_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    invitation, profile = await _public_bank_invitation(db, token)
    item = await _profile_plaid_item(db, profile, item_id)
    was_primary = item.is_primary_operating
    try:
        await plaid_lifecycle.disconnect_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if was_primary:
        replacement = next(
            (candidate for candidate in await _profile_plaid_items(db, profile) if candidate.id != item.id),
            None,
        )
        if replacement:
            await _make_primary(db, profile, replacement)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "plaid.disconnect.secure_room",
        "Client disconnected the bank; retained evidence remains on the file",
        target_type="plaid_item",
        target_id=item.id,
        metadata={"invitation_id": str(invitation.id)},
    )
    await db.commit()


_BANK_UPLOAD_EXTENSIONS = {
    ".csv", ".jpeg", ".jpg", ".pdf", ".png", ".webp", ".xls", ".xlsx", ".zip",
}


async def _public_bank_upload_context(
    db: AsyncSession, token: str, file_name: str
) -> tuple[ApplicationVerificationInvitation, ApplicationProfile, PublicUnderwritingIntake]:
    invitation, profile = await _public_bank_invitation(db, token)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    if intake is None or intake.bucket_upload_link_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Statement upload is not enabled for this verification link",
        )
    suffix = "." + file_name.rsplit(".", 1)[-1].casefold() if "." in file_name else ""
    if suffix not in _BANK_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Upload a PDF, spreadsheet, image, CSV, or ZIP containing business bank statements",
        )
    return invitation, profile, intake


@router.post(
    "/public/bank-verification/{token}/files/upload-init",
    response_model=BucketFileUploadInitResponse,
)
async def public_bank_statement_upload_init(
    token: str,
    payload: SecureBankFileUploadInit,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileUploadInitResponse:
    invitation, profile, intake = await _public_bank_upload_context(db, token, payload.file_name)
    from app.routers.dealer_ai_intake import _start_upload

    result = await _start_upload(
        db,
        intake,
        payload,
        request,
        actor_name="Secure bank verification client",
        actor_email=invitation.recipient_email or "",
    )
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "bank.statement_upload_started.secure_room",
        f"Client started uploading {payload.file_name}",
        target_type="verification_invitation",
        target_id=invitation.id,
    )
    await db.commit()
    return result


@router.post(
    "/public/bank-verification/{token}/files/complete",
    response_model=BucketFileRead,
)
async def public_bank_statement_upload_complete(
    token: str,
    payload: SecureBankFileUploadComplete,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFile:
    invitation, profile = await _public_bank_invitation(db, token)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    if intake is None or intake.bucket_upload_link_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Statement upload is not enabled for this link")
    from app.routers.dealer_ai_intake import _complete_upload

    result = await _complete_upload(
        db,
        intake,
        payload,
        request,
        actor_name="Secure bank verification client",
        actor_email=invitation.recipient_email or "",
    )
    invitation.completed_at = datetime.now(UTC)
    await profiles.log_profile_action(
        db,
        profile,
        None,
        "bank.statement_uploaded.secure_room",
        f"Client uploaded {result.file_name} as business bank evidence",
        target_type="file",
        target_id=result.id,
    )
    await db.commit()
    return result


@router.post("/public/bank-verification/{token}/exchange", response_model=ApplicationBankConnectionRead)
async def public_bank_verification_exchange(
    token: str,
    payload: ApplicationPlaidExchange,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    invitation, profile = await _public_bank_invitation(db, token)
    policy = plaid_policy.from_owner(profile)
    if not await _application_consent_granted(db, profile.id, policy.selected_products):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bank authorization is required")
    try:
        access_token, plaid_item_id = await plaid_client.exchange_public_token(payload.public_token)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    existing = (await db.execute(select(ApplicationPlaidItem).where(ApplicationPlaidItem.item_id == plaid_item_id))).scalar_one_or_none()
    if existing and existing.profile_id != profile.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "This bank connection belongs to another file")
    item = existing or ApplicationPlaidItem(profile_id=profile.id, item_id=plaid_item_id)
    if existing is None:
        db.add(item)
    item.institution_name = payload.institution_name
    item.encrypted_access_token = plaid_client.encrypt_token(access_token)
    item.environment = plaid_client.environment()
    item.status = "active"
    item.error = None
    item.update_mode_reason = None
    item.update_mode_account_selection = False
    item.next_refresh_at = datetime.now(UTC)
    await db.flush()
    try:
        await plaid_policy.reconcile_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        item.status = "error"
        item.error = str(exc)[:500]
    else:
        plaid_policy.mark_optional_statements_unavailable(item, policy)
    current = await profiles.bank_rows(db, profile)
    if payload.is_primary_operating or not any(row.is_primary_operating for row in current):
        await _make_primary(db, profile, item)
    invitation.completed_at = datetime.now(UTC)
    await profiles.log_profile_action(db, profile, None, "plaid.connect.secure_room", f"Client connected {payload.institution_name or 'business bank'}", target_type="plaid_item", target_id=item.id)
    from app.dealer_os.services import application_precall

    await application_precall.on_progress(db, profile, commit=False)
    await db.commit()
    await db.refresh(item)
    from app.services.application_plaid_sync import sync_item_background

    background.add_task(sync_item_background, item.id)
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.patch("/public/bank-verification/{token}/banks/{item_id}", response_model=ApplicationBankConnectionRead)
async def public_bank_verification_primary(
    token: str,
    item_id: UUID,
    payload: ApplicationPlaidItemPatch,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    _invitation, profile = await _public_bank_invitation(db, token)
    item = await _profile_plaid_item(db, profile, item_id)
    if payload.is_primary_operating is not True:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The secure room may only select the primary operating bank")
    await _make_primary(db, profile, item)
    await profiles.log_profile_action(db, profile, None, "plaid.primary.secure_room", "Client selected the primary operating bank", target_type="plaid_item", target_id=item.id)
    await db.commit()
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.get("/{profile_id}/banks", response_model=ApplicationBankState)
async def get_application_banks(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationBankState:
    profile = await profiles.load_profile(db, profile_id, user)
    return await _application_bank_state(
        db,
        profile,
        include_statement_files=_can_review_manual_bank_evidence(user),
    )


@router.patch("/{profile_id}/banks/settings", response_model=ApplicationBankState)
async def update_application_plaid_settings(
    profile_id: UUID,
    payload: ApplicationPlaidSettingsPatch,
    background: BackgroundTasks,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankState:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only a super admin may change Plaid products for a file",
        )
    profile = await profiles.load_profile(db, profile_id, user)
    proposed = plaid_policy.PlaidProductPolicy(
        assets_enabled=payload.assets_enabled,
        statements_enabled=payload.statements_enabled,
    )
    # Judged by what the choice does today: a preference the deployment cannot
    # honour yet (statements on an Assets-only account) is stored and waits,
    # as the migration's default does; a choice that leaves nothing to ask
    # Plaid for is refused.
    effective = plaid_policy.PlaidProductPolicy(
        assets_enabled=proposed.assets_enabled and "assets" in plaid_policy.deployment_products(),
        statements_enabled=proposed.statements_enabled and "statements" in plaid_policy.deployment_products(),
    )
    try:
        effective.validate()
    except plaid_policy.InvalidPlaidPolicy as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except plaid_policy.PlaidProductUnavailable as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "plaid_product_unavailable",
                "message": str(exc),
                "unavailable_products": exc.unavailable,
                "available_products": exc.available,
            },
        ) from exc

    before, policy_owner = await plaid_policy.for_profile(db, profile)
    policy_owner.plaid_assets_enabled = proposed.assets_enabled
    policy_owner.plaid_statements_enabled = proposed.statements_enabled
    policy_owner.plaid_policy_updated_at = datetime.now(UTC)
    policy_owner.plaid_policy_updated_by_user_id = user.id
    # Keep the profile snapshot aligned even when the linked Dealer row is the
    # authority, so detaching/handoff does not silently reset the choice.
    profile.plaid_assets_enabled = proposed.assets_enabled
    profile.plaid_statements_enabled = proposed.statements_enabled
    profile.plaid_policy_updated_at = policy_owner.plaid_policy_updated_at
    profile.plaid_policy_updated_by_user_id = user.id

    items = await _profile_plaid_items(db, profile)
    if profile.dealer_id:
        consent_valid = await dealer_bank_consent.has_consent(
            db, profile.dealer_id, effective.selected_products
        )
    else:
        consent_valid = await _application_consent_granted(
            db, profile.id, effective.selected_products
        )
    authorized_ids: list[UUID] = []
    pending_ids: list[str] = []
    for item in items:
        if item.status == "revoked":
            continue
        if not before.statements_enabled and effective.statements_enabled:
            item.plaid_unavailable_products = [
                value
                for value in plaid_policy.unavailable_products(item)
                if value != "statements"
            ]
        try:
            await plaid_policy.reconcile_item(db, item)
        except plaid_client.PlaidUnavailable as exc:
            item.error = str(exc)[:500]
        missing = plaid_policy.pending_products(item, effective)
        if item.status == "active":
            item.update_mode_reason = plaid_policy.update_reason(missing) or item.update_mode_reason
        if missing:
            pending_ids.append(str(item.id))
        elif item.status == "active" and consent_valid:
            item.next_refresh_at = datetime.now(UTC)
            authorized_ids.append(item.id)

    removed_report_ids: list[str] = []
    if before.assets_enabled and not proposed.assets_enabled:
        reports = await plaid_lifecycle.owner_asset_reports(
            db,
            dealer_id=profile.dealer_id,
            profile_id=None if profile.dealer_id else profile.id,
        )
        for report in reports:
            if report.ingested_at is None and report.status != "removed":
                await plaid_lifecycle.remove_asset_report(db, report, strict=False)
                removed_report_ids.append(str(report.id))

    await profiles.log_profile_action(
        db,
        profile,
        user,
        "plaid.product_policy.updated",
        "Updated the file's Plaid evidence products",
        target_type="profile",
        target_id=profile.id,
        metadata={
            "before_products": before.selected_products,
            "products": proposed.selected_products,
            "note": payload.note,
            "connected_items": len(items),
            "renewed_consent_required": not consent_valid,
            "client_authorization_required_item_ids": pending_ids,
            "queued_item_ids": [str(value) for value in authorized_ids],
            "cancelled_unconsumed_asset_report_ids": removed_report_ids,
            "retained_historical_evidence": True,
        },
    )
    from app.dealer_os.services import application_precall

    await application_precall.on_progress(db, profile, commit=False)
    await db.commit()
    for item_id in authorized_ids:
        if profile.dealer_id:
            background.add_task(_sync_dealer_plaid_item_background, item_id)
        else:
            from app.services.application_plaid_sync import sync_item_background

            background.add_task(sync_item_background, item_id)
    return await _application_bank_state(db, profile, include_statement_files=True)


@router.post("/{profile_id}/banks/manual-override", response_model=ApplicationBankState)
async def approve_manual_bank_evidence(
    profile_id: UUID,
    payload: ManualBankOverrideRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankState:
    profile = await profiles.load_profile(db, profile_id, user)
    if not _can_review_manual_bank_evidence(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped staff may approve manual bank evidence")
    manual_evidence = await profiles.manual_statement_evidence(db, profile)
    if not manual_evidence.file_count:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Upload at least one recognized business bank statement before overriding Plaid",
        )
    profile.bank_verification_override_at = datetime.now(UTC)
    profile.bank_verification_override_by_user_id = user.id
    profile.bank_verification_override_reason = payload.reason.strip()
    await profiles.log_profile_action(
        db, profile, user, "bank.manual_override", "Approved uploaded bank statements in place of Plaid",
        metadata={
            "statement_months": manual_evidence.months,
            "statement_file_count": manual_evidence.file_count,
            "reason": payload.reason.strip(),
        },
    )
    from app.dealer_os.services import application_precall

    await application_precall.on_progress(db, profile, commit=False)
    await db.commit()
    return await get_application_banks(profile_id, user, db)


@router.post("/{profile_id}/bank-consent", response_model=ApplicationBankState)
async def grant_application_bank_consent(
    profile_id: UUID,
    payload: ApplicationBankConsentGrant,
    request: Request,
    background: BackgroundTasks,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankState:
    profile = await profiles.load_profile(db, profile_id, user)
    await arf_channel.require_profile_hosted_permission(db, profile, requested_fields=["bank_data"])
    _require_profile_bank_client(profile, user)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    disclosure = dealer_bank_consent.disclosure(policy.selected_products)
    if profile.dealer_id and not payload.granted:
        await dealer_bank_consent.revoke(db, dealer_id=profile.dealer_id)
    elif profile.dealer_id:
        await dealer_bank_consent.record(
            db,
            dealer_id=profile.dealer_id,
            method="self_web",
            consenter_name=payload.consenter_name,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            captured_by_user_id=user.id,
            captured_by_name=user.name,
            product_scope=policy.selected_products,
        )
    else:
        db.add(
            ApplicationBankConsent(
                profile_id=profile.id,
                granted=payload.granted,
                method=payload.method,
                disclosure_version=disclosure["version"],
                disclosure_hash=disclosure["hash"],
                disclosure_text=disclosure["text"],
                product_scope=disclosure["product_scope"],
                consenter_name=payload.consenter_name,
                captured_by_user_id=user.id,
                ip_address=_client_ip(request),
                user_agent=(request.headers.get("user-agent") or "")[:400] or None,
            )
        )
    consent_action = "bank.consent.client" if profile.dealer_id else "bank.consent"
    await profiles.log_profile_action(
        db, profile, user, consent_action,
        "Recorded bank statement access authorization" if payload.granted else "Withdrew bank access authorization",
    )
    await db.commit()
    for item in await _profile_plaid_items(db, profile):
        if item.status != "active":
            continue
        if profile.dealer_id:
            background.add_task(_sync_dealer_plaid_item_background, item.id)
        else:
            background.add_task(sync_item_background, item.id)
    return await get_application_banks(profile_id, user, db)


@router.post("/{profile_id}/banks/link-token", response_model=ApplicationPlaidLinkTokenRead)
async def create_application_plaid_link_token(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationPlaidLinkTokenRead:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_profile_bank_client(profile, user)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    consent = (
        await dealer_bank_consent.has_consent(
            db, profile.dealer_id, policy.selected_products
        )
        if profile.dealer_id
        else await _application_consent_granted(db, profile.id, policy.selected_products)
    )
    if not consent:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Record bank access authorization before opening Plaid")
    try:
        token = await plaid_client.create_link_token(
            dealer_id=str(profile.id),
            dealer_name=await _profile_plaid_display_name(db, profile),
            requested_products=policy.selected_products,
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=token)


@router.post(
    "/{profile_id}/banks/{item_id}/update-link-token",
    response_model=ApplicationPlaidLinkTokenRead,
)
async def create_application_plaid_update_link_token(
    profile_id: UUID,
    item_id: UUID,
    payload: ApplicationPlaidUpdateLinkRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationPlaidLinkTokenRead:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_profile_bank_client(profile, user)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    consent = (
        await dealer_bank_consent.has_consent(
            db, profile.dealer_id, policy.selected_products
        )
        if profile.dealer_id
        else await _application_consent_granted(db, profile.id, policy.selected_products)
    )
    if not consent:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Accept the current bank disclosure before continuing")
    item = await _profile_plaid_item(db, profile, item_id)
    account_selection = payload.account_selection_enabled or item.update_mode_account_selection
    try:
        token = await plaid_client.create_update_link_token(
            access_token=plaid_lifecycle.decrypted_access_token(item),
            client_user_id=str(profile.id),
            display_name=await _profile_plaid_display_name(db, profile),
            account_selection_enabled=account_selection,
            add_products=plaid_policy.pending_products(item, policy),
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ApplicationPlaidLinkTokenRead(link_token=token)


@router.post(
    "/{profile_id}/banks/{item_id}/update-complete",
    response_model=ApplicationBankConnectionRead,
)
async def complete_application_plaid_update(
    profile_id: UUID,
    item_id: UUID,
    user: CurrentUser,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_profile_bank_client(profile, user)
    item = await _profile_plaid_item(db, profile, item_id)
    try:
        await plaid_lifecycle.complete_update(db, item)
    except plaid_client.PlaidUnavailable as exc:
        await db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "plaid.update_mode.completed.client",
        "Client repaired the business bank connection",
        target_type="plaid_item",
        target_id=item.id,
    )
    await db.commit()
    if profile.dealer_id:
        background.add_task(_sync_dealer_plaid_item_background, item.id)
    else:
        from app.services.application_plaid_sync import sync_item_background

        background.add_task(sync_item_background, item.id)
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


async def _make_primary(db: AsyncSession, profile: ApplicationProfile, item) -> None:
    model = DealerPlaidItem if profile.dealer_id else ApplicationPlaidItem
    predicate = DealerPlaidItem.dealer_id == profile.dealer_id if profile.dealer_id else ApplicationPlaidItem.profile_id == profile.id
    await db.execute(sa_update(model).where(predicate, model.id != item.id).values(is_primary_operating=False))
    item.is_primary_operating = True


async def _profile_plaid_item(
    db: AsyncSession, profile: ApplicationProfile, item_id: UUID
) -> DealerPlaidItem | ApplicationPlaidItem:
    model = DealerPlaidItem if profile.dealer_id else ApplicationPlaidItem
    predicate = (
        DealerPlaidItem.dealer_id == profile.dealer_id
        if profile.dealer_id
        else ApplicationPlaidItem.profile_id == profile.id
    )
    item = (
        await db.execute(select(model).where(model.id == item_id, predicate))
    ).scalar_one_or_none()
    if item is None or item.status == "removed" or item.environment != plaid_client.environment():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bank connection not found")
    return item


async def _profile_plaid_items(
    db: AsyncSession, profile: ApplicationProfile
) -> list[DealerPlaidItem | ApplicationPlaidItem]:
    model = DealerPlaidItem if profile.dealer_id else ApplicationPlaidItem
    predicate = (
        DealerPlaidItem.dealer_id == profile.dealer_id
        if profile.dealer_id
        else ApplicationPlaidItem.profile_id == profile.id
    )
    return list(
        (
            await db.execute(
                select(model).where(
                    predicate,
                    model.status != "removed",
                    model.environment == plaid_client.environment(),
                )
            )
        )
        .scalars()
        .all()
    )


@router.post("/{profile_id}/banks/exchange", response_model=ApplicationBankConnectionRead, status_code=status.HTTP_201_CREATED)
async def exchange_application_plaid_token(
    profile_id: UUID,
    payload: ApplicationPlaidExchange,
    background: BackgroundTasks,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_profile_bank_client(profile, user)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    consent = (
        await dealer_bank_consent.has_consent(
            db, profile.dealer_id, policy.selected_products
        )
        if profile.dealer_id
        else await _application_consent_granted(db, profile.id, policy.selected_products)
    )
    if not consent:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bank access authorization is required")
    try:
        access_token, plaid_item_id = await plaid_client.exchange_public_token(payload.public_token)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    model = DealerPlaidItem if profile.dealer_id else ApplicationPlaidItem
    existing = (await db.execute(select(model).where(model.item_id == plaid_item_id))).scalar_one_or_none()
    owner_id = existing.dealer_id if existing is not None and profile.dealer_id else existing.profile_id if existing is not None else None
    expected = profile.dealer_id if profile.dealer_id else profile.id
    if existing is not None and owner_id != expected:
        raise HTTPException(status.HTTP_409_CONFLICT, "This bank connection belongs to another file")
    if existing:
        item = existing
        item.encrypted_access_token = plaid_client.encrypt_token(access_token)
        item.environment = plaid_client.environment()
        item.status = "active"
        item.error = None
        item.update_mode_reason = None
        item.update_mode_account_selection = False
    else:
        item = model(
            **({"dealer_id": profile.dealer_id} if profile.dealer_id else {"profile_id": profile.id}),
            item_id=plaid_item_id,
            institution_name=payload.institution_name,
            encrypted_access_token=plaid_client.encrypt_token(access_token),
            environment=plaid_client.environment(),
            status="active",
            next_refresh_at=datetime.now(UTC),
        )
        db.add(item)
    await db.flush()
    try:
        await plaid_policy.reconcile_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        item.status = "error"
        item.error = str(exc)[:500]
    else:
        plaid_policy.mark_optional_statements_unavailable(item, policy)
    current = await profiles.bank_rows(db, profile)
    if payload.is_primary_operating or not any(row.is_primary_operating for row in current):
        await _make_primary(db, profile, item)
    connect_action = "plaid.connect.client" if profile.dealer_id else "plaid.connect"
    await profiles.log_profile_action(db, profile, user, connect_action, f"Connected {payload.institution_name or 'business bank'}", target_type="plaid_item", target_id=item.id)
    if not profile.dealer_id:
        from app.dealer_os.services import application_precall

        await application_precall.on_progress(db, profile, commit=False)
    await db.commit()
    await db.refresh(item)
    if profile.dealer_id:
        background.add_task(_sync_dealer_plaid_item_background, item.id)
    else:
        from app.services.application_plaid_sync import sync_item_background

        background.add_task(sync_item_background, item.id)
    rows = await profiles.bank_rows(db, profile)
    return next(row for row in rows if row.id == item.id)


@router.patch("/{profile_id}/banks/{item_id}", response_model=ApplicationBankConnectionRead)
async def update_application_bank(
    profile_id: UUID,
    item_id: UUID,
    payload: ApplicationPlaidItemPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationBankConnectionRead:
    profile = await profiles.load_profile(db, profile_id, user)
    if payload.is_primary_operating is not None:
        _require_profile_bank_client(profile, user)
    if payload.auto_refresh is not None and user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may change automatic refresh")
    item = await _profile_plaid_item(db, profile, item_id)
    if item.status == "revoked":
        raise HTTPException(status.HTTP_409_CONFLICT, "Reconnect this bank before updating it")
    if payload.auto_refresh is not None:
        item.auto_refresh = payload.auto_refresh
        if payload.auto_refresh and item.next_refresh_at is None and item.status == "active":
            item.next_refresh_at = datetime.now(UTC)
    if payload.is_primary_operating is True:
        await _make_primary(db, profile, item)
    elif payload.is_primary_operating is False and item.is_primary_operating:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Select another primary operating bank first")
    action = (
        "plaid.primary.client"
        if profile.dealer_id and payload.is_primary_operating is not None
        else "plaid.update"
    )
    await profiles.log_profile_action(db, profile, user, action, "Updated bank connection controls", target_type="plaid_item", target_id=item.id)
    await db.commit()
    return next(row for row in await profiles.bank_rows(db, profile) if row.id == item.id)


@router.post("/{profile_id}/banks/{item_id}/refresh", response_model=ApplicationPlaidRefreshRead)
async def refresh_application_bank(
    profile_id: UUID,
    item_id: UUID,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationPlaidRefreshRead:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may retry statement synchronization")
    profile = await profiles.load_profile(db, profile_id, user)
    item = await _profile_plaid_item(db, profile, item_id)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Refresh Plaid bank evidence",
        provider="Plaid",
        recipient=item.institution_name,
        effect=(
            "Retrieve Plaid Assets and bank-produced Statement PDFs for this connection"
            if policy.assets_enabled and policy.statements_enabled
            else "Retrieve a Plaid Asset Report for this file"
            if policy.assets_enabled
            else "Retrieve bank-produced Statement PDFs for this connection"
        ),
    )
    if profile.dealer_id:
        from app.dealer_os.services.plaid_sync import sync_item
    else:
        from app.services.application_plaid_sync import sync_item
    result = await sync_item(db, item, scheduled=True)
    await profiles.log_profile_action(db, profile, user, "plaid.refresh.recovery", "Retried statement synchronization", target_type="plaid_item", target_id=item.id)
    await db.commit()
    return ApplicationPlaidRefreshRead(**result)


@router.delete("/{profile_id}/banks/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_application_bank(
    profile_id: UUID,
    item_id: UUID,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    profile = await profiles.load_profile(db, profile_id, user)
    if user.role != Role.SUPER_ADMIN:
        _require_profile_bank_client(profile, user)
    item = await _profile_plaid_item(db, profile, item_id)
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Disconnect bank connection",
        provider="Plaid",
        recipient=item.institution_name,
        effect="Revoke the live provider connection while retaining collected statements",
    )
    was_primary = item.is_primary_operating
    try:
        await plaid_lifecycle.disconnect_item(db, item)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if was_primary:
        replacement = next(
            (candidate for candidate in await _profile_plaid_items(db, profile) if candidate.id != item.id),
            None,
        )
        if replacement:
            await _make_primary(db, profile, replacement)
    action = (
        "plaid.disconnect.recovery"
        if user.role == Role.SUPER_ADMIN
        else "plaid.disconnect.client"
    )
    await profiles.log_profile_action(db, profile, user, action, "Disconnected bank; previously collected statements were retained", target_type="plaid_item", target_id=item.id)
    await db.commit()


def _require_asset_report_staff(user: User) -> None:
    if user.role in {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only scoped underwriting staff may manage Asset Reports")


async def _profile_asset_report(
    db: AsyncSession, profile: ApplicationProfile, report_id: UUID
) -> PlaidAssetReport:
    predicate = (
        PlaidAssetReport.dealer_id == profile.dealer_id
        if profile.dealer_id
        else PlaidAssetReport.profile_id == profile.id
    )
    report = (
        await db.execute(
            select(PlaidAssetReport).where(
                PlaidAssetReport.id == report_id, predicate, PlaidAssetReport.environment == plaid_client.environment()
            )
        )
    ).scalar_one_or_none()
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset Report not found")
    return report


@router.post(
    "/{profile_id}/asset-reports",
    response_model=PlaidAssetReportRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_application_asset_report(
    profile_id: UUID,
    payload: PlaidAssetReportCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PlaidAssetReport:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_asset_report_staff(user)
    policy, _policy_owner = await plaid_policy.for_profile(db, profile)
    if not policy.assets_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "plaid_product_disabled", "product": "assets"},
        )
    consent = (
        await dealer_bank_consent.has_consent(db, profile.dealer_id, ["assets"])
        if profile.dealer_id
        else await _application_consent_granted(db, profile.id, ["assets"])
    )
    if not consent:
        raise HTTPException(status.HTTP_409_CONFLICT, "The client must accept the current bank disclosure first")
    await _require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Create Plaid Asset Report",
        provider="Plaid",
        recipient=None,
        effect=f"Request a live {payload.days_requested}-day lender-ready Asset Report",
    )
    try:
        report = await plaid_lifecycle.create_asset_report(
            db,
            items=await _profile_plaid_items(db, profile),
            dealer_id=profile.dealer_id,
            profile_id=None if profile.dealer_id else profile.id,
            days_requested=payload.days_requested,
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "plaid.asset_report.requested",
        "Requested a lender-ready Plaid Asset Report",
        target_type="plaid_asset_report",
        target_id=report.id,
        metadata={"days_requested": report.days_requested},
    )
    await db.commit()
    await db.refresh(report)
    return report


@router.get("/{profile_id}/asset-reports/{report_id}/pdf")
async def download_application_asset_report(
    profile_id: UUID,
    report_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Response:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_asset_report_staff(user)
    report = await _profile_asset_report(db, profile, report_id)
    if report.status not in {"ready", "ingested"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "Asset Report is not ready")
    try:
        content = await plaid_lifecycle.report_pdf(db, report)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="asset-report-{report.id}.pdf"'},
    )


@router.delete(
    "/{profile_id}/asset-reports/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_application_asset_report(
    profile_id: UUID,
    report_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may remove an Asset Report")
    profile = await profiles.load_profile(db, profile_id, user)
    report = await _profile_asset_report(db, profile, report_id)
    try:
        await plaid_lifecycle.remove_asset_report(db, report)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "plaid.asset_report.removed",
        "Removed a Plaid Asset Report because it was no longer needed",
        target_type="plaid_asset_report",
        target_id=report.id,
    )
    await db.commit()


@router.delete("/{profile_id}/banks", status_code=status.HTTP_204_NO_CONTENT)
async def purge_application_banks_on_offboarding(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin may purge bank connections")
    profile = await profiles.load_profile(db, profile_id, user)
    try:
        removed = await plaid_lifecycle.purge_owner_connections(
            db,
            dealer_id=profile.dealer_id,
            profile_id=None if profile.dealer_id else profile.id,
        )
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "plaid.offboarding_purge",
        "Removed all live Plaid Items and Asset Reports during offboarding",
        metadata={"removed_items": removed},
    )
    await db.commit()


@router.get("/{profile_id}/evidence", response_model=ApplicationEvidenceRead)
async def get_application_evidence(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationEvidenceRead:
    profile = await profiles.load_profile(db, profile_id, user)
    state = await profiles.evidence_state(db, profile)
    for file in state.files:
        file.preview_url = (
            profiles.evidence_preview_endpoint(profile.id, file.id)
            if _can_review_manual_bank_evidence(user)
            else None
        )
    return state


async def _evidence_version_upload_intake(db: AsyncSession, profile: ApplicationProfile, user: User):
    """Use the existing intake upload gates, including ownership and signing."""
    from app.routers import dealer_ai_intake as core
    from app.services.partner_client_authority import require_scope

    await require_scope(db, profile, user, "upload_financial_documents")

    if not profile.intake_id:
        if user.role == Role.SUPER_ADMIN:
            return None
        raise HTTPException(403, "This file's existing document upload workflow is required")
    if user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        intake = await core._load_admin_dealer_lead(db, profile.intake_id)
    elif user.role in {Role.BROKER, Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
        await core._require_dealer_partner(user, db)
        intake = await core._load_broker_dealer_lead(db, user, profile.intake_id)
    elif user.role == Role.CLIENT:
        intake = await core._load_client_intake(db, user, profile.intake_id)
    else:
        raise HTTPException(403, "This file's existing document upload workflow is required")
    if intake.bucket_id != profile.primary_bucket_id:
        raise HTTPException(409, "The application evidence source changed; reload before uploading")
    return intake


@router.get("/{profile_id}/evidence/files/{file_id}/versions")
async def application_evidence_document_versions(
    profile_id: UUID, file_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db),
):
    from app.services.document_versions import history

    profile = await profiles.load_profile(db, profile_id, user)
    if profile.primary_bucket_id is None:
        raise HTTPException(404, "Evidence file not found")
    from app.services.provenance import is_internal_package_output
    source = await db.get(BucketFile, file_id)
    if source is None or source.bucket_id != profile.primary_bucket_id or is_internal_package_output(source):
        raise HTTPException(404, "Evidence file not found")
    try:
        await _evidence_version_upload_intake(db, profile, user)
        can_upload = True
    except HTTPException:
        can_upload = False
    return await history(db, profile.primary_bucket_id, file_id,
                         can_upload=can_upload, can_preview=_can_review_manual_bank_evidence(user))


@router.post("/{profile_id}/evidence/files/upload-init", response_model=BucketFileUploadInitResponse)
async def application_evidence_upload_init(
    profile_id: UUID, payload: BucketEvidenceUploadInit, request: Request, user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> BucketFileUploadInitResponse:
    from app.routers import buckets, dealer_ai_intake
    from app.schemas.bucket import BucketFileUploadInit
    from app.services.arf_channel import require_bucket_hosted_permission

    profile = await profiles.load_profile(db, profile_id, user)
    if profile.primary_bucket_id is None:
        raise HTTPException(404, "Evidence file not found")
    await require_bucket_hosted_permission(db, profile.primary_bucket_id, capability="document_sharing")
    intake = await _evidence_version_upload_intake(db, profile, user)
    if intake is not None:
        parsed = dealer_ai_intake.DealerFileUploadInit.model_validate(payload.model_dump())
        return await dealer_ai_intake._start_upload(db, intake, parsed, request,
            actor_name=user.name or "Underwriter", actor_email=user.email,
            actor=None if user.role == Role.CLIENT else user,
            source_kind="client_room" if user.role == Role.CLIENT else "dealer_partner" if user.role in {Role.BROKER, Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} else "internal_upload",
            source_detail="Application evidence document version")
    parsed = BucketFileUploadInit.model_validate({**payload.model_dump(), "uploader_name": user.name or "Underwriter", "uploader_email": user.email})
    return await buckets.admin_upload_init(profile.primary_bucket_id, parsed, request, user, db)


@router.post("/{profile_id}/evidence/files/complete", response_model=BucketFileRead)
async def application_evidence_upload_complete(
    profile_id: UUID, payload: BucketUploadComplete, request: Request, background: BackgroundTasks,
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> BucketFileRead:
    from app.routers import buckets, dealer_ai_intake

    profile = await profiles.load_profile(db, profile_id, user)
    if profile.primary_bucket_id is None:
        raise HTTPException(404, "Evidence file not found")
    intake = await _evidence_version_upload_intake(db, profile, user)
    if intake is not None:
        return await dealer_ai_intake._complete_upload(db, intake, dealer_ai_intake.DealerUploadComplete.model_validate(payload.model_dump()), request,
            actor_name=user.name or "Underwriter", actor_email=user.email)
    return await buckets.admin_upload_complete(profile.primary_bucket_id, payload, background, request, user, db)


@router.get("/{profile_id}/evidence/files/{file_id}/url")
async def get_application_evidence_file_url(
    profile_id: UUID,
    file_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    expected_content_hash: Annotated[str | None, Query(pattern=r"^[a-fA-F0-9]{64}$")] = None,
    download: bool = False,
) -> dict:
    if not _can_review_manual_bank_evidence(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Evidence review role required")
    profile = await profiles.load_profile(db, profile_id, user)
    primary_id = getattr(profile, "primary_bucket_id", None)
    file = await db.get(BucketFile, file_id) if primary_id is not None else None
    from app.services.provenance import is_internal_package_output

    # Primary evidence (including its history) already has exact ownership.
    # Only external linked files need the complete selected-evidence inventory.
    own_file = (file is not None and getattr(file, "bucket_id", None) == primary_id
                and not is_internal_package_output(file))
    if not own_file:
        evidence = await profiles.evidence_state(db, profile)
        if file_id not in {row.id for row in evidence.files}:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
        if file is None:
            file = await db.get(BucketFile, file_id)
    if file is None or file.status != "uploaded" or file.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
    if expected_content_hash is not None and (
        not file.content_hash or file.content_hash.casefold() != expected_content_hash.casefold()
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "code": "evidence_source_changed",
            "message": "The cited document version changed. Review the current source before relying on this reference.",
        })
    from starlette.concurrency import run_in_threadpool

    from app.routers.buckets import _download_url, _sheet_preview_payload

    await profiles.log_profile_action(db, profile, user, "evidence.preview", f"Opened {file.file_name}", target_type="file", target_id=file.id)
    await db.commit()
    # Spreadsheets also come back as parsed sheets so the evidence workspace
    # can show the rows the AI read instead of forcing a download.
    result: dict = {
        "url": _download_url(file.s3_key, file_name=file.file_name, disposition="attachment" if download else "inline", content_type=file.content_type,
                             **({"version_id": file.s3_version_id} if getattr(file, "s3_version_id", None) else {})),
        "expires_in": 900,
        "file": {"id": file.id, "file_name": file.file_name, "content_type": file.content_type,
                 "size_bytes": getattr(file, "size_bytes", None), "created_at": getattr(file, "created_at", None),
                 "content_hash": getattr(file, "content_hash", None)},
    }
    sheets = await run_in_threadpool(_sheet_preview_payload, file)
    if sheets is not None:
        result["sheets"] = sheets
    return result


def _classification_dict(profile: ApplicationProfile) -> dict:
    return {
        "vertical": profile.vertical,
        "funding_category": profile.funding_category,
        "entity_type": profile.entity_type,
        "industry": profile.industry,
        "subindustry": profile.subindustry,
        "naics_code": profile.naics_code,
        "naics_label": profile.naics_label,
        "custom_industry": profile.custom_industry,
        # Stringified because this snapshot is written straight into the
        # classification_state JSONB column and into the audit trail. Leaving
        # them as UUIDs made the encode fail at flush time, which surfaced as a
        # 500 from whatever line happened to trigger the autoflush.
        "industry_entry_id": str(profile.industry_entry_id) if profile.industry_entry_id else None,
        "subindustry_entry_id": str(profile.subindustry_entry_id) if profile.subindustry_entry_id else None,
        "activity_entry_id": str(profile.activity_entry_id) if profile.activity_entry_id else None,
    }


async def _validated_classification(db: AsyncSession, profile: ApplicationProfile, payload: ClassificationPatch) -> dict:
    values = payload.model_dump()
    selected: dict[int, ApplicationTaxonomyEntry] = {}
    for level, field in ((2, "industry_entry_id"), (3, "subindustry_entry_id"), (6, "activity_entry_id")):
        entry_id = values.get(field)
        if entry_id is None:
            continue
        entry = await db.get(ApplicationTaxonomyEntry, entry_id)
        visible = entry and (entry.status in {"official", "approved"} or (entry.status == "pending" and entry.originating_profile_id == profile.id))
        if not visible or entry.level != level:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Select a valid level-{level} classification")
        selected[level] = entry
    if 3 in selected and selected[3].parent_id != values.get("industry_entry_id"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Subindustry does not belong to the selected industry")
    if 6 in selected and selected[6].parent_id != values.get("subindustry_entry_id"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "NAICS activity does not belong to the selected subindustry")
    if 2 in selected:
        values["industry"] = selected[2].label
    if 3 in selected:
        values["subindustry"] = selected[3].label
    if 6 in selected:
        values["naics_code"] = selected[6].code
        values["naics_label"] = selected[6].label
    return values


@router.post("/{profile_id}/classification/preview", response_model=ClassificationPreview)
async def preview_application_classification(
    profile_id: UUID,
    payload: ClassificationPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ClassificationPreview:
    profile = await profiles.load_profile(db, profile_id, user)
    after = await _validated_classification(db, profile, payload)
    return ClassificationPreview(
        profile_id=profile.id,
        current_revision=profile.classification_revision,
        before=_classification_dict(profile),
        after=after,
        effects=[
            "Existing evidence and completed credit history will be preserved",
            "Document requirements and readiness blockers will be recalculated",
            "Previous AI conclusions will be marked stale and a fresh review queued",
        ],
    )


@router.post("/{profile_id}/classification/confirm", response_model=ApplicationProfileRead)
async def confirm_application_classification(
    profile_id: UUID,
    payload: ClassificationConfirm,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProfileRead:
    profile = await profiles.load_profile(db, profile_id, user)
    await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
    if profile.classification_revision != payload.expected_revision:
        raise HTTPException(status.HTTP_409_CONFLICT, "Classification changed; review the latest values before confirming")
    before = _classification_dict(profile)
    values = await _validated_classification(db, profile, ClassificationPatch(**payload.model_dump(exclude={"expected_revision"})))
    # The same rule every other writer applies, so the panel can send a label
    # and the column still holds one vocabulary.
    if values.get("funding_category") is not None:
        values["funding_category"] = canonical_funding_category(values["funding_category"])
    for key, value in values.items():
        setattr(profile, key, value)
    profile.classification_revision += 1
    profile.classified_at = datetime.now(UTC)
    profile.classified_by_user_id = user.id
    profile.backfill_needs_review = False
    entry_status = "canonical"
    for entry_id in (profile.industry_entry_id, profile.subindustry_entry_id, profile.activity_entry_id):
        if entry_id:
            entry = await db.get(ApplicationTaxonomyEntry, entry_id)
            if entry and entry.status == "pending":
                entry_status = "pending"
                break
    profile.classification_provenance = {
        "source": "operator_confirmed",
        "taxonomy_version": profile.taxonomy_version,
        "confirmed_at": profile.classified_at.isoformat(),
        "entry_status": entry_status,
    }
    profile.classification_state = {"analysis_status": "stale", "previous": before, "current": _classification_dict(profile)}
    if profile.intake_id:
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        if intake:
            intake.loan_purpose = profile.funding_category
            state = dict(intake.intake_state or {})
            detail = dict(state.get("main_street_details") or {})
            detail.update({"industry": profile.industry, "subindustry": profile.subindustry, "entity_type": profile.entity_type, "naics_code": profile.naics_code, "naics_label": profile.naics_label})
            state["main_street_details"] = detail
            intake.intake_state = state
            from app.services.operator_file_links import queue_link_change_review

            review = await queue_link_change_review(db, intake=intake, requested_by_user_id=user.id)
            if review is not None:
                intake.latest_review_id = review.id
    await profiles.log_profile_action(db, profile, user, "classification.confirm", "Changed file classification and queued requirement review", metadata={"before": before, "after": _classification_dict(profile), "revision": profile.classification_revision})
    await db.commit()
    await db.refresh(profile)
    return await profiles.profile_read_current(db, profile, include_economics=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC})


@router.get("/{profile_id}/audit", response_model=list[UnifiedAuditEvent])
async def get_application_audit(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    limit: int = 250,
) -> list[UnifiedAuditEvent]:
    profile = await profiles.load_profile(db, profile_id, user)
    return await profiles.audit_events(db, profile, min(max(limit, 1), 500), viewer=user)


# ---------------------------------------------------------------------------
# Personal financial statements
#
# Staff-facing. The borrower's own routes live on the public token; these exist
# so the desk can retrieve a statement, correct it, or fill one in on a client's
# behalf — none of which was possible while the form's rows were discarded.
# ---------------------------------------------------------------------------

_STATEMENT_DENIED_ROLES = {Role.CLIENT, Role.DEALER, Role.VENDOR, Role.LENDER}


def _require_statement_staff(user: User) -> None:
    if user.role in _STATEMENT_DENIED_ROLES:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only scoped staff may work on a financial statement"
        )


async def _require_partner_form_write(db, profile, user, *, submit=False):
    from app.services.partner_client_authority import require_scope

    await require_scope(db, profile, user, "prepare_financial_forms")
    if submit:
        await require_scope(db, profile, user, "submit_to_qc")


async def _require_financial_sharing_staff(db, profile, user):
    from app.services.partner_client_authority import applies

    if await applies(db, profile, user):
        raise HTTPException(403, "Use the client's secure room; external financial sharing requires underwriting review")


async def _statement_or_404(
    db: AsyncSession, profile: ApplicationProfile, statement_id: UUID
) -> FinancialStatement:
    statement = await db.get(FinancialStatement, statement_id)
    if statement is None or statement.profile_id != profile.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Financial statement not found")
    return statement


async def _owner_links(
    db: AsyncSession, profile: ApplicationProfile, statement: FinancialStatement
) -> list[FinancialStatementOwnerLink]:
    """The applicants a statement covers, named for display.

    Names come from whichever owner table this file uses, so the panel can show
    "Applies to John and Mary" without the caller knowing which storage backs it.
    """
    rows = (
        (
            await db.execute(
                select(FinancialStatementOwner).where(
                    FinancialStatementOwner.statement_id == statement.id
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    by_id = {owner.id: owner for owner in await profiles.owner_rows(db, profile)}
    # Active workflows must ignore archived owners, but a retained historical
    # statement still needs to identify the people it covered. Load only the
    # archived application-owner rows explicitly referenced by this statement;
    # they remain read-only and are never offered for a new link.
    if profile.dealer_id is None:
        missing_application_owner_ids = {
            row.application_owner_id
            for row in rows
            if row.application_owner_id is not None
            and row.application_owner_id not in by_id
        }
        if missing_application_owner_ids:
            archived_owners = (
                (
                    await db.execute(
                        select(ApplicationOwner).where(
                            ApplicationOwner.profile_id == profile.id,
                            ApplicationOwner.id.in_(missing_application_owner_ids),
                            ApplicationOwner.archived_at.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            by_id.update({owner.id: owner for owner in archived_owners})
    links: list[FinancialStatementOwnerLink] = []
    for row in rows:
        owner_id = row.application_owner_id or row.dealer_owner_id
        owner = by_id.get(owner_id)
        links.append(
            FinancialStatementOwnerLink(
                owner_id=owner_id,
                storage="dealer" if row.dealer_owner_id else "application",
                name=getattr(owner, "full_name", None) if owner else None,
            )
        )
    return links


async def _statement_read(
    db: AsyncSession, profile: ApplicationProfile, statement: FinancialStatement
) -> FinancialStatementRead:
    payload = financial_statements.serialize(statement)
    payload["owners"] = await _owner_links(db, profile, statement)
    draft = await managed_snapshot(db, profile, "pfs", statement_id=statement.id)
    if draft:
        payload["body"] = draft["body"]
    return FinancialStatementRead(**payload)


async def _apply_owner_links(
    db: AsyncSession,
    profile: ApplicationProfile,
    statement: FinancialStatement,
    owners: list[FinancialStatementOwnerLink],
) -> None:
    """Attach the statement to the applicants it speaks for.

    Ids are checked against this file's own owners, so a statement cannot be
    pointed at somebody on another file.
    """
    valid = {owner.id for owner in await profiles.owner_rows(db, profile)}
    unknown = [link.owner_id for link in owners if link.owner_id not in valid]
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Those owners are not on this file",
        )
    dealer_backed = profile.dealer_id is not None
    await financial_statements.link_owners(
        db,
        statement,
        application_owner_ids=[link.owner_id for link in owners] if not dealer_backed else [],
        dealer_owner_ids=[link.owner_id for link in owners] if dealer_backed else [],
    )



async def _personal_financials_slot(
    db: AsyncSession, profile: ApplicationProfile
) -> BucketRequestedDocument:
    if profile.primary_bucket_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This file has no document room to file the statement in"
        )
    requested = (
        await db.execute(
            select(BucketRequestedDocument).where(
                BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                BucketRequestedDocument.category == "Personal Financials",
            )
        )
    ).scalars().first()
    if requested is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A personal financial statement is not requested on this file",
        )
    return requested


async def _file_statement(
    db: AsyncSession,
    profile: ApplicationProfile,
    statement: FinancialStatement,
    *,
    requested_document: BucketRequestedDocument,
    actor_name: str,
    actor_email: str,
    actor_user_id: UUID | None,
    summary_suffix: str,
) -> None:
    """Generate the sheet and satisfy the request.

    One function for both ways a statement gets filed — the borrower pressing
    Save on their own link, and the desk completing one for them. They differ
    only in who the actor is, and that difference is recorded rather than
    reimplemented: `actor_user_id` is null for a borrower, which is what
    `filled_by_staff` reads.
    """
    statement_date = (
        statement.statement_date.isoformat() if statement.statement_date else "not stated"
    )
    applicant = (statement.body or {}).get("applicant") or {}
    label = f"Personal Financial Statement — {applicant.get('name') or 'applicant'}"

    stored = await drafted_forms.refresh_form_pdf(
        db,
        bucket_id=profile.primary_bucket_id,
        upload_link_id=None,
        requested_document=requested_document,
        pdf_bytes=dealer_forms_pdf.render_pfs_413_pdf(
            body=statement.body or {}, statement_date=statement_date
        ),
        file_label=label,
        classification="personal_financial_statement",
        key_facts=pfs_schema.key_facts(statement.body or {}, statement_date=statement_date),
        actor_name=actor_name,
        actor_email=actor_email,
        summary=f"{label} {summary_suffix}",
                       # Submit is what marks the requirement met; a draft save
                       # refreshes the same document without flipping it.
                       mark_uploaded=True,
                   )
    await financial_statements.save_statement(
        db,
        profile,
        body=statement.body or {},
        status="submitted",
        actor_user_id=actor_user_id,
        statement=statement,
    )
    statement.bucket_file_id = stored.id

@router.get("/financial-statements/schema")
async def financial_statement_schema(user: CurrentUser) -> dict:
    """The Form 413 field set, served rather than duplicated.

    The old form hardcoded its labels and liquidity flags in the browser and
    again in the backend, with a comment asking that the two be kept in sync by
    hand. They drifted; `pfs_total_liquid_assets` gates programme eligibility,
    so the drift mattered.
    """
    _require_statement_staff(user)
    return pfs_schema.describe()


@router.get("/financial-forms/schema/{kind}")
async def business_statement_form_schema(kind: str, user: CurrentUser) -> dict:
    """The profit-and-loss or balance-sheet field set, served so the browser
    renders from it rather than duplicating it. Same reasoning as the 413."""
    _require_statement_staff(user)
    if kind == "operating_plan":
        from app.services.operating_plan_schema import describe

        return describe()
    if kind == "real_estate_schedule":
        from app.services.real_estate_schema import describe

        return describe()
    if kind not in business_statement_schema.KINDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    return business_statement_schema.describe(kind)


@router.get("/{profile_id}/financial-statements", response_model=list[FinancialStatementRead])
async def list_financial_statements(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> list[FinancialStatementRead]:
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    rows = await financial_statements.for_profile(db, profile.id)
    return [await _statement_read(db, profile, row) for row in rows]


@router.post(
    "/{profile_id}/financial-statements",
    response_model=FinancialStatementRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_financial_statement(
    profile_id: UUID,
    payload: FinancialStatementWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialStatementRead:
    """Start a statement, or record one a borrower gave us another way.

    Saved as a draft. Submitting is a separate call, because that is the step
    that generates the PDF and satisfies the checklist item, and staff building
    one from a phone call should be able to stop halfway.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user)
    statement = await financial_statements.save_statement(
        db,
        profile,
        body=payload.body or pfs_schema.empty_body(),
        statement_date=payload.statement_date,
        status="draft",
        actor_user_id=user.id,
    )
    await _apply_owner_links(db, profile, statement, payload.owners)
    await profiles.log_profile_action(
        db, profile, user, "financial_statement.created",
        "Started a personal financial statement",
        target_type="financial_statement", target_id=statement.id,
    )
    await db.commit()
    await db.refresh(statement)
    return await _statement_read(db, profile, statement)


@router.patch(
    "/{profile_id}/financial-statements/{statement_id}", response_model=FinancialStatementRead
)
async def update_financial_statement(
    profile_id: UUID,
    statement_id: UUID,
    payload: FinancialStatementWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialStatementRead:
    """Correct a statement, including one already submitted.

    A submitted statement stays submitted: the checklist row is not re-flipped
    and `submitted_at` is not moved, because re-submitting is an explicit act.
    The filed PDF and its key facts are refreshed, though — the figures the
    desk and the AI read come out of that analysis, and leaving them at the
    typo means every reader downstream keeps reading the typo.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user)
    statement = await _statement_or_404(db, profile, statement_id)
    managed = await managed_snapshot(db, profile, "pfs", statement_id=statement_id)
    if managed:
        await stage_legacy_body(db, profile, managed, payload.body or {}, actor=user)
        await db.commit()
        return await _statement_read(db, profile, statement)
    if statement.status == "submitted":
        await _require_partner_form_write(db, profile, user, submit=True)
    await financial_statements.save_statement(
        db,
        profile,
        body=payload.body,
        statement_date=payload.statement_date,
        status=statement.status,
        actor_user_id=user.id,
        statement=statement,
    )
    await _apply_owner_links(db, profile, statement, payload.owners)
    await profiles.log_profile_action(
        db, profile, user, "financial_statement.updated",
        "Edited a personal financial statement",
        target_type="financial_statement", target_id=statement.id,
    )
    await db.commit()
    await db.refresh(statement)
    # After the commit and never able to fail it: the PDF behind the statement
    # is queued rather than redrawn, so it lands 120 seconds after the last
    # edit instead of on every save of a form somebody is still typing into.
    # Does not satisfy the checklist row.
    await drafted_forms.enqueue_form_refresh(
        db, profile, "pfs",
        actor_name=user.name or user.email, actor_email=user.email,
    )
    return await _statement_read(db, profile, statement)


@router.post(
    "/{profile_id}/financial-statements/{statement_id}/submit",
    response_model=FinancialStatementRead,
)
async def submit_financial_statement(
    profile_id: UUID,
    statement_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialStatementRead:
    """Generate the sheet and satisfy the checklist item.

    Files the PDF exactly as a borrower's own upload would be filed, through the
    same helper, so the two cannot drift apart about what counts as satisfying a
    request. `submitted_by_user_id` records that staff completed it, which the
    audit trail should be able to tell apart from the borrower doing it.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user, submit=True)
    statement = await _statement_or_404(db, profile, statement_id)
    managed = await managed_snapshot(db, profile, "pfs", statement_id=statement_id)
    if managed:
        await stage_legacy_body(db, profile, managed, managed["body"], actor=user, submit=True)
        await db.commit()
        await db.refresh(statement)
        return await _statement_read(db, profile, statement)
    requested = await _personal_financials_slot(db, profile)
    await _file_statement(
        db,
        profile,
        statement,
        requested_document=requested,
        actor_name=user.name or user.email,
        actor_email=user.email,
        actor_user_id=user.id,
        summary_suffix=f"completed by {user.name or user.email} on the borrower's behalf.",
    )
    await profiles.log_profile_action(
        db, profile, user, "financial_statement.submitted",
        "Filed a personal financial statement on the borrower's behalf",
        target_type="financial_statement", target_id=statement.id,
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="document.received",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"{_FORM_LABEL['pfs']} was submitted",
        actor=user,
        target_type="financial_statement",
        target_id=statement.id,
    )
    await db.commit()
    await db.refresh(statement)
    return await _statement_read(db, profile, statement)


@router.post(
    "/{profile_id}/financial-statements/{statement_id}/link",
    status_code=status.HTTP_201_CREATED,
)
async def mint_financial_statement_link(
    profile_id: UUID,
    statement_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """A link that opens this statement and nothing else.

    The token is returned once and stored only as a hash, so a lost link is
    reminted rather than looked up. It expires, because an open link with no end
    date is a permanent credential to someone's finances sitting in whatever
    inbox it was forwarded to.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_financial_sharing_staff(db, profile, user)
    statement = await _statement_or_404(db, profile, statement_id)
    link, token = await financial_statements.mint_link(
        db,
        profile,
        kind="pfs",
        statement_id=statement.id,
        created_by=user.id,
    )
    managed = await managed_snapshot(db, profile, "pfs", statement_id=statement_id)
    if managed:
        link.financial_family_id = UUID(managed["family_id"])
    await profiles.log_profile_action(
        db, profile, user, "financial_statement.link_minted",
        "Created a share link for a personal financial statement",
        target_type="financial_statement", target_id=statement.id,
    )
    await db.commit()
    return {
        "url": f"{get_settings().frontend_app_url.rstrip('/')}/forms/pfs/{token}",
        "expires_at": link.expires_at,
    }


# ---------------------------------------------------------------------------
# The borrower's own view of one form. No login, no access code — the token is
# the whole credential, which is why it is hashed at rest and expires.
# ---------------------------------------------------------------------------


async def _open_link_or_404(db: AsyncSession, token: str):
    link = await financial_statements.link_for_token(db, token)
    if link is None or link.kind not in form_kinds.financial_kinds():
        # One message for "never existed", "expired" and "revoked". Telling them
        # apart would confirm which tokens are real to anyone probing.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link is no longer available")
    if link.kind in {"real_estate_schedule", "operating_plan"} and not getattr(link, "financial_family_id", None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link is no longer available")
    if link.kind == "operating_plan":
        from app.models.financial_form_version import FinancialFormFamily, FinancialFormVersion
        from app.services.operating_plan_goals import require_goal

        profile = await db.get(ApplicationProfile, link.profile_id)
        family = await db.get(FinancialFormFamily, link.financial_family_id)
        if profile is None or family is None or family.profile_id != profile.id or family.kind != "operating_plan":
            raise HTTPException(404, "This link is no longer available")
        version = await db.get(FinancialFormVersion, family.current_version_id) if family.current_version_id else None
        if version is not None and version.family_id != family.id:
            raise HTTPException(404, "This link is no longer available")
        await require_goal(db, profile)
    return link


async def _client_link_snapshot(db: AsyncSession, profile, link):
    """Adopt existing links into their exact versioned form, never another owner."""
    from app.services import client_financial_forms

    if isinstance(getattr(db, "info", None), dict):
        snapshot = await client_financial_forms.ensure_snapshot(db, profile, link.kind,
            statement_id=link.statement_id if link.kind == "pfs" else None,
            family_id=getattr(link, "financial_family_id", None))
    else:
        # Lightweight historical adapters have no workspace transaction state.
        snapshot = await managed_snapshot(db, profile, link.kind,
            statement_id=link.statement_id if link.kind == "pfs" else None,
            family_id=getattr(link, "financial_family_id", None))
    if snapshot is not None:
        link.financial_family_id = UUID(snapshot["family_id"])
    return snapshot


def _client_form_response(snapshot: dict, link, token: str) -> dict:
    from app.services import client_financial_forms

    can_edit = getattr(link, "permission", "edit") == "edit"
    result = {"body": client_financial_forms.client_body(link.kind, snapshot["body"], can_edit=can_edit),
        "workspace": client_financial_forms.workspace_metadata(snapshot,
            pdf_base=f"/api/v1/application-profiles/public/financial-forms/{token}/versions"),
        "permission": getattr(link, "permission", "edit"), "can_edit": can_edit}
    if link.kind == "debt_schedule":
        result["completion"] = snapshot.get("completion")
    if link.kind == "operating_plan":
        result["completion"] = snapshot.get("completion")
        result["released_cash_flow"] = (snapshot.get("completion") or {}).get("released_cash_flow")
        result["goal"] = snapshot.get("goal")
    if snapshot.get("saved_version"):
        result["saved_version"] = next((row for row in result["workspace"]["versions"]
            if row["id"] == snapshot["saved_version"]["id"]), snapshot["saved_version"])
    return result


@router.get("/public/financial-forms/{token}/versions/{version_id}/pdf")
async def public_financial_version_pdf(token: str, version_id: UUID, db: AsyncSession = Depends(get_db)) -> Response:
    """An immutable PDF belonging to exactly the form this link opens."""
    from app.services import financial_workspace

    link = await _open_link_or_404(db, token)
    profile = await db.get(ApplicationProfile, link.profile_id)
    snapshot = await _client_link_snapshot(db, profile, link)
    family, _version = await financial_workspace.version_for_profile(db, profile, version_id)
    if snapshot is None or str(family.id) != snapshot["family_id"] or family.kind != link.kind:
        raise HTTPException(404, "Financial version not found")
    content, filename = await financial_workspace.version_pdf(db, profile, version_id)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", filename) or "financial-version.pdf"
    await db.commit()
    return Response(content, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{safe_name}"', "Cache-Control": "no-store"})


@router.get("/public/financial-forms/{token}")
async def public_financial_form(token: str, db: AsyncSession = Depends(get_db)) -> dict:
    link = await _open_link_or_404(db, token)
    profile = await db.get(ApplicationProfile, link.profile_id)
    link.last_used_at = datetime.now(UTC)

    # Who the file says this is. Seeds blanks on both forms so a borrower is not
    # asked their own business name by the people already lending to them.
    prefill = await financial_statements.form_prefill(db, profile)

    if link.kind == "debt_schedule":
        # Seeded from what the file already holds, so the borrower confirms and
        # corrects rather than retyping what we know.
        body = await financial_statements.debt_body_for_profile(db, profile, origin="client_form")
        if not str(body.get("business_name") or "").strip() and prefill.get("business_name"):
            body = {**body, "business_name": prefill["business_name"]}
        schema = {"columns": list(financial_statements.DEBT_COLUMNS)}
    elif link.kind == "operating_plan":
        from app.services import operating_plan_schema

        body, schema = operating_plan_schema.empty_body(), operating_plan_schema.describe()
    elif link.kind == "real_estate_schedule":
        from app.services import real_estate_schema

        body, schema = real_estate_schema.empty_body(), real_estate_schema.describe()
    elif link.kind in business_statement_schema.KINDS:
        # No statement id on these links: the latest row of the kind is the
        # form, seeded with the business name when it is blank.
        body, _statement = await business_statements.body_for_profile(
            db, profile, link.kind, prefill
        )
        schema = business_statement_schema.describe(link.kind)
    else:
        statement = (
            await db.get(FinancialStatement, link.statement_id) if link.statement_id else None
        )
        body = (statement.body if statement else None) or pfs_schema.empty_body()
        body = financial_statements.seed_pfs_applicant(body, prefill)
        schema = pfs_schema.describe()

    managed = await _client_link_snapshot(db, profile, link)
    if managed:
        response = _client_form_response(managed, link, token)
        body = response["body"]
        if link.kind == "operating_plan":
            from app.services.operating_plan_service import client_preview

            response["operating_plan"] = await client_preview(db, profile, body, current=managed["body"])
    # Whose statement this link opens. A personal statement is one person's, so
    # the page names them and is seeded with their own details, not the
    # primary owner's: a co-owner must not find somebody else's name on theirs.
    statement_for = None
    if link.kind == "pfs" and getattr(link, "financial_family_id", None):
        from app.services import owner_statements

        person = await owner_statements.person_for_family(db, profile, link.financial_family_id)
        if person is not None:
            prefill = await financial_statements.form_prefill(db, profile, owner=person)
            statement_for = owner_statements.owner_name(person) or None
    await db.commit()
    return {
        "kind": link.kind,
        "schema": schema,
        "body": body,
        # Present only on a personal statement that is tied to one owner.
        **({"statement_for": statement_for} if statement_for else {}),
        # Drives the thank-you state, so a reload returns to it rather than to
        # a form the borrower has already finished with.
        "completed": link.completed_at is not None,
        # This read `getattr(profile, "legal_entity_name", None)` against an
        # attribute the model does not have, so it was always null and the form
        # never named the business it was for.
        "business_name": prefill.get("business_name"),
        # Returned whole so the page can say which fields it filled in and
        # invite the borrower to correct them.
        "prefill": prefill,
        **(response if managed else {"permission": getattr(link, "permission", "edit"), "can_edit": getattr(link, "permission", "edit") == "edit"}),
    }


class PublicOperatingPlanEvaluate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: dict


class PublicOperatingPlanSuggest(PublicOperatingPlanEvaluate):
    expense_row_id: UUID


class PublicOperatingPlanApplySuggestion(PublicOperatingPlanSuggest):
    suggestion_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    context_stamp: str = Field(pattern=r"^[a-f0-9]{64}$")


async def _public_operating_scope(db, token, *, require_edit=False):
    from app.models.financial_form_version import (
        FinancialFormDraft,
        FinancialFormFamily,
        FinancialFormVersion,
    )
    from app.schemas.earnings_improvement import empty_body

    link = await _open_link_or_404(db, token)
    if link.kind != "operating_plan":
        raise HTTPException(404, "This link is no longer available")
    if require_edit and getattr(link, "permission", "edit") != "edit":
        raise HTTPException(403, "This form link is read-only")
    profile = await db.get(ApplicationProfile, link.profile_id)
    family = await db.get(FinancialFormFamily, link.financial_family_id)
    if profile is None or family is None or family.profile_id != profile.id or family.kind != "operating_plan":
        raise HTTPException(404, "This link is no longer available")
    draft = await db.get(FinancialFormDraft, family.id)
    version = await db.get(FinancialFormVersion, family.current_version_id) if family.current_version_id else None
    if version is not None and version.family_id != family.id:
        raise HTTPException(404, "This link is no longer available")
    return profile, (draft.body if draft else version.body if version else empty_body())


@router.post("/public/financial-forms/{token}/evaluate")
async def public_operating_plan_evaluate(token: str, payload: PublicOperatingPlanEvaluate,
                                         db: AsyncSession = Depends(get_db)) -> dict:
    """A scenario preview never saves a draft or promotes a client's proposal."""
    from app.services.operating_plan_service import client_preview

    profile, current = await _public_operating_scope(db, token, require_edit=True)
    return await client_preview(db, profile, payload.body, current=current)


@router.post("/public/financial-forms/{token}/suggestions")
async def public_operating_plan_suggestions(token: str, payload: PublicOperatingPlanSuggest,
                                            db: AsyncSession = Depends(get_db)) -> dict:
    from app.services.operating_plan_service import suggest

    profile, current = await _public_operating_scope(db, token, require_edit=True)
    return await suggest(db, profile, payload.body, current=current, expense_row_id=payload.expense_row_id, client=True)


@router.post("/public/financial-forms/{token}/suggestions/apply")
async def public_operating_plan_apply_suggestion(token: str, payload: PublicOperatingPlanApplySuggestion,
                                                db: AsyncSession = Depends(get_db)) -> dict:
    from app.services.operating_plan_service import suggest

    profile, current = await _public_operating_scope(db, token, require_edit=True)
    return await suggest(db, profile, payload.body, current=current, expense_row_id=payload.expense_row_id, client=True,
        suggestion_id=payload.suggestion_id, context_stamp=payload.context_stamp)


@router.get("/public/financial-forms/{token}/evidence/{file_id}")
async def public_operating_plan_evidence(token: str, file_id: UUID,
                                        db: AsyncSession = Depends(get_db)) -> dict:
    from app.routers.buckets import PROTECTED_RETENTION_CLASSES, _download_url
    from app.services.financial_cockpit import load_cockpit
    from app.services.operating_plan_guidance import client_evidence

    profile, _current = await _public_operating_scope(db, token)
    evidence = client_evidence((await load_cockpit(db, profile)).get("operating_evidence"))
    if str(file_id) not in {row["file_id"] for row in evidence["files"]}:
        raise HTTPException(404, "Source document not found")
    file = await db.get(BucketFile, file_id)
    if (file is None or file.bucket_id != profile.primary_bucket_id or file.deleted_at is not None
            or file.status != "uploaded" or file.retention_class in PROTECTED_RETENTION_CLASSES):
        raise HTTPException(404, "Source document not found")
    preview_url = _download_url(file.s3_key, file_name=file.file_name, content_type=file.content_type,
                                version_id=file.s3_version_id, ttl=300)
    return {"file": {"id": str(file.id), "file_name": file.file_name, "content_type": file.content_type},
            "preview_url": preview_url, "expires_in": 300}


class PublicEarningsPlanDraft(PublicOperatingPlanEvaluate):
    expected_revision: int | None = Field(default=None, ge=0)


async def _public_earnings_plan_link(db: AsyncSession, token: str, *, require_edit: bool = False):
    link = await _open_link_or_404(db, token)
    if link.kind != "operating_plan":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link is no longer available")
    if require_edit and getattr(link, "permission", "edit") != "edit":
        raise HTTPException(403, "This form link is read-only")
    return link, await db.get(ApplicationProfile, link.profile_id)


async def _public_earnings_plan(db: AsyncSession, token: str, link, profile, family_id: UUID) -> dict:
    from app.services import earnings_plan_service

    return await earnings_plan_service.client_workspace(
        db, profile, family_id=family_id,
        pdf_base=f"/api/v1/application-profiles/public/financial-forms/{token}/versions",
        can_edit=getattr(link, "permission", "edit") == "edit", completed=link.completed_at is not None)


@router.get("/public/financial-forms/{token}/plan")
async def public_earnings_plan(token: str, db: AsyncSession = Depends(get_db)) -> dict:
    """What the earnings plan screens load for a client link.

    The plan comes in the current model with the file's baseline, so the page
    works every figure out itself. A plan still stored in the earlier model is
    carried over in memory and becomes the current model on its first save.
    """
    from app.services import financial_workspace

    link, profile = await _public_earnings_plan_link(db, token)
    link.last_used_at = datetime.now(UTC)
    # The draft row carries the revision every later save is checked against.
    family, _draft = await financial_workspace.resolve_family(db, profile, kind="operating_plan", family_id=link.financial_family_id)
    result = await _public_earnings_plan(db, token, link, profile, family.id)
    await db.commit()
    return result


@router.put("/public/financial-forms/{token}/plan/draft")
async def save_public_earnings_plan_draft(token: str, payload: PublicEarningsPlanDraft, db: AsyncSession = Depends(get_db)) -> dict:
    """Keep the plan as typed so far. Staff review fields are settled here, never taken from the page."""
    from app.services import earnings_plan_service

    link, profile = await _public_earnings_plan_link(db, token, require_edit=True)
    family = await earnings_plan_service.stage_client_draft(
        db, profile, family_id=link.financial_family_id, incoming=payload.body, expected_revision=payload.expected_revision,
        actor=SimpleNamespace(id=None, name=link.invitee_email or "Borrower", email=link.invitee_email or ""))
    link.last_used_at = datetime.now(UTC)
    await db.commit()
    return await _public_earnings_plan(db, token, link, profile, family.id)


@router.post("/public/financial-forms/{token}/plan/resync")
async def resync_public_earnings_plan(token: str, payload: PublicOperatingPlanEvaluate, db: AsyncSession = Depends(get_db)) -> dict:
    """The same plan on the file's current source figures. Returned for the page to keep editing; nothing is saved."""
    from app.services import earnings_plan_service

    profile, current = await _public_operating_scope(db, token, require_edit=True)
    return await earnings_plan_service.client_resync(db, profile, payload.body, current=current)


@router.post("/public/financial-forms/{token}/draft")
async def save_public_financial_form_draft(
    token: str, payload: FinancialStatementWrite, db: AsyncSession = Depends(get_db)
) -> dict:
    """Keep what has been typed so far.

    Form 413 is long and people fill it in on a phone. Without this, closing the
    tab loses everything, which is most of why the old form went unused.
    """
    link = await _open_link_or_404(db, token)
    if getattr(link, "permission", "edit") != "edit":
        raise HTTPException(403, "This form link is read-only")
    profile = await db.get(ApplicationProfile, link.profile_id)
    managed = await _client_link_snapshot(db, profile, link)
    if managed:
        from app.services import client_financial_forms

        result = await client_financial_forms.stage_client_draft(db, profile, managed,
            body=payload.body or {}, expected_revision=payload.expected_revision,
            actor=SimpleNamespace(id=None, name=link.invitee_email or "Borrower", email=link.invitee_email or ""))
        await db.commit()
        return {"saved": True, **_client_form_response(result, link, token)}

    if link.kind in {"real_estate_schedule", "operating_plan"}:
        raise HTTPException(404, "This link is no longer available")

    if link.kind == "debt_schedule":
        await financial_statements.save_debt_rows(
            db,
            profile,
            financial_statements.debt_rows_from_body(payload.body),
            origin="client_form",
        )
        await db.commit()
        await drafted_forms.enqueue_form_refresh(
            db, profile, "debt_schedule",
            actor_name=link.invitee_email or "Borrower",
            actor_email=link.invitee_email or "",
        )
        return {"saved": True}

    if link.kind in business_statement_schema.KINDS:
        await business_statements.save(
            db, profile, kind=link.kind, body=payload.body or {}, status="draft"
        )
        await db.commit()
        await drafted_forms.enqueue_form_refresh(
            db, profile, link.kind,
            actor_name=link.invitee_email or "Borrower",
            actor_email=link.invitee_email or "",
        )
        return {"saved": True}

    statement = (
        await db.get(FinancialStatement, link.statement_id) if link.statement_id else None
    )
    saved = await financial_statements.save_statement(
        db,
        profile,
        body=payload.body,
        statement_date=payload.statement_date,
        status=statement.status if statement else "draft",
        statement=statement,
    )
    link.statement_id = saved.id
    await db.commit()
    await drafted_forms.enqueue_form_refresh(
        db, profile, "pfs",
        actor_name=link.invitee_email or "Borrower",
        actor_email=link.invitee_email or "",
    )
    return {"saved": True}


@router.post("/public/financial-forms/{token}/submit")
async def submit_public_financial_form(
    token: str, payload: FinancialStatementWrite, db: AsyncSession = Depends(get_db)
) -> dict:
    """The borrower pressed Save.

    Files the sheet the same way the desk does, then marks the link complete so
    the page can thank them and tell them they are done. The link keeps working
    until it expires: someone who spots a wrong figure should be able to reopen
    it and correct it, which is the whole reason for keeping the rows.
    """
    link = await _open_link_or_404(db, token)
    if getattr(link, "permission", "edit") != "edit":
        raise HTTPException(403, "This form link is read-only")
    profile = await db.get(ApplicationProfile, link.profile_id)
    managed = await _client_link_snapshot(db, profile, link)
    if managed:
        from app.services import client_financial_forms

        if link.kind == "debt_schedule" and "debts" not in (payload.body or {}):
            raise HTTPException(422, "No debt schedule was sent")
        result = await client_financial_forms.save_submission(db, profile, managed, body=payload.body or {},
            expected_revision=payload.expected_revision, base_version_id=payload.base_version_id,
            idempotency_key=client_financial_forms.submission_key(link.id, payload.idempotency_key),
            actor=SimpleNamespace(id=None, name=link.invitee_email or "Borrower", email=link.invitee_email or ""))
        link.completed_at = datetime.now(UTC)
        await db.commit()
        return {"completed": True, **_client_form_response(result, link, token)}

    if link.kind in {"real_estate_schedule", "operating_plan"}:
        raise HTTPException(404, "This link is no longer available")

    if link.kind == "debt_schedule":
        rows = financial_statements.debt_rows_from_body(payload.body)
        if rows is None:
            # The page sent no schedule at all. Filing an empty one would
            # tell the file this borrower owes nobody.
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "No debt schedule was sent")
        # A submit is the finished answer. A row without its type, rate or
        # whether it is current sends a lender back to ask; the page says which
        # rows and which answers, in the message, before anything is filed.
        # Drafts are never checked — the autosave keeps half-typed rows on purpose.
        problems = await financial_statements.debt_submit_problems(db, profile, rows, origin="client_form")
        if problems:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                financial_statements.describe_debt_problems(problems),
            )
        await financial_statements.save_debt_rows(
            db, profile, rows, origin="client_form"
        )
        slot = await _requested_slot(db, profile, "debt_schedule")
        if slot is not None:
            facts = financial_statements.debt_key_facts(rows)
            await drafted_forms.refresh_form_pdf(
                db,
                bucket_id=profile.primary_bucket_id,
                upload_link_id=None,
                requested_document=slot,
                pdf_bytes=dealer_forms_pdf.render_debt_schedule_pdf(
                    business_name=(payload.body or {}).get("business_name") or "the business",
                    # The full row, not three columns of it. The borrower was
                    # asked for type, rate, dates, collateral and status; a PDF
                    # that drops them sends a partner back to ask again.
                    rows=rows,
                    total_balance=facts["total_outstanding_balance"],
                    total_monthly=facts["total_monthly_debt_service"],
                ),
                file_label="Business Debt Schedule",
                classification="debt_schedule",
                key_facts=facts,
                actor_name=link.invitee_email or "Borrower",
                actor_email=link.invitee_email or "",
                summary="Business Debt Schedule submitted by the borrower through their own link.",
                      # Submit is what marks the requirement met; a draft save
                      # refreshes the same document without flipping it.
                      mark_uploaded=True,
                  )
        link.completed_at = datetime.now(UTC)
        await file_events.emit(
            db,
            profile=profile,
            kind="document.received",
            visibility=file_events.VISIBILITY_CLIENT,
            title=f"{_FORM_LABEL['debt_schedule']} was submitted",
            actor=None,
            target_type="financial_form",
            target_id=profile.id,
            meta={"kind": "debt_schedule"},
        )
        await db.commit()
        return {"completed": True}

    if link.kind in business_statement_schema.KINDS:
        # Files the sheet the way the desk does; the service emits the timeline
        # line. A checklist row is created if the file has none, so a borrower
        # on a link is never stranded — the one behaviour change for these two
        # kinds, named in the plan.
        saved = await business_statements.save(
            db, profile, kind=link.kind, body=payload.body or {}, status="submitted",
            actor_user_id=None,
        )
        slot = await business_statements.ensure_slot(db, profile, link.kind, required=False)
        header = (payload.body or {}).get("header") or {}
        await business_statements.file_pdf(
            db,
            profile,
            saved,
            slot=slot,
            # Null: the borrower filled this in themselves.
            actor_user_id=None,
            actor_name=str(header.get("prepared_by") or "").strip()
            or link.invitee_email
            or "Borrower",
            actor_email=link.invitee_email or "",
            actor=None,
        )
        link.completed_at = datetime.now(UTC)
        await db.commit()
        return {"completed": True}

    statement = (
        await db.get(FinancialStatement, link.statement_id) if link.statement_id else None
    )
    saved = await financial_statements.save_statement(
        db,
        profile,
        body=payload.body,
        statement_date=payload.statement_date,
        status="draft",
        statement=statement,
    )
    link.statement_id = saved.id

    applicant = (payload.body or {}).get("applicant") or {}
    await _file_statement(
        db,
        profile,
        saved,
        requested_document=await _personal_financials_slot(db, profile),
        actor_name=applicant.get("name") or link.invitee_email or "Borrower",
        actor_email=link.invitee_email or "",
        # Null: the borrower filled this in themselves, and `filled_by_staff`
        # must not claim otherwise.
        actor_user_id=None,
        summary_suffix="submitted by the borrower through their own link.",
    )
    link.completed_at = datetime.now(UTC)
    await file_events.emit(
        db,
        profile=profile,
        kind="document.received",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"{_FORM_LABEL['pfs']} was submitted",
        actor=None,
        target_type="financial_statement",
        target_id=saved.id,
    )
    await db.commit()
    return {"completed": True}


# ---------------------------------------------------------------------------
# Both financial forms, and where each one stands.
# ---------------------------------------------------------------------------

_FORM_SLOT_CATEGORY = {
    "pfs": "Personal Financials",
    "debt_schedule": "Debts",
    "p_and_l": business_statements.SLOT_CATEGORY,
    "balance_sheet": business_statements.SLOT_CATEGORY,
    "real_estate_schedule": "Real estate",
    "operating_plan": "Financials",
}
_FORM_LABEL = {
    "pfs": "Personal financial statement",
    "debt_schedule": "Business debt schedule",
    "p_and_l": business_statement_schema.SCHEMA_FOR["p_and_l"].label,
    "balance_sheet": business_statement_schema.SCHEMA_FOR["balance_sheet"].label,
    "real_estate_schedule": "Real estate schedule",
    "operating_plan": "Operating expenses and earnings plan",
}

#: The forms one packet link can open, in the order the page shows them. The
#: personal financial statement only on a file that asks for one (`_mint_packet`).
PACKET_KINDS = ("p_and_l", "balance_sheet", "debt_schedule", "pfs")


async def _requested_slot(
    db: AsyncSession, profile: ApplicationProfile, kind: str
) -> BucketRequestedDocument | None:
    if kind == "operating_plan":
        from app.services.operating_plan_forms import requested_slot

        return await requested_slot(db, profile)
    if kind == "real_estate_schedule":
        from app.services.real_estate_forms import requested_slot

        return await requested_slot(db, profile)
    if kind in business_statement_schema.KINDS:
        # Both business statements share the "Financials" category with the
        # tax returns, so a category match would find the wrong row.
        return await business_statements.slot_for_kind(db, profile, kind)
    if profile.primary_bucket_id is None:
        return None
    if kind == "pfs":
        # The row the checklist requirement collects into first: one the
        # engine made itself carries the requirement's own category, not
        # "Personal Financials", and a category match alone would open a second.
        from app.services import owner_statements

        live = await owner_statements.live_slot(db, profile)
        if live is not None:
            return live
    return (
        await db.execute(
            select(BucketRequestedDocument)
            .where(
                BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                BucketRequestedDocument.category == _FORM_SLOT_CATEGORY[kind],
            )
            # An open row before a closed one, then the oldest: one answer, not
            # whichever row the database hands back first.
            .order_by(
                case((BucketRequestedDocument.status.in_(["closed", "not_applicable"]), 1), else_=0),
                BucketRequestedDocument.created_at,
            )
        )
    ).scalars().first()


def _form_amount(value: object) -> float:
    """A figure off an analyzed document, as a number.

    The analyzer is told to emit bare numbers and almost always does, but a
    stray "$1,200" must not take a whole schedule's total to zero.
    """
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = re.sub(r"[,$\s]", "", value)
        try:
            return float(cleaned)
        except ValueError:
            return 0.0
    return 0.0


def _uploaded_statements(analyses: list[dict]) -> list[UploadedStatementFigures]:
    """Every personal financial statement the analyzer read, one per document."""
    from app.services.public_underwriting_packet_pdf import extract_personal_financial_statements

    return [UploadedStatementFigures(**row) for row in extract_personal_financial_statements(analyses)]


def _uploaded_debt_figures(analyses: list[dict]) -> tuple[int, float | None, float | None] | None:
    """A debt schedule read off an upload: obligations, monthly, outstanding.

    None when nothing on the slot read as a schedule, and None again when one
    did but carried no figures — a document we could not get numbers out of has
    to look different from a borrower who genuinely owes nothing, or the panel
    reports "$0 a month" as a finding.
    """
    from app.services.public_underwriting_packet_pdf import extract_debt_schedule

    schedule = extract_debt_schedule(analyses)
    if not schedule:
        return None
    listed = [item for item in schedule.get("debts") or [] if isinstance(item, dict)]
    # The document's own stated totals win. They come off its total line, which
    # is what a lender reads; summing the rows is the fallback for a schedule
    # that lists obligations without totalling them.
    total_monthly = schedule.get("total_monthly_debt_service")
    total_balance = schedule.get("total_outstanding_balance")
    if total_monthly is None and listed and all(item.get("monthly_payment") is not None for item in listed):
        total_monthly = float(sum(_form_amount(item["monthly_payment"]) for item in listed))
    if total_balance is None and listed and all(item.get("current_balance") is not None for item in listed):
        total_balance = float(sum(_form_amount(item["current_balance"]) for item in listed))
    if not listed and total_monthly is None and total_balance is None:
        return None
    return len(listed), total_monthly, total_balance


async def _slot_analyses(
    db: AsyncSession, slot: BucketRequestedDocument | None
) -> tuple[list[dict], bool]:
    """What the file analyzer made of the documents sitting in this slot.

    An upload is the other way either form gets satisfied, and the analyzer
    already reads both: a PFS yields total_assets / total_liabilities /
    net_worth, a debt schedule yields a debts array plus its two totals. Those
    figures were being thrown away here — the panel said "there are no figures
    behind it" while the same numbers were driving programme eligibility
    elsewhere in the system.

    Shaped for the extract_* helpers the lender packet uses, so both surfaces
    read an upload the same way. Returns the analyses and whether a document is
    still being read, because "not finished yet" and "nothing there" look
    identical to a caller and are not the same thing.
    """
    if slot is None:
        return [], False

    from app.services.document_version_selection import current_document_file_clause
    from app.services.financial_version_selection import current_financial_file_clause

    files = list(
        (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.requested_document_id == slot.id,
                    BucketFile.deleted_at.is_(None),
                    current_financial_file_clause(BucketFile.id),
                    current_document_file_clause(BucketFile.id),
                )
            )
        )
        .scalars()
        .all()
    )
    if not files:
        return [], False


    rows = list(
        (
            await db.execute(
                select(BucketFileAnalysis)
                .where(
                    BucketFileAnalysis.bucket_file_id.in_([f.id for f in files]),
                    # Queue placeholders (status "pending", including the ones
                    # the drain has consumed) are not analyses; a forced
                    # re-analysis adds one newer than the completed row.
                    BucketFileAnalysis.status != "pending",
                )
                .order_by(BucketFileAnalysis.created_at.desc())
            )
        )
        .scalars()
        .all()
    )

    # Newest analysis per file: a re-upload of the same slot leaves the earlier
    # row in place, and the stale figures must not be counted alongside the new.
    latest: dict[UUID, BucketFileAnalysis] = {}
    for row in rows:
        latest.setdefault(row.bucket_file_id, row)

    analyses = [
        {
            "file_id": str(row.bucket_file_id),
            "classification": row.classification,
            "key_facts": (row.analysis or {}).get("key_facts") or {},
        }
        for row in latest.values()
        if row.status == "completed"
    ]
    pending = any(
        file.id not in latest or latest[file.id].status not in {"completed", "skipped"}
        for file in files
    )
    return analyses, pending


@router.get("/{profile_id}/financial-forms", response_model=FinancialFormsRead)
async def financial_forms_status(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FinancialFormsRead:
    """Both forms in one answer, with how each was met.

    The desk needs to see at a glance which of the two are outstanding, and for
    the ones that are done, whether we hold the figures or only a document.
    Those are different situations — one can be corrected in the browser, the
    other needs the borrower to send a new file — and a single tick beside both
    would hide that.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)

    forms: list[FinancialFormStatus] = []

    # --- personal financial statement -----------------------------------
    slot = await _requested_slot(db, profile, "pfs")
    statement = await financial_statements.latest_for_profile(db, profile.id)
    submitted = statement if statement and statement.status == "submitted" else None
    source = (
        "filled"
        if submitted is not None
        else "uploaded"
        if slot is not None and slot.status == "uploaded"
        else "none"
    )

    net_worth = None
    uploaded_statements: list[UploadedStatementFigures] = []
    figures_from = None
    pending = False
    if source == "filled":
        net_worth = float(statement.net_worth) if statement and statement.net_worth is not None else None
        figures_from = "form" if net_worth is not None else None
    elif source == "uploaded":
        analyses, pending = await _slot_analyses(db, slot)
        uploaded_statements = _uploaded_statements(analyses)
        # Mirrored only when there is exactly one. Net worth belongs to a person,
        # so summing two owners' statements would publish a figure neither of
        # them signed; with several, the caller reads the list.
        if len(uploaded_statements) == 1:
            net_worth = uploaded_statements[0].net_worth
        if any(
            item.net_worth is not None or item.total_assets is not None
            for item in uploaded_statements
        ):
            figures_from = "document"

    forms.append(
        FinancialFormStatus(
            kind="pfs",
            label=_FORM_LABEL["pfs"],
            requested=slot is not None,
            satisfied=bool(slot and slot.status == "uploaded"),
            source=source,
            statement_id=statement.id if statement else None,
            net_worth=net_worth,
            statements=uploaded_statements,
            figures_from=figures_from,
            analysis_pending=pending,
            updated_at=statement.updated_at if statement else None,
            filled_by_staff=bool(statement and statement.submitted_by_user_id),
        )
    )

    # --- business debt schedule -----------------------------------------
    from app.dealer_os.models import DealerDebt
    from app.services.financial_version_selection import (
        accepted_debt_schedule_snapshot,
        active_debt_schedule_rows,
    )
    from app.services.financial_workspace import facts_for_body

    slot = await _requested_slot(db, profile, "debt_schedule")
    accepted_debt = await accepted_debt_schedule_snapshot(db, profile.id)
    rows = [] if accepted_debt is not None else list(
        (
            await db.execute(
                select(DealerDebt).where(
                    DealerDebt.profile_id == profile.id, DealerDebt.status == "active", DealerDebt.duplicate_of_id.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    source = (
        "filled"
        if rows
        else "uploaded"
        if slot is not None and slot.status == "uploaded"
        else "none"
    )
    row_count = len(rows)
    total_monthly = float(sum((row.monthly_payment or 0) for row in rows)) if all(row.monthly_payment is not None for row in rows) else None
    total_balance = float(sum((row.balance or 0) for row in rows)) if all(row.balance is not None for row in rows) else None
    figures_from = "form" if rows else None
    pending = False
    if accepted_debt is not None:
        accepted_facts = facts_for_body("debt_schedule", accepted_debt.body)
        source = "filled"
        row_count = len(active_debt_schedule_rows(accepted_debt.body))
        total_monthly = accepted_facts.get("total_monthly_debt_service")
        total_balance = accepted_facts.get("total_outstanding_balance")
        figures_from = "form"
    elif source == "uploaded":
        analyses, pending = await _slot_analyses(db, slot)
        analyses = financial_cockpit.without_set_aside_schedules(
            analyses, await financial_cockpit.set_aside_schedule_files(db, profile)
        )
        figures = _uploaded_debt_figures(analyses)
        if figures is not None:
            row_count, total_monthly, total_balance = figures
            figures_from = "document"

    forms.append(
        FinancialFormStatus(
            kind="debt_schedule",
            label=_FORM_LABEL["debt_schedule"],
            requested=slot is not None,
            satisfied=accepted_debt is not None or bool(slot and slot.status == "uploaded"),
            voided=(await financial_cockpit.debt_schedule_state(db, profile)).get("voided") if accepted_debt is None else None,
            source=source,
            row_count=row_count,
            total_monthly=total_monthly,
            total_balance=total_balance,
            figures_from=figures_from,
            analysis_pending=pending,
            updated_at=accepted_debt.created_at if accepted_debt is not None else max((row.updated_at for row in rows), default=None),
        )
    )

    # --- profit and loss, balance sheet -----------------------------------
    for kind in business_statement_schema.KINDS:
        forms.append(await _business_statement_status(db, profile, kind))

    from app.services.real_estate_forms import status as real_estate_status

    forms.append(await real_estate_status(db, profile))
    from app.services.operating_plan_forms import status as operating_plan_status

    forms.append(await operating_plan_status(db, profile))

    return FinancialFormsRead(forms=forms, packets=await _packets_for_profile(db, profile))


async def _bucket_analyses(db: AsyncSession, bucket_id: UUID) -> list[dict]:
    """Every completed analysis in the room, newest per file — for a form with
    no checklist row of its own (the dealer checklist has no balance-sheet
    row), whose upload can still be anywhere in the bucket."""
    from app.services.document_version_selection import current_document_file_clause
    from app.services.financial_version_selection import current_financial_file_clause
    files = list(
        (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.bucket_id == bucket_id, BucketFile.deleted_at.is_(None), current_financial_file_clause(BucketFile.id), current_document_file_clause(BucketFile.id)
                )
            )
        )
        .scalars()
        .all()
    )
    if not files:
        return []
    rows = list(
        (
            await db.execute(
                select(BucketFileAnalysis)
                .where(
                    BucketFileAnalysis.bucket_file_id.in_([f.id for f in files]),
                    BucketFileAnalysis.status != "pending",  # not a queue placeholder
                )
                .order_by(BucketFileAnalysis.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    latest: dict[UUID, BucketFileAnalysis] = {}
    for row in rows:
        latest.setdefault(row.bucket_file_id, row)
    return [
        {"classification": row.classification, "key_facts": (row.analysis or {}).get("key_facts") or {}}
        for row in latest.values()
        if row.status == "completed"
    ]


def _recognised_business_statement(kind: str, analyses: list[dict]) -> dict | None:
    """A P&L or balance sheet the extractor recognised among these analyses.

    "Uploaded" for these two forms means recognised, never "the slot has a
    file": Main Street asks for both on one row, and a P&L alone must not
    flip the balance-sheet row. Imported lazily, as `_uploaded_statements`
    does; None when the extractors are not there yet.
    """
    try:
        from app.services.public_underwriting_packet_pdf import (
            extract_balance_sheet,
            extract_profit_and_loss,
        )
    except ImportError:
        return None
    extractor = extract_profit_and_loss if kind == "p_and_l" else extract_balance_sheet
    return extractor(analyses) or None


def _statement_figures(kind: str, facts: dict) -> dict:
    """The panel's headline figures, from a form's totals or an extractor's
    dict — both carry the same names."""
    header = {
        "period_start": facts.get("period_start"),
        "period_end": facts.get("period_end"),
        "as_of_date": facts.get("as_of_date"),
    }

    def number(key: str) -> float | None:
        value = facts.get(key)
        return float(value) if value is not None else None

    out: dict = {"period_label": business_statement_schema.period_label(kind, {"header": header})}
    if kind == "p_and_l":
        out.update(net_income=number("net_income"), ebitda=number("ebitda"))
    else:
        assets, liabilities, equity = (
            number("total_assets"), number("total_liabilities"), number("total_equity")
        )
        out.update(total_assets=assets, total_liabilities=liabilities, total_equity=equity)
        if "balances" in facts:
            out["balances"] = bool(facts["balances"])
        elif None not in (assets, liabilities, equity):
            tolerance = max(
                float(business_statement_schema.BALANCE_TOLERANCE_FLOOR),
                abs(assets) * float(business_statement_schema.BALANCE_TOLERANCE_SHARE),
            )
            out["balances"] = abs(assets - liabilities - equity) <= tolerance
    return out


async def _business_statement_status(
    db: AsyncSession, profile: ApplicationProfile, kind: str
) -> FinancialFormStatus:
    """One of the two business statements: filled, recognised on an upload,
    or nothing. Satisfied follows the source, never the slot's own status."""
    schema = business_statement_schema.SCHEMA_FOR[kind]
    slot = await business_statements.slot_for_kind(db, profile, kind)
    statement = await business_statements.latest_for_profile(db, profile.id, kind)
    submitted = statement if statement and statement.status == "submitted" else None

    pending = False
    figures: dict = {}
    figures_from = None
    if submitted is not None:
        source = "filled"
        figures_from = "form"
        figures = _statement_figures(kind, schema.key_facts(submitted.body or {}))
    else:
        if slot is not None:
            analyses, pending = await _slot_analyses(db, slot)
        elif profile.primary_bucket_id is not None:
            analyses = await _bucket_analyses(db, profile.primary_bucket_id)
        else:
            analyses = []
        recognised = _recognised_business_statement(kind, analyses)
        if recognised:
            source = "uploaded"
            figures_from = "document"
            figures = _statement_figures(kind, recognised)
        else:
            source = "none"

    return FinancialFormStatus(
        kind=kind,
        label=schema.label,
        requested=slot is not None,
        satisfied=source != "none",
        source=source,
        statement_id=statement.id if statement else None,
        figures_from=figures_from,
        analysis_pending=pending,
        updated_at=statement.updated_at if statement else None,
        filled_by_staff=bool(statement and statement.submitted_by_user_id),
        **figures,
    )


async def _packets_for_profile(
    db: AsyncSession, profile: ApplicationProfile
) -> list[FinancialFormPacket]:
    """Every packet minted on the file, grouped from its four child links."""
    links = list(
        (
            await db.execute(
                select(FinancialFormLink)
                .where(
                    FinancialFormLink.profile_id == profile.id,
                    FinancialFormLink.packet_id.is_not(None),
                )
                .order_by(FinancialFormLink.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[UUID, list[FinancialFormLink]] = {}
    for link in links:
        grouped.setdefault(link.packet_id, []).append(link)
    packets: list[FinancialFormPacket] = []
    for packet_id, children in grouped.items():
        packets.append(
            FinancialFormPacket(
                packet_id=packet_id,
                created_at=min((c.created_at for c in children if c.created_at), default=None),
                expires_at=min((c.expires_at for c in children if c.expires_at), default=None),
                completed_kinds=[c.kind for c in children if c.completed_at is not None],
                revoked=all(c.revoked_at is not None for c in children),
            )
        )
    packets.sort(key=lambda p: (p.created_at is None, p.created_at), reverse=True)
    return packets


@router.post("/{profile_id}/financial-forms/{kind}/link", status_code=status.HTTP_201_CREATED)
async def mint_financial_form_link(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """A link to either form, made in one step.

    For a PFS it creates the statement the link will fill, so asking a borrower
    for one does not mean starting a draft yourself first and then finding
    somewhere to share it. The debt schedule writes its rows straight to the
    file's schedule, so it needs no placeholder.
    """
    if kind == "packet":
        # One link that opens the file's forms. Not a kind: ordinary links
        # whose tokens derive from one base. Never reaches the category guard.
        profile = await profiles.load_profile(db, profile_id, user)
        _require_statement_staff(user)
        await _require_financial_sharing_staff(db, profile, user)
        return await _mint_packet(db, profile, user)
    if kind not in _FORM_SLOT_CATEGORY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_financial_sharing_staff(db, profile, user)

    statement_id = None
    if kind == "operating_plan":
        from app.services.operating_plan_forms import ensure_workspace
        from app.services.operating_plan_goals import require_goal

        await require_goal(db, profile)
        await ensure_workspace(db, profile, actor=user)
    if kind == "real_estate_schedule":
        from app.services.real_estate_forms import ensure_workspace

        await ensure_workspace(db, profile, actor=user)
    if kind == "pfs":
        # Sending a personal statement link is asking for one: a file that asked
        # for none now does (owner_statements).
        from app.services import owner_statements

        if await owner_statements.ask_for_file(db, profile, user=user):
            await application_programs.get_program_readiness(db, profile)
        statement = await financial_statements.latest_for_profile(db, profile.id)
        managed = await managed_snapshot(db, profile, "pfs")
        if statement is None and managed is None:
            statement = await financial_statements.save_statement(
                db, profile, body=pfs_schema.empty_body(), actor_user_id=user.id
            )
        statement_id = statement.id if statement else None

    link, token = await financial_statements.mint_link(
        db, profile, kind=kind, statement_id=statement_id, created_by=user.id
    )
    managed = await managed_snapshot(db, profile, kind)
    if managed:
        link.financial_family_id = UUID(managed["family_id"])
    await profiles.log_profile_action(
        db, profile, user, "financial_form.link_minted",
        f"Created a share link for the {_FORM_LABEL[kind].lower()}",
        target_type="financial_form", target_id=link.id,
    )
    await db.commit()
    return {
        "url": f"{get_settings().frontend_app_url.rstrip('/')}/forms/{kind}/{token}",
        "expires_at": link.expires_at,
    }


@router.get("/{profile_id}/financial-forms/debt-schedule/body")
async def read_debt_schedule_body(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The file's schedule, shaped for the form.

    Seeded from whatever is already on the file — an AI draft, rows the desk
    added, a borrower's earlier answer — so opening it shows what we know rather
    than a blank grid.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    managed = await managed_snapshot(db, profile, "debt_schedule")
    if managed:
        return managed["body"]
    return await financial_statements.debt_body_for_profile(db, profile, origin="admin")


async def _file_debt_schedule(
    db: AsyncSession,
    profile: ApplicationProfile,
    user: User,
    rows: list[dict],
    *,
    business_name: str,
) -> bool:
    """File the schedule as the document that satisfies the checklist row.

    Renders the PDF from the rows and puts it behind the file's debt schedule
    slot (the one drafted-form document the slot ever has, refreshed in place),
    marking the slot received. Returns False, filing nothing, when the file has
    no such slot. Does not commit.
    """
    slot = await _requested_slot(db, profile, "debt_schedule")
    if slot is None:
        return False
    facts = financial_statements.debt_key_facts(rows)
    await drafted_forms.refresh_form_pdf(
        db,
        bucket_id=profile.primary_bucket_id,
        upload_link_id=None,
        requested_document=slot,
        pdf_bytes=dealer_forms_pdf.render_debt_schedule_pdf(
            business_name=business_name,
            # The full row, not three columns of it. The borrower was
            # asked for type, rate, dates, collateral and status; a PDF
            # that drops them sends a partner back to ask again.
            rows=rows,
            total_balance=facts["total_outstanding_balance"],
            total_monthly=facts["total_monthly_debt_service"],
        ),
        file_label="Business Debt Schedule",
        classification="debt_schedule",
        key_facts=facts,
        actor_name=user.name or user.email,
        actor_email=user.email,
        summary=(
            f"Business Debt Schedule completed by {user.name or user.email} "
            "on the borrower's behalf."
        ),
        # Submit is what marks the requirement met; a draft save
        # refreshes the same document without flipping it.
        mark_uploaded=True,
    )
    return True


async def _announce_debt_schedule_filed(db: AsyncSession, profile: ApplicationProfile, user: User) -> None:
    """The timeline row the desk's own submit writes (see `save_debt_schedule`), for
    the review's "file it as the schedule"."""
    await file_events.emit(
        db,
        profile=profile,
        kind="document.received",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"{_FORM_LABEL['debt_schedule']} was submitted",
        actor=user,
        target_type="financial_form",
        target_id=profile.id,
        meta={"kind": "debt_schedule"},
    )


async def _debt_schedule_filed(db: AsyncSession, profile: ApplicationProfile) -> bool:
    """Whether the schedule has been filed as the document that satisfies the
    checklist row: the slot is received and holds our drafted PDF of the rows."""
    from app.services.financial_version_selection import accepted_debt_schedule_authority
    if await accepted_debt_schedule_authority(db, profile.id):
        return True
    if profile.primary_bucket_id is None:
        return False
    slot = await _requested_slot(db, profile, "debt_schedule")
    if slot is None or slot.status != "uploaded":
        return False
    existing = await drafted_forms._existing_drafted_form(
        db,
        bucket_id=profile.primary_bucket_id,
        requested_document_id=slot.id,
        classification="debt_schedule",
    )
    return existing is not None


async def _file_schedule_from_rows(
    db: AsyncSession, profile: ApplicationProfile, user: User
) -> tuple[bool, str | None]:
    """File the schedule as it stands on the file, the way the desk's submit does.

    The rows are read back off the file (the form body, so the PDF is the form's
    own), held to the same seven required answers, and filed through
    `_file_debt_schedule`. Returns (filed, the sentence for why not): a schedule
    still missing answers is refused in the words of the 422 the form shows,
    never filed half-empty.
    """
    if profile.primary_bucket_id is None:
        return False, "This file has no document room to file the schedule into."
    managed = await debt_schedule_review.workspace_snapshot(db, profile, create=True)
    if managed is not None:
        from app.services import financial_workspace as workspace
        from app.services.financial_version_selection import debt_schedule_completion
        completion = debt_schedule_completion(managed["body"])
        if not completion["complete"]:
            return False, completion["reason"]
        await workspace.publish_version(db, profile, kind="debt_schedule", family_id=UUID(managed["family_id"]),
            expected_revision=managed["draft"]["revision"],
            base_version_id=UUID(managed["draft"]["base_version_id"]) if managed["draft"].get("base_version_id") else None,
            idempotency_key=f"legacy-review:{managed['family_id']}:{managed['draft']['revision']}", actor=user, submit=True)
        return True, None
    body = await financial_statements.debt_body_for_profile(db, profile, origin="admin")
    rows = financial_statements.debt_rows_from_body(body)
    if not rows:
        return False, "There are no lines on the schedule to file."
    problems = await financial_statements.debt_submit_problems(db, profile, rows, origin="admin")
    if problems:
        return False, financial_statements.describe_debt_problems(problems)
    if await _requested_slot(db, profile, "debt_schedule") is None:
        # Every file carries the debt schedule; this one has no checklist row
        # yet. The idempotent request puts it there (and commits its own write).
        await request_financial_form(profile.id, "debt_schedule", user, db)
    prefill = await financial_statements.form_prefill(db, profile)
    filed = await _file_debt_schedule(
        db, profile, user, rows, business_name=prefill.get("business_name") or "the business"
    )
    if not filed:
        return False, "The debt schedule could not be put on the checklist."
    await _announce_debt_schedule_filed(db, profile, user)
    return True, None


@router.put("/{profile_id}/financial-forms/debt-schedule")
async def save_debt_schedule(
    profile_id: UUID,
    payload: FinancialFormSave,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Write the desk's version of the schedule.

    The form is seeded with every active row on the file, so the desk sees the
    borrower's rows beside its own. The save writes only what `origin='admin'`
    owns: matched admin rows are updated in place, new lines are inserted as
    admin, admin rows the form no longer lists are deleted. A row a borrower
    submitted through their own link carries `client_form`; it is shown here,
    matched so it is never re-created, and otherwise left exactly as it was.
    That is what keeps one source from silently eating the other — and it is
    the reason a save can no longer double the schedule.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user, submit=payload.submit)
    managed = await managed_snapshot(db, profile, "debt_schedule")
    if managed:
        result = await stage_legacy_body(db, profile, managed, payload.body or {}, actor=user, submit=payload.submit)
        await db.commit()
        return {"row_count": sum(row.get("status", "active") == "active" for row in result["body"].get("debts", [])), "submitted": bool(payload.submit)}
    # Unmanaged legacy rows are the live schedule and can refresh a filed PDF,
    # even when the old client calls the operation a draft save.
    await _require_partner_form_write(db, profile, user, submit=True)
    rows = financial_statements.debt_rows_from_body(payload.body)
    if rows is None:
        # Nothing was sent — an editor that never finished loading. Not a
        # clear, and not something to file.
        return {"row_count": 0, "submitted": False}
    if payload.submit:
        # The same completeness the borrower's link holds a submit to. The
        # desk's editor checks before it sends, so this is the stale-client
        # path; it refuses the whole save rather than file an incomplete PDF.
        problems = await financial_statements.debt_submit_problems(db, profile, rows, origin="admin")
        if problems:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                financial_statements.describe_debt_problems(problems),
            )
    await financial_statements.save_debt_rows(db, profile, rows, origin="admin")

    if payload.submit:
        await _file_debt_schedule(
            db, profile, user, rows, business_name=(payload.body or {}).get("business_name") or "the business"
        )
        await file_events.emit(
            db,
            profile=profile,
            kind="document.received",
            visibility=file_events.VISIBILITY_CLIENT,
            title=f"{_FORM_LABEL['debt_schedule']} was submitted",
            actor=user,
            target_type="financial_form",
            target_id=profile.id,
            meta={"kind": "debt_schedule"},
        )
    await profiles.log_profile_action(
        db, profile, user, "financial_form.debt_schedule_saved",
        f"Saved {len(rows)} obligation(s) on the business debt schedule",
        target_type="financial_form", target_id=profile.id,
    )
    await db.commit()
    if not payload.submit:
        # A submit has just filed the sheet through `refresh_form_pdf` — which
        # also clears anything this queued earlier, so the two cannot both land.
        # Only a draft save needs the standing PDF brought up to date, and it
        # waits 120 seconds for the typing to stop before it is.
        await drafted_forms.enqueue_form_refresh(
            db, profile, "debt_schedule",
            actor_name=user.name or user.email, actor_email=user.email,
        )
    return {"row_count": len(rows), "submitted": bool(payload.submit)}


@router.get("/{profile_id}/financial-forms/{kind}/body")
async def read_business_statement_body(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The file's profit and loss or balance sheet, shaped for the form —
    the latest row, or a blank one seeded with the business name."""
    if kind not in (*business_statement_schema.KINDS, "real_estate_schedule", "operating_plan"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    managed = await managed_snapshot(db, profile, kind)
    if managed:
        return {**managed["body"], "status": "draft" if managed["draft"]["dirty"] else "submitted", "statement_id": None}
    if kind == "operating_plan":
        from app.services.operating_plan_forms import ensure_workspace

        return (await ensure_workspace(db, profile, actor=user))["body"]
    if kind == "real_estate_schedule":
        from app.services.real_estate_schema import empty_body

        return empty_body()
    prefill = await financial_statements.form_prefill(db, profile)
    body, statement = await business_statements.body_for_profile(db, profile, kind, prefill)
    return {
        **body,
        "status": statement.status if statement else None,
        "statement_id": statement.id if statement else None,
    }


async def _form_answer_files(
    db: AsyncSession,
    slot: BucketRequestedDocument | None,
    *,
    extra_file_id: UUID | None = None,
) -> list[FormAnswerFile]:
    """The documents behind a form: what was uploaded to its slot, and the PDF we
    drew when it was filled in. Each says which of the two it is."""
    conditions = []
    if slot is not None:
        conditions.append(BucketFile.requested_document_id == slot.id)
    if extra_file_id is not None:
        conditions.append(BucketFile.id == extra_file_id)
    if not conditions:
        return []
    files = list(
        (
            await db.execute(
                select(BucketFile)
                .where(or_(*conditions), BucketFile.deleted_at.is_(None), BucketFile.status == "uploaded")
                .order_by(BucketFile.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    if not files:
        return []
    analyses = (
        (
            await db.execute(
                select(BucketFileAnalysis)
                .where(BucketFileAnalysis.bucket_file_id.in_([file.id for file in files]), BucketFileAnalysis.status != "pending")
                .order_by(BucketFileAnalysis.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    provider_by_file: dict[UUID, str | None] = {}
    for row in analyses:
        provider_by_file.setdefault(row.bucket_file_id, row.provider)
    return [
        FormAnswerFile(
            file_id=file.id,
            file_name=file.file_name,
            created_at=file.created_at,
            origin="filled_form" if provider_by_file.get(file.id) == drafted_forms.DRAFTED_FORM_PROVIDER else "uploaded",
        )
        for file in files
    ]


@router.get("/{profile_id}/financial-forms/{kind}/answers", response_model=FormAnswersRead)
async def financial_form_answers(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> FormAnswersRead:
    """What was put on a form, in short: the headline figures, only the lines
    that were answered, and the file behind it.

    A filled form is read from what we hold. An upload is read from what the AI
    took off it, and says so, because a typed figure and a scanned one carry
    different weight. Staff only, like every other route on these forms.
    """
    if kind not in form_answers.FORM_LABELS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    slot = await _requested_slot(db, profile, kind)
    uploaded = slot is not None and slot.status == "uploaded"
    stored_file_id: UUID | None = None

    if kind == "operating_plan":
        from app.services.operating_plan_forms import answers as operating_plan_answers

        answers, stored_file_id = await operating_plan_answers(db, profile)
    elif kind == "real_estate_schedule":
        from app.services.real_estate_forms import answers as real_estate_answers

        answers, stored_file_id = await real_estate_answers(db, profile)
    elif kind == "pfs":
        statement = await financial_statements.latest_for_profile(db, profile.id)
        stored_file_id = statement.bucket_file_id if statement else None
        if statement is not None and statement.status == "submitted":
            answers = form_answers.pfs_answers_from_statement(statement)
        elif uploaded:
            analyses, _pending = await _slot_analyses(db, slot)
            answers = form_answers.pfs_answers_from_uploads(_extract_pfs(analyses))
        elif statement is not None:
            answers = form_answers.pfs_answers_from_statement(statement)
        else:
            answers = form_answers.empty_answers("pfs", "Nothing has been filled in or uploaded yet.")
    elif kind == "debt_schedule":
        from app.dealer_os.models import DealerDebt

        rows = list(
            (
                await db.execute(
                    select(DealerDebt)
                    .where(DealerDebt.profile_id == profile.id, DealerDebt.status == "active")
                    .order_by(DealerDebt.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        if rows:
            answers = form_answers.debt_answers_from_rows(rows)
        elif uploaded:
            analyses, _pending = await _slot_analyses(db, slot)
            analyses = financial_cockpit.without_set_aside_schedules(
                analyses, await financial_cockpit.set_aside_schedule_files(db, profile)
            )
            answers = form_answers.debt_answers_from_upload(_extract_debts(analyses))
        else:
            answers = form_answers.empty_answers("debt_schedule", "Nothing has been filled in or uploaded yet.")
    else:
        statement = await business_statements.latest_for_profile(db, profile.id, kind)
        stored_file_id = statement.bucket_file_id if statement is not None and getattr(statement, "bucket_file_id", None) else None
        if statement is not None and statement.status == "submitted":
            answers = form_answers.business_answers_from_statement(kind, statement)
        elif uploaded:
            analyses, _pending = await _slot_analyses(db, slot)
            wanted = business_statement_schema.SCHEMA_FOR[kind].classification
            facts = next((item.get("key_facts") for item in analyses if item.get("classification") == wanted), None)
            answers = form_answers.business_answers_from_upload(kind, facts)
        elif statement is not None:
            answers = form_answers.business_answers_from_statement(kind, statement)
        else:
            answers = form_answers.empty_answers(kind, "Nothing has been filled in or uploaded yet.")

    answers["files"] = await _form_answer_files(db, slot, extra_file_id=stored_file_id)
    return FormAnswersRead(**answers)


def _extract_pfs(analyses: list[dict]) -> list[dict]:
    from app.services.public_underwriting_packet_pdf import extract_personal_financial_statements

    return extract_personal_financial_statements(analyses)


def _extract_debts(analyses: list[dict]) -> dict | None:
    from app.services.public_underwriting_packet_pdf import extract_debt_schedule

    return extract_debt_schedule(analyses)


@router.put("/{profile_id}/financial-forms/{kind}")
async def save_business_statement(
    profile_id: UUID,
    kind: str,
    payload: FinancialFormSave,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Write the desk's version of a business statement.

    Saved as a draft; with `submit`, the checklist row is ensured (created
    unrequired when the file has none), the sheet is filed on it and the
    statement becomes submitted — after which later saves keep that status,
    as the PFS does.
    """
    if kind not in business_statement_schema.KINDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user, submit=payload.submit)
    managed = await managed_snapshot(db, profile, kind)
    if managed:
        await stage_legacy_body(db, profile, managed, payload.body or {}, actor=user, submit=payload.submit)
        statement = await business_statements.latest_for_profile(db, profile.id, kind)
        await db.commit()
        return {"statement_id": statement.id if statement else None, "status": statement.status if statement else "draft", "submitted": bool(payload.submit)}

    previous = await business_statements.latest_for_profile(db, profile.id, kind)
    if previous is not None and previous.status == "submitted":
        await _require_partner_form_write(db, profile, user, submit=True)
    statement = await business_statements.save(
        db, profile, kind=kind, body=payload.body, status="draft", actor_user_id=user.id, statement=previous
    )
    if payload.submit:
        slot = await business_statements.ensure_slot(db, profile, kind, required=False)
        statement = await business_statements.save(
            db, profile, kind=kind, body=payload.body, status="submitted",
            actor_user_id=user.id, statement=statement,
        )
        await business_statements.file_pdf(
            db,
            profile,
            statement,
            slot=slot,
            actor_user_id=user.id,
            actor_name=user.name or user.email,
            actor_email=user.email,
            actor=user,
        )
    await profiles.log_profile_action(
        db, profile, user, "financial_form.statement_saved",
        f"{'Filed' if payload.submit else 'Saved'} the {_FORM_LABEL[kind].lower()}",
        target_type="business_financial_statement", target_id=statement.id,
    )
    await db.commit()
    if not payload.submit:
        await drafted_forms.enqueue_form_refresh(
            db, profile, kind,
            actor_name=user.name or user.email, actor_email=user.email,
        )
    return {
        "statement_id": statement.id,
        "status": statement.status,
        "submitted": bool(payload.submit),
    }


async def _ensure_legacy_form_slot(
    db: AsyncSession, profile: ApplicationProfile, kind: str
) -> None:
    """The PFS or debt-schedule checklist row, created silently when missing —
    the same row the request route creates, without its event and not marked
    required. So a packet child's submit can always file."""
    if await _requested_slot(db, profile, kind) is not None:
        return
    if kind == "operating_plan":
        from app.services.operating_plan_forms import ensure_request

        await ensure_request(db, profile)
        return
    db.add(
        BucketRequestedDocument(
            bucket_id=profile.primary_bucket_id,
            name=_FORM_LABEL[kind],
            category=_FORM_SLOT_CATEGORY[kind],
            description=(
                "Fill this in online or upload your own — either satisfies the request."
            ),
            required=False,
            status="requested",
        )
    )
    await db.flush()


async def _mint_packet(db: AsyncSession, profile: ApplicationProfile, user: User) -> dict:
    """One forwardable link that opens the file's financial forms.

    Ordinary links — p_and_l, balance_sheet, debt_schedule and, on a file that
    asks for personal statements, pfs — whose tokens are `{base}.{kind}`,
    sharing a `packet_id`, hashed at rest, with the usual TTL. Every child's
    checklist row is ensured first, silently, so a submit on any of them can
    file on Main Street, dealer and real-estate files alike. A file that asks
    for no personal statement (owner_statements.need) gets no PFS child and no
    PFS row: the packet must not ask for what the file does not. The PFS child
    attaches the latest PFS statement exactly as a `pfs` link does; when that
    statement is already submitted the child is minted complete, so the packet
    shows the step as done rather than reopening a filed statement. One
    client-tier event, not one per form.
    """
    from app.services import owner_statements

    if profile.primary_bucket_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This file has no document room to file the forms in"
        )
    with_statement = (await owner_statements.need(db, profile)).needed
    kinds = tuple(kind for kind in PACKET_KINDS if with_statement or kind != "pfs")
    await _ensure_legacy_form_slot(db, profile, "debt_schedule")
    for kind in business_statement_schema.KINDS:
        await business_statements.ensure_slot(db, profile, kind, required=False)

    statement = None
    if with_statement:
        statement = await financial_statements.latest_for_profile(db, profile.id)
        managed = await managed_snapshot(db, profile, "pfs")
        if statement is None and managed is None:
            statement = await financial_statements.save_statement(
                db, profile, body=pfs_schema.empty_body(), actor_user_id=user.id
            )

    base = secrets.token_urlsafe(32)
    packet_id = uuid4()
    now = datetime.now(UTC)
    expires_at = None
    for kind in kinds:
        link, _token = await financial_statements.mint_link(
            db,
            profile,
            kind=kind,
            statement_id=statement.id if kind == "pfs" and statement else None,
            created_by=user.id,
            token=f"{base}.{kind}",
        )
        link.packet_id = packet_id
        managed_kind = await managed_snapshot(db, profile, kind)
        if managed_kind:
            link.financial_family_id = UUID(managed_kind["family_id"])
        if kind == "pfs" and statement and statement.status == "submitted":
            link.completed_at = now
        expires_at = link.expires_at
    await db.flush()

    await file_events.emit(
        db,
        profile=profile,
        kind="forms.packet_sent",
        visibility=file_events.VISIBILITY_CLIENT,
        title="Financial forms packet was sent",
        actor=user,
        target_type="financial_form_packet",
        target_id=packet_id,
        meta={"packet_id": str(packet_id), "kinds": list(kinds)},
    )
    await profiles.log_profile_action(
        db, profile, user, "financial_form.packet_link_minted",
        f"Created a packet link that opens {len(kinds)} financial forms",
        target_type="financial_form_packet", target_id=packet_id,
    )
    await db.commit()
    return {
        "url": f"{get_settings().frontend_app_url.rstrip('/')}/forms/packet/{base}",
        "expires_at": expires_at,
        "packet_id": packet_id,
    }


@router.post("/{profile_id}/financial-forms/packets/{packet_id}/revoke")
async def revoke_financial_form_packet(
    profile_id: UUID,
    packet_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Close a forwarded packet: every child link stops working at once.
    `is_open` already honours `revoked_at`, so an open tab flips to "no longer
    available" on its next save."""
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_financial_sharing_staff(db, profile, user)
    children = list(
        (
            await db.execute(
                select(FinancialFormLink).where(
                    FinancialFormLink.profile_id == profile.id,
                    FinancialFormLink.packet_id == packet_id,
                )
            )
        )
        .scalars()
        .all()
    )
    if not children:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Packet not found")
    now = datetime.now(UTC)
    for link in children:
        if link.revoked_at is None:
            link.revoked_at = now
    await profiles.log_profile_action(
        db, profile, user, "financial_form.packet_revoked",
        "Closed a financial forms packet link",
        target_type="financial_form_packet", target_id=packet_id,
    )
    await db.commit()
    return {"revoked": True}


# ---------------------------------------------------------------------------
# The worksheet: the four forms as one grid
#
# Staff-facing. The same body readers and the same save functions the stacked
# forms use — this adds the workbook clock, per-cell writes, and links that
# open part of the workbook rather than all of it. The no-login half of these
# routes, and the live stream, land separately.
# ---------------------------------------------------------------------------


@router.get("/{profile_id}/sheets")
async def read_worksheet(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """All four sheets in one answer: shape, values and computed figures.

    One call rather than four. A tab bar that cannot see what the other three
    hold cannot tell you which of them is still empty, and scope has to be
    applied in one place on the server rather than four times over.

    Opening the worksheet creates its row if the file has none. A read that
    writes is unusual, but the workbook clock has to exist before anyone can
    edit a cell or be handed a link joined to it, and the alternative is a
    "create worksheet" button that would never mean anything to the desk.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    worksheet = await sheets.ensure_worksheet(db, profile, created_by=user.id)
    payload = await sheets.read_sheets(
        db, profile, kinds=sheets.KINDS, origin="admin", can_edit=True, worksheet=worksheet
    )
    await db.commit()
    return payload


@router.post("/{profile_id}/sheets/cells")
async def write_worksheet_cells(
    profile_id: UUID,
    payload: WorksheetCellWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Write the cells that changed.

    The grain is a cell because the grain of the conflict is a cell: two people
    typing in different lines of the same statement is the design, not a
    collision, and a whole-body version check would 409 on both of them. The
    body is loaded, the keys are patched onto it, and the existing save
    function does the rest — so the draft→submitted latch, blank staying null,
    and `save_debt_rows`' rule that a save writes only its own origin's rows
    all still hold.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user, submit=True)
    result = await sheets.apply_cell_edits(
        db,
        profile,
        [edit.model_dump() for edit in payload.edits],
        base_rev=payload.base_rev,
        origin="admin",
        actor_user_id=user.id,
    )
    await db.commit()
    # After the commit: the document the AI reads should carry what was just
    # typed, and re-rendering it must never be able to fail the save. Queued
    # rather than rendered here — on a grid a save is a cell, and the redraw
    # waits 120 seconds for the typing to stop so the PDF is filed once, on the
    # finished figure, instead of once per keystroke.
    await sheets.refresh_touched_pdfs(
        db, profile, [edit.sheet for edit in payload.edits],
        actor_name=getattr(user, "name", None), actor_email=getattr(user, "email", None),
    )
    return result


@router.post("/{profile_id}/sheets/rows")
async def write_worksheet_row(
    profile_id: UUID,
    payload: WorksheetRowOp,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Add or remove a line on the debt schedule or a supporting schedule.

    Rows are added here rather than by the browser inventing one, so two people
    adding a line at the same moment get two lines instead of one collision.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user, submit=True)
    result = await sheets.apply_row_op(
        db,
        profile,
        kind=payload.sheet,
        op=payload.op,
        row_id=payload.row_id,
        after=payload.after,
        block=payload.block,
        origin="admin",
        actor_user_id=user.id,
        visible=payload.visible,
    )
    await db.commit()
    # Queued, not rendered: see `write_worksheet_cells` above.
    await sheets.refresh_touched_pdfs(
        db, profile, [payload.sheet],
        actor_name=getattr(user, "name", None), actor_email=getattr(user, "email", None),
    )
    return result


@router.post("/{profile_id}/worksheets/{worksheet_id}/links", status_code=status.HTTP_201_CREATED)
async def mint_worksheet_link(
    profile_id: UUID,
    worksheet_id: UUID,
    payload: WorksheetLinkCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """A link that opens some of the worksheet, to somebody with no login.

    **Its token is drawn on its own.** The forms packet derives four child
    tokens from one base (`{base}.{kind}`), which means any child yields the
    base and the base yields all four children — under that scheme a link
    advertised as "P&L and balance sheet only" would be a lie, because its
    holder could reach the personal financial statement. Links here are joined
    to each other by `worksheet_id`, which is data, and what each one opens is
    stored as rows rather than encoded in a name.
    """
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_financial_sharing_staff(db, profile, user)
    worksheet = await db.get(FinancialWorksheet, worksheet_id)
    if worksheet is None or worksheet.profile_id != profile.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Worksheet not found")

    wanted = [kind for kind in sheets.KINDS if kind in set(payload.sheets)]
    if not wanted:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "A link has to open at least one sheet"
        )
    # Clamped, and never zero: `mint_link` reads a falsy TTL as "no expiry",
    # and a worksheet link that never dies is exactly the permanent credential
    # sitting in a forwarded inbox that `expires_at` exists to prevent.
    ttl = payload.ttl_days if payload.ttl_days is not None else financial_statements.DEFAULT_LINK_TTL_DAYS
    ttl = min(max(int(ttl), 1), 365)

    link, token = await financial_statements.mint_link(
        db,
        profile,
        kind="worksheet",
        label=payload.label,
        invitee_email=payload.invitee_email,
        created_by=user.id,
        ttl_days=ttl,
        token=secrets.token_urlsafe(32),
    )
    link.worksheet_id = worksheet.id
    link.packet_id = worksheet.packet_id
    link.permission = payload.permission
    for kind in wanted:
        db.add(FinancialFormLinkSheet(link_id=link.id, sheet_kind=kind))

    # A link that can be written to, or that opens the personal financial
    # statement, gets a second factor. The URL is otherwise the entire
    # credential, it lives for a month, and it is meant to be forwarded — the
    # PIN is what keeps a mis-sent link from being a working one. Returned once,
    # here, and never recoverable afterwards.
    from app.services import worksheet_links

    pin: str | None = None
    if worksheet_links.pin_required_for(payload.permission, wanted):
        pin = await worksheet_links.set_pin(link)
    await db.flush()

    await profiles.log_profile_action(
        db, profile, user, "financial_form.worksheet_link_minted",
        f"Shared {len(wanted)} worksheet sheet(s) as a {payload.permission} link"
        + (" with a PIN" if pin else ""),
        target_type="financial_worksheet", target_id=worksheet.id,
        metadata={
            "link_id": str(link.id), "sheets": wanted,
            "permission": payload.permission, "pin_set": bool(pin),
        },
    )
    await db.commit()
    return {
        "url": f"{get_settings().frontend_app_url.rstrip('/')}/forms/worksheet/{token}",
        "expires_at": link.expires_at,
        "worksheet_id": worksheet.id,
        "link_id": link.id,
        "permission": payload.permission,
        "sheets": wanted,
        # Shown once. Only the hash is stored, so a lost PIN is reset, not read.
        "pin": pin,
    }


@router.post("/{profile_id}/worksheets/links/{link_id}/revoke")
async def revoke_worksheet_link(
    profile_id: UUID,
    link_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Close one shared link. `is_open` already honours `revoked_at`, so an
    open tab stops working on its next read or write."""
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_financial_sharing_staff(db, profile, user)
    link = (
        await db.execute(
            select(FinancialFormLink).where(
                FinancialFormLink.id == link_id,
                FinancialFormLink.profile_id == profile.id,
                FinancialFormLink.kind == "worksheet",
            )
        )
    ).scalar_one_or_none()
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Link not found")
    if link.revoked_at is None:
        link.revoked_at = datetime.now(UTC)
    await profiles.log_profile_action(
        db, profile, user, "financial_form.worksheet_link_revoked",
        "Closed a worksheet share link",
        target_type="financial_worksheet", target_id=link.worksheet_id,
        metadata={"link_id": str(link.id)},
    )
    await db.commit()
    return {"revoked": True}


async def _stored_form_document(
    db: AsyncSession, profile: ApplicationProfile, kind: str
) -> Response | None:
    """The document sitting in this form's slot, when nobody typed the figures.

    A borrower can answer any of these requests by uploading their own sheet,
    and then there is nothing to render — but there is very much something to
    hand a partner. Streamed through the API rather than redirected to a
    presigned URL: the caller reads this as a blob, and a cross-origin redirect
    to S3 turns a working download into a CORS question.

    Newest first, because a re-upload is a correction.
    """
    slot = await _requested_slot(db, profile, kind)
    if slot is None:
        return None
    file = (
        (
            await db.execute(
                select(BucketFile)
                .where(
                    BucketFile.requested_document_id == slot.id,
                    BucketFile.deleted_at.is_(None),
                )
                .order_by(BucketFile.created_at.desc())
            )
        )
        .scalars()
        .first()
    )
    if file is None:
        return None

    # Imported here rather than at module scope: these are buckets.py's storage
    # helpers, and pulling them in at import time couples two routers that do
    # not otherwise depend on each other.
    from app.routers.buckets import _bucket_storage_config, _s3_client

    bucket, _, _ = _bucket_storage_config()
    try:
        obj = _s3_client().get_object(Bucket=bucket, Key=file.s3_key)
        content = obj["Body"].read()
    except Exception:  # noqa: BLE001
        logger.exception("financial form document fetch failed key=%s", file.s3_key)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The stored document could not be retrieved. Open it from Evidence instead.",
        ) from None

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", file.file_name).strip("-") or "document.pdf"
    return Response(
        content=content,
        media_type=file.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Cache-Control": "no-store",
        },
    )


async def _rendered_or_stored_404(
    db: AsyncSession, profile: ApplicationProfile, kind: str, message: str
) -> Response:
    """Nothing typed. Hand back the uploaded answer if there is one, else say so."""
    stored = await _stored_form_document(db, profile, kind)
    if stored is not None:
        return stored
    raise HTTPException(status.HTTP_404_NOT_FOUND, message)


@router.get("/{profile_id}/financial-forms/{kind}/pdf")
async def financial_form_pdf(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The filled form as a PDF, rendered from the figures we hold right now.

    Rendered on demand rather than served from the copy stored at submission.
    Those are not the same document: filing writes a sheet onto the checklist,
    which is the artifact a partner was sent and must not change underneath
    them, while this is "show me what the file says today" — after a desk
    correction, and before anything has been filed at all. A desk that can only
    get a PDF by filing one is a desk that files to look.

    One route for every form. When nothing was typed but the borrower answered
    by uploading their own sheet, that document is returned instead — a desk
    asking for the PDF wants what is on the file, not a lecture about which
    route it arrived by. 404 only when there is genuinely nothing.
    """
    if kind not in _FORM_SLOT_CATEGORY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    managed = await managed_snapshot(db, profile, kind)
    if managed:
        if not managed["current_version_id"]:
            raise HTTPException(404, "Save a financial version before downloading its PDF")
        from app.services.financial_workspace import version_pdf
        content, name = await version_pdf(db, profile, UUID(managed["current_version_id"]))
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "financial-version.pdf"
        return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{safe_name}"', "Cache-Control": "no-store"})

    if kind in {"real_estate_schedule", "operating_plan"}:
        raise HTTPException(404, "Save a version before downloading its PDF")

    prefill = await financial_statements.form_prefill(db, profile)
    business = prefill.get("business_name") or "the business"
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    # A filename someone can find again in a downloads folder six weeks later.
    safe = re.sub(r"[^A-Za-z0-9]+", "-", business).strip("-").lower() or "business"

    if kind in business_statement_schema.KINDS:
        statement = await business_statements.latest_for_profile(db, profile.id, kind)
        if statement is None or not (statement.body or {}):
            return await _rendered_or_stored_404(
                db, profile, kind,
                f"Nothing has been filled in on the {_FORM_LABEL[kind].lower()} yet.",
            )
        pdf = (
            dealer_forms_pdf.render_p_and_l_pdf(body=statement.body or {})
            if kind == "p_and_l"
            else dealer_forms_pdf.render_balance_sheet_pdf(body=statement.body or {})
        )
        filename = f"{kind.replace('_', '-')}-{safe}-{stamp}.pdf"
    elif kind == "debt_schedule":
        body = await financial_statements.debt_body_for_profile(db, profile)
        rows = financial_statements.debt_rows_from_body(body)
        if not rows:
            return await _rendered_or_stored_404(
                db, profile, kind, "Nothing has been filled in on the debt schedule yet."
            )
        facts = financial_statements.debt_key_facts(rows)
        pdf = dealer_forms_pdf.render_debt_schedule_pdf(
            business_name=business,
            rows=rows,
            total_balance=facts["total_outstanding_balance"],
            total_monthly=facts["total_monthly_debt_service"],
        )
        filename = f"debt-schedule-{safe}-{stamp}.pdf"
    else:
        statement = await financial_statements.latest_for_profile(db, profile.id)
        if statement is None or not (statement.body or {}):
            return await _rendered_or_stored_404(
                db, profile, kind, "Nothing has been filled in on the financial statement yet."
            )
        statement_date = (
            statement.statement_date.isoformat() if statement.statement_date else "not stated"
        )
        pdf = dealer_forms_pdf.render_pfs_413_pdf(
            body=statement.body or {}, statement_date=statement_date
        )
        applicant = (statement.body or {}).get("applicant") or {}
        who = re.sub(r"[^A-Za-z0-9]+", "-", str(applicant.get("name") or "")).strip("-").lower()
        filename = f"personal-financial-statement-{who or safe}-{stamp}.pdf"

    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            # inline, so a click opens it in the browser's viewer and the desk
            # can read it without it landing in downloads first.
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/{profile_id}/financial-forms/{kind}/request", status_code=status.HTTP_201_CREATED)
async def request_financial_form(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Put the form on the file's checklist.

    Idempotent: asking twice does not produce two rows for the same thing, which
    is what would happen if two people on the desk both decided the borrower
    needed a debt schedule.
    """
    if kind not in _FORM_SLOT_CATEGORY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    profile = await profiles.load_profile(db, profile_id, user)
    _require_statement_staff(user)
    await _require_partner_form_write(db, profile, user)
    if profile.primary_bucket_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This file has no document room to request into"
        )

    if kind == "operating_plan":
        from app.services.operating_plan_forms import ensure_request

        _slot, already = await ensure_request(db, profile, actor=user)
        await profiles.log_profile_action(db, profile, user, "financial_form.requested", "Requested operating expenses and earnings plan", target_type="financial_form", target_id=profile.id)
        if not already:
            await file_events.emit(db, profile=profile, kind="document.requested", visibility=file_events.VISIBILITY_CLIENT, title="We asked for operating expenses and earnings plan", actor=user, target_type="financial_form", target_id=profile.id, meta={"kind": kind})
        await db.commit()
        return {"requested": True, "already": already}
    if kind == "real_estate_schedule":
        from app.services.real_estate_forms import ensure_request

        _slot, already = await ensure_request(db, profile, actor=user)
        await profiles.log_profile_action(db, profile, user, "financial_form.requested", "Requested the real estate schedule",
            target_type="financial_form", target_id=profile.id)
        if not already:
            await file_events.emit(db, profile=profile, kind="document.requested", visibility=file_events.VISIBILITY_CLIENT,
                title="We asked for the real estate schedule", actor=user, target_type="financial_form", target_id=profile.id, meta={"kind": kind})
        await db.commit()
        return {"requested": True, "already": already}
    if kind == "pfs":
        # Personal statements are on a file only while something asks for
        # them; the desk asking is one of those things (owner_statements).
        from app.services import owner_statements

        _slot, already = await owner_statements.ensure_request(db, profile, actor=user)
        if not already:
            await profiles.log_profile_action(db, profile, user, "financial_form.requested", "Requested the personal financial statement",
                target_type="financial_form", target_id=profile.id)
            await file_events.emit(db, profile=profile, kind="document.requested", visibility=file_events.VISIBILITY_CLIENT,
                title="We asked for the personal financial statement", actor=user, target_type="financial_form",
                target_id=profile.id, meta={"kind": kind})
        await db.commit()
        return {"requested": True, "already": already}

    existing = await _requested_slot(db, profile, kind)
    if existing is not None:
        return {"requested": True, "already": True}

    if kind in business_statement_schema.KINDS:
        await business_statements.ensure_slot(db, profile, kind, required=True)
    else:
        db.add(
            BucketRequestedDocument(
                bucket_id=profile.primary_bucket_id,
                name=_FORM_LABEL[kind],
                category=_FORM_SLOT_CATEGORY[kind],
                description=(
                    "Fill this in online or upload your own — either satisfies the request."
                ),
                required=True,
                status="requested",
            )
        )
    await profiles.log_profile_action(
        db, profile, user, "financial_form.requested",
        f"Requested the {_FORM_LABEL[kind].lower()}",
        target_type="financial_form", target_id=profile.id,
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="document.requested",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"We asked for the {_FORM_LABEL[kind].lower()}",
        actor=user,
        target_type="financial_form",
        target_id=profile.id,
        meta={"kind": kind},
    )
    await db.commit()
    return {"requested": True, "already": False}


@router.post(
    "/{profile_id}/financial-forms/{kind}/email-link",
    response_model=RoomDeliveryReceipt,
)
async def email_financial_form_link(
    profile_id: UUID,
    kind: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RoomDeliveryReceipt:
    """Put the form on the checklist and email the client the link that fills it in.

    The one click for the desk when a file has no debt schedule (or personal
    statement, or business statement) yet. See `form_link_email` for what it
    writes and why a second click does not mail the client twice.
    """
    from app.services import form_link_email

    _require_underwriting_actor(user)
    if kind not in _FORM_SLOT_CATEGORY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown form")
    # On the checklist first. Idempotent, and it commits its own write.
    await request_financial_form(profile_id, kind, user, db)
    profile = await profiles.load_profile(db, profile_id, user)
    slot = await _requested_slot(db, profile, kind)
    delivery = await form_link_email.email_form_link(
        db, profile=profile, kind=kind, label=_FORM_LABEL[kind], slot=slot, user=user
    )
    await db.commit()
    return _room_delivery_read(delivery)


# ---------------------------------------------------------------------------
# Requirements the desk adds to one file from the library.
# (app/services/requirement_library.py)
# ---------------------------------------------------------------------------


@router.get("/{profile_id}/requirement-library", response_model=RequirementLibraryRead)
async def get_requirement_library(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> RequirementLibraryRead:
    """Every document and form the desk can add to this file, one per key."""
    from app.models.application_profile import ApplicationRequirementState
    from app.schemas.requirement_library import LibraryCategoryRead, LibraryItemRead
    from app.services import requirement_library as library

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    candidates = await library.library_candidates(db)
    states = (
        await db.execute(
            select(ApplicationRequirementState).where(ApplicationRequirementState.profile_id == profile.id)
        )
    ).scalars().all()
    on_file = {
        state.requirement_key
        for state in states
        if not (state.provenance or {}).get("inactive_definition")
    }
    from app.services.requirement_lifecycle import DEBT_KEYS
    if "business_debt_schedule" in on_file:
        on_file.update(DEBT_KEYS)
    added = {entry["key"] for entry in library.clean_entries(profile.extra_requirements)}
    items = [
        LibraryItemRead(
            key=item.key,
            label=item.label,
            category=item.category,
            category_label=library.category_label(item.category),
            kind=item.kind,
            required_level=item.required_level,
            description=item.description,
            form_kind=item.form_kinds[0] if item.form_kinds else None,
            form_kinds=list(item.form_kinds),
            client_visible=item.client_visible,
            verification_required=item.verification_required,
            source=item.source,
            on_file=item.key in on_file or item.key in added,
            added=item.key in added,
            source_requirement_id=item.requirement_id,
        )
        for item in candidates
    ]
    categories = [
        LibraryCategoryRead(key=key, label=library.category_label(key))
        for key in dict.fromkeys(item.category for item in candidates)
    ]
    return RequirementLibraryRead(profile_id=profile.id, items=items, categories=categories)


@router.post("/{profile_id}/requirements", response_model=ApplicationProgramReadiness)
async def add_application_requirement(
    profile_id: UUID,
    payload: RequirementAddWrite,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    """Add one library requirement (or a custom one) to this file's checklist.

    Idempotent for a key already added; 409 for a key the file already requires
    through its policy or a selected program. Returns the refreshed readiness.
    """
    from app.services import requirement_library as library

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    before = await application_programs.get_program_readiness(db, profile)
    from app.services import requirement_lifecycle
    removed_key = requirement_lifecycle.resolve_requirement_key(before.inactive_requirements, payload.requirement_key) if payload.requirement_key else None
    removed = next((item for item in before.inactive_requirements if item.requirement_key == removed_key), None)
    if removed is not None:
        await requirement_lifecycle.change(db, profile, removed.requirement_key, action="restore", reason="", actor=user)
        from app.services import owner_statements

        if removed.requirement_key == owner_statements.REQUIREMENT_KEY:
            # Restored, a personal statement still needs something to ask for
            # it; adding it back is the desk asking.
            await owner_statements.ask_for_file(db, profile, user=user)
        await profiles.log_profile_action(db, profile, user, "requirement.restored", f"Restored {removed.label} to the checklist",
                                         target_type="application_requirement", target_id=profile.id,
                                         metadata={"requirement_key": removed.requirement_key})
        readiness = await application_programs.get_program_readiness(db, profile)
        await db.commit()
        return readiness
    on_file = {
        item.requirement_key: {
            "program_keys": list(item.source_program_keys or []),
            "policy_keys": list(item.source_policy_keys or []),
        }
        for item in before.requirements
    }
    plan = await library.plan_add(
        db,
        profile,
        requirement_key=payload.requirement_key,
        custom=payload.custom.model_dump() if payload.custom else None,
        required_level=payload.required_level,
        note=payload.note,
        user_id=user.id,
        on_file=on_file,
        user_name=(user.name or user.email),
    )
    if plan.already:
        await db.commit()
        return before
    profile.extra_requirements = library.with_entry(profile, plan.entry)
    await db.flush()
    readiness = await application_programs.get_program_readiness(db, profile)
    label = next(
        (item.label for item in readiness.requirements if item.requirement_key == plan.entry["key"]), plan.label
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "requirement.added",
        f"Added {label} to the checklist",
        target_type="application_requirement",
        target_id=profile.id,
        metadata={
            "requirement_key": plan.entry["key"],
            "required_level": plan.entry["required_level"],
            "custom": plan.entry["custom"],
            "note": plan.entry.get("note"),
        },
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="requirement.added",
        visibility=file_events.VISIBILITY_TEAM,
        title=f"Added {label} to the checklist",
        actor=user,
        target_type="application_requirement",
        target_id=profile.id,
        meta={"requirement_key": plan.entry["key"]},
    )
    await db.commit()
    return readiness


class RequirementLifecycleWrite(BaseModel):
    action: Literal["remove", "restore"]
    reason: str = Field(default="", max_length=2000)
    confirmed: Literal[True]


@router.post("/{profile_id}/requirements/{requirement_key}/lifecycle", response_model=ApplicationProgramReadiness)
async def change_application_requirement_lifecycle(
    profile_id: UUID, requirement_key: str, payload: RequirementLifecycleWrite,
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    from app.services import requirement_lifecycle

    _require_underwriting_actor(user)
    if payload.action == "remove" and len(payload.reason.strip()) < 8:
        raise HTTPException(422, "A reason of at least eight characters is required")
    profile = await profiles.load_profile(db, profile_id, user)
    await requirement_lifecycle.change(db, profile, requirement_key, action=payload.action, reason=payload.reason.strip(), actor=user)
    await profiles.log_profile_action(db, profile, user, f"requirement.{payload.action}",
        f"{payload.action.title()} checklist item {requirement_key}", target_type="application_requirement", target_id=profile.id,
        metadata={"requirement_key": requirement_key, "reason": payload.reason})
    readiness = await application_programs.get_program_readiness(db, profile)
    await db.commit()
    return readiness


@router.delete("/{profile_id}/requirements/{requirement_key}/added", response_model=ApplicationProgramReadiness)
async def remove_added_application_requirement(
    profile_id: UUID,
    requirement_key: str,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationProgramReadiness:
    """Take a requirement the desk added off this file. 404 for anything the
    desk did not add: a program's or the policy's requirement is waived or set
    aside instead, never removed."""
    from app.services import requirement_library as library

    _require_underwriting_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    entry = library.find_entry(profile, requirement_key)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That requirement was not added to this file")
    from app.services import requirement_lifecycle
    await requirement_lifecycle.change(db, profile, requirement_key, action="remove", reason="Removed from the staff-added checklist", actor=user)
    await db.flush()
    readiness = await application_programs.get_program_readiness(db, profile)
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "requirement.removed",
        f"Took {requirement_key} off the checklist",
        target_type="application_requirement",
        target_id=profile.id,
        metadata={"requirement_key": requirement_key},
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="requirement.removed",
        visibility=file_events.VISIBILITY_TEAM,
        title=f"Took {requirement_key.replace('_', ' ')} off the checklist",
        actor=user,
        target_type="application_requirement",
        target_id=profile.id,
        meta={"requirement_key": requirement_key},
    )
    await db.commit()
    return readiness
