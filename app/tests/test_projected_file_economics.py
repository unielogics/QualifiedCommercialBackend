from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import application_profiles as profile_routes
from app.routers import calendar as calendar_routes
from app.routers import dealer_ai_intake as leads_core
from app.routers import operator_files
from app.schemas.operator_file import UnifiedFileRow
from app.services import calendar_emitter, fee_economics, payments
from app.services.file_economics_projection import (
    CLIENT,
    PRODUCTION,
    Context,
    bulk_contexts,
    project,
)
from app.tests.test_canonical_fee_economics import cost
from app.tests.test_canonical_fee_economics import env as env
from app.tests.test_canonical_fee_economics import template_database as template_database


def owner(**changes):
    return NS(**{"id": uuid4(), "deal_budget": {"revision": 3, "currency": "USD", "rows": [cost(method="percent", value=4)]},
        "forecast_fee_points": 4, "forecast_consulting_fee": None, "financial_plan": {}, "accepted_terms_ref": None,
        "underwriting_accepted_amount": None, "underwriting_approved_amount": None, "underwriting_funded_amount": None,
        "underwriting_term_sheet_amount": None, "estimated_close_date": None, "underwriting_status": "collecting_docs", **changes})


def sheet(profile, *, amount=100000, version=1, expected=None):
    return NS(id=uuid4(), profile_id=profile.id, version=version, is_current=True, amount=amount,
        program_key="working_capital", funder_type="other", deal_budget_calculation={"loan_dates": {"expected_funding_date": expected}})


def closed_context(profile):
    terms = sheet(profile)
    ref = (CLIENT, terms.id, terms.version)
    funding = NS(id=uuid4(), application_profile_id=profile.id, version=1, actual_funding_date=date(2026, 10, 2),
        actual_funded_amount=100000, funding_party_name="Synthetic creditor", superseded_at=None, production_package_id=None)
    facility = NS(id=uuid4(), profile_id=profile.id, term_kind=CLIENT, term_sheet_id=terms.id, term_sheet_version=1,
        status="closed", closing_date=funding.actual_funding_date, closed_at=datetime(2026, 10, 2, tzinfo=UTC),
        funding_confirmation_id=funding.id, refinanced_by_id=None, terms={"amount": 100000}, creditor_name=funding.funding_party_name)
    profile.accepted_terms_ref = {"kind": CLIENT, "id": str(terms.id), "version": 1}
    profile.underwriting_status = "closed_won"
    profile.estimated_close_date = facility.closing_date
    return Context(sheets={ref: terms}, facilities=[facility], confirmations=[funding]), terms, facility, funding


def fees(profile, ctx=None, **kwargs):
    return project(profile, ctx, **kwargs)["projected_fee_economics"]


def test_working_proposal_never_changes_or_is_overridden_by_accepted_payment_authority():
    profile = owner(financial_plan={"new_loan_amount": 200000}, underwriting_accepted_amount=100000)
    original = deepcopy(profile.__dict__)
    authority = payments.economics_snapshot(profile).model_dump(mode="json")
    result = fees(profile, requested_amount=300000)
    assert result["basis_amount"] == 200000 and result["amount_basis"] == "proposal_amount" and result["total_amount"] == 8000
    assert fee_economics.projection(profile)["total_amount"] == 4000
    assert payments.economics_snapshot(profile).model_dump(mode="json") == authority and profile.__dict__ == original


@pytest.mark.parametrize(("fields", "requested", "basis", "amount"), [
    ({"underwriting_approved_amount": 200000, "underwriting_accepted_amount": 50000}, 100000, "approved_amount", 200000),
    ({"underwriting_funded_amount": 100000, "underwriting_accepted_amount": 50000}, 200000, "requested_amount", 200000),
    ({"underwriting_funded_amount": 100000, "underwriting_status": "closed_won"}, None, "recorded_funded_amount", 100000),
    ({"underwriting_accepted_amount": 50000}, None, "accepted_amount", 50000),
])
def test_explicit_display_fallbacks_preserve_provenance(fields, requested, basis, amount):
    profile = owner(**fields)
    result = project(profile, requested_amount=requested)
    assert result["projected_fee_economics"]["amount_basis"] == basis
    assert result["projected_fee_economics"]["total_amount"] == amount * .04
    assert not result["closing_milestone"]["is_actual"]


