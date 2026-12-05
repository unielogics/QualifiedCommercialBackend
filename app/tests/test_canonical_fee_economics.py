"""Closing-fee projection, exact-row edits and configured-only program limits."""
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile, ApplicationProgramSelection
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.funding_program import FundingProgramCatalog, FundingProgramCommercialTerms
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import application_profiles as application_routes
from app.routers import operator_files
from app.schemas.application_profile import ApplicationUnderwritingPatch
from app.schemas.deal_budget import DealCostRow
from app.schemas.fee_economics import FeeEconomics, FeePricingPatch
from app.schemas.operator_file import UnifiedFileEconomicsPatch, UnifiedFileRow
from app.services import ach_fee_workflow, deal_budget, fee_economics, funding_programs, payments
from app.tests._sqlite_schema import sqlite_session, sqlite_template


def cost(category="origination", method="fixed", value=6500, **extra):
    return DealCostRow(id=uuid4(), label="Reviewed closing fee", category=category, method=method,
        value=value, **extra).model_dump(mode="json")


def profile(rows=None, *, accepted=100_000, proposal=200_000):
    return SimpleNamespace(id=uuid4(), underwriting_accepted_amount=accepted, underwriting_approved_amount=300_000,
        underwriting_funded_amount=None, underwriting_term_sheet_amount=None, estimated_close_date=None,
        forecast_fee_points=None, forecast_consulting_fee=None, financial_plan={"new_loan_amount": proposal},
        deal_budget={"revision": 4, "currency": "USD", "rows": rows if rows is not None else [cost()]})


def test_flat_origination_and_percentage_consulting_use_canonical_rows_without_alias_coercion():
    owner = profile([cost(), cost("consulting", "percent", 1)])
    result = fee_economics.projection(owner)
    assert FeeEconomics.model_validate(result).model_dump()["total_amount"] == 7500
    assert result["origination_amount"] == 6500 and result["consulting_amount"] == 1000
    assert result["amount_basis"] == "accepted_amount" and result["basis_amount"] == 100000
    assert result["pricing_loan_amount"] == 200000
    assert owner.forecast_fee_points is None and owner.forecast_consulting_fee is None
    assert fee_economics.accepted_earnings(owner).total == Decimal("7500")


def test_proposal_preview_is_explicit_and_never_promoted_to_accepted_forecasts():
    owner = profile([cost(method="percent", value=5), cost("consulting", "fixed", 500)], accepted=None)
    preview = fee_economics.projection(owner)
    assert preview["amount_basis"] == "proposal_amount" and preview["origination_amount"] == 10000
    accepted = fee_economics.projection(owner, allow_proposal=False)
    assert accepted["amount_basis"] == "unavailable" and accepted["origination_amount"] is None
    assert accepted["known_subtotal"] == 500 and accepted["total_amount"] is None and not accepted["complete"]
    assert fee_economics.accepted_earnings(owner).total is None
    owner.deal_budget["rows"][0] = cost(value=6500)
    assert fee_economics.accepted_earnings(owner).origination_earnings == 6500


def test_multiple_rows_remain_itemized_disabled_and_other_payees_do_not_become_qc_income():
    rows = [cost(value=3000), cost(value=3500), cost(value=9000, enabled=False),
        cost(value=7000, recipient_role="lender"), cost("escrow_reserve", value=8000),
        cost("consulting", value=100, timing="monthly")]
    result = fee_economics.projection(profile(rows))
    assert result["origination_amount"] == 6500 and result["total_amount"] == 6500
    assert result["origination_pricing"] is None and len(result["rows"]) == 3
    assert result["consulting_pricing"] == {"row_id": None, "method": "fixed", "value": None, "editable": True, "origin": None, "source_ref": None}


def test_unknown_pricing_and_applicability_are_not_zero_but_known_zero_is_retained():
    owner = profile([cost(value=0), cost("consulting", value=None)])
    result = fee_economics.projection(owner)
    assert result["origination_amount"] == 0 and result["consulting_amount"] is None
    assert result["total_amount"] is None and result["known_subtotal"] == 0 and not result["complete"]
    owner.deal_budget["rows"] = [cost(value=6500, applicability="company_managed")]
    result = fee_economics.projection(owner)
    assert result["rows"][0]["applies"] is None and result["total_amount"] is None


