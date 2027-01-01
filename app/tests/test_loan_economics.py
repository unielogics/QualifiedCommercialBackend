from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.capital_partners.models import CpListing
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_economics import LoanFeePolicy, ServicingClientCredit
from app.models.payments import ServicingManualPayment
from app.routers.loan_economics import ClientCreditWrite, LoanFeePolicyWrite, LoanSaleDraftWrite
from app.services import deal_budget
from app.services import loan_servicing_payments as servicing
from app.services import servicing_economics as economics
from app.tests._sqlite_schema import sqlite_session, sqlite_template

TODAY = date(2026, 12, 1)
USER = SimpleNamespace(
    id=uuid4(), role=Role.SUPER_ADMIN, name="Synthetic staff", email="staff@example.test"
)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(economics, "firm_today", lambda: TODAY)


def fee(**extra):
    return {
        "id": str(uuid4()),
        "label": "Maintenance",
        "category": "maintenance",
        "payer": "investor",
        "recipient_role": "platform",
        "method": "fixed",
        "value": 10,
        "timing": "monthly",
        "basis": "loan_amount",
        "enabled": True,
        "settlement": "separate",
        **extra,
    }


def source():
    terms = {
        "amount": 1000,
        "rate_pct": 12,
        "term_months": 3,
        "payments_per_year": 12,
        "repayment_frequency": "monthly",
        "structure": "amortizing",
        "currency": "USD",
    }
    budget = {
        "currency": "USD",
        "funding_mode": "single_investor",
        "costs_confirmed": True,
        "investor_funding_amount": 1000,
        "minimum_investor_contribution": 1000,
        "rows": [fee()],
    }
    terms.update(
        deal_budget_snapshot=deepcopy(budget),
        deal_budget_revision=4,
        deal_budget_calculation=deal_budget.calculate(budget, terms),
    )
    facility = CoverageClosing(
        id=uuid4(),
        profile_id=uuid4(),
        term_kind="application_term_sheet",
        term_sheet_id=uuid4(),
        term_sheet_version=2,
        offer_item_id=uuid4(),
        decision_at=datetime.now(UTC),
        status="closed",
        terms=terms,
        payoffs=[],
        revision=1,
        closing_date=date(2026, 11, 15),
        first_payment_date=date(2026, 12, 15),
        creditor_name="Synthetic creditor",
    )
    return facility, budget


def projection_policy(rows, effective=date(2026, 12, 16), revision=1):
    return SimpleNamespace(rows=rows, effective_from=effective, revision=revision)


def test_future_fee_projection_never_charges_elapsed_intervals():
    facility, budget = source()
    result = economics.prospective_forecast(facility, budget, [projection_policy([fee(value=17)])])
    assert result["investor_fees"] == 34
    assert result["platform_fee_revenue"] == 34
    assert [row["month"] for row in result["cash_flows"]] == [2, 3]
    assert result["investor_initial_outlay"] is None
    assert result["investor_net_roi_pct"] is None
    assert facility.terms["deal_budget_snapshot"] == budget


def test_future_interest_percent_uses_original_loan_interest_and_keeps_unknown_capital_unknown():
    facility, budget = source()
    row = fee(method="percent", basis="interest", value=20)
    result = economics.prospective_forecast(facility, budget, [projection_policy([row])])
    schedule = deal_budget._schedule(facility.terms)
    expected = sum(
        (Decimal(str(item["interest"])) * Decimal(".2")).quantize(Decimal(".01"))
        for item in schedule["rows"][1:]
    )
    assert result["platform_fee_revenue"] == float(expected)
    budget.update(funding_mode="multiple_investors", investor_funding_amount=None)
    assert economics.prospective_forecast(facility, budget, [projection_policy([row])]) is None


def test_unknown_fee_amount_is_not_silently_zero():
    facility, budget = source()
    result = economics.prospective_forecast(
        facility, budget, [projection_policy([fee(value=None)])]
    )
    assert result["investor_fees"] is None
    assert result["platform_fee_revenue"] is None
    assert result["investor_net_income"] is None


