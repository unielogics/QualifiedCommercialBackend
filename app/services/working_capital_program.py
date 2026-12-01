"""Stable working-capital integration fields. All policy values belong to Programs."""

from fastapi import HTTPException
from sqlalchemy import select

from app.models.ai_playbook import AICollectionRequirement, AIPlaybookTemplate
from app.models.funding_program import FundingProgramCatalog
from app.schemas.funding_program import PRIVATE_WORKING_CAPITAL_KEY
from app.services import funding_programs

PROGRAM_KEY = PRIVATE_WORKING_CAPITAL_KEY
FINANCIAL_FIELDS = frozenset({
    "annual_revenue", "monthly_revenue", "years_in_business", "average_daily_balance", "credit_score",
})

def unconfigured_baseline(name, scopes):
    return {
        "program_key": PROGRAM_KEY, "name": name or "Working Capital", "version": "unconfigured",
        "source_urls": [], "source_notes": ["Publish a reviewed criteria version in Programs."],
        "rules": {}, "financial_limits": None, "requirements": [], "scopes": scopes, "needs_review": True,
    }


async def locked_program(db):
    row = await db.scalar(select(FundingProgramCatalog).where(
        FundingProgramCatalog.program_key == PROGRAM_KEY,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Program not found")
    return row


async def published_version_with_requirements(db, program_id):
    version = (await funding_programs.published_versions_by_program(db, [program_id])).get(program_id)
    if version is None:
        return None
    requirements = (await db.execute(
        select(AICollectionRequirement).where(AICollectionRequirement.playbook_id == version.id)
        .order_by(AICollectionRequirement.display_order, AICollectionRequirement.requirement_key)
    )).scalars().all()
    return funding_programs._version_read(version, list(requirements))


async def validate_criteria_for_publication(db, program, playbook_id):
    from app.services.quidity_working_capital import private_metadata

    playbook = (await db.execute(select(AIPlaybookTemplate).where(
        AIPlaybookTemplate.id == playbook_id, AIPlaybookTemplate.funding_program_id == program.id,
    ).with_for_update())).scalar_one_or_none()
    if playbook is None:
        raise HTTPException(404, "Program version not found")
    if private_metadata(playbook.rules) is None:
        raise HTTPException(422, detail=funding_programs._field_validation_detail(
            "rules", "private_working_capital",
            message="Publish requires a valid working capital directory, structure, and pricing policy.",
        ))