def test_projection_omits_private_notes_and_keeps_empty_budget_distinct_from_legacy_fallback():
    owner = profile([cost(notes="Private commission instruction", recipient="Private staff")])
    assert "Private" not in str(fee_economics.projection(owner))
    owner.forecast_fee_points = 10
    owner.deal_budget["rows"] = []
    result = fee_economics.projection(owner)
    assert result["source"] == "deal_budget" and result["total_amount"] is None and result["origination_pricing"]["row_id"] is None
    owner.deal_budget = None
    assert fee_economics.projection(owner)["source"] == "legacy"
    assert fee_economics.accepted_earnings(owner).origination_earnings == 10000


@pytest.mark.parametrize("item", [{"method": "fixed", "value": "1.001"}, {"method": "percent", "value": 101},
    {"method": "fixed", "value": True}, {"method": "percent", "value": "NaN"}])
def test_fee_pricing_validation_rejects_unsafe_values(item):
    with pytest.raises(ValidationError):
        FeePricingPatch(expected_budget_revision=0, origination=item)


@pytest.mark.parametrize("schema", [ApplicationUnderwritingPatch, UnifiedFileEconomicsPatch])
def test_new_fee_pricing_cannot_be_mixed_with_legacy_alias_writes(schema):
    with pytest.raises(ValidationError, match="not both"):
        schema(forecast_fee_points=3, fee_pricing={"expected_budget_revision": 0, "origination": {"method": "fixed", "value": 6500}})


def test_payment_snapshots_and_allocation_binding_change_on_methods_revisions_and_amounts():
    owner = profile([cost(value=5000), cost("consulting", value=500)])
    first = payments.economics_snapshot(owner)
    assert first.origination_fee_cents == 500000 and first.gross_fee_cents == 550000
    original = first.model_dump(mode="json")
    owner.deal_budget = deepcopy(owner.deal_budget)
    owner.deal_budget["rows"][0]["value"] = "6000"
    owner.deal_budget["revision"] += 1
    current = payments.economics_snapshot(owner)
    assert current.origination_fee_cents == 600000 and current.source_stamp != first.source_stamp
    assert first.model_dump(mode="json") == original
    allocation = {"client_ach_cents": 550000}
    old = SimpleNamespace(id=uuid4(), version=1, collection_mode="client_ach", gross_fee_cents=550000,
        origination_client_ach_cents=500000, consulting_client_ach_cents=50000, updated_at=None,
        allocation=allocation, allocation_sha256=payments._allocation_source_hash(allocation, first.source_stamp))
    assert payments.allocation_response(old, current_gross_cents=550000, current_source_stamp=first.source_stamp).is_current
    owner.deal_budget["rows"][0].update(method="percent", value="5")
    owner.deal_budget["revision"] += 1
    same_total = payments.economics_snapshot(owner)
    assert same_total.gross_fee_cents == first.gross_fee_cents
    assert not payments.allocation_response(old, current_gross_cents=same_total.gross_fee_cents, current_source_stamp=same_total.source_stamp).is_current
    assert "$5,000.00 flat" in ach_fee_workflow._origination_pricing_display(first)


async def test_issued_fee_snapshot_is_not_rewritten_and_changed_canonical_pricing_blocks_release(monkeypatch):
    owner = profile([cost(value=5000)])
    old = payments.economics_snapshot(owner)
    obligation = SimpleNamespace(id=uuid4(), application_profile_id=owner.id, status="prepared", superseded_at=None,
        economics_snapshot=old.model_dump(mode="json"), accepted_amount=old.accepted_amount, origination_points=None,
        origination_fee_cents=500000, consulting_fee_cents=0, gross_fee_cents=500000, client_ach_cents=500000,
        bank_direct_cents=0, external_cents=0, deferred_cents=0, waived_cents=0,
        origination_client_ach_cents=500000, consulting_client_ach_cents=0)
    original = deepcopy(obligation.economics_snapshot)
    owner.deal_budget = {**owner.deal_budget, "revision": 5, "rows": [cost(value=6000)]}
    monkeypatch.setattr(payments, "_fee_agreement_is_current", AsyncMock(return_value=True))
    monkeypatch.setattr(payments, "fee_lines_have_current_governing_agreements", AsyncMock(return_value=True))
    monkeypatch.setattr(payments, "latest_allocation", AsyncMock(return_value=None))
    blockers = await payments.fee_obligation_snapshot_blockers(SimpleNamespace(get=AsyncMock(return_value=owner)), obligation)
    assert "Closing-fee pricing changed; prepare a new fee obligation" in blockers
    assert obligation.economics_snapshot == original and obligation.origination_fee_cents == 500000