def test_newer_revision_supersedes_an_older_future_policy_without_reactivating_it():
    facility, budget = source()
    old = projection_policy([fee(value=20)], effective=date(2027, 1, 1), revision=1)
    new = projection_policy([fee(value=30)], effective=date(2026, 12, 16), revision=2)
    result = economics.prospective_forecast(facility, budget, [old, new])
    assert result["platform_fee_revenue"] == 60


def test_future_fee_projection_excludes_intervals_elapsed_since_policy_was_saved(monkeypatch):
    facility, budget = source()
    monkeypatch.setattr(economics, "firm_today", lambda: date(2027, 1, 16))
    result = economics.prospective_forecast(facility, budget, [projection_policy([fee(value=17)])])
    assert result["platform_fee_revenue"] == 17
    assert [row["month"] for row in result["cash_flows"]] == [3]


def test_all_approved_fee_shapes_and_calculation_are_preserved():
    facility, _ = source()
    budget, forecast = economics._approved(facility)
    assert budget == facility.terms["deal_budget_snapshot"]
    assert forecast == facility.terms["deal_budget_calculation"]
    budget["rows"].clear()
    assert facility.terms["deal_budget_snapshot"]["rows"]
    empty = SimpleNamespace(terms={"amount": 1000})
    assert economics._approved(empty) == (None, None)


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "loan_economics")


@pytest.fixture
async def db(database, tmp_path):
    async with sqlite_session(database, tmp_path) as session:
        yield session


async def prepare(db, monkeypatch):
    facility, budget = source()
    profile = ApplicationProfile(id=facility.profile_id, vertical="main_street")
    db.add_all([profile, facility])
    rows = servicing.build_contractual_schedule(facility)
    db.add_all(rows)
    await db.commit()

    async def load(_db, loan_id, user, **kwargs):
        if loan_id != facility.id:
            raise HTTPException(404, "Not found")
        return facility, profile

    monkeypatch.setattr(economics.servicing_portfolio, "load_servicing_file", load)
    monkeypatch.setattr(economics, "firm_today", lambda: TODAY)
    monkeypatch.setattr(economics.application_profiles, "log_profile_action", AsyncMock())
    return facility, profile, rows, budget


@pytest.mark.asyncio
async def test_client_credit_is_idempotent_reduces_balance_and_never_counts_as_cash(
    db, monkeypatch
):
    facility, _, rows, budget = await prepare(db, monkeypatch)
    payload = ClientCreditWrite(
        installment_id=rows[0].id,
        amount_cents=1000,
        reason="Service credit",
        idempotency_key=uuid4(),
    )
    credit = await economics.record_credit(db, facility.id, USER, payload)
    await db.commit()
    repeated = await economics.record_credit(db, facility.id, USER, payload)
    assert repeated.id == credit.id
    monkeypatch.setattr(economics, "_sale_listing", AsyncMock(return_value=None))
    result = await economics.read_economics(db, facility.id, USER)
    assert result["received"]["cash_received_cents"] == 0
    assert result["received"]["client_credit_cents"] == 1000
    assert (
        result["received"]["remaining_scheduled_cents"]
        == sum(row.amount_cents for row in rows) - 1000
    )
    assert len(result["credits"]) == 1
    assert result["received"]["investor_paid_cents"] is None
    assert result["forecast"] == facility.terms["deal_budget_calculation"]
    assert facility.terms["deal_budget_snapshot"] == budget
    entries = await servicing._entries(db, [rows[0].id])
    assert entries[rows[0].id][0]["method"] == "client_credit"
    summary = servicing._summary(
        [servicing._installment_view(row, entries[row.id], TODAY, None) for row in rows],
        TODAY,
        facility,
    )
    assert summary["remaining_principal_cents"] is None