def test_unconfigured_preview_is_read_only_and_authored_empty_budget_is_a_waiver():
    profile = owner(deal_budget={}, forecast_fee_points=None)
    before = deepcopy(profile.__dict__)
    result = fees(profile, requested_amount=100000)
    assert result["origination_pricing"]["value"] == 4 and result["total_amount"] == 4000
    assert profile.__dict__ == before
    profile.deal_budget = {"revision": 5, "currency": "USD", "rows": []}
    result = fees(profile, requested_amount=100000)
    assert result["total_amount"] == 0 and result["origination_pricing"]["value"] is None


@pytest.mark.parametrize("row", [cost(method="percent", value=0), cost(method="percent", value=4, enabled=False)])
def test_zero_or_disabled_charges_are_known_zero_without_a_principal(row):
    profile = owner(deal_budget={"revision": 1, "currency": "USD", "rows": [row]})
    result = fees(profile)
    assert result["total_amount"] == 0 and result["complete"] and result["amount_basis"] == "unavailable"


def test_flat_conditional_partial_and_foreign_currency_semantics_are_truthful():
    profile = owner(deal_budget={"revision": 1, "currency": "EUR", "rows": [cost(value=6500)]})
    result = fees(profile, Context(program_keys=["private_funding"]))
    assert result["total_amount"] == 6500 and result["currency"] == "EUR" and result["origination_pricing"]["method"] == "fixed"
    profile.deal_budget["rows"] = [cost(method="percent", value=4), cost("consulting", value=500)]
    result = fees(profile, requested_amount=100000)
    assert result["total_amount"] is None and result["known_subtotal"] == 500 and not result["complete"]
    profile.deal_budget = {"revision": 1, "currency": "USD", "rows": [cost(value=6500, applicability="company_managed")]}
    assert fees(profile)["total_amount"] is None


def test_genuine_closed_flow_with_cleared_plan_uses_its_owned_funding():
    profile = owner(financial_plan={"updated_at": "2026-10-02T12:00:00+00:00"})
    ctx, _terms, facility, _funding = closed_context(profile)
    result = project(profile, ctx, requested_amount=200000)
    assert result["projected_fee_economics"]["amount_basis"] == "actual_funded_amount"
    assert result["projected_fee_economics"]["basis_amount"] == 100000
    assert result["closing_milestone"]["source"] == "actual_funding" and result["closing_milestone"]["date"] == "2026-10-02"
    assert result["closing_milestone"]["facility_id"] == str(facility.id)


def test_new_term_reference_rejects_old_funding_and_its_profile_date_mirror():
    profile = owner()
    ctx, old, _facility, _funding = closed_context(profile)
    old.is_current = False
    new = sheet(profile, amount=200000, version=2)
    ref = (CLIENT, new.id, 2)
    ctx.sheets[ref] = new
    profile.financial_plan = {"new_loan_amount": 200000, "terms_ref": {"kind": "client_terms", "id": str(new.id), "version": 2}}
    result = project(profile, ctx)
    assert result["projected_fee_economics"]["amount_basis"] == "proposal_amount" and result["projected_fee_economics"]["total_amount"] == 8000
    assert result["closing_milestone"]["date"] is None
    # A date explicitly recorded on the new version is valid, even if it coincides.
    new.deal_budget_calculation = {"loan_dates": {"expected_funding_date": "2026-10-02"}}
    assert project(profile, ctx)["closing_milestone"]["source"] == "client_terms"


@pytest.mark.parametrize("payment", [0, 1000])
def test_manual_new_proposal_with_unknown_principal_does_not_resurrect_old_cash_or_date(payment):
    profile = owner()
    ctx, _terms, _facility, _funding = closed_context(profile)
    profile.financial_plan = {"new_payment_source": "manual", "new_payment_monthly": payment}
    result = project(profile, ctx, requested_amount=200000)
    assert result["projected_fee_economics"]["amount_basis"] == "requested_amount"
    assert result["closing_milestone"]["date"] is None


@pytest.mark.parametrize("invalid", ["superseded_correction", "party", "amount", "refinanced"])
def test_rejected_funding_never_reappears_as_an_estimated_date(invalid):
    profile = owner()
    ctx, _terms, facility, funding = closed_context(profile)
    if invalid == "superseded_correction":
        funding.superseded_at = datetime.now(UTC)
        ctx.confirmations.append(NS(id=uuid4(), version=2, superseded_at=None))
    elif invalid == "party":
        funding.funding_party_name = "Another creditor"
    elif invalid == "amount":
        funding.actual_funded_amount = 200000
    else:
        facility.refinanced_by_id = uuid4()
    result = project(profile, ctx, requested_amount=150000)
    assert result["projected_fee_economics"]["amount_basis"] != "actual_funded_amount"
    assert result["closing_milestone"]["date"] is None