def test_existing_signed_agreement_text_keeps_legacy_labels_while_new_flat_pricing_is_accurate():
    snapshot = {key: "Synthetic" for key in ("agreement_id", "business_name", "client_name", "profile_id", "accepted_amount_display")}
    snapshot.update(fee_lines=[], origination_points_display="2%", qc_countersignature={key: "Synthetic" for key in
        ("typed_name", "title", "email", "stored_signature_id", "signature_sha256", "adopted_at")})
    snapshot.update({key: 0 for key in ("consulting_fee_cents", "gross_fee_cents", "client_ach_cents", "bank_direct_cents", "external_cents", "deferred_cents", "waived_cents")})
    original = ach_fee_workflow._agreement_text(snapshot)
    assert "Origination fee percentage: 2%" in original and "Fixed consulting fee: $0.00" in original
    new = ach_fee_workflow._agreement_text({**snapshot, "fee_economics": {"source": "deal_budget"}, "origination_points_display": "$6,500.00 flat"})
    assert "Origination fee pricing: $6,500.00 flat" in new and "Fixed consulting fee:" not in new


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "canonical_fee_economics")


@pytest.fixture
async def env(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        owner = ApplicationProfile(funding_category="mca_refinance", financial_plan={"new_loan_amount": 100000},
            underwriting_accepted_amount=100000, deal_budget={"revision": 4, "currency": "USD", "rows": [cost(method="percent", value=2)]})
        db.add(owner)
        await db.flush()
        audit = AsyncMock()
        monkeypatch.setattr("app.services.application_profiles.log_profile_action", audit)
        yield SimpleNamespace(db=db, profile=owner, actor=SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC), audit=audit)


async def configured_cap(env, value, *, program_key="mca_refinance"):
    program = FundingProgramCatalog(program_key=program_key, public_slug=program_key, name="Synthetic program")
    env.db.add(program)
    await env.db.flush()
    terms = FundingProgramCommercialTerms(program_id=program.id, version=1, status="published", qc_fee_cap_percent=value)
    env.db.add(terms)
    env.db.add(ApplicationProgramSelection(profile_id=env.profile.id, program_key=program_key, program_name=program.name, source="operator"))
    await env.db.flush()
    return program, terms


async def test_exact_row_fee_patch_preserves_other_rows_and_flat_does_not_become_points(env):
    existing = env.profile.deal_budget["rows"][0]
    other = cost("consulting", value=500, enabled=False)
    env.profile.deal_budget = {**env.profile.deal_budget, "rows": [existing, other]}
    await env.db.flush()
    await deal_budget.sync_fee_pricing(env.db, env.profile, {"expected_budget_revision": 4,
        "origination": {"row_id": existing["id"], "method": "fixed", "value": 6500}}, env.actor)
    await env.db.flush()
    assert env.profile.deal_budget["revision"] == 5 and env.profile.deal_budget["rows"][1] == other
    assert env.profile.deal_budget["rows"][0]["id"] == existing["id"]
    assert env.profile.forecast_fee_points is None
    assert fee_economics.projection(env.profile)["origination_amount"] == 6500
    assert env.profile.underwriting_accepted_amount == 100000 and env.profile.financial_plan == {"new_loan_amount": 100000}
    env.audit.assert_awaited_once()


