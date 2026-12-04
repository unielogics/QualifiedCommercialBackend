"""Funding program projections shared by public pages, feeds and loan-type choices."""

from app.schemas.funding_program import (
    INTERNAL_FUNDING_PROGRAM_KEYS,
    PRIVATE_COMMERCIAL_PROGRAM_KEYS,
    PublicFundingProgramCatalogItem,
)
from app.services import funding_programs


async def public_catalog(db) -> list[PublicFundingProgramCatalogItem]:
    rows = [row for row in await funding_programs.catalog_rows(db) if not row.program_key.startswith("arf_") and row.program_key not in INTERNAL_FUNDING_PROGRAM_KEYS]
    scopes = await funding_programs.scopes_by_program(db, [row.id for row in rows])
    terms = await funding_programs.commercial_terms_by_program(
        db, [row.id for row in rows if row.program_key not in PRIVATE_COMMERCIAL_PROGRAM_KEYS], include_drafts=False,
    )
    return [
        PublicFundingProgramCatalogItem(
            program_key=row.program_key, public_slug=row.public_slug, name=row.name,
            short_description=row.short_description, display_order=row.display_order,
            verticals=list(dict.fromkeys(scope.vertical for scope in scopes.get(row.id, []))),
            commercial_terms=None if row.program_key in PRIVATE_COMMERCIAL_PROGRAM_KEYS else funding_programs._commercial_terms_read(
                (terms.get(row.id) or [None])[0], program_key=row.program_key,
            ),
        ) for row in rows
    ]