@pytest.mark.asyncio
async def test_partial_cash_and_credit_remain_separate(db, monkeypatch):
    facility, _, rows, _ = await prepare(db, monkeypatch)
    db.add(
        ServicingManualPayment(
            id=uuid4(),
            installment_id=rows[0].id,
            idempotency_key=uuid4(),
            amount_cents=500,
            received_on=TODAY,
            reference="Synthetic receipt",
            pdf_bucket_file_id=uuid4(),
            pdf_sha256="a" * 64,
        )
    )
    await db.flush()
    await economics.record_credit(
        db,
        facility.id,
        USER,
        ClientCreditWrite(
            installment_id=rows[0].id,
            amount_cents=700,
            reason="Account adjustment",
            idempotency_key=uuid4(),
        ),
    )
    monkeypatch.setattr(economics, "_sale_listing", AsyncMock(return_value=None))
    result = await economics.read_economics(db, facility.id, USER)
    assert result["received"]["cash_received_cents"] == 500
    assert result["received"]["client_credit_cents"] == 700


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["too_large", "foreign_installment", "reused_reference", "refinanced", "pending"]
)
async def test_credit_rejects_unsafe_or_wrong_file_adjustments(db, monkeypatch, case):
    facility, _, rows, _ = await prepare(db, monkeypatch)
    payload = ClientCreditWrite(
        installment_id=rows[0].id,
        amount_cents=1000,
        reason="Service credit",
        idempotency_key=uuid4(),
    )
    if case == "too_large":
        payload.amount_cents = rows[0].amount_cents + 1
    elif case == "foreign_installment":
        payload.installment_id = uuid4()
    elif case == "refinanced":
        facility.refinanced_by_id = uuid4()
    elif case == "reused_reference":
        await economics.record_credit(db, facility.id, USER, payload)
        payload.amount_cents += 1
    else:
        monkeypatch.setattr(
            servicing,
            "_entries",
            AsyncMock(
                return_value={
                    rows[0].id: [{"id": uuid4(), "credited_cents": 0, "status": "pending"}]
                }
            ),
        )
    with pytest.raises(HTTPException) as error:
        await economics.record_credit(db, facility.id, USER, payload)
    assert error.value.status_code in {404, 409, 422}


@pytest.mark.asyncio
async def test_fee_policy_is_future_only_versioned_and_preserves_funded_source(db, monkeypatch):
    facility, _, _, budget = await prepare(db, monkeypatch)
    payload = LoanFeePolicyWrite(
        expected_revision=0,
        effective_from=date(2026, 12, 16),
        rows=[fee(value=12)],
        reason="Future maintenance adjustment",
    )
    await economics.save_fee_policy(db, facility.id, USER, payload)
    await db.commit()
    with pytest.raises(HTTPException) as error:
        await economics.save_fee_policy(db, facility.id, USER, payload)
    assert error.value.status_code == 409
    assert facility.terms["deal_budget_snapshot"] == budget
    assert (await economics._policies(db, facility.id))[0].revision == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["past", "closing", "unknown_source"])
async def test_fee_policy_cannot_rewrite_past_or_signed_closing_fees(db, monkeypatch, case):
    facility, _, _, _ = await prepare(db, monkeypatch)
    payload = LoanFeePolicyWrite(
        expected_revision=0,
        effective_from=date(2026, 12, 16),
        rows=[fee()],
        reason="Review adjustment",
    )
    if case == "past":
        payload.effective_from = TODAY
    elif case == "unknown_source":
        facility.terms = {
            key: value for key, value in facility.terms.items() if key != "deal_budget_snapshot"
        }
    else:
        payload = LoanFeePolicyWrite(
            expected_revision=0,
            effective_from=date(2026, 12, 16),
            rows=[fee(timing="closing")],
            reason="Review adjustment",
        )
    with pytest.raises(HTTPException) as error:
        await economics.save_fee_policy(db, facility.id, USER, payload)
    assert error.value.status_code in {409, 422}


