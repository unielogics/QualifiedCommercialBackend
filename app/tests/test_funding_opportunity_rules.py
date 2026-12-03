"""Financial-review signals retain source, signed-earnings and scenario limits."""

import json
from copy import deepcopy

import pytest

from app.services.funding_opportunity_rules import RULES_VERSION, evaluate


def cockpit(earnings=60000, monthly=4000, *, currency="USD", kind="computed_ebitda"):
    ref = {"file_id": "pnl", "analysis_id": "analysis-1", "accepted": True,
           "entity": "Example LLC", "period_start": "2026-01-01", "period_end": "2026-12-31",
           "currency": currency, "basis": "accrual"}
    source = {"key": "profit_and_loss", "kind": kind, "label": "Source EBITDA", "value": earnings,
              "annualized_value": earnings, "period": "2026", "months_covered": 12,
              "complete": True, "provisional": False, "entity_comparable": True,
              "currency": currency, "basis": "accrual", "source_refs": [ref]}
    key = "tax_return" if kind == "tax_estimate" else "profit_and_loss"
    primary = {"key": key, "value": round(earnings / (monthly * 12), 2) if monthly else None,
               "numerator": earnings, "annual_debt_service": monthly * 12,
               "currency_comparable": currency == "USD", "source_refs": [ref], "period": "2026"}
    return {"ebitda": {"headline": source, "candidates": [source],
                       "source_selection": {"selected_file_id": "pnl", "stale": False}},
            "debt": {"service": {"annual": monthly * 12, "monthly": monthly, "currency": "USD",
                                  "source": "accepted_debt_schedule", "schedule_authoritative": True,
                                  "version_id": "schedule-1", "currency_basis": "explicit_accepted_schedule"}},
            "dscr": {"headline": primary if monthly else None, "candidates": [primary],
                     "annual_debt_service": monthly * 12, "thresholds": {"healthy": 1.25}},
            "metric_review": {"source_stamp": "current", "revision": 0, "calculations": [], "inputs": []}}


def program(**patch):
    return {"program_key": "term_loan", "program_name": "Term loan", "playbook_version": 3,
            "criteria_status": "published", "scope_status": "matched", "rule_state": "pass",
            "eligible": True, "requires_review": False, "evidence_gaps": [], **patch}


def codes(result):
    return {row["code"] for row in result["reasons"]}


def test_green_is_a_supported_review_not_funding_or_an_improvement_without_history():
    value = evaluate(cockpit(), [program()])
    assert RULES_VERSION
    assert value["state"] == "opportunity" and value["label"] == "Review funding"
    assert value["metrics"]["dscr"] == 1.25 and value["metrics"]["ebitda_annual"] == 60000
    assert value["supported_programs"] == [{"key": "term_loan", "name": "Term loan", "policy_version": 3}]
    assert not value["material_positive"] and value["changes"] == []
    assert "not an approval" in value["reason"]


@pytest.mark.parametrize("patch", [{"criteria_status": "not_published"}, {"scope_status": "outside_scope"},
    {"rule_state": "unknown"}, {"eligible": False}, {"requires_review": True},
    {"evidence_gaps": ["current_p_and_l"]}, {"verified_gaps": [{"status": "pending"}]}])
def test_unsupported_or_unreviewed_programs_cannot_be_green(patch):
    result = evaluate(cockpit(), [program(**patch)])
    assert result["state"] != "opportunity" and result["supported_programs"] == []


def test_absent_package_metadata_does_not_invent_a_closing_document_gate():
    result = evaluate(cockpit(), [program(verified_gaps=[{"status": "waived"}, {"status": "not_applicable"}])])
    assert result["state"] == "opportunity"


def test_a_matching_program_requiring_manual_review_is_a_yellow_potential_fit():
    result = evaluate(cockpit(), [program(eligible=False, requires_review=True,
                                         recommendation_status="custom_review")])
    assert result["state"] == "needs_review" and result["requires_review"]
    assert result["supported_programs"] == [] and "program_review" in codes(result)


