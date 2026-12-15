from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity import Activity
from app.models.ai_playbook import AICollectionRequirement, AIPlaybookTemplate
from app.models.application_profile import ApplicationProfile, ApplicationProgramSelection
from app.models.funding_program import (
    FundingProgramCatalog,
    FundingProgramCommercialTerms,
    FundingProgramScope,
)
from app.models.user import User
from app.schemas.funding_program import (
    INTERNAL_FUNDING_PROGRAM_KEYS,
    FundingProgramCatalogItem,
    FundingProgramCommercialTermsCreate,
    FundingProgramCommercialTermsRead,
    FundingProgramCreate,
    FundingProgramFinancialLimits,
    FundingProgramRetireRequest,
    FundingProgramScopePatch,
    FundingProgramScopeRead,
    FundingProgramVersionCreate,
    FundingProgramVersionRead,
    PublicFundingProgramCatalogItem,
)
from app.services.mca_refinance_policy import MAX_AMOUNT, MAX_TERM_MONTHS
from app.services.program_rules import ProgramRuleError, uses_annual_ebitda, validate_rules


def _now() -> datetime:
    return datetime.now(UTC)


def _audit_reason(reason: str | None, fallback: str) -> str:
    """Keep the audit ledger descriptive without forcing an operator note."""

    return (reason or "").strip() or fallback


def _field_validation_detail(
    *path: str,
    message: str,
    input_value: Any = None,
) -> list[dict[str, Any]]:
    """Return the same field-addressable shape as FastAPI request validation."""

    return [
        {
            "type": "value_error",
            "loc": ["body", *path],
            "msg": message,
            "input": input_value,
        }
    ]


def _validate_program_rules_or_422(rules: dict[str, Any] | None) -> None:
    try:
        validate_rules(rules, enforce_supported_fields=True)
    except ProgramRuleError as exc:
        field = "fit"
        input_value = (rules or {}).get("fit")
        if rules and "recommendation_preferences" in rules:
            fit_only = dict(rules)
            fit_only.pop("recommendation_preferences", None)
            try:
                validate_rules(fit_only, enforce_supported_fields=True)
            except ProgramRuleError:
                # Prefer the first actionable eligibility error when both
                # sections are invalid; a later retry will then address the
                # preference section.
                pass
            else:
                field = "recommendation_preferences"
                input_value = rules.get("recommendation_preferences")
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_field_validation_detail(
                "rules",
                field,
                message=str(exc),
                input_value=input_value,
            ),
        ) from exc


def _validate_specialist_financial_rules(program_key: str, rules: dict | None) -> None:
    if program_key.startswith("arf_") and uses_annual_ebitda(rules):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_field_validation_detail(
                "rules", "fit", message="ARF uses its separately reviewed specialist policy. Annual EBITDA rules and financial_limits are not supported on this route and cannot be published or silently ignored.",
            ),
        )


def _version_read(
    playbook: AIPlaybookTemplate,
    requirements: list[AICollectionRequirement],
) -> FundingProgramVersionRead:
    # A malformed manual/legacy metadata record must remain editable. Keep
    # its raw rules visible; create/publish still reject invalid policy data.
    try:
        financial_limits = FundingProgramFinancialLimits.model_validate((playbook.rules or {}).get("financial_limits"))
    except ValidationError:
        financial_limits = None
    return FundingProgramVersionRead(
        playbook_id=playbook.id,
        version=playbook.version,
        status=playbook.status,
        rules=dict(playbook.rules or {}),
        financial_limits=financial_limits,
        requirements=[
            {
                "requirement_key": row.requirement_key,
                "requirement_kind": getattr(row, "requirement_kind", "document"),
                "canonical_key": getattr(row, "canonical_key", None),
                "collection_config": dict(getattr(row, "collection_config", None) or {}),
                "label": row.label,
                "category": row.category,
                "required_level": row.required_level,
                "applies_when": row.applies_when,
                "blocks_stage": row.blocks_stage,
                "visibility": list(row.visibility or []),
                "can_underwriter_waive": row.can_underwriter_waive,
                "verification_required": row.verification_required,
                "expiration_days": row.expiration_days,
                "ai_request_message_template": row.ai_request_message_template,
                "completion_mode": row.completion_mode,
                "display_order": row.display_order,
                "objective_text": row.objective_text or "",
                "completion_criteria": row.completion_criteria or "",
                "review_checks": list(getattr(row, "review_checks", None) or []),
            }
            for row in requirements
        ],
        published_at=playbook.published_at,
    )


