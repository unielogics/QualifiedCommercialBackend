"""Saved Coverage Plan math, provenance and client-safe disclosure boundaries."""

import json
from copy import deepcopy

import pytest

from app.services.coverage_plan_snapshot import _sum, build_snapshot
from app.services.financial_cockpit import build_cockpit
from app.tests.test_financial_metric_review import pnl, tax


def sample_cockpit(*, negative=False, partial=False, phases=True):
    rows = [
        {"id": "advance", "lender": "Harbor Funding", "balance": 90000, "payoff_amount": 91500,
         "monthly_payment": 9000, "balance_as_of": "2026-11-30"},
        {"id": "equipment", "lender": "Equipment Finance", "balance": 120000, "monthly_payment": 3500,
         "balance_as_of": "2026-11-30"},
        {"id": "card", "lender": "Business Card", "balance": 15000, "monthly_payment": 800,
         "count_in_dscr": False, "balance_as_of": "2026-11-30"},
        {"id": "line", "lender": "Operating Line", "balance": 35000, "payoff_amount": 35200,
         "monthly_payment": 1200, "balance_as_of": "2026-11-30"},
    ]
    if partial:
        rows[1]["balance"] = None
        rows[0]["payoff_amount"] = None
    plan = {"retire": ["row:advance", "row:line"], "new_loan_amount": 150000,
            "new_loan_rate_pct": 12, "new_loan_term_months": 36, "new_loan_structure": "amortizing",
            "new_loan_interest_only_months": 3 if phases else 0,
            "new_loan_repayment_config": {"amortization_months": 60, "after_balloon": "recast",
                "balloons": [{"id": "scheduled", "month": 18, "type": "amount", "value": 30000}]} if phases else None,
            "updated_at": "2026-12-03T16:00:00+00:00", "note": "PRIVATE PLAN NOTE",
            "overrides": {"income_note": "PRIVATE INCOME NOTE", "debt_service_note": "PRIVATE DEBT NOTE"},
            "terms_ref": {"kind": "application_term_sheet", "id": "terms-1", "version": 3}}
    sources = [pnl(net_income=-40000 if negative else 110000)]
    return build_cockpit(sources, [], business_entity="Example LLC", accepted_schedule={
        "body": {"currency": "USD", "debts": rows}, "version_id": "accepted-debt-v4"}, plan=plan)


def snapshot(value=None, **kwargs):
    return build_snapshot(value or sample_cockpit(), business_name="Example Fabrication LLC",
                          generated_at="2026-12-03T18:00:00+00:00", profile_id="profile-1", **kwargs)


def codes(value):
    return {row["code"] for row in value["warnings"]}


def test_all_monthly_responsibilities_and_balance_bridge_are_separate_from_dscr():
    cockpit = sample_cockpit(phases=False)
    before = deepcopy(cockpit)
    value = snapshot(cockpit)
    monthly = value["monthly"]
    assert monthly["before"] == 14500 and monthly["removed"] == 10200 and monthly["retained"] == 4300
    assert monthly["after"] == round(4300 + monthly["new_loan"] + monthly["other"], 2)
    assert monthly["relief"] == round(14500 - monthly["after"], 2)
    assert monthly["annualized_run_rate_relief"] == round(monthly["relief"] * 12, 2)
    assert value["coverage"]["before"]["debt_service_annual"] == 13700 * 12
    assert value["balances"] == {"before": 260000, "retired": 125000, "payoffs": 126700,
        "retained": 135000, "new_principal": 150000, "after": 285000,
        "currency": "USD", "complete": True, "basis": value["balances"]["basis"]}
    assert value["coverage"]["source_earnings_annual"] == value["coverage"]["projected_earnings_annual"]
    assert value["coverage"]["months_covered"] == 6
    assert value["coverage"]["annualization_factor"] == 2
    assert "PRIVATE" not in json.dumps(value)
    assert cockpit == before


def test_negative_earnings_keep_signed_ratios_and_shortfall_relief():
    value = snapshot(sample_cockpit(negative=True, phases=False))
    coverage = value["coverage"]
    assert coverage["source_earnings_annual"] < 0 and coverage["ebitda_annual"] < 0
    assert coverage["before"]["dscr"] < 0 and coverage["after"]["dscr"] < 0
    assert coverage["comparison"]["ratio_delta_direction_meaningful"] is False
    assert coverage["comparison"]["shortfall_reduction_annual"] > 0
    assert "coverage_interpretation" in codes(value)