@pytest.mark.parametrize("gate", ["unaccepted", "provisional", "entity", "reconciliation", "debt", "currency", "unknown_currency", "stale"])
def test_current_source_and_debt_gates_fail_closed(gate):
    value = cockpit()
    source = value["ebitda"]["headline"]
    if gate == "unaccepted":
        source["source_refs"][0]["accepted"] = False
    elif gate == "provisional":
        source["provisional"] = True
    elif gate == "entity":
        source["entity_mismatch"] = True
    elif gate == "reconciliation":
        source.update(reported_value=60000, computed_value=50000)
    elif gate == "debt":
        value["debt"]["service"]["schedule_authoritative"] = False
    elif gate == "currency":
        source["currency"] = "EUR"
    elif gate == "unknown_currency":
        value["debt"]["service"].update(currency=None, currency_basis="unconfirmed_accepted_schedule")
    else:
        value["ebitda"]["source_selection"]["stale"] = True
    result = evaluate(value, [program()])
    assert result["state"] == "needs_review" and not result["material_positive"]
    assert result["metrics"]["annual_shortfall"] is None


def test_signed_negative_ratio_uses_payment_relief_and_shortfall_not_ratio_direction():
    before = evaluate(cockpit(-60000, 25000), [])
    result = evaluate(cockpit(-60000, 10000), [], before)
    assert before["metrics"]["dscr"] == -.2 and result["metrics"]["dscr"] == -.5
    assert result["state"] == "improving" and result["material_positive"]
    assert result["metrics"]["annual_shortfall"] == 180000
    assert {"payment_relief", "shortfall_reduced", "nonpositive_earnings"} <= codes(result)
    assert "coverage_improved" not in codes(result)
    worse = evaluate(cockpit(-60000, 25000), [], result)
    assert worse["metrics"]["dscr"] > result["metrics"]["dscr"]
    assert not worse["material_positive"] and worse["state"] != "opportunity"


def test_zero_earnings_and_full_retirement_never_become_infinite_or_healthy():
    before = evaluate(cockpit(0, 1000), [])
    result = evaluate(cockpit(0, 0), [program()], before)
    assert result["metrics"]["earnings_annual"] == 0 and result["metrics"]["dscr"] is None
    assert result["metrics"]["annual_shortfall"] == 0 and result["state"] == "improving"
    assert "no_debt_service" in codes(result)
    loss = evaluate(cockpit(-12000, 0), [program()])
    assert loss["metrics"]["annual_shortfall"] == 12000 and loss["state"] != "opportunity"


@pytest.mark.parametrize("change", ["period", "basis", "currency", "entity"])
def test_source_scope_changes_are_baseline_updates_not_business_improvements(change):
    before = evaluate(cockpit(10000), [])
    updated = cockpit(50000, 2000)
    source = updated["ebitda"]["headline"]
    if change == "period":
        source["period"] = "2027"
        source["source_refs"][0]["period_end"] = "2027-12-31"
    elif change == "currency":
        source["currency"] = "EUR"
    elif change == "entity":
        source["source_refs"][0]["entity"] = "Another LLC"
    else:
        source["basis"] = "cash"
        source["source_refs"][0]["basis"] = "cash"
    result = evaluate(updated, [], before)
    assert "baseline_updated" in codes(result) and not result["material_positive"]
    assert all(not row["comparable"] for row in result["changes"])


def test_source_replacement_with_the_same_reporting_scope_can_be_compared():
    before = evaluate(cockpit(10000), [])
    updated = cockpit(15000)
    updated["ebitda"]["headline"]["source_refs"][0]["analysis_id"] = "analysis-2"
    result = evaluate(updated, [], before)
    assert "earnings_improved" in codes(result) and result["material_positive"]


@pytest.mark.parametrize("before_earnings,before_monthly,after_earnings,after_monthly,benefit", [
    (60000, 4000, 70000, 5500, "earnings_improved"),
    (100000, 4000, 60000, 3500, "payment_relief"),
])
def test_a_single_improvement_cannot_hide_materially_worse_combined_coverage(
    before_earnings, before_monthly, after_earnings, after_monthly, benefit,
):
    before = evaluate(cockpit(before_earnings, before_monthly), [])
    result = evaluate(cockpit(after_earnings, after_monthly), [program()], before)
    assert result["state"] == "needs_review" and not result["material_positive"]
    assert {benefit, "mixed_changes"} <= codes(result)
    assert result["changes"] and all(row["comparable"] for row in result["changes"])


