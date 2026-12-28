from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os.deps import resolve_dealer_scope
from app.dealer_os.models import (
    DealerAuditLog,
    DealerBusiness,
    DealerDocument,
    DealerOwner,
    DealerPlaidItem,
    DealerRepAppointment,
    DealerRepAppointmentActivity,
)
from app.dealer_os.services import plaid_client
from app.enums import Role
from app.lead_types import application_vertical_for, normalize_funding_intent
from app.models.activity import Activity
from app.models.application_profile import (
    ApplicationExtractedFact,
    ApplicationOwner,
    ApplicationPlaidItem,
    ApplicationProfile,
    ApplicationRequirementEvidence,
    ApplicationRequirementState,
    ApplicationTaxonomyEntry,
    PlaidAssetReport,
)
from app.models.bucket import (
    Bucket,
    BucketActivityLog,
    BucketFile,
    BucketFileAnalysis,
    BucketRequestedDocument,
)
from app.models.client import Client
from app.models.deal import Deal
from app.models.loan import Loan
from app.models.operator_file import BucketIntakeLink, BucketIntakeLinkFile
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.schemas.application_profile import (
    ApplicationBankConnectionRead,
    ApplicationBankEvidenceFileRead,
    ApplicationBankState,
    ApplicationDraftAnalysisStatus,
    ApplicationEvidenceRead,
    ApplicationEvidenceSummary,
    ApplicationIntelligenceRead,
    ApplicationProfileRead,
    ApplicationProgramReadiness,
    BusinessBankEvidence,
    ClientEvidenceBankingSummary,
    ClientEvidenceRequirementRead,
    EvidenceFileRead,
    EvidenceSourceRead,
    FileOwnerRead,
    FileOwnerRequirementState,
    IntelligenceMetric,
    UnifiedAuditEvent,
    UnlockedCopyRequestStateRead,
)
from app.scoping import scope_client_query, scope_loan_query
from app.services import locked_file_requests, person_names, plaid_policy, provenance
from app.services.bucket_evidence import (
    analysis_usability,
    classifications_for_requested_doc,
    effective_file_classification,
    statement_months_from_analysis,
    statement_period_month,
)
from app.services.deal_economics import optional_float
from app.services.dealer_partner_access import (
    REFERRAL_INTAKE_ROLES,
    require_dealer_partner_standing,
)
from app.services.extracted_facts import (
    accepted_review_group_keys,
    fact_review_group_key,
    pending_review_group_keys,
)
from app.services.fee_economics import accepted_earnings
from app.services.fee_economics import projection as fee_projection
from app.services.public_identifiers import public_requirement_key
from app.services.underwriting_intelligence import calculate_dscr
from app.services.user_access import is_audit_client

MAX_OWNERS = 5

_CLIENT_REQUIREMENT_COVERAGE_KEYS = frozenset(
    {
        "balance_sheet",
        "complete",
        "current",
        "months",
        "profit_and_loss",
        "required",
        "required_months",
        "required_years",
        "unit",
        "years",
    }
)
CREDIT_THRESHOLD = Decimal("20.00")
SUPPORTING_DOCUMENT_REQUIREMENT_KEY = "supporting_documents"
SUPPORTING_DOCUMENT_NAME = "Supporting / Other"


def _unlocked_copy_request_read(
    state: locked_file_requests.UnlockedCopyRequestState | None,
) -> UnlockedCopyRequestStateRead | None:
    if state is None:
        return None
    return UnlockedCopyRequestStateRead(
        requested_document_id=state.requested_document_id,
        request_status=state.request_status,
        delivery_id=state.delivery_id,
        delivery_status=state.delivery_status,
        requested_at=state.requested_at,
        last_delivery_at=state.last_delivery_at,
        replacement_review_state=state.replacement_review_state,
    )


def _client_requirement_coverage(coverage: dict | None) -> dict:
    """Remove classifier and playbook metadata from client room coverage."""
    if not isinstance(coverage, dict):
        return {}
    return {
        key: coverage[key]
        for key in _CLIENT_REQUIREMENT_COVERAGE_KEYS
        if key in coverage
    }


@dataclass(frozen=True)
class ManualStatementEvidence:
    months: list[str]
    file_count: int
    accepted_file_count: int
    pending_analysis_count: int
    needs_more_file_count: int
    rejected_file_count: int
    failed_analysis_count: int
    evidence_processing_count: int = 0
    files: tuple[ApplicationBankEvidenceFileRead, ...] = ()


def application_evidence_summary(
    evidence: ManualStatementEvidence,
) -> ApplicationEvidenceSummary:
    return ApplicationEvidenceSummary(
        bank_statement_months=evidence.months,
        bank_statement_file_count=evidence.file_count,
        bank_statement_accepted_count=evidence.accepted_file_count,
        bank_statement_processing_count=evidence.pending_analysis_count,
        bank_statement_needs_more_count=evidence.needs_more_file_count,
        bank_statement_rejected_count=evidence.rejected_file_count,
        bank_statement_failed_count=evidence.failed_analysis_count,
        bank_statement_coverage_complete=len(evidence.months) >= 6,
    )


def now() -> datetime:
    return datetime.now(UTC)


def evidence_preview_endpoint(profile_id: UUID, file_id: UUID) -> str:
    """Authenticated resolver for a short-lived inline evidence URL.

    Returning the resolver instead of a presigned storage URL keeps cached
    application snapshots free of storage credentials and rechecks profile
    access every time somebody opens a file.
    """
    return f"/api/v1/application-profiles/{profile_id}/evidence/files/{file_id}/url"


