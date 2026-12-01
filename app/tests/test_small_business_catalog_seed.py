import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import update

from app.models.funding_program import FundingProgramCatalog
from app.services import funding_programs, public_funding_programs
from app.services.program_rules import validate_rules
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "authorized_small_business_programs")


def migrate(db, direction="upgrade"):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0299_small_business_programs.py"
    spec = importlib.util.spec_from_file_location("small_business_program_seed", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(db.connection()))
    getattr(module, direction)()


@pytest.mark.asyncio
async def test_approved_terms_are_visible_on_each_catalog_surface_and_require_staff_review(template_database, tmp_path):
    expected = {
        "EZ Term Loan": (50_000, 500_000, 36, 60),
        "Fast Working Capital Loan": (50_000, 250_000, 24, 24),
        "Secured MCA Refinancing": (None, 3_000_000, 24, 60),
        "Jumbo Term Loan": (150_000, 15_000_000, 24, 24),
    }
    async with sqlite_session(template_database, tmp_path) as db:
        await db.run_sync(migrate)
        # A replay preserves the same four catalog identities and both versions.
        await db.run_sync(migrate)
        items = await funding_programs.admin_catalog(db)
        public = {row.program_key: row for row in await public_funding_programs.public_catalog(db)}
        assert len(items) == len(public) == 4
        assert {row.name for row in items} == set(expected)
        for row in items:
            assert row.status == "active"
            assert [scope.vertical for scope in row.scopes] == ["main_street"]
            terms = row.published_commercial_terms
            assert (terms.minimum_amount, terms.maximum_amount, terms.minimum_term_months,
                    terms.maximum_term_months) == expected[row.name]
            assert public[row.program_key].commercial_terms == terms
            assert terms.version == 1 and terms.minimum_pricing is None and terms.maximum_pricing is None
            criteria = row.published_version
            assert criteria.version == 1 and criteria.rules["review_mode"] == "staff_review"
            validate_rules(criteria.rules, enforce_supported_fields=True)
            assert len(criteria.requirements) == 2
            assert all(req.requirement_kind == "human_review" and req.verification_required
                       and req.visibility == ["underwriter"] for req in criteria.requirements)


@pytest.mark.asyncio
async def test_rollback_preserves_versions_and_replay_respects_staff_retirement(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as db:
        await db.run_sync(migrate)
        await db.execute(update(FundingProgramCatalog).where(
            FundingProgramCatalog.program_key == "small_business_ez_term"
        ).values(status="retired", retired_at=datetime.now(UTC)))
        await db.run_sync(migrate, "downgrade")
        assert await public_funding_programs.public_catalog(db) == []
        items = await funding_programs.admin_catalog(db)
        assert all(item.published_version and item.published_commercial_terms for item in items)
        await db.run_sync(migrate)
        public = await public_funding_programs.public_catalog(db)
        assert len(public) == 3
        assert "small_business_ez_term" not in {row.program_key for row in public}
