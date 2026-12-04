from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from sqlalchemy import select

from app.db import get_db
from app.dealer_os.models import DealerBusiness
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile, ApplicationProgramSelection
from app.models.application_terms import ApplicationTermSheet
from app.models.bucket import Bucket
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import application_profiles as routes
from app.routers import arf as arf_routes
from app.schemas.application_profile import ApplicationProgramsPatch, ProgramFitCandidate
from app.schemas.deal_budget import DealBudgetPatch
from app.schemas.funding_program import PublicFundingProgramCatalogItem
from app.services import (
    application_programs,
    deal_budget,
    fee_economics,
    fee_pricing_policy,
    funding_programs,
    public_funding_programs,
)
from app.tests.test_canonical_fee_economics import configured_cap, cost
from app.tests.test_canonical_fee_economics import env as env
from app.tests.test_canonical_fee_economics import template_database as template_database


def blank():
    return SimpleNamespace(id=uuid4(), deal_budget={}, forecast_fee_points=None, forecast_consulting_fee=None,
        underwriting_accepted_amount=None, financial_plan={})


def test_general_private_defaults_are_percent_idempotent_and_have_distinct_provenance():
    owner = blank()
    assert fee_pricing_policy.seed_default_origination(owner)
    assert owner.forecast_fee_points == 4 and owner.deal_budget["revision"] == 1
    assert not fee_pricing_policy.seed_default_origination(owner)
    assert fee_pricing_policy.seed_default_origination(owner, ["private_funding"])
    assert owner.forecast_fee_points == 6.5 and owner.deal_budget["revision"] == 2
    assert owner.deal_budget["rows"][0]["source_ref"] == "qc_fee_default:v1:private_funding"
    result = fee_economics.projection(owner, requested_amount=100000)
    assert result["amount_basis"] == "requested_amount" and result["origination_amount"] == 6500
    assert fee_economics.accepted_earnings(owner).total is None


@pytest.mark.parametrize("row", [cost(method="fixed", value=6500), cost(method="percent", value=0),
    cost(method="percent", value=4, enabled=False), cost(method="percent", value=5)])
def test_existing_staff_choices_and_waivers_are_not_replaced_by_program_defaults(row):
    owner = blank()
    owner.deal_budget = {"revision": 8, "currency": "USD", "rows": [row]}
    before = deepcopy(owner.deal_budget)
    assert not fee_pricing_policy.seed_default_origination(owner, ["private_funding"])
    assert owner.deal_budget == before


def test_only_exact_qc_origination_blocks_default_not_third_party_or_lender_fees():
    owner = blank()
    others = [cost(recipient_role="lender"), cost(recipient_role="third_party")]
    owner.deal_budget = {"revision": 2, "currency": "USD", "rows": others}
    assert fee_pricing_policy.seed_default_origination(owner, include_existing=True)
    assert owner.deal_budget["rows"][:2] == others and owner.forecast_fee_points == 4


def test_explicit_empty_budget_is_preserved_without_reviewed_backfill_opt_in():
    owner = blank()
    owner.deal_budget = {"revision": 2, "currency": "USD", "rows": []}
    assert not fee_pricing_policy.seed_default_origination(owner)
    assert fee_pricing_policy.seed_default_origination(owner, include_existing=True)


def test_profileless_default_preview_has_real_requested_basis_without_persisted_identity():
    result = fee_pricing_policy.unmaterialized_projection(uuid4(), 200000)
    assert result["budget_revision"] == 0 and result["origination_pricing"]["row_id"] is None
    assert result["origination_pricing"]["method"] == "percent" and result["origination_pricing"]["value"] == 4
    assert result["basis_amount"] == 200000 and result["amount_basis"] == "requested_amount"
    assert result["origination_amount"] == 8000


def test_requested_preview_never_overrides_saved_proposal_or_accepted_amount():
    owner = blank()
    fee_pricing_policy.seed_default_origination(owner)
    owner.financial_plan = {"new_loan_amount": 200000}
    assert fee_economics.projection(owner, requested_amount=300000)["basis_amount"] == 200000
    owner.underwriting_accepted_amount = 100000
    assert fee_economics.projection(owner, requested_amount=300000)["basis_amount"] == 100000