def test_partial_or_forecast_earnings_and_saved_scenarios_never_supply_current_green():
    value = cockpit(12000)
    value["plan"] = {"evaluation": {"headline_after": 99, "ebitda": {"annual_after": 999999}}}
    value["operating_plan"] = {"available": True, "version_id": "plan-1",
                               "evaluation": {"context_stamp": "reviewed", "projection": {"approved": {"earnings": 999999}}}}
    value["ebitda"]["revenue_trend"] = {"forecast": {"projected_ebitda": 999999}}
    result = evaluate(value, [program()])
    assert result["metrics"]["earnings_annual"] == 12000 and result["metrics"]["dscr"] == .25
    assert result["state"] != "opportunity"
    value["ebitda"]["headline"]["months_covered"] = 3
    assert evaluate(value, [program()])["state"] == "needs_review"


def test_tax_source_keeps_its_earnings_label_and_provisional_review_gate():
    value = cockpit(kind="tax_estimate")
    result = evaluate(value, [program(requires_review=True)])
    assert result["state"] == "needs_review"
    assert result["metrics"]["earnings_annual"] == 60000
    assert result["metrics"]["ebitda_annual"] is None
    assert result["metrics"]["earnings_label"] == "Tax-derived earnings estimate"
    assert evaluate(value, [program()])["state"] == "opportunity"
    value["dscr"]["headline"]["provisional"] = True
    assert evaluate(value, [program()])["state"] == "needs_review"
    value["metric_review"]["calculations"] = [{"key": "dscr.tax_return", "selected": True,
        "recipe": {"source_stamp": "current", "current_event": {"source_stamp": "current"}}}]
    assert evaluate(value, [program()])["state"] == "opportunity"
    value["metric_review"]["calculations"][0]["recipe"]["stale"] = True
    assert evaluate(value, [program()])["state"] == "needs_review"


def test_bank_cash_proxy_never_becomes_ebitda_or_supported_green():
    value = cockpit()
    value["ebitda"] = {}
    value["dscr"]["headline"].update(key="bank_cash_flow", numerator_currency="USD")
    result = evaluate(value, [program()])
    assert result["state"] == "needs_review"
    assert result["metrics"]["earnings_kind"] == "bank_cash_flow"
    assert result["metrics"]["ebitda_annual"] is None


def test_separately_reviewed_numerator_or_inconsistent_debt_cannot_create_improvement():
    before = evaluate(cockpit(10000), [])
    value = cockpit(10000)
    value["dscr"]["headline"].update(value=5, numerator=240000, staff_adjusted=True)
    result = evaluate(value, [program()], before)
    assert result["state"] == "needs_review" and not result["material_positive"]
    assert result["metrics"]["dscr"] is None and "coverage_review" in codes(result)
    value = cockpit()
    value["dscr"]["annual_debt_service"] = 1
    result = evaluate(value, [program()])
    assert result["state"] == "needs_review" and "debt_review" in codes(result)


@pytest.mark.parametrize("change", ["currency", "source", "kind"])
def test_primary_coverage_must_match_the_selected_source_and_confirmed_currency(change):
    value = cockpit()
    primary = value["dscr"]["headline"]
    if change == "currency":
        primary["currency_comparable"] = False
    elif change == "source":
        primary["source_refs"] = [{"file_id": "older-year"}]
    else:
        primary["key"] = "tax_return"
    result = evaluate(value, [program()])
    assert result["state"] == "needs_review" and result["metrics"]["dscr"] is None
    assert "coverage_review" in codes(result)


def test_a_saved_plan_change_alone_does_not_create_a_material_financial_change():
    value = cockpit(10000)
    before = evaluate(value, [])
    value["operating_plan"] = {"available": True, "version_id": "plan-v2", "evaluation": {
        "context_stamp": "reviewed-plan", "projection": {"approved": {"earnings": 999999}}}}
    value["plan"] = {"evaluation": {"headline_after": 99}}
    result = evaluate(value, [], before)
    assert not result["material_positive"] and result["changes"] == []
    assert result["signature"] != before["signature"]


