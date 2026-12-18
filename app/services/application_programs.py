"""Program selection, shared evidence reconciliation, and readiness for AI Intake."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import LoanStage
from app.models.ai_playbook import AICollectionRequirement, AIPlaybookTemplate
from app.models.application_profile import (
    ApplicationExtractedFact,
    ApplicationProfile,
    ApplicationProgramRequirementOverride,
    ApplicationProgramSelection,
    ApplicationRequirementEvidence,
    ApplicationRequirementState,
    ApplicationTaxonomyEntry,
)
from app.models.bucket import (
    Bucket,
    BucketAIReview,
    BucketFile,
    BucketFileAnalysis,
    BucketRequestedDocument,
    BucketUploadLink,
)
from app.models.capital_readiness import ApplicationCapitalReadinessSnapshot
from app.models.client import Client
from app.models.client_ai_plan import ClientAIPlan
from app.models.funding_program import (
    ApplicationEvidencePolicySelection,
    ApplicationRequirementEvidenceDecision,
    FundingProgramScope,
)
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.working_capital_review import WorkingCapitalReview
from app.program_display import program_display_name
from app.schemas.application_profile import (
    ApplicationEvidenceOptionRead,
    ApplicationEvidenceSummary,
    ApplicationProgramReadiness,
    ApplicationProgramSelectionRead,
    ApplicationProgramsPatch,
    ApplicationRequirementEvidenceRead,
    ApplicationRequirementPatch,
    ApplicationRequirementRead,
    EvidenceDecisionOverride,
    EvidencePolicySelectionRead,
    MissingItemAutomationRead,
    ProgramFitCandidate,
    ProgramReadinessItem,
)
from app.services import application_profiles as profiles
from app.services import (
    equipment_financing,
    file_events,
    locked_file_requests,
    mca_funding_policy,
    mca_refinance_policy,
    provenance,
    requirement_library,
    requirement_lifecycle,
)
from app.services import funding_programs as program_catalog
from app.services import working_capital_program as quidity_catalog
from app.services.activity_log import log_activity
from app.services.bucket_evidence import (
    analysis_classifications,
    analysis_usability,
    classification_confidence,
    classifications_for_requested_doc,
    effective_file_classification,
    filename_evidence_classification,
    statement_months_from_analysis,
    statement_months_from_filename,
)
from app.services.extracted_facts import canonical_field_aliases
from app.services.main_street_programs import intent_kind, normalize_intent
from app.services.program_rules import (
    ProgramRuleError,
    evaluate_recommendation_preferences,
    evaluate_rules,
    validate_rules,
)
from app.services.use_of_funds import seed_refinance_budget, source_funding_data
from app.services.use_of_funds import summarize as summarize_use_of_funds

SATISFIED_STATES = {"verified", "waived", "not_applicable"}
AI_EVIDENCE_DECISION_ALGORITHM = "ai-evidence-v5-content-first-review"
OPEN_UNDERWRITING_STATES = {
    "submitted",
    "collecting_docs",
    "in_underwriting",
    "term_sheet_provided",
    "approved",
}
LEVEL_RANK = {"optional": 0, "recommended": 1, "required": 2}
# Automatic routing pins the best-ranked eligible published programs, at most
# this many. Requirements are the union across every pinned selection.
AUTO_SELECT_LIMIT = 3
EXPECTED_CLASSIFICATIONS: dict[str, set[str]] = {
    "business_bank_statements_6_months": {"bank_statement"},
    "business_tax_returns_2_years": {"tax_return"},
    "ytd_p_and_l_balance_sheet": {"current_p_and_l", "profit_and_loss", "balance_sheet"},
    "ytd_profit_and_loss": {"current_p_and_l", "profit_and_loss"},
    "business_debt_schedule": {"debt_schedule"},
    "owner_personal_financial_statement": {"personal_financial_statement"},
    "real_estate_schedule": {"real_estate_schedule"},
    "operating_expenses_and_earnings_plan": {"operating_plan"},
    "property_debt_evidence": {"collateral_debt_evidence", "payoff_or_mortgage_statement"},
    "entity_or_vesting": {"entity_or_vesting"},
    "signed_credit_authorization": {"identity", "credit_authorization"},
    "current_advance_terms": {"floorplan_mca_inventory", "loan_agreement"},
}
BUSINESS_ENTITY_REQUIREMENTS = {
    "business_bank_statements_6_months",
    "business_tax_returns_2_years",
    "ytd_p_and_l_balance_sheet",
    "business_debt_schedule",
    "current_advance_terms",
}

POLICY_KEYS = {"business_baseline", "real_estate_baseline", "mca_baseline", "mca_funding_baseline"}


def now() -> datetime:
    return datetime.now(UTC)


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace("$", "").replace(",", "").replace("x", "").strip())
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _first_numeric_metric(metrics: dict[str, Any], *keys: str) -> float | None:
    """Return the first reported numeric metric, preserving a reported zero."""

    for key in keys:
        parsed = _float(metrics.get(key))
        if parsed is not None:
            return parsed
    return None


def reviewed_profitability_facts(snapshot: ApplicationCapitalReadinessSnapshot | None) -> dict[str, float | None]:
    """Only QC-reviewed source periods can drive an explicit program rule.

    These values never become implicit eligibility criteria. A program must
    publish a rule using them; educational/self-reported readiness is excluded.
    """
    result: dict[str, float | None] = {"gross_margin_pct": None, "net_margin_pct": None}
    if snapshot is None or snapshot.review_status not in {"confirmed", "revised"}:
        return result
    for metric in snapshot.metrics or []:
        if metric.get("key") not in result or metric.get("status") == "unavailable":
            continue
        source = metric.get("source") or {}
        reviews = source.get("review_statuses")
        if source.get("verification_status") == "self_reported_unverified" or source.get("needs_reconciliation_review") or source.get("not_applicable") or source.get("provisional"):
            continue
        if not reviews or any(review != "confirmed" for review in reviews):
            continue
        source_kinds = source.get("source_kinds") or []
        staff_attested = bool(source_kinds) and all(kind in {"stated", "derived"} for kind in source_kinds)
        if source.get("citation_status") != "verified" and not staff_attested:
            # A previously confirmed snapshot can predate quote-level lineage.
            # Current bytes alone do not prove the model read the correct line.
            continue
        result[metric["key"]] = _float(metric.get("value"))
    return result


FINANCIAL_FIT_FIELDS = frozenset({
    "revenue", "annual_revenue", "annual_ebitda", "gross_margin_pct", "net_margin_pct", "annualized_deposits",
    "deposits", "credit_score", "estimated_credit_score", "dscr", "cash_flow", "debt_burden",
    "liquid_assets", "business_age_years", "nsf_or_overdraft_count",
})

QUIDITY_EXTRA_FACTS = frozenset({
    "monthly_revenue", "average_daily_balance", "sic_code", "guarantor_ownership_pct",
    "guarantor_count", "competitor_payoff_positions", "net_proceeds_pct", "average_monthly_nsfs",
    "negative_days", "business_activity_flags",
})


def _apply_quidity_program_facts(context: dict, bank_review: WorkingCapitalReview | None = None) -> None:
    sources = context["fact_sources"]
    facts = {}
    conflicts = []
    verification = (getattr(bank_review, "verification", None) or {}).get("facts") or {}
    for key in sorted(quidity_catalog.FINANCIAL_FIELDS | QUIDITY_EXTRA_FACTS | {"naics_code"}):
        original = "business_age_years" if key == "years_in_business" else key
        source = sources.get(original, {})
        if source.get("verification_status") == "verified":
            facts[key] = context.get(original)
        if key == "naics_code" and context.get("naics_code_valid"):
            facts[key] = context.get("naics_code")
        if key in verification and verification[key] is not None:
            reviewed = verification[key]
            if key == "business_activity_flags":
                reviewed = tuple(sorted(reviewed))
            reference = {"kind": "quidity_underwriter_review", "id": str(bank_review.id)}
            if source.get("verification_status") == "conflicting" or (facts.get(key) is not None and facts[key] != reviewed):
                facts.pop(key, None)
                source = {"verification_status": "conflicting", "source_refs": [*source.get("source_refs", []), reference]}
            else:
                facts[key] = reviewed
                source = {"verification_status": "verified", "source_refs": [*source.get("source_refs", []), reference]}
        if source.get("verification_status") == "conflicting":
            conflicts.append(f"Reconcile conflicting evidence for {key.replace('_', ' ')}.")
        if key in quidity_catalog.FINANCIAL_FIELDS:
            context[f"quidity_{key}"] = facts.get(key)
            sources[f"quidity_{key}"] = source
    facts["industry_review_verified"] = verification.get("industry_review_verified") is True and not conflicts
    context["quidity_naics_code"] = facts.get("naics_code")
    declared = getattr(bank_review, "applicant_data", None) or {}
    declared_fields = [key for key in ("sic_code", "naics_code", "business_activity_flags")
                       if key not in facts and declared.get(key)]
    context["quidity_verified_facts"] = facts
    context["quidity_declared_classification"] = {key: declared[key] for key in declared_fields}
    context["quidity_conflicts"] = conflicts


def _apply_quidity_version(context: dict, playbook) -> bool:
    from app.services.quidity_working_capital import (
        industry_intelligence,
        industry_structure_screen,
        private_metadata,
    )

    metadata = private_metadata(playbook.rules) if playbook else None
    if metadata is None:
        return False
    facts = context.get("quidity_verified_facts", {})
    declared = context.get("quidity_declared_classification", {})
    declared_fields = sorted(declared)
    conflicts = context.get("quidity_conflicts", [])
    result = industry_structure_screen(facts, metadata)
    intelligence = industry_intelligence({**declared, **facts}, metadata)
    context["quidity_industry_intelligence"] = {**intelligence, "applicant_declared_fields": declared_fields}
    structure_reasons = result["reasons"] if result["screen"] != "potential_fit" else []
    context["quidity_screen_reasons"] = [*conflicts, *structure_reasons]
    decision = {"potential_fit": True, "outside_guidelines": False, "review": None}[result["screen"]]
    if conflicts and decision is True:
        decision = None
    context["quidity_working_capital_fit"] = decision
    context["fact_sources"]["quidity_working_capital_fit"] = {
        "verification_status": "unknown" if decision is None else "verified",
        "source_refs": [{"kind": "quidity_working_capital_screen", "criteria_version": playbook.version}],
    }
    return True


def _fit_fact_sources(context: dict, facts: list, files: list, analyses: dict, associations: dict | None = None) -> dict:
    """Require explicit staff-reviewed, current source facts for monetary fit.

    Legacy AI summary cards are useful observations, never verification. A
    bank-deposit figure cannot be silently promoted into revenue or earnings.
    Conflicting accepted scalar facts stay unresolved rather than pooled.
    """
    inventory = {file.id: file for file in files}
    from app.services.document_associations import source_excluded
    accepted_keys = FINANCIAL_FIT_FIELDS | QUIDITY_EXTRA_FACTS
    output = {key: {"verification_status": "provisional" if context.get(key) is not None else "unknown",
                    "source_refs": []} for key in accepted_keys}
    aliases = {"gross_revenue": "revenue", "annual_revenue": "annual_revenue",
               "estimated_credit_score": "credit_score", "nsf_count": "nsf_or_overdraft_count"}
    grouped: dict[str, list] = defaultdict(list)
    for fact in facts:
        key = aliases.get(fact.field_key, fact.field_key)
        if key == "annual_ebitda":
            # Only the current source-bound reconciliation below can establish
            # this fact. A standalone accepted scalar lacks its period/basis.
            continue
        if key not in accepted_keys or fact.status != "accepted" or not fact.reviewed_by_user_id:
            continue
        source_file_id = getattr(fact, "source_file_id", None)
        analysis_id = getattr(fact, "source_analysis_id", None)
        if source_file_id is not None:
            if source_excluded((associations or {}).get(str(source_file_id))):
                continue
            file = inventory.get(source_file_id)
            analysis = analyses.get(source_file_id)
            if (file is None or analysis is None or not file.content_hash
                    or analysis.status != "completed" or analysis.content_hash != file.content_hash
                    or analysis_id is None or analysis.id != analysis_id):
                continue
            if key in {"revenue", "annual_revenue", "cash_flow", "gross_margin_pct", "net_margin_pct"} and analysis.classification not in {"current_p_and_l", "tax_return", "income_statement", "profit_and_loss"}:
                continue
        elif analysis_id is not None or getattr(fact, "extraction_method", "document_ai") == "document_ai":
            continue
        raw = fact.value.get("value") if isinstance(fact.value, dict) else fact.value
        raw = raw if raw is not None else fact.normalized_value
        if key == "sic_code":
            value = str(raw).strip() if re.fullmatch(r"[0-9]{4}", str(raw).strip()) else None
        elif key == "business_activity_flags":
            value = tuple(sorted(set(raw))) if isinstance(raw, list) and all(isinstance(flag, str) for flag in raw) else None
        else:
            value = _float(raw)
        if value is not None:
            grouped[key].append((value, fact))
    for key, rows in grouped.items():
        refs = [{"kind": "accepted_fact", "id": str(fact.id),
                 "source_file_id": str(fact.source_file_id) if fact.source_file_id else None,
                 "source_analysis_id": str(fact.source_analysis_id) if fact.source_analysis_id else None}
                for _value, fact in sorted(rows, key=lambda item: str(item[1].id))[:10]]
        if len({value for value, _fact in rows}) != 1:
            output[key] = {"verification_status": "conflicting", "source_refs": refs}
            continue
        context[key] = rows[0][0]
        output[key] = {"verification_status": "verified", "source_refs": refs}
    if output["revenue"]["verification_status"] != "verified" and output["annual_revenue"]["verification_status"] == "verified":
        context["revenue"] = context["annual_revenue"]
        output["revenue"] = output["annual_revenue"]
    if output["credit_score"]["verification_status"] == "verified":
        context["estimated_credit_score"] = context["credit_score"]
        output["estimated_credit_score"] = output["credit_score"]
    return output


def _deep_values(value: Any, wanted_keys: set[str]) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).casefold() in wanted_keys:
                found.append(item)
            found.extend(_deep_values(item, wanted_keys))
    elif isinstance(value, list):
        for item in value:
            found.extend(_deep_values(item, wanted_keys))
    return found


def _fact_presence(value: Any, keys: set[str]) -> bool | None:
    values = _deep_values(value, {key.casefold() for key in keys})
    if not values:
        return None
    return any(item not in (None, "", False, 0, [], {}) for item in values)


def _analysis_nsf_count(analysis: BucketFileAnalysis | None) -> float | None:
    if analysis is None or not isinstance(analysis.analysis, dict):
        return None
    facts = analysis.analysis.get("key_facts")
    if not isinstance(facts, dict):
        return None
    months = facts.get("months")
    if isinstance(months, list):
        values = [
            _float(row.get("nsf_or_overdraft_count", row.get("nsf_count")))
            for row in months
            if isinstance(row, dict)
        ]
        known = [value for value in values if value is not None]
        if known:
            return sum(known)
    return _float(facts.get("nsf_or_overdraft_count", facts.get("nsf_count")))


def _is_lending_applicable(context: dict[str, Any]) -> bool:
    return context.get("intent_kind") not in {"non_lending", "route_out"}


#: The analysis provider that marks a PDF as one we drew from typed answers
#: (`drafted_forms.DRAFTED_FORM_PROVIDER`; a test holds the two together).
_DRAFTED_FORM_PROVIDER = "drafted_form"



def evidence_origin(file: BucketFile, analysis: BucketFileAnalysis | None) -> tuple[str, str | None]:
    """Whether a file is a document somebody sent or a form somebody filled in.

    The desk reads these differently: an upload is judged by the AI's reading
    of the pages, while a filled form carries answers that can be read back
    directly, and the PDF is only our rendering of them.
    """
    if getattr(analysis, "provider", None) == _DRAFTED_FORM_PROVIDER:
        from app.services import form_kinds

        return "filled_form", form_kinds.kind_for_classification(getattr(analysis, "classification", None))
    if getattr(file, "source_kind", None) == "generated" and getattr(file, "source_detail", None) == "signed_document":
        return "signed", None
    return "uploaded", None


async def _evidence_inventory(
    db: AsyncSession, profile: ApplicationProfile, *, include_pending_financial: bool = False, refresh: bool = False
) -> tuple[list[BucketFile], dict[uuid.UUID, BucketFileAnalysis], set[str]]:
    state = await profiles.evidence_state(db, profile)
    ids = [item.id for item in state.files]
    if not ids:
        return [], {}, set()
    from app.services.document_version_selection import (
        PendingDocumentAnalysis,
        current_document_file_clause,
        latest_document_file_clause,
    )
    from app.services.financial_version_selection import (
        PendingFinancialAnalysis,
        current_financial_file_clause,
        financial_coverage_file_ids,
        pending_financial_original_ids,
    )
    if include_pending_financial:
        ids = list(await financial_coverage_file_ids(db, ids))
    files = list(
        (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.id.in_(ids),
                    BucketFile.deleted_at.is_(None),
                    BucketFile.status == "uploaded",
                    (latest_document_file_clause if include_pending_financial else current_document_file_clause)(BucketFile.id),
                    *([] if include_pending_financial else [current_financial_file_clause(BucketFile.id)]),
                )
                .execution_options(populate_existing=refresh)
            )
        )
        .scalars()
        .all()
    )
    files = [file for file in files if not provenance.is_internal_package_output(file)]
    ids = [file.id for file in files]
    if not ids:
        return [], {}, set()
    analyses = list(
        (
            await db.execute(
                select(BucketFileAnalysis)
                .where(BucketFileAnalysis.bucket_file_id.in_(ids))
                .order_by(
                    BucketFileAnalysis.bucket_file_id,
                    BucketFileAnalysis.analysis_version.desc(),
                    BucketFileAnalysis.created_at.desc(),
                )
                .execution_options(populate_existing=refresh)
            )
        )
        .scalars()
        .all()
    )
    latest: dict[uuid.UUID, BucketFileAnalysis] = {}
    files_by_id = {file.id: file for file in files}
    for analysis in analyses:
        current_file = files_by_id.get(analysis.bucket_file_id)
        if (
            current_file
            and current_file.content_hash
            and analysis.content_hash != current_file.content_hash
        ):
            continue
        latest.setdefault(analysis.bucket_file_id, analysis)
    if include_pending_financial:
        pending_ids = await pending_financial_original_ids(db, ids)
        latest = {file_id: PendingFinancialAnalysis(analysis) if file_id in pending_ids else analysis
                  for file_id, analysis in latest.items()}
        latest = {file_id: PendingDocumentAnalysis(analysis, files_by_id[file_id])
                  if getattr(files_by_id[file_id], "document_version_status", "current") != "current"
                  else analysis for file_id, analysis in latest.items()}
    classifications = {
        analysis.classification
        for analysis in latest.values()
        if analysis.status == "completed" and analysis.classification
    }
    return files, latest, classifications


async def accepted_evidence_file_ids(
    db: AsyncSession,
    profile: ApplicationProfile,
    files: list[BucketFile],
    latest_analyses: dict[uuid.UUID, BucketFileAnalysis],
) -> set[uuid.UUID]:
    """Files whose latest analysis the evidence review accepted, or that a
    person verified before decisions were recorded, keyed to the content the
    file holds now (a re-upload or a newer analysis version starts over).
    Shared by program fit and the financial cockpit so both read the same set."""
    evidence_links = list(
        (
            await db.execute(
                select(ApplicationRequirementEvidence)
                .join(
                    ApplicationRequirementState,
                    ApplicationRequirementState.id
                    == ApplicationRequirementEvidence.requirement_state_id,
                )
                .where(
                    ApplicationRequirementState.profile_id == profile.id,
                    ApplicationRequirementEvidence.removed_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    latest_decisions = await _latest_evidence_decisions(db, evidence_links)
    current_files = {file.id: file for file in files}
    return {
        link.file_id
        for link in evidence_links
        if (
            latest_decisions.get(link.id) is not None
            and latest_decisions[link.id].decision == "accepted"
            and link.file_id in current_files
            and latest_decisions[link.id].content_hash == current_files[link.file_id].content_hash
            and link.file_id in latest_analyses
            and latest_decisions[link.id].analysis_version == latest_analyses[link.file_id].analysis_version
        )
        or (latest_decisions.get(link.id) is None and link.verified_at is not None)
    }


async def profile_fit_context(db: AsyncSession, profile: ApplicationProfile) -> dict[str, Any]:
    from app.services import business_profile

    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    requested_amount, amount_source, loan_purpose, dealer = await source_funding_data(
        db, profile, intake=intake,
    )
    if seed_refinance_budget(profile, intake, requested_amount):
        amount_source = amount_source or "intake.mca_qualification"
        if requested_amount is None:
            requested_amount = Decimal(str(profile.use_of_funds[0]["amount"]))
    budget = summarize_use_of_funds(profile, requested_amount, amount_source, dealer=dealer)
    files, latest_analyses, _classifications = await _evidence_inventory(db, profile)
    accepted_file_ids = await accepted_evidence_file_ids(db, profile, files, latest_analyses)
    from app.services import document_associations

    expected_entity = getattr(intake, "business_name", None) or getattr(dealer, "legal_name", None) or getattr(dealer, "name", None)
    associations = await document_associations.load_context(db, profile, files, latest_analyses, expected_entity=expected_entity, accepted_ids=accepted_file_ids)
    excluded_ids = {key for key, row in associations.items() if document_associations.source_excluded(row)}
    accepted_file_ids = {key for key in accepted_file_ids if str(key) not in excluded_ids}
    accepted_classifications = {
        classification
        for file_id, analysis in latest_analyses.items()
        if file_id in accepted_file_ids
        and analysis.status == "completed"
        for classification in analysis_classifications(analysis)
    }
    accepted_bank_months: set[str] = set()
    accepted_tax_years: set[str] = set()
    accepted_nsf_counts: list[float] = []
    counted_accounts = _counted_bank_accounts(profile)
    from app.services.financial_cockpit import _analysis_rows

    all_analysis_rows = _analysis_rows(files, latest_analyses, accepted_file_ids, associations)
    analysis_rows = [row for row in all_analysis_rows if row["file_id"] not in excluded_ids]
    statement_rows, statement_refs, statement_warnings = program_bank_estimate_rows(
        analysis_rows, counted_accounts=counted_accounts,
        account_aliases=dict(getattr(profile, "bank_account_aliases", None) or {}),
    )
    accepted_bank_months.update(row["month"] for row in statement_rows)
    accepted_nsf_counts.extend(row["nsf"] for row in statement_rows if row.get("nsf") is not None)
    for file in files:
        if file.id not in accepted_file_ids:
            continue
        analysis = latest_analyses.get(file.id)
        classification = effective_file_classification(file.file_name, analysis)
        if classification == "bank_statement":
            continue  # Counted, accepted account/month contributions were reconciled above.
        elif classification == "tax_return":
            accepted_tax_years.update(_tax_years(file, analysis))
    snapshot = dict(intake.result_snapshot or {}) if intake else {}
    metrics = snapshot.get("key_metrics") if isinstance(snapshot.get("key_metrics"), dict) else {}
    revenue = _float(
        metrics.get("ytd_annualized_revenue")
        or metrics.get("annualized_revenue")
        or metrics.get("annual_revenue")
        or metrics.get("gross_revenue")
    )
    annualized_deposits = _float(
        metrics.get("annualized_adjusted_deposits") or metrics.get("annualized_deposits")
    )
    credit_score = _float(
        (intake.estimated_credit_score if intake else None)
        or metrics.get("estimated_credit_score")
        or metrics.get("credit_score")
        or metrics.get("fico")
    )
    intake_state = dict(intake.intake_state or {}) if intake else {}
    mca_bucket_id = getattr(profile, "primary_bucket_id", None) or getattr(intake, "bucket_id", None)
    mca_bucket = await db.get(Bucket, mca_bucket_id) if mca_bucket_id else None
    mca_policy = mca_refinance_policy.evaluate(intake, bucket=mca_bucket)
    from app.services import financial_version_selection
    from app.services.financial_cockpit import bank_months, tax_years

    standard_mca_schedule = None
    standard_mca_policy = mca_funding_policy.assess_evidence(
        schedule_body=None, tax_records=[], bank_months=[], business_entity=expected_entity, bank_accounts={})
    if (getattr(profile, "funding_category", None) == mca_funding_policy.PROGRAM_KEY
            or intake_state.get("funding_intent") == mca_funding_policy.PROGRAM_KEY
            or (intake_state.get("main_street_details") or {}).get("intent") == mca_funding_policy.PROGRAM_KEY):
        standard_mca_schedule = await financial_version_selection.accepted_debt_schedule_snapshot(db, profile.id)
        _, standard_mca_accounts = bank_months(analysis_rows, counted_accounts,
            dict(getattr(profile, "bank_account_aliases", None) or {}))
        accepted_account_months = {account["key"]: [] for account in standard_mca_accounts if account["counted"]}
        for reference in statement_refs:
            if reference["account_key"] in accepted_account_months and reference["month"] in accepted_bank_months:
                accepted_account_months[reference["account_key"]].append(reference["month"])
        standard_mca_policy = mca_funding_policy.assess_evidence(
            schedule_body=getattr(standard_mca_schedule, "body", None),
            # Preserve conflicting accepted copies of the same return year for
            # review; aggregate tax-year selection must not pick a passing copy.
            tax_records=[year for source in analysis_rows
                         for year in tax_years([source], business_entity=expected_entity)],
            bank_months=list(accepted_bank_months), business_entity=expected_entity,
            bank_accounts=accepted_account_months,
        )
    # A model observation can tighten a cap, never establish the missing
    # declaration needed to open automatic matching. An upload count is not an
    # MCA count, and unknown does not mean zero or one active position.
    mca_count = mca_policy["active_mca_count"]
    if "active_mca_count_required" in mca_policy["reason_codes"] and mca_policy["review_mode"] != "manual_review":
        mca_count = None
    main_street_details = intake_state.get("main_street_details")
    main_street_details = main_street_details if isinstance(main_street_details, dict) else {}
    stated_intent = normalize_intent(main_street_details.get("intent"))
    stated_intent_kind = (
        intent_kind(stated_intent) if profile.vertical == "main_street" else "lending"
    )
    combined_intake_data = {
        "intake_state": intake_state,
        "result_snapshot": snapshot,
        "asset_rows": list(intake.asset_rows or []) if intake else [],
    }
    business_age_values = _deep_values(
        combined_intake_data,
        {"years_in_business", "time_in_business_years", "business_age_years"},
    )
    business_age = next(
        (_float(value) for value in business_age_values if _float(value) is not None),
        None,
    )
    declared_collateral = _fact_presence(
        combined_intake_data,
        {
            "real_estate_schedule",
            "collateral",
            "collateral_value",
            "property_address",
            "property_value",
        },
    )
    mca_obligations = _fact_presence(
        combined_intake_data,
        {
            "mca_obligations",
            "mca_balance",
            "current_advances",
            "merchant_cash_advances",
            "advance_balance",
        },
    )
    floorplan_inventory = _fact_presence(
        combined_intake_data,
        {
            "floorplan",
            "floorplan_balance",
            "inventory",
            "inventory_value",
            "vehicle_inventory",
        },
    )
    equipment_financing_intent = _fact_presence(
        combined_intake_data,
        {
            "financing_equipment_or_vehicle",
            "equipment_financing",
            "equipment_purchase",
            "vehicle_financing",
        },
    )
    if "equipment" in str(loan_purpose or "").casefold() or budget.category_totals["equipment"] > 0:
        equipment_financing_intent = True
    if intake and "mca" in str(intake.variant).casefold():
        mca_obligations = True
    naics_verified = False
    if re.fullmatch(r"\d{6}", str(profile.naics_code or "").strip()):
        naics_verified = (await db.execute(select(ApplicationTaxonomyEntry.id).where(
            ApplicationTaxonomyEntry.level == 6,
            ApplicationTaxonomyEntry.code == str(profile.naics_code).strip(),
            ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
        ).limit(1))).scalar_one_or_none() is not None
    readiness_snapshot = (
        await db.execute(
            select(ApplicationCapitalReadinessSnapshot)
            .where(ApplicationCapitalReadinessSnapshot.profile_id == profile.id)
            .order_by(ApplicationCapitalReadinessSnapshot.snapshot_version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    declared_business = business_profile.of_intake(intake) if intake else {}
    context = {
        **reviewed_profitability_facts(readiness_snapshot),
        "vertical": profile.vertical,
        "intake_variant": intake.variant if intake else None,
        "intent": stated_intent if profile.vertical == "main_street" else None,
        "intent_kind": stated_intent_kind,
        "funding_category": profile.funding_category,
        "entity_type": profile.entity_type,
        "industry": profile.industry,
        "subindustry": profile.subindustry,
        "industry_key": business_profile.routing_industry(profile, declared_business),
        "declared_industry_key": declared_business.get("industry"),
        "declared_business_profile": declared_business or None,
        "declared_industry_status": "self_reported" if declared_business.get("industry") else None,
        "naics_code": profile.naics_code,
        "naics_code_valid": naics_verified,
        "loan_purpose": loan_purpose,
        "requested_amount": _float(requested_amount),
        "active_mca_count": mca_count,
        "requested_term_months": mca_policy["requested_term_months"],
        "mca_refinance_policy": mca_policy,
        "mca_funding_policy": standard_mca_policy,
        "mca_funding_active_count": standard_mca_policy["active_mca_count"],
        "mca_funding_has_modified_mca": standard_mca_policy["has_modified_mca"],
        "mca_funding_prior_year_ordinary_income": standard_mca_policy["prior_year_ordinary_business_income"],
        "mca_funding_last_six_months_complete": not standard_mca_policy["missing_statement_months"],
        "use_of_funds_total": budget.total if budget.items else None,
        "real_estate_equipment_amount": budget.real_estate_equipment_amount if budget.items else None,
        "real_estate_equipment_pct": budget.real_estate_equipment_pct,
        "use_of_funds_complete": budget.complete,
        "business_age_years": business_age,
        "revenue": revenue,
        "annual_revenue": revenue,
        "annualized_deposits": annualized_deposits,
        "deposits": annualized_deposits,
        "bank_statement_months": len(accepted_bank_months),
        "tax_return_years": len(accepted_tax_years),
        "nsf_or_overdraft_count": (
            sum(accepted_nsf_counts) if accepted_nsf_counts else None
        ),
        "credit_score": credit_score,
        "estimated_credit_score": credit_score,
        "dscr": _first_numeric_metric(metrics, "estimated_dscr", "dscr"),
        "cash_flow": _first_numeric_metric(
            metrics, "estimated_ebitda_or_cash_flow", "cash_flow"
        ),
        "debt_burden": _float(metrics.get("estimated_debt_burden") or metrics.get("debt_burden")),
        "liquid_assets": _float(
            metrics.get("pfs_total_liquid_assets") or metrics.get("liquid_assets")
        ),
        "tax_returns_available": "tax_return" in accepted_classifications,
        "bank_statements_available": "bank_statement" in accepted_classifications,
        "evidence_count": len(files),
        "evidence_available": accepted_classifications,
        "declared_collateral": declared_collateral,
        "mca_obligations_present": mca_obligations,
        "floorplan_inventory_present": floorplan_inventory,
        "equipment_financing_intent": equipment_financing_intent,
        "evidence_source_refs": {
            classification: [{"kind": "accepted_document", "source_file_id": str(file.id),
                              "source_analysis_id": str(latest_analyses[file.id].id),
                              "content_hash": file.content_hash}
                             for file in sorted(files, key=lambda source: str(source.id)) if file.id in accepted_file_ids and file.id in latest_analyses
                             and latest_analyses[file.id].classification == classification][:24]
            for classification in accepted_classifications
        },
    }
    reviewed_facts = list((await db.execute(select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id,
        ApplicationExtractedFact.status == "accepted",
    ))).scalars().all())
    context["fact_sources"] = _fit_fact_sources(context, reviewed_facts, files, latest_analyses, associations)
    # A staff member can start a review from an existing file without changing
    # the file's original funding category. The foreign key is the association.
    quidity_review = (await db.execute(
        select(WorkingCapitalReview).where(WorkingCapitalReview.profile_id == profile.id)
    )).scalar_one_or_none()
    _apply_quidity_program_facts(context, quidity_review)
    quidity_naics = context["quidity_naics_code"]
    if quidity_naics and quidity_naics != context.get("naics_code"):
        context["quidity_naics_valid"] = (await db.execute(select(ApplicationTaxonomyEntry.id).where(
            ApplicationTaxonomyEntry.level == 6, ApplicationTaxonomyEntry.code == quidity_naics,
            ApplicationTaxonomyEntry.status.in_(["official", "approved"]),
        ).limit(1))).scalar_one_or_none() is not None
    else:
        context["quidity_naics_valid"] = bool(quidity_naics and context.get("naics_code_valid"))
    for field in ("mca_funding_active_count", "mca_funding_has_modified_mca",
                  "mca_funding_prior_year_ordinary_income", "mca_funding_last_six_months_complete"):
        context["fact_sources"][field] = {
            "verification_status": "verified" if context[field] is not None else "unknown",
            "source_refs": [{"kind": "standard_mca_evidence_policy", "policy_version": mca_funding_policy.POLICY_VERSION,
                             "schedule_version_id": str(standard_mca_schedule.id) if standard_mca_schedule is not None else None,
                             **standard_mca_policy["source_refs"]}],
        }
    # Six accepted statements say more than "needs information". Revenue and
    # cash flow are estimated from them when no P&L or tax return is on file;
    # the estimate is labelled as one, and a person can replace it.
    apply_statement_estimates(context, context["fact_sources"], accepted_months=len(accepted_bank_months),
                              bank_rows=statement_rows, bank_source_refs=statement_refs)
    if statement_warnings:
        context["bank_estimate_warnings"] = statement_warnings
    # Reviewed margins retain the exact snapshot lineage, not an AI estimate.
    for field in ("gross_margin_pct", "net_margin_pct"):
        if reviewed_profitability_facts(readiness_snapshot).get(field) is not None:
            source_rows = [row for row in list(getattr(readiness_snapshot, "source_manifest", None) or [])
                           if row.get("kind") == "financial_period" and row.get("window") == "current"]
            current_sources = bool(source_rows) and all(
                (
                    row.get("source_kind") in {"stated", "derived"}
                    and row.get("review_status") == "confirmed"
                    and row.get("source_file_id") is None
                    and row.get("source_analysis_id") is None
                ) or (
                    row.get("source_file_id") is not None
                    and (file := next((f for f in files if str(f.id) == row["source_file_id"]), None)) is not None
                    and row.get("content_hash") == file.content_hash
                    and (analysis := latest_analyses.get(file.id)) is not None
                    and str(analysis.id) == row.get("source_analysis_id")
                )
                for row in source_rows
            )
            if current_sources and not any(str(row.get("source_file_id")) in excluded_ids for row in source_rows):
                context["fact_sources"][field] = {"verification_status": "verified", "source_refs": source_rows[:24]}
            elif context["fact_sources"].get(field, {}).get("verification_status") != "verified":
                context[field] = None
                context["fact_sources"][field] = {"verification_status": "unknown", "source_refs": [],
                    "reason": "The saved margin's source is no longer current or its business association is excluded."}
    from app.services.program_earnings_facts import annual_ebitda_fact

    context["annual_ebitda"], context["fact_sources"]["annual_ebitda"] = annual_ebitda_fact(
        all_analysis_rows,
        entity=getattr(intake, "business_name", None) or getattr(dealer, "legal_name", None) or getattr(dealer, "name", None),
        state=getattr(profile, "financial_metric_review", None),
    )
    if profile.vertical != "real_estate":
        from app.services.financial_cockpit import load_cockpit

        try:
            current_cockpit = await load_cockpit(db, profile)
        except Exception:  # noqa: BLE001 - absent current operands cannot revive a cached AI estimate
            logging.getLogger(__name__).exception("Current program financial basis unavailable profile=%s", profile.id)
            current_cockpit = None
        bank_basis_unresolved = any(row.get("deposits") is None or row.get("withdrawals") is None
                                    for row in statement_rows) or any(
            warning["reason"] != "counted_account_source_unaccepted" for warning in statement_warnings)
        _apply_current_business_coverage(context, current_cockpit, accepted_bank_months=len(accepted_bank_months),
                                         bank_basis_unresolved=bank_basis_unresolved)
    return context


def _apply_current_business_coverage(context: dict[str, Any], cockpit: dict[str, Any] | None, *, accepted_bank_months: int,
                                     bank_basis_unresolved: bool = False) -> None:
    """Use one current annual basis for program coverage and cash-flow rules.

    Source-bound factual earnings stay separate from hypothetical plan
    adjustments and reviewed scalar assumptions. The latter remain visible in
    provenance, but cannot replace current financial operands.
    """
    from app.services.financial_calculation_policy import financial_authority

    sources = context.setdefault("fact_sources", {})
    assumptions = {field: {"value": context.get(field), "source_refs": source.get("source_refs", [])}
                   for field in ("dscr", "cash_flow")
                   if (source := sources.get(field) or {}).get("verification_status") == "verified"
                   and _float(context.get(field)) is not None}
    current = cockpit or {}
    dscr = current.get("dscr") or {}
    primary = dscr.get("headline") or {}
    annual_basis = primary or next((row for row in dscr.get("candidates") or []
                                    if _float(row.get("numerator")) is not None and not row.get("ineligible_reason")), {})
    authority = financial_authority(current) if cockpit is not None else None
    annual_pair = (authority or {}).get("validated_annual") or {}
    service = (current.get("debt") or {}).get("service") or {}
    proxy = annual_basis.get("key") == "bank_cash_flow"
    # Preserve the program engine's existing three-accepted-month minimum for
    # bank-derived estimates. The cockpit may show a shorter labelled proxy.
    source_refs = annual_basis.get("source_refs") or []
    proxy_sources_accepted = bool(source_refs) and all(ref.get("accepted") for ref in source_refs)
    proxy_eligible = not proxy or accepted_bank_months >= 3 and proxy_sources_accepted and not bank_basis_unresolved
    cash_flow = _float(annual_basis.get("numerator")) if proxy_eligible else None
    ratio = _float(primary.get("value")) if proxy_eligible else None
    verified_earnings = bool(cash_flow is not None and annual_basis.get("key") == "profit_and_loss"
                             and annual_pair.get("currency") == "USD"
                             and _float(annual_pair.get("ebitda_annual")) == cash_flow)
    verified_ratio = bool(ratio is not None and verified_earnings and annual_pair.get("debt_service_validated")
                          and _float(annual_pair.get("dscr")) == ratio)
    common = {"kind": "current_financial_cockpit", "basis": annual_basis.get("key"),
              "label": annual_basis.get("numerator_label"), "period": annual_basis.get("period"),
              "currency": annual_basis.get("numerator_currency"), "currency_status": annual_basis.get("currency_status"),
              "source_refs": annual_basis.get("source_refs") or [], "debt_version_id": service.get("version_id"),
              "annual_debt_service": service.get("annual"),
              "calculation_policy_version": (authority or {}).get("policy_version"),
              "calculation_signature": (authority or {}).get("signature")}
    for field, value, verified in (("dscr", ratio, verified_ratio), ("cash_flow", cash_flow, verified_earnings)):
        status = "unknown" if value is None else "verified" if verified else "estimated_from_statements" if proxy else "provisional"
        context[field] = value
        sources[field] = {**common, "verification_status": status,
                          "reason": "Current financial evidence is unavailable." if cockpit is None else
                                    "Resolve conflicting or missing amounts in the counted account statements before relying on bank cash-flow estimates."
                                    if proxy and bank_basis_unresolved else
                                    "Three accepted statement months and a fully accepted bank source basis are required for program cash-flow estimates." if not proxy_eligible else
                                    dscr.get("reason") if value is None else None}
        if field in assumptions:
            sources[field]["reviewed_assumption"] = assumptions[field]
    estimated = [field for field in context.get("estimated_fit_facts") or [] if field not in {"dscr", "cash_flow"}]
    estimated.extend(field for field in ("dscr", "cash_flow")
                     if sources[field]["verification_status"] == "estimated_from_statements")
    context["estimated_fit_facts"] = estimated
    context["financial_calculation_authority"] = authority
    from app.services.financing_projection import scenario_reference
    scenario = scenario_reference(current)
    if scenario is not None:
        context["financing_scenario"] = scenario
        sources["financing_scenario"] = scenario


#: Facts the rules may evaluate. A staff-reviewed fact is verified; a value the
#: file itself carries (snapshot metrics, the intake's declaration) is
#: provisional; an estimate from accepted statements says so. What stays out:
#: unknown, conflicting accepted facts, and a self-reported figure the review
#: flagged — a rule cannot pass on those, only ask.
EVALUABLE_FACT_STATUSES = frozenset({"verified", "provisional", "estimated_from_deposits", "estimated_from_statements"})

_ESTIMATE_WORDING = {
    "estimated_from_deposits": "estimated from bank deposits",
    "estimated_from_statements": "estimated from bank statements",
}


def evaluation_values(context: dict[str, Any], fact_sources: dict[str, Any]) -> dict[str, Any]:
    """The context the rules see: financial facts blanked unless their source
    status is one a rule may act on. The AI's estimates count; a person
    corrects or overrides them on the file."""
    values = dict(context)
    for field in FINANCIAL_FIT_FIELDS:
        status = (fact_sources.get(field) or {}).get("verification_status")
        if status not in ({"verified"} if field == "annual_ebitda" else EVALUABLE_FACT_STATUSES):
            values[field] = None
    return values


def estimate_notes(fact_sources: dict[str, Any], rule_fields: set[str]) -> list[str]:
    """One line per estimate a program's rules relied on, for the desk."""
    notes: list[str] = []
    for field in sorted(rule_fields):
        status = (fact_sources.get(field) or {}).get("verification_status")
        wording = _ESTIMATE_WORDING.get(str(status))
        if wording:
            notes.append(f"{field.replace('_', ' ').capitalize()} {wording}; a person can replace it")
    return notes