def test_full_budget_staff_change_clears_automatic_provenance_but_untouched_row_keeps_it():
    owner = blank()
    fee_pricing_policy.seed_default_origination(owner)
    before = owner.deal_budget
    payload = DealBudgetPatch.model_validate({"expected_revision": 1, "rows": before["rows"]})
    assert fee_pricing_policy.is_automatic_default(deal_budget._budget_payload(payload, before)["rows"][0])
    payload.rows[0].enabled = False
    changed = deal_budget._budget_payload(payload, before)["rows"][0]
    assert changed["origin"] == "manual" and changed["source_ref"] is None


async def test_explicit_same_rate_fee_save_becomes_authored_and_program_change_cannot_overwrite(env):
    env.profile.deal_budget = {}
    env.profile.forecast_fee_points = None
    fee_pricing_policy.seed_default_origination(env.profile)
    await env.db.flush()
    await deal_budget.sync_fee_pricing(env.db, env.profile,
        {"expected_budget_revision": 1, "origination": {"method": "percent", "value": 4}}, env.actor)
    assert env.profile.deal_budget["rows"][0]["origin"] == "manual"
    assert not fee_pricing_policy.seed_default_origination(env.profile, ["private_funding"])
    assert env.profile.forecast_fee_points == 4


async def test_narrow_fee_route_edits_working_pricing_without_lifecycle_writes_or_response_checks(env, monkeypatch):
    protected = {"accepted": env.profile.underwriting_accepted_amount, "plan": deepcopy(env.profile.financial_plan)}
    env.profile.underwriting_status = "closed_won"
    await env.db.flush()
    guard = AsyncMock(side_effect=AssertionError("Fee-only save must not invoke lifecycle mutations"))
    monkeypatch.setattr("app.services.coverage_closing.guard_legacy_edit", guard)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        read = await client.get(f"/application-profiles/{env.profile.id}/fee-pricing")
        assert read.status_code == 200 and read.json()["default_origination_percent"] == 4
        saved = await client.patch(f"/application-profiles/{env.profile.id}/fee-pricing", json={
            "expected_budget_revision": 4, "origination": {"method": "percent", "value": 6.5}})
        assert saved.status_code == 200, saved.text
        assert saved.json()["fee_economics"]["origination_amount"] == 6500
        assert env.profile.underwriting_status == "closed_won" and env.profile.underwriting_accepted_amount == protected["accepted"]
        assert env.profile.financial_plan == protected["plan"]
        stale = await client.patch(f"/application-profiles/{env.profile.id}/fee-pricing", json={
            "expected_budget_revision": 4, "origination": {"method": "fixed", "value": 6500}})
        assert stale.status_code == 409
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4(), role=Role.BROKER)
        assert (await client.get(f"/application-profiles/{env.profile.id}/fee-pricing")).status_code == 403
    guard.assert_not_awaited()


async def test_explicit_private_program_does_not_inherit_mca_category_cap(env):
    await configured_cap(env, 3, program_key="mca_refinance")
    selection = (await application_programs.active_selections(env.db, env.profile.id))[0]
    selection.program_key = "private_funding"
    await env.db.flush()
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) is None
    await funding_programs.enforce_qc_fee_cap_for_profile(env.db, env.profile, 6.5)


async def test_program_revision_guard_rejects_stale_selection_before_changes(env):
    current = application_programs.selection_signature(env.profile, [])
    env.db.add(ApplicationProgramSelection(profile_id=env.profile.id, program_key="other", program_name="Other", source="operator"))
    await env.db.flush()
    with pytest.raises(HTTPException) as error:
        await application_programs.set_programs(env.db, env.profile, ApplicationProgramsPatch(
            program_keys=["private_funding"], expected_selection_signature=current, confirmed=True), env.actor)
    assert getattr(error.value, "status_code", None) == 409
    assert (await application_programs.active_selections(env.db, env.profile.id))[0].program_key == "other"


def test_private_commercial_terms_are_suppressed_by_public_schema():
    item = PublicFundingProgramCatalogItem(program_key="private_funding", public_slug="private-funding", name="Private funding",
        display_order=99, verticals=["main_street"], commercial_terms={"private": "must not be serialized"})
    assert item.commercial_terms is None


def current_sheet(profile_id, *, program_key="mca_refinance", funder_type="private_capital"):
    return ApplicationTermSheet(profile_id=profile_id, version=1, program_key=program_key, program_name="Synthetic terms",
        amount=100000, apr_pct=12, term_months=24, funder_type=funder_type, repayment_frequency="monthly",
        payments_per_year=12, debt_service_treatment="additive", periodic_payment=5000, payment_count=24,
        annual_new_debt_service=60000, cash_flow_label="Unavailable", dscr_method="not_available",
        dscr_status="needs_evidence", dscr_explanation="Not evaluated", dscr_source="Synthetic",
        expiration_days=7, closing_estimate_days=5)