def test_missing_retained_balance_does_not_manufacture_after_balance_or_payoff_confirmation():
    value = snapshot(sample_cockpit(partial=True))
    assert value["balances"]["before"] is None and value["balances"]["after"] is None
    assert value["balances"]["payoffs"] is None
    assert value["monthly"]["before"] == 14500
    assert "payoffs_unconfirmed" in codes(value) and value["status"] != "complete"


def test_unknown_payment_or_unresolved_retirement_cannot_claim_relief():
    value = sample_cockpit()
    value["debt"]["rows"][1]["monthly_payment"] = None
    result = snapshot(value)
    assert result["monthly"]["after"] is None and result["monthly"]["relief"] is None
    value = sample_cockpit()
    value["plan"]["record"]["retire"].append("row:obsolete")
    result = snapshot(value)
    assert result["monthly"]["after"] is None and result["balances"]["after"] is None
    assert result["obligations"]["unresolved"] == ["row:obsolete"]


@pytest.mark.parametrize("gate", ["unknown_currency", "foreign_currency", "duplicate_ids", "identity"])
def test_source_integrity_and_financing_currency_prevent_false_post_plan_totals(gate):
    value = sample_cockpit()
    if gate == "unknown_currency":
        value["debt"]["service"].update(currency=None, currency_basis="unconfirmed_accepted_schedule")
    elif gate == "foreign_currency":
        value["debt"]["service"]["currency"] = "CAD"
    elif gate == "duplicate_ids":
        value["debt"]["rows"].append({**value["debt"]["rows"][0], "balance": 1})
    else:
        value["debt"]["service"]["identity_association_conflict"] = True
    result = snapshot(value)
    assert result["monthly"]["after"] is None and result["monthly"]["relief"] is None
    assert result["balances"]["after"] is None and result["coverage"]["after"]["dscr"] is None
    assert result["obligations"]["retired"]


def test_mixed_currency_evidence_rows_keep_their_actual_denominations():
    value = sample_cockpit()
    value["debt"]["service"].update(currency=None, currency_basis="conflicting_accepted_schedule")
    value["debt"]["document"]["debts"][0]["currency"] = "EUR"
    value["debt"]["document"]["debts"][1]["currency"] = "USD"
    result = snapshot(value)
    assert result["obligations"]["retired"][0]["currency"] == "EUR"
    assert result["obligations"]["retained"][0]["currency"] == "USD"
    assert result["coverage"]["before"]["debt_service_annual"] is None


def test_missing_replacement_does_not_treat_payoff_as_free_debt_removal():
    value = sample_cockpit()
    value["plan"]["evaluation"]["loan_terms"] = None
    value["plan"]["evaluation"]["new_regular_payment_monthly"] = None
    value["plan"]["evaluation"]["actual_regular_payment_monthly"] = None
    value["plan"]["record"]["new_loan_amount"] = None
    result = snapshot(value)
    assert result["monthly"]["after"] is None and "replacement_missing" in codes(result)


@pytest.mark.parametrize("placeholder", ["zero_principal", "zero_terms", "dangling_sheet", "derived_offer", "zero_sheet", "unpriced_sheet", "invalid_manual"])
def test_zero_or_dangling_replacement_never_creates_free_payoff(placeholder):
    value = sample_cockpit()
    record, evaluation = value["plan"]["record"], value["plan"]["evaluation"]
    record.update(new_loan_amount=0, new_payment_monthly=None, new_payment_source=None)
    evaluation.update(loan_terms=None, new_regular_payment_monthly=0, actual_regular_payment_monthly=0)
    value["dscr"]["proposed"] = None
    if placeholder == "zero_terms":
        evaluation["loan_terms"] = {"amount": 0}
    elif placeholder in {"dangling_sheet", "derived_offer", "zero_sheet", "unpriced_sheet"}:
        record.update(new_payment_source="term_sheet", new_payment_monthly=0)
        if placeholder == "derived_offer":
            value["proposed_terms"] = {"amount": 50000, "monthly_payment": 0}
        elif placeholder == "zero_sheet":
            value["dscr"]["proposed"] = {"amount": 0, "monthly_payment": 0}
        elif placeholder == "unpriced_sheet":
            value["dscr"]["proposed"] = {"amount": 50000, "monthly_payment": None}
    elif placeholder == "invalid_manual":
        record.update(new_loan_amount=float("inf"), new_payment_monthly=float("nan"), new_payment_source="manual")
    result = snapshot(value)
    assert "replacement_missing" in codes(result)
    assert result["monthly"]["after"] is None and result["monthly"]["relief"] is None
    assert result["balances"]["after"] is None
    assert result["coverage"]["after"]["dscr"] is None
    assert all(row["total_monthly_responsibility"] is None for row in result["loan"]["phases"])
    assert result["monthly"]["removed"] == 10200