def test_noncash_client_credits_and_elapsed_paydowns_do_not_create_verified_improvement():
    value = cockpit()
    before = evaluate(value, [])
    value["payments"] = {"client_credit_cents": 99999999, "cash_received_cents": 0}
    value["debt"]["outlook"] = {"on": "2026-12-02", "status": "ready", "paid_since": 20000,
                                  "estimated_total": 10000, "monthly_freed": 1000}
    result = evaluate(value, [], before)
    assert result["state"] == "needs_review" and not result["material_positive"]
    assert result["changes"] == [] and "estimated_paydown" in codes(result)
    assert "estimate" in next(row["message"] for row in result["reasons"] if row["code"] == "estimated_paydown")


def test_no_clock_candidate_order_or_input_mutation_and_policy_change_invalidation():
    value, candidates = cockpit(), [program(), program(program_key="another", program_name="Another")]
    original = deepcopy((value, candidates))
    first = evaluate(value, candidates)
    value["as_of"] = "2099-01-01"
    assert evaluate(value, list(reversed(candidates)))["signature"] == first["signature"]
    value.pop("as_of")
    assert (value, candidates) == original
    candidates[0]["playbook_version"] = 4
    assert evaluate(value, candidates)["signature"] != first["signature"]
    json.dumps(first, allow_nan=False)


def test_noise_missing_history_and_threshold_overrides():
    before = evaluate(cockpit(60000), [])
    result = evaluate(cockpit(60010, 3999), [], before)
    assert not result["material_positive"] and result["state"] == "watch"
    assert not evaluate(cockpit(90000), [], {"metrics": before["metrics"]})["material_positive"]
    value = cockpit()
    value["dscr"]["thresholds"]["healthy"] = 1.5
    assert evaluate(value, [program()])["state"] != "opportunity"
    value["dscr"]["thresholds"]["healthy"] = float("nan")
    assert evaluate(value, [program()])["state"] == "needs_review"


def test_missing_or_invalid_operands_stay_unknown():
    result = evaluate({}, [])
    assert result["state"] == "unavailable" and result["metrics"]["earnings_annual"] is None
    for invalid in (None, True, float("nan"), float("inf"), -100):
        value = cockpit()
        value["debt"]["service"]["annual"] = invalid
        result = evaluate(value, [program()])
        assert result["state"] == "needs_review" and result["metrics"]["annual_shortfall"] is None
        json.dumps(result, allow_nan=False)


def test_real_cockpit_contract_uses_published_source_without_promoting_plan():
    from app.services.financial_cockpit import build_cockpit
    from app.tests.test_financial_metric_review import pnl

    value = build_cockpit([pnl()], [], business_entity="Example LLC", accepted_schedule={
        "body": {"currency": "USD", "debts": [{"id": "debt", "lender": "Lender", "monthly_payment": 1000}]},
        "version_id": "published-1"})
    result = evaluate(value, [program()])
    assert result["metrics"]["earnings_annual"] == 52000 and result["state"] == "opportunity"


def test_saved_debt_totals_include_all_responsibilities_without_changing_dscr():
    value = cockpit()
    value["debt"]["rows"] = [
        {"id": "included", "lender": "Lender", "balance": 100000, "monthly_payment": 4000,
         "count_in_dscr": True, "today": {"balance": 0}, "payoff_amount": 90000},
        {"id": "excluded", "lender": "Card", "balance": 12000, "monthly_payment": 500, "count_in_dscr": False},
    ]
    value["debt"]["document"] = {"total_outstanding_balance": 99999999}
    value["debt"]["documented"] = [{"balance": 99999999, "monthly_payment": 10000}]
    value["debt"]["obligations"] = [{"balance": 99999999, "monthly": 99999999}]
    metrics = evaluate(value, [program()])["metrics"]
    assert RULES_VERSION == 2
    assert metrics["monthly_responsibility"] == 4500 and metrics["total_debt_balance"] == 112000
    assert metrics["monthly_debt_service"] == 4000 and metrics["dscr"] == 1.25
    assert metrics["debt_totals_currency"] == "USD"
    assert metrics["monthly_responsibility_complete"] and metrics["total_debt_balance_complete"]
    assert metrics["debt_totals_basis"] == "accepted_debt_schedule"
    assert metrics["debt_totals_source_version_id"] == "schedule-1"