async def test_current_private_funding_source_has_private_default_without_changing_its_contract(env):
    sheet = current_sheet(env.profile.id)
    env.db.add(sheet)
    await env.db.flush()
    before = (sheet.program_key, sheet.funder_type, sheet.amount, sheet.term_months)
    rate, key = await fee_pricing_policy.default_context(env.db, env.profile)
    assert rate == 6.5 and key == "private_funding"
    assert (sheet.program_key, sheet.funder_type, sheet.amount, sheet.term_months) == before
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) is None


async def test_generic_selected_mca_default_does_not_replace_actual_private_source_default(env):
    _program, terms = await configured_cap(env, None, program_key="mca_refinance")
    terms.qc_fee_default_percent = 4
    env.db.add(current_sheet(env.profile.id))
    await env.db.flush()
    assert await fee_pricing_policy.default_context(env.db, env.profile) == (6.5, "private_funding")
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) is None


async def test_exact_current_two_year_product_retains_configured_cap_without_selection_record(env):
    key = "small_business_fast_working_capital"
    _program, terms = await configured_cap(env, 4, program_key=key)
    terms.qc_fee_default_percent = 4
    for item in await application_programs.active_selections(env.db, env.profile.id):
        item.removed_at = datetime.now(UTC)
    sheet = current_sheet(env.profile.id, program_key=key)
    env.db.add(sheet)
    await env.db.flush()
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) == 4
    assert await fee_pricing_policy.default_context(env.db, env.profile) == (4, key)
    with pytest.raises(HTTPException) as error:
        await funding_programs.enforce_qc_fee_cap_for_profile(env.db, env.profile, 4.01)
    assert error.value.status_code == 422
    env.db.add(ApplicationProgramSelection(profile_id=env.profile.id, program_key="private_funding",
        program_name="Private funding", source="operator"))
    await env.db.flush()
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) is None
    assert await fee_pricing_policy.default_context(env.db, env.profile) == (6.5, "private_funding")


async def test_internal_private_option_is_not_listed_by_either_public_catalog(env, monkeypatch):
    row = SimpleNamespace(id=uuid4(), program_key="private_funding")
    monkeypatch.setattr(funding_programs, "catalog_rows", AsyncMock(return_value=[row]))
    monkeypatch.setattr(funding_programs, "scopes_by_program", AsyncMock(return_value={}))
    monkeypatch.setattr(funding_programs, "commercial_terms_by_program", AsyncMock(return_value={}))
    assert await funding_programs.public_catalog(env.db) == []
    assert await public_funding_programs.public_catalog(env.db) == []


@pytest.mark.parametrize("source_kind", ["intake", "dealer"])
async def test_explicit_profileless_resolve_reads_current_revision_before_fee_save_and_reuses_identity(env, source_kind):
    room = Bucket(name="Synthetic new fee file")
    env.db.add(room)
    await env.db.flush()
    source = DealerBusiness(name="Synthetic new fee file", bucket_id=room.id, funding_goal=100000) if source_kind == "dealer" else PublicUnderwritingIntake(
        bucket_id=room.id, full_name="Synthetic new file", email="synthetic@example.test", token_hash=uuid4().hex)
    env.db.add(source)
    await env.db.flush()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"source_kind": source_kind, "source_id": str(source.id)}
        resolved = await client.post("/application-profiles/resolve", json=body)
        assert resolved.status_code == 200, resolved.text
        identity = resolved.json()["id"]
        repeated = await client.post("/application-profiles/resolve", json=body)
        assert repeated.status_code == 200 and repeated.json()["id"] == identity
        read = await client.get(f"/application-profiles/{identity}/fee-pricing")
        assert read.status_code == 200, read.text
        fees = read.json()["fee_economics"]
        assert fees["budget_revision"] == 1 and fees["origination_pricing"]["value"] == 4
        saved = await client.patch(f"/application-profiles/{identity}/fee-pricing", json={
            "expected_budget_revision": fees["budget_revision"], "origination": {"row_id": fees["origination_pricing"]["row_id"], "method": "percent", "value": 5}})
        assert saved.status_code == 200, saved.text
        assert saved.json()["fee_economics"]["origination_pricing"]["value"] == 5
        assert (await client.get(f"/application-profiles/{uuid4()}/fee-pricing")).status_code == 404