def test_current_scheduled_closing_wins_estimates_and_declined_or_superseded_does_not():
    profile = owner()
    terms = sheet(profile, amount=200000, expected="2026-12-20")
    ref = (CLIENT, terms.id, 1)
    facility = NS(id=uuid4(), profile_id=profile.id, term_kind=CLIENT, term_sheet_id=terms.id, term_sheet_version=1,
        status="scheduled", closing_date=date(2026, 12, 15), refinanced_by_id=None, funding_confirmation_id=None)
    ctx = Context(sheets={ref: terms}, facilities=[facility])
    result = project(profile, ctx)
    assert result["closing_milestone"]["source"] == "scheduled_closing" and not result["closing_milestone"]["is_actual"]
    terms.is_current = False
    profile.estimated_close_date = facility.closing_date
    assert project(profile, ctx)["closing_milestone"]["date"] is None


def test_current_servicing_agreement_is_an_alias_of_existing_closed_financing_not_new_principal():
    profile = owner(financial_plan={"updated_at": "2026-10-02T12:00:00+00:00"})
    ctx, _terms, facility, _funding = closed_context(profile)
    agreement = NS(id=uuid4(), profile_id=profile.id, version=4, status="current")
    facility.servicing_agreement_id, facility.servicing_agreement_version = agreement.id, 4
    ctx.sheets[(PRODUCTION, agreement.id, 4)] = agreement
    assert fees(profile, ctx)["amount_basis"] == "actual_funded_amount"
    profile.accepted_terms_ref = {"kind": PRODUCTION, "id": str(agreement.id), "version": 4}
    assert fees(profile, ctx)["amount_basis"] == "actual_funded_amount"
    profile.accepted_terms_ref["version"] = 3
    assert fees(profile, ctx)["amount_basis"] != "actual_funded_amount"
    assert project(profile, ctx)["closing_milestone"]["date"] is None


def test_old_closed_explicit_ref_cannot_claim_actual_cash_when_another_new_family_is_current():
    profile = owner()
    ctx, terms, _facility, _funding = closed_context(profile)
    profile.financial_plan = {"terms_ref": {"kind": CLIENT, "id": str(terms.id), "version": 1}}
    new = NS(id=uuid4(), profile_id=profile.id, version=2, status="current", approved_amount=200000, extra={}, expected_funding_date=None)
    ctx.sheets[(PRODUCTION, new.id, 2)] = new
    result = project(profile, ctx, requested_amount=200000)
    assert result["projected_fee_economics"]["amount_basis"] == "requested_amount"
    assert result["closing_milestone"]["date"] is None


def test_unconfigured_private_preview_obeys_real_program_policy_without_overwriting_saved_fee():
    profile = owner(deal_budget={}, forecast_fee_points=None)
    current = sheet(profile, amount=100000)
    current.funder_type = "private_capital"
    ctx = Context(sheets={(CLIENT, current.id, 1): current}, program_keys=["two_year"],
        policies={"two_year": NS(qc_fee_cap_percent=Decimal(4), qc_fee_default_percent=Decimal(4))})
    assert fees(profile, ctx)["origination_pricing"]["value"] == 4
    ctx.program_keys = ["private_funding"]
    assert fees(profile, ctx)["origination_pricing"]["value"] == 6.5
    profile.deal_budget = {"revision": 5, "currency": "USD", "rows": [cost(value=6500)]}
    assert fees(profile, ctx)["origination_pricing"]["method"] == "fixed"
    assert fees(profile, ctx)["total_amount"] == 6500


