from __future__ import annotations

# ruff: noqa: B008
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_role
from app.enums import Role
from app.models.user import User
from app.routers.ultraflex_application import admin_router as ultraflex_admin_router
from app.schemas.funding_program import (
    FundingProgramCatalogItem,
    FundingProgramCommercialTermsCreate,
    FundingProgramCreate,
    FundingProgramPublishRequest,
    FundingProgramRetireRequest,
    FundingProgramScopePatch,
    FundingProgramScopeWrite,
    FundingProgramVersionCreate,
    PublicFundingProgramCatalogItem,
)
from app.schemas.funding_program_baseline import FundingProgramBaselineRead
from app.services import (
    application_programs,
    capital_readiness,
    funding_programs,
    public_funding_programs,
    ultraflex_policy,
    working_capital_import,
    working_capital_program,
)
from app.services.funding_program_baselines import suggested_baseline
from app.services.working_capital_program import PROGRAM_KEY as PRIVATE_WORKING_CAPITAL

public_router = APIRouter(prefix="/public/funding-programs", tags=["funding-programs"])
admin_router = APIRouter(prefix="/admin/funding-programs", tags=["funding-programs"])
admin_router.include_router(ultraflex_admin_router)


@admin_router.get("/ultraflex-bank-screen", response_model=ultraflex_policy.Policy)
async def read_ultraflex_bank_screen(
    _: User = Depends(require_role(Role.SUPER_ADMIN)), db: AsyncSession = Depends(get_db),
):
    return await ultraflex_policy.read_policy(db)


@admin_router.put("/ultraflex-bank-screen", response_model=ultraflex_policy.Policy)
async def publish_ultraflex_bank_screen(
    payload: ultraflex_policy.PolicyWrite,
    user: User = Depends(require_role(Role.SUPER_ADMIN)), db: AsyncSession = Depends(get_db),
):
    return await ultraflex_policy.publish_policy(db, payload, user.id)


@public_router.get("", response_model=list[PublicFundingProgramCatalogItem])
async def list_public_funding_programs(
    db: AsyncSession = Depends(get_db),
) -> list[PublicFundingProgramCatalogItem]:
    return await public_funding_programs.public_catalog(db)


class PublicTermQuote(BaseModel):
    program_key: str = Field(min_length=2, max_length=64)
    requested_amount: float = Field(gt=0, le=1e12, allow_inf_nan=False)
    annual_revenue: float | None = Field(default=None, ge=0, le=1e12, allow_inf_nan=False)


@public_router.post("/term-quote")
async def public_term_quote(payload: PublicTermQuote, db: AsyncSession = Depends(get_db)):
    from app.services.blueprint_programs import quote_program

    return await quote_program(db, payload.program_key, payload.requested_amount, payload.annual_revenue)