def program_bank_estimate_rows(
    analyses: list[dict[str, Any]], *, counted_accounts: list[str] | None = None,
    account_aliases: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Use accepted contributions from the cockpit's full account inventory.

    Never dedupe two different accounts merely because their months match.
    Resolving scope before acceptance also prevents an unaccepted selected
    account from disappearing and making the calculator count another account.
    Tied conflicting statements require review instead of choosing a file by
    database order or UUID.
    """
    from app.services.financial_cockpit import (
        _classes,
        _file_month_records,
        bank_months,
        resolve_alias,
    )

    _, accounts = bank_months(analyses, counted=counted_accounts, aliases=account_aliases)
    account_for_member = {member: account["key"] for account in accounts for member in account["members"]}
    selected_keys = {account_for_member.get(resolved, resolved) for key in counted_accounts or []
                     if (resolved := resolve_alias(key, account_aliases))}
    if counted_accounts and not (selected_keys & {account["key"] for account in accounts}):
        return [], [], [{"reason": "configured_counted_accounts_unavailable"}]
    candidates: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for analysis in analyses:
        if "bank_statement" not in _classes(analysis):
            continue
        (key, _, _), records = _file_month_records(analysis)
        canonical = account_for_member.get(key, key)
        for record in records:
            candidates[(canonical, record["month"])].append({**record, "_source": analysis})

    combined: dict[str, dict] = {}
    refs: dict[tuple[str, str, str], dict] = {}
    warnings = []
    conflicted_months = set()
    for account in sorted(accounts, key=lambda row: row["key"]):
        if (account["key"] not in selected_keys if counted_accounts else not account["counted"]):
            continue
        for record in account["series"]:
            month = record["month"]
            alternatives = candidates.get((account["key"], month), [])
            accepted = [value for value in alternatives if value["_source"].get("accepted")]
            if len(accepted) != len(alternatives):
                warnings.append({"reason": "counted_account_source_unaccepted", "month": month,
                                 "account_key": account["key"]})
            if not accepted:
                continue
            if any(len({number for value in accepted if (number := _float(value.get(field))) is not None}) > 1
                   for field in ("deposits", "withdrawals", "nsf")):
                conflicted_months.add(month)
                warnings.append({"reason": "conflicting_counted_account_month", "month": month, "account_key": account["key"]})
                continue
            target = combined.setdefault(month, {"month": month, "deposits": 0, "withdrawals": 0, "nsf": 0})
            for field in ("deposits", "withdrawals", "nsf"):
                # Complementary OCR fields can agree without one file being
                # complete. Retain the unique observed value, never a guessed
                # zero or an arbitrary first file's missing value.
                known = {number for row in accepted if (number := _float(row.get(field))) is not None}
                value = next(iter(known), None)
                if value is None:
                    target[field] = None
                elif target[field] is not None:
                    target[field] += value
            for value in accepted:
                source = value["_source"]
                file_id = str(source.get("file_id") or "")
                refs[(month, account["key"], file_id)] = {
                    "kind": "accepted_bank_statement", "file_id": file_id,
                    "analysis_id": source.get("analysis_id"), "content_hash": source.get("content_hash"),
                    "account_key": account["key"], "month": month, "accepted": True,
                }
    rows = [combined[month] for month in sorted(combined) if month not in conflicted_months]
    return rows, [refs[key] for key in sorted(refs) if key[0] not in conflicted_months], warnings


def estimate_annualized_deposits(rows: list[dict[str, Any]]) -> float | None:
    """Mean monthly deposits times twelve, from at least three statement months."""
    values = [float(row["deposits"]) for row in rows if row.get("deposits") is not None]
    if len(values) < 3:
        return None
    return round(sum(values) / len(values) * 12, 2)


def estimate_cash_flow_from_statements(rows: list[dict[str, Any]]) -> float | None:
    """Annualized net movement of the operating account: deposits less withdrawals.

    Not earnings. An estimate for program fit when no P&L or tax return is on
    file, from at least three statement months that carry both figures.
    """
    pairs = [(float(row["deposits"]), float(row["withdrawals"])) for row in rows
             if row.get("deposits") is not None and row.get("withdrawals") is not None]
    if len(pairs) < 3:
        return None
    return round(sum(deposits - withdrawals for deposits, withdrawals in pairs) / len(pairs) * 12, 2)


def apply_statement_estimates(context: dict[str, Any], fact_sources: dict[str, Any], *, accepted_months: int,
                             bank_rows: list[dict[str, Any]], bank_source_refs: list[dict[str, Any]] | None = None) -> list[str]:
    """Fill revenue and cash flow from accepted statements when nothing better exists.

    Returns the keys that were estimated; ``context["estimated_fit_facts"]``
    carries the same list so every reader can label them.
    """
    estimated: list[str] = []
    if context.get("annualized_deposits") is None:
        deposits = estimate_annualized_deposits(bank_rows)
        if deposits is not None:
            context["annualized_deposits"] = deposits
            context["deposits"] = deposits
            fact_sources["annualized_deposits"] = {"verification_status": "estimated_from_statements",
                                                   "basis": "annualized_counted_account_deposits",
                                                   "source_refs": list(bank_source_refs or [])}
            fact_sources["deposits"] = fact_sources["annualized_deposits"]
            estimated.append("annualized_deposits")
    deposits = context.get("annualized_deposits")
    numeric_deposit_months = sum(row.get("deposits") is not None for row in bank_rows)
    if context.get("annual_revenue") is None and deposits is not None and accepted_months >= 6 and numeric_deposit_months >= 6:
        context["annual_revenue"] = deposits
        context["revenue"] = deposits
        fact_sources["annual_revenue"] = {"verification_status": "estimated_from_deposits",
                                         "basis": "bank_deposits_proxy_not_reported_revenue",
                                         "source_refs": list((fact_sources.get("annualized_deposits") or {}).get("source_refs") or [])}
        fact_sources["revenue"] = fact_sources["annual_revenue"]
        estimated.extend(["annual_revenue", "revenue"])
    if context.get("cash_flow") is None:
        cash_flow = estimate_cash_flow_from_statements(bank_rows)
        if cash_flow is not None:
            context["cash_flow"] = cash_flow
            fact_sources["cash_flow"] = {"verification_status": "estimated_from_statements",
                                        "source_refs": list(bank_source_refs or [])}
            estimated.append("cash_flow")
    context["estimated_fit_facts"] = estimated
    return estimated


def _expanded_naics_prefixes(values: list[str]) -> tuple[list[str], bool]:
    prefixes: list[str] = []
    invalid = False
    for raw in values:
        value = str(raw).strip()
        match = re.fullmatch(r"(\d{2,6})\s*-\s*(\d{2,6})", value)
        if re.fullmatch(r"\d{2,6}", value):
            prefixes.append(value)
        elif match:
            start_text, end_text = match.groups()
            start, end = int(start_text), int(end_text)
            if len(start_text) == len(end_text) and start <= end and end - start <= 20:
                prefixes.extend(str(item).zfill(len(start_text)) for item in range(start, end + 1))
            else:
                invalid = True
        else:
            invalid = True
    return list(dict.fromkeys(prefixes)), invalid


def _naics_exclusion_match(
    scopes: list[FundingProgramScope], context: dict[str, Any]
) -> tuple[bool | None, list[str]]:
    """Deny first: another permissive route must not bypass a prohibited industry."""
    raw_prefixes = [
        prefix for scope in scopes
        for prefix in (getattr(scope, "excluded_naics_prefixes", None) or [])
    ]
    if not raw_prefixes:
        return True, []
    prefixes, invalid = _expanded_naics_prefixes(raw_prefixes)
    # Prefix/sector-only classification cannot prove absence from an excluded
    # descendant. Require the authoritative six-digit activity classification.
    naics = str(context.get("naics_code") or "").strip()
    if not re.fullmatch(r"\d{6}", naics) or context.get("naics_code_valid") is False:
        return None, ["Needs a valid six-digit NAICS activity to check prohibited industries"]
    if any(naics.startswith(prefix) for prefix in prefixes):
        return False, ["The classified NAICS industry is prohibited for this product"]
    if invalid:
        return None, ["Needs valid prohibited NAICS program configuration"]
    return True, []


def _scope_match(
    scope: FundingProgramScope,
    context: dict[str, Any],
) -> tuple[bool | None, list[str]]:
    """Return True, False, or unknown for one hard catalog scope."""

    exclusion_state, exclusion_reasons = _naics_exclusion_match([scope], context)
    if exclusion_state is False:
        return False, exclusion_reasons
    unknown: list[str] = list(exclusion_reasons) if exclusion_state is None else []
    variant = str(context.get("intake_variant") or "").strip().casefold()
    variants = {str(value).strip().casefold() for value in scope.intake_variants or []}
    if variants:
        if not variant:
            unknown.append("intake variant")
        elif variant not in variants:
            return False, ["Intake variant is outside this product scope"]

    intent = str(context.get("intent") or "").strip().casefold()
    intents = {str(value).strip().casefold() for value in scope.intent_keys or []}
    if intents:
        if not intent:
            unknown.append("funding purpose")
        elif intent not in intents:
            return False, ["Funding purpose is outside this product scope"]

    industry = str(context.get("industry_key") or "").strip().casefold()
    # Persisted profiles occasionally include a label beside the code. Read one
    # coherent code rather than concatenating unrelated digits in the label.
    raw_naics = str(context.get("naics_code") or "").strip()
    looks_like_range = bool(re.search(r"\d\s*-\s*\d", raw_naics))
    naics_match = (
        None
        if looks_like_range
        else re.search(r"(?<!\d)(\d{2,6})(?!\d)", raw_naics)
    )
    naics = naics_match.group(1) if naics_match else ""
    industry_keys = {str(value).strip().casefold() for value in scope.industry_keys or []}
    naics_prefixes, invalid_naics_restriction = _expanded_naics_prefixes(
        scope.naics_prefixes or []
    )
    if industry_keys or naics_prefixes or invalid_naics_restriction:
        industry_matched = bool(industry_keys and industry in industry_keys)
        naics_matched = bool(
            naics_prefixes
            and naics
            and any(naics.startswith(prefix) for prefix in naics_prefixes)
        )
        if not industry_matched and not naics_matched:
            missing_dimensions = []
            if invalid_naics_restriction:
                missing_dimensions.append("valid NAICS program scope configuration")
            if industry_keys and not industry:
                missing_dimensions.append("industry")
            if naics_prefixes and not naics:
                missing_dimensions.append("NAICS")
            if missing_dimensions:
                unknown.extend(missing_dimensions)
            else:
                return False, ["Industry is outside this product scope"]

    for key in scope.required_fact_keys or []:
        actual = context.get(str(key))
        if actual is False:
            return False, [f"Required {str(key).replace('_', ' ')} is not present"]
        if actual in (None, "", [], {}):
            unknown.append(str(key).replace("_", " "))

    if unknown:
        return None, [f"Needs {', '.join(dict.fromkeys(unknown))}"]
    return True, []


def _catalog_scope_match(
    scopes: list[FundingProgramScope],
    context: dict[str, Any],
) -> tuple[bool | None, list[str]]:
    relevant = [scope for scope in scopes if scope.vertical == context.get("vertical")
                and getattr(scope, "is_active", True) is not False]
    if not relevant:
        return False, ["Product is not offered for this vertical"]
    exclusion_state, exclusion_reasons = _naics_exclusion_match(relevant, context)
    if exclusion_state is not True:
        return exclusion_state, exclusion_reasons
    outcomes = [_scope_match(scope, context) for scope in relevant]
    matched = next((item for item in outcomes if item[0] is True), None)
    if matched:
        return matched
    unknown = [reason for outcome, reasons in outcomes if outcome is None for reason in reasons]
    if unknown:
        return None, list(dict.fromkeys(unknown))
    return False, [reason for _outcome, reasons in outcomes for reason in reasons]


def _rule_fields(node: Any) -> set[str]:
    if not isinstance(node, dict):
        return set()
    fields = {str(node["field"])} if isinstance(node.get("field"), str) else set()
    for key in ("all", "any"):
        for child in node.get(key) or []:
            fields.update(_rule_fields(child))
    if "not" in node:
        fields.update(_rule_fields(node["not"]))
    return fields


def _context_field(context: dict[str, Any], field: str) -> Any:
    current: Any = context
    for part in field.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


async def published_candidates(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    readiness_metric_overrides: dict[str, float | None] | None = None,
    readiness_metric_sources: dict[str, dict] | None = None,
) -> list[ProgramFitCandidate]:
    context = await profile_fit_context(db, profile)
    # Recalculation can evaluate the current source facts before inserting the
    # next snapshot. Only these two explicit, reviewed margin fields can be
    # overridden; neither a score nor arbitrary context comes from the caller.
    if readiness_metric_overrides is not None:
        for key in ("gross_margin_pct", "net_margin_pct"):
            context[key] = readiness_metric_overrides.get(key)
            supplied = (readiness_metric_sources or {}).get(key)
            context.setdefault("fact_sources", {})[key] = (
                {"verification_status": supplied.get("verification_status", "unknown"),
                 "source_refs": list(supplied.get("source_refs") or [])[:24]}
                if supplied is not None else {
                    "verification_status": "verified" if context[key] is not None else "unknown",
                    "source_refs": [{"kind": "current_reviewed_profitability"}] if context[key] is not None else [],
                }
            )
    fact_sources = context.get("fact_sources") or {}
    file_values = evaluation_values(context, fact_sources)
    intent_outside_lending = context.get("intent_kind") in {"non_lending", "route_out"}

    catalog = await program_catalog.catalog_rows(db)
    scopes = await program_catalog.scopes_by_program(db, [row.id for row in catalog])
    latest = await program_catalog.published_versions_by_program(
        db, [row.id for row in catalog]
    )

    candidates: list[ProgramFitCandidate] = []
    for item in catalog:
        evaluation_context = file_values
        playbook = latest.get(item.id)
        if item.program_key == quidity_catalog.PROGRAM_KEY:
            if playbook is not None and not _apply_quidity_version(context, playbook):
                playbook = None
            evaluation_context = {
                **file_values, "naics_code": context.get("quidity_naics_code"),
                "naics_code_valid": context.get("quidity_naics_valid", False),
                "quidity_working_capital_fit": context.get("quidity_working_capital_fit"),
            }
        scope_state, scope_reasons = _catalog_scope_match(scopes.get(item.id, []), evaluation_context)
        if playbook is None:
            candidates.append(
                ProgramFitCandidate(
                    program_key=item.program_key,
                    program_name=item.name,
                    catalog_id=item.id,
                    public_slug=item.public_slug,
                    eligible=False,
                    recommendation_status="criteria_unavailable",
                    criteria_status="not_published",
                    reasons=["No approved published criteria version is available"],
                    scope_status="matched" if scope_state is True else "unknown" if scope_state is None else "outside_scope",
                )
            )
            continue
        rules_valid = True
        if item.program_key.startswith("arf_"):
            from app.services.arf_channel import program_candidate
            from app.services.program_rules import uses_annual_ebitda

            # Specialist assessment does not evaluate ordinary fit trees. A
            # malformed legacy version must not ignore a configured earnings
            # limit and report the file as eligible.
            if uses_annual_ebitda(playbook.rules):
                candidates.append(ProgramFitCandidate(
                    program_key=item.program_key, program_name=item.name,
                    catalog_id=item.id, public_slug=item.public_slug,
                    playbook_id=playbook.id, playbook_version=playbook.version,
                    eligible=False, recommendation_status="criteria_unavailable", criteria_status="invalid",
                    reasons=["Annual EBITDA rules are not supported by the separately reviewed ARF specialist policy; review the published configuration."],
                    scope_status="matched" if scope_state is True else "unknown" if scope_state is None else "outside_scope",
                    fact_sources={"annual_ebitda": fact_sources.get("annual_ebitda", {})},
                ))
            else:
                candidates.append(await program_candidate(db, profile, item, playbook))
            continue
        try:
            validate_rules(playbook.rules or {})
            has_fit_rule = bool((playbook.rules or {}).get("fit"))
            result = evaluate_rules(playbook.rules or {}, evaluation_context) if has_fit_rule else None
        except ProgramRuleError:
            rules_valid = False
            result = None
            has_fit_rule = False
        rule_state = getattr(result, "state", "pass" if result and result.matched else "fail") if result is not None else "unavailable"
        raw_priority = (playbook.rules or {}).get("priority", 0)
        priority = (
            raw_priority
            if isinstance(raw_priority, int)
            and not isinstance(raw_priority, bool)
            and -10_000 <= raw_priority <= 10_000
            else 0
        )
        missing_fields = [
            field
            for field in sorted(_rule_fields((playbook.rules or {}).get("fit")))
            if _context_field(evaluation_context, field) in (None, "", [], {})
        ]
        scope_fact_fields = {
            str(field) for scope in scopes.get(item.id, [])
            if scope.vertical == context.get("vertical") and getattr(scope, "is_active", True) is not False
            for field in (scope.required_fact_keys or [])
        }
        missing_scope_fields = [field for field in scope_fact_fields
                                if _context_field(evaluation_context, field) in (None, "", [], {})]
        equipment_assessment = (
            equipment_financing.assess_equipment_fit(evaluation_context)
            if item.program_key == equipment_financing.PROGRAM_KEY
            else None
        )
        mca_assessment = (
            mca_refinance_policy.evaluate_fit_context(evaluation_context)
            if item.program_key == "mca_refinance" else None
        )
        intake_mca_policy = context.get("mca_refinance_policy")
        if mca_assessment is not None and isinstance(intake_mca_policy, dict) and intake_mca_policy.get("review_mode") == "manual_review":
            # Preserve a more conservative declared/typed payoff or position
            # count even when another funding source currently asks for less.
            mca_assessment = intake_mca_policy
        mca_blocked = mca_assessment is not None and not mca_assessment["auto_underwriting_allowed"]
        standard_mca_assessment = context.get("mca_funding_policy") if item.program_key == mca_funding_policy.PROGRAM_KEY else None
        staff_review = (playbook.rules or {}).get("review_mode") == "staff_review"
        if intent_outside_lending:
            recommendation_status = "not_eligible"
            reasons = ["Current intake intent is not routed to lending"]
            eligible = False
        elif scope_state is False:
            # Keep out-of-scope published programs visible to authorized staff.
            # They remain ineligible for AI auto-selection, but an operator can
            # deliberately override the screen with a reviewed reason.
            recommendation_status = "not_eligible"
            reasons = scope_reasons or ["Product is outside the current file scope"]
            eligible = False
        elif mca_blocked:
            recommendation_status = "custom_review" if mca_assessment["review_mode"] == "manual_review" else "needs_information"
            reasons = [mca_refinance_policy.message(mca_assessment)]
            eligible = False
            rule_state = "fail" if recommendation_status == "custom_review" else "unknown"
        elif standard_mca_assessment and not standard_mca_assessment["auto_underwriting_allowed"]:
            recommendation_status = standard_mca_assessment["recommendation_status"]
            reasons = standard_mca_assessment["reasons"]
            eligible = False
            rule_state = "fail" if recommendation_status == "not_eligible" else "unknown"
        elif not has_fit_rule or result is None:
            recommendation_status = "criteria_unavailable"
            reasons = [
                f"Published version {playbook.version} has "
                + (
                    "invalid structured fit rules"
                    if not rules_valid
                    else "no structured fit rule"
                )
            ]
            eligible = False
        elif scope_state is None or rule_state == "unknown":
            recommendation_status = "needs_information"
            reasons = [
                *scope_reasons,
                *[f"Needs {field.replace('_', ' ')}" for field in missing_fields],
            ]
            eligible = False
        elif staff_review:
            recommendation_status = "custom_review"
            reasons = [*result.reasons, "Staff must review the business, the use of funds and the proposed terms."]
            eligible = False
        elif result.matched:
            recommendation_status = "recommended"
            reasons = result.reasons
            eligible = True
        elif equipment_assessment and equipment_assessment["recommendation_status"] in {
            "needs_information",
            "custom_review",
        }:
            # A request outside the published Equipment Financing amount
            # range is a routing decision, not an adverse file decision. If
            # any other required fact is still missing, information remains
            # the next step rather than prematurely assigning custom review.
            recommendation_status = equipment_assessment["recommendation_status"]
            reasons = equipment_assessment["needs"] or result.reasons
            eligible = False
        else:
            recommendation_status = "not_eligible"
            reasons = result.reasons
            eligible = False
        if item.program_key == quidity_catalog.PROGRAM_KEY and has_fit_rule and rules_valid:
            reasons = [*context.get("quidity_screen_reasons", []), *reasons]
        preference_score, preference_reasons = (
            evaluate_recommendation_preferences(playbook.rules, evaluation_context)
            if eligible else (0, [])
        )
        candidates.append(
            ProgramFitCandidate(
                program_key=item.program_key,
                program_name=item.name,
                catalog_id=item.id,
                public_slug=item.public_slug,
                playbook_id=playbook.id,
                playbook_version=playbook.version,
                eligible=eligible,
                recommendation_status=recommendation_status,
                criteria_status=(
                    "published" if has_fit_rule and rules_valid else "invalid"
                ),
                fit_score=0 if mca_blocked else round((result.confidence if result else 0) * 100, 2),
                confidence=0 if mca_blocked else result.confidence if result else 0,
                priority=priority,
                preference_score=preference_score,
                preference_reasons=preference_reasons,
                industry_intelligence=context.get("quidity_industry_intelligence") if item.program_key == quidity_catalog.PROGRAM_KEY else None,
                reasons=list(dict.fromkeys([*reasons, *estimate_notes(fact_sources, _rule_fields((playbook.rules or {}).get("fit")))])),
                scope_status="matched" if scope_state is True else "unknown" if scope_state is None else "outside_scope",
                rule_state=rule_state,
                rule_results=[{**row, "observed": (str(row["required"] if row["required"] is not None else row["field"]) in context.get("evidence_available", set())) if row["operator"] == "evidence_available" else _context_field(context, row["field"]),
                               "source_refs": (context.get("evidence_source_refs", {}).get(str(row["required"] if row["required"] is not None else row["field"]), [])) if row["operator"] == "evidence_available" else (fact_sources.get(row["field"]) or {}).get("source_refs", []),
                               "verification_status": (fact_sources.get(row["field"]) or {}).get("verification_status", "profile_input")}
                              for row in (getattr(result, "results", []) if result is not None else [])],
                fact_sources={field: fact_sources[field] for field in (_rule_fields((playbook.rules or {}).get("fit")) | scope_fact_fields) if field in fact_sources},
                evidence_gaps=list(dict.fromkeys([
                    *(["active_mca_count"] if mca_assessment and "active_mca_count_required" in mca_assessment["reason_codes"] else []),
                    *(["requested_amount"] if mca_assessment and "requested_amount_required" in mca_assessment["reason_codes"] else []),
                    *(
                        missing_fields
                        if rule_state == "unknown"
                        or recommendation_status == "needs_information"
                        else []
                    ),
                    *(scope_reasons if scope_state is None else []),
                ])),
                # A person looks at any verdict that rests on a fact nobody reviewed:
                # an estimate, a snapshot figure, the intake's own declaration.
                requires_review=staff_review or item.program_key == quidity_catalog.PROGRAM_KEY or bool(mca_blocked) or any(
                    _context_field(context, field) is not None
                    and (field in FINANCIAL_FIT_FIELDS and (fact_sources.get(field) or {}).get("verification_status") != "verified")
                    for field in [*missing_fields, *(missing_scope_fields if scope_state is None else []),
                                  *_rule_fields((playbook.rules or {}).get("fit"))]
                ),
            )
        )
    rank = {
        "recommended": 0,
        "needs_information": 1,
        "custom_review": 2,
        "criteria_unavailable": 3,
        "not_eligible": 4,
    }
    return sorted(
        candidates,
        key=lambda item: (
            rank[item.recommendation_status],
            -item.preference_score,
            -item.confidence,
            -item.priority,
            item.program_key,
        ),
    )


def _automatic_candidates(
    profile: ApplicationProfile,
    candidates: list[ProgramFitCandidate],
) -> list[ProgramFitCandidate]:
    """Return up to ``AUTO_SELECT_LIMIT`` eligible candidates in ranked order.

    ``published_candidates`` already sorts best-first, so the first eligible
    rows are the ones automatic routing pins. At most one row per program key.
    """
    picked: list[ProgramFitCandidate] = []
    seen: set[str] = set()
    for item in candidates:
        if (getattr(profile, "funding_category", None) == mca_funding_policy.PROGRAM_KEY
                and item.program_key != mca_funding_policy.PROGRAM_KEY):
            continue
        if not item.eligible or item.program_key in seen:
            continue
        seen.add(item.program_key)
        picked.append(item)
        if len(picked) >= AUTO_SELECT_LIMIT:
            break
    return picked


def _automatic_candidate(
    profile: ApplicationProfile,
    candidates: list[ProgramFitCandidate],
) -> ProgramFitCandidate | None:
    picked = _automatic_candidates(profile, candidates)
    return picked[0] if picked else None


async def active_selections(
    db: AsyncSession, profile_id: uuid.UUID
) -> list[ApplicationProgramSelection]:
    return list(
        (
            await db.execute(
                select(ApplicationProgramSelection)
                .where(
                    ApplicationProgramSelection.profile_id == profile_id,
                    ApplicationProgramSelection.removed_at.is_(None),
                )
                .order_by(
                    ApplicationProgramSelection.selected_at, ApplicationProgramSelection.program_key
                )
            )
        )
        .scalars()
        .all()
    )


async def profiles_with_active_selection(
    db: AsyncSession, program_key: str
) -> list[ApplicationProfile]:
    """Load the files still holding this program, so readiness can be refreshed.

    Retiring a program changes what every one of these files should be told.
    Bounding the refresh to the files that actually selected it keeps an admin
    click from fanning out across the whole vertical.
    """

    if not program_key or not hasattr(db, "execute"):
        return []
    return list(
        (
            await db.execute(
                select(ApplicationProfile)
                .join(
                    ApplicationProgramSelection,
                    ApplicationProgramSelection.profile_id == ApplicationProfile.id,
                )
                .where(
                    ApplicationProgramSelection.program_key == program_key,
                    ApplicationProgramSelection.removed_at.is_(None),
                )
                .order_by(ApplicationProfile.id)
            )
        )
        .scalars()
        .unique()
        .all()
    )


async def profile_for_chat_scope(
    db: AsyncSession,
    *,
    bucket_id: uuid.UUID,
    intake_id: uuid.UUID | None = None,
    upload_link_id: uuid.UUID | None = None,
) -> ApplicationProfile | None:
    """Resolve chat context through explicit lineage and reject ambiguous buckets."""
    if intake_id is not None:
        return (
            await db.execute(
                select(ApplicationProfile).where(
                    ApplicationProfile.intake_id == intake_id,
                    ApplicationProfile.primary_bucket_id == bucket_id,
                  ).execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if upload_link_id is not None:
        rows = list(
            (
                await db.execute(
                    select(ApplicationProfile)
                    .join(
                        PublicUnderwritingIntake,
                        PublicUnderwritingIntake.id == ApplicationProfile.intake_id,
                    )
                    .where(
                        ApplicationProfile.primary_bucket_id == bucket_id,
                        PublicUnderwritingIntake.bucket_upload_link_id == upload_link_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(rows) == 1:
            return rows[0]
        if rows:
            return None
    rows = list(
        (
            await db.execute(
                select(ApplicationProfile).where(ApplicationProfile.primary_bucket_id == bucket_id)
            )
        )
        .scalars()
        .all()
    )
    return rows[0] if len(rows) == 1 else None


async def _auto_select(
    db: AsyncSession,
    profile: ApplicationProfile,
    candidates: list[ProgramFitCandidate],
) -> list[ApplicationProgramSelection]:
    active = await active_selections(db, profile.id)
    if active or profile.program_selection_mode != "auto":
        return active
    pinned: list[tuple[ApplicationProgramSelection, ProgramFitCandidate]] = []
    for candidate in _automatic_candidates(profile, candidates):
        if candidate.playbook_id is None or candidate.playbook_version is None:
            continue
        row = ApplicationProgramSelection(
            profile_id=profile.id,
            playbook_id=candidate.playbook_id,
            playbook_version=candidate.playbook_version,
            program_key=candidate.program_key,
            program_name=candidate.program_name,
            source="ai_auto",
            fit_score=candidate.fit_score,
            fit_confidence=candidate.confidence,
            fit_reasons=[*candidate.reasons, *candidate.preference_reasons],
        )
        db.add(row)
        pinned.append((row, candidate))
    if not pinned:
        return []
    await db.flush()
    for row, candidate in pinned:
        await profiles.log_profile_action(
            db,
            profile,
            None,
            "programs.auto_selected",
            f"Pinned {candidate.program_name} version {candidate.playbook_version} from published criteria",
            target_type="application_program",
            target_id=row.id,
            metadata={
                "program_key": candidate.program_key,
                "playbook_id": str(candidate.playbook_id),
                "playbook_version": candidate.playbook_version,
                "fit_confidence": candidate.confidence,
                "preference_score": candidate.preference_score,
                "preference_reasons": candidate.preference_reasons,
            },
        )
    return [row for row, _ in pinned]


_UNAVAILABLE_CRITERIA_REASON = "Criteria were unavailable when selected; remove and reselect this program to adopt corrected published criteria before qualification."


def selection_signature(profile, selections):
    value = {"mode": profile.program_selection_mode, "selections": sorted(
        [(str(item.id), item.program_key, str(item.playbook_id) if item.playbook_id else None,
          item.playbook_version) for item in selections], key=lambda item: item[0])}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def set_programs(
    db: AsyncSession,
    profile: ApplicationProfile,
    payload: ApplicationProgramsPatch,
    user: User,
) -> dict | None:
    # Match readiness's bucket-before-profile lock order. The identity map must
    # also be refreshed after waiting before checking a displayed revision.
    if isinstance(db, AsyncSession):
        with db.no_autoflush:
            if profile.primary_bucket_id is not None:
                await db.execute(select(Bucket.id).where(Bucket.id == profile.primary_bucket_id).with_for_update())
            await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
        await db.refresh(profile, attribute_names=["program_selection_mode", "program_selection_locked_at", "program_selection_locked_by_user_id", "deal_budget", "forecast_fee_points", "forecast_consulting_fee"])
    from app.services.deal_budget import snapshot as budget_snapshot
    before_fee_budget = budget_snapshot(profile)
    active = await active_selections(db, profile.id)
    if payload.expected_selection_signature is not None and payload.expected_selection_signature != selection_signature(profile, active):
        raise HTTPException(409, "Selected programs changed; reload before saving")
    timestamp = now()
    if payload.return_to_ai:
        for selection in active:
            selection.removed_at = timestamp
            selection.removed_by_user_id = user.id
        profile.program_selection_mode = "auto"
        profile.program_selection_locked_at = None
        profile.program_selection_locked_by_user_id = None
        await db.flush()
        selected = await _auto_select(db, profile, await published_candidates(db, profile))
        from app.services.fee_pricing_policy import default_context, seed_default_origination
        keys = [item.program_key for item in selected]
        context = await default_context(db, profile, program_keys=keys) if isinstance(db, AsyncSession) else (None, None)
        changed = seed_default_origination(profile, keys, actor_user_id=user.id, default_percent=context[0], default_program_key=context[1])
        return {"before": before_fee_budget, "after": budget_snapshot(profile)} if changed else None

    wanted = list(dict.fromkeys(key.strip() for key in payload.program_keys if key.strip()))
    if any(key.startswith("arf_") for key in wanted):
        from app.services.arf_channel import require_hosted_permission

        await require_hosted_permission(db)
    candidates = {
        candidate.program_key: candidate for candidate in await published_candidates(db, profile)
    }
    missing = [key for key in wanted if key not in candidates]
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Published program not found: {', '.join(missing)}",
        )
    current = {selection.program_key: selection for selection in active}
    for key, selection in current.items():
        if key not in wanted:
            selection.removed_at = timestamp
            selection.removed_by_user_id = user.id
    for key in wanted:
        candidate = candidates[key]
        if key in current:
            retained = current[key]
            if (retained.playbook_id is None and candidate.playbook_id is not None
                    and candidate.playbook_version is not None
                    and candidate.recommendation_status != "criteria_unavailable"):
                # A subsequent explicit save can adopt the first real criteria;
                # ordinary readiness reads never mutate an unbound choice.
                retained.playbook_id = candidate.playbook_id
                retained.playbook_version = candidate.playbook_version
                retained.needs_scope_review = not candidate.eligible
                retained.fit_score = candidate.fit_score
                retained.fit_confidence = candidate.confidence
                retained.fit_reasons = candidate.reasons
            # An active selection pins an immutable published playbook version.
            # Adding/removing another program must never silently upgrade that
            # retained selection or rewrite its historical requirements.
            continue
        db.add(
            ApplicationProgramSelection(
                profile_id=profile.id,
                playbook_id=candidate.playbook_id,
                playbook_version=candidate.playbook_version,
                program_key=key,
                program_name=candidate.program_name,
                source="operator",
                fit_score=candidate.fit_score,
                fit_confidence=candidate.confidence,
                fit_reasons=[*candidate.reasons, *([_UNAVAILABLE_CRITERIA_REASON]
                    if candidate.recommendation_status == "criteria_unavailable" else [])],
                selected_by_user_id=user.id,
                selected_at=timestamp,
                needs_scope_review=not candidate.eligible,
            )
        )
    profile.program_selection_mode = "manual"
    profile.program_selection_locked_at = timestamp
    profile.program_selection_locked_by_user_id = user.id
    await db.flush()
    from app.services.fee_pricing_policy import default_context, seed_default_origination
    context = await default_context(db, profile, program_keys=wanted) if isinstance(db, AsyncSession) else (None, None)
    changed = seed_default_origination(profile, wanted, actor_user_id=user.id, default_percent=context[0], default_program_key=context[1])
    return {"before": before_fee_budget, "after": budget_snapshot(profile)} if changed else None


def _selection_criteria_blockers(selection, candidate):
    if selection.playbook_id is None or selection.playbook_version is None:
        return ["This program was selected without published criteria. Publish and explicitly select its reviewed criteria before program qualification can complete."]
    if _UNAVAILABLE_CRITERIA_REASON in (getattr(selection, "fit_reasons", None) or []):
        return [_UNAVAILABLE_CRITERIA_REASON]
    if (candidate is not None and candidate.playbook_id == selection.playbook_id
            and candidate.playbook_version == selection.playbook_version
            and candidate.recommendation_status == "criteria_unavailable"):
        return ["Published program criteria are unavailable or invalid; manual selection does not establish eligibility."]
    return []


async def _selection_requirements(
    db: AsyncSession,
    selections: list[ApplicationProgramSelection],
    context: dict[str, Any],
) -> dict[uuid.UUID, list[AICollectionRequirement]]:
    playbook_ids = [item.playbook_id for item in selections if item.playbook_id is not None]
    if not playbook_ids:
        return {}
    rows = list(
        (
            await db.execute(
                select(AICollectionRequirement)
                .where(
                    AICollectionRequirement.playbook_id.in_(
                        playbook_ids
                    )
                )
                .order_by(
                    AICollectionRequirement.display_order, AICollectionRequirement.requirement_key
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[uuid.UUID, list[AICollectionRequirement]] = defaultdict(list)
    for row in rows:
        if _legacy_condition_matches(row.applies_when, context):
            grouped[row.playbook_id].append(row)
    return grouped


async def _policy_requirements(
    db: AsyncSession,
    policies: list[ApplicationEvidencePolicySelection],
    context: dict[str, Any],
) -> dict[uuid.UUID, list[AICollectionRequirement]]:
    if not policies:
        return {}
    rows = list(
        (
            await db.execute(
                select(AICollectionRequirement)
                .where(
                    AICollectionRequirement.playbook_id.in_([item.playbook_id for item in policies])
                )
                .order_by(
                    AICollectionRequirement.display_order,
                    AICollectionRequirement.requirement_key,
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[uuid.UUID, list[AICollectionRequirement]] = defaultdict(list)
    for row in rows:
        if _legacy_condition_matches(row.applies_when, context):
            grouped[row.playbook_id].append(row)
    return grouped


def _legacy_condition_matches(condition: dict | None, context: dict[str, Any]) -> bool:
    if not condition:
        return True
    if any(key in condition for key in ("all", "any", "not", "field", "op")):
        try:
            return evaluate_rules({"fit": condition}, context).matched
        except ProgramRuleError:
            return False
    for key, expected in condition.items():
        actual = context.get(key)
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def _client_visible(requirement: AICollectionRequirement) -> bool:
    return bool({"borrower", "client"}.intersection(set(requirement.visibility or [])))


def _requires_human_verification(requirement: AICollectionRequirement) -> bool:
    return bool(
        getattr(requirement, "verification_required", False)
        or getattr(requirement, "completion_mode", None) == "requires_human_verify"
    )


async def _requested_document(
    db: AsyncSession,
    profile: ApplicationProfile,
    requirement: AICollectionRequirement,
    program_keys: list[str],
    policy_keys: list[str],
) -> BucketRequestedDocument | None:
    from app.services.collection_tasks import collects_file
    if (
        profile.primary_bucket_id is None
        or not _client_visible(requirement)
        or not collects_file(requirement)
    ):
        return None
    # This read model updates asks. Preserve our earlier writes, then replace
    # any identity-cached room row loaded before the readiness locks were held.
    await db.flush()
    if any(key.startswith("arf_") for key in program_keys):
        from app.services.arf_channel import approval_valid, get_configuration
        arf_config = await get_configuration(db)
        canonical_key = getattr(requirement, "canonical_key", None) or requirement.requirement_key
        if (arf_config.intake_mode != "partner_hosted_authorized"
                or not approval_valid(arf_config, "hosted_intake")
                or canonical_key not in (arf_config.permitted_documents or [])):
            return None
    from app.services import form_kinds

    collection_config = getattr(requirement, "collection_config", None) or {}
    form_kind = collection_config.get("form_kind") if getattr(requirement, "requirement_kind", None) == "form" else None
    request_category = form_kinds.slot_category(form_kind, requirement.category)
    # What the client does on this row: sign the form at its end (a configured
    # signature), sign the room's credit authorization, or upload.
    signature = form_kinds.signature_of(collection_config) if form_kind else None
    signature_kind = (
        "signed_form" if signature else SIGNATURE_REQUIREMENTS.get(getattr(requirement, "canonical_key", None) or requirement.requirement_key)
    )
    requested = (
        await db.execute(
            select(BucketRequestedDocument)
            .where(
                BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                BucketRequestedDocument.requirement_key == requirement.requirement_key,
            )
            # A closed ask (an archived room, a merged duplicate) must not
            # shadow the open one carrying the same key.
            .order_by(
                case((BucketRequestedDocument.status == "closed", 1), else_=0),
                BucketRequestedDocument.created_at,
            )
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if requested is None and form_kind in form_kinds.financial_kinds():
        from app.routers.application_profiles import _requested_slot
        requested = await _requested_slot(db, profile, form_kind)
    if requested is None and not collection_config.get("file_request_id"):
        requested = (
            await db.execute(
                select(BucketRequestedDocument)
                .where(
                    BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                    BucketRequestedDocument.name == requirement.label,
                )
                .order_by(BucketRequestedDocument.created_at)
                .limit(1)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if requested is None and form_kind is None:
        requested = await _adopt_room_request(db, profile.primary_bucket_id, requirement)
    if requested is not None and isinstance(db, AsyncSession):
        await db.refresh(requested)
    source = {
        "kind": "program_readiness",
        "program_keys": program_keys,
        "policy_keys": policy_keys,
        "playbook_id": str(requirement.playbook_id),
        "form_kind": form_kind,
        **({"signature": signature} if signature else {}),
    }
    if collection_config.get("file_request_id"):
        source = {"kind": "staff_request", "file_request_id": collection_config["file_request_id"],
                  "collection_config": collection_config}
    if requested is None:
        requested = BucketRequestedDocument(
            bucket_id=profile.primary_bucket_id,
            name=requirement.label,
            category=request_category,
            description=requirement.objective_text or requirement.ai_request_message_template,
            required=requirement.required_level == "required",
            allow_multiple_files=True,
            status="requested",
            is_custom=False,
            requirement_key=requirement.requirement_key,
            requirement_source=source,
            requires_signature=bool(signature_kind),
            signature_kind=signature_kind,
        )
        db.add(requested)
        await db.flush()
    elif _created_by_program_readiness(requested):
        requested.name = requirement.label
        requested.category = request_category
        requested.description = (
            requirement.objective_text or requirement.ai_request_message_template
        )
        requested.required = requirement.required_level == "required"
        requested.allow_multiple_files = True
        requested.requirement_key = requirement.requirement_key
        requested.requirement_source = source
        if signature_kind and requested.status != "uploaded":
            # A signature configured (or a credit authorization) after the row
            # was minted: the row becomes something the client signs.
            requested.requires_signature = True
            requested.signature_kind = signature_kind
        if requested.status == "not_applicable":
            requested.status = "requested"
    else:
        # The room's own ask: seeded by an intake template, typed by the desk,
        # or adopted on an earlier pass. The client has already read its name
        # and the signature flows look it up by that name, so the wording
        # stays; only the link to the requirement is recorded.
        requested.requirement_key = requirement.requirement_key
        requested.requirement_source = {**source, "adopted": True}
        if requested.status == "not_applicable":
            requested.status = "requested"
    return requested


#: Requirements satisfied by signing in the room rather than uploading, keyed
#: to the signature kind the room's own ask carries.
SIGNATURE_REQUIREMENTS: dict[str, str] = {"signed_credit_authorization": "credit_authorization"}


def _created_by_program_readiness(requested: BucketRequestedDocument) -> bool:
    """True for an ask the readiness engine minted itself and may reword freely."""
    source = requested.requirement_source if isinstance(requested.requirement_source, dict) else {}
    return source.get("kind") == "program_readiness" and not source.get("adopted")


def _adoption_classes(requirement: AICollectionRequirement) -> set[str]:
    """What an uploaded document must read as to satisfy ``requirement``.

    The curated map, not the label-derived one: a label such as "Current
    advance terms" also reads as rent (the keyword sits inside "current"), and
    adoption must not pair rows on an accident like that.
    """
    key = getattr(requirement, "canonical_key", None) or requirement.requirement_key
    curated = EXPECTED_CLASSIFICATIONS.get(key)
    return set(curated) if curated else set(_expected_classes(requirement))


def adoptable_room_request(
    candidates: list[BucketRequestedDocument],
    *,
    requirement_key: str,
    expected: set[str],
    file_counts: dict[uuid.UUID, int] | None = None,
) -> BucketRequestedDocument | None:
    """The room's own ask for the same document as ``requirement_key``, if any.

    A signature requirement adopts the row the client signs; a document
    requirement adopts a non-signature row whose name reads as one of the
    expected document types. With several, the row already holding files wins,
    then the oldest.
    """
    signature_kind = SIGNATURE_REQUIREMENTS.get(requirement_key)
    matches: list[BucketRequestedDocument] = []
    for row in candidates:
        if signature_kind:
            if row.requires_signature and row.signature_kind == signature_kind:
                matches.append(row)
            continue
        if row.requires_signature:
            continue
        if classifications_for_requested_doc(row.name, row.category) & expected:
            matches.append(row)
    if not matches:
        return None
    counts = file_counts or {}
    matches.sort(key=lambda row: (-counts.get(row.id, 0), row.created_at or datetime.max.replace(tzinfo=UTC)))
    return matches[0]


async def _adopt_room_request(
    db: AsyncSession, bucket_id: uuid.UUID, requirement: AICollectionRequirement
) -> BucketRequestedDocument | None:
    """Adopt the room's existing ask instead of minting a second one.

    Intake templates seed a checklist the moment a room is born ("Last 6
    months bank statements", "Credit Report Authorization"), and the readiness
    playbook names the same documents differently. Minting a second ask left
    a room with two rows for one document: the client's uploads on the first,
    the application waiting on the second, and the client told to send again
    what they had already sent.
    """
    candidates = list(
        (
            await db.execute(
                select(BucketRequestedDocument)
                .where(
                    BucketRequestedDocument.bucket_id == bucket_id,
                    BucketRequestedDocument.requirement_key.is_(None),
                    BucketRequestedDocument.status.notin_(["closed", "not_applicable"]),
                )
                .order_by(BucketRequestedDocument.created_at)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    if not candidates:
        return None
    file_counts: dict[uuid.UUID, int] = {}
    if len(candidates) > 1:
        rows = (
            await db.execute(
                select(BucketFile.requested_document_id, func.count())
                .where(
                    BucketFile.bucket_id == bucket_id,
                    BucketFile.deleted_at.is_(None),
                    BucketFile.status == "uploaded",
                    BucketFile.requested_document_id.in_([row.id for row in candidates]),
                )
                .group_by(BucketFile.requested_document_id)
            )
        ).all()
        file_counts = {row[0]: int(row[1]) for row in rows}
    key = getattr(requirement, "canonical_key", None) or requirement.requirement_key
    return adoptable_room_request(
        candidates, requirement_key=key, expected=_adoption_classes(requirement), file_counts=file_counts
    )


def _expected_classes(requirement: AICollectionRequirement) -> set[str]:
    config = getattr(requirement, "collection_config", None) or {}
    configured = config.get("evidence_classes")
    if isinstance(configured, list) and configured:
        return {str(value) for value in configured if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", str(value))}
    classes = EXPECTED_CLASSIFICATIONS.get(getattr(requirement, "canonical_key", None) or requirement.requirement_key, set()).union(
        classifications_for_requested_doc(requirement.label, requirement.category)
    )
    if _configured_period_count(requirement, "months"):
        classes.add("bank_statement")
    if _configured_period_count(requirement, "years"):
        classes.add("tax_return")
    return classes


def _required_period_count(key: str, unit: str) -> int | None:
    stem = "business_bank_statements" if unit == "months" else "business_tax_returns"
    match = re.fullmatch(rf"{stem}_(\d{{1,2}})_{unit}", key)
    count = int(match.group(1)) if match else 0
    return count if 1 <= count <= (60 if unit == "months" else 10) else None


def _collection_count(requirement: object, key: str, maximum: int) -> int | None:
    config = getattr(requirement, "collection_config", None) or {}
    value = config.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= maximum else None


def _configured_period_count(requirement: object, unit: str) -> int | None:
    return _collection_count(requirement, f"required_{unit}", 60 if unit == "months" else 10) or _required_period_count(getattr(requirement, "canonical_key", None) or requirement.requirement_key, unit)


def _expiration_days(requirement: object) -> int | None:
    return _collection_count(requirement, "expiration_days", 3650) or getattr(requirement, "expiration_days", None)


def _file_is_expired(requirement: object, file: BucketFile) -> bool:
    days = _expiration_days(requirement)
    created = getattr(file, "created_at", None)
    if not days or not isinstance(created, datetime):
        return False
    created = created if created.tzinfo else created.replace(tzinfo=UTC)
    return created < now() - timedelta(days=days)


def _business_evidence_requirement(key: str) -> bool:
    return bool(key in BUSINESS_ENTITY_REQUIREMENTS or _required_period_count(key, "months")
                or _required_period_count(key, "years"))


def _merged_review_checks(requirements: list[AICollectionRequirement]) -> list[dict[str, Any]]:
    """Preserve all selected/pinned program traits, including same-key differing policies."""
    unique: dict[str, dict[str, Any]] = {}
    for requirement in requirements:
        for check in getattr(requirement, "review_checks", None) or []:
            if isinstance(check, dict):
                unique.setdefault(json.dumps(check, sort_keys=True), dict(check))
        # Instructions are executable review obligations, not decoration. When
        # AI completion is selected, it must satisfy the written objective and
        # completion instructions as well as every individually configured trait.
        if not _requires_human_verification(requirement):
            for field, label in (("objective_text", "Document review objective"),
                                 ("completion_criteria", "Document completion requirements")):
                instructions = str(getattr(requirement, field, "") or "").strip()
                # "Collect Last 6 months business bank statements" names the
                # document; it instructs nothing. Treating it as a check sent
                # every baseline requirement through the grounded page review,
                # which cannot run over six statements, and the file sat at
                # "received" with everything in hand.
                if instructions and not _is_bare_request(instructions, getattr(requirement, "label", None)):
                    for start in range(0, len(instructions), 2000):
                        part = instructions[start:start + 2000]
                        check = {"key": "custom_" + hashlib.sha256(part.encode()).hexdigest()[:20],
                                 "label": label, "instructions": part, "severity": "review"}
                        unique.setdefault(json.dumps(check, sort_keys=True), check)
    return [unique[key] for key in sorted(unique)]


_BARE_REQUEST_WORDS = frozenset({
    "collect", "please", "provide", "upload", "send", "share", "submit", "attach", "the", "your", "a", "an",
    "of", "for", "this", "these", "those", "file", "files", "document", "documents", "latest", "current",
    "copy", "copies", "all", "and", "or", "to", "us", "me", "from", "client", "borrower",
})


_BOILERPLATE_CRITERIA = re.compile(
    r"^\s*a readable [a-z0-9_ ]+ documents? (is|are) linked and verified\.?\s*$", re.IGNORECASE
)


def _is_bare_request(text: str, label: str | None) -> bool:
    """True when ``text`` only asks for the document and instructs nothing.

    The words left after the requirement's own label and the asking words are
    removed are the instruction. None left, no instruction. The generated
    completion criteria ("A readable bank_statement document is linked and
    verified.") restate the validation every file already passes, so they
    count as bare too.
    """
    if _BOILERPLATE_CRITERIA.match(str(text or "")):
        return True
    value = re.sub(r"[^a-z0-9 ]+", " ", str(text or "").casefold())
    if label:
        value = value.replace(re.sub(r"[^a-z0-9 ]+", " ", str(label).casefold()), " ")
    words = [word for word in value.split() if word not in _BARE_REQUEST_WORDS and not word.isdigit()]
    return not words


_CHECKS_NOT_RUN_MARKERS = (
    "exceeds the ai review", "bounded ai document review", "unavailable", "searchable pdf",
    "cannot be quoted reliably", "password protected", "did not return", "could not be retrieved",
)


def _checks_could_not_run(check_assessment: dict[str, Any] | None) -> str | None:
    """The reason the grounded document checks did not run, or None if they did."""
    if not isinstance(check_assessment, dict) or check_assessment.get("status") != "unknown":
        return None
    if check_assessment.get("checks"):
        return None
    reason = str(check_assessment.get("reason") or "")
    lowered = reason.casefold()
    return reason if any(marker in lowered for marker in _CHECKS_NOT_RUN_MARKERS) else None


def _verifiable_without_a_person(requirement: AICollectionRequirement, file: BucketFile, requires_human: bool) -> bool:
    """Whether an accepted file may be verified by the AI alone.

    A certificate the system generated from the client's own signature in the
    room is verified by construction; asking a person to confirm it again is
    a queue, not a control.
    """
    if getattr(file, "source_kind", None) == "generated" and getattr(file, "source_detail", None) == "signed_document":
        return True
    return not _requires_human_verification(requirement) and not requires_human


def _review_checks_fingerprint(checks: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(checks, sort_keys=True).encode()).hexdigest()


def _tax_years(file: BucketFile, analysis: BucketFileAnalysis | None) -> set[str]:
    values = []
    if analysis and isinstance(analysis.analysis, dict):
        facts = analysis.analysis.get("key_facts") or {}
        values.extend(str(facts.get(key) or "") for key in ("tax_year", "year", "period"))
    years: set[str] = set()
    for value in values:
        years.update(re.findall(r"\b(20\d{2})\b", str(value)))
    return years


def _analysis_supports(analysis: BucketFileAnalysis | None) -> set[str]:
    if analysis is None or not isinstance(analysis.analysis, dict):
        return set()
    raw = analysis.analysis.get("baseline_categories_supported") or []
    if not isinstance(raw, list):
        return set()
    return {re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_") for value in raw if value}


def _received_evidence_classes(analysis: Any) -> set[str]:
    """Routing a received upload is separate from accepting its financial facts."""
    if analysis is not None and getattr(analysis, "financial_mapping_pending", False):
        return {str(analysis.classification)} if analysis.classification else set()
    return analysis_classifications(analysis)


def _counted_bank_accounts(profile: ApplicationProfile | None) -> list[str]:
    return list(getattr(profile, "counted_bank_accounts", None) or [])


def _coverage_for_files(
    requirement: AICollectionRequirement,
    files: list[BucketFile],
    analyses: dict[uuid.UUID, BucketFileAnalysis],
    counted_accounts: list[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    from app.services.requirement_collection_completion import tax_eligible_files

    files = tax_eligible_files(requirement, files, analyses)
    expected = _expected_classes(requirement)
    if counted_accounts and _configured_period_count(requirement, "months"):
        # The desk chose which checking accounts count: a statement from
        # another account neither adds a month nor blocks the requirement.
        from app.services.financial_cockpit import bank_file_counted

        files = [
            file
            for file in files
            if bank_file_counted(getattr(analyses.get(file.id), "analysis", None), counted_accounts)
        ]
    expired_ids = [str(file.id) for file in files if _file_is_expired(requirement, file)]
    matched_count = len(files)
    files = [file for file in files if not _file_is_expired(requirement, file)]
    minimum_count = _collection_count(requirement, "minimum_count", 100) or 1
    distinct_count = len({getattr(file, "content_hash", None) or str(file.id) for file in files})
    coverage: dict[str, Any] = {
        "matched_files": matched_count,
        "expired_file_ids": expired_ids,
        "usable_file_count": distinct_count,
        "minimum_count": minimum_count,
        "expected_classifications": sorted(expected),
        "current": distinct_count,
        "required": minimum_count,
        "unit": "documents",
    }
    complete = distinct_count >= minimum_count
    required_months = _configured_period_count(requirement, "months")
    required_years = _configured_period_count(requirement, "years")
    if required_months:
        from app.services.financial_cockpit import selected_bank_months

        months: set[str] = set()
        unknown_period_files = 0
        for file in files:
            file_months: set[str] = set()
            if file.statement_period:
                file_months.add(file.statement_period)
            analysis = analyses.get(file.id)
            file_months.update(
                selected_bank_months(analysis.analysis if analysis else None, counted_accounts)
            )
            if file_months:
                months.update(file_months)
            else:
                unknown_period_files += 1
        config = getattr(requirement, "collection_config", None) or {}
        wanted_months = None
        if config.get("reporting_period") == "last_six_complete_months":
            wanted_months = set(mca_funding_policy.required_statement_months())
            months.intersection_update(wanted_months)
        current = len(months)
        coverage.update(
            {
                "months": sorted(months),
                "unknown_period_files": unknown_period_files,
                "required_months": required_months,
                "current": current,
                "required": required_months,
                "unit": "months",
            }
        )
        complete = current >= required_months
        if wanted_months is not None:
            coverage["missing_months"] = sorted(wanted_months - months)
    elif required_years:
        years: set[str] = set()
        unknown_year_files = 0
        for file in files:
            file_years = _tax_years(file, analyses.get(file.id))
            if file_years:
                years.update(file_years)
            else:
                unknown_year_files += 1
        current = len(years)
        coverage.update(
            {
                "years": sorted(years),
                "unknown_year_files": unknown_year_files,
                "required_years": required_years,
                "current": current,
                "required": required_years,
                "unit": "years",
            }
        )
        complete = current >= required_years
    elif (getattr(requirement, "canonical_key", None) or requirement.requirement_key) == "ytd_p_and_l_balance_sheet":
        classifications = set()
        support_categories: set[str] = set()
        for file in files:
            analysis = analyses.get(file.id)
            classifications.update(_received_evidence_classes(analysis))
            support_categories.update(_analysis_supports(analysis))
        has_profit_and_loss = bool(
            {"current_p_and_l", "profit_and_loss"}.intersection(classifications)
        ) or bool(
            {"current_p_and_l", "profit_and_loss", "p_and_l", "income_statement"}.intersection(
                support_categories
            )
        )
        has_balance_sheet = (
            "balance_sheet" in classifications or "balance_sheet" in support_categories
        )
        current = int(has_profit_and_loss) + int(has_balance_sheet)
        coverage.update(
            {
                "classifications": sorted(value for value in classifications if value),
                "profit_and_loss": has_profit_and_loss,
                "balance_sheet": has_balance_sheet,
                "current": current,
                "required": 2,
                "unit": "document types",
            }
        )
        complete = current >= 2
    complete = complete and distinct_count >= minimum_count
    coverage["complete"] = complete
    return complete, coverage


def _matching_evidence_files(
    requirement: AICollectionRequirement,
    requested: BucketRequestedDocument | None,
    files: list[BucketFile],
    analyses: dict[uuid.UUID, BucketFileAnalysis],
    *,
    preferred_file_ids: set[uuid.UUID] | None = None,
    trust_preferred: bool = False,
) -> tuple[list[BucketFile], bool, dict[str, Any]]:
    expected = _expected_classes(requirement)
    preferred_ids = preferred_file_ids or set()
    explicit = []
    for file in files:
        if not requested or file.requested_document_id != requested.id:
            continue
        # Preserve the borrower's explicit destination. A classifier disagreement
        # creates a review decision; it never silently removes their upload.
        explicit.append(file)
    classified = [
        file
        for file in files
        if not (getattr(requirement, "collection_config", None) or {}).get("explicit_assignment_only")
        if (analysis := analyses.get(file.id))
        and _received_evidence_classes(analysis).intersection(expected)
    ]
    matches = list({file.id: file for file in [*explicit, *classified]}.values())
    if trust_preferred:
        preferred = [file for file in files if file.id in preferred_ids]
        matches = list({file.id: file for file in [*preferred, *matches]}.values())
    matches.sort(
        key=lambda file: (file.id in preferred_ids, file.created_at),
        reverse=True,
    )
    if not matches:
        complete, coverage = _coverage_for_files(requirement, [], analyses)
        return [], complete, coverage
    complete, coverage = _coverage_for_files(requirement, matches, analyses)
    return matches, complete, coverage


def _matching_evidence(
    requirement: AICollectionRequirement,
    requested: BucketRequestedDocument | None,
    files: list[BucketFile],
    analyses: dict[uuid.UUID, BucketFileAnalysis],
    *,
    preferred_file_id: uuid.UUID | None = None,
    trust_preferred: bool = False,
) -> tuple[BucketFile | None, bool, dict[str, Any]]:
    """Compatibility wrapper for callers that only need the primary match."""

    matches, complete, coverage = _matching_evidence_files(
        requirement,
        requested,
        files,
        analyses,
        preferred_file_ids={preferred_file_id} if preferred_file_id else set(),
        trust_preferred=trust_preferred,
    )
    return (matches[0] if matches else None), complete, coverage


def _filename_suggestions(
    requirement: AICollectionRequirement,
    files: list[BucketFile],
    analyses: dict[uuid.UUID, BucketFileAnalysis],
) -> list[BucketFile]:
    """Surface high-signal legacy uploads without silently verifying them."""

    expected = _expected_classes(requirement)
    suggestions: list[BucketFile] = []
    for file in files:
        analysis = analyses.get(file.id)
        if analysis and analysis.status == "completed" and analysis.classification:
            continue
        if filename_evidence_classification(file.file_name) in expected:
            suggestions.append(file)
    return suggestions


async def _sync_requirement_evidence(
    db: AsyncSession,
    state: ApplicationRequirementState,
    inventory: dict[uuid.UUID, BucketFile],
    desired_sources: dict[uuid.UUID, str],
    *,
    prune_automatic: bool = False,
) -> list[ApplicationRequirementEvidence]:
    await db.flush()
    rows = list(
        (
            await db.execute(
                select(ApplicationRequirementEvidence).where(
                    ApplicationRequirementEvidence.requirement_state_id == state.id
                ).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    active = {row.file_id: row for row in rows if row.removed_at is None}
    excluded = {
        row.file_id
        for row in rows
        if row.removed_at is not None and row.removed_by_user_id is not None
    }
    timestamp = now()
    for file_id, row in list(active.items()):
        if file_id not in inventory or (
            (row.source == "filename_suggestion" or prune_automatic) and file_id not in desired_sources
        ):
            row.removed_at = timestamp
            row.reason = "Evidence no longer matches this requirement"
            active.pop(file_id)
    for file_id, source in desired_sources.items():
        if file_id in excluded and file_id not in active:
            continue
        row = active.get(file_id)
        if row is None:
            row = ApplicationRequirementEvidence(
                requirement_state_id=state.id,
                file_id=file_id,
                source=source,
                linked_at=timestamp,
                provenance={"source": source},
            )
            db.add(row)
            active[file_id] = row
        elif row.source == "filename_suggestion" and source == "automatic":
            row.source = "automatic"
            row.provenance = {"source": source}
    await db.flush()
    return sorted(
        active.values(),
        key=lambda row: inventory[row.file_id].created_at,
        reverse=True,
    )


_ENTITY_SUFFIXES = {
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "llc",
    "llp",
    "lp",
    "ltd",
    "limited",
    "pllc",
}
def _entity_words(value: object) -> tuple[str, ...]:
    text = str(value or "").casefold().replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", text)
    while words and words[-1] in _ENTITY_SUFFIXES:
        words.pop()
    return tuple(words)


def _normalized_entity(value: object) -> str:
    # A conjunction does not distinguish ``A & B`` from ``A and B`` for the
    # historical normalized representation.
    words = (word for word in _entity_words(value) if word != "and")
    return "".join(words)


def _entities_match(expected: object, observed: object) -> bool:
    """Match exact names after punctuation and legal-suffix normalization."""

    expected_words = _entity_words(expected)
    observed_words = _entity_words(observed)
    return bool(expected_words and expected_words == observed_words)


def _plausible_entity_expansion(expected: object, observed: object) -> bool:
    """Return whether ``observed`` could be a longer legal/DBA rendering.

    This is only a candidate gate. It never accepts evidence on its own; the
    same longer name must also be independently present in two document types.
    Keeping the full intake name as an exact prefix avoids fuzzy matches such
    as ``Amazing Sample Auto Sales`` or ``Sample Auto Repair``.
    """

    expected_words = _entity_words(expected)
    observed_words = _entity_words(observed)
    added_words = observed_words[len(expected_words) :]
    return (
        len(expected_words) >= 3
        and observed_words[: len(expected_words)] == expected_words
        and added_words in {("and", "service"), ("and", "services")}
    )


def _corroborated_entity_aliases(
    expected_entity: object, analyses: list[BucketFileAnalysis]
) -> set[str]:
    """Find longer entity names corroborated across independent document types."""

    candidates: dict[str, dict[str, set[str]]] = {}
    for analysis in analyses:
        if (
            analysis.status != "completed"
            or str(analysis.confidence or "").casefold() != "high"
        ):
            continue
        observed = _analysis_business_entity(analysis)
        if not _plausible_entity_expansion(expected_entity, observed):
            continue
        normalized = _normalized_entity(observed)
        candidate = candidates.setdefault(
            normalized, {"documents": set(), "classifications": set()}
        )
        candidate["documents"].add(
            str(analysis.content_hash or getattr(analysis, "id", ""))
        )
        candidate["classifications"].add(str(analysis.classification or ""))

    return {
        normalized
        for normalized, evidence in candidates.items()
        if len(evidence["documents"]) >= 2
        and len(evidence["classifications"] - {""}) >= 2
    }


async def _accepted_entity_aliases(
    db: AsyncSession, profile_id: uuid.UUID, associations: dict | None = None
) -> set[str]:
    """Return legal names an underwriter explicitly accepted for this file.

    This is the safe system-wide escape hatch for DBA/legal-name variations
    that do not fit a narrowly proven automatic pattern. It avoids fuzzy name
    matching while letting one reviewed identity decision reconcile every
    document that carries that same legal name.
    """
    rows = list(
        (
            await db.execute(
                select(ApplicationExtractedFact).where(
                    ApplicationExtractedFact.profile_id == profile_id,
                    ApplicationExtractedFact.field_key.in_(
                        canonical_field_aliases("legal_entity_name")
                    ),
                    ApplicationExtractedFact.status == "accepted",
                )
            )
        )
        .scalars()
        .all()
    )
    aliases = set()
    for row in rows:
        from app.services.document_associations import source_excluded

        source_file_id = getattr(row, "source_file_id", None)
        association = (associations or {}).get(str(source_file_id))
        if source_file_id is not None and associations is not None and (not association or source_excluded(association)
                or str(getattr(row, "source_analysis_id", None)) != association.get("analysis_id")):
            continue
        value = row.value.get("value") if isinstance(row.value, dict) else row.value
        normalized = _normalized_entity(value or row.normalized_value)
        if normalized:
            aliases.add(normalized)
    return aliases


def _evidence_decision_context_key(
    *,
    link_id: object,
    content_hash: str,
    analysis_version: int,
    criteria_version: int,
    analyzed_at: str,
    expected_entity: object,
    duplicate_content: bool,
    corroborated_entities: set[str],
    review_checks: list[dict[str, Any]] | None = None,
    check_assessment: dict[str, Any] | None = None,
    requires_human: bool = False,
    identity_association_stamp: str | None = None,
) -> str:
    """Fingerprint every input that can change an automatic decision."""

    corroboration = ",".join(sorted(corroborated_entities)) or "none"
    raw_key = ":".join(
        (
            AI_EVIDENCE_DECISION_ALGORITHM,
            str(link_id),
            content_hash,
            str(analysis_version),
            str(criteria_version),
            analyzed_at,
            " ".join(_entity_words(expected_entity)) or "none",
            "duplicate" if duplicate_content else "original",
            corroboration,
            json.dumps(review_checks or [], sort_keys=True),
            json.dumps(check_assessment or {}, sort_keys=True),
            str(requires_human),
            identity_association_stamp or "unreviewed-association",
        )
    )
    return hashlib.sha256(raw_key.encode()).hexdigest()


def _evidence_decision_transition_key(
    context_key: str, supersedes_decision_id: object | None
) -> str:
    """Identify one append-only transition into a decision context.

    Including the superseded head makes A→B→A append a new A row instead of
    reusing the older historical A row. Repeating the current A is handled by
    its context-key prefix and creates nothing.
    """

    predecessor = str(supersedes_decision_id or "root")
    transition = hashlib.sha256(predecessor.encode()).hexdigest()[:32]
    return f"{context_key}:{transition}"


def _analysis_fact(analysis: BucketFileAnalysis | None, key: str) -> object | None:
    if analysis is None or not isinstance(analysis.analysis, dict):
        return None
    profile_facts = analysis.analysis.get("profile_facts")
    if not isinstance(profile_facts, dict):
        return None
    value = profile_facts.get(key)
    return value.get("value") if isinstance(value, dict) else value


def _analysis_business_entity(analysis: BucketFileAnalysis | None) -> object | None:
    from app.services.document_associations import observed_names

    return next(iter(observed_names(analysis)), None)


def _entity_identity_warning(
    analysis: BucketFileAnalysis | None,
    expected_entity: str | None,
    corroborated_entities: set[str] | None = None,
    identity_association: dict | None = None,
) -> dict[str, Any] | None:
    """Separate documentary usability from an unconfirmed file association.

    This does not declare differently named businesses to be the same entity.
    The exact observed name is retained for review; numerical aggregation must
    still respect source, entity, period, basis and currency boundaries.
    """
    if identity_association and identity_association.get("status") == "accepted":
        return None
    if (
        analysis is None
        or not _normalized_entity(expected_entity)
        or getattr(analysis, "status", None) != "completed"
    ):
        return None
    observed = _analysis_business_entity(analysis)
    found_entity = _normalized_entity(observed)
    if not found_entity:
        code = "entity_unconfirmed_warning"
        message = (
            "Entity name was not established from this document. Usable evidence is retained; "
            "staff should confirm its association before relying on it for a lender decision."
        )
    elif (
        not _entities_match(expected_entity, observed)
        and found_entity not in (corroborated_entities or set())
    ):
        code = "entity_mismatch_warning"
        message = (
            f"Entity-name mismatch: this document names {observed}, while the file names "
            f"{expected_entity}. Usable evidence is retained; staff should confirm the association. "
            "Do not combine these figures with another entity's financial results."
        )
    else:
        return None
    return {
        "code": code,
        "severity": "warning",
        "expected_entity": expected_entity,
        "observed_entity": str(observed) if observed is not None else None,
        "association_review_required": True,
        "blocks_document_acceptance": False,
        "message": message,
    }


def _blocking_analysis_text(analysis: BucketFileAnalysis) -> str:
    detail = analysis.analysis if isinstance(analysis.analysis, dict) else {}
    values = [*(detail.get("limitations") or []), *(detail.get("red_flags") or [])]
    return " ".join(str(value).casefold() for value in values)


def _automatic_evidence_decision(
    *,
    requirement: AICollectionRequirement,
    file: BucketFile,
    analysis: BucketFileAnalysis | None,
    expected_entity: str | None,
    duplicate_content: bool,
    corroborated_entities: set[str] | None = None,
    review_checks: list[dict[str, Any]] | None = None,
    check_assessment: dict[str, Any] | None = None,
    requires_human: bool = False,
    identity_association: dict | None = None,
) -> tuple[str, str, str, str | None]:
    from app.services.document_associations import source_excluded

    if source_excluded(identity_association):
        return ("rejected" if identity_association["status"] == "denied" else "needs_more",
                "entity_association_denied" if identity_association["status"] == "denied" else "entity_association_stale",
                "Staff denied this document's association with this application. Its figures and coverage are excluded here; the source file is retained."
                if identity_association["status"] == "denied" else "A prior business-association decision does not cover this current document, analysis or application owner. Review its association again.",
                analysis.confidence if analysis else None)
    if duplicate_content:
        return (
            "needs_more",
            "duplicate",
            "An identical active copy is already linked and contributes coverage only once.",
            analysis.confidence if analysis else None,
        )
    if analysis is None or analysis.status in {"pending", "running"}:
        if analysis is not None and getattr(analysis, "financial_mapping_pending", False):
            return (
                "processing", "financial_mapping_pending",
                "This upload is received and waiting for staff review and filing.",
                analysis.confidence,
            )
        return (
            "processing",
            "analysis_pending",
            "AI extraction and document validation are still running.",
            analysis.confidence if analysis else None,
        )
    if analysis.status == "failed":
        return (
            "needs_more",
            "analysis_failed",
            analysis.error or "AI document analysis failed and can be retried.",
            analysis.confidence,
        )
    if analysis.status == "skipped":
        if analysis.skip_reason == "zip_parent_archive":
            return (
                "needs_more",
                "archive_container",
                "The ZIP container does not count as evidence; its extracted files are reviewed individually.",
                analysis.confidence,
            )
        if analysis.skip_reason == "password_protected":
            return (
                "needs_more",
                "password_protected",
                analysis.skip_detail
                or "This PDF requires a password. Ask for an unlocked copy.",
                analysis.confidence,
            )
        return (
            "needs_more",
            "analysis_unavailable",
            analysis.skip_detail or "Automatic analysis is unavailable. The uploaded file is retained for staff review.",
            analysis.confidence,
        )
    if file.content_hash and analysis.content_hash != file.content_hash:
        return (
            "processing",
            "analysis_stale",
            "The file changed and its current content is being analyzed.",
            analysis.confidence,
        )

    if _file_is_expired(requirement, file):
        return (
            "needs_more", "stale", "This document is older than the configured freshness requirement. It is retained while a current copy is collected.", analysis.confidence,
        )

    expected = _expected_classes(requirement)
    classification = str(analysis.classification or "")
    if classification == "unreadable":
        return (
            "needs_more",
            "unreadable",
            "The document is not readable enough to support this requirement.",
            analysis.confidence,
        )
    proceeds_support = (getattr(requirement, "canonical_key", None) or requirement.requirement_key) == "use_of_proceeds"
    if not expected and not proceeds_support:
        return (
            "needs_more",
            "criteria_unavailable",
            "Published criteria do not define an automatic document classification for this requirement.",
            analysis.confidence,
        )
    if expected and not analysis_classifications(analysis).intersection(expected):
        return (
            "needs_more",
            "wrong_document",
            f"Possible different document ({classification or 'unconfirmed type'}). The file remains linked for staff to review or reassign.",
            analysis.confidence,
        )
    if expected and classification_confidence(analysis, expected) != "high":
        return (
            "needs_more",
            "low_confidence",
            "The document type could not be validated with high confidence.",
            analysis.confidence,
        )

    identity_warning = _entity_identity_warning(analysis, expected_entity, corroborated_entities, identity_association)

    blocking_text = _blocking_analysis_text(analysis)
    if any(
        token in blocking_text
        for token in ("tamper", "altered", "fraud", "illegible", "unreadable")
    ):
        return (
            "needs_more",
            "integrity_or_readability",
            "AI flagged a possible integrity or readability issue. The file is retained for staff review.",
            analysis.confidence,
        )
    if any(
        token in blocking_text
        for token in ("missing page", "pages missing", "incomplete", "cut off", "partial document")
    ):
        return (
            "needs_more",
            "incomplete",
            "The document appears incomplete and does not yet support full evidence coverage.",
            analysis.confidence,
        )

    if _configured_period_count(requirement, "months"):
        months = statement_months_from_analysis(analysis.analysis)
        if file.statement_period:
            months.add(file.statement_period)
        if not months:
            return (
                "needs_more",
                "wrong_period",
                "AI could not establish the statement month, so this file cannot increase coverage.",
                analysis.confidence,
            )
    if _configured_period_count(requirement, "years") and not _tax_years(
        file, analysis
    ):
        return (
            "needs_more",
            "wrong_period",
            "AI could not establish the tax year, so this file cannot increase coverage.",
            analysis.confidence,
        )
    if proceeds_support and not expected:
        return (
            "needs_more", "document_review_pending",
            "Explicitly linked proceeds support requires staff review against the current allocation and program conditions.",
            analysis.confidence,
        )
    if review_checks or getattr(requirement, "review_checks", None):
        if requires_human or _requires_human_verification(requirement):
            return (
                "needs_more", "document_review_pending",
                "Published documentary checks explicitly require staff verification.",
                analysis.confidence,
            )
        if check_assessment and check_assessment.get("status") == "pass":
            return (
                "accepted", identity_warning["code"] if identity_warning else "document_checks_passed",
                "AI verified every published documentary check against source pages. "
                "This is evidence verification, not financing approval."
                + (" " + identity_warning["message"] if identity_warning else ""), analysis.confidence,
            )
        if check_assessment and check_assessment.get("status") == "blocked":
            return (
                "rejected", "document_check_failed",
                "A published do-not-accept check failed; review the grounded findings and source pages.",
                analysis.confidence,
            )
        not_run = _checks_could_not_run(check_assessment)
        if not_run:
            # The file itself passed: right type, right business, right period,
            # read with high confidence. The grounded checks could not run on
            # this evidence; that is a note for a person, not a reason to keep
            # asking the client. A person can still override.
            return (
                "accepted", identity_warning["code"] if identity_warning else "checks_not_run",
                "Accepted on file validation (document type, business and period). The published document "
                f"checks could not run on this evidence: {not_run.rstrip('.')}. A person can override."
                + (" " + identity_warning["message"] if identity_warning else ""), analysis.confidence,
            )
        return (
            "needs_more", "document_review_pending",
            str((check_assessment or {}).get("reason") or
                "Document identity, type, and period were checked. Run AI review to verify every "
                "published documentary check with source-page references; readable alone is not a pass."),
            analysis.confidence,
        )
    return (
        "accepted",
        identity_warning["code"] if identity_warning else "validated",
        "AI validated the document type, readable content, and applicable period."
        + (" " + identity_warning["message"] if identity_warning else ""),
        analysis.confidence,
    )


def _evidence_shadow_comparison(
    requirement: AICollectionRequirement,
    file: BucketFile,
    analysis: BucketFileAnalysis | None,
    duplicate: bool,
    proposed: tuple[str, str],
) -> dict[str, Any] | None:
    """Compare the changed legacy rules locally, without another provider call.

    The comparison never changes ingestion, links, manual decisions or the
    proposed result. Only the primary-label/filename/strict-rejection rules that
    changed in v5 are replayed; all unchanged documentary checks reuse proposed.
    """
    if get_settings().evidence_decision_mode != "shadow":
        return None
    legacy = proposed
    if duplicate:
        legacy = ("rejected", "duplicate")
    elif analysis is not None:
        status = analysis.status
        expected = _expected_classes(requirement)
        if status == "failed":
            legacy = ("failed", "analysis_failed")
        elif status == "skipped" and analysis.skip_reason != "zip_parent_archive":
            legacy = ("rejected", "password_protected" if analysis.skip_reason == "password_protected" else "unreadable")
        elif status == "completed" and proposed[1] != "analysis_stale":
            if analysis.classification == "unreadable":
                legacy = ("rejected", "unreadable")
            elif expected and analysis.classification not in expected:
                legacy = ("rejected", "wrong_document")
            elif str(analysis.confidence or "").casefold() != "high":
                legacy = ("needs_more", "low_confidence")
            elif proposed[1] == "integrity_or_readability":
                legacy = ("rejected", "integrity_or_readability")
            elif proposed[1] == "wrong_period" and (
                (_required_period_count(requirement.requirement_key, "months") and statement_months_from_filename(file.file_name))
                or (_required_period_count(requirement.requirement_key, "years") and re.search(r"\b20\d{2}\b", file.file_name))
            ):
                legacy = ("accepted", "validated")
    return {
        "mode": "shadow", "legacy_policy": "ai-evidence-v4-numbers-first",
        "proposed_policy": AI_EVIDENCE_DECISION_ALGORITHM,
        "legacy_decision": legacy[0], "legacy_reason": legacy[1],
        "proposed_decision": proposed[0], "proposed_reason": proposed[1],
        "changed": legacy != proposed,
    }


def _evidence_analysis_details(file: Any, analysis: Any, decision: Any = None) -> dict[str, str | None]:
    """Expose recognition confidence without borrowing another reading's facts.

    A high-confidence contract classification can still be a low-confidence
    match for a complete debt schedule. Do not conflate the two confidences or
    combine a stale requirement decision with a replacement file's analysis.
    """
    unknown = {"detected_classification": None, "analysis_confidence": None}
    if (analysis is None or getattr(analysis, "status", None) != "completed"
            or getattr(analysis, "bucket_file_id", None) != file.id
            or not getattr(file, "content_hash", None)
            or getattr(analysis, "content_hash", None) != file.content_hash):
        return unknown
    if decision is not None:
        analysis_id = getattr(decision, "analysis_id", None)
        content_hash = getattr(decision, "content_hash", None)
        analysis_version = getattr(decision, "analysis_version", None)
        if ((analysis_id is not None and analysis_id != analysis.id)
                or (content_hash is not None and content_hash != analysis.content_hash)
                or (analysis_version is not None and analysis_version != analysis.analysis_version)
                or (analysis_id is None and not (content_hash and analysis_version is not None))):
            return unknown
    return {"detected_classification": getattr(analysis, "classification", None),
            "analysis_confidence": getattr(analysis, "confidence", None)}


async def _latest_evidence_decisions(
    db: AsyncSession,
    links: list[ApplicationRequirementEvidence],
) -> dict[uuid.UUID, ApplicationRequirementEvidenceDecision]:
    if not links:
        return {}
    rows = list(
        (
            await db.execute(
                select(ApplicationRequirementEvidenceDecision)
                .where(
                    ApplicationRequirementEvidenceDecision.requirement_evidence_id.in_(
                        [link.id for link in links]
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    latest: dict[uuid.UUID, ApplicationRequirementEvidenceDecision] = {}
    by_link: dict[uuid.UUID, list[ApplicationRequirementEvidenceDecision]] = {}
    for row in rows:
        by_link.setdefault(row.requirement_evidence_id, []).append(row)
    for link_id, decisions in by_link.items():
        superseded = {
            row.supersedes_decision_id
            for row in decisions
            if row.supersedes_decision_id is not None
        }
        heads = [row for row in decisions if row.id not in superseded]
        candidates = heads or decisions
        # A normal append-only chain has exactly one head. The fallback handles
        # legacy/concurrent branches: newest transaction wins, with an explicit
        # staff override winning an equal-timestamp tie instead of random UUID
        # ordering deciding whether the override is honored.
        latest[link_id] = max(
            candidates,
            key=lambda row: (
                str(row.created_at or ""),
                1 if row.actor_kind == "staff" else 0,
                str(row.id),
            ),
        )
    return latest


async def _reconcile_evidence_decisions(
    db: AsyncSession,
    *,
    requirement: AICollectionRequirement,
    links: list[ApplicationRequirementEvidence],
    inventory: dict[uuid.UUID, BucketFile],
    analyses: dict[uuid.UUID, BucketFileAnalysis],
    expected_entity: str | None,
    corroborated_entities: set[str],
    criteria_version: int,
    review_checks: list[dict[str, Any]] | None = None,
    review_policy_changed: bool = False,
    check_assessment: dict[str, Any] | None = None,
    requires_human: bool = False,
    associations: dict | None = None,
    collection_review_current: bool = False,
) -> dict[uuid.UUID, ApplicationRequirementEvidenceDecision]:
    latest = await _latest_evidence_decisions(db, links)
    seen_hashes: set[str] = set()
    timestamp = now()
    effective: dict[uuid.UUID, ApplicationRequirementEvidenceDecision] = {}
    for link in links:
        file = inventory[link.file_id]
        analysis = analyses.get(file.id)
        content_hash = (
            file.content_hash
            or (analysis.content_hash if analysis else None)
            or hashlib.sha256(f"pending:{file.id}".encode()).hexdigest()
        )
        duplicate = content_hash in seen_hashes
        seen_hashes.add(content_hash)
        current = latest.get(link.id)
        association = (associations or {}).get(str(file.id))
        prior_association_stamp = (getattr(link, "provenance", None) or {}).get("identity_association_stamp")
        association_changed = bool(association and (association.get("history") or association.get("status") == "stale")
                                   and prior_association_stamp != association["association_stamp"])
        unrelated_staff_rejection = bool(current and current.actor_kind == "staff" and current.decision != "accepted"
            and getattr(current, "reason_code", None) not in {"wrong_entity", "entity_mismatch", "entity_unconfirmed", "entity_mismatch_warning", "entity_unconfirmed_warning", "entity_association_denied", "entity_association_stale"})
        analysis_version = analysis.analysis_version if analysis else 0
        identity_warning = (
            _entity_identity_warning(analysis, expected_entity, corroborated_entities, association)
            if analysis is not None and getattr(analysis, "content_hash", None) == file.content_hash
            else None
        )
        link.provenance = {
            **(getattr(link, "provenance", None) or {}),
            "entity_identity_warning": identity_warning,
            "identity_association_stamp": association.get("association_stamp") if association else None,
        }
        retained_staff_review = (
            current is not None
            and not getattr(analysis, "financial_mapping_pending", False)
            and current.actor_kind == "staff"
            and (not association_changed or unrelated_staff_rejection)
            and not (association and association.get("status") in {"denied", "stale"})
            and current.content_hash == content_hash
            and current.analysis_version == analysis_version
            and (not review_policy_changed or collection_review_current and current.reason_code == "staff_collection_complete")
            and (not review_checks or getattr(current, "policy_version", None) == criteria_version
                 or collection_review_current and current.reason_code == "staff_collection_complete")
        )
        if retained_staff_review:
            effective[link.id] = current
        else:
            decision, reason_code, explanation, confidence = _automatic_evidence_decision(
                requirement=requirement,
                file=file,
                analysis=analysis,
                expected_entity=expected_entity,
                duplicate_content=duplicate,
                corroborated_entities=corroborated_entities,
                review_checks=review_checks,
                check_assessment=check_assessment,
                requires_human=requires_human,
                identity_association=association,
            )
            context_key = _evidence_decision_context_key(
                link_id=link.id,
                content_hash=content_hash,
                analysis_version=analysis_version,
                criteria_version=criteria_version,
                analyzed_at=(
                    analysis.analyzed_at.isoformat()
                    if analysis and analysis.analyzed_at
                    else "pending"
                ),
                expected_entity=expected_entity,
                duplicate_content=duplicate,
                corroborated_entities=corroborated_entities,
                review_checks=review_checks,
                check_assessment=check_assessment,
                requires_human=requires_human,
                identity_association_stamp=association.get("association_stamp") if association else None,
            )
            if (
                current is not None
                and current.actor_kind == "ai"
                and current.idempotency_key.startswith(f"{context_key}:")
            ):
                row = current
            else:
                idempotency_key = _evidence_decision_transition_key(
                    context_key, current.id if current else None
                )
                row = (
                    await db.execute(
                        select(ApplicationRequirementEvidenceDecision).where(
                            ApplicationRequirementEvidenceDecision.idempotency_key
                            == idempotency_key
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = ApplicationRequirementEvidenceDecision(
                        requirement_evidence_id=link.id,
                        analysis_id=analysis.id if analysis else None,
                        content_hash=content_hash,
                        analysis_version=analysis_version,
                        policy_version=criteria_version,
                        decision=decision,
                        reason_code=reason_code,
                        explanation=explanation,
                        confidence=confidence,
                        actor_kind="ai",
                        supersedes_decision_id=current.id if current else None,
                        idempotency_key=idempotency_key,
                        audit_context=_evidence_shadow_comparison(
                            requirement, file, analysis, duplicate, (decision, reason_code)
                        ),
                    )
                    db.add(row)
            effective[link.id] = row

        accepted = effective[link.id].decision == "accepted"
        can_auto_verify = accepted and _verifiable_without_a_person(requirement, file, requires_human)
        newer_evidence = any(
            isinstance(value, datetime) and isinstance(link.verified_at, datetime)
            and (value.replace(tzinfo=UTC) if value.tzinfo is None else value)
            > (link.verified_at.replace(tzinfo=UTC) if link.verified_at.tzinfo is None else link.verified_at)
            for value in (getattr(analysis, "analyzed_at", None), getattr(file, "created_at", None))
        )
        changed_evidence = association_changed or bool(getattr(analysis, "financial_mapping_pending", False)) or bool(current and (
            current.content_hash != content_hash or current.analysis_version != analysis_version
        )) or newer_evidence
        if (link.verified_by_user_id is not None and not retained_staff_review
                and (review_policy_changed or changed_evidence
                     or (current is not None and current.actor_kind == "staff"))):
            # Legacy Verify stored timestamps without a decision. Preserve old
            # unchanged staff work, but discard it when content/analysis or the
            # review policy demonstrably changed. All new Verify operations are
            # bound to an immutable content/policy decision below.
            link.verified_at = None
            link.verified_by_user_id = None
            link.reason = effective[link.id].explanation
        if can_auto_verify and link.verified_at is None:
            link.verified_at = timestamp
            link.verified_by_user_id = None
            link.reason = "Accepted by AI evidence review"
        elif (
            not can_auto_verify
            and link.verified_at is not None
            and ((link.verified_by_user_id is None and link.reason == "Accepted by AI evidence review")
                 or review_policy_changed and not retained_staff_review
                 or (current is not None and current.actor_kind == "staff" and not retained_staff_review))
        ):
            link.verified_at = None
            link.verified_by_user_id = None
            link.reason = effective[link.id].explanation
    await db.flush()
    return effective


async def _materialize_requirements(
    db: AsyncSession,
    profile: ApplicationProfile,
    selections: list[ApplicationProgramSelection],
    grouped: dict[uuid.UUID, list[AICollectionRequirement]],
    policies: list[ApplicationEvidencePolicySelection],
    grouped_policies: dict[uuid.UUID, list[AICollectionRequirement]],
    extra_requirements: list[requirement_library.ExtraDefinition] | None = None,
) -> tuple[list[ApplicationRequirementState], dict[uuid.UUID, list[str]]]:
    from app.services import collection_tasks

    await db.flush()
    files, analyses, _classifications = await _evidence_inventory(db, profile, include_pending_financial=True, refresh=True)
    inventory = {file.id: file for file in files}
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True) if profile.intake_id else None
    )
    expected_entity = intake.business_name if intake else None
    from app.services import document_associations

    if expected_entity is None:
        expected_entity = await document_associations.expected_business(db, profile)
    associations = await document_associations.load_context(db, profile, files, analyses, expected_entity=expected_entity)
    corroborated_entities = _corroborated_entity_aliases(
        expected_entity, [analysis for file_id, analysis in analyses.items() if not document_associations.source_excluded(associations.get(str(file_id)))]
    )
    corroborated_entities.update(await _accepted_entity_aliases(db, profile.id, associations))
    criteria_versions = {
        item.playbook_id: item.playbook_version for item in [*selections, *policies] if item.playbook_id is not None
    }
    # Requirements the desk added to this file keep the version of the playbook
    # they were copied from; a program's own pinned version wins a shared playbook.
    for extra in extra_requirements or []:
        criteria_versions.setdefault(extra.requirement.playbook_id, extra.version)
    extra_by_key = {extra.requirement.requirement_key: extra for extra in extra_requirements or []
                    if extra.entry.get("source_policy_key") != "coverage_plan"}
    existing = {
        item.requirement_key: item
        for item in (
            await db.execute(
                select(ApplicationRequirementState).where(
                    ApplicationRequirementState.profile_id == profile.id
                ).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    }
    from app.services import requirement_collection_receipts

    await requirement_collection_receipts.hydrate(db, profile, list(existing.values()))
    await requirement_lifecycle.reconcile(db, profile, list(existing.values()))
    existing = {state.requirement_key: state for state in existing.values()}
    responses = await collection_tasks.latest_responses(db, profile.id)
    merged: dict[str, dict[str, Any]] = {}
    per_selection: dict[uuid.UUID, list[str]] = defaultdict(list)

    def merge_requirement(
        requirement: AICollectionRequirement,
        *,
        program_key: str | None = None,
        policy_key: str | None = None,
    ) -> None:
        current = merged.get(requirement.requirement_key)
        if current is None:
            current = {
                "requirement": requirement,
                "program_keys": set(),
                "policy_keys": set(),
                "definitions": [],
            }
            merged[requirement.requirement_key] = current
        elif (
            LEVEL_RANK.get(requirement.required_level, 0),
            _requires_human_verification(requirement),
        ) > (
            LEVEL_RANK.get(current["requirement"].required_level, 0),
            _requires_human_verification(current["requirement"]),
        ):
            current["requirement"] = requirement
        if program_key:
            current["program_keys"].add(program_key)
        if policy_key:
            current["policy_keys"].add(policy_key)
        current["definitions"].append(requirement)

    for selection in selections:
        for requirement in grouped.get(selection.playbook_id, []):
            per_selection[selection.id].append(requirement.requirement_key)
            merge_requirement(requirement, program_key=selection.program_key)
    for policy in policies:
        for requirement in grouped_policies.get(policy.playbook_id, []):
            merge_requirement(requirement, policy_key=policy.policy_key)
    # Requirements the desk added behave like the initial checklist, but a key a
    # program or the policy already requires keeps that definition. One they
    # list only more weakly (an optional personal statement the desk now asks
    # for) takes the desk's level: asking for it is the point of adding it.
    for extra in extra_requirements or []:
        already = merged.get(extra.requirement.requirement_key)
        if (already is None
                or LEVEL_RANK.get(extra.requirement.required_level, 0) > LEVEL_RANK.get(already["requirement"].required_level, 0)
                or extra.entry.get("source_policy_key") == "coverage_plan"
                or requirement_lifecycle.debt_identity(extra.requirement.requirement_key, getattr(extra.requirement, "collection_config", None), getattr(extra.requirement, "canonical_key", None))):
            merge_requirement(extra.requirement, policy_key=extra.entry.get("source_policy_key") or requirement_library.STAFF_POLICY_KEY)

    # Lender checklist definitions use the same evidence engine as program
    # requirements, but remain independently versioned by their offering.
    from types import SimpleNamespace
    for state in existing.values():
        metadata = state.provenance or {}
        if metadata.get("redirect_requirement_key") or requirement_lifecycle.is_removed(state):
            continue
        external = metadata.get("external_definition")
        if (metadata.get("source_kind") in {"lender", "staff_request", "financial_form_request"} and external
                and not metadata.get("cancelled_at") and state.requirement_key not in merged):
            definition = {
                "id": state.id, "playbook_id": state.id, "requirement_key": state.requirement_key,
                "label": state.label, "category": state.category, "required_level": state.required_level,
                "requirement_kind": metadata.get("requirement_kind", "document"),
                "canonical_key": metadata.get("canonical_key"), "collection_config": metadata.get("collection_config") or {},
                "visibility": external.get("visibility", ["borrower", "underwriter"]) if metadata.get("catalog_approved") else ["underwriter"],
                "verification_required": state.verification_required,
                "completion_mode": external.get("completion_mode", "ai_can_complete"),
                "objective_text": external.get("objective_text", ""),
                "completion_criteria": external.get("completion_criteria", ""),
                "ai_request_message_template": external.get("ai_request_message_template"),
                "expiration_days": external.get("expiration_days"),
                "review_checks": external.get("review_checks", []),
                "can_underwriter_waive": external.get("can_underwriter_waive", False),
            }
            merge_requirement(SimpleNamespace(**definition))

    # Personal financial statements are on the file only while something asks
    # for them: a program or lender listing them as required or recommended, or
    # the desk. The initial business checklist lists them as optional.
    from app.services import owner_statements

    statements_dormant = await owner_statements.settle(db, profile, merged, existing)
    active_keys = set(merged)
    for key, state in existing.items():
        if key not in active_keys and state.status not in {"waived", "not_applicable"}:
            state.status = "stale"
            state.state_reason = (
                owner_statements.DORMANT_REASON
                if statements_dormant and key == owner_statements.REQUIREMENT_KEY
                else "No longer required by the selected programs"
            )
            state.provenance = {**(state.provenance or {}), "inactive_definition": True}
        if key not in active_keys and state.requested_document_id:
            requested = await db.get(BucketRequestedDocument, state.requested_document_id)
            if (
                requested
                and isinstance(requested.requirement_source, dict)
                and requested.requirement_source.get("kind") == "program_readiness"
            ):
                requested.status = "not_applicable"
    if statements_dormant:
        await owner_statements.close_template_rows(db, profile)

    result: list[ApplicationRequirementState] = []
    for key, merged_item in merged.items():
        requirement = merged_item["requirement"]
        review_checks = _merged_review_checks(merged_item["definitions"])
        requires_human = any(_requires_human_verification(row) for row in merged_item["definitions"])
        source_programs = merged_item["program_keys"]
        source_policies = merged_item["policy_keys"]
        if key in existing and requirement_lifecycle.is_removed(existing[key]):
            # Staff removal is a collection suppression on this application,
            # not a waiver of a selected program's substantive conditions.
            removed_state = existing[key]
            removed_state.source_program_keys = sorted(source_programs)
            removed_state.source_policy_keys = sorted(source_policies)
            removed_state.label, removed_state.required_level = requirement.label, requirement.required_level
            removed_state.provenance = {**(removed_state.provenance or {}), "review_checks": review_checks}
            requirement_lifecycle.reactivate_for_derived(removed_state)
            if requirement_lifecycle.is_removed(removed_state):
                result.append(removed_state)
                continue
        requested = await _requested_document(
            db,
            profile,
            requirement,
            sorted(source_programs),
            sorted(source_policies),
        )
        state = existing.get(key)
        if state is None:
            state = ApplicationRequirementState(
                profile_id=profile.id,
                requirement_key=key,
                label=requirement.label,
                category=requirement.category,
                required_level=requirement.required_level,
                status="requested" if requested else "missing",
                requested_document_id=requested.id if requested else None,
                verification_required=_requires_human_verification(requirement),
                source_program_keys=sorted(source_programs),
                source_policy_keys=sorted(source_policies),
            )
            if requested:
                state.first_requested_at = requested.created_at or now()
            db.add(state)
            await db.flush()
        state.label = requirement.label
        state.category = requirement.category
        state.required_level = requirement.required_level
        state.verification_required = requires_human
        state.source_program_keys = sorted(source_programs)
        state.source_policy_keys = sorted(source_policies)
        requirement_lifecycle.reactivate_for_derived(state)
        if requested:
            state.requested_document_id = requested.id

        definition_metadata = collection_tasks.definition_metadata(
            requirement, version=criteria_versions.get(requirement.playbook_id, 1)
        )
        original_keys = {getattr(item, "original_requirement_key", key) for item in merged_item["definitions"]}
        definition_metadata["requirement_aliases"] = sorted({*(state.provenance or {}).get("requirement_aliases", []), *original_keys} - {key})
        if (getattr(requirement, "canonical_key", None) or key) == "real_estate_schedule":
            definition_metadata = {**definition_metadata, "requirement_kind": "form",
                "collection_config": {**definition_metadata["collection_config"], "form_kind": "real_estate_schedule", "document_type": "real_estate_schedule"}}
        if (getattr(requirement, "canonical_key", None) or key) == "operating_expenses_and_earnings_plan":
            definition_metadata = {**definition_metadata, "requirement_kind": "form",
                "collection_config": {**definition_metadata["collection_config"], "form_kind": "operating_plan", "document_type": "operating_plan"}}
        staff_added = extra_by_key.get(key)
        if staff_added is not None and requirement_library.STAFF_POLICY_KEY in source_policies:
            definition_metadata = {
                **definition_metadata,
                "staff_added": requirement_library.provenance_note(
                    staff_added.entry,
                    requirement_library.form_kinds_for(
                        key, getattr(requirement, "canonical_key", None), getattr(requirement, "collection_config", None)
                    ),
                ),
            }
        if (state.provenance or {}).get("source_kind") in {"lender", "staff_request", "financial_form_request"}:
            definition_metadata = {**definition_metadata, **{
                name: (state.provenance or {}).get(name)
                for name in ("source_kind", "source_key", "catalog_approved", "external_definition", "definition_version", "definition_id",
                             "file_request_id", "request_fingerprint", "request_item", "request_instructions", "requested_by_user_id", "request_batches", "source_context")
            }}
        state.provenance = {**(state.provenance or {}), **definition_metadata, "inactive_definition": False,
                            "review_checks": review_checks}
        from app.services import credit_requirement_sync

        if await credit_requirement_sync.materialize(
            db, profile, requirement, state, requested,
            policy_context={
                "expected_business": expected_entity,
                "review_checks": review_checks, "requires_human": requires_human,
                "definitions": sorted(
                    (str(row.id), str(row.playbook_id), criteria_versions.get(row.playbook_id, 1))
                    for row in merged_item["definitions"]
                ),
            },
        ):
            result.append(state)
            continue
        if not collection_tasks.collects_file(requirement):
            await collection_tasks.materialize_response_state(db, state, responses)
            result.append(state)
            continue

        prior_links = list(
            (
                await db.execute(
                    select(ApplicationRequirementEvidence).where(
                        ApplicationRequirementEvidence.requirement_state_id == state.id,
                        ApplicationRequirementEvidence.removed_at.is_(None),
                    ).execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        prior_link_ids = {row.file_id for row in prior_links}
        manual_ids = {row.file_id for row in prior_links if row.source == "operator" or (row.provenance or {}).get("merged_from_requirement_state_id")}
        matched_files, _matched_complete, matched_provenance = _matching_evidence_files(
            requirement,
            requested,
            files,
            analyses,
            preferred_file_ids=manual_ids,
            trust_preferred=True,
        )
        from app.services import requirement_collection_completion as completion

        matched_files = completion.tax_eligible_files(requirement, matched_files, analyses,
            expected_entity=expected_entity, associations=associations)
        desired_sources = {file.id: "automatic" for file in matched_files}
        links = await _sync_requirement_evidence(db, state, inventory, desired_sources,
            prune_automatic=completion.business_tax_requirement(requirement))
        linked_files = [inventory[row.file_id] for row in links]
        _coverage_complete, coverage = _coverage_for_files(requirement, linked_files, analyses, counted_accounts=_counted_bank_accounts(profile))
        from app.services.document_qualification_review import current_assessment
        check_assessment = current_assessment(
            (state.provenance or {}).get("ai_document_review"), review_checks, linked_files,
        ) if review_checks and _coverage_complete and not requires_human else None
        decisions = await _reconcile_evidence_decisions(
            db,
            requirement=requirement,
            links=links,
            inventory=inventory,
            analyses=analyses,
            expected_entity=(
                expected_entity
                if _business_evidence_requirement(getattr(requirement, "canonical_key", None) or requirement.requirement_key)
                else None
            ),
            corroborated_entities=(
                corroborated_entities
                if _business_evidence_requirement(getattr(requirement, "canonical_key", None) or requirement.requirement_key)
                else set()
            ),
            criteria_version=criteria_versions.get(requirement.playbook_id, 1),
            associations=associations,
            review_checks=review_checks,
            check_assessment=check_assessment,
            requires_human=requires_human,
            collection_review_current=(
                (state.provenance or {}).get("collection_completion_receipt", {}).get("fingerprint")
                == completion.snapshot(state, requirement, files, analyses, expected_entity=expected_entity,
                    associations=associations, counted_accounts=_counted_bank_accounts(profile), include_structured=False)["fingerprint"]
            ),
            review_policy_changed=((bool(review_checks) and _review_checks_fingerprint(review_checks) !=
                                   (state.provenance or {}).get("review_checks_fingerprint"))
                                   or (state.provenance or {}).get("requires_human", requires_human) != requires_human),
        )
        accepted_links = [
            row
            for row in links
            if row.verified_at is not None
            and (
                row.verified_by_user_id is not None
                or decisions.get(row.id) is not None
                and decisions[row.id].decision == "accepted"
            )
        ]
        accepted_files = [inventory[row.file_id] for row in accepted_links]
        accepted_complete, accepted_coverage = _coverage_for_files(
            requirement, accepted_files, analyses
        , counted_accounts=_counted_bank_accounts(profile))
        if requested and not requested.requires_signature:
            requested.status = "uploaded" if accepted_complete else "requested"
        state.evidence_file_id = linked_files[0].id if linked_files else None
        state.provenance = {
            **(state.provenance or {}),
            **definition_metadata,
            "inactive_definition": False,
            **matched_provenance,
            "source": "multi_evidence",
            "linked_file_ids": [str(file.id) for file in linked_files],
            "automatic_file_ids": [str(row.file_id) for row in links if row.source == "automatic"],
            "suggested_file_ids": [
                str(row.file_id) for row in links if row.source == "filename_suggestion"
            ],
            "coverage": coverage,
            "verified_coverage": accepted_coverage,
            "accepted_file_ids": [str(row.file_id) for row in accepted_links],
            "entity_identity_warnings": [
                {"file_id": str(row.file_id), **warning}
                for row in links
                if (warning := (row.provenance or {}).get("entity_identity_warning"))
            ],
            "review_checks_fingerprint": _review_checks_fingerprint(review_checks),
            "requires_human": requires_human,
            "ai_document_review": check_assessment,
            "review_checks_status": (
                "not_run" if review_checks and accepted_complete and _checks_could_not_run(check_assessment)
                else "verified" if review_checks and accepted_complete
                else "pending" if review_checks else "not_required"
            ),
        }
        if state.status not in {"waived", "not_applicable"}:
            if linked_files:
                state.received_at = state.received_at or min(
                    file.created_at for file in linked_files
                )
                if _expiration_days(requirement) and all(_file_is_expired(requirement, file) for file in linked_files):
                    state.status = "stale"
                    state.state_reason = "Evidence is older than the published program allows"
                elif state.status == "failed" and prior_link_ids == {row.file_id for row in links}:
                    pass
                elif accepted_complete:
                    state.status = "verified"
                    newest_verification = max(
                        accepted_links,
                        key=lambda row: row.verified_at or datetime.min.replace(tzinfo=UTC),
                    )
                    state.verified_at = newest_verification.verified_at
                    state.verified_by_user_id = newest_verification.verified_by_user_id
                    state.state_reason = (
                        "Accepted by automatic AI evidence review"
                        if newest_verification.verified_by_user_id is None
                        else "Accepted by underwriting override"
                    )
                    if state.provenance.get("entity_identity_warnings"):
                        state.state_reason += "; entity association warnings require staff attention"
                else:
                    state.status = "received_unverified"
                    state.verified_at = None
                    state.verified_by_user_id = None
                    current = int(accepted_coverage.get("current") or 0)
                    required = int(accepted_coverage.get("required") or 1)
                    unit = str(accepted_coverage.get("unit") or "documents")
                    decision_values = {row.decision for row in decisions.values()}
                    if "processing" in decision_values:
                        state.state_reason = "AI evidence analysis is in progress"
                    elif "failed" in decision_values:
                        state.state_reason = "AI evidence analysis failed; retry is available"
                    elif review_checks:
                        state.state_reason = (
                            "Published document checks require staff verification" if requires_human else
                            str((check_assessment or {}).get("reason") or
                                "Run AI review to verify the published document checks with source-page references")
                        )
                    elif decision_values.intersection({"rejected", "needs_more"}):
                        state.state_reason = f"AI accepted {current} of {required} required {unit}; some evidence needs attention"
                    else:
                        state.state_reason = f"AI accepted {current} of {required} required {unit}"
            else:
                state.evidence_file_id = None
                if state.status != "failed":
                    state.status = "requested" if requested else "missing"
                    state.verified_at = None
                    state.verified_by_user_id = None
                    state.state_reason = "Awaiting client evidence"
        result.append(state)
        state.provenance = {**state.provenance,
            "collection_completion": completion.snapshot(state, requirement, files, analyses,
                expected_entity=expected_entity, associations=associations, counted_accounts=_counted_bank_accounts(profile), include_structured=False),
            "qualification_review": completion.qualification_review(state, decisions)}
        # Keep the existing supporting-evidence review path and its current
        # qualification decisions. The shared budget changes collection only.
        from app.services import use_of_proceeds

        await use_of_proceeds.materialize(db, profile, requirement, state, requested, files,
            qualification=state.provenance["qualification_review"])
        from app.services import released_cash_flow

        await released_cash_flow.materialize(db, profile, requirement, state, requested)
        # One personal statement does not answer for every owner: the row waits
        # for each owner who has to give one (app/services/owner_statements.py).
        from app.services import owner_statements

        await owner_statements.materialize(db, profile, requirement, state, requested)
        if state.provenance["qualification_review"]["blocking"]:
            state.provenance = {**state.provenance, "review_checks_status": "pending"}
    await db.flush()
    await collection_tasks.sync_collection_tasks(db, profile, result)
    return result, per_selection


async def _active_overrides(
    db: AsyncSession, selections: list[ApplicationProgramSelection]
) -> dict[tuple[uuid.UUID, str], ApplicationProgramRequirementOverride]:
    if not selections:
        return {}
    rows = (
        (
            await db.execute(
                select(ApplicationProgramRequirementOverride).where(
                    ApplicationProgramRequirementOverride.selection_id.in_(
                        [item.id for item in selections]
                    ),
                    ApplicationProgramRequirementOverride.restored_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return {(row.selection_id, row.requirement_key): row for row in rows}


def effective_requirement_dispositions(states, selections, overrides) -> dict[str, dict[str, Any]]:
    """Project exemptions only when every live program scope is exempt.

    The saved requirement and each scoped override remain separate so adding a
    program or restoring one exemption can require collection again. A policy,
    staff-added request or lender condition is an independent obligation.
    """
    result = {}
    for state in states:
        metadata = getattr(state, "provenance", None) or {}
        if state.status in SATISFIED_STATES or getattr(state, "source_policy_keys", None) or metadata.get("source_kind") == "lender":
            continue
        source_keys = set(getattr(state, "source_program_keys", None) or [])
        relevant = [row for row in selections if row.program_key in source_keys]
        if not relevant:
            continue
        keys = [state.requirement_key, *metadata.get("requirement_aliases", [])]
        current = [(selection, next((overrides[(selection.id, key)] for key in keys if (selection.id, key) in overrides), None))
                   for selection in relevant]
        if any(override is None or override.disposition not in {"waived", "not_applicable"} for _, override in current):
            continue
        reasons = list(dict.fromkeys(override.reason for _, override in current))
        result[state.requirement_key] = {
            "status": "waived" if any(override.disposition == "waived" for _, override in current) else "not_applicable",
            "reason": reasons[0] if len(reasons) == 1 else "; ".join(f"{selection.program_key}: {override.reason}" for selection, override in current),
            "program_keys": sorted(selection.program_key for selection, _ in current),
        }
    return result


async def profile_requirement_dispositions(db, profile, states) -> dict[str, dict[str, Any]]:
    if not any(getattr(state, "source_program_keys", None) for state in states):
        return {}
    selections = await active_selections(db, profile.id)
    return effective_requirement_dispositions(states, selections, await _active_overrides(db, selections))


async def _automation_state(
    db: AsyncSession,
    profile: ApplicationProfile,
    requirements: list[ApplicationRequirementState],
    visibility: dict[str, bool],
    effectively_satisfied: set[str],
) -> MissingItemAutomationRead:
    missing = next(
        (
            item
            for item in requirements
            if item.required_level == "required"
            and visibility.get(item.requirement_key, False)
            and item.requirement_key not in effectively_satisfied
            and _requirement_needs_client_evidence(item)
            and (item.provenance or {}).get("requirement_kind", "document") != "human_review"
            and (item.provenance or {}).get("catalog_approved", True)
            and (item.provenance or {}).get("collection_status", "open") in {"open", "requested"}
            and (item.provenance or {}).get("collection_assignee", "borrower") == "borrower"
        ),
        None,
    )
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    email = profiles.normalized_email(
        (intake.email if intake else None) or (client.email if client else None)
    )
    link = None
    if profile.primary_bucket_id:
        link = (
            await db.execute(
                select(BucketUploadLink.id)
                .where(
                    BucketUploadLink.bucket_id == profile.primary_bucket_id,
                    BucketUploadLink.status == "active",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    stop_reason = None
    if profile.underwriting_status not in OPEN_UNDERWRITING_STATES:
        stop_reason = "File is closed or denied"
    elif missing is None:
        stop_reason = "No missing client-visible requirement"
    elif not email:
        stop_reason = "No verified client email"
    elif client and await email_is_suppressed(db, client.id):
        stop_reason = "Client opted out of automated email"
    elif link is None:
        stop_reason = "No active secure room"
    elif (
        profile.missing_item_email_attempts >= 3
        and profile.missing_item_email_requirement_key == missing.requirement_key
    ):
        stop_reason = "Maximum automatic attempts reached"
    eligible = stop_reason is None
    if missing and profile.missing_item_email_requirement_key != missing.requirement_key:
        profile.missing_item_email_requirement_key = missing.requirement_key
        profile.missing_item_email_attempts = 0
        profile.missing_item_email_next_send_at = now()
    if missing is None:
        profile.missing_item_email_next_send_at = None
    next_send = profile.missing_item_email_next_send_at
    if eligible and next_send is None:
        next_send = max(
            now(),
            (profile.missing_item_email_last_sent_at or now() - timedelta(days=1))
            + timedelta(hours=24),
        )
        profile.missing_item_email_next_send_at = next_send
    return MissingItemAutomationRead(
        enabled=profile.missing_item_email_enabled,
        eligible=eligible,
        next_requirement_key=missing.requirement_key if missing else None,
        next_send_at=next_send if profile.missing_item_email_enabled and eligible else None,
        last_sent_at=profile.missing_item_email_last_sent_at,
        attempts=profile.missing_item_email_attempts,
        stop_reason=stop_reason,
    )


def _requirement_needs_client_evidence(state: ApplicationRequirementState) -> bool:
    from app.services.credit_requirement_sync import staff_review_only

    if staff_review_only(state):
        return False
    if state.status in SATISFIED_STATES:
        return False
    if state.status in {"missing", "requested", "stale", "failed"}:
        return True
    coverage = dict((state.provenance or {}).get("coverage") or {})
    if coverage:
        return not bool(coverage.get("complete"))
    return state.evidence_file_id is None


async def email_is_suppressed(db: AsyncSession, client_id: uuid.UUID) -> bool:
    rows = (
        (
            await db.execute(
                select(ClientAIPlan.ai_secretary_settings)
                .where(ClientAIPlan.client_id == client_id)
                .order_by(ClientAIPlan.updated_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for settings in rows:
        if not isinstance(settings, dict):
            continue
        email_opt_out = settings.get("email_opt_out") or {}
        if isinstance(email_opt_out, dict) and email_opt_out.get("opted_out_at"):
            return True
    return False


def _requirement_is_effectively_accepted(
    state: ApplicationRequirementState,
    override: ApplicationProgramRequirementOverride | None,
) -> bool:
    if state.status in SATISFIED_STATES:
        return True
    independent_scope = bool(getattr(state, "source_policy_keys", None) or (getattr(state, "provenance", None) or {}).get("source_kind") == "lender")
    if override and not independent_scope and override.disposition in {"waived", "not_applicable"}:
        return True
    return False


async def _auto_start_underwriting_if_loaded(
    db: AsyncSession,
    profile: ApplicationProfile,
    loaded_program_keys: list[str],
) -> bool:
    """Advance criteria-complete files once, without moving later stages back."""
    if not loaded_program_keys or profile.underwriting_status not in {
        "submitted",
        "collecting_docs",
    }:
        return False

    previous_status = profile.underwriting_status
    profile.underwriting_status = "in_underwriting"
    profile.underwriting_updated_at = now()
    profile.underwriting_updated_by_user_id = None

    loan: Loan | None = await db.get(Loan, profile.loan_id) if profile.loan_id else None
    previous_loan_stage: str | None = None
    if loan is not None:
        previous_loan_stage = getattr(loan.stage, "value", str(loan.stage))
        if previous_loan_stage in {LoanStage.PREQUALIFIED.value, LoanStage.COLLECTING_DOCS.value}:
            loan.stage = LoanStage.PROCESSING
            await log_activity(
                db,
                loan_id=loan.id,
                actor_label="system",
                kind="loan.stage_changed",
                summary="Required evidence is complete; the file moved to underwriting",
                payload={
                    "from": previous_loan_stage,
                    "to": LoanStage.PROCESSING.value,
                    "source": "program_readiness",
                    "program_keys": loaded_program_keys,
                },
            )

    await profiles.log_profile_action(
        db,
        profile,
        None,
        "underwriting.auto_started",
        "Required evidence is complete; the file moved to underwriting",
        target_type="loan" if loan else "application_profile",
        target_id=loan.id if loan else profile.id,
        metadata={
            "from": previous_status,
            "to": "in_underwriting",
            "loan_stage_from": previous_loan_stage,
            "loan_stage_to": (
                LoanStage.PROCESSING.value
                if loan is not None
                and previous_loan_stage
                in {LoanStage.PREQUALIFIED.value, LoanStage.COLLECTING_DOCS.value}
                else previous_loan_stage
            ),
            "source": "program_readiness",
            "program_keys": loaded_program_keys,
        },
    )
    await file_events.emit(
        db,
        profile=profile,
        kind="status.changed",
        visibility=file_events.VISIBILITY_CLIENT,
        title="Your file moved to underwriting",
        actor_label="Qualified Commercial",
        target_type="application_profile",
        target_id=profile.id,
        meta={
            "from": previous_status,
            "to": "in_underwriting",
            "source": "program_readiness",
            "automatic": True,
            "program_keys": loaded_program_keys,
        },
    )
    await db.flush()
    return True


async def get_program_readiness(
    db: AsyncSession, profile: ApplicationProfile
) -> ApplicationProgramReadiness:
    # Readiness GETs may perform deterministic first-use materialization. Lock
    # this profile so simultaneous tabs cannot race the active unique indexes.
    #
    # BUCKET BEFORE PROFILE, and nowhere the other way round. Two paths hold
    # both of these row locks inside one transaction, and until this line they
    # took them in opposite orders:
    #
    #   /evidence-workspace          bucket (ensure_supporting_document_group)
    #                                then profile (here)
    #   /requirements/ai-review      profile (here, via
    #                                accept_high_confidence_ai_evidence)
    #                                then bucket (same function, later)
    #
    # The dashboard fires both at once for an open file, and Postgres broke the
    # cycle the only way it can — by killing one with DeadlockDetectedError,
    # which surfaced as an intermittent 500 on the evidence workspace.
    #
    # This function is on both sides of that cycle, so ordering it here fixes
    # both paths: re-taking a row lock the transaction already holds is free,
    # so the later acquisitions become no-ops rather than new edges in a graph.
    #
    # That holds only while the caller has not locked the profile itself. A
    # caller that does must take the bucket lock first, as
    # run_profile_collection_outreach now does: it locked the profile and
    # arrived here second, which put the profile before the bucket again.
    with db.no_autoflush:
        if profile.primary_bucket_id is not None:
            await db.execute(
                select(Bucket.id).where(Bucket.id == profile.primary_bucket_id).with_for_update()
            )
        await db.execute(
            select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
        )
    # A row lock serializes SQL, not SQLAlchemy's identity map. A GET may have
    # loaded these objects before waiting for a staff completion to commit.
    # Flush this transaction's own edits under the existing locks, then reload
    # persisted state instead of spreading stale JSON over its audit receipts.
    await db.flush()
    profile = (await db.execute(select(ApplicationProfile).where(
        ApplicationProfile.id == profile.id,
    ).execution_options(populate_existing=True))).scalar_one()
    context = await profile_fit_context(db, profile)
    lending_applicable = _is_lending_applicable(context)
    candidates = await published_candidates(db, profile)
    stored_selections = (
        await _auto_select(db, profile, candidates)
        if lending_applicable
        else await active_selections(db, profile.id)
    )
    # An explicit desk selection is a reviewed override of automatic routing.
    # It therefore remains visible and actionable even when the intake's
    # original intent was classified as non-lending. AI-auto selections remain
    # dormant until the file returns to a lending path.
    manual_lending_override = bool(
        stored_selections and profile.program_selection_mode == "manual"
    )
    lending_applicable = lending_applicable or manual_lending_override
    selections = stored_selections if lending_applicable else []
    retired_keys = await program_catalog.retired_program_keys(
        db, [item.program_key for item in selections]
    )
    grouped = await _selection_requirements(db, selections, context)
    policies = await ensure_evidence_policy(db, profile) if lending_applicable else []
    grouped_policies = await _policy_requirements(db, policies, context)
    extra_requirements = (
        await requirement_library.extra_definitions(db, profile) if lending_applicable else []
    )
    if lending_applicable:
        from app.services.released_cash_flow import derived_requirement

        coverage_requirement = await derived_requirement(db, profile)
        if coverage_requirement is not None:
            extra_requirements.append(coverage_requirement)
    subjects = await requirement_lifecycle.profile_subjects(db, profile)
    grouped = {key: [requirement_lifecycle.normalize_definition(row, subjects) for row in rows] for key, rows in grouped.items()}
    grouped_policies = {key: [requirement_lifecycle.normalize_definition(row, subjects) for row in rows] for key, rows in grouped_policies.items()}
    extra_requirements = [requirement_library.ExtraDefinition(requirement_lifecycle.normalize_definition(extra.requirement, subjects), extra.version, extra.entry) for extra in extra_requirements]
    states, per_selection = await _materialize_requirements(
        db,
        profile,
        selections,
        grouped,
        policies,
        grouped_policies,
        extra_requirements=extra_requirements,
    )
    overrides = await _active_overrides(db, selections)
    for state in states:
        for alias in (state.provenance or {}).get("requirement_aliases", []):
            for selection in selections:
                old = overrides.get((selection.id, alias))
                if old is not None and (selection.id, state.requirement_key) not in overrides:
                    overrides[(selection.id, state.requirement_key)] = old
    effective_dispositions = effective_requirement_dispositions(states, selections, overrides)
    requirement_map = {item.requirement_key: item for item in states}
    visibility: dict[str, bool] = {}
    can_waive: dict[str, bool] = {}
    for rows in [*grouped.values(), *grouped_policies.values()]:
        for row in rows:
            visibility[row.requirement_key] = visibility.get(
                row.requirement_key, False
            ) or _client_visible(row)
            can_waive[row.requirement_key] = (
                can_waive.get(row.requirement_key, False) or row.can_underwriter_waive
            )
    for extra in extra_requirements:
        key = extra.requirement.requirement_key
        visibility[key] = visibility.get(key, False) or _client_visible(extra.requirement)
        can_waive[key] = can_waive.get(key, False) or bool(extra.requirement.can_underwriter_waive)
    for state in states:
        visibility.setdefault(state.requirement_key, bool((state.provenance or {}).get("client_visible")))
        can_waive.setdefault(state.requirement_key, False)

    programs: list[ProgramReadinessItem] = []
    fully_loaded_program_keys: list[str] = []
    policy_requirement_keys = [item.requirement_key for item in states if item.source_policy_keys]
    from app.services import requirement_program_qualification

    common_definitions = [row for rows in grouped_policies.values() for row in rows]
    declared_keys = {row.requirement_key for rows in [*grouped.values(), *grouped_policies.values()] for row in rows}
    common_definitions.extend(extra.requirement for extra in extra_requirements
        if extra.requirement.requirement_key not in declared_keys or requirement_lifecycle.debt_identity(
            extra.requirement.requirement_key, getattr(extra.requirement, "collection_config", None), getattr(extra.requirement, "canonical_key", None)))
    credit_sources = None
    if any((state.provenance or {}).get("credit_collection") for state in states):
        from app.models.credit_pull import CreditPull

        owner_rows = await profiles.owner_rows(db, profile)
        pull_ids = {owner.credit_pull_id for owner in owner_rows if owner.credit_pull_id and not getattr(owner, "archived_at", None)}
        pull_rows = list((await db.scalars(select(CreditPull).where(CreditPull.id.in_(pull_ids)))).all()) if pull_ids else []
        credit_sources = (owner_rows, {str(pull.id): pull for pull in pull_rows})
    for selection in selections:
        scope_definitions = [*common_definitions, *grouped.get(selection.playbook_id, [])]
        definitions_by_key = {key: [row for row in scope_definitions if row.requirement_key == key]
                              for key in {row.requirement_key for row in scope_definitions}}
        keys = list(dict.fromkeys([*policy_requirement_keys, *per_selection.get(selection.id, [])]))
        required_keys = [
            key
            for key in keys
            if requirement_map.get(key) and (
                any(row.required_level == "required" for row in definitions_by_key[key])
                if definitions_by_key.get(key) else requirement_map[key].required_level == "required")
        ]
        blocking = []
        loading_blockers = []
        satisfied = 0
        for key in required_keys:
            state = requirement_map[key]
            override = overrides.get((selection.id, key))
            is_satisfied = _requirement_is_effectively_accepted(state, override)
            if is_satisfied:
                satisfied += 1
            else:
                blocking.append(key)
            if not _requirement_is_effectively_accepted(state, override):
                loading_blockers.append(key)
        criteria_blockers = _selection_criteria_blockers(selection, next((
            row for row in candidates if row.program_key == selection.program_key), None))
        qualification_blocking = ["published_program_criteria"] if criteria_blockers else []
        qualification_warnings = list(criteria_blockers)
        for key in required_keys:
            state = requirement_map[key]
            override = overrides.get((selection.id, key))
            explicit_disposition = override is not None and override.disposition in {"waived", "not_applicable"}
            definitions = definitions_by_key.get(key, [])
            if explicit_disposition:
                definitions = [row for row in common_definitions if row.requirement_key == key]
            qualification = requirement_program_qualification.for_definitions(state, definitions,
                profile=profile, owners=credit_sources[0] if credit_sources else None,
                pulls=credit_sources[1] if credit_sources else None) if definitions or explicit_disposition else (
                    (state.provenance or {}).get("qualification_review") or {})
            removed_derived = requirement_lifecycle.is_removed(state) and requirement_lifecycle.derived_required(state)
            independent_scope = bool(state.source_policy_keys or (state.provenance or {}).get("source_kind") == "lender")
            qualification_warnings.extend(qualification.get("reasons") or [])
            if qualification.get("blocking") or (removed_derived and (not explicit_disposition or independent_scope)):
                qualification_blocking.append(key)
                if not qualification.get("reasons"):
                    qualification_warnings.append("This program requirement was removed from document collection; no program-condition waiver was recorded.")
        if selection.program_key == mca_funding_policy.PROGRAM_KEY:
            standard_mca = context.get("mca_funding_policy") or {}
            if not standard_mca.get("auto_underwriting_allowed"):
                # Collection receipts and waivers cannot establish product
                # eligibility from a declaration or substitute tax EBITDA.
                qualification_warnings.extend(standard_mca.get("reasons") or ["Review standard MCA policy evidence."])
                qualification_blocking.append("business_debt_schedule")
        if required_keys and not loading_blockers and not qualification_blocking:
            fully_loaded_program_keys.append(selection.program_key)
        percent = 0 if not required_keys else round((satisfied / len(required_keys)) * 100)
        programs.append(
            ProgramReadinessItem(
                selection_id=selection.id,
                program_key=selection.program_key,
                program_name=program_display_name(selection.program_key, selection.program_name),
                complete=bool(required_keys) and not blocking and not qualification_blocking,
                completion_percent=percent,
                required_count=len(required_keys),
                satisfied_count=satisfied,
                blocking_requirement_keys=blocking,
                requirement_keys=keys,
                collection_complete=bool(required_keys) and not blocking,
                qualification_blocking_requirement_keys=qualification_blocking,
                qualification_warnings=list(dict.fromkeys(qualification_warnings)),
            )
        )
    advanced = False
    if lending_applicable:
        advanced = await _auto_start_underwriting_if_loaded(db, profile, fully_loaded_program_keys)
    effectively_satisfied = {item.requirement_key for item in states if item.status in SATISFIED_STATES} | set(effective_dispositions)
    automation = await _automation_state(
        db,
        profile,
        states,
        visibility,
        effectively_satisfied,
    )
    links_by_state: dict[uuid.UUID, list[tuple[ApplicationRequirementEvidence, BucketFile]]] = (
        defaultdict(list)
    )
    state_ids = [item.id for item in states]
    if state_ids:
        evidence_rows = (
            await db.execute(
                select(ApplicationRequirementEvidence, BucketFile)
                .join(BucketFile, BucketFile.id == ApplicationRequirementEvidence.file_id)
                .where(
                    ApplicationRequirementEvidence.requirement_state_id.in_(state_ids),
                    ApplicationRequirementEvidence.removed_at.is_(None),
                    BucketFile.deleted_at.is_(None),
                    BucketFile.status == "uploaded",
                )
                .order_by(BucketFile.created_at.desc())
            )
        ).all()
        for link, file in evidence_rows:
            links_by_state[link.requirement_state_id].append((link, file))
    all_links = [link for rows in links_by_state.values() for link, _file in rows]
    latest_decisions = await _latest_evidence_decisions(db, all_links)
    available_files, available_analyses, _available_classes = await _evidence_inventory(db, profile, include_pending_financial=True)
    from app.services import document_associations

    association_records = await document_associations.load_context(db, profile, available_files, available_analyses)
    unlocked_copy_requests = await locked_file_requests.request_states_for_files(
        db,
        profile=profile,
        file_ids={file.id for file in available_files},
        file_fingerprints={
            file.id: getattr(file, "content_hash", None)
            or (
                getattr(available_analyses[file.id], "content_hash", None)
                if file.id in available_analyses
                else None
            )
            for file in available_files
        },
    )
    requirement_definitions: dict[str, AICollectionRequirement] = {}
    all_requirement_definitions: dict[str, list[AICollectionRequirement]] = defaultdict(list)
    for rows in [*grouped.values(), *grouped_policies.values()]:
        for definition in rows:
            requirement_definitions.setdefault(definition.requirement_key, definition)
            all_requirement_definitions[definition.requirement_key].append(definition)
    for state in states:
        metadata = state.provenance or {}
        external = metadata.get("external_definition")
        if external and state.requirement_key not in requirement_definitions:
            from types import SimpleNamespace
            definition = SimpleNamespace(
                **{**external, "requirement_key": state.requirement_key, "label": state.label,
                   "category": state.category, "collection_config": metadata.get("collection_config") or {},
                   "verification_required": state.verification_required,
                   "completion_mode": external.get("completion_mode", "ai_can_complete"),
                   "objective_text": external.get("objective_text", ""),
                   "completion_criteria": external.get("completion_criteria", ""),
                   "ai_request_message_template": external.get("ai_request_message_template"),
                   "expiration_days": external.get("expiration_days"),
                   "review_checks": external.get("review_checks", [])}
            )
            requirement_definitions[state.requirement_key] = definition
            all_requirement_definitions[state.requirement_key].append(definition)

    def evidence_read(
        state: ApplicationRequirementState,
        link: ApplicationRequirementEvidence,
        file: BucketFile,
    ) -> ApplicationRequirementEvidenceRead:
        decision = latest_decisions.get(link.id)
        definition = requirement_definitions.get(state.requirement_key)
        contribution: dict[str, Any] = {}
        if definition is not None:
            _complete, contribution = _coverage_for_files(definition, [file], available_analyses, counted_accounts=_counted_bank_accounts(profile))
        inferred_decision = "accepted" if link.verified_at else "processing"
        origin, form_kind = evidence_origin(file, available_analyses.get(file.id))
        return ApplicationRequirementEvidenceRead(
            identity_association=document_associations.display_record(association_records.get(str(file.id))),
            file_id=file.id,
            file_name=file.file_name,
            bucket_id=file.bucket_id,
            created_at=file.created_at,
            preview_url=profiles.evidence_preview_endpoint(profile.id, file.id),
            source=link.source,
            verified=link.verified_at is not None,
            verified_at=link.verified_at,
            ai_decision=decision.decision if decision else inferred_decision,
            ai_reason_code=decision.reason_code if decision else None,
            ai_explanation=decision.explanation if decision else None,
            ai_confidence=decision.confidence if decision else None,
            **_evidence_analysis_details(file, available_analyses.get(file.id), decision),
            decision_actor=(
                decision.actor_kind if decision else "staff" if link.verified_by_user_id else None
            ),
            analysis_id=decision.analysis_id if decision else None,
            coverage_contribution=contribution,
            usability_status=analysis_usability(available_analyses.get(file.id)),
            document_type_candidates=getattr(available_analyses.get(file.id), "document_type_candidates", None) or [],
            evidence_claims=getattr(available_analyses.get(file.id), "evidence_claims", None) or [],
            is_password_protected=locked_file_requests.is_password_protected_file(
                file, available_analyses.get(file.id)
            ),
            unlocked_copy_request=profiles._unlocked_copy_request_read(
                locked_file_requests.current_request_state(
                    file,
                    available_analyses.get(file.id),
                    unlocked_copy_requests.get(file.id),
                )
            ),
            origin=origin,
            form_kind=form_kind,
        )

    bank_state = next(
        (item for item in states if item.requirement_key == "business_bank_statements_6_months"),
        None,
    )
    bank_links = links_by_state.get(bank_state.id, []) if bank_state else []
    bank_decision_counts: Counter[str] = Counter()
    for link, _file in bank_links:
        decision = latest_decisions.get(link.id)
        effective_decision = (
            decision.decision
            if decision is not None
            else "accepted"
            if link.verified_at is not None
            else "processing"
        )
        bank_decision_counts[effective_decision] += 1
    bank_coverage = (
        dict((bank_state.provenance or {}).get("verified_coverage") or {}) if bank_state else {}
    )
    evidence_summary = ApplicationEvidenceSummary(
        bank_statement_months=list(bank_coverage.get("months") or []),
        bank_statement_required_months=int(
            bank_coverage.get("required_months") or bank_coverage.get("required") or 6
        ),
        bank_statement_file_count=len(bank_links),
        bank_statement_accepted_count=bank_decision_counts["accepted"],
        bank_statement_processing_count=bank_decision_counts["processing"],
        bank_statement_needs_more_count=bank_decision_counts["needs_more"],
        bank_statement_rejected_count=bank_decision_counts["rejected"],
        bank_statement_failed_count=bank_decision_counts["failed"],
        bank_statement_coverage_complete=bool(bank_coverage.get("complete")),
    )

    return ApplicationProgramReadiness(
        profile_id=profile.id,
        lending_applicable=lending_applicable,
        selection_mode=profile.program_selection_mode,
        selection_signature=selection_signature(profile, stored_selections),
        selections=[
            ApplicationProgramSelectionRead(
                id=item.id,
                program_key=item.program_key,
                program_name=program_display_name(item.program_key, item.program_name),
                playbook_id=item.playbook_id,
                playbook_version=item.playbook_version,
                source=item.source,
                fit_score=_float(item.fit_score),
                fit_confidence=_float(item.fit_confidence),
                fit_reasons=list(item.fit_reasons or []),
                selected_at=item.selected_at,
                needs_scope_review=item.needs_scope_review,
                program_retired=item.program_key in retired_keys,
            )
            for item in selections
        ],
        evidence_policies=[
            EvidencePolicySelectionRead(
                id=item.id,
                policy_key=item.policy_key,
                policy_name=item.policy_name,
                playbook_id=item.playbook_id,
                playbook_version=item.playbook_version,
                selected_at=item.selected_at,
            )
            for item in policies
        ],
        candidates=candidates,
        programs=programs,
        requirements=[
            ApplicationRequirementRead(
                requirement_key=item.requirement_key,
                requirement_kind=(item.provenance or {}).get("requirement_kind", "document"),
                canonical_key=(item.provenance or {}).get("canonical_key"),
                collection_config=(item.provenance or {}).get("collection_config") or {},
                response=(item.provenance or {}).get("response"),
                label=item.label,
                category=item.category,
                required_level=item.required_level,
                status=effective_dispositions.get(item.requirement_key, {}).get("status", item.status),
                requested_document_id=item.requested_document_id,
                evidence_file_id=item.evidence_file_id,
                evidence_file_name=(
                    links_by_state[item.id][0][1].file_name if links_by_state.get(item.id) else None
                ),
                evidence_files=[
                    evidence_read(item, link, file)
                    for link, file in links_by_state.get(item.id, [])
                ],
                evidence_count=len(links_by_state.get(item.id, [])),
                verified_evidence_count=sum(
                    link.verified_at is not None for link, _file in links_by_state.get(item.id, [])
                ),
                coverage=dict((item.provenance or {}).get("coverage") or {}),
                verified_coverage=dict((item.provenance or {}).get("verified_coverage") or {}),
                coverage_complete=bool(
                    ((item.provenance or {}).get("coverage") or {}).get("complete")
                ),
                verified_coverage_complete=bool(
                    ((item.provenance or {}).get("verified_coverage") or {}).get("complete")
                ),
                allow_multiple_files=True,
                verification_required=item.verification_required,
                review_checks=_merged_review_checks(all_requirement_definitions[item.requirement_key]),
                objective_text=(
                    requirement_definitions[item.requirement_key].objective_text or ""
                    if item.requirement_key in requirement_definitions
                    else ""
                ),
                completion_criteria=(
                    requirement_definitions[item.requirement_key].completion_criteria or ""
                    if item.requirement_key in requirement_definitions
                    else ""
                ),
                ai_request_message_template=(
                    requirement_definitions[item.requirement_key].ai_request_message_template
                    if item.requirement_key in requirement_definitions
                    else None
                ),
                source_program_keys=list(item.source_program_keys or []),
                source_policy_keys=list(item.source_policy_keys or []),
                program_overrides={
                    selection.program_key: overrides[
                        (selection.id, item.requirement_key)
                    ].disposition
                    for selection in selections
                    if (selection.id, item.requirement_key) in overrides
                },
                client_visible=visibility.get(item.requirement_key, False),
                can_waive=can_waive.get(item.requirement_key, False),
                **requirement_lifecycle.lifecycle_fields(item),
                state_reason=effective_dispositions.get(item.requirement_key, {}).get("reason", item.state_reason),
                last_requested_at=item.last_requested_at,
                received_at=item.received_at,
                verified_at=item.verified_at,
                provenance=dict(item.provenance or {}),
                collection_completion=dict((item.provenance or {}).get("collection_completion") or {}),
                qualification_review=dict((item.provenance or {}).get("qualification_review") or {}),
            )
            for item in states if not requirement_lifecycle.is_removed(item)
        ],
        inactive_requirements=[ApplicationRequirementRead(
            requirement_key=item.requirement_key, label=item.label, category=item.category,
            required_level=item.required_level, status=item.status, requested_document_id=item.requested_document_id,
            evidence_file_id=item.evidence_file_id, state_reason=item.state_reason,
            provenance=dict(item.provenance or {}), **requirement_lifecycle.lifecycle_fields(item),
        ) for item in (await db.execute(select(ApplicationRequirementState).where(ApplicationRequirementState.profile_id == profile.id))).scalars().all()
          if requirement_lifecycle.is_removed(item) and not (item.provenance or {}).get("redirect_requirement_key")],
        available_evidence_files=[
            ApplicationEvidenceOptionRead(
                file_id=file.id,
                file_name=file.file_name,
                bucket_id=file.bucket_id,
                created_at=file.created_at,
                preview_url=profiles.evidence_preview_endpoint(profile.id, file.id),
            )
            for file in sorted(available_files, key=lambda row: row.created_at, reverse=True)
        ],
        evidence_summary=evidence_summary,
        can_advance=lending_applicable and any(item.complete for item in programs),
        automatic_stage_status=(
            "not_applicable"
            if not lending_applicable
            else "advanced"
            if advanced
            else "already_in_underwriting"
            if profile.underwriting_status not in {"submitted", "collecting_docs"}
            else "ready"
            if any(item.complete for item in programs)
            else "not_ready"
        ),
        automation=automation,
    )


async def patch_requirement(
    db: AsyncSession,
    profile: ApplicationProfile,
    requirement_key: str,
    payload: ApplicationRequirementPatch,
    user: User,
) -> None:
    readiness = await get_program_readiness(db, profile)
    resolved = requirement_lifecycle.resolve_requirement_key(readiness.requirements, requirement_key)
    if resolved is not None:
        requirement_key = resolved
    state = (
        await db.execute(
            select(ApplicationRequirementState).where(
                ApplicationRequirementState.profile_id == profile.id,
                ApplicationRequirementState.requirement_key == requirement_key,
            )
        )
    ).scalar_one_or_none()
    if state is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Requirement not found")
    timestamp = now()
    requirement_read = next(
        (item for item in readiness.requirements if item.requirement_key == requirement_key),
        None,
    )
    if requirement_read is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Requirement not found")
    selected_file_ids = set(payload.evidence_file_ids)
    if payload.evidence_file_id is not None:
        selected_file_ids.add(payload.evidence_file_id)
    link_rows = list(
        (
            await db.execute(
                select(ApplicationRequirementEvidence).where(
                    ApplicationRequirementEvidence.requirement_state_id == state.id,
                    ApplicationRequirementEvidence.removed_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    active_links = {row.file_id: row for row in link_rows}
    if payload.action == "link_evidence":
        evidence = await profiles.evidence_state(db, profile)
        allowed_ids = {item.id for item in evidence.files}
        if selected_file_ids.difference(allowed_ids):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
        for file_id in selected_file_ids:
            row = active_links.get(file_id)
            if row is None:
                row = ApplicationRequirementEvidence(
                    requirement_state_id=state.id,
                    file_id=file_id,
                    source="operator",
                    linked_at=timestamp,
                    linked_by_user_id=user.id,
                    reason=payload.reason or "Linked by underwriting staff",
                    provenance={"source": "operator", "actor_id": str(user.id)},
                )
                db.add(row)
                active_links[file_id] = row
            else:
                row.source = "operator"
                row.linked_by_user_id = user.id
                row.reason = payload.reason or "Confirmed by underwriting staff"
                row.provenance = {"source": "operator", "actor_id": str(user.id)}
        state.evidence_file_id = next(iter(selected_file_ids), state.evidence_file_id)
        state.received_at = timestamp
        state.status = "received_unverified"
        state.state_reason = payload.reason or "Evidence linked by underwriting staff"
    elif payload.action == "unlink_evidence":
        if selected_file_ids.difference(active_links):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Linked evidence file not found")
        for file_id in selected_file_ids:
            row = active_links[file_id]
            row.removed_at = timestamp
            row.removed_by_user_id = user.id
            row.reason = payload.reason or "Unlinked by underwriting staff"
            active_links.pop(file_id)
        state.evidence_file_id = next(iter(active_links), None)
        state.status = "received_unverified" if active_links else "requested"
        state.verified_at = None
        state.verified_by_user_id = None
        state.state_reason = payload.reason or "Evidence link removed by underwriting staff"
    elif payload.action == "verify":
        from app.services.credit_requirement_sync import staff_review_only

        if (state.provenance or {}).get("credit_collection") or staff_review_only(state):
            raise HTTPException(409, "Use the linked-owner credit review action to verify the current bureau, score model and published minimum")
        if not state.verification_required:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Routine financial evidence is decided automatically; use an evidence override when needed",
            )
        target_ids = selected_file_ids or set(active_links)
        if not target_ids:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Link evidence before verifying this requirement"
            )
        if target_ids.difference(active_links):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Linked evidence file not found")
        files, analyses, _classes = await _evidence_inventory(db, profile)
        inventory = {file.id: file for file in files}
        if target_ids.difference(inventory):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
        decisions = await _latest_evidence_decisions(db, [active_links[file_id] for file_id in target_ids])
        from app.services import use_of_proceeds

        budget_review_fingerprint = None
        if use_of_proceeds.is_requirement(requirement_read):
            from app.services.use_of_funds import read_budget

            budget_review_fingerprint = use_of_proceeds.snapshot(profile, state, await read_budget(db, profile))["fingerprint"]
        for file_id in target_ids:
            row = active_links[file_id]
            file = inventory[file_id]
            analysis = analyses.get(file_id)
            current = decisions.get(row.id)
            content_hash = (file.content_hash or (analysis.content_hash if analysis else None)
                            or hashlib.sha256(f"pending:{file.id}".encode()).hexdigest())
            analysis_version = analysis.analysis_version if analysis else 0
            if not (
                analysis is not None and analysis.status == "completed"
                and analysis.classification != "unreadable"
                and analysis.content_hash == content_hash
                and current is not None and current.content_hash == content_hash
                and current.analysis_version == analysis_version
                and (current.decision == "accepted" or (
                    current.decision == "needs_more" and current.reason_code == "document_review_pending"
                ))
            ):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "This evidence is still processing, unreadable, or has a substantive review issue. "
                    "Resolve the issue or use an explicit evidence override with a reviewed reason.",
                )
            policy_version = current.policy_version if current else 1
            reason = payload.reason or "Verified published requirements against this evidence"
            raw_key = json.dumps({
                "source": "staff-requirement-verification-v1", "link_id": str(row.id),
                "content_hash": content_hash, "analysis_version": analysis_version,
                "policy_version": policy_version, "actor_id": str(user.id), "reason": reason,
                "review_policy": (state.provenance or {}).get("review_checks_fingerprint"),
                **({"use_of_funds_fingerprint": budget_review_fingerprint} if budget_review_fingerprint else {}),
            }, sort_keys=True)
            context_key = hashlib.sha256(raw_key.encode()).hexdigest()
            if not (current and current.actor_kind == "staff"
                    and current.idempotency_key.startswith(f"{context_key}:")):
                idempotency_key = _evidence_decision_transition_key(context_key, current.id if current else None)
                decision = (await db.execute(select(ApplicationRequirementEvidenceDecision).where(
                    ApplicationRequirementEvidenceDecision.idempotency_key == idempotency_key
                ))).scalar_one_or_none()
                if decision is None:
                    db.add(ApplicationRequirementEvidenceDecision(
                        requirement_evidence_id=row.id,
                        analysis_id=analysis.id if analysis else None,
                        content_hash=content_hash, analysis_version=analysis_version,
                        policy_version=policy_version, decision="accepted",
                        reason_code="staff_requirement_verified", explanation=reason,
                        confidence=analysis.confidence if analysis else None,
                        actor_kind="staff", actor_user_id=user.id,
                        supersedes_decision_id=current.id if current else None,
                        idempotency_key=idempotency_key,
                    ))
            row.verified_at = timestamp
            row.verified_by_user_id = user.id
            row.reason = reason
        if budget_review_fingerprint:
            previous_review = (state.provenance or {}).get("use_of_funds_program_review")
            history = [*((state.provenance or {}).get("use_of_funds_program_review_history") or []),
                       *([previous_review] if previous_review else [])]
            state.provenance = {**(state.provenance or {}), "use_of_funds_program_review_history": history,
                "use_of_funds_program_review": {"fingerprint": budget_review_fingerprint,
                    "at": timestamp.isoformat(), "actor_id": str(user.id),
                    "file_ids": sorted(str(value) for value in target_ids),
                    "reason": payload.reason or "Verified proceeds supporting evidence against the current allocation"}}
        # The subsequent deterministic materialization decides whether the
        # verified set meets periods, years, or document-type coverage.
        state.status = "received_unverified"
        state.state_reason = payload.reason or "Verified by underwriting staff"
    elif payload.action == "unverify":
        target_ids = selected_file_ids or set(active_links)
        if target_ids.difference(active_links):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Linked evidence file not found")
        for file_id in target_ids:
            row = active_links[file_id]
            row.verified_at = None
            row.verified_by_user_id = None
            row.reason = payload.reason or "Verification removed by underwriting staff"
        state.status = "received_unverified" if active_links else "requested"
        state.verified_at = None
        state.verified_by_user_id = None
        state.state_reason = payload.reason or "Verification removed by underwriting staff"
    elif payload.action == "failed":
        state.status = "failed"
        state.state_reason = payload.reason or "Evidence failed review"
    elif payload.action in {"waive", "not_applicable"}:
        disposition = "waived" if payload.action == "waive" else "not_applicable"
        selected = {item.program_key: item for item in await active_selections(db, profile.id)}
        source_keys = set(requirement_read.source_program_keys)
        if not source_keys and requirement_read.source_policy_keys:
            if payload.action == "waive" and not requirement_read.can_waive:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "Published evidence policy does not allow this requirement to be waived",
                )
            state.status = "waived" if payload.action == "waive" else "not_applicable"
            state.state_reason = (payload.reason or "").strip()
            state.verified_at = timestamp
            state.verified_by_user_id = user.id
            await db.flush()
            return
        target_keys = list(source_keys) if payload.all_programs else payload.program_keys
        if not target_keys:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Select at least one program")
        unknown = [key for key in target_keys if key not in selected or key not in source_keys]
        if unknown:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Override target does not use this requirement",
            )
        if payload.action == "waive":
            requirements = list(
                (
                    await db.execute(
                        select(AICollectionRequirement).where(
                            AICollectionRequirement.playbook_id.in_(
                                [selected[key].playbook_id for key in target_keys]
                            ),
                            AICollectionRequirement.requirement_key == requirement_key,
                        )
                    )
                )
                .scalars()
                .all()
            )
            waivable_playbooks = {
                row.playbook_id for row in requirements if row.can_underwriter_waive
            }
            blocked = [
                key for key in target_keys if selected[key].playbook_id not in waivable_playbooks
            ]
            if blocked:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    f"Published criteria do not allow a waiver for: {', '.join(blocked)}",
                )
        for key in target_keys:
            selection = selected[key]
            current = (
                await db.execute(
                    select(ApplicationProgramRequirementOverride).where(
                        ApplicationProgramRequirementOverride.selection_id == selection.id,
                        ApplicationProgramRequirementOverride.requirement_key == requirement_key,
                        ApplicationProgramRequirementOverride.restored_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if current:
                current.disposition = disposition
                current.reason = (payload.reason or "").strip()
                current.created_by_user_id = user.id
            else:
                db.add(
                    ApplicationProgramRequirementOverride(
                        selection_id=selection.id,
                        requirement_key=requirement_key,
                        disposition=disposition,
                        reason=(payload.reason or "").strip(),
                        created_by_user_id=user.id,
                    )
                )
    elif payload.action == "restore":
        active_ids = [item.id for item in await active_selections(db, profile.id)]
        overrides = list(
            (
                await db.execute(
                    select(ApplicationProgramRequirementOverride).where(
                        ApplicationProgramRequirementOverride.selection_id.in_(active_ids)
                        if active_ids
                        else False,
                        ApplicationProgramRequirementOverride.requirement_key == requirement_key,
                        ApplicationProgramRequirementOverride.restored_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for override in overrides:
            override.restored_at = timestamp
            override.restored_by_user_id = user.id
        state.status = "received_unverified" if active_links else "requested"
        state.state_reason = payload.reason or "Requirement restored"
    await db.flush()


def analysis_is_high_confidence_match(
    requirement: ApplicationRequirementRead,
    file: BucketFile,
    analysis: BucketFileAnalysis | None,
) -> bool:
    """Only accept current, high-confidence, content-level classifications."""

    expected = _expected_classes(requirement)
    if not expected or analysis is None or analysis.status != "completed":
        return False
    if file.content_hash and analysis.content_hash != file.content_hash:
        return False
    return (
        classification_confidence(analysis, expected) == "high"
        and bool(analysis_classifications(analysis).intersection(expected))
    )


async def accept_high_confidence_ai_evidence(
    db: AsyncSession,
    profile: ApplicationProfile,
    requirement_keys: list[str],
    _user: User,
) -> dict[str, Any]:
    """Refresh decisions and durably queue documentary checks without provider latency."""
    readiness = await get_program_readiness(db, profile)
    selected_keys = (
        set(requirement_keys)
        if requirement_keys
        else {item.requirement_key for item in readiness.requirements}
    )
    requirements = {
        item.requirement_key: item
        for item in readiness.requirements
        if item.requirement_key in selected_keys
    }
    if selected_keys.difference(requirements):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Requirement not found")
    evidence = [row for item in requirements.values() for row in item.evidence_files]
    accepted = sum(row.ai_decision == "accepted" and row.verified for row in evidence)
    retained = sum(row.ai_decision in {"needs_more", "rejected"} for row in evidence)
    analysis_required = sum(row.ai_decision in {"processing", "failed"} for row in evidence)
    queued_review = None
    needs_document_review = any(
        item.review_checks and not item.verification_required
        and item.status not in {"verified", "waived", "not_applicable"}
        for item in requirements.values()
    )
    if needs_document_review and getattr(profile, "primary_bucket_id", None):
        # Serialize click/double-clicks on the bucket, not on an expensive
        # provider call. The normal scheduler drains the queued review.
        bucket = await db.get(Bucket, profile.primary_bucket_id, with_for_update=True)
        if bucket is not None:
            from app.services import mca_refinance_policy
            policy = await mca_refinance_policy.for_bucket(db, bucket)
            if policy is not None and not policy["auto_underwriting_allowed"]:
                bucket = None  # File/evidence acceptance is retained without queueing underwriting.
        if bucket is not None:
            queued_review = (await db.execute(select(BucketAIReview).where(
                BucketAIReview.bucket_id == bucket.id,
                BucketAIReview.status.in_(["queued", "running"]),
            ).order_by(BucketAIReview.created_at.desc()).limit(1))).scalar_one_or_none()
            if queued_review is None:
                queued_review = BucketAIReview(
                    bucket_id=bucket.id, requested_by_user_id=_user.id,
                    status="queued", provider="bedrock", context_snapshot=bucket.ai_context or {},
                    file_ids=[str(row.file_id) for row in evidence],
                )
                db.add(queued_review)
                await db.flush()
    return {
        "readiness": readiness,
        "reviewed_file_count": len(evidence),
        "verified_file_count": 0,
        "already_verified_count": accepted,
        "retained_for_staff_count": retained,
        "analysis_required_count": analysis_required,
        "queued_review_id": queued_review.id if queued_review else None,
        "review_message": (
            "AI document review is queued. The full file analysis will check every published "
            "document requirement and refresh the evidence when complete." if queued_review else None
        ),
    }


def _policy_key_for_profile(profile: ApplicationProfile) -> str:
    if getattr(profile, "funding_category", None) == mca_funding_policy.PROGRAM_KEY:
        return mca_funding_policy.EVIDENCE_POLICY_KEY
    return {
        "real_estate": "real_estate_baseline",
        "mca": "mca_baseline",
    }.get(profile.vertical, "business_baseline")


async def active_evidence_policies(
    db: AsyncSession, profile_id: uuid.UUID
) -> list[ApplicationEvidencePolicySelection]:
    return list(
        (
            await db.execute(
                select(ApplicationEvidencePolicySelection)
                .where(
                    ApplicationEvidencePolicySelection.profile_id == profile_id,
                    ApplicationEvidencePolicySelection.replaced_at.is_(None),
                )
                .order_by(ApplicationEvidencePolicySelection.selected_at)
            )
        )
        .scalars()
        .all()
    )


async def ensure_evidence_policy(
    db: AsyncSession, profile: ApplicationProfile
) -> list[ApplicationEvidencePolicySelection]:
    wanted_key = _policy_key_for_profile(profile)
    active = await active_evidence_policies(db, profile.id)
    matching = [item for item in active if item.policy_key == wanted_key]
    if matching:
        return matching
    timestamp = now()
    for item in active:
        item.replaced_at = timestamp
    playbooks = list(
        (
            await db.execute(
                select(AIPlaybookTemplate).where(
                    AIPlaybookTemplate.playbook_type == "evidence_policy",
                    AIPlaybookTemplate.product_key == wanted_key,
                    AIPlaybookTemplate.status == "published",
                    AIPlaybookTemplate.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    playbooks.sort(
        key=lambda row: (
            1 if row.owner_type == "funding" else 0,
            row.version,
            row.published_at or row.created_at,
            str(row.id),
        ),
        reverse=True,
    )
    if not playbooks:
        return []
    playbook = playbooks[0]
    policy = ApplicationEvidencePolicySelection(
        profile_id=profile.id,
        playbook_id=playbook.id,
        playbook_version=playbook.version,
        policy_key=wanted_key,
        policy_name=playbook.name,
        selected_at=timestamp,
    )
    db.add(policy)
    await db.flush()
    return [policy]


async def override_evidence_decision(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    requirement_key: str,
    file_id: uuid.UUID,
    payload: EvidenceDecisionOverride,
    user: User,
) -> ApplicationProgramReadiness:
    if isinstance(db, AsyncSession):
        from app.services.document_version_selection import document_file_ids, lock_document_roots

        with db.no_autoflush:
            scoped_ids = await profiles._profile_evidence_file_ids(db, profile)
            if file_id not in scoped_ids:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found on this application")
            version_file = await db.get(BucketFile, file_id)
            await lock_document_roots(db, [version_file])
            if file_id not in await document_file_ids(db, [file_id], usable=False):
                raise HTTPException(409, "A newer document version exists. Review its latest version instead.")
        # Root before readiness's bucket/profile locks, matching analysis and
        # upload completion. No dirty decision is flushed ahead of that root.
    await get_program_readiness(db, profile)
    state = (
        await db.execute(
            select(ApplicationRequirementState).where(
                ApplicationRequirementState.profile_id == profile.id,
                ApplicationRequirementState.requirement_key == requirement_key,
            )
        )
    ).scalar_one_or_none()
    if state is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Requirement not found")
    link = (
        await db.execute(
            select(ApplicationRequirementEvidence).where(
                ApplicationRequirementEvidence.requirement_state_id == state.id,
                ApplicationRequirementEvidence.file_id == file_id,
                ApplicationRequirementEvidence.removed_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence is not linked to this requirement")
    file = await db.get(BucketFile, file_id)
    if file is None or file.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file not found")
    analysis = (
        await db.execute(
            select(BucketFileAnalysis)
            .where(BucketFileAnalysis.bucket_file_id == file.id)
            .order_by(
                BucketFileAnalysis.analysis_version.desc(),
                BucketFileAnalysis.created_at.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    current = (await _latest_evidence_decisions(db, [link])).get(link.id)
    content_hash = (
        file.content_hash
        or (analysis.content_hash if analysis else None)
        or hashlib.sha256(f"pending:{file.id}".encode()).hexdigest()
    )
    analysis_version = analysis.analysis_version if analysis else 0
    raw_key = ":".join(
        (
            "staff-evidence-v1",
            str(link.id),
            content_hash,
            str(analysis_version),
            payload.decision,
            payload.reason_code,
            payload.reason.strip(),
        )
    )
    context_key = hashlib.sha256(raw_key.encode()).hexdigest()
    if (
        current is not None
        and current.actor_kind == "staff"
        and current.idempotency_key.startswith(f"{context_key}:")
    ):
        decision = current
    else:
        idempotency_key = _evidence_decision_transition_key(
            context_key, current.id if current else None
        )
        decision = (
            await db.execute(
                select(ApplicationRequirementEvidenceDecision).where(
                    ApplicationRequirementEvidenceDecision.idempotency_key
                    == idempotency_key
                )
            )
        ).scalar_one_or_none()
        if decision is None:
            decision = ApplicationRequirementEvidenceDecision(
                requirement_evidence_id=link.id,
                analysis_id=analysis.id if analysis else None,
                content_hash=content_hash,
                analysis_version=analysis_version,
                policy_version=current.policy_version if current else 1,
                decision=payload.decision,
                reason_code=payload.reason_code,
                explanation=payload.reason.strip(),
                confidence=analysis.confidence if analysis else None,
                actor_kind="staff",
                actor_user_id=user.id,
                supersedes_decision_id=current.id if current else None,
                idempotency_key=idempotency_key,
            )
            db.add(decision)
    if payload.decision == "accepted":
        from app.services.document_versions import complete_analysis

        if isinstance(getattr(db, "info", None), dict):
            if not await complete_analysis(db, file, usable=True, content_hash=content_hash):
                raise HTTPException(409, "A newer document version exists. Review its latest version instead.")
        link.verified_at = now()
        link.verified_by_user_id = user.id
        link.reason = payload.reason.strip()
    else:
        if isinstance(getattr(db, "info", None), dict) and payload.decision == "rejected":
            from app.services.document_versions import mark_received

            file.document_version_status = "rejected"
            file.is_current_document_version = False
            await mark_received(db, file)
        link.verified_at = None
        link.verified_by_user_id = None
        link.reason = payload.reason.strip()
    await db.flush()
    return await get_program_readiness(db, profile)


async def reconcile_profiles_for_file(db: AsyncSession, file: BucketFile) -> list[uuid.UUID]:
    rows = await profiles.affected_profiles_for_file(db, file)
    profile_ids: list[uuid.UUID] = []
    for profile in rows:
        await get_program_readiness(db, profile)
        profile_ids.append(profile.id)
    return profile_ids


def validate_playbook_rules(rules: dict[str, Any] | None) -> None:
    validate_rules(rules)