@pytest.mark.parametrize("failure", ["revision", "row", "multiple", "role"])
async def test_fee_patch_conflicts_do_not_mutate_budget_or_legacy_fields(env, failure):
    if failure == "multiple":
        env.profile.deal_budget = {**env.profile.deal_budget, "rows": [*env.profile.deal_budget["rows"], cost(value=400)]}
        await env.db.flush()
    before = deepcopy(env.profile.deal_budget)
    patch = {"expected_budget_revision": 3 if failure == "revision" else 4,
        "origination": {"method": "fixed", "value": 6500, **({"row_id": str(uuid4())} if failure == "row" else {})}}
    actor = SimpleNamespace(id=uuid4(), role=Role.BROKER) if failure == "role" else env.actor
    with pytest.raises(HTTPException) as error:
        await deal_budget.sync_fee_pricing(env.db, env.profile, patch, actor)
    assert error.value.status_code == (403 if failure == "role" else 409)
    assert env.profile.deal_budget == before and env.profile.forecast_fee_points is None
    env.audit.assert_not_awaited()


async def test_fee_patch_creates_only_the_absent_category_and_keeps_disabled_lines(env):
    disabled = cost(value=9000, enabled=False)
    env.profile.deal_budget = {**env.profile.deal_budget, "rows": [disabled]}
    await env.db.flush()
    await deal_budget.sync_fee_pricing(env.db, env.profile, {"expected_budget_revision": 4,
        "origination": {"method": "fixed", "value": 6500}, "consulting": {"method": "percent", "value": 1}}, env.actor)
    assert env.profile.deal_budget["rows"][0] == disabled and len(env.profile.deal_budget["rows"]) == 3
    assert env.profile.forecast_fee_points is None and env.profile.forecast_consulting_fee is None
    assert fee_economics.projection(env.profile)["total_amount"] == 7500


@pytest.mark.parametrize(("accepted", "gross", "allowed"), [(50000, 500000, True), (500000, 100000, False)])
async def test_configured_flat_cap_uses_pricing_gross_not_the_accepted_earnings_basis(env, accepted, gross, allowed):
    await configured_cap(env, 2)
    env.profile.underwriting_accepted_amount = accepted
    env.profile.financial_plan = {"new_loan_amount": gross}
    await env.db.flush()
    patch = {"expected_budget_revision": 4, "origination": {"method": "fixed", "value": 6500}}
    if not allowed:
        with pytest.raises(HTTPException) as error:
            await deal_budget.sync_fee_pricing(env.db, env.profile, patch, env.actor)
        assert error.value.status_code == 422 and env.profile.deal_budget["revision"] == 4
    else:
        await deal_budget.sync_fee_pricing(env.db, env.profile, patch, env.actor)
        result = fee_economics.projection(env.profile)
        assert result["basis_amount"] == 50000 and result["pricing_loan_amount"] == 500000
        assert result["origination_amount"] == 6500
        review = await funding_programs.qc_fee_cap_review_for_profile(env.db, env.profile)
        assert review["current_qc_fee_percent"] == pytest.approx(1.3) and not review["review_required"]


async def test_only_explicit_published_caps_apply_including_non_mca_selected_programs(env):
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) is None
    await funding_programs.enforce_qc_fee_cap_for_profile(env.db, env.profile, 8)
    env.profile.funding_category = "general_capital"
    await configured_cap(env, 5, program_key="working_capital")
    assert await funding_programs.published_qc_fee_cap_for_profile(env.db, env.profile) == 5
    with pytest.raises(HTTPException):
        await funding_programs.enforce_qc_fee_cap_for_profile(env.db, env.profile, Decimal("5.01"))
    await funding_programs.enforce_qc_fee_cap_for_profile(env.db, env.profile, 5)


@pytest.mark.parametrize("details", [{"applicability": "company_managed"}, {"method": "percent", "basis": "investor_funding"}])
async def test_simplified_pricing_cannot_replace_conditional_or_other_basis_fees(env, details):
    special = cost("consulting", value=1, **details)
    env.profile.deal_budget = {**env.profile.deal_budget, "rows": [special]}
    await env.db.flush()
    result = fee_economics.projection(env.profile)
    assert result["consulting_pricing"]["editable"] is False
    before = deepcopy(env.profile.deal_budget)
    with pytest.raises(HTTPException) as error:
        await deal_budget.sync_fee_pricing(env.db, env.profile, {"expected_budget_revision": 4,
            "consulting": {"row_id": special["id"], "method": "fixed", "value": 500}}, env.actor)
    assert error.value.status_code == 409 and env.profile.deal_budget == before