@pytest.mark.parametrize("source", ["evaluated_principal", "saved_principal", "manual_zero", "recorded_sheet"])
def test_valid_replacement_allows_explicit_zero_payment_without_inventing_principal(source):
    value = sample_cockpit()
    record, evaluation = value["plan"]["record"], value["plan"]["evaluation"]
    record.update(new_loan_amount=None, new_payment_monthly=None, new_payment_source=None)
    evaluation.update(loan_terms=None, new_regular_payment_monthly=0, actual_regular_payment_monthly=0)
    value["dscr"]["proposed"] = None
    if source == "evaluated_principal":
        evaluation["loan_terms"] = {"amount": 50000}
    elif source == "saved_principal":
        record["new_loan_amount"] = 50000
    elif source == "manual_zero":
        record.update(new_loan_amount=0, new_payment_monthly=0, new_payment_source="manual")
    else:
        record.update(new_payment_monthly=0, new_payment_source="term_sheet")
        value["dscr"]["proposed"] = {"amount": 50000, "monthly_payment": 0}
    result = snapshot(value)
    assert "replacement_missing" not in codes(result)
    assert result["monthly"]["after"] == 4300
    assert result["monthly"]["new_loan"] == 0
    assert result["monthly"]["relief"] == 10200
    if source == "manual_zero":
        assert result["balances"]["new_principal"] is None
        assert result["balances"]["after"] is None
    else:
        assert result["balances"]["new_principal"] == 50000
        assert result["balances"]["after"] == 185000


@pytest.mark.parametrize("replacement", ["zero_placeholder", "manual_zero", "positive_principal"])
def test_real_saved_cockpit_preserves_zero_payment_but_requires_replacement_provenance(replacement):
    plan = {"retire": ["row:old"], "new_loan_amount": 50000 if replacement == "positive_principal" else 0,
        "new_loan_rate_pct": 0, "new_loan_term_months": 24, "new_loan_structure": "interest_only",
        "new_payment_monthly": 0 if replacement == "manual_zero" else None,
        "new_payment_source": "manual" if replacement == "manual_zero" else None,
        "updated_at": "2026-12-03T16:00:00Z"}
    value = build_cockpit([pnl()], [], business_entity="Example LLC", plan=plan,
        accepted_schedule={"body": {"currency": "USD", "debts": [
            {"id": "old", "lender": "Existing loan", "balance": 10000, "monthly_payment": 1000}]}})
    result = snapshot(value)
    assert result["monthly"]["before"] == result["monthly"]["removed"] == 1000
    if replacement == "zero_placeholder":
        assert "replacement_missing" in codes(result)
        assert result["monthly"]["after"] is None and result["balances"]["after"] is None
        assert result["coverage"]["after"]["debt_service_annual"] is None
    else:
        assert "replacement_missing" not in codes(result)
        assert result["monthly"]["after"] == 0 and result["monthly"]["relief"] == 1000
        assert result["balances"]["after"] == (50000 if replacement == "positive_principal" else None)


def test_phase_payments_and_balloon_cash_do_not_hide_inside_monthly_relief():
    value = snapshot()
    phases = value["loan"]["phases"]
    assert phases[0]["phase"] == "interest_only" and len(phases) >= 2
    assert phases[0]["monthly_equivalent"] < value["monthly"]["new_loan"]
    assert phases[0]["total_monthly_responsibility"] < value["monthly"]["after"]
    assert value["loan"]["balloons"] and value["loan"]["maturity_balloon"] > 0
    assert {"balloon_cash", "payment_phases"} <= codes(value)