@pytest.mark.parametrize("field,invalid", [("balance", None), ("balance", -1), ("balance", True),
    ("balance", float("nan")), ("monthly_payment", None), ("monthly_payment", -1),
    ("monthly_payment", float("inf"))])
def test_incomplete_totals_stay_unknown_independently(field, invalid):
    value = cockpit()
    value["debt"]["rows"] = [{"id": "first", "balance": 20000, "monthly_payment": 1000},
                               {"id": "second", "balance": 30000, "monthly_payment": 2000, field: invalid}]
    metrics = evaluate(value, [])["metrics"]
    missing = "total_debt_balance" if field == "balance" else "monthly_responsibility"
    known = "monthly_responsibility" if field == "balance" else "total_debt_balance"
    assert metrics[missing] is None and metrics[f"{missing}_complete"] is False
    assert metrics[known] == (3000 if known == "monthly_responsibility" else 50000)
    assert metrics[f"{known}_complete"] is True
    assert "incomplete subtotal" in metrics["debt_totals_reason"]


def test_saved_totals_exclude_dismissed_aliases_and_repeated_ids_but_keep_same_lender_loans():
    value = cockpit()
    first = {"id": "one", "lender": "Same Lender", "balance": 10000, "monthly_payment": 1000}
    value["debt"]["rows"] = [first, deepcopy(first),
        {"id": "two", "lender": "Same Lender", "balance": 20000, "monthly_payment": 2000},
        {"id": "alias", "duplicate_of_id": "one", "balance": 10000, "monthly_payment": 1000},
        {"id": "closed", "status": "dismissed", "balance": 99999, "monthly_payment": 9999}]
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] == 30000 and metrics["monthly_responsibility"] == 3000
    value["debt"]["rows"][1]["balance"] = 5000
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] is None and metrics["monthly_responsibility"] is None
    assert "duplicate obligation IDs" in metrics["debt_totals_reason"]


@pytest.mark.parametrize("gate", ["unknown_currency", "conflicting_currency", "identity", "legacy", "empty"])
def test_unconfirmed_or_noncanonical_schedule_does_not_invent_saved_totals(gate):
    value = cockpit()
    value["debt"]["rows"] = [{"id": "one", "balance": 10000, "monthly_payment": 1000}]
    service = value["debt"]["service"]
    if gate == "unknown_currency":
        service.update(currency=None, currency_basis="unconfirmed_accepted_schedule")
    elif gate == "conflicting_currency":
        value["debt"]["rows"][0]["currency"] = "EUR"
    elif gate == "identity":
        service["identity_association_conflict"] = True
    elif gate == "legacy":
        service.update(schedule_authoritative=False, source="debt_schedule_rows", observed_additions_suppressed=True)
    else:
        value["debt"]["rows"] = []
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] is None and metrics["monthly_responsibility"] is None
    assert not metrics["monthly_responsibility_complete"] and not metrics["total_debt_balance_complete"]


def test_explicit_no_debt_and_genuine_zero_rows_are_known_zeros_not_unknowns():
    value = cockpit(0, 0)
    value["debt"]["rows"] = []
    value["debt"]["service"]["declared_none"] = True
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] == metrics["monthly_responsibility"] == 0
    assert metrics["total_debt_balance_complete"] and metrics["monthly_responsibility_complete"]
    assert metrics["debt_totals_basis"] == "declared_none"
    value["debt"]["service"].update(schedule_authoritative=False, source="declared_none", currency=None)
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] == metrics["monthly_responsibility"] == 0
    value["debt"]["service"]["declaration_conflict"] = True
    assert evaluate(value, [])["metrics"]["total_debt_balance"] is None
    value = cockpit(0, 0)
    value["debt"]["rows"] = [{"id": "zero", "balance": 0, "monthly_payment": 0}]
    metrics = evaluate(value, [])["metrics"]
    assert metrics["total_debt_balance"] == metrics["monthly_responsibility"] == 0


