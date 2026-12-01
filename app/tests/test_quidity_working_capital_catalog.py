"""The secure Programs publication is authoritative across file and public surfaces."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.routers import funding_programs as routes
from app.schemas.funding_program import FundingProgramVersionRead
from app.services import (
    funding_programs,
    public_funding_programs,
    quidity_published_screen,
    working_capital_program,
)
from app.services.application_programs import _apply_quidity_program_facts, _apply_quidity_version
from app.services.funding_program_baselines import CATALOG
from app.services.quidity_published_screen import PublishedPolicy, screen_from_policy
from app.services.working_capital_program import PROGRAM_KEY
from app.tests.quidity_policy_fixture import sample_metadata


def program():
    return SimpleNamespace(id=uuid4(), program_key=PROGRAM_KEY, public_slug="working-capital",
                           name="Working Capital", short_description="Business funding", display_order=0)


def scope():
    return SimpleNamespace(vertical="main_street", scope_key="pilot", intake_variants=[], intent_keys=[],
                           naics_prefixes=[], excluded_naics_prefixes=[], industry_keys=[], required_fact_keys=[])


def version():
    return FundingProgramVersionRead(
        playbook_id=uuid4(), status="published", version=7,
        rules={"fit": {"all": [{"field": "quidity_annual_revenue", "op": "gte", "value": 30_750}]},
               "private_working_capital": sample_metadata(),
               "baseline": {"source_notes": ["Staff-authored test configuration"]}},
    )


def test_source_free_install_has_no_program_rules_or_required_documents():
    empty = working_capital_program.unconfigured_baseline("Test", [vars(scope())])
    assert PROGRAM_KEY not in CATALOG
    assert empty["version"] == "unconfigured"
    assert empty["rules"] == {} and empty["requirements"] == []
    assert empty["scopes"][0]["scope_key"] == "pilot"


async def test_staff_editor_gets_the_published_rules_and_provenance(monkeypatch):
    row = program()
    published = version()
    monkeypatch.setattr(funding_programs, "catalog_item_or_404", AsyncMock(return_value=row))
    monkeypatch.setattr(funding_programs, "scopes_by_program", AsyncMock(return_value={row.id: [scope()]}))
    monkeypatch.setattr(working_capital_program, "published_version_with_requirements", AsyncMock(return_value=published))
    result = await routes.get_funding_program_baseline(PROGRAM_KEY, object(), object())
    assert result.version == "7"
    assert result.rules == published.rules
    assert result.source_notes == ["Staff-authored test configuration"]
    assert result.scopes[0].scope_key == "pilot"


async def test_public_catalog_returns_only_approved_listing_and_no_private_terms(monkeypatch):
    row = program()
    monkeypatch.setattr(funding_programs, "catalog_rows", AsyncMock(return_value=[row]))
    monkeypatch.setattr(funding_programs, "scopes_by_program", AsyncMock(return_value={row.id: [scope()]}))
    terms = AsyncMock(return_value={row.id: [object()]})
    monkeypatch.setattr(funding_programs, "commercial_terms_by_program", terms)
    db = object()
    public = await public_funding_programs.public_catalog(db)
    assert public[0].program_key == PROGRAM_KEY and public[0].commercial_terms is None
    terms.assert_awaited_once_with(db, [], include_drafts=False)
    assert (await routes.list_public_funding_programs(db))[0].commercial_terms is None
    from app.services import chatgpt_feed_catalog

    captured = []
    monkeypatch.setattr(chatgpt_feed_catalog, "catalog_preview", lambda rows, _settings: captured.extend(rows))
    await chatgpt_feed_catalog.build_preview(db, {})
    assert captured[0].commercial_terms is None
    assert all(call.args[1] == [] for call in terms.await_args_list)


def test_public_response_model_redacts_private_terms_before_validation():
    from app.schemas.funding_program import PublicFundingProgramCatalogItem

    listing = PublicFundingProgramCatalogItem(
        program_key=PROGRAM_KEY, public_slug="sample", name="Sample", display_order=1,
        verticals=["main_street"], commercial_terms={"source_reference": "Staff-only test evidence"},
    )
    assert listing.commercial_terms is None and "Staff-only" not in listing.model_dump_json()


@pytest.mark.parametrize("private", [None, {"schema_version": 1, "pricing": {}}])
async def test_incomplete_private_criteria_cannot_replace_the_active_version(private):
    playbook = SimpleNamespace(id=uuid4(), status="draft", rules=version().rules)
    playbook.rules["private_working_capital"] = private
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: playbook)))
    with pytest.raises(HTTPException) as error:
        await working_capital_program.validate_criteria_for_publication(db, program(), playbook.id)
    assert error.value.status_code == 422
    db.execute.assert_awaited_once()
    assert playbook.status == "draft"


def test_projection_uses_the_selected_rules_and_respects_scope():
    playbook = version()
    approved = PublishedPolicy(playbook, [scope()], frozenset())
    assert screen_from_policy(approved, {"annual_revenue": 30_750})["screen"] == "potential_fit"
    outside = screen_from_policy(approved, {"annual_revenue": 30_749})
    assert outside["screen"] == "outside_guidelines" and outside["criteria_version"] == 7
    assert screen_from_policy(approved, {})["screen"] == "review"
    assert screen_from_policy(PublishedPolicy(playbook, [], frozenset()), {"annual_revenue": 55_000})["screen"] == "outside_guidelines"


def test_existing_file_uses_reviewed_facts_and_only_the_selected_versions_directory():
    approved = version()
    review = SimpleNamespace(
        id=uuid4(), applicant_data={"industry_description": "Sample"},
        verification={"facts": {"sic_code": "1234", "naics_code": "111110", "guarantor_ownership_pct": 24,
                                "guarantor_count": 2, "competitor_payoff_positions": 0, "net_proceeds_pct": 70}},
    )
    context = {"fact_sources": {}, "annualized_deposits": 700_000}
    _apply_quidity_program_facts(context, review)
    assert context["quidity_monthly_revenue"] is None
    assert context["quidity_average_daily_balance"] is None
    assert _apply_quidity_version(context, approved)
    assert context["quidity_working_capital_fit"] is True
    assert context["quidity_industry_intelligence"]["processing"]["question"] == "Sample question"
    different_release = version()
    private = different_release.rules["private_working_capital"]
    private["financing_industries"]["restrictions"][0]["sicExact"] = ["1234"]
    assert _apply_quidity_version(context, different_release)
    assert context["quidity_working_capital_fit"] is False


async def test_selected_file_keeps_archived_version_and_an_unselected_file_uses_current(monkeypatch):
    catalog_id, pinned, new, invalid = (uuid4() for _ in range(4))
    latest = PublishedPolicy(version(), [], frozenset())
    earlier = SimpleNamespace(funding_program_id=catalog_id, playbook_type="loan_product",
                              version=3, status="archived", rules=version().rules)
    rows = [(SimpleNamespace(profile_id=pinned, playbook_version=3), earlier),
            (SimpleNamespace(profile_id=invalid, playbook_version=None), None)]
    db = SimpleNamespace(execute=AsyncMock(side_effect=[
        SimpleNamespace(all=lambda: rows), SimpleNamespace(scalar_one_or_none=lambda: catalog_id),
    ]))
    monkeypatch.setattr(quidity_published_screen, "load_published_policy", AsyncMock(return_value=latest))
    monkeypatch.setattr(funding_programs, "scopes_by_program", AsyncMock(return_value={catalog_id: []}))
    policies = await quidity_published_screen.policies_for_profiles(db, [pinned, new, invalid])
    assert policies[pinned].playbook is earlier
    assert policies[new] is latest and policies[invalid] is None


@pytest.mark.parametrize("operation", ["upgrade", "downgrade"])
def test_program_migration_cannot_seed_or_remove_a_private_record(operation):
    file = Path(__file__).resolve().parents[2] / "alembic/versions/0296_quidity_working_capital.py"
    spec = spec_from_file_location("private_program_revision", file)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    # No connection or Alembic context exists; this must never touch the DB.
    assert getattr(migration, operation)() is None