@pytest.mark.parametrize("explicit_ref", [False, True])
def test_manual_proposal_keeps_current_private_pricing_policy_without_borrowing_its_amount_or_date(explicit_ref):
    profile = owner(deal_budget={}, forecast_fee_points=None, financial_plan={"new_payment_source": "manual", "new_payment_monthly": 1000})
    if explicit_ref:
        profile.financial_plan["terms_ref"] = {"kind": CLIENT, "id": str(uuid4()), "version": 9}
    current = sheet(profile, amount=50000, expected="2026-12-20")
    current.funder_type = "private_capital"
    ctx = Context(sheets={(CLIENT, current.id, 1): current})
    result = project(profile, ctx, requested_amount=200000)
    assert result["projected_fee_economics"]["origination_pricing"]["value"] == 6.5
    assert result["projected_fee_economics"]["basis_amount"] == 200000
    assert result["closing_milestone"]["date"] is None
    ctx.policies[current.program_key] = NS(qc_fee_cap_percent=Decimal(4), qc_fee_default_percent=Decimal(4))
    assert fees(profile, ctx, requested_amount=200000)["origination_pricing"]["value"] == 4


@pytest.mark.parametrize("invalid", ["party", "amount", "date", "refinanced", "version", "superseded_correction"])
def test_production_package_never_reaccepts_funding_rejected_by_a_known_facility(invalid):
    profile = owner()
    ctx, terms, facility, funding = closed_context(profile)
    terms.is_current = False
    production = NS(id=uuid4(), profile_id=profile.id, version=2, status="superseded")
    ref = (PRODUCTION, production.id, 2)
    ctx.sheets = {ref: production}
    facility.term_kind, facility.term_sheet_id, facility.term_sheet_version = ref
    profile.accepted_terms_ref = {"kind": PRODUCTION, "id": str(production.id), "version": 2}
    funding.production_package_id = uuid4()
    ctx.packages[funding.production_package_id] = production.id
    if invalid == "party":
        funding.funding_party_name = "Wrong creditor"
    elif invalid == "amount":
        funding.actual_funded_amount = 99999
    elif invalid == "date":
        funding.actual_funding_date = date(2026, 10, 3)
    elif invalid == "refinanced":
        facility.refinanced_by_id = uuid4()
    elif invalid == "version":
        facility.term_sheet_version = 1
    else:
        # An unassigned correction invalidates the old linked receipt; a
        # newer package receipt must not bypass the known facility either.
        funding.superseded_at = datetime.now(UTC)
        ctx.confirmations.append(NS(id=uuid4(), version=2, superseded_at=None, production_package_id=funding.production_package_id))
    result = project(profile, ctx, requested_amount=200000)
    assert result["projected_fee_economics"]["amount_basis"] != "actual_funded_amount"
    assert result["closing_milestone"]["date"] is None