def test_totals_currency_is_the_saved_debt_currency_not_the_earnings_currency():
    value = cockpit()
    value["debt"]["rows"] = [{"id": "euro", "balance": 10000, "monthly_payment": 1000}]
    value["debt"]["service"]["currency"] = "EUR"
    result = evaluate(value, [program()])
    assert result["metrics"]["total_debt_balance"] == 10000
    assert result["metrics"]["debt_totals_currency"] == "EUR"
    assert result["metrics"]["currency"] == "USD" and result["state"] != "opportunity"


def test_balance_only_change_binds_signature_without_claiming_payment_or_earnings_improvement():
    value = cockpit()
    value["debt"]["rows"] = [{"id": "one", "balance": 10000, "monthly_payment": 4000}]
    before = evaluate(value, [])
    value["debt"]["rows"][0]["balance"] = 5000
    result = evaluate(value, [], before)
    assert result["signature"] != before["signature"] and not result["material_positive"]
    assert result["metrics"]["total_debt_balance"] == 5000


def test_real_cockpit_accepted_totals_separate_excluded_dscr_payments_and_source_balance():
    from app.services.financial_cockpit import build_cockpit
    from app.tests.test_financial_metric_review import pnl

    body = {"currency": "USD", "debts": [
        {"id": "term", "lender": "Lender", "balance": 30000, "monthly_payment": 1000,
         "payoff_amount": 28000, "balance_as_of": "2026-01-01"},
        {"id": "card", "lender": "Lender", "balance": 5000, "monthly_payment": 200, "count_in_dscr": False},
        {"id": "alias", "lender": "Alias", "balance": 30000, "monthly_payment": 1000, "duplicate_of_id": "term"},
        {"id": "closed", "lender": "Closed", "balance": 99999, "monthly_payment": 9999, "status": "dismissed"},
    ]}
    value = build_cockpit([pnl()], [], business_entity="Example LLC", accepted_schedule={
        "body": body, "version_id": "published-totals-1"})
    metrics = evaluate(value, [])["metrics"]
    assert metrics["monthly_debt_service"] == 1000 and metrics["monthly_responsibility"] == 1200
    assert metrics["total_debt_balance"] == 35000
    assert len(value["debt"]["rows"]) == 2
    assert metrics["debt_totals_source_version_id"] == "published-totals-1"
    # A document's aggregate currently treats unknown row balances as zero;
    # the signal must retain the missing total instead of copying that value.
    body["debts"][1]["balance"] = None
    value = build_cockpit([pnl()], [], business_entity="Example LLC", accepted_schedule={"body": body})
    metrics = evaluate(value, [])["metrics"]
    assert value["debt"]["document"]["total_outstanding_balance"] == 30000
    assert metrics["total_debt_balance"] is None and metrics["monthly_responsibility"] == 1200


def test_real_cockpit_all_obligations_excluded_from_dscr_still_have_monthly_responsibility():
    from app.services.financial_cockpit import build_cockpit

    value = build_cockpit([], [], accepted_schedule={"body": {"currency": "USD", "debts": [
        {"id": "first", "lender": "First", "balance": 12000, "monthly_payment": 1000, "count_in_dscr": False},
        {"id": "second", "lender": "Second", "balance": 24000, "payment_amount": 100,
         "payment_frequency": "daily", "count_in_dscr": False},
    ]}, "version_id": "published-excluded"})
    metrics = evaluate(value, [])["metrics"]
    assert metrics["monthly_debt_service"] == 0 and metrics["dscr"] is None
    assert metrics["ebitda_annual"] is None
    assert metrics["total_debt_balance"] == 36000 and metrics["monthly_responsibility"] == 3100
    assert metrics["total_debt_balance_complete"] and metrics["monthly_responsibility_complete"]
    assert metrics["debt_totals_basis"] == "accepted_debt_schedule"


def test_conflicting_no_debt_declaration_with_active_rows_cannot_zero_out_obligations():
    value = cockpit()
    value["debt"]["rows"] = [{"id": "one", "balance": 10000, "monthly_payment": 1000}]
    value["debt"]["service"]["declared_none"] = True
    metrics = evaluate(value, [])["metrics"]
    assert metrics["monthly_responsibility"] is None and metrics["total_debt_balance"] is None