def test_tax_estimates_are_never_relabelled_as_annual_ebitda():
    value = sample_cockpit()
    body = {"currency": "USD", "debts": [{"id": "old", "lender": "Lender", "balance": 10000, "monthly_payment": 1000}]}
    value = build_cockpit([tax(tax_form="1120-S", currency="USD", accounting_method="cash")], [],
        business_entity="Example LLC", accepted_schedule={"body": body}, plan=value["plan"]["record"])
    result = snapshot(value)
    assert result["coverage"]["ebitda_annual"] is None
    assert result["coverage"]["earnings_label"] == "Tax-derived earnings estimate"


def test_stale_sources_and_manual_income_assumptions_are_disclosed():
    value = sample_cockpit()
    value["ebitda"]["source_selection"]["stale"] = True
    result = snapshot(value)
    assert result["coverage"]["source_earnings_annual"] is None and result["coverage"]["after"]["dscr"] is None
    assert result["status"] == "needs_review" and "source_stale" in codes(result)
    value = sample_cockpit()
    value["plan"]["record"]["overrides"]["income_annual"] = 999999
    result = snapshot(value)
    assert "income_override" in codes(result)
    assert result["coverage"]["ebitda_annual"] != 999999
    assert "PRIVATE" not in json.dumps(result)


def test_staff_income_scenario_currency_does_not_relabel_historical_foreign_earnings():
    value = sample_cockpit()
    value["ebitda"]["headline"]["currency"] = "EUR"
    value["plan"]["record"]["overrides"]["income_annual"] = 250000
    value["plan"]["evaluation"]["income_after_annual"] = 250000
    result = snapshot(value)
    assert result["coverage"]["currency"] == "EUR"
    assert result["coverage"]["after_currency"] == "USD"
    assert result["coverage"]["before"]["dscr"] is None
    assert result["coverage"]["after"]["dscr"] > 0
    assert {"income_override", "currency_comparison"} <= codes(result)


def test_source_digest_binds_saved_versions_and_ignores_generation_clock():
    value = sample_cockpit()
    before = snapshot(value)
    later = build_snapshot(value, business_name="Example Fabrication LLC", generated_at="2027-01-01T00:00:00Z", profile_id="profile-1")
    assert before["signature"] == later["signature"]
    assert {k: v for k, v in before.items() if k != "generated_at"} == {k: v for k, v in later.items() if k != "generated_at"}
    for change in ("debt_version", "terms_version", "source_hash", "saved_at"):
        changed = deepcopy(value)
        if change == "debt_version":
            changed["debt"]["service"]["version_id"] = "debt-v5"
        elif change == "terms_version":
            changed["plan"]["record"]["terms_ref"]["version"] = 4
        elif change == "source_hash":
            changed["ebitda"]["headline"]["source_refs"][0]["content_hash"] = "new-source-hash"
        else:
            changed["plan"]["record"]["updated_at"] = "2026-12-04T16:00:00Z"
        assert snapshot(changed)["signature"] != before["signature"]
    value["generated_pdf_file_id"] = "unrelated-output"
    assert snapshot(value)["signature"] == before["signature"]


def test_nonfinite_sums_and_known_zero_are_preserved_conservatively():
    assert _sum([1e308, 1e308]) is None
    assert _sum([None, 0]) is None
    assert _sum([0, 0]) == 0
    value = sample_cockpit()
    value["plan"]["record"]["retire"] = []
    value["plan"]["evaluation"].update(new_regular_payment_monthly=0, actual_regular_payment_monthly=0)
    result = snapshot(value)
    assert result["monthly"]["removed"] == 0 and result["monthly"]["new_loan"] == 0
    json.dumps(result, allow_nan=False)


def test_confirmed_no_debt_zero_combines_with_new_usd_financing_without_inventing_current_dscr():
    plan = {"new_loan_amount": 50000, "new_loan_rate_pct": 12, "new_loan_term_months": 24,
            "updated_at": "2026-12-03T16:00:00Z"}
    value = build_cockpit([pnl()], [], business_entity="Example LLC",
        schedule_state={"voided": {"reason": "No outstanding business debt"}}, plan=plan)
    assert value["debt"]["service"].get("currency") is None
    result = snapshot(value)
    assert result["monthly"]["before"] == 0 and result["monthly"]["after"] > 0
    assert result["monthly"]["relief"] < 0 and result["monthly"]["currency"] == "USD"
    assert result["coverage"]["before"]["dscr"] is None
    assert result["coverage"]["after"]["dscr"] > 0
    assert result["balances"]["after"] == 50000