async def test_actual_underwriting_routes_return_saved_flat_fees_and_reject_stale_or_unscoped_writes(env, monkeypatch):
    monkeypatch.setattr("app.services.financing_projection.read", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(application_routes.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/application-profiles/{env.profile.id}/underwriting", json={
            "fee_pricing": {"expected_budget_revision": 4, "origination": {"method": "fixed", "value": 6500},
                "consulting": {"method": "fixed", "value": 500}}})
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["forecast_fee_points"] is None and data["forecast_origination_earnings"] == 6500
        assert data["forecast_consulting_earnings"] == 500 and data["forecast_earnings"] == 7000
        assert data["fee_economics"]["budget_revision"] == 5 and data["qc_fee_cap_percent"] is None
        saved = deepcopy(env.profile.deal_budget)
        rejected = await client.patch(f"/application-profiles/{env.profile.id}/underwriting", json={
            "fee_pricing": {"expected_budget_revision": 4, "origination": {"method": "percent", "value": 5}}})
        assert rejected.status_code == 409 and env.profile.deal_budget == saved
        read = await client.get(f"/application-profiles/{env.profile.id}/underwriting?include_financing=false")
        assert read.status_code == 200 and read.json()["fee_economics"]["total_amount"] == 7000
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4(), role=Role.BROKER, broker=None)
        assert (await client.get(f"/application-profiles/{env.profile.id}/underwriting")).status_code == 403


async def test_operator_patch_uses_the_same_canonical_row_writer_and_projects_the_response(env, monkeypatch):
    source_id = uuid4()
    row = UnifiedFileRow(id=f"intake:{source_id}", source_kind="intake", source_id=source_id, ref="SYNTHETIC",
        intake_id=source_id,
        title="Synthetic fee file", vertical="main_street", vertical_label="Main street", origin="ai_intake",
        origin_label="Synthetic", source_label="Synthetic", normalized_stage="Applicant intake", health="Review", health_tone="mut", updated_at=datetime.now(UTC))
    monkeypatch.setattr(operator_files.profiles, "resolve_profile", AsyncMock(return_value=env.profile))
    monkeypatch.setattr(operator_files, "_profile_map_for_rows", AsyncMock(return_value={("intake", source_id): env.profile}))
    monkeypatch.setattr(operator_files, "_team_names_for_profiles", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.funding_opportunities.bulk_summaries", AsyncMock(return_value={}))

    async def rows(user, db):
        await operator_files._decorate_pipeline_state([row], user, db)
        return [row]

    monkeypatch.setattr(operator_files, "_all_rows", rows)
    app = FastAPI()
    app.include_router(operator_files.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/operator-files/intake/{source_id}/economics", json={"fee_pricing": {
            "expected_budget_revision": 4, "origination": {"method": "fixed", "value": 6500}}})
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["fee_economics"]["origination_pricing"]["method"] == "fixed"
        assert data["forecast_origination_earnings"] == data["forecast_earnings"] == 6500


async def test_explicit_configured_mca_cap_above_three_can_be_published(env):
    program = FundingProgramCatalog(program_key="mca_refinance", public_slug="mca-refinance", name="Synthetic MCA")
    env.db.add(program)
    await env.db.flush()
    terms = FundingProgramCommercialTerms(program_id=program.id, version=1, status="draft", qc_fee_cap_percent=5)
    env.db.add(terms)
    await env.db.flush()
    result = await funding_programs.publish_commercial_terms(env.db, program, terms.id, "Configured policy", env.actor)
    assert result.status == "published" and result.qc_fee_cap_percent == 5