@pytest.mark.asyncio
async def test_marketplace_draft_uses_frozen_loan_and_never_publishes(db, monkeypatch):
    facility, profile, _, budget = await prepare(db, monkeypatch)
    monkeypatch.setattr(economics, "_sale_listing", AsyncMock(return_value=None))
    monkeypatch.setattr(
        economics,
        "resolve_collection_recipient",
        AsyncMock(return_value={"name": "Synthetic borrower"}),
    )
    result = await economics.marketplace_draft(db, facility.id, USER)
    row = await db.get(CpListing, UUID(result["id"]))
    assert row.status == "draft"
    assert row.published_at is None
    assert row.offered_amount is None
    assert row.minimum_investment is None
    assert row.profile_id == profile.id
    assert row.source_snapshot["funded_terms"]["deal_budget_snapshot"] == budget
    assert row.source_snapshot["servicing_facility_id"] == str(facility.id)
    assert row.source_snapshot["remaining_principal_cents"] == 100000
    assert row.source_snapshot["borrower_payment_frequency"] == "monthly"
    with pytest.raises(HTTPException) as error:
        await economics.marketplace_draft(db, facility.id, SimpleNamespace(role=Role.LOAN_EXEC))
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_unsupported_borrower_cadence_requires_explicit_investor_distribution_choice(
    db, monkeypatch
):
    facility, _, _, _ = await prepare(db, monkeypatch)
    monkeypatch.setattr(economics, "_borrower_frequency", lambda _: "weekly")
    monkeypatch.setattr(
        economics,
        "resolve_collection_recipient",
        AsyncMock(return_value={"name": "Synthetic borrower"}),
    )
    with pytest.raises(HTTPException) as error:
        await economics.marketplace_draft(db, facility.id, USER)
    assert error.value.status_code == 422
    result = await economics.marketplace_draft(
        db, facility.id, USER, LoanSaleDraftWrite(investor_payment_frequency="quarterly")
    )
    row = await db.get(CpListing, UUID(result["id"]))
    assert row.payment_frequency == "quarterly"
    assert row.source_snapshot["borrower_payment_frequency"] == "weekly"
    assert (
        row.source_snapshot["funded_terms"]["repayment_frequency"]
        == facility.terms["repayment_frequency"]
    )


@pytest.mark.asyncio
async def test_existing_marketplace_listing_is_reused(db, monkeypatch):
    facility, _, _, _ = await prepare(db, monkeypatch)
    existing = SimpleNamespace(id=uuid4(), ref="QC-BZ-0001", name="Existing", status="draft")
    monkeypatch.setattr(economics, "_sale_listing", AsyncMock(return_value=existing))
    result = await economics.marketplace_draft(db, facility.id, USER)
    assert result["id"] == str(existing.id)


@pytest.mark.asyncio
async def test_paid_loan_cannot_create_a_sale_offering(db, monkeypatch):
    facility, _, rows, _ = await prepare(db, monkeypatch)
    monkeypatch.setattr(
        economics,
        "resolve_collection_recipient",
        AsyncMock(return_value={"name": "Synthetic borrower"}),
    )
    for row in rows:
        await economics.record_credit(
            db,
            facility.id,
            USER,
            ClientCreditWrite(
                installment_id=row.id,
                amount_cents=row.amount_cents,
                reason="Final account credit",
                idempotency_key=uuid4(),
            ),
        )
    with pytest.raises(HTTPException) as error:
        await economics.marketplace_draft(db, facility.id, USER)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_sale_lookup_never_reuses_generic_or_other_facility_listings(db, monkeypatch):
    facility, profile, _, _ = await prepare(db, monkeypatch)

    def listing(ref, **snapshot):
        return CpListing(
            id=uuid4(),
            ref=ref,
            profile_id=profile.id,
            source_kind="profile",
            vertical="business",
            name=ref,
            status="draft",
            source_snapshot=snapshot,
        )

    generic = listing("QC-BZ-0101")
    other = listing("QC-BZ-0102", servicing_facility_id=str(uuid4()))
    same = listing("QC-BZ-0103", servicing_facility_id=str(facility.id))
    db.add_all([generic, other])
    await db.flush()
    assert await economics._sale_listing(db, facility, profile) is None
    db.add(same)
    await db.flush()
    assert (await economics._sale_listing(db, facility, profile)).id == same.id
    same.status = "funded"
    await db.flush()
    assert await economics._sale_listing(db, facility, profile) is None