@admin_router.get("", response_model=list[FundingProgramCatalogItem])
async def list_admin_funding_programs(
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    return await funding_programs.admin_catalog(db)


@admin_router.get("/blueprint-health")
async def blueprint_configuration_health(
    _: User = Depends(require_role(Role.SUPER_ADMIN)), db: AsyncSession = Depends(get_db),
):
    from app.services.blueprint_programs import configuration_health

    return await configuration_health(db)


@admin_router.get("/{program_key}/baseline", response_model=FundingProgramBaselineRead)
async def get_funding_program_baseline(
    program_key: str,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> FundingProgramBaselineRead:
    """Read-only suggestion; loading never saves, publishes or changes live routing."""
    program = await funding_programs.catalog_item_or_404(db, program_key)
    grouped = await funding_programs.scopes_by_program(db, [program.id])
    scopes = [
        FundingProgramScopeWrite.model_validate(row, from_attributes=True).model_dump()
        for row in grouped.get(program.id, [])
    ]
    if program_key == PRIVATE_WORKING_CAPITAL:
        version = await working_capital_program.published_version_with_requirements(db, program.id)
        if version:
            provenance = version.rules.get("baseline") or {}
            return FundingProgramBaselineRead.model_validate({
                "program_key": program_key,
                "name": program.name,
                "version": str(version.version),
                "source_urls": provenance.get("source_urls", []),
                "source_notes": provenance.get("source_notes", []),
                "rules": version.rules,
                "financial_limits": version.financial_limits,
                "requirements": [item.model_dump() for item in version.requirements],
                "scopes": scopes,
                "needs_review": True,
            })
        return FundingProgramBaselineRead.model_validate(working_capital_program.unconfigured_baseline(program.name, scopes))
    return FundingProgramBaselineRead.model_validate(
        suggested_baseline(program_key, name=program.name, current_scopes=scopes)
    )


@admin_router.post("/private-import", response_model=working_capital_import.PrivateProgramImportResult)
async def import_private_program(
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
    publish: bool = False,
    create_only: bool = False,
    expected_criteria_version: int | None = Query(None, ge=0),
    expected_terms_version: int | None = Query(None, ge=0),
    expected_digest: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
    expected_catalog_digest: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
) -> working_capital_import.PrivateProgramImportResult:
    """Validate a staff JSON export. Publishing requires the matching preview digest and version numbers."""
    payload, upload_digest = await working_capital_import.read_import(request)
    return await working_capital_import.import_configuration(
        db, user, payload, upload_digest, publish=publish, create_only=create_only,
        expected_criteria_version=expected_criteria_version, expected_terms_version=expected_terms_version,
        expected_digest=expected_digest, expected_catalog_digest=expected_catalog_digest,
    )


@admin_router.post(
    "",
    response_model=list[FundingProgramCatalogItem],
    status_code=status.HTTP_201_CREATED,
)
async def create_funding_program(
    payload: FundingProgramCreate,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    await funding_programs.create_program(db, payload, user)
    await db.commit()
    return await funding_programs.admin_catalog(db)


async def _editable_program(db: AsyncSession, program_key: str):
    if program_key == PRIVATE_WORKING_CAPITAL:
        return await working_capital_program.locked_program(db)
    return await funding_programs.catalog_item_or_404(db, program_key)


@admin_router.patch("/{program_key}", response_model=list[FundingProgramCatalogItem])
async def update_funding_program(
    program_key: str,
    payload: FundingProgramScopePatch,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    await funding_programs.update_program(db, program, payload, user)
    await db.commit()
    return await funding_programs.admin_catalog(db)


@admin_router.post(
    "/{program_key}/versions",
    response_model=list[FundingProgramCatalogItem],
    status_code=status.HTTP_201_CREATED,
)
async def create_funding_program_version(
    program_key: str,
    payload: FundingProgramVersionCreate,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    await funding_programs.create_version(db, program, payload, user)
    await db.commit()
    return await funding_programs.admin_catalog(db)


@admin_router.post(
    "/{program_key}/commercial-terms",
    response_model=list[FundingProgramCatalogItem],
    status_code=status.HTTP_201_CREATED,
)
async def create_funding_program_commercial_terms(
    program_key: str,
    payload: FundingProgramCommercialTermsCreate,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    await funding_programs.create_commercial_terms(db, program, payload, user)
    await db.commit()
    return await funding_programs.admin_catalog(db)


@admin_router.post(
    "/{program_key}/commercial-terms/{terms_id}/publish",
    response_model=list[FundingProgramCatalogItem],
)
async def publish_funding_program_commercial_terms(
    program_key: str,
    terms_id: UUID,
    payload: FundingProgramPublishRequest,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    await funding_programs.publish_commercial_terms(
        db, program, terms_id, payload.reason, user
    )
    await db.commit()
    return await funding_programs.admin_catalog(db)


@admin_router.post(
    "/{program_key}/versions/{playbook_id}/publish",
    response_model=list[FundingProgramCatalogItem],
)
async def publish_funding_program_version(
    program_key: str,
    playbook_id: UUID,
    payload: FundingProgramPublishRequest,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    if program_key == PRIVATE_WORKING_CAPITAL:
        await working_capital_program.validate_criteria_for_publication(db, program, playbook_id)
    await funding_programs.publish_version(db, program, playbook_id, payload.reason, user)
    await db.commit()
    return await funding_programs.admin_catalog(db)


@admin_router.post(
    "/{program_key}/retire",
    response_model=list[FundingProgramCatalogItem],
)
async def retire_funding_program(
    program_key: str,
    payload: FundingProgramRetireRequest,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[FundingProgramCatalogItem]:
    program = await _editable_program(db, program_key)
    await funding_programs.retire_program(db, program, payload, user)
    # Readiness keeps a stored program_opportunities copy that an AI prompt
    # reads back, so retiring without refreshing leaves the model describing a
    # program the desk has just withdrawn. Bounded to the files that hold it.
    affected = await application_programs.profiles_with_active_selection(
        db, program.program_key
    )
    await capital_readiness.advisory_recompute_profiles(
        db,
        affected,
        event_key=(
            f"funding-program:{program.program_key}:"
            f"{'retired' if payload.retired else 'restored'}:"
            f"{datetime.now(UTC).isoformat()}"
        ),
    )
    await db.commit()
    return await funding_programs.admin_catalog(db)