def test_new_private_fee_rows_are_removed_from_external_cockpit_projections():
    from app.services.financial_metric_review import redact_for_external
    cockpit = {"plan": {"economics": {"fee_economics": {"rows": [{"label": "Private QC fee"}]}},
        "record": {"accepted_fee_economics": {"rows": [{"label": "Private QC fee"}]}}}}
    for role in (Role.CLIENT, Role.BROKER, Role.REGIONAL_MANAGER):
        assert "Private QC fee" not in str(redact_for_external(cockpit, SimpleNamespace(role=role)))


@pytest.mark.parametrize(("amount_field", "before", "after", "allowed"), [
    ("accepted_amount", None, 1000000, True), ("accepted_amount", None, 100000, False),
    ("term_sheet_amount", 100000, 200000, True), ("term_sheet_amount", 200000, 100000, False),
])
async def test_combined_amount_and_fee_patch_prices_the_resulting_basis_and_rolls_back_on_failure(env, monkeypatch, amount_field, before, after, allowed):
    await configured_cap(env, 2 if amount_field == "accepted_amount" else 5)
    env.profile.financial_plan = {}
    attribute = "underwriting_accepted_amount" if amount_field == "accepted_amount" else "underwriting_term_sheet_amount"
    setattr(env.profile, attribute, before)
    profile_id = env.profile.id
    await env.db.commit()
    saved_budget = deepcopy(env.profile.deal_budget)
    monkeypatch.setattr("app.services.financing_projection.read", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(application_routes.router)

    async def database():
        try:
            yield env.db
        except Exception:
            await env.db.rollback()
            raise

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/application-profiles/{profile_id}/underwriting", json={amount_field: after,
            "fee_pricing": {"expected_budget_revision": 4, "origination": {"method": "fixed", "value": 6500}}})
    assert response.status_code == (200 if allowed else 422), response.text
    await env.db.refresh(env.profile)
    if allowed:
        assert getattr(env.profile, attribute) == after
        assert response.json()["fee_economics"]["origination_amount"] == 6500
        assert env.profile.deal_budget["revision"] == 5
    else:
        assert getattr(env.profile, attribute) == before and env.profile.deal_budget == saved_budget


@pytest.mark.parametrize("role", [Role.BROKER, Role.CLIENT])
async def test_profile_get_and_resolve_hide_all_private_fee_forecasts_for_assigned_external_roles(env, role):
    broker_id, owner_id, broker_user_id = uuid4(), uuid4(), uuid4()
    client = Client(name="Synthetic owner", email="synthetic@example.test", broker_id=broker_id, user_id=owner_id)
    bucket = Bucket(name="Synthetic fee room")
    env.db.add_all([client, bucket])
    await env.db.flush()
    intake = PublicUnderwritingIntake(client_id=client.id, bucket_id=bucket.id, full_name=client.name,
        email=client.email, token_hash=uuid4().hex, broker_id=broker_user_id)
    env.db.add(intake)
    await env.db.flush()
    env.profile.client_id, env.profile.intake_id = client.id, intake.id
    env.profile.deal_budget = {"revision": 4, "currency": "USD", "rows": [cost(), cost("consulting", "percent", 1)]}
    await env.db.flush()
    viewer = SimpleNamespace(id=owner_id if role == Role.CLIENT else broker_user_id, role=role,
        client=client if role == Role.CLIENT else None, broker=SimpleNamespace(id=broker_id) if role == Role.BROKER else None)
    app = FastAPI()
    app.include_router(application_routes.router)
    app.dependency_overrides[get_db] = lambda: env.db
    app.dependency_overrides[get_current_user] = lambda: viewer
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        for method, url, body in (("GET", f"/application-profiles/{env.profile.id}", None),
            ("POST", "/application-profiles/resolve", {"source_kind": "intake", "source_id": str(intake.id)})):
            response = await http.request(method, url, json=body)
            assert response.status_code == 200, response.text
            data = response.json()
            for key in ("fee_economics", "projected_fee_economics", "closing_milestone", "forecast_fee_points", "origination_fee_points", "forecast_consulting_fee",
                "forecast_origination_earnings", "forecast_consulting_earnings", "forecast_earnings"):
                assert data[key] is None