@pytest.mark.asyncio
async def test_full_noncash_credit_prevents_late_fees_and_reminders(db, monkeypatch):
    from app.schemas.loan_collection import CollectionSettings
    from app.services import loan_collection

    facility, _, rows, _ = await prepare(db, monkeypatch)
    await economics.record_credit(
        db,
        facility.id,
        USER,
        ClientCreditWrite(
            installment_id=rows[0].id,
            amount_cents=rows[0].amount_cents,
            reason="Full account credit",
            idempotency_key=uuid4(),
        ),
    )
    views, _ = await servicing._views(db, [facility], date(2026, 12, 16))
    paid = views[facility.id][0]
    assert paid["remaining_cents"] == 0
    assert paid["status"] == "paid"
    settings = CollectionSettings(
        effective_from=TODAY,
        reminders_enabled=True,
        late_fee_enabled=True,
        late_fee_grace_days=1,
        late_fee_flat_cents=1000,
    )
    assert loan_collection.fee_amount(settings, paid, date(2026, 12, 16)) == 0
    assert (
        loan_collection.notification_kind(settings, paid, datetime(2026, 12, 16, 15, tzinfo=UTC))
        is None
    )


def test_new_economics_models_use_a_single_following_migration():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    migrations = ScriptDirectory.from_config(Config("alembic.ini"))
    assert migrations.get_revision("0302_loan_economics").down_revision == "0301_loan_collection"
    assert migrations.get_heads() == ["0362_owner_draft_details"]
    assert migrations.get_revision("0362_owner_draft_details").down_revision == "0361_draft_suggestion"
    assert migrations.get_revision("0361_draft_suggestion").down_revision == "0360_wa_credit"
    assert migrations.get_revision("0360_wa_credit").down_revision == "0359_social_inbound"
    assert migrations.get_revision("0359_social_inbound").down_revision == "0358_google_spend"
    assert migrations.get_revision("0358_google_spend").down_revision == "0357_search_counters"
    assert migrations.get_revision("0357_search_counters").down_revision == "0356_customer_doc_release"
    assert migrations.get_revision("0356_customer_doc_release").down_revision == "0355_transfer_instructions"
    assert migrations.get_revision("0355_transfer_instructions").down_revision == "0354_meta_ads_manager_days"
    assert migrations.get_revision("0354_meta_ads_manager_days").down_revision == "0353_field_repeat_requests"
    assert migrations.get_revision("0353_field_repeat_requests").down_revision == "0352_meta_spend"
    assert migrations.get_revision("0352_meta_spend").down_revision == "0351_concierge_claude"
    assert migrations.get_revision("0351_concierge_claude").down_revision == "0350_loan_wire_reports"
    assert migrations.get_revision("0350_loan_wire_reports").down_revision == "0349_loan_portal_payments"
    assert migrations.get_revision("0349_loan_portal_payments").down_revision == "0348_loan_portal_access"
    assert migrations.get_revision("0348_loan_portal_access").down_revision == "0347_field_desk_handoffs"
    assert migrations.get_revision("0347_field_desk_handoffs").down_revision == "0346_lead_response"
    assert migrations.get_revision("0346_lead_response").down_revision == "0345_ez_term_drafts"
    assert migrations.get_revision("0345_ez_term_drafts").down_revision == "0344_uf_concierge"
    assert migrations.get_revision("0344_uf_concierge").down_revision == "0343_pipeline_follow_up"
    assert migrations.get_revision("0343_pipeline_follow_up").down_revision == "0342_pipeline_alerts"
    assert migrations.get_revision("0342_pipeline_alerts").down_revision == "0341_lead_alerts"
    assert migrations.get_revision("0341_lead_alerts").down_revision == "0340_audit_bank_cadence"
    assert migrations.get_revision("0340_audit_bank_cadence").down_revision == "0339_connection_events"
    assert migrations.get_revision("0339_connection_events").down_revision == "0338_ucc_tracking"
    assert migrations.get_revision("0338_ucc_tracking").down_revision == "0337_middesk_verify_sync"
    assert migrations.get_revision("0337_middesk_verify_sync").down_revision == "0336_middesk_verify_access"
    assert migrations.get_revision("0336_middesk_verify_access").down_revision == "0335_financing_plan"
    assert migrations.get_revision("0335_financing_plan").down_revision == "0334_middesk_verify_research"
    assert migrations.get_revision("0334_middesk_verify_research").down_revision == "0333_middesk_verify"
    assert migrations.get_revision("0333_middesk_verify").down_revision == "0332_middesk_source_snapshots"
    assert migrations.get_revision("0332_middesk_source_snapshots").down_revision == "0331_staff_cockpit_drafts"
    assert migrations.get_revision("0331_staff_cockpit_drafts").down_revision == "0330_partner_comment_authors"
    assert (
        migrations.get_revision("0330_partner_comment_authors").down_revision
        == "0329_middesk_prefill_cache_ttl"
    )
    assert (
        migrations.get_revision("0329_middesk_prefill_cache_ttl").down_revision
        == "0328_middesk_prefill_cache"
    )
    assert (
        migrations.get_revision("0328_middesk_prefill_cache").down_revision
        == "0327_partner_file_comments"
    )
    assert migrations.get_revision("0327_partner_file_comments").down_revision == "0326_cpa_owner_agreements"
    assert migrations.get_revision("0326_cpa_owner_agreements").down_revision == "0325_ultraflex_applicant_role"
    assert migrations.get_revision("0325_ultraflex_applicant_role").down_revision == "0324_ultraflex_owner_consent"
    assert migrations.get_revision("0324_ultraflex_owner_consent").down_revision == "0323_ultraflex_drafts"
    assert migrations.get_revision("0323_ultraflex_drafts").down_revision == "0322_ultraflex_catalog_name"
    assert migrations.get_revision("0303_communication_dispatch").down_revision == "0302_loan_economics"
    assert migrations.get_revision("0304_collection_delivery").down_revision == "0303_communication_dispatch"
    assert migrations.get_revision("0305_investor_loan_access").down_revision == "0304_collection_delivery"
    assert migrations.get_revision("0306_funding_opportunities").down_revision == "0305_investor_loan_access"
    assert migrations.get_revision("0307_coverage_plan_packages").down_revision == "0306_funding_opportunities"
    assert migrations.get_revision("0308_partner_workspace").down_revision == "0307_coverage_plan_packages"
    assert migrations.get_revision("0309_partner_client_authority").down_revision == "0308_partner_workspace"
    assert migrations.get_revision("0310_partner_file_compensation").down_revision == "0309_partner_client_authority"
    assert migrations.get_revision("0311_tax_partner_applications").down_revision == "0310_partner_file_compensation"
    assert migrations.get_revision("0312_tax_partner_network").down_revision == "0311_tax_partner_applications"
    assert migrations.get_revision("0313_blueprint_program_analysis").down_revision == "0312_tax_partner_network"
    assert migrations.get_revision("0314_blueprint_reports").down_revision == "0313_blueprint_program_analysis"
    assert migrations.get_revision("0315_middesk_sandbox").down_revision == "0314_blueprint_reports"
    assert LoanFeePolicy.__tablename__ == "loan_fee_policies"
    assert ServicingClientCredit.__tablename__ == "servicing_client_credits"