async def catalog_rows(
    db: AsyncSession,
    *,
    include_retired: bool = False,
) -> list[FundingProgramCatalog]:
    query = select(FundingProgramCatalog)
    if not include_retired:
        query = query.where(FundingProgramCatalog.status == "active")
    return list(
        (
            await db.execute(
                query.order_by(
                    FundingProgramCatalog.display_order,
                    FundingProgramCatalog.name,
                )
            )
        )
        .scalars()
        .all()
    )


async def scopes_by_program(
    db: AsyncSession,
    program_ids: list[uuid.UUID],
    *,
    active_only: bool = True,
) -> dict[uuid.UUID, list[FundingProgramScope]]:
    if not program_ids:
        return {}
    query = select(FundingProgramScope).where(FundingProgramScope.program_id.in_(program_ids))
    if active_only:
        query = query.where(FundingProgramScope.is_active.is_(True))
    rows = list(
        (
            await db.execute(
                query.order_by(
                    FundingProgramScope.vertical,
                    FundingProgramScope.scope_key,
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[uuid.UUID, list[FundingProgramScope]] = defaultdict(list)
    for row in rows:
        grouped[row.program_id].append(row)
    return grouped


async def retired_program_keys(db: AsyncSession, program_keys: list[str]) -> set[str]:
    """Name which of these program keys belong to a retired catalog row.

    A selection records its program as a plain string, so "absent from the
    active catalog" cannot tell a retired program apart from a key that was
    never catalogued at all.  Only a row that exists and reads `retired`
    counts, which keeps the distinction honest for the file that still has it
    selected.
    """

    keys = {key for key in program_keys if key}
    if not keys or not hasattr(db, "execute"):
        return set()
    return set(
        (
            await db.execute(
                select(FundingProgramCatalog.program_key).where(
                    FundingProgramCatalog.program_key.in_(keys),
                    FundingProgramCatalog.status == "retired",
                )
            )
        )
        .scalars()
        .all()
    )


def authoritative_published_versions(
    playbooks: list[AIPlaybookTemplate],
) -> dict[uuid.UUID, AIPlaybookTemplate]:
    """Resolve one approved version per program consistently for every consumer.

    Normal publication archives older rows, but legacy imports and interrupted
    transactions can leave more than one published/active row. Version is the
    primary authority; publication time and id only provide deterministic tie
    breaking. Owner type must not let an older row shadow a newer approved one.
    """

    selected: dict[uuid.UUID, AIPlaybookTemplate] = {}
    for row in playbooks:
        if (
            row.funding_program_id is None
            or row.playbook_type != "loan_product"
            or row.status != "published"
            or not row.is_active
        ):
            continue
        current = selected.get(row.funding_program_id)
        row_timestamp = row.published_at or row.created_at
        row_key = (
            int(row.version or 0),
            row_timestamp.isoformat() if row_timestamp is not None else "",
            str(row.id),
        )
        if current is not None:
            current_timestamp = current.published_at or current.created_at
            current_key = (
                int(current.version or 0),
                current_timestamp.isoformat() if current_timestamp is not None else "",
                str(current.id),
            )
        else:
            current_key = None
        if current_key is None or row_key > current_key:
            selected[row.funding_program_id] = row
    return selected


async def published_versions_by_program(
    db: AsyncSession,
    program_ids: list[uuid.UUID],
) -> dict[uuid.UUID, AIPlaybookTemplate]:
    if not program_ids:
        return {}
    rows = list(
        (
            await db.execute(
                select(AIPlaybookTemplate).where(
                    AIPlaybookTemplate.playbook_type == "loan_product",
                    AIPlaybookTemplate.status == "published",
                    AIPlaybookTemplate.is_active.is_(True),
                    AIPlaybookTemplate.funding_program_id.in_(program_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    return authoritative_published_versions(rows)


async def commercial_terms_by_program(
    db: AsyncSession,
    program_ids: list[uuid.UUID],
    *,
    include_drafts: bool,
) -> dict[uuid.UUID, list[FundingProgramCommercialTerms]]:
    if not program_ids:
        return {}
    query = select(FundingProgramCommercialTerms).where(
        FundingProgramCommercialTerms.program_id.in_(program_ids)
    )
    if not include_drafts:
        query = query.where(FundingProgramCommercialTerms.status == "published")
    rows = list(
        (
            await db.execute(
                query.order_by(
                    FundingProgramCommercialTerms.program_id,
                    FundingProgramCommercialTerms.version.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    result: dict[uuid.UUID, list[FundingProgramCommercialTerms]] = defaultdict(list)
    for row in rows:
        result[row.program_id].append(row)
    return result


async def published_qc_fee_cap_for_profile(
    db: AsyncSession, profile: ApplicationProfile
) -> float | None:
    """Return only explicitly configured, applicable published program limits."""

    mca_category_aliases = {
        "mca",
        "mca_refi",
        "mca_refinance",
        "merchant_cash_advance",
        "merchant_cash_advance_refinance",
    }
    mca_vertical_aliases = {
        "mca",
        "mca_refinance",
        "merchant_cash_advance",
        "merchant_cash_advance_refinance",
    }
    funding_key = (getattr(profile, "funding_category", None) or "").strip().casefold()
    vertical_key = (getattr(profile, "vertical", None) or "").strip().casefold()
    is_mca = funding_key in mca_category_aliases or vertical_key in mca_vertical_aliases
    if not hasattr(db, "execute"):
        return None
    selected_keys = set(
        (
            await db.execute(
                select(ApplicationProgramSelection.program_key).where(
                    ApplicationProgramSelection.profile_id == profile.id,
                    ApplicationProgramSelection.removed_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not selected_keys:
        from app.models.application_terms import ApplicationTermSheet
        # The current version's exact product is stronger provenance than a
        # broad intake category; no amount/tenor inference is used.
        current_key = (await db.execute(select(ApplicationTermSheet.program_key).where(
            ApplicationTermSheet.profile_id == profile.id, ApplicationTermSheet.is_current.is_(True),
        ))).scalar_one_or_none()
        if current_key:
            selected_keys.add(current_key)
    # Explicitly selected programs define this financing. Its intake category
    # must not silently add another product's limits after staff changes program.
    if is_mca and not selected_keys:
        selected_keys.add("mca_refinance")
    if not selected_keys:
        return None
    caps = list(
        (
            await db.execute(
                select(FundingProgramCommercialTerms.qc_fee_cap_percent)
                .join(
                    FundingProgramCatalog,
                    FundingProgramCatalog.id == FundingProgramCommercialTerms.program_id,
                )
                .where(
                    FundingProgramCatalog.program_key.in_(selected_keys),
                    FundingProgramCommercialTerms.status == "published",
                    FundingProgramCommercialTerms.qc_fee_cap_percent.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return min(float(value) for value in caps) if caps else None


async def qc_fee_cap_review_for_profile(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    proposed_points: object | None = None,
) -> dict[str, object]:
    """Canonical commercial-term review shared by every economics write path."""

    cap = await published_qc_fee_cap_for_profile(db, profile)
    points_value = profile.forecast_fee_points if proposed_points is None else proposed_points
    unresolved = False
    if proposed_points is None and getattr(profile, "deal_budget", None):
        from app.services.deal_budget import origination_points, snapshot
        from app.services.fee_economics import pricing_loan_amount
        amount = pricing_loan_amount(profile)
        points_value, unresolved = origination_points(snapshot(profile), amount)
        if unresolved:
            points_value = None
    points = float(points_value) if points_value is not None else None
    review_required = bool(cap is not None and points is not None and points > cap)
    return {
        "applicable": cap is not None,
        "qc_fee_cap_percent": cap,
        "current_qc_fee_percent": points,
        "review_required": review_required,
        "requires_loan_or_pricing": unresolved,
        "reason": "legacy_qc_fee_above_published_cap" if review_required else None,
        "fee_label": "QC origination/success fee",
        "separate_from": ["borrower_apr", "factor_rate", "lender_fees", "consulting_fees"],
    }


async def enforce_qc_fee_cap_for_profile(
    db: AsyncSession,
    profile: ApplicationProfile,
    proposed_points: object | None,
    *,
    field: str = "forecast_fee_points",
) -> dict[str, object]:
    review = await qc_fee_cap_review_for_profile(
        db, profile, proposed_points=proposed_points
    )
    if review["review_required"]:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "QC origination/success fee exceeds the published program cap",
                "field": field,
                "maximum": review["qc_fee_cap_percent"],
                "current": review["current_qc_fee_percent"],
                "program": "configured_funding_program",
                "review_required": True,
                "fee_label": review["fee_label"],
            },
        )
    return review


def _commercial_terms_read(
    row: FundingProgramCommercialTerms | None,
    *,
    program_key: str | None = None,
) -> FundingProgramCommercialTermsRead | None:
    if row is None:
        return None
    result = FundingProgramCommercialTermsRead.model_validate(row)
    if program_key != "mca_refinance":
        return result
    # Project today's intrinsic ceilings without changing the immutable
    # historical version or pretending a legacy open range is still offered.
    maximum_amount = min(result.maximum_amount, MAX_AMOUNT) if result.maximum_amount is not None else MAX_AMOUNT
    maximum_term = min(result.maximum_term_months, MAX_TERM_MONTHS) if result.maximum_term_months is not None else MAX_TERM_MONTHS
    disclosure = "Standard MCA refinance is limited to $350,000, terms up to 10 years, and no more than two active MCAs, subject to qualification. Applications with more than two active MCAs are accepted for manual review; automatic underwriting is unavailable."
    return result.model_copy(update={
        "maximum_amount": maximum_amount,
        "maximum_term_months": maximum_term,
        "minimum_amount": result.minimum_amount if result.minimum_amount is None or result.minimum_amount <= maximum_amount else None,
        "minimum_term_months": result.minimum_term_months if result.minimum_term_months is None or result.minimum_term_months <= maximum_term else None,
        "disclosures": list(dict.fromkeys([*result.disclosures, disclosure])),
    })


def _validate_mca_commercial_limits(program_key: str, values: Any) -> None:
    if program_key == "merchant_cash_advance":
        from app.services.mca_funding_policy import MAX_FACTOR, MIN_FACTOR

        if getattr(values, "pricing_basis", None) != "factor_rate":
            raise HTTPException(422, detail=_field_validation_detail(
                "pricing_basis", message="Standard MCA pricing uses a factor rate, not APR.",
                input_value=getattr(values, "pricing_basis", None)))
        for field in ("minimum_pricing", "maximum_pricing"):
            value = getattr(values, field, None)
            if value is None or not float(MIN_FACTOR) <= float(value) <= float(MAX_FACTOR):
                raise HTTPException(422, detail=_field_validation_detail(
                    field, message="Standard MCA factor pricing must be between 1.22x and 1.38x.",
                    input_value=float(value) if value is not None else None))
        return
    if program_key != "mca_refinance":
        return
    for field, maximum in (("minimum_amount", MAX_AMOUNT), ("maximum_amount", MAX_AMOUNT),
                           ("minimum_term_months", MAX_TERM_MONTHS), ("maximum_term_months", MAX_TERM_MONTHS)):
        value = getattr(values, field, None)
        if value is not None and value > maximum:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=_field_validation_detail(
                field, message=f"MCA refinance {field.replace('_', ' ')} cannot exceed the program maximum of {maximum:,}",
                input_value=float(value),
            ))


async def public_catalog(db: AsyncSession) -> list[PublicFundingProgramCatalogItem]:
    # Counterparty-specific identities belong only in the authenticated desk.
    # Public business-capital copy has a separate, source-free projection.
    rows = [row for row in await catalog_rows(db) if not row.program_key.startswith("arf_") and row.program_key not in INTERNAL_FUNDING_PROGRAM_KEYS]
    scopes = await scopes_by_program(db, [row.id for row in rows])
    terms = await commercial_terms_by_program(db, [row.id for row in rows], include_drafts=False)
    return [
        PublicFundingProgramCatalogItem(
            program_key=row.program_key,
            public_slug=row.public_slug,
            name=row.name,
            short_description=row.short_description,
            display_order=row.display_order,
            verticals=list(dict.fromkeys(scope.vertical for scope in scopes.get(row.id, []))),
            commercial_terms=_commercial_terms_read((terms.get(row.id) or [None])[0], program_key=row.program_key),
        )
        for row in rows
    ]


async def new_loan_ucc_by_program(db: AsyncSession) -> dict[str, bool]:
    """Current staff planning settings. A missing key means no decision was recorded."""
    rows = await db.execute(
        select(FundingProgramCatalog.program_key, FundingProgramCatalog.new_loan_ucc).where(
            FundingProgramCatalog.status == "active",
            FundingProgramCatalog.new_loan_ucc.is_not(None),
        )
    )
    return {key: value for key, value in rows}


async def admin_catalog(db: AsyncSession) -> list[FundingProgramCatalogItem]:
    rows = await catalog_rows(db, include_retired=True)
    program_ids = [row.id for row in rows]
    # The editable catalog contract intentionally excludes retired scope rows.
    # Scope writes replace their rows and do not carry an ``is_active`` field;
    # returning an inactive legacy row here would therefore reactivate it on an
    # otherwise unrelated save.
    scopes = await scopes_by_program(db, program_ids)
    commercial_terms = await commercial_terms_by_program(db, program_ids, include_drafts=True)
    playbooks = (
        list(
            (
                await db.execute(
                    select(AIPlaybookTemplate)
                    .where(AIPlaybookTemplate.funding_program_id.in_(program_ids))
                    .order_by(
                        AIPlaybookTemplate.funding_program_id,
                        AIPlaybookTemplate.version.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        if program_ids
        else []
    )
    requirements = (
        list(
            (
                await db.execute(
                    select(AICollectionRequirement).where(
                        AICollectionRequirement.playbook_id.in_([row.id for row in playbooks])
                    )
                )
            )
            .scalars()
            .all()
        )
        if playbooks
        else []
    )
    requirements_by_playbook: dict[uuid.UUID, list[AICollectionRequirement]] = defaultdict(list)
    for requirement in requirements:
        requirements_by_playbook[requirement.playbook_id].append(requirement)
    playbooks_by_program: dict[uuid.UUID, list[AIPlaybookTemplate]] = defaultdict(list)
    for playbook in playbooks:
        playbooks_by_program[playbook.funding_program_id].append(playbook)
    published_by_program = authoritative_published_versions(playbooks)

    result: list[FundingProgramCatalogItem] = []
    for row in rows:
        versions = playbooks_by_program.get(row.id, [])
        published = published_by_program.get(row.id)
        result.append(
            FundingProgramCatalogItem(
                id=row.id,
                program_key=row.program_key,
                public_slug=row.public_slug,
                name=row.name,
                short_description=row.short_description,
                aliases=list(row.aliases or []),
                display_order=row.display_order,
                new_loan_ucc=row.new_loan_ucc,
                status=row.status,
                scopes=[
                    FundingProgramScopeRead.model_validate(item) for item in scopes.get(row.id, [])
                ],
                published_version=(
                    _version_read(published, requirements_by_playbook.get(published.id, []))
                    if published
                    else None
                ),
                draft_versions=[
                    _version_read(item, requirements_by_playbook.get(item.id, []))
                    for item in versions
                    if item.status == "draft"
                ],
                published_commercial_terms=_commercial_terms_read(
                    next(
                        (term for term in commercial_terms.get(row.id, []) if term.status == "published"),
                        None,
                    )
                ),
                draft_commercial_terms=[
                    FundingProgramCommercialTermsRead.model_validate(term)
                    for term in commercial_terms.get(row.id, [])
                    if term.status == "draft"
                ],
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    from app.services.blueprint_programs import program_readiness

    for item in result:
        item.blueprint_readiness = program_readiness(item)
    return result


async def create_commercial_terms(
    db: AsyncSession,
    program: FundingProgramCatalog,
    payload: FundingProgramCommercialTermsCreate,
    user: User,
) -> FundingProgramCommercialTerms:
    _validate_mca_commercial_limits(program.program_key, payload)
    await db.execute(
        select(FundingProgramCatalog.id)
        .where(FundingProgramCatalog.id == program.id)
        .with_for_update()
    )
    latest = (
        await db.execute(
            select(func.max(FundingProgramCommercialTerms.version)).where(
                FundingProgramCommercialTerms.program_id == program.id
            )
        )
    ).scalar_one_or_none()
    row = FundingProgramCommercialTerms(
        program_id=program.id,
        version=int(latest or 0) + 1,
        status="draft",
        minimum_amount=payload.minimum_amount,
        maximum_amount=payload.maximum_amount if payload.maximum_amount is not None or program.program_key != "mca_refinance" else MAX_AMOUNT,
        minimum_term_months=payload.minimum_term_months,
        maximum_term_months=payload.maximum_term_months if payload.maximum_term_months is not None or program.program_key != "mca_refinance" else MAX_TERM_MONTHS,
        pricing_basis=payload.pricing_basis,
        minimum_pricing=payload.minimum_pricing,
        maximum_pricing=payload.maximum_pricing,
        analysis_config=payload.analysis_config.model_dump(mode="json") if payload.analysis_config else None,
        qc_fee_cap_percent=payload.qc_fee_cap_percent,
        qc_fee_default_percent=payload.qc_fee_default_percent,
        disclosures=[item.strip() for item in payload.disclosures if item.strip()],
        source_reference=(payload.source_reference or "").strip() or None,
        effective_date=payload.effective_date,
    )
    db.add(row)
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.commercial_terms_created",
            summary=f"Created commercial terms draft {row.version} for {program.name}",
            payload={
                "program_key": program.program_key,
                "qc_fee_cap_percent": payload.qc_fee_cap_percent,
                "reason": _audit_reason(payload.reason, "Commercial terms draft saved"),
            },
        )
    )
    await db.flush()
    return row


async def publish_commercial_terms(
    db: AsyncSession,
    program: FundingProgramCatalog,
    terms_id: uuid.UUID,
    reason: str | None,
    user: User,
) -> FundingProgramCommercialTerms:
    row = (
        await db.execute(
            select(FundingProgramCommercialTerms).where(
                FundingProgramCommercialTerms.id == terms_id,
                FundingProgramCommercialTerms.program_id == program.id,
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Commercial terms version not found")
    if row.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only draft commercial terms can be published")
    _validate_mca_commercial_limits(program.program_key, row)
    if program.program_key == "mca_refinance":
        if row.maximum_amount is None:
            row.maximum_amount = MAX_AMOUNT
        if row.maximum_term_months is None:
            row.maximum_term_months = MAX_TERM_MONTHS
    current = list(
        (
            await db.execute(
                select(FundingProgramCommercialTerms).where(
                    FundingProgramCommercialTerms.program_id == program.id,
                    FundingProgramCommercialTerms.status == "published",
                )
            )
        )
        .scalars()
        .all()
    )
    for old in current:
        old.status = "retired"
    row.status = "published"
    row.published_at = _now()
    row.published_by_user_id = user.id
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.commercial_terms_published",
            summary=f"Published commercial terms {row.version} for {program.name}",
            payload={
                "program_key": program.program_key,
                "qc_fee_cap_percent": float(row.qc_fee_cap_percent) if row.qc_fee_cap_percent is not None else None,
                "reason": _audit_reason(reason, "Commercial terms published"),
            },
        )
    )
    await db.flush()
    return row


async def catalog_item_or_404(db: AsyncSession, program_key: str) -> FundingProgramCatalog:
    row = (
        await db.execute(
            select(FundingProgramCatalog).where(FundingProgramCatalog.program_key == program_key)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Funding program not found")
    return row


async def _replace_scopes(
    db: AsyncSession,
    program: FundingProgramCatalog,
    scopes: list[Any],
) -> None:
    await db.execute(
        delete(FundingProgramScope).where(FundingProgramScope.program_id == program.id)
    )
    for scope in scopes:
        db.add(
            FundingProgramScope(
                program_id=program.id,
                vertical=scope.vertical,
                scope_key=scope.scope_key,
                intake_variants=list(scope.intake_variants),
                intent_keys=list(scope.intent_keys),
                naics_prefixes=list(scope.naics_prefixes),
                excluded_naics_prefixes=list(scope.excluded_naics_prefixes),
                industry_keys=list(scope.industry_keys),
                required_fact_keys=list(scope.required_fact_keys),
            )
        )


async def create_program(
    db: AsyncSession,
    payload: FundingProgramCreate,
    user: User,
) -> FundingProgramCatalog:
    existing = (
        await db.execute(
            select(FundingProgramCatalog.id).where(
                (FundingProgramCatalog.program_key == payload.program_key)
                | (FundingProgramCatalog.public_slug == payload.public_slug)
            )
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "Program key or public slug already exists")
    row = FundingProgramCatalog(
        program_key=payload.program_key,
        public_slug=payload.public_slug,
        name=payload.name.strip(),
        short_description=(payload.short_description or "").strip() or None,
        aliases=list(dict.fromkeys(payload.aliases)),
        display_order=payload.display_order,
        new_loan_ucc=payload.new_loan_ucc,
        created_by_user_id=user.id,
    )
    db.add(row)
    await db.flush()
    await _replace_scopes(db, row, payload.scopes)
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.created",
            summary=f"Created funding program {row.name}",
            payload={"program_key": row.program_key, "new_loan_ucc": row.new_loan_ucc},
        )
    )
    return row


async def update_program(
    db: AsyncSession,
    program: FundingProgramCatalog,
    payload: FundingProgramScopePatch,
    user: User,
) -> None:
    before = {
        "name": program.name,
        "short_description": program.short_description,
        "display_order": program.display_order,
        "new_loan_ucc": program.new_loan_ucc,
    }
    if payload.name is not None:
        program.name = payload.name.strip()
    if "short_description" in payload.model_fields_set:
        program.short_description = (payload.short_description or "").strip() or None
    if payload.display_order is not None:
        program.display_order = payload.display_order
    if "new_loan_ucc" in payload.model_fields_set:
        program.new_loan_ucc = payload.new_loan_ucc
    if payload.scopes is not None:
        await _replace_scopes(db, program, payload.scopes)
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.updated",
            summary=f"Updated funding program {program.name}",
            payload={
                "program_key": program.program_key,
                "before": before,
                "new_loan_ucc": program.new_loan_ucc,
                "reason": _audit_reason(
                    payload.reason,
                    "Program details and availability updated",
                ),
            },
        )
    )


async def create_version(
    db: AsyncSession,
    program: FundingProgramCatalog,
    payload: FundingProgramVersionCreate,
    user: User,
) -> AIPlaybookTemplate:
    _validate_program_rules_or_422(payload.rules)
    _validate_specialist_financial_rules(program.program_key, payload.rules)
    latest_version = (
        await db.execute(
            select(AIPlaybookTemplate.version)
            .where(AIPlaybookTemplate.funding_program_id == program.id)
            .order_by(AIPlaybookTemplate.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    playbook = AIPlaybookTemplate(
        owner_type="funding",
        owner_id=user.id,
        playbook_type="loan_product",
        product_key=program.program_key,
        funding_program_id=program.id,
        name=(payload.name or program.name).strip(),
        description=(payload.description or program.short_description or "").strip() or None,
        rules=dict(payload.rules),
        version=int(latest_version or 0) + 1,
        status="draft",
        is_active=True,
    )
    db.add(playbook)
    await db.flush()
    for item in payload.requirements:
        db.add(
            AICollectionRequirement(
                playbook_id=playbook.id,
                requirement_key=item.requirement_key,
                requirement_kind=item.requirement_kind,
                canonical_key=item.canonical_key,
                collection_config=dict(item.collection_config),
                label=item.label.strip(),
                category=item.category,
                required_level=item.required_level,
                applies_when=item.applies_when,
                blocks_stage=item.blocks_stage,
                visibility=list(item.visibility),
                can_underwriter_waive=item.can_underwriter_waive,
                verification_required=item.verification_required,
                expiration_days=item.expiration_days,
                ai_request_message_template=item.ai_request_message_template,
                display_order=item.display_order,
                objective_text=item.objective_text,
                completion_criteria=item.completion_criteria,
                review_checks=[check.model_dump() for check in item.review_checks],
                completion_mode=item.completion_mode,
            )
        )
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.version_created",
            summary=f"Created draft version {playbook.version} for {program.name}",
            payload={
                "program_key": program.program_key,
                "reason": _audit_reason(payload.reason, "Criteria draft saved"),
            },
        )
    )
    return playbook


async def publish_version(
    db: AsyncSession,
    program: FundingProgramCatalog,
    playbook_id: uuid.UUID,
    reason: str | None,
    user: User,
) -> AIPlaybookTemplate:
    playbook = (
        await db.execute(
            select(AIPlaybookTemplate).where(
                AIPlaybookTemplate.id == playbook_id,
                AIPlaybookTemplate.funding_program_id == program.id,
            )
        )
    ).scalar_one_or_none()
    if playbook is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program version not found")
    if playbook.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft version can be published")
    _validate_program_rules_or_422(playbook.rules)
    _validate_specialist_financial_rules(program.program_key, playbook.rules)
    if not (playbook.rules or {}).get("fit"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_field_validation_detail(
                "rules",
                "fit",
                message="Publish requires at least one validated eligibility rule",
                input_value=(playbook.rules or {}).get("fit"),
            ),
        )
    unresolved = (playbook.rules or {}).get("unresolved_review_items") or []
    if unresolved:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_field_validation_detail(
                "rules",
                "unresolved_review_items",
                message=(
                    "Resolve every imported criteria review item in a new draft before publishing"
                ),
                input_value=unresolved,
            ),
        )
    current = list(
        (
            await db.execute(
                select(AIPlaybookTemplate).where(
                    AIPlaybookTemplate.funding_program_id == program.id,
                    AIPlaybookTemplate.status == "published",
                )
            )
        )
        .scalars()
        .all()
    )
    for row in current:
        row.status = "archived"
        row.is_active = False
    playbook.status = "published"
    playbook.is_active = True
    playbook.published_at = _now()
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.published",
            summary=f"Published {program.name} version {playbook.version}",
            payload={
                "program_key": program.program_key,
                "reason": _audit_reason(reason, "Criteria version published"),
            },
        )
    )
    return playbook


async def retire_program(
    db: AsyncSession,
    program: FundingProgramCatalog,
    payload: FundingProgramRetireRequest,
    user: User,
) -> None:
    program.status = "retired" if payload.retired else "active"
    program.retired_at = _now() if payload.retired else None
    program.retired_by_user_id = user.id if payload.retired else None
    db.add(
        Activity(
            actor_id=user.id,
            actor_label="super_admin",
            kind="funding_program.retired" if payload.retired else "funding_program.restored",
            summary=f"{'Retired' if payload.retired else 'Restored'} funding program {program.name}",
            payload={
                "program_key": program.program_key,
                "reason": _audit_reason(
                    payload.reason,
                    "Funding program retired" if payload.retired else "Funding program restored",
                ),
            },
        )
    )
