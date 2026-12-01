"""Project the *published* Programs rules and routes onto a working-capital review."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_playbook import AIPlaybookTemplate
from app.models.application_profile import ApplicationProgramSelection, ApplicationTaxonomyEntry
from app.models.funding_program import FundingProgramCatalog, FundingProgramScope
from app.services import funding_programs
from app.services import working_capital_program as definition
from app.services.program_rules import ProgramRuleError, evaluate_rules
from app.services.quidity_working_capital import industry_structure_screen, private_metadata


@dataclass(frozen=True)
class PublishedPolicy:
    playbook: AIPlaybookTemplate
    scopes: list[FundingProgramScope]
    naics: frozenset[str]

    @property
    def metadata(self) -> dict | None:
        return private_metadata(self.playbook.rules)


async def _official_codes(db: AsyncSession) -> frozenset[str]:
    return frozenset((await db.execute(select(ApplicationTaxonomyEntry.code).where(
        ApplicationTaxonomyEntry.level == 6, ApplicationTaxonomyEntry.status.in_(["official", "approved"])
    ))).scalars())


async def load_published_policy(db: AsyncSession) -> PublishedPolicy | None:
    program_id = (await db.execute(select(FundingProgramCatalog.id).where(
        FundingProgramCatalog.program_key == definition.PROGRAM_KEY,
        FundingProgramCatalog.status == "active",
    ))).scalar_one_or_none()
    if program_id is None:
        return None
    playbook = (await funding_programs.published_versions_by_program(db, [program_id])).get(program_id)
    if playbook is None or private_metadata(playbook.rules) is None:
        return None
    scopes = (await funding_programs.scopes_by_program(db, [program_id])).get(program_id, [])
    return PublishedPolicy(playbook, scopes, await _official_codes(db))


async def intake_closed_without_policy(db: AsyncSession) -> bool:
    """Only a first-time setup can accept an inquiry while criteria are unavailable."""
    previous_release = select(AIPlaybookTemplate.id).where(
        AIPlaybookTemplate.funding_program_id == FundingProgramCatalog.id,
        AIPlaybookTemplate.playbook_type == "loan_product",
        or_(
            AIPlaybookTemplate.status.in_(("published", "archived")),
            AIPlaybookTemplate.published_at.is_not(None),
        ),
    ).exists()
    blocked = select(FundingProgramCatalog.id).where(
        FundingProgramCatalog.program_key == definition.PROGRAM_KEY,
        or_(FundingProgramCatalog.status != "active", previous_release),
    )
    return await db.scalar(blocked) is not None


async def policies_for_profiles(db: AsyncSession, profile_ids: list[UUID]) -> dict[UUID, PublishedPolicy | None]:
    """Pinned criteria follow the existing file. New reviews use the active published version."""
    if not profile_ids:
        return {}
    current = await load_published_policy(db)
    policies = dict.fromkeys(profile_ids, current)
    pins = (await db.execute(select(ApplicationProgramSelection, AIPlaybookTemplate)
        .outerjoin(AIPlaybookTemplate, AIPlaybookTemplate.id == ApplicationProgramSelection.playbook_id)
        .where(ApplicationProgramSelection.profile_id.in_(profile_ids),
               ApplicationProgramSelection.program_key == definition.PROGRAM_KEY,
               ApplicationProgramSelection.removed_at.is_(None)))).all()
    if not pins:
        return policies
    # Retired programs can still have active file selections. Their criteria
    # remain auditable, including when the currently published version changes.
    catalog_id = (await db.execute(select(FundingProgramCatalog.id).where(
        FundingProgramCatalog.program_key == definition.PROGRAM_KEY
    ))).scalar_one_or_none()
    scopes = (await funding_programs.scopes_by_program(db, [catalog_id])).get(catalog_id, []) if catalog_id else []
    codes = current.naics if current else await _official_codes(db)
    for selection, playbook in pins:
        valid = (playbook is not None and playbook.funding_program_id == catalog_id
                 and playbook.playbook_type == "loan_product" and playbook.version == selection.playbook_version
                 and playbook.status in {"published", "archived"} and private_metadata(playbook.rules) is not None)
        policies[selection.profile_id] = PublishedPolicy(playbook, scopes, codes) if valid else None
    return policies


def screen_from_policy(policy: PublishedPolicy | None, facts: dict) -> dict:
    from app.services.application_programs import _catalog_scope_match, _rule_fields

    if policy is None or policy.metadata is None or not (policy.playbook.rules or {}).get("fit"):
        return {"screen": "review", "reasons": ["The program has no active published screening criteria."],
                "criteria_version": None}
    rules = policy.playbook.rules
    structure = industry_structure_screen(facts, policy.metadata)
    context = {
        **{f"quidity_{key}": facts.get(key) for key in definition.FINANCIAL_FIELDS},
        "vertical": "main_street", "funding_category": definition.PROGRAM_KEY, "intent": definition.PROGRAM_KEY,
        "industry_key": facts.get("industry_id"), "naics_code": facts.get("naics_code"),
        "naics_code_valid": facts.get("naics_code") in policy.naics,
        "annual_revenue": facts.get("annual_revenue"), "credit_score": facts.get("credit_score"),
        "business_age_years": facts.get("years_in_business"),
        "quidity_working_capital_fit": {"potential_fit": True, "review": None, "outside_guidelines": False}[structure["screen"]],
    }
    scope_state, scope_reasons = _catalog_scope_match(policy.scopes, context)
    try:
        result = evaluate_rules(rules, context)
    except ProgramRuleError:
        return {"screen": "review", "reasons": ["Staff must review the published screening criteria."],
                "criteria_version": policy.playbook.version}
    if scope_state is False or result.state == "fail":
        screen = "outside_guidelines"
    elif scope_state is None or result.state != "pass":
        screen = "review"
    else:
        screen = "potential_fit"
    reasons = list(scope_reasons)
    # Only report failed/missing branches when the combined expression actually
    # needs them. One failed alternative can still be a successful OR expression.
    if result.state != "pass":
        for item in result.results:
            if item["field"] == "quidity_working_capital_fit" or item["status"] == "pass":
                continue
            field = item["field"].removeprefix("quidity_").replace("_", " ")
            if item["status"] == "unknown":
                reasons.append(f"Confirm {field} for this screen.")
            elif item["operator"] == "gte" and not item.get("negated"):
                reasons.append(f"The published minimum for {field} is {item['required']:,}.")
            else:
                reasons.append(f"Review the published condition for {field}.")
    if ("quidity_working_capital_fit" in _rule_fields(rules["fit"])
            and structure["screen"] != "potential_fit" and result.state != "pass"):
        reasons.extend(structure["reasons"])
    if not reasons:
        reasons.append("The submitted information meets the published initial screening criteria." if screen == "potential_fit"
                       else "Staff must review the submitted information against the published criteria.")
    return {"screen": screen, "reasons": list(dict.fromkeys(reasons)), "criteria_version": policy.playbook.version}


async def screen_for_review(db: AsyncSession, facts: dict) -> dict:
    return screen_from_policy(await load_published_policy(db), facts)
