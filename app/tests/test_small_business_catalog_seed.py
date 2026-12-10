import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import update

from app.models.funding_program import FundingProgramCatalog
from app.services import funding_programs, funding_requests, public_funding_programs
from app.services.program_rules import validate_rules
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "authorized_small_business_programs")


def migrate(db, direction="upgrade", revision="0299_small_business_programs"):
    path = Path(__file__).resolve().parents[2] / "alembic/versions" / f"{revision}.py"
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



@pytest.mark.asyncio
@pytest.mark.parametrize("use_production_label", [False, True])
async def test_ultraflex_renames_only_current_catalog_label(template_database, tmp_path, use_production_label):
    key = "small_business_fast_working_capital"
    revision = "0322_ultraflex_catalog_name"
    async with sqlite_session(template_database, tmp_path) as db:
        await db.run_sync(migrate)
        if use_production_label:
            await db.execute(
                update(FundingProgramCatalog).where(FundingProgramCatalog.program_key == key)
                .values(name="Quidity 2 Yrs Working Capital Loan")
            )
        before = {item.program_key: item for item in await funding_programs.admin_catalog(db)}

        await db.run_sync(migrate, "upgrade", revision)
        await db.run_sync(migrate, "upgrade", revision)
        await db.run_sync(migrate, "downgrade", revision)
        db.expire_all()

        after = {item.program_key: item for item in await funding_programs.admin_catalog(db)}
        public = {item.program_key: item for item in await public_funding_programs.public_catalog(db)}
        # Readiness is calculated for each response and carries its own observation time.
        exclude = {"blueprint_readiness": {"checked_at"}}
        assert after[key].model_dump(exclude=exclude) == {
            **before[key].model_dump(exclude=exclude), "name": "UltraFlex Term Loan",
        }
        assert public[key].name == "UltraFlex Term Loan"
        assert public[key].public_slug == "small-business-fast-working-capital"
        assert public[key].commercial_terms.minimum_term_months == 24
        assert public[key].commercial_terms.maximum_term_months == 24
        assert {k: v.model_dump(exclude=exclude) for k, v in after.items() if k != key} == {
            k: v.model_dump(exclude=exclude) for k, v in before.items() if k != key
        }


def test_current_file_shows_ultraflex_without_mutating_requested_program_snapshot():
    snapshots = [
        {"program_key": "small_business_fast_working_capital", "name": "Quidity 2 Yrs Working Capital Loan", "version": 2},
        {"program_key": "quidity_working_capital", "name": "Quidity Working Capital"},
        {"program_key": "quidity_10_year_term", "name": "10-Year Term Loan"},
    ]
    intake = SimpleNamespace(intake_state={"requested_funding_programs": snapshots})
    expected = [{**snapshots[0], "name": "UltraFlex Term Loan"}, *snapshots[1:]]
    assert funding_requests.requested_programs_for_display(intake) == expected
    assert funding_requests.requested_programs(intake)[0]["name"] == "Quidity 2 Yrs Working Capital Loan"

    legacy = {"key": "small_business_fast_working_capital", "name": "Fast Working Capital Loan"}
    intake.intake_state = {"requested_funding_program": legacy}
    assert funding_requests.requested_programs_for_display(intake) == [{**legacy, "name": "UltraFlex Term Loan"}]
    assert intake.intake_state["requested_funding_program"]["name"] == "Fast Working Capital Loan"