async def test_target_net_fee_change_requires_explicit_atomic_budget_and_principal_save(env):
    env.profile.deal_budget = {**env.profile.deal_budget, "loan_amount_mode": "target_net", "target_net_amount": "100000",
        "rows": [cost(method="percent", value=2, settlement="withheld")]}
    await env.db.flush()
    before = deepcopy(env.profile.deal_budget)
    with pytest.raises(HTTPException) as error:
        await deal_budget.sync_fee_pricing(env.db, env.profile, {"expected_budget_revision": 4,
            "origination": {"method": "percent", "value": 6.5}}, env.actor)
    assert error.value.status_code == 409
    assert error.value.detail["action"] == "open_deal_budget"
    assert error.value.detail["code"] == "fee_pricing_requires_atomic_principal"
    assert env.profile.deal_budget == before and env.profile.financial_plan["new_loan_amount"] == 100000


async def test_public_referral_creation_seeds_only_working_qc_pricing_and_retry_preserves_staff_choice(env, monkeypatch):
    marketing = AsyncMock()
    monkeypatch.setattr(arf_routes.email_marketing, "enroll", marketing)
    payload = arf_routes.ReferralCreate(idempotency_key=uuid4(), full_name="Synthetic referral", email="synthetic-referral@example.com", consent=True)
    response = await arf_routes.save_contact_referral(payload, env.db)
    assert response["status"] == "received"
    referral = (await env.db.execute(select(arf_routes.ARFReferral).where(
        arf_routes.ARFReferral.idempotency_key == str(payload.idempotency_key)))).scalar_one()
    profile = await env.db.get(ApplicationProfile, referral.profile_id)
    assert profile.forecast_fee_points == 4 and profile.underwriting_accepted_amount is None
    assert profile.deal_budget["rows"][0]["method"] == "percent"
    assert profile.deal_budget["rows"][0]["source_ref"] == "qc_fee_default:v1:general"
    profile.deal_budget = {**profile.deal_budget, "rows": [cost(method="fixed", value=5000)]}
    await env.db.commit()
    before = deepcopy(profile.deal_budget)
    await arf_routes.save_contact_referral(payload, env.db)
    assert profile.deal_budget == before
    marketing.assert_awaited_once()


@pytest.mark.parametrize("held_authored", [False, True])
async def test_program_audit_receipt_uses_state_reloaded_after_lock_not_earlier_route_read(env, monkeypatch, held_authored):
    env.profile.deal_budget = {}
    env.profile.forecast_fee_points = None
    fee_pricing_policy.seed_default_origination(env.profile)
    await env.db.flush()
    original_refresh = env.db.refresh
    refreshed = False

    async def held_update(instance, *args, **kwargs):
        nonlocal refreshed
        if instance is env.profile and "program_selection_mode" in (kwargs.get("attribute_names") or []):
            assert not refreshed
            refreshed = True
            # Emulate another fee writer committing while this request waits
            # for its profile lock. Exercise the real ORM reload and writer.
            newer = deepcopy(instance.deal_budget)
            newer["revision"] = 2
            newer["rows"][0]["value"] = "5"
            if held_authored:
                newer["rows"][0].update(origin="manual", source_ref=None)
            instance.deal_budget = newer
            deal_budget.project_legacy(instance, newer)
            await env.db.flush()
        return await original_refresh(instance, *args, **kwargs)

    monkeypatch.setattr(env.db, "refresh", held_update)
    candidate = ProgramFitCandidate(program_key="private_funding", program_name="Private funding", catalog_id=uuid4(),
        public_slug="private-funding", eligible=False, recommendation_status="criteria_unavailable", criteria_status="not_published")
    monkeypatch.setattr(application_programs, "published_candidates", AsyncMock(return_value=[candidate]))
    readiness = SimpleNamespace(selections=[SimpleNamespace(program_key="private_funding")], selection_mode="manual")
    monkeypatch.setattr(application_programs, "get_program_readiness", AsyncMock(return_value=readiness))
    await routes.update_application_programs(env.profile.id,
        ApplicationProgramsPatch(program_keys=["private_funding"], confirmed=True), env.actor, BackgroundTasks(), env.db)
    receipt = env.audit.call_args.kwargs["metadata"]["working_fee_default_change"]
    assert refreshed
    if held_authored:
        assert receipt is None and env.profile.forecast_fee_points == 5
    else:
        assert receipt["before"]["revision"] == 2 and receipt["before"]["rows"][0]["value"] == "5"
        assert receipt["after"]["revision"] == 3 and receipt["after"]["rows"][0]["value"] == "6.5"
        assert env.profile.forecast_fee_points == 6.5