async def ensure_supporting_document_group(
    db: AsyncSession, profile: ApplicationProfile
) -> BucketRequestedDocument | None:
    """Keep one optional, multi-file destination on every application bucket.

    It is intentionally outside program readiness: files uploaded here are
    analyzed and may later be assigned to a real requirement, but the group
    itself never blocks the file or triggers a reminder.
    """
    if profile.primary_bucket_id is None:
        return None
    # Serialize repair/creation within a bucket. The partial unique index is
    # the final guard, while this lock keeps concurrent first reads idempotent.
    await db.execute(
        select(Bucket.id)
        .where(Bucket.id == profile.primary_bucket_id)
        .with_for_update()
    )
    existing = (
        await db.execute(
            select(BucketRequestedDocument).where(
                BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                BucketRequestedDocument.requirement_key
                == SUPPORTING_DOCUMENT_REQUIREMENT_KEY,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = (
            await db.execute(
                select(BucketRequestedDocument)
                .where(
                    BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                    BucketRequestedDocument.requirement_key.is_(None),
                    BucketRequestedDocument.required.is_(False),
                    BucketRequestedDocument.requires_signature.is_(False),
                    func.lower(func.trim(BucketRequestedDocument.name)).in_(
                        ("supporting / other", "supporting/other")
                    ),
                )
                .order_by(
                    BucketRequestedDocument.created_at.asc(),
                    BucketRequestedDocument.id.asc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    if existing is not None:
        existing.name = SUPPORTING_DOCUMENT_NAME
        existing.category = "Supporting documents"
        existing.description = (
            "Optional supporting material that does not match a requested item. "
            "Files are still analyzed and may be reassigned later."
        )
        existing.required = False
        existing.allow_multiple_files = True
        existing.requires_signature = False
        existing.requirement_key = SUPPORTING_DOCUMENT_REQUIREMENT_KEY
        existing.requirement_source = {"kind": "system_supporting", "client_visible": True}
        return existing

    row = BucketRequestedDocument(
        bucket_id=profile.primary_bucket_id,
        name=SUPPORTING_DOCUMENT_NAME,
        category="Supporting documents",
        description=(
            "Optional supporting material that does not match a requested item. "
            "Files are still analyzed and may be reassigned later."
        ),
        required=False,
        allow_multiple_files=True,
        status="requested",
        is_custom=False,
        requires_signature=False,
        requirement_key=SUPPORTING_DOCUMENT_REQUIREMENT_KEY,
        requirement_source={"kind": "system_supporting", "client_visible": True},
    )
    db.add(row)
    await db.flush()
    return row


async def client_evidence_banking_summary(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    readiness: ApplicationProgramReadiness | None = None,
    verification: FileOwnerRequirementState | None = None,
    banking: ApplicationBankState | None = None,
) -> ClientEvidenceBankingSummary:
    """Return only evidence and bank state that is safe for a client room."""
    from app.services import application_programs

    readiness = readiness or await application_programs.get_program_readiness(db, profile)
    verification = verification or await verification_state(db, profile)
    supporting = await ensure_supporting_document_group(db, profile)

    visible = [item for item in readiness.requirements if item.client_visible]
    satisfied_states = {"verified", "waived", "not_applicable"}
    requirement_rows: list[ClientEvidenceRequirementRead] = []
    processing_ids: set[UUID] = set()
    for item in visible:
        accepted_count = sum(
            evidence.ai_decision == "accepted" or evidence.verified
            for evidence in item.evidence_files
        )
        processing_count = sum(
            evidence.ai_decision == "processing" for evidence in item.evidence_files
        )
        processing_ids.update(
            evidence.file_id
            for evidence in item.evidence_files
            if evidence.ai_decision == "processing"
        )
        requirement_rows.append(
            ClientEvidenceRequirementRead(
                requirement_key=public_requirement_key(item.requirement_key),
                label=item.label,
                required_level=item.required_level,
                status=item.status,
                complete=(
                    item.status in satisfied_states
                    or item.verified_coverage_complete
                ),
                coverage_complete=bool(getattr(item, "coverage_complete", False)),
                evidence_count=item.evidence_count,
                accepted_evidence_count=accepted_count,
                processing_evidence_count=processing_count,
                coverage=_client_requirement_coverage(
                    item.verified_coverage or item.coverage
                ),
            )
        )

    required = [item for item in requirement_rows if item.required_level == "required"]
    completed = [item for item in required if item.complete]
    if banking is None:
        bank_items = await bank_rows(db, profile)
        evidence_summary = readiness.evidence_summary
    else:
        bank_items = banking.items
        evidence_summary = banking.evidence_summary
    connected = [item for item in bank_items if item.status == "active"
                 and getattr(item, "update_mode_reason", None) != plaid_policy.NO_BANK_ACCOUNTS]
    uploaded_count = evidence_summary.bank_statement_file_count
    bank_source = (
        "mixed"
        if connected and uploaded_count
        else "plaid"
        if connected
        else "uploaded_statements"
        if uploaded_count
        else "none"
    )
    supporting_file_count = 0
    if supporting is not None:
        supporting_file_count = int(
            (
                await db.execute(
                    select(func.count()).select_from(BucketFile).where(
                        BucketFile.requested_document_id == supporting.id,
                        BucketFile.deleted_at.is_(None),
                        BucketFile.status == "uploaded",
                    )
                )
            ).scalar_one()
        )

    return ClientEvidenceBankingSummary(
        requirements=requirement_rows,
        required_count=len(required),
        completed_required_count=len(completed),
        missing_required_count=len(required) - len(completed),
        processing_file_count=len(processing_ids),
        supporting_group_id=supporting.id if supporting else None,
        supporting_group_name=supporting.name if supporting else None,
        supporting_file_count=supporting_file_count,
        bank_evidence=BusinessBankEvidence(
            source=bank_source,
            connected_institutions=len(connected),
            banking_access_complete=verification.business_banking_complete,
            accepted_statement_months=evidence_summary.bank_statement_months,
            required_statement_months=evidence_summary.bank_statement_required_months,
            statement_coverage_complete=evidence_summary.bank_statement_coverage_complete,
            processing_files=evidence_summary.bank_statement_processing_count,
            needs_attention_files=(
                evidence_summary.bank_statement_needs_more_count
                + evidence_summary.bank_statement_rejected_count
                + evidence_summary.bank_statement_failed_count
            ),
            reconnect_required=(
                not connected
                and uploaded_count == 0
                and not verification.business_banking_complete
            ),
            counted_accounts=list(getattr(profile, "counted_bank_accounts", None) or []),
        ),
    )


def normalized_email(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


def normalized_phone(value: str | None) -> str | None:
    from app.dealer_os.services.consent_delivery import normalize_phone

    return normalize_phone(value)


async def affected_profiles_for_file(
    db: AsyncSession, file: BucketFile
) -> list[ApplicationProfile]:
    """Return every application that owns or actively selected this file."""
    linked_intake_ids = list(
        (
            await db.execute(
                select(BucketIntakeLink.intake_id)
                .join(
                    BucketIntakeLinkFile,
                    BucketIntakeLinkFile.link_id == BucketIntakeLink.id,
                )
                .where(
                    BucketIntakeLinkFile.bucket_file_id == file.id,
                    BucketIntakeLinkFile.removed_at.is_(None),
                    BucketIntakeLink.unlinked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    profile_filter = [ApplicationProfile.primary_bucket_id == file.bucket_id]
    if linked_intake_ids:
        profile_filter.append(ApplicationProfile.intake_id.in_(linked_intake_ids))
    rows = list(
        (
            await db.execute(
                select(ApplicationProfile)
                .where(or_(*profile_filter))
                .order_by(ApplicationProfile.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    return list({profile.id: profile for profile in rows}.values())


def profile_field_limit(field: str) -> int | None:
    """How many characters one of the file's text fields holds, read off its
    column so the rule cannot drift from the table."""
    column = ApplicationProfile.__table__.c.get(field)
    return getattr(getattr(column, "type", None), "length", None) if column is not None else None


def fits_profile_field(field: str, value: str) -> bool:
    limit = profile_field_limit(field)
    return limit is None or len(value) <= limit


_PHONE_FACT_KEYS = frozenset({"phone", "business_phone", "contact_phone", "mobile_phone", "cell_phone", "home_phone", "work_phone"})
_EMAIL_FACT_KEYS = frozenset({"email", "borrower_email", "business_email", "contact_email"})
_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def contact_fact_reads(field_key: str, value: object) -> bool:
    """A phone fact must be a phone number and an email fact an email address.

    Document extraction has put a principal's name in the phone slot; that
    value is not kept as a suggestion the desk might accept or a form might
    prefill. Every other fact passes through untouched.
    """
    from app.schemas.phone import normalize as normalize_phone
    from app.services.extracted_facts import canonical_field_key

    key = canonical_field_key(field_key)
    if key in _PHONE_FACT_KEYS or key.endswith("_phone"):
        return normalize_phone(str(value)) is not None
    if key in _EMAIL_FACT_KEYS or key.endswith("_email"):
        return bool(_EMAIL_SHAPE.fullmatch(str(value).strip()))
    return True


async def capture_extracted_profile_facts(
    db: AsyncSession, *, file: BucketFile, analysis: BucketFileAnalysis
) -> list[UUID]:
    """Persist facts into applications that own the file's source bucket.

    Linked applications still have their readiness reconciled by
    ``reconcile_profiles_for_file``. Facts are deliberately not copied across a
    bucket link: unlinking or replacing that link must not leave another
    application's extracted-fact ledger holding stale source data.
    """
    profiles = [
        profile
        for profile in await affected_profiles_for_file(db, file)
        if profile.primary_bucket_id == file.bucket_id
    ]
    if not profiles:
        return []
    payload = analysis.analysis or {}
    facts = payload.get("profile_facts") if isinstance(payload.get("profile_facts"), dict) else {}
    for profile in profiles:
        accepted_rows = list(
            (
                await db.execute(
                    select(ApplicationExtractedFact).where(
                        ApplicationExtractedFact.profile_id == profile.id,
                        ApplicationExtractedFact.status == "accepted",
                    )
                )
            ).scalars().all()
        )
        accepted_groups = accepted_review_group_keys(accepted_rows)
        for field_key, raw in facts.items():
            if not isinstance(raw, dict):
                raw = {"value": raw}
            value = raw.get("value")
            if value in (None, ""):
                continue
            if not contact_fact_reads(str(field_key), value):
                continue
            normalized = " ".join(str(value).casefold().split())
            # Once an operator accepts a scalar logical field, later uploads
            # must not reopen it. Multi-valued facts suppress only the same
            # accepted value (for example, tax year 2025 does not hide 2024).
            candidate = SimpleNamespace(
                field_key=str(field_key),
                normalized_value=normalized,
                value={"value": value},
            )
            if fact_review_group_key(candidate) in accepted_groups:
                continue
            existing = (
                await db.execute(select(ApplicationExtractedFact.id).where(
                    ApplicationExtractedFact.profile_id == profile.id,
                    ApplicationExtractedFact.source_analysis_id == analysis.id,
                    ApplicationExtractedFact.field_key == field_key,
                    ApplicationExtractedFact.normalized_value == normalized,
                ).limit(1))
            ).scalar_one_or_none()
            if existing:
                continue
            confidence = raw.get("confidence")
            try:
                confidence_value = max(0.0, min(float(confidence), 1.0)) if confidence is not None else None
            except (TypeError, ValueError):
                confidence_value = None
            db.add(ApplicationExtractedFact(
                profile_id=profile.id, field_key=str(field_key)[:64], value={"value": value},
                normalized_value=normalized, confidence=confidence_value,
                source_file_id=file.id, source_analysis_id=analysis.id,
            ))
            profile.extraction_reviewed_at = None
            if field_key == "entity_type" and not getattr(profile, field_key, None):
                # The extraction returns free text. A legal form ("LLC",
                # "S corporation") goes onto the file; a sentence about how
                # the entity is taxed does not fit the field, and cutting it
                # to fit would put a wrong legal form on the file. It stays on
                # the fact above, in full, for the desk to accept or correct.
                entity_type = " ".join(str(value).split())
                if entity_type and fits_profile_field("entity_type", entity_type):
                    profile.entity_type = entity_type
        code_raw = facts.get("naics_code") or {}
        code = str(code_raw.get("value") if isinstance(code_raw, dict) else code_raw or "").strip()
        if re.fullmatch(r"\d{6}", code) and not getattr(profile, "classified_by_user_id", None):
            entry = (
                await db.execute(select(ApplicationTaxonomyEntry).where(
                    ApplicationTaxonomyEntry.level == 6,
                    ApplicationTaxonomyEntry.code == code,
                    ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
                ).limit(1))
            ).scalar_one_or_none()
            if entry:
                subindustry = await db.get(ApplicationTaxonomyEntry, entry.parent_id)
                industry = await db.get(ApplicationTaxonomyEntry, subindustry.parent_id) if subindustry else None
                if _apply_extracted_taxonomy(profile, entry, subindustry, industry):
                    profile.classification_provenance = {
                        "source": "document_extraction", "source_file_id": str(file.id),
                        "source_analysis_id": str(analysis.id), "status": "suggested",
                    }
    key_facts = payload.get("key_facts") if isinstance(payload.get("key_facts"), dict) else {}
    month = statement_period_month(key_facts.get("statement_period"))
    if analysis.classification == "bank_statement" and month and not file.statement_period:
        file.statement_period = month
    await db.flush()
    return [profile.id for profile in profiles]


def _apply_extracted_taxonomy(profile, activity, subindustry, industry) -> bool:
    """Fill one coherent taxonomy path, never mix classifications from documents.

    The extracted value remains in the review ledger even if it conflicts with
    a saved classification. Labels must come from the selected catalog entry,
    not a separately extracted label that may describe another business.
    """
    if (
        not subindustry or not industry
        or activity.level != 6 or subindustry.level != 3 or industry.level != 2
        or activity.parent_id != subindustry.id or subindustry.parent_id != industry.id
        or any(row.status not in {"official", "approved"} for row in (activity, subindustry, industry))
        or getattr(profile, "classified_by_user_id", None)
    ):
        return False
    for field, expected in (
        ("naics_code", activity.code), ("activity_entry_id", activity.id),
        ("subindustry_entry_id", subindustry.id), ("industry_entry_id", industry.id),
    ):
        existing = getattr(profile, field, None)
        if existing and str(existing).strip() != str(expected):
            return False
    for field, row in (("industry", industry), ("subindustry", subindustry)):
        existing = getattr(profile, field, None)
        # Older AI intakes stored the coarse selector in this column. It has no
        # catalog identity and must not block a coherent first NAICS suggestion.
        if field == "industry" and not getattr(profile, "industry_entry_id", None) and not getattr(profile, "naics_code", None):
            from app.services.main_street_programs import MAIN_STREET_INDUSTRIES

            if existing in MAIN_STREET_INDUSTRIES:
                continue
        if existing and str(existing).strip().casefold() not in {
            str(row.code).casefold(), row.label.casefold(),
        }:
            return False
    profile.naics_code = activity.code
    profile.naics_label = activity.label
    profile.activity_entry_id = activity.id
    profile.subindustry_entry_id = subindustry.id
    profile.industry_entry_id = industry.id
    profile.subindustry = subindustry.label
    profile.industry = industry.label
    return True


async def profile_read_current(db, profile, *, include_economics=False):
    from app.services.file_economics_projection import for_profile
    display = await for_profile(db, profile) if include_economics else None
    return profile_read(profile, include_economics=include_economics, display=display)


def profile_read(profile: ApplicationProfile, *, include_economics: bool = False, display: dict | None = None) -> ApplicationProfileRead:
    earnings = accepted_earnings(profile)
    return ApplicationProfileRead(
        id=profile.id,
        client_id=profile.client_id,
        deal_id=profile.deal_id,
        loan_id=profile.loan_id,
        intake_id=profile.intake_id,
        dealer_id=profile.dealer_id,
        primary_bucket_id=profile.primary_bucket_id,
        retention_class=getattr(profile, "retention_class", "application_record"),
        protected_until=getattr(profile, "protected_until", None),
        legal_hold=bool(getattr(profile, "legal_hold", False)),
        retention_state=getattr(profile, "retention_state", "unclassified"),
        communication_locale=getattr(profile, "communication_locale", "en"),
        communication_locale_source=getattr(
            profile, "communication_locale_source", "system_default"
        ),
        communication_locale_updated_at=getattr(
            profile, "communication_locale_updated_at", None
        ),
        plaid_assets_enabled=profile.plaid_assets_enabled,
        plaid_statements_enabled=profile.plaid_statements_enabled,
        plaid_policy_updated_at=profile.plaid_policy_updated_at,
        plaid_policy_updated_by_user_id=profile.plaid_policy_updated_by_user_id,
        vertical=profile.vertical,
        funding_category=profile.funding_category,
        entity_type=profile.entity_type,
        industry=profile.industry,
        subindustry=profile.subindustry,
        naics_code=profile.naics_code,
        naics_label=profile.naics_label,
        custom_industry=profile.custom_industry,
        industry_entry_id=profile.industry_entry_id,
        subindustry_entry_id=profile.subindustry_entry_id,
        activity_entry_id=profile.activity_entry_id,
        taxonomy_version=profile.taxonomy_version,
        classification_provenance=profile.classification_provenance,
        classification_revision=profile.classification_revision,
        classification_state=profile.classification_state,
        classified_at=profile.classified_at,
        backfill_needs_review=profile.backfill_needs_review,
        is_draft=profile.is_draft,
        draft_finalized_at=profile.draft_finalized_at,
        extraction_reviewed_at=profile.extraction_reviewed_at,
        bank_verification_override_at=profile.bank_verification_override_at,
        bank_verification_override_reason=profile.bank_verification_override_reason,
        underwriting_status=profile.underwriting_status,
        underwriting_approved_amount=profile.underwriting_approved_amount,
        underwriting_accepted_amount=profile.underwriting_accepted_amount,
        underwriting_funded_amount=profile.underwriting_funded_amount,
        underwriting_term_sheet_amount=profile.underwriting_term_sheet_amount,
        underwriting_current_dscr=profile.underwriting_current_dscr,
        underwriting_target_dscr=profile.underwriting_target_dscr,
        underwriting_approved_dscr=profile.underwriting_approved_dscr,
        underwriting_close_outcome=profile.underwriting_close_outcome,
        underwriting_notes=profile.underwriting_notes,
        underwriting_updated_by_user_id=profile.underwriting_updated_by_user_id,
        underwriting_updated_at=profile.underwriting_updated_at,
        forecast_fee_points=profile.forecast_fee_points if include_economics else None,
        origination_fee_points=profile.forecast_fee_points if include_economics else None,
        forecast_consulting_fee=profile.forecast_consulting_fee if include_economics else None,
        forecast_origination_earnings=optional_float(earnings.origination_earnings) if include_economics else None,
        forecast_consulting_earnings=optional_float(earnings.consulting_fee) if include_economics else None,
        forecast_earnings=optional_float(earnings.total) if include_economics else None,
        fee_economics=fee_projection(profile) if include_economics else None,
        projected_fee_economics=(display or {}).get("projected_fee_economics") if include_economics else None,
        closing_milestone=(display or {}).get("closing_milestone") if include_economics else None,
        estimated_close_date=profile.estimated_close_date,
        program_selection_mode=profile.program_selection_mode,
        program_selection_locked_at=profile.program_selection_locked_at,
        program_selection_locked_by_user_id=profile.program_selection_locked_by_user_id,
        missing_item_email_enabled=profile.missing_item_email_enabled,
        missing_item_email_last_sent_at=profile.missing_item_email_last_sent_at,
        missing_item_email_next_send_at=profile.missing_item_email_next_send_at,
        missing_item_email_attempts=profile.missing_item_email_attempts,
        missing_item_email_requirement_key=profile.missing_item_email_requirement_key,
        owner_storage="dealer" if profile.dealer_id else "application",
    )


async def _profile_is_visible(
    db: AsyncSession, profile: ApplicationProfile, user: User
) -> bool:
    if user.role in REFERRAL_INTAKE_ROLES:
        await require_dealer_partner_standing(db, user)
    if profile.dealer_id:
        is_training = (
            await db.execute(
                select(DealerBusiness.is_training).where(
                    DealerBusiness.id == profile.dealer_id
                )
            )
        ).scalar_one_or_none()
        if is_training:
            return user.role == Role.SUPER_ADMIN
    if user.role in (Role.SUPER_ADMIN, Role.LOAN_EXEC):
        return True
    if user.role == Role.VENDOR:
        return False
    if user.role in REFERRAL_INTAKE_ROLES and profile.intake_id:
        from app.services.partner_workspace import allowed

        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        if intake is not None and await allowed(db, intake, user):
            return True
        if user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
            return False
        if intake is not None and user.role == Role.BROKER:
            from app.models.partner_workspace import PartnerFileLink

            if intake.referral_partner_company_id is not None or await db.get(PartnerFileLink, intake.id) is not None:
                # An explicit firm file cannot be reached through a stale
                # legacy Client/Loan broker pointer after a reassignment.
                return False
    if profile.dealer_id:
        if is_audit_client(user) or user.role == Role.FIELD_REP:
            try:
                await resolve_dealer_scope(db, user, profile.dealer_id)
                return True
            except HTTPException:
                return False
        if user.role in REFERRAL_INTAKE_ROLES and profile.intake_id:
            visible_intake = (
                await db.execute(
                    select(PublicUnderwritingIntake.id).where(
                        PublicUnderwritingIntake.id == profile.intake_id,
                        PublicUnderwritingIntake.broker_id == user.id,
                    )
                )
            ).scalar_one_or_none()
            return visible_intake is not None
    if profile.loan_id:
        visible = (
            await db.execute(
                scope_loan_query(user, select(Loan.id).where(Loan.id == profile.loan_id))
            )
        ).scalar_one_or_none()
        if visible is not None:
            return True
    if profile.client_id:
        visible = (
            await db.execute(
                scope_client_query(
                    user, select(Client.id).where(Client.id == profile.client_id)
                )
            )
        ).scalar_one_or_none()
        if visible is not None:
            return True
    if profile.intake_id and user.role in REFERRAL_INTAKE_ROLES:
        visible_intake = (
            await db.execute(
                select(PublicUnderwritingIntake.id).where(
                    PublicUnderwritingIntake.id == profile.intake_id,
                    PublicUnderwritingIntake.broker_id == user.id,
                )
            )
        ).scalar_one_or_none()
        return visible_intake is not None
    if profile.intake_id and user.role == Role.FIELD_REP:
        owner = (
            await db.execute(
                select(PublicUnderwritingIntake.broker_id).where(
                    PublicUnderwritingIntake.id == profile.intake_id
                )
            )
        ).scalar_one_or_none()
        return owner == user.id
    return False


async def profile_read_for_actor(db: AsyncSession, profile: ApplicationProfile, user: User):
    from app.services.partner_client_authority import applies, require_scope

    if await applies(db, profile, user):
        try:
            await require_scope(db, profile, user, "view_financial_documents")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            # Build the contact/navigation shell from an allowlist. New read
            # fields must not accidentally disclose financial/internal state.
            return ApplicationProfileRead(
                id=profile.id, client_id=profile.client_id, intake_id=profile.intake_id,
                loan_id=profile.loan_id, deal_id=profile.deal_id, dealer_id=profile.dealer_id,
                primary_bucket_id=profile.primary_bucket_id, vertical=profile.vertical,
                classification_revision=profile.classification_revision,
                entity_type=profile.entity_type, industry=profile.industry,
                naics_code=profile.naics_code, naics_label=profile.naics_label,
                communication_locale=profile.communication_locale,
                underwriting_status=profile.underwriting_status, is_draft=profile.is_draft,
                owner_storage="dealer" if profile.dealer_id else "application",
                plaid_assets_enabled=False, plaid_statements_enabled=False,
                missing_item_email_enabled=False,
            )
    result = await profile_read_current(db, profile, include_economics=user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC})
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        result.underwriting_notes = None
        result.bank_verification_override_reason = None
    return result


async def load_profile(
    db: AsyncSession, profile_id: UUID, user: User, *, partner_scope: str | None = "view_financial_documents"
) -> ApplicationProfile:
    profile = await db.get(ApplicationProfile, profile_id)
    if profile is None or not await _profile_is_visible(db, profile, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application file not found")
    if partner_scope is not None and user.role in REFERRAL_INTAKE_ROLES:
        from app.services.partner_client_authority import applies, require_scope

        if await applies(db, profile, user):
            await require_scope(db, profile, user, partner_scope)
    return profile


async def _load_source(
    db: AsyncSession, source_kind: str, source_id: UUID, user: User
) -> Deal | Loan | PublicUnderwritingIntake | DealerBusiness:
    if user.role in REFERRAL_INTAKE_ROLES:
        await require_dealer_partner_standing(db, user)
    if source_kind == "deal":
        source = await db.get(Deal, source_id)
        if source:
            visible = (
                await db.execute(
                    scope_client_query(
                        user, select(Client.id).where(Client.id == source.client_id)
                    )
                )
            ).scalar_one_or_none()
            if visible is None:
                source = None
    elif source_kind == "loan":
        source = (
            await db.execute(
                scope_loan_query(user, select(Loan).where(Loan.id == source_id))
            )
        ).scalar_one_or_none()
    elif source_kind == "intake":
        source = await db.get(PublicUnderwritingIntake, source_id)
        if source is not None and user.role not in (Role.SUPER_ADMIN, Role.LOAN_EXEC):
            allowed = False
            if user.role in REFERRAL_INTAKE_ROLES:
                from app.services.partner_workspace import allowed as partner_allowed

                allowed = await partner_allowed(db, source, user)
            elif user.role == Role.FIELD_REP:
                allowed = source.broker_id == user.id
            elif source.client_id:
                allowed = (
                    await db.execute(
                        scope_client_query(
                            user, select(Client.id).where(Client.id == source.client_id)
                        )
                    )
                ).scalar_one_or_none() is not None
            if not allowed:
                source = None
    elif source_kind == "dealer":
        try:
            source = await resolve_dealer_scope(db, user, source_id)
        except HTTPException:
            source = None
    else:
        source = None
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application source not found")
    return source


def _vertical_for_intake(intake: PublicUnderwritingIntake) -> str:
    classified_type = (getattr(intake, "intake_state", None) or {}).get("lead_type")
    if classified_type:
        return application_vertical_for(classified_type)
    variant = (intake.variant or "").lower()
    if "mca" in variant:
        return "mca"
    if "dealer" in variant:
        return "dealer"
    if (
        "real_estate" in variant
        or "funding_review" in variant
        or "foreclosure" in variant
    ):
        return "real_estate"
    return "main_street"


def _canonical_funding_category(value: object | None) -> str | None:
    """Normalize known intent keys while preserving old catalog labels."""

    try:
        return normalize_funding_intent(value)
    except ValueError:
        return str(value).strip() or None if value is not None else None


# The one rule every writer of funding_category applies; exported for routers
# outside this module so the column stays one vocabulary.
canonical_funding_category = _canonical_funding_category


def _split_name(name: str) -> tuple[str, str]:
    parts = name.strip().split(None, 1)
    return (parts[0] if parts else "", parts[1] if len(parts) > 1 else "")


async def provision_profile_for_intake(
    db: AsyncSession, intake: PublicUnderwritingIntake, *, seed_primary_owner: bool = True,
    seed_origination_fee: bool = True,
) -> ApplicationProfile:
    """The application profile for an AI-intake file, created if missing.

    Split out of resolve_profile so it can run without a staff actor: an intake
    always carries its own bucket, so none of the branches that need a `user`
    apply. The profile is what turns the client's secure room from an empty
    shell into one with banking and agreements — _public_application_room looks
    the profile up by the link's bucket, and 404s the room without it.

    Idempotent: uq_application_profiles_intake makes the double-tap a race we
    lose politely rather than a duplicate.
    """
    diagnostic = (intake.intake_state or {}).get("capital_readiness_diagnostic")
    profile = (
        await db.execute(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
    ).scalar_one_or_none()
    if profile is not None:
        if diagnostic and not profile.self_reported_readiness_diagnostic:
            profile.self_reported_readiness_diagnostic = diagnostic
        locale_source = getattr(
            profile, "communication_locale_source", "system_default"
        )
        if locale_source not in {"borrower_selection", "staff_selection"}:
            locale = (diagnostic or {}).get("locale") or getattr(
                intake.preferred_language, "value", intake.preferred_language
            )
            if locale in {"en", "es"}:
                profile.communication_locale = locale
                profile.communication_locale_source = (
                    "borrower_selection" if diagnostic else "contact_default"
                )
        await db.flush()
        return profile

    # A file handed over from Capital OS already has a profile under its dealer.
    dealer = (
        await db.execute(select(DealerBusiness).where(DealerBusiness.handoff_intake_id == intake.id))
    ).scalar_one_or_none()
    if dealer is not None:
        profile = (
            await db.execute(select(ApplicationProfile).where(ApplicationProfile.dealer_id == dealer.id))
        ).scalar_one_or_none()
        if profile is not None:
            if profile.intake_id is None:
                profile.intake_id = intake.id
            if diagnostic and not profile.self_reported_readiness_diagnostic:
                profile.self_reported_readiness_diagnostic = diagnostic
            if getattr(profile, "communication_locale_source", "system_default") == "system_default":
                locale = (diagnostic or {}).get("locale") or getattr(
                    intake.preferred_language, "value", intake.preferred_language
                )
                if locale in {"en", "es"}:
                    profile.communication_locale = locale
                    profile.communication_locale_source = (
                        "borrower_selection" if diagnostic else "contact_default"
                    )
            await db.flush()
            return profile

    profile = ApplicationProfile(
        intake_id=intake.id,
        client_id=intake.client_id,
        primary_bucket_id=intake.bucket_id,
        underwriting_status="screening" if getattr(intake, "outcome_status", None) == "screening" else "collecting_docs",
        vertical=_vertical_for_intake(intake),
        funding_category=(intake.intake_state or {}).get("funding_intent")
        or intake.loan_purpose,
        # A declared broad intake category is not a canonical NAICS selection.
        # It remains in business_profile/main_street_details for program context.
        communication_locale=(diagnostic or {}).get("locale")
        if (diagnostic or {}).get("locale") in {"en", "es"}
        else getattr(intake.preferred_language, "value", intake.preferred_language) or "en",
        communication_locale_source="borrower_selection"
        if diagnostic
        else "contact_default",
        self_reported_readiness_diagnostic=diagnostic,
    )
    db.add(profile)
    try:
        await db.flush()
    except IntegrityError:
        # Two taps landed together; the other one won.
        await db.rollback()
        existing = (
            await db.execute(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
        ).scalar_one_or_none()
        if existing is None:
            raise
        return existing

    if seed_primary_owner:
        await _seed_primary_owner(db, profile, intake=intake)
    from app.services.fee_pricing_policy import seed_default_origination
    if seed_origination_fee:
        seed_default_origination(profile)
    await ensure_supporting_document_group(db, profile)
    await db.flush()
    return profile


async def _seed_primary_owner(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    intake: PublicUnderwritingIntake | None = None,
) -> None:
    """Suggest a named contact for review only where intake supports seeding."""
    if getattr(profile, "funding_category", None) == "merchant_services":
        return
    if profile.dealer_id is not None or (intake is not None and getattr(intake, "client_contact_suppressed", False)):
        return
    count = int(
        (
            await db.execute(
                select(func.count()).select_from(ApplicationOwner).where(
                    ApplicationOwner.profile_id == profile.id,
                    ApplicationOwner.archived_at.is_(None),
                )
            )
        ).scalar_one()
    )
    if count:
        return
    if intake is None and profile.intake_id:
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
    if intake is not None and (
        getattr(intake, "client_contact_suppressed", False)
        or (getattr(intake, "intake_state", None) or {}).get("experience_mode") in (
            "ultraflex_staged", "ez_term_direct",
        )
    ):
        # Opening a file later must respect the same boundary as draft creation.
        # An UltraFlex or direct EZ Term contact may be a representative.
        # Ownership must come from a roster, not from contact verification.
        return
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    name = (intake.full_name if intake else None) or (client.name if client else "")
    if not person_names.is_person_name(name):
        return
    first, last = _split_name(name)
    if not person_names.is_person_name_pair(first, last) or max(len(first), len(last)) > 80:
        return
    if name.strip().casefold() == (getattr(intake, "business_name", None) or "").strip().casefold():
        return
    db.add(
        ApplicationOwner(
            profile_id=profile.id,
            first_name=first,
            last_name=last,
            email=normalized_email((intake.email if intake else None) or (client.email if client else None)),
            phone=(intake.phone if intake else None) or (client.phone if client else None),
            ownership_pct=Decimal("100.00"),
            is_primary=True,
            backfill_needs_review=True,
        )
    )
    profile.backfill_needs_review = True


async def find_profile(
    db: AsyncSession,
    *,
    loan_id: UUID | None = None,
    intake_id: UUID | None = None,
    dealer_id: UUID | None = None,
    deal_id: UUID | None = None,
    bucket_id: UUID | None = None,
) -> ApplicationProfile | None:
    """The file behind a source, read-only.

    The same lineage `resolve_profile` walks — a loan reached through its deal
    or intake, an intake and a dealer joined by the handoff, a bucket by the
    profile that owns it — without a user, without visibility, and without
    creating anything. For the hooks that fire from webhooks, cron and public
    rooms: a source nobody has opened as a file yet simply has no profile.
    """

    async def _by(column, value: UUID | None) -> ApplicationProfile | None:
        if value is None:
            return None
        return (
            await db.execute(select(ApplicationProfile).where(column == value).limit(1))
        ).scalar_one_or_none()

    if loan_id is not None:
        found = await _by(ApplicationProfile.loan_id, loan_id)
        if found is None:
            loan = await db.get(Loan, loan_id)
            if loan is not None:
                found = await _by(ApplicationProfile.deal_id, loan.source_deal_id) or await _by(
                    ApplicationProfile.intake_id, loan.source_intake_id
                )
        if found is not None:
            return found
    if intake_id is not None:
        found = await _by(ApplicationProfile.intake_id, intake_id)
        if found is None:
            dealer_pk = (
                await db.execute(
                    select(DealerBusiness.id).where(DealerBusiness.handoff_intake_id == intake_id).limit(1)
                )
            ).scalar_one_or_none()
            found = await _by(ApplicationProfile.dealer_id, dealer_pk)
        if found is not None:
            return found
    if dealer_id is not None:
        found = await _by(ApplicationProfile.dealer_id, dealer_id)
        if found is None:
            handoff = (
                await db.execute(select(DealerBusiness.handoff_intake_id).where(DealerBusiness.id == dealer_id))
            ).scalar_one_or_none()
            found = await _by(ApplicationProfile.intake_id, handoff)
        if found is not None:
            return found
    if deal_id is not None:
        found = await _by(ApplicationProfile.deal_id, deal_id)
        if found is not None:
            return found
    if bucket_id is not None:
        return await _by(ApplicationProfile.primary_bucket_id, bucket_id)
    return None


async def resolve_profile(
    db: AsyncSession, source_kind: str, source_id: UUID, user: User
) -> ApplicationProfile:
    source = await _load_source(db, source_kind, source_id, user)
    if (
        isinstance(source, PublicUnderwritingIntake)
        and source.client_id is None
        and user.role in (Role.SUPER_ADMIN, Role.LOAN_EXEC)
    ):
        # A file with no client gets one when the desk opens it: the record
        # already in the book when the email is known, a new one otherwise.
        from app.services import file_clients

        await file_clients.ensure_client(db, source)
    column = getattr(ApplicationProfile, f"{source_kind}_id")
    profile = (
        await db.execute(select(ApplicationProfile).where(column == source_id))
    ).scalar_one_or_none()

    if profile is None and isinstance(source, Loan):
        if source.source_deal_id:
            profile = (
                await db.execute(
                    select(ApplicationProfile).where(
                        ApplicationProfile.deal_id == source.source_deal_id
                    )
                )
            ).scalar_one_or_none()
        if profile is None and source.source_intake_id:
            profile = (
                await db.execute(
                    select(ApplicationProfile).where(
                        ApplicationProfile.intake_id == source.source_intake_id
                    )
                )
            ).scalar_one_or_none()
        if profile is not None and profile.loan_id is None:
            profile.loan_id = source.id
    elif profile is None and isinstance(source, PublicUnderwritingIntake):
        dealer = (
            await db.execute(
                select(DealerBusiness).where(DealerBusiness.handoff_intake_id == source.id)
            )
        ).scalar_one_or_none()
        if dealer:
            profile = (
                await db.execute(
                    select(ApplicationProfile).where(ApplicationProfile.dealer_id == dealer.id)
                )
            ).scalar_one_or_none()
            if profile and profile.intake_id is None:
                profile.intake_id = source.id
    elif profile is None and isinstance(source, DealerBusiness) and source.handoff_intake_id:
        profile = (
            await db.execute(
                select(ApplicationProfile).where(
                    ApplicationProfile.intake_id == source.handoff_intake_id
                )
            )
        ).scalar_one_or_none()
        if profile and profile.dealer_id is None:
            profile.dealer_id = source.id

    if profile is None:
        profile = ApplicationProfile()
        if isinstance(source, Deal):
            profile.deal_id = source.id
            profile.client_id = source.client_id
            profile.vertical = "real_estate"
            profile.funding_category = _canonical_funding_category(source.deal_type)
        elif isinstance(source, Loan):
            profile.loan_id = source.id
            profile.client_id = source.client_id
            profile.vertical = "mca" if "mca" in str(source.type).lower() else "real_estate"
            profile.funding_category = _canonical_funding_category(str(source.type))
            profile.entity_type = str(source.entity_type) if source.entity_type else None
        elif isinstance(source, PublicUnderwritingIntake):
            profile.intake_id = source.id
            profile.client_id = source.client_id
            profile.primary_bucket_id = source.bucket_id
            profile.vertical = _vertical_for_intake(source)
            profile.funding_category = _canonical_funding_category(
                (source.intake_state or {}).get("funding_intent") or source.loan_purpose
            )
        else:
            from app.dealer_os.services.handoff import find_existing_handoff

            profile.dealer_id = source.id
            profile.intake_id = await find_existing_handoff(db, source)
            profile.primary_bucket_id = source.bucket_id
            profile.vertical = application_vertical_for(
                getattr(source, "lead_type", None)
            )
            profile.funding_category = _canonical_funding_category(
                getattr(source, "funding_intent", None) or source.funding_purpose
            )
            profile.entity_type = source.entity_type
            profile.industry = source.industry
            profile.naics_code = source.naics_code
            profile.naics_label = source.naics_label
        db.add(profile)
        await db.flush()

        from app.services.fee_pricing_policy import seed_default_origination
        seed_default_origination(profile)

    await ensure_evidence_bucket(db, profile, user, source=source)

    await _seed_primary_owner(db, profile)
    await ensure_supporting_document_group(db, profile)
    if profile.dealer_id is not None:
        dealer = (
            source
            if isinstance(source, DealerBusiness)
            else await db.get(DealerBusiness, profile.dealer_id)
        )
        if dealer is not None:
            await plaid_policy.copy_latest_policy_on_handoff(dealer, profile)
    await db.flush()
    return profile


async def ensure_evidence_bucket(db: AsyncSession, profile: ApplicationProfile, user: User, *, source=None) -> None:
    if profile.primary_bucket_id is not None:
        return
    if source is None:
        if profile.dealer_id:
            source = await db.get(DealerBusiness, profile.dealer_id)
        elif profile.intake_id:
            source = await db.get(PublicUnderwritingIntake, profile.intake_id)
    if isinstance(source, (DealerBusiness, PublicUnderwritingIntake)) and source.bucket_id:
        profile.primary_bucket_id = source.bucket_id
        return
    if isinstance(source, DealerBusiness):
        label = source.legal_name or source.name
    elif isinstance(source, PublicUnderwritingIntake):
        label = source.business_name or source.full_name
    else:
        client = await db.get(Client, profile.client_id) if profile.client_id else None
        label = client.name if client else "Application"
    bucket = Bucket(name=f"{label} evidence", bucket_type="application_profile", client_name=label,
                    name_sync_mode="linked", purpose="Application evidence and verification",
                    status="collecting_documents", created_by_id=user.id)
    db.add(bucket)
    await db.flush()
    profile.primary_bucket_id = bucket.id
    if isinstance(source, DealerBusiness):
        source.bucket_id = bucket.id


def owner_read(owner: ApplicationOwner | DealerOwner, *, include_credit_risk: bool = True, collection: dict | None = None) -> FileOwnerRead:
    from app.services.credit_links import tier_for
    from app.services.credit_requirement_sync import owner_review_fingerprint

    summary = getattr(owner, "credit_summary", None)
    summary = summary if isinstance(summary, dict) else {}
    attention = summary.get("attention")
    if owner.credit_score is None and str(attention or "").startswith("The bureau returned no score;"):
        attention = "The report is linked, but its score has not been imported. Import the existing report; do not request a new pull."
    current_score = collection.get("score") if collection else None
    if collection:
        attention = None if collection.get("status") == "collected" else collection.get("reason")
    first, last = person_names.displayed_owner_names(owner)
    return FileOwnerRead(
        id=owner.id,
        full_name=f"{first} {last}" if first and last else "",
        first_name=first,
        last_name=last,
        email=owner.email,
        phone=owner.phone,
        ownership_pct=float(owner.ownership_pct) if owner.ownership_pct is not None else None,
        is_primary=bool(owner.is_primary),
        is_guarantor=bool(owner.is_guarantor),
        dob=owner.dob,
        street=owner.street,
        city=owner.city,
        state=owner.state,
        zip=owner.zip,
        invite_sent_at=owner.invite_sent_at,
        invite_opened_at=owner.invite_opened_at,
        has_invite=owner.has_invite,
        credit_score=current_score,
        credit_tier=tier_for(current_score),
        credit_pulled_at=collection.get("pulled_at") if collection else None,
        credit_required=owner.credit_required,
        credit_complete=bool(collection and collection.get("status") == "collected"),
        credit_collection_status=collection.get("status") if collection else "unverified",
        credit_collection_reason=collection.get("reason") if collection else "The current linked report has not been checked",
        credit_contact_complete=owner.credit_contact_complete,
        credit_pull_id=getattr(owner, "credit_pull_id", None),
        credit_fico_source=collection.get("fico_source") if collection else None,
        credit_score_verified=bool(collection and collection.get("score_verified")),
        credit_report_available=bool(collection and collection.get("report_available")),
        credit_report_import_status=collection.get("report_import_status") if collection else None,
        credit_risk=summary.get("credit_risk") if include_credit_risk else None,
        credit_link_how=summary.get("linked_how"),
        credit_attention=attention,
        credit_expires_at=collection.get("expires_at") if collection else None,
        backfill_needs_review=getattr(owner, "backfill_needs_review", False),
        review_fingerprint=owner_review_fingerprint(owner),
        source="dealer" if isinstance(owner, DealerOwner) else "application",
    )


async def owner_rows(db: AsyncSession, profile: ApplicationProfile) -> list[ApplicationOwner | DealerOwner]:
    model = DealerOwner if profile.dealer_id else ApplicationOwner
    predicate = (
        DealerOwner.dealer_id == profile.dealer_id
        if profile.dealer_id
        else ApplicationOwner.profile_id == profile.id
    )
    active_predicate = (
        () if profile.dealer_id else (ApplicationOwner.archived_at.is_(None),)
    )
    return list(
        (
            await db.execute(
                select(model)
                .where(predicate, *active_predicate)
                .order_by(model.created_at.asc(), model.id.asc())
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    )


async def owner_reads_current(db: AsyncSession, profile: ApplicationProfile, *, owners=None, include_credit_risk: bool = True) -> list[FileOwnerRead]:
    from app.services.credit_requirement_sync import current_owner_collections

    owners = owners if owners is not None else await owner_rows(db, profile)
    collections = await current_owner_collections(db, owners)
    return [owner_read(owner, include_credit_risk=include_credit_risk, collection=collections.get(str(owner.id))) for owner in owners]


async def owner_read_current(db: AsyncSession, profile: ApplicationProfile, owner: ApplicationOwner | DealerOwner, *, include_credit_risk: bool = True) -> FileOwnerRead:
    rows = await owner_reads_current(db, profile, include_credit_risk=include_credit_risk)
    current = next((row for row in rows if row.id == owner.id), None)
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Owner not found")
    return current


REQUIRED_STATEMENT_MONTHS = 6


def banking_is_complete(*, connected: bool, months: set[str] | frozenset[str], override: bool) -> bool:
    """The owner's rule for business banking: an active bank connection, or six
    accepted statement months from any source (uploads, statement PDFs Plaid
    pulled), or the desk's explicit override. Either road completes it."""
    return connected or len(months) >= REQUIRED_STATEMENT_MONTHS or override


async def plaid_statement_months(db: AsyncSession, profile: ApplicationProfile) -> set[str]:
    """The statement months Plaid put on this file, whatever the state of the
    connection they came through: the pulled PDFs by their period, and the
    asset report by the months its analysis lists. Only this environment's
    connections count — a sandbox pull never completes a production file."""
    if not profile.primary_bucket_id:
        return set()
    from app.services.document_version_selection import current_document_file_clause
    months: set[str] = set()
    rows = (
        await db.execute(
            select(BucketFile.statement_period)
            .join(ApplicationPlaidItem, ApplicationPlaidItem.id == BucketFile.application_plaid_item_id)
            .where(
                BucketFile.bucket_id == profile.primary_bucket_id,
                BucketFile.statement_period.is_not(None),
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
                current_document_file_clause(BucketFile.id),
                ApplicationPlaidItem.environment == plaid_client.environment(),
            )
        )
    ).scalars().all()
    months.update(str(value) for value in rows if re.fullmatch(r"\d{4}-\d{2}", str(value or "")))
    reports = (
        await db.execute(
            select(BucketFileAnalysis.analysis)
            .join(BucketFile, BucketFile.id == BucketFileAnalysis.bucket_file_id)
            .join(PlaidAssetReport, PlaidAssetReport.bucket_file_id == BucketFile.id)
            .where(
                BucketFile.bucket_id == profile.primary_bucket_id,
                BucketFile.source_kind == "plaid",
                PlaidAssetReport.environment == plaid_client.environment(),
                PlaidAssetReport.ingested_at.is_not(None),
                BucketFile.application_plaid_item_id.is_(None),
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
                BucketFileAnalysis.status == "completed",
                BucketFileAnalysis.content_hash == BucketFile.content_hash,
                BucketFileAnalysis.provider == "plaid",
                current_document_file_clause(BucketFile.id),
            )
        )
    ).scalars().all()
    for payload in reports:
        months.update(statement_months_from_analysis(payload if isinstance(payload, dict) else None))
    return months


async def verification_state(
    db: AsyncSession, profile: ApplicationProfile
) -> FileOwnerRequirementState:
    owners = await owner_rows(db, profile)
    from app.services.credit_requirement_sync import current_owner_collections

    credit_collections = await current_owner_collections(db, owners)
    total = round(sum(float(owner.ownership_pct or 0) for owner in owners), 2)
    allocated = bool(owners) and abs(total - 100.0) < 0.005
    invalid_names = any(not person_names.owner_has_person_name(owner) for owner in owners)
    ownership_complete = allocated and not invalid_names
    required = [owner for owner in owners if owner.credit_required]
    missing_contact = [owner for owner in required if not owner.credit_contact_complete]
    pending = [owner for owner in required if credit_collections.get(str(owner.id), {}).get("status") != "collected"]
    banks = await bank_rows(db, profile)
    active_banks = [bank for bank in banks if bank.status == "active"
                    and bank.update_mode_reason != plaid_policy.NO_BANK_ACCOUNTS]
    months = sorted({month for bank in banks for month in bank.statement_months})
    manual_evidence = await manual_statement_evidence(db, profile)
    manual_months = manual_evidence.months
    # Every statement month on the file from any source: a live connection's,
    # an accepted upload's, and a PDF Plaid pulled even if that connection has
    # since gone. The owner's rule: "plaid or pdf upload of 6 months" completes.
    evidence_months = set(months) | set(manual_months) | await plaid_statement_months(db, profile)
    ownership_blockers: list[str] = []
    if not owners:
        ownership_blockers.append("Add at least one owner")
    if not allocated:
        ownership_blockers.append(f"Ownership must total 100.00% (currently {total:.2f}%)")
    if invalid_names:
        ownership_blockers.append("Enter each owner's actual first and last name before continuing")
    if any(getattr(owner, "backfill_needs_review", False) for owner in owners):
        ownership_blockers.append("Confirm imported owner details and ownership percentages")
    if missing_contact:
        ownership_blockers.append("Every 20%+ owner needs a personal email and valid phone")
    ready_step_2 = not ownership_blockers
    credit_blockers: list[str] = []
    if pending:
        credit_blockers.append(f"{len(pending)} required owner credit report(s) not yet collected or needing review")
    banking_blockers: list[str] = []
    banking_complete = banking_is_complete(
        connected=bool(active_banks),
        months=evidence_months,
        override=bool(profile.bank_verification_override_at and manual_evidence.file_count),
    )
    if not banking_complete:
        if evidence_months:
            banking_blockers.append(
                f"{len(evidence_months)} of 6 statement months accepted; add the missing periods"
            )
        elif manual_evidence.pending_analysis_count:
            banking_blockers.append("Uploaded bank statements are still being analyzed")
        elif manual_evidence.file_count:
            banking_blockers.append("Uploaded statement evidence needs attention")
        else:
            banking_blockers.append("Connect an LLC business bank or upload statement evidence")
    evidence = await evidence_state(db, profile)
    blockers = ownership_blockers + credit_blockers + banking_blockers + evidence.blockers
    return FileOwnerRequirementState(
        ownership_total=total,
        ownership_complete=ownership_complete,
        owner_contact_complete=not missing_contact,
        owner_count=len(owners),
        required_credit_owner_count=len(required),
        completed_credit_owner_count=len(required) - len(pending),
        pending_credit_owner_ids=[owner.id for owner in pending],
        missing_credit_contact_owner_ids=[owner.id for owner in missing_contact],
        bank_linked=bool(active_banks),
        bank_connection_count=len(active_banks),
        bank_statement_months=len(evidence_months),
        credit_returned=not pending,
        # An existing report remains collected while a named import awaits review.
        owner_credit_complete=ownership_complete and not missing_contact and not pending,
        business_banking_complete=banking_complete,
        evidence_complete=evidence.review_file_count > 0 and not evidence.blockers,
        ready_for_step_2=ready_step_2,
        unlocked=ready_step_2
        and banking_complete
        and not pending
        and evidence.review_file_count > 0,
        ownership_blockers=ownership_blockers,
        credit_blockers=credit_blockers,
        banking_blockers=banking_blockers,
        blockers=blockers,
    )


async def _profile_evidence_file_ids(
    db: AsyncSession, profile: ApplicationProfile
) -> set[UUID]:
    from app.services.document_version_selection import latest_document_file_clause

    file_ids: set[UUID] = set()
    if profile.primary_bucket_id:
        primary_files = list(
            (
                await db.execute(
                    select(BucketFile).where(
                        BucketFile.bucket_id == profile.primary_bucket_id,
                        BucketFile.status == "uploaded",
                        BucketFile.deleted_at.is_(None),
                        latest_document_file_clause(BucketFile.id),
                    )
                )
            ).scalars().all()
        )
        file_ids.update(
            file.id
            for file in primary_files
            if not provenance.is_internal_package_output(file)
        )
    if profile.intake_id:
        linked_files = list(
            (
                await db.execute(
                    select(BucketFile)
                    .join(BucketIntakeLinkFile, BucketIntakeLinkFile.bucket_file_id == BucketFile.id)
                    .join(BucketIntakeLink, BucketIntakeLink.id == BucketIntakeLinkFile.link_id)
                    .where(
                        BucketIntakeLink.intake_id == profile.intake_id,
                        BucketIntakeLink.unlinked_at.is_(None),
                        BucketIntakeLinkFile.removed_at.is_(None),
                        latest_document_file_clause(BucketFile.id),
                        BucketFile.status == "uploaded",
                        BucketFile.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        )
        file_ids.update(
            file.id
            for file in linked_files
            if not provenance.is_internal_package_output(file)
        )
    return file_ids


async def manual_statement_evidence(
    db: AsyncSession, profile: ApplicationProfile
) -> ManualStatementEvidence:
    # Materialize the shared checklist and its immutable AI decisions first so
    # Step 4 consumes the same evidence truth as Step 2.
    from app.services import application_programs

    readiness = await application_programs.get_program_readiness(db, profile)
    bank_requirement = next(
        (
            requirement
            for requirement in readiness.requirements
            if requirement.requirement_key == "business_bank_statements_6_months"
        ),
        None,
    )
    linked_reads = {
        item.file_id: item for item in (bank_requirement.evidence_files if bank_requirement else [])
    }
    file_ids = await _profile_evidence_file_ids(db, profile)
    if not file_ids:
        return ManualStatementEvidence(
            months=[],
            file_count=0,
            accepted_file_count=0,
            pending_analysis_count=0,
            needs_more_file_count=0,
            rejected_file_count=0,
            failed_analysis_count=0,
        )
    rows = list(
        (
            await db.execute(
                select(BucketFile, BucketRequestedDocument, BucketFileAnalysis)
                .outerjoin(
                    BucketRequestedDocument,
                    BucketRequestedDocument.id == BucketFile.requested_document_id,
                )
                .outerjoin(
                    BucketFileAnalysis,
                    BucketFileAnalysis.bucket_file_id == BucketFile.id,
                )
                .where(
                    BucketFile.id.in_(file_ids),
                    BucketFile.application_plaid_item_id.is_(None),
                    # The Plaid asset report is bank data, not an upload; it is
                    # counted through the connection, and labelling it
                    # "Uploaded statements" here was the audit's mislabel.
                    or_(BucketFile.source_kind.is_(None), BucketFile.source_kind != "plaid"),
                )
                .order_by(
                    BucketFile.id,
                    BucketFileAnalysis.analysis_version.desc().nullslast(),
                    BucketFileAnalysis.created_at.desc(),
                    BucketFileAnalysis.id.desc(),
                )
            )
        ).all()
    )
    latest: dict[
        UUID, tuple[BucketFile, BucketRequestedDocument | None, BucketFileAnalysis | None]
    ] = {}
    for file, requested, analysis in rows:
        if file.id in latest and latest[file.id][2] is not None:
            continue
        if (
            analysis is not None
            and getattr(file, "content_hash", None)
            and getattr(analysis, "content_hash", None) != file.content_hash
        ):
            # Direct object replacement can retain historical analyses on the
            # same BucketFile row.  Keep the file visible, but never project a
            # stale lock/reason/detail while its current bytes are unanalysed.
            latest.setdefault(file.id, (file, requested, None))
            continue
        latest[file.id] = (file, requested, analysis)
    months: set[str] = set()
    statement_file_ids: set[UUID] = set()
    display_file_ids: set[UUID] = set()
    pending_analysis_ids: set[UUID] = set()
    accepted_file_ids: set[UUID] = set()
    needs_more_file_ids: set[UUID] = set()
    rejected_file_ids: set[UUID] = set()
    failed_analysis_ids: set[UUID] = set()
    bank_links: list[ApplicationRequirementEvidence] = []
    requirement_state = (
        await db.execute(
            select(ApplicationRequirementState).where(
                ApplicationRequirementState.profile_id == profile.id,
                ApplicationRequirementState.requirement_key == "business_bank_statements_6_months",
            )
        )
    ).scalar_one_or_none()
    if requirement_state is not None:
        bank_links = list(
            (
                await db.execute(
                    select(ApplicationRequirementEvidence).where(
                        ApplicationRequirementEvidence.requirement_state_id == requirement_state.id,
                        ApplicationRequirementEvidence.removed_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for link in bank_links:
            decision = linked_reads.get(link.file_id)
            if link.file_id in latest:
                display_file_ids.add(link.file_id)
            if decision is not None and decision.ai_decision == "accepted":
                accepted_file_ids.add(link.file_id)
                if link.file_id in latest:
                    statement_file_ids.add(link.file_id)
            elif decision is not None and decision.ai_decision == "needs_more":
                needs_more_file_ids.add(link.file_id)
            elif decision is not None and decision.ai_decision == "rejected":
                rejected_file_ids.add(link.file_id)
            elif decision is not None and decision.ai_decision == "failed":
                failed_analysis_ids.add(link.file_id)
            elif decision is None or decision.ai_decision == "processing":
                pending_analysis_ids.add(link.file_id)
    for file, requested, analysis in latest.values():
        requested_is_bank = bool(
            requested
            and "bank_statement"
            in classifications_for_requested_doc(requested.name, requested.category)
        )
        classification = effective_file_classification(file.file_name, analysis)
        if classification != "bank_statement" and not requested_is_bank:
            if analysis is None or analysis.status in {"pending", "running", "failed", "skipped"}:
                # Keep unclassified uploads visible for manual assignment without
                # claiming they prove a bank statement based on their names.
                display_file_ids.add(file.id)
                if analysis is not None and analysis.status == "failed":
                    failed_analysis_ids.add(file.id)
                elif analysis is None or analysis.status in {"pending", "running"}:
                    pending_analysis_ids.add(file.id)
            continue
        statement_file_ids.add(file.id)
        display_file_ids.add(file.id)
        if analysis is not None and analysis.status == "failed":
            failed_analysis_ids.add(file.id)
        elif (
            file.id not in accepted_file_ids
            and file.id not in needs_more_file_ids
            and file.id not in rejected_file_ids
            and file.id not in failed_analysis_ids
            and (analysis is None or analysis.status in {"pending", "running"})
        ):
            pending_analysis_ids.add(file.id)
        if file.id not in accepted_file_ids:
            continue
        if file.statement_period:
            months.add(str(file.statement_period))
        months.update(statement_months_from_analysis(analysis.analysis if analysis else None))
    evidence_processing_count = sum(
        analysis is not None and analysis.status in {"pending", "queued", "processing", "running"}
        for _file, _requested, analysis in latest.values()
    )
    links_by_file = {link.file_id: link for link in bank_links}
    request_states = await locked_file_requests.request_states_for_files(
        db,
        profile=profile,
        file_ids=display_file_ids,
        file_fingerprints={
            file_id: (
                getattr(latest[file_id][0], "content_hash", None)
                or (
                    getattr(latest[file_id][2], "content_hash", None)
                    if latest[file_id][2] is not None
                    else None
                )
            )
            for file_id in display_file_ids
            if file_id in latest
        },
    )
    statement_files: list[ApplicationBankEvidenceFileRead] = []
    for file_id in sorted(
        display_file_ids,
        key=lambda value: (
            latest[value][0].created_at if value in latest else datetime.min.replace(tzinfo=UTC)
        ),
        reverse=True,
    ):
        record = latest.get(file_id)
        if record is None:
            continue
        file, _requested, analysis = record
        linked = linked_reads.get(file_id)
        link = links_by_file.get(file_id)
        direct_months = set()
        if file.statement_period:
            direct_months.add(str(file.statement_period))
        direct_months.update(
            statement_months_from_analysis(analysis.analysis if analysis else None)
        )
        is_linked = linked is not None or link is not None
        analysis_status = analysis.status if analysis else None
        statement_files.append(
            ApplicationBankEvidenceFileRead(
                file_id=file.id,
                file_name=file.file_name,
                bucket_id=file.bucket_id,
                content_type=file.content_type,
                size_bytes=file.size_bytes,
                created_at=file.created_at,
                preview_url=evidence_preview_endpoint(profile.id, file.id),
                linked_to_requirement=is_linked,
                source=linked.source if linked else link.source if link else None,
                verified=linked.verified if linked else bool(link and link.verified_at),
                verified_at=linked.verified_at if linked else link.verified_at if link else None,
                ai_decision=linked.ai_decision if linked else None,
                ai_reason_code=linked.ai_reason_code if linked else None,
                ai_explanation=linked.ai_explanation if linked else None,
                ai_confidence=linked.ai_confidence
                if linked
                else analysis.confidence
                if analysis
                else None,
                decision_actor=linked.decision_actor if linked else None,
                analysis_id=linked.analysis_id if linked else analysis.id if analysis else None,
                coverage_contribution=(
                    linked.coverage_contribution
                    if linked
                    else {"months": sorted(direct_months)}
                    if direct_months
                    else {}
                ),
                analysis_status=analysis_status,
                usability_status=analysis_usability(analysis),
                document_type_candidates=getattr(analysis, "document_type_candidates", None) or [],
                evidence_claims=getattr(analysis, "evidence_claims", None) or [],
                analysis_classification=(effective_file_classification(file.file_name, analysis)),
                analysis_confidence=analysis.confidence if analysis else None,
                analysis_summary=analysis.summary if analysis else None,
                analysis_reason_code=analysis.skip_reason if analysis else None,
                analysis_detail=(analysis.skip_detail or analysis.error) if analysis else None,
                is_password_protected=locked_file_requests.is_password_protected_file(
                    file, analysis
                ),
                unlocked_copy_request=_unlocked_copy_request_read(
                    locked_file_requests.current_request_state(
                        file, analysis, request_states.get(file.id)
                    )
                ),
            )
        )
    return ManualStatementEvidence(
        months=sorted(months),
        file_count=len(statement_file_ids),
        accepted_file_count=len(accepted_file_ids & statement_file_ids),
        pending_analysis_count=len(pending_analysis_ids & statement_file_ids),
        needs_more_file_count=len(needs_more_file_ids & statement_file_ids),
        rejected_file_count=len(rejected_file_ids & statement_file_ids),
        failed_analysis_count=len(failed_analysis_ids & statement_file_ids),
        evidence_processing_count=evidence_processing_count,
        files=tuple(statement_files),
    )


async def manual_statement_months(db: AsyncSession, profile: ApplicationProfile) -> list[str]:
    return (await manual_statement_evidence(db, profile)).months


async def draft_analysis_status(
    db: AsyncSession, profile: ApplicationProfile
) -> ApplicationDraftAnalysisStatus:
    if profile.primary_bucket_id is None:
        return ApplicationDraftAnalysisStatus(profile_id=profile.id, can_finalize=True)
    from app.services.bucket_ai import CURRENT_FILE_ANALYSIS_VERSION
    from app.services.document_version_selection import latest_document_file_clause

    file_rows = list(
        (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.bucket_id == profile.primary_bucket_id,
                    BucketFile.status == "uploaded",
                    BucketFile.deleted_at.is_(None),
                    latest_document_file_clause(BucketFile.id),
                )
            )
        ).scalars().all()
    )
    file_ids = [
        file if isinstance(file, UUID) else file.id
        for file in file_rows
        if isinstance(file, UUID)
        or not provenance.is_internal_package_output(file)
    ]
    analysis_rows = list(
        (
            await db.execute(
                select(BucketFileAnalysis.bucket_file_id, BucketFileAnalysis.status)
                .join(BucketFile, BucketFile.id == BucketFileAnalysis.bucket_file_id)
                .where(
                    BucketFileAnalysis.bucket_file_id.in_(file_ids) if file_ids else False,
                    BucketFileAnalysis.analysis_version == CURRENT_FILE_ANALYSIS_VERSION,
                    BucketFileAnalysis.content_hash == BucketFile.content_hash,
                )
            )
        ).all()
    )
    latest_status = {file_id: str(status_value) for file_id, status_value in analysis_rows}
    analyzed = sum(value in {"completed", "skipped"} for value in latest_status.values())
    failed = sum(value == "failed" for value in latest_status.values())
    processing = max(0, len(file_ids) - analyzed - failed)
    fact_rows = list(
        (
            await db.execute(
                select(
                    ApplicationExtractedFact.field_key,
                    ApplicationExtractedFact.status,
                    ApplicationExtractedFact.normalized_value,
                    ApplicationExtractedFact.value,
                )
                .where(ApplicationExtractedFact.profile_id == profile.id)
            )
        ).all()
    )
    fact_objects = [
        SimpleNamespace(
            field_key=str(field_key),
            status=str(status_value),
            normalized_value=normalized_value,
            value=value,
        )
        for field_key, status_value, normalized_value, value in fact_rows
    ]
    suggested = len(pending_review_group_keys(fact_objects))
    reviewed = sum(
        status_value in {"accepted", "rejected", "superseded"}
        for _, status_value, _, _ in fact_rows
    )
    return ApplicationDraftAnalysisStatus(
        profile_id=profile.id,
        uploaded_file_count=len(file_ids),
        analyzed_file_count=analyzed,
        processing_file_count=processing,
        failed_file_count=failed,
        suggested_fact_count=suggested,
        reviewed_fact_count=reviewed,
        can_finalize=processing == 0 and failed == 0 and suggested == 0,
    )


def _statement_months_from_analysis(analysis: dict | None) -> set[str]:
    """Return every explicit statement month without inferring missing periods."""
    return statement_months_from_analysis(analysis)


def _metric_number(data: dict, *keys: str) -> float | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            return float(str(value).replace("$", "").replace(",", "").replace("x", "").strip())
        except (TypeError, ValueError):
            continue
    return None


async def intelligence_state(db: AsyncSession, profile: ApplicationProfile) -> ApplicationIntelligenceRead:
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    snapshot = dict(intake.result_snapshot or {}) if intake else {}
    key_metrics = snapshot.get("key_metrics") if isinstance(snapshot.get("key_metrics"), dict) else {}
    from app.services.use_of_funds import source_funding_data
    requested_amount, requested_source, _purpose, _dealer = await source_funding_data(db, profile, intake=intake)
    requested = float(requested_amount) if requested_amount is not None else None
    ebitda = _metric_number(key_metrics, "bankable_ebitda", "annual_ebitda", "tax_net_income")
    annual_debt = _metric_number(key_metrics, "annual_debt_service")
    if annual_debt is None:
        monthly_debt = _metric_number(key_metrics, "monthly_debt_service", "debt_service_monthly")
        annual_debt = monthly_debt * 12 if monthly_debt is not None else None
    from app.services import financial_version_selection
    accepted_debt = await financial_version_selection.accepted_debt_schedule_snapshot(db, profile.id)
    if accepted_debt is not None:
        annual_debt = float(financial_version_selection.debt_schedule_monthly(accepted_debt.body)) * 12
    deterministic_dscr = calculate_dscr(ebitda, annual_debt)
    dscr = deterministic_dscr if deterministic_dscr is not None or accepted_debt is not None else _metric_number(key_metrics, "estimated_dscr", "dscr")
    calculation_review = None
    validated_annual = None
    current_cockpit = None
    if hasattr(db, "execute"):
        try:
            from app.services import financial_cockpit
            from app.services.financial_metric_reporting import metric_brief

            current_cockpit = await financial_cockpit.load_cockpit(db, profile)
            calculation_review = metric_brief(current_cockpit)
            validated_annual = (calculation_review or {}).get("validated_annual")
        except Exception:  # noqa: BLE001 - a diagnostic view never rewrites or blocks cached evidence
            logging.getLogger(__name__).exception("Current financial calculation review unavailable profile=%s", profile.id)
            ebitda = dscr = None
    primary = (calculation_review or {}).get("primary_dscr")
    if calculation_review is not None:
        # A current unavailable figure must not resurrect cached AI earnings
        # from a personal return or a superseded debt basis.
        ebitda = validated_annual["ebitda_annual"] if validated_annual and validated_annual.get("currency") == "USD" else None
        dscr = (primary or {}).get("value")
        annual_debt = ((current_cockpit or {}).get("debt") or {}).get("service", {}).get("annual")
    has_assets = bool(intake and intake.asset_rows)
    is_real_estate = profile.vertical == "real_estate" or has_assets
    revenue = _metric_number(key_metrics, "annualized_revenue", "annual_revenue", "gross_revenue")
    current_revenue = (((current_cockpit or {}).get("ebitda") or {}).get("potential") or {}).get("baseline") or {}
    if calculation_review is not None:
        revenue = current_revenue.get("revenue") if current_revenue.get("currency") == "USD" else None
    noi_block = (current_cockpit or {}).get("noi") or {}
    noi = noi_block.get("headline") or {}
    noi_value = noi.get("annualized_value")
    noi_needs_review = bool(noi_block.get("review_needed")) or noi_value is None
    ltv = _metric_number(key_metrics, "ltv", "estimated_ltv") if is_real_estate else None
    metrics = [
        IntelligenceMetric(key="requested", label="Requested", value=requested, unit="USD", status="ready" if requested is not None else "needs_evidence", source=requested_source, action=None if requested is not None else "edit_profile"),
        IntelligenceMetric(key="revenue", label="Latest business revenue · annual basis", value=revenue, unit="USD", status="ready" if revenue is not None else "needs_evidence", source="latest_business_period" if calculation_review is not None else "latest_review", period=current_revenue.get("period"), action=None if revenue is not None else "request_business_financials"),
        IntelligenceMetric(key="noi", label=noi.get("label") or "Annual business operating income (NOI)", applicable=not is_real_estate, value=noi_value if not is_real_estate else None, unit=noi.get("currency"), status="not_applicable" if is_real_estate else "needs_evidence" if noi_needs_review else "ready", period=noi.get("period"), source=(noi.get("kind") or "current_business_noi") if noi and not is_real_estate else None, action="review_noi" if not is_real_estate and noi_needs_review else None, calculation_status=noi_block.get("status") if not is_real_estate else None, review_needed=noi_needs_review if not is_real_estate else False, status_reason=noi_block.get("status_reason") if not is_real_estate else None),
        IntelligenceMetric(key="dscr", label="DSCR", value=dscr, unit="x", status="not_applicable" if accepted_debt is not None and annual_debt == 0 else "ready" if dscr is not None else "needs_evidence", source="completed saved debt schedule" if accepted_debt is not None and annual_debt == 0 else "Cached AI earnings with completed saved debt schedule" if accepted_debt is not None else "Cached AI earnings / annual debt service" if deterministic_dscr is not None else "Cached AI review", action=None if dscr is not None or accepted_debt is not None and annual_debt == 0 else "request_bank_or_tax_evidence" if accepted_debt is not None else "request_debt_schedule", confidence=1.0 if deterministic_dscr is not None or accepted_debt is not None else 0.65 if dscr is not None else None),
        IntelligenceMetric(key="ltv", label="LTV", applicable=is_real_estate, value=ltv, unit="%", status=("ready" if ltv is not None else "needs_evidence") if is_real_estate else "not_applicable", source="collateral evidence" if is_real_estate else None, action="request_property_evidence" if is_real_estate and ltv is None else None),
    ]
    if calculation_review is not None:
        dscr_metric = next(item for item in metrics if item.key == "dscr")
        dscr_metric.source = f"Current financial cockpit: {primary.get('label')}" if primary else "Current financial cockpit: coverage unavailable from eligible business evidence"
        dscr_metric.period = primary.get("period") if primary else None
        dscr_metric.status = "not_applicable" if accepted_debt is not None and annual_debt == 0 else "ready" if dscr is not None else "needs_evidence"
        dscr_metric.confidence = (0.65 if primary.get("confidence") == "proxy" else 1.0) if primary else None
        metrics.append(IntelligenceMetric(key="ebitda", label="Annual EBITDA",
            value=validated_annual["ebitda_annual"] if validated_annual else None,
            unit=validated_annual["currency"] if validated_annual else None,
            status="ready" if validated_annual else "needs_evidence",
            period=validated_annual.get("period") if validated_annual else None,
            source=("Current accepted filed return: reviewed effective inputs" if validated_annual.get("basis") == "validated_filed_return_annual_ebitda"
                    else "Current validated annual P&L: reviewed effective inputs") if validated_annual else "Current calculation review contains period figures, estimates or incomplete evidence; strict annual EBITDA is unavailable"))
    return ApplicationIntelligenceRead(
        profile_id=profile.id,
        metrics=metrics,
        dscr_inputs={"bankable_ebitda": ebitda, "annual_debt_service": annual_debt, "target": 1.25, "floor": 1.1,
                     **({"basis": "current_cockpit", "cash_flow_value": (primary or {}).get("numerator"),
                         "cash_flow_label": (primary or {}).get("numerator_label"),
                         "primary_cockpit_dscr": primary} if calculation_review is not None else {})},
        metric_review=calculation_review,
        effective_calculation=validated_annual,
    )


async def bank_rows(
    db: AsyncSession, profile: ApplicationProfile
) -> list[ApplicationBankConnectionRead]:
    if profile.dealer_id:
        items = list(
            (
                await db.execute(
                    select(DealerPlaidItem).where(
                        DealerPlaidItem.dealer_id == profile.dealer_id,
                        DealerPlaidItem.status != "removed",
                        DealerPlaidItem.environment == plaid_client.environment(),
                    ).order_by(DealerPlaidItem.created_at.asc())
                )
            ).scalars().all()
        )
        docs = list(
            (
                await db.execute(
                    select(DealerDocument.plaid_item_id, DealerDocument.extracted).where(
                        DealerDocument.dealer_id == profile.dealer_id,
                        DealerDocument.plaid_item_id.is_not(None),
                    )
                )
            ).all()
        )
        coverage: dict[UUID, set[str]] = {}
        for item_id, extracted in docs:
            for month in (extracted or {}).get("months") or []:
                value = month.get("month") if isinstance(month, dict) else month
                if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}", value):
                    coverage.setdefault(item_id, set()).add(value)
        dealer = await db.get(DealerBusiness, profile.dealer_id)
        policy = plaid_policy.from_owner(dealer) if dealer else plaid_policy.PlaidProductPolicy(True, False)
        return [
            ApplicationBankConnectionRead(
                id=item.id,
                institution_name=item.institution_name,
                accounts_label=item.accounts_label,
                status=item.status,
                environment=item.environment,
                error=item.error,
                update_mode_reason=item.update_mode_reason,
                update_mode_account_selection=item.update_mode_account_selection,
                auto_refresh=item.auto_refresh,
                is_primary_operating=item.is_primary_operating,
                last_pulled_at=item.last_pulled_at,
                next_refresh_at=item.next_refresh_at,
                statement_months=sorted(coverage.get(item.id, set())),
                source="dealer",
                products=plaid_policy.item_products(item),
                consented_products=list(item.plaid_consented_products or []),
                billed_products=list(item.plaid_billed_products or []),
                unavailable_products=plaid_policy.unavailable_products(item),
                pending_products=plaid_policy.pending_products(item, policy),
                authorization_state=plaid_policy.authorization_state(item, policy),
                products_checked_at=item.plaid_products_checked_at,
            )
            for item in items
        ]
    items = list(
        (
            await db.execute(
                select(ApplicationPlaidItem).where(
                    ApplicationPlaidItem.profile_id == profile.id,
                    ApplicationPlaidItem.status != "removed",
                    ApplicationPlaidItem.environment == plaid_client.environment(),
                ).order_by(ApplicationPlaidItem.created_at.asc())
            )
        ).scalars().all()
    )
    coverage_rows = list(
        (
            await db.execute(
                select(BucketFile.application_plaid_item_id, BucketFile.statement_period).where(
                    BucketFile.application_plaid_item_id.in_([item.id for item in items]) if items else False,
                    BucketFile.deleted_at.is_(None),
                    BucketFile.status == "uploaded",
                )
            )
        ).all()
    )
    coverage: dict[UUID, set[str]] = {}
    for item_id, period in coverage_rows:
        if item_id and period:
            coverage.setdefault(item_id, set()).add(period)
    policy = plaid_policy.from_owner(profile)
    return [
        ApplicationBankConnectionRead(
            id=item.id,
            institution_name=item.institution_name,
            accounts_label=item.accounts_label,
            status=item.status,
            environment=item.environment,
            error=item.error,
            update_mode_reason=item.update_mode_reason,
            update_mode_account_selection=item.update_mode_account_selection,
            auto_refresh=item.auto_refresh,
            is_primary_operating=item.is_primary_operating,
            last_pulled_at=item.last_pulled_at,
            next_refresh_at=item.next_refresh_at,
            statement_months=sorted(coverage.get(item.id, set())),
            products=plaid_policy.item_products(item),
            consented_products=list(item.plaid_consented_products or []),
            billed_products=list(item.plaid_billed_products or []),
            unavailable_products=plaid_policy.unavailable_products(item),
            pending_products=plaid_policy.pending_products(item, policy),
            authorization_state=plaid_policy.authorization_state(item, policy),
            products_checked_at=item.plaid_products_checked_at,
        )
        for item in items
    ]


async def log_profile_action(
    db: AsyncSession,
    profile: ApplicationProfile,
    user: User | None,
    action: str,
    detail: str,
    *,
    target_type: str | None = None,
    target_id: UUID | None = None,
    metadata: dict | None = None,
) -> None:
    if action.startswith(("financial_plan.", "deal_budget.", "terms.", "collateral.", "financial_review.", "evidence.")):
        from app.capital_partners.services.refresh import after_saved_source

        await after_saved_source(db, profile.id, actor_id=getattr(user, "id", None), reason="saved_financial_input")
    if profile.dealer_id:
        from app.dealer_os.services.audit import log_action

        await log_action(
            db,
            profile.dealer_id,
            user,
            action[:48],
            (target_type or "profile")[:24],
            entity_id=target_id,
            after=metadata or {"detail": detail},
        )
    if profile.primary_bucket_id:
        db.add(
            BucketActivityLog(
                bucket_id=profile.primary_bucket_id,
                actor_user_id=user.id if user else None,
                actor_name=(user.name or user.email) if user else "system",
                actor_email=user.email if user else None,
                actor_role=str(user.role) if user else "system",
                action=action[:80],
                target_type=target_type,
                target_id=str(target_id) if target_id else None,
                detail=detail,
                created_at=now(),
            )
        )
        await db.flush()


async def evidence_state(
    db: AsyncSession, profile: ApplicationProfile
) -> ApplicationEvidenceRead:
    sources: list[EvidenceSourceRead] = []
    files: list[EvidenceFileRead] = []
    raw_files: dict[UUID, BucketFile] = {}
    from app.services.document_version_selection import filter_document_files
    primary_id = profile.primary_bucket_id
    if primary_id:
        bucket = await db.get(Bucket, primary_id)
        primary_files = list(
            (
                await db.execute(
                    select(BucketFile).where(
                        BucketFile.bucket_id == primary_id,
                        BucketFile.status == "uploaded",
                        BucketFile.deleted_at.is_(None),
                    ).order_by(BucketFile.created_at.desc())
                )
            ).scalars().all()
        )
        primary_files = [
            file
            for file in primary_files
            if not provenance.is_internal_package_output(file)
        ]
        source_id = f"bucket:{primary_id}"
        primary_active = await filter_document_files(db, primary_files, usable=False)
        raw_files.update((file.id, file) for file in primary_files)
        sources.append(
            EvidenceSourceRead(
                id=source_id,
                kind="bucket",
                relationship="primary",
                label=bucket.name if bucket else "Primary evidence bucket",
                bucket_id=primary_id,
                active_file_count=len(primary_active),
                selected_file_count=len(primary_files),
                accessible_file_count=len(primary_files),
            )
        )
        files.extend(
            EvidenceFileRead(
                id=file.id,
                source_id=source_id,
                bucket_id=file.bucket_id,
                file_name=file.file_name,
                content_type=file.content_type,
                size_bytes=file.size_bytes,
                created_at=file.created_at,
            )
            for file in primary_files
        )
    if profile.intake_id:
        links = list(
            (
                await db.execute(
                    select(BucketIntakeLink).where(
                        BucketIntakeLink.intake_id == profile.intake_id,
                        BucketIntakeLink.unlinked_at.is_(None),
                    ).order_by(BucketIntakeLink.created_at.asc())
                )
            ).scalars().all()
        )
        for link in links:
            bucket = await db.get(Bucket, link.bucket_id)
            rows = list(
                (
                    await db.execute(
                        select(BucketFile)
                        .join(BucketIntakeLinkFile, BucketIntakeLinkFile.bucket_file_id == BucketFile.id)
                        .where(
                            BucketIntakeLinkFile.link_id == link.id,
                            BucketIntakeLinkFile.removed_at.is_(None),
                            BucketFile.deleted_at.is_(None),
                            BucketFile.status == "uploaded",
                        )
                        .order_by(BucketFile.created_at.desc())
                    )
                ).scalars().all()
            )
            rows = [
                file
                for file in rows
                if not provenance.is_internal_package_output(file)
            ]
            active_rows = list(
                (
                    await db.execute(
                        select(BucketFile).where(
                            BucketFile.bucket_id == link.bucket_id,
                            BucketFile.deleted_at.is_(None),
                            BucketFile.status == "uploaded",
                        )
                    )
                ).scalars().all()
            )
            latest_active_rows = await filter_document_files(db, active_rows, usable=False)
            active_count = sum(
                not provenance.is_internal_package_output(file)
                for file in latest_active_rows
            )
            source_id = f"link:{link.id}"
            raw_files.update((file.id, file) for file in rows)
            sources.append(
                EvidenceSourceRead(
                    id=source_id,
                    kind="bucket_link",
                    relationship=link.relationship,
                    label=bucket.name if bucket else "Linked evidence bucket",
                    bucket_id=link.bucket_id,
                    active_file_count=active_count,
                    selected_file_count=len(rows),
                    accessible_file_count=len(rows),
                )
            )
            files.extend(
                EvidenceFileRead(
                    id=file.id,
                    source_id=source_id,
                    bucket_id=file.bucket_id,
                    file_name=file.file_name,
                    content_type=file.content_type,
                    size_bytes=file.size_bytes,
                    selected=True,
                    included_in_review=True,
                    created_at=file.created_at,
                )
                for file in rows
            )
    by_id = {file.id: file for file in files}
    latest_analyses: dict[UUID, BucketFileAnalysis] = {}
    if by_id:
        analyses = list(
            (
                await db.execute(
                    select(BucketFileAnalysis)
                    .where(BucketFileAnalysis.bucket_file_id.in_(by_id))
                    .order_by(
                        BucketFileAnalysis.bucket_file_id,
                        BucketFileAnalysis.analysis_version.desc(),
                        BucketFileAnalysis.created_at.desc(),
                        BucketFileAnalysis.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        for analysis in analyses:
            current_file = raw_files.get(analysis.bucket_file_id)
            if (
                current_file
                and current_file.content_hash
                and analysis.content_hash != current_file.content_hash
            ):
                continue
            latest_analyses.setdefault(analysis.bucket_file_id, analysis)
    request_states = await locked_file_requests.request_states_for_files(
        db,
        profile=profile,
        file_ids=set(by_id),
        file_fingerprints={
            file_id: getattr(raw_files[file_id], "content_hash", None)
            or (
                getattr(latest_analyses[file_id], "content_hash", None)
                if file_id in latest_analyses
                else None
            )
            for file_id in by_id
        },
    )
    from app.services import document_associations

    associations = await document_associations.load_context(db, profile, raw_files, latest_analyses)
    for file_id, item in by_id.items():
        item.identity_association = document_associations.display_record(associations.get(str(file_id)))
        analysis = latest_analyses.get(file_id)
        if analysis:
            item.analysis_status = analysis.status
            item.usability_status = analysis_usability(analysis)
            item.document_type_candidates = getattr(analysis, "document_type_candidates", None) or []
            item.evidence_claims = getattr(analysis, "evidence_claims", None) or []
            item.analysis_classification = analysis.classification
            item.analysis_confidence = analysis.confidence
            item.analysis_summary = analysis.summary
            item.analysis_reason_code = analysis.skip_reason
            item.analysis_detail = analysis.skip_detail or analysis.error
        item.is_password_protected = locked_file_requests.is_password_protected_file(
            raw_files[file_id], analysis
        )
        item.unlocked_copy_request = _unlocked_copy_request_read(
            locked_file_requests.current_request_state(
                raw_files[file_id], analysis, request_states.get(file_id)
            )
        )
    blockers = [] if by_id else ["Add or link evidence before running AI review"]
    return ApplicationEvidenceRead(
        profile_id=profile.id,
        sources=sources,
        files=list(by_id.values()),
        total_files=len(by_id),
        review_file_count=len(by_id),
        blockers=blockers,
    )


async def audit_events(
    db: AsyncSession, profile: ApplicationProfile, limit: int = 250, *, viewer: User | None = None
) -> list[UnifiedAuditEvent]:
    if viewer is None or viewer.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        # Legacy Activity is a client/loan relationship log, not a file log.
        # A shared client identity must never carry another originator's
        # history, arbitrary payloads, or desk notes into an external file.
        from app.services import file_events

        rows = await file_events.list_events(db, profile.id, tier=file_events.tier_for_role(getattr(viewer, "role", None)), limit=limit)
        return [UnifiedAuditEvent(id=f"file:{row.id}", occurred_at=row.created_at,
            action=row.kind, summary=row.title, actor_name=row.actor_label, source="file",
            metadata={"target_type": row.target_type, "target_id": row.target_id}) for row in rows]
    events: list[UnifiedAuditEvent] = []
    if profile.primary_bucket_id:
        rows = list(
            (
                await db.execute(
                    select(BucketActivityLog).where(
                        BucketActivityLog.bucket_id == profile.primary_bucket_id
                    ).order_by(BucketActivityLog.created_at.desc()).limit(limit)
                )
            ).scalars().all()
        )
        events.extend(
            UnifiedAuditEvent(
                id=f"bucket:{row.id}",
                occurred_at=row.created_at,
                action=row.action,
                summary=row.detail or row.action.replace("_", " "),
                actor_name=row.actor_name,
                actor_role=row.actor_role,
                source="evidence",
                metadata={"target_type": row.target_type, "target_id": row.target_id},
            )
            for row in rows
        )
    activity_filter = []
    if profile.loan_id:
        activity_filter.append(Activity.loan_id == profile.loan_id)
    if profile.client_id:
        activity_filter.append(Activity.client_id == profile.client_id)
    if activity_filter:
        rows = list(
            (
                await db.execute(
                    select(Activity).where(or_(*activity_filter)).order_by(Activity.occurred_at.desc()).limit(limit)
                )
            ).scalars().all()
        )
        events.extend(
            UnifiedAuditEvent(
                id=f"activity:{row.id}",
                occurred_at=row.occurred_at,
                action=row.kind,
                summary=row.summary,
                actor_role=row.actor_label,
                source="funding",
                metadata=row.payload or {},
            )
            for row in rows
        )
    if profile.dealer_id:
        rows = list(
            (
                await db.execute(
                    select(DealerAuditLog).where(
                        DealerAuditLog.dealer_id == profile.dealer_id
                    ).order_by(DealerAuditLog.created_at.desc()).limit(limit)
                )
            ).scalars().all()
        )
        events.extend(
            UnifiedAuditEvent(
                id=f"dealer:{row.id}",
                occurred_at=row.created_at,
                action=row.action,
                summary=row.action.replace(".", " "),
                actor_name=row.actor_name,
                source="dealer_os",
                metadata={"before": row.before, "after": row.after},
            )
            for row in rows
        )
    appointment_filters = []
    if profile.intake_id:
        appointment_filters.append(
            DealerRepAppointment.converted_intake_id == profile.intake_id
        )
    if profile.loan_id:
        appointment_filters.append(DealerRepAppointment.linked_loan_id == profile.loan_id)
    if appointment_filters:
        rows = list(
            (
                await db.execute(
                    select(DealerRepAppointmentActivity)
                    .join(
                        DealerRepAppointment,
                        DealerRepAppointment.id
                        == DealerRepAppointmentActivity.appointment_id,
                    )
                    .where(or_(*appointment_filters))
                    .order_by(DealerRepAppointmentActivity.created_at.desc())
                    .limit(limit)
                )
            ).scalars().all()
        )
        events.extend(
            UnifiedAuditEvent(
                id=f"appointment:{row.id}",
                occurred_at=row.created_at,
                action=f"calendar.{row.event_type}",
                summary=row.body or row.event_type.replace("_", " "),
                actor_name=row.actor_name,
                source="calendar",
                metadata={
                    "appointment_id": str(row.appointment_id),
                    "before": row.before,
                    "after": row.after,
                },
            )
            for row in rows
        )
    events.sort(key=lambda item: item.occurred_at, reverse=True)
    return events[:limit]