async def test_bulk_context_query_count_is_bounded_and_no_binary_or_write_queries(env):
    profiles = [env.profile]
    for _ in range(9):
        profile = ApplicationProfile(financial_plan={"new_loan_amount": 200000})
        env.db.add(profile)
        profiles.append(profile)
    await env.db.commit()
    statements = []
    def captured(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)
    engine = env.db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", captured)
    try:
        await bulk_contexts(env.db, profiles[:1])
        single = len(statements)
        statements.clear()
        contexts = await bulk_contexts(env.db, profiles)
        assert len(contexts) == 10 and len(statements) == single
        assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
        assert not any("issued_pdf_bytes" in sql or "loan_agreement_pdf_bytes" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", captured)


async def test_profile_underwriting_and_narrow_fee_reads_agree_on_working_projection_and_hide_it_externally(env, monkeypatch):
    env.profile.financial_plan = {"new_loan_amount": 200000}
    await env.db.commit()
    monkeypatch.setattr("app.services.financing_projection.read", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(profile_routes.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("", "/underwriting?include_financing=false", "/fee-pricing"):
            response = await client.get(f"/application-profiles/{env.profile.id}{path}")
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["projected_fee_economics"]["basis_amount"] == 200000
            assert payload["projected_fee_economics"]["total_amount"] == 4000
            assert payload["fee_economics"]["basis_amount"] == 100000
        app.dependency_overrides[get_current_user] = lambda: NS(id=uuid4(), role=Role.BROKER)
        assert (await client.get(f"/application-profiles/{env.profile.id}/fee-pricing")).status_code == 403


async def test_direct_lead_page_beyond_500_contains_its_own_projection_without_joining_operator_rows(env, monkeypatch):
    room = Bucket(name="Synthetic paging room")
    env.db.add(room)
    await env.db.flush()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    intakes = [PublicUnderwritingIntake(bucket_id=room.id, full_name=f"Synthetic page {index}", email="synthetic@example.com",
        token_hash=uuid4().hex, requested_loan_amount=100000, updated_at=start + timedelta(minutes=index)) for index in range(501)]
    env.db.add_all(intakes)
    await env.db.flush()
    env.profile.intake_id = intakes[0].id
    env.profile.primary_bucket_id = room.id
    env.profile.financial_plan = {"new_loan_amount": 200000}
    await env.db.commit()
    monkeypatch.setattr("app.services.funding_opportunity_projection.summaries_for_intakes", AsyncMock(return_value={}))
    monkeypatch.setattr(leads_core, "_underwriting_statuses_by_intake", AsyncMock(return_value={}))
    monkeypatch.setattr(leads_core, "_profile_hold_intake_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(leads_core, "_channel_unread_by_intake", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.admin_activity.unseen_counts_by_bucket", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(leads_core.admin_router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: NS(id=env.actor.id, role=Role.SUPER_ADMIN)
    before = await env.db.scalar(select(func.count()).select_from(ApplicationProfile))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/ai-underwriter-leads?offset=500&limit=1&archived_filter=all")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 501 and len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["id"] == str(intakes[0].id) and item["profile_id"] == str(env.profile.id)
    assert item["projected_fee_economics"]["basis_amount"] == 200000 and item["projected_fee_economics"]["total_amount"] == 4000
    assert await env.db.scalar(select(func.count()).select_from(ApplicationProfile)) == before


def test_additive_rollups_use_complete_usd_projections_and_do_not_replace_accepted_totals():
    def row(value, *, currency="USD", complete=True):
        identity = uuid4()
        return UnifiedFileRow(id=f"intake:{identity}", source_kind="intake", source_id=identity, profile_id=uuid4(),
            ref="SYNTHETIC", title="Synthetic", vertical="main_street", vertical_label="Main street", origin="ai_intake",
            origin_label="Intake", source_label="Synthetic", normalized_stage="Applicant intake", pipeline_status="collecting_docs",
            health="Review", health_tone="mut", updated_at=datetime.now(UTC),
            projected_fee_economics={**fees(owner(), requested_amount=100000), "currency": currency, "total_amount": value, "complete": complete})
    result = operator_files._rollup([row(4000), row(0), row(None, complete=False), row(5000, currency="EUR")])
    current = result.pipeline_economics["requested"]
    assert current.forecast_earnings == 0 and current.projected_earnings == 4000
    assert current.projected_earnings_count == 2 and current.projected_earnings_unknown_count == 1
    assert current.projected_earnings_excluded_currency_count == 1
    assert operator_files._rollup([row(None, complete=False)]).pipeline_economics["requested"].projected_earnings is None


async def test_calendar_filters_by_resolved_plan_date_not_stale_profile_date_and_rejects_invalid_json(env):
    from zoneinfo import ZoneInfo
    env.profile.estimated_close_date = date(2026, 11, 1)
    env.profile.financial_plan = {"new_loan_amount": 200000, "new_loan_expected_funding_date": "2026-12-02"}
    invalid = ApplicationProfile(financial_plan={"new_loan_amount": 100000, "new_loan_expected_funding_date": "2026-12-02 invalid"})
    env.db.add(invalid)
    await env.db.commit()
    local = ZoneInfo("America/New_York")
    events = await calendar_routes._estimated_closing_events(env.db, env.actor,
        from_=datetime(2026, 12, 1, tzinfo=local), to_=datetime(2026, 12, 4, tzinfo=local), timezone_name="America/New_York")
    assert len(events) == 1 and events[0].profile_id == env.profile.id
    assert events[0].starts_at.date() == date(2026, 12, 2)
    assert events[0].closing_milestone.source == "working_plan"
    assert events[0].projected_fee_economics.total_amount == 4000
    assert env.profile.estimated_close_date == date(2026, 11, 1)


async def test_future_close_emission_requires_a_recorded_date_and_never_cleans_historical_events(monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(calendar_emitter, "upsert_event", upsert)
    db = NS()
    loan = NS(id=uuid4(), close_date=None, deal_id="SYNTHETIC", address="Synthetic")
    await calendar_emitter.emit_for_loan_close(db, loan)
    upsert.assert_not_awaited()
    loan.close_date = date(2026, 12, 2)
    await calendar_emitter.emit_for_loan_close(db, loan)
    upsert.assert_awaited_once()
    assert upsert.call_args.kwargs["defaults"]["starts_at"].date() == loan.close_date
