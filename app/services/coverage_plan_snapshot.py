"""Immutable, client-safe coverage-plan facts from a saved cockpit evaluation.

This module never saves a plan, approves financing or reads a database. It
keeps contractual monthly equivalents separate from stress-window coverage,
and preserves unavailable values instead of inventing a partial total.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime
from typing import Any

from app.services.coverage_comparison import coverage_comparison
from app.services.financial_calculation_policy import financial_authority
from app.services.financial_metric_reporting import validated_annual_pair
from app.services.funding_opportunity_rules import _debt_totals

SNAPSHOT_VERSION = 1


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _nonnegative(value):
    value = number(value)
    return value if value is not None and value >= 0 else None


def _sum(values):
    values = list(values)
    if any(value is None for value in values):
        return None
    try:
        total = math.fsum(values)
    except (OverflowError, ValueError):
        return None
    return round(total, 2) if math.isfinite(total) else None


def _json(value):
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _digest(value):
    return hashlib.sha256(json.dumps(_json(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _pick(value, keys):
    return {key: _json(value.get(key)) for key in keys}


def build_snapshot(cockpit: dict, *, business_name: str, generated_at: datetime | str,
                   profile_id: str | None = None, title: str = "Coverage Plan") -> dict:
    """Freeze only safe facts; the persistence layer verifies the saved revision."""
    plan = cockpit.get("plan") or {}
    record, evaluation = plan.get("record") or {}, plan.get("evaluation") or {}
    debt = cockpit.get("debt") or {}
    service = debt.get("service") or {}
    totals = _debt_totals(cockpit)
    currency = totals["debt_totals_currency"]
    confirmed = service.get("schedule_authoritative") is True and not service.get("identity_association_conflict")
    no_debt = totals["debt_totals_basis"] == "declared_none"
    accepted = ((confirmed and currency is not None) or no_debt) and not (
        service.get("identity_association_conflict") or service.get("declaration_conflict"))
    warnings = []

    def warn(code, message, *, review=False):
        if not any(item["code"] == code for item in warnings):
            warnings.append({"code": code, "message": message, "requires_review": review})

    if not record.get("updated_at") or not evaluation.get("active"):
        warn("saved_plan_required", "Save an active Coverage Plan before using this illustration.", review=True)
    if not accepted:
        warn("schedule_unconfirmed", "Confirm the current business debt schedule before relying on total responsibility or balances.", review=True)
    if totals.get("debt_totals_reason"):
        warn("schedule_incomplete", totals["debt_totals_reason"])
    raw_rows = debt.get("rows") or []
    document_rows = (debt.get("document") or {}).get("debts") or []
    row_currencies = {str(row.get("id")): row.get("currency") for row in document_rows
                      if isinstance(row, dict) and row.get("id") and row.get("currency")}
    rows, seen = [], {}
    for raw in raw_rows:
        if not isinstance(raw, dict) or raw.get("status", "active") != "active" or raw.get("duplicate_of_id"):
            continue
        raw_id = str(raw.get("id") or "")
        identity = (str(raw.get("lender") or "").strip().casefold(),
                    number(raw.get("balance")), number(raw.get("monthly_payment")))
        if raw_id and raw_id in seen:
            if seen[raw_id] != identity:
                accepted = False
                warn("conflicting_obligation_ids", "Conflicting duplicate obligation IDs need reconciliation before combining payments or balances.", review=True)
            continue
        seen[raw_id] = identity
        rows.append({"id": f"row:{raw_id}", "lender": str(raw.get("lender") or "Unnamed lender"),
            "category": str(raw.get("category") or "loan"), "monthly": _nonnegative(raw.get("monthly_payment")),
            "balance": _nonnegative(raw.get("balance")), "balance_as_of": raw.get("balance_as_of"),
            "currency": raw.get("currency") or row_currencies.get(raw_id) or currency,
            "payoff": None if raw.get("payoff_requires_review") else _nonnegative(raw.get("payoff_amount")),
            "payoff_quote": _pick(raw.get("payoff_quote") or {}, ("kind", "quoted_on", "good_through")),
            "count_in_dscr": raw.get("count_in_dscr", True) is not False,
            "status": "saved_schedule" if accepted else "needs_confirmation"})
    selected = set(str(value) for value in record.get("retire") or [])
    ids = {row["id"] for row in rows}
    unresolved = sorted(selected - ids)
    retired = [row for row in rows if row["id"] in selected]
    retained = [row for row in rows if row["id"] not in selected]
    if unresolved:
        warn("unresolved_retirement", "Some selected payoffs no longer match current obligations. Reconcile those selections before relying on payment relief.", review=True)
    removed = _sum(row["monthly"] for row in retired) if accepted and not unresolved else None
    retained_monthly = _sum(row["monthly"] for row in retained) if accepted and not unresolved else None
    before_monthly = totals["monthly_responsibility"]
    terms = evaluation.get("loan_terms") or {}
    schedule = evaluation.get("schedule") or {}
    principal_solution = evaluation.get("principal_solution") or {}
    requires_apply = principal_solution.get("requires_apply") is True
    if requires_apply:
        warn("principal_requires_apply", "The current cost calculation requires applying an updated loan principal to the saved plan.", review=True)
    # Empty/zero loan placeholders and a dangling term-sheet marker cannot
    # establish a funded replacement. A deliberately stated zero manual
    # payment is valid, but says nothing about its principal.
    positive_principal = next((value for value in (
        _nonnegative(terms.get("amount")), _nonnegative(record.get("new_loan_amount")))
        if value is not None and value > 0), None)
    proposed = (cockpit.get("dscr") or {}).get("proposed") or {}
    proposed_principal = _nonnegative(proposed.get("amount"))
    recorded_replacement = (record.get("new_payment_source") == "term_sheet"
        and proposed_principal is not None and proposed_principal > 0
        and _nonnegative(proposed.get("monthly_payment")) is not None)
    manual_replacement = (record.get("new_payment_source") != "term_sheet"
        and _nonnegative(record.get("new_payment_monthly")) is not None)
    has_new_loan = positive_principal is not None or manual_replacement or recorded_replacement
    replacement_missing = bool(retired and not has_new_loan)
    if no_debt and currency is None and has_new_loan:
        # A confirmed zero prior obligation does not need foreign conversion;
        # the new canonical financing model is explicitly USD.
        currency = "USD"
    new_monthly = _nonnegative(evaluation.get("new_regular_payment_monthly"))
    if new_monthly is None:
        new_monthly = _nonnegative(evaluation.get("actual_regular_payment_monthly"))
    if not has_new_loan and not retired:
        new_monthly = 0.0
    if replacement_missing:
        warn("replacement_missing", "Replacement financing or another payoff funding source has not been established; no zero-cost replacement is assumed.", review=True)
        new_monthly = None
    if has_new_loan and new_monthly is None:
        warn("replacement_payment_unknown", "The replacement loan's regular payment is not established.", review=True)
    finance = _nonnegative(evaluation.get("annual_new_financing_fees", 0))
    operating = _nonnegative(evaluation.get("annual_new_operating_expenses", 0))
    other = round((finance + operating) / 12, 2) if finance is not None and operating is not None else None
    if other is None:
        warn("recurring_costs_unknown", "New recurring financing or operating costs need confirmed amounts before total monthly responsibility is available.", review=True)
    currency_comparable = currency == "USD" or not has_new_loan and other == 0
    if not currency_comparable:
        warn("financing_currency", "Saved debt and proposed USD financing or new costs cannot be combined without a reviewed common currency. No exchange rate is assumed.", review=True)
    overrides = record.get("overrides") or {}
    if overrides.get("debt_service_monthly") is not None:
        warn("debt_override", "The saved coverage model includes a staff debt-service assumption; it does not replace the accepted schedule's actual responsibilities.", review=True)
    after_monthly = _sum((retained_monthly, new_monthly, other)) if accepted and currency_comparable and not unresolved and not requires_apply and not replacement_missing else None
    relief = round(before_monthly - after_monthly, 2) if before_monthly is not None and after_monthly is not None else None
    phases = []
    for phase in terms.get("payment_phases") or schedule.get("payment_phases") or []:
        safe = _pick(phase, ("phase", "start_month", "end_month", "payment_count", "payment", "monthly_equivalent", "payment_min", "payment_max", "cash_due"))
        safe["total_monthly_responsibility"] = _sum((retained_monthly, _nonnegative(phase.get("monthly_equivalent")), other)) if accepted and currency_comparable and not unresolved and not requires_apply and not replacement_missing else None
        phases.append(safe)
    balloon_rows = []
    for row in evaluation.get("schedule_rows") or []:
        if (_nonnegative(row.get("scheduled_balloon")) or 0) > 0 or (_nonnegative(row.get("maturity_balloon")) or 0) > 0:
            balloon_rows.append(_pick(row, ("period", "month", "scheduled_balloon", "maturity_balloon", "cash_payment")))
    maturity = _nonnegative(schedule.get("maturity_balloon", terms.get("balloon")))
    if balloon_rows or maturity:
        warn("balloon_cash", "Regular monthly relief excludes scheduled balloon and maturity cash. Review the separate repayment obligations and funding needed at those dates.")
    if len(phases) > 1:
        warn("payment_phases", "The replacement payment changes over time. Headline monthly relief uses the regular repayment phase; the interest-only phase is shown separately.")
    if any(_nonnegative(row.get("payoff")) is None for row in retired):
        warn("payoffs_unconfirmed", "One or more selected debts has no current recorded payoff amount. A stated balance is not a payoff confirmation.")
    retained_balance = _sum(row["balance"] for row in retained) if accepted and not unresolved else None
    new_principal = (positive_principal if positive_principal is not None else proposed_principal
        if recorded_replacement else None) if has_new_loan else 0.0
    after_balance = _sum((retained_balance, new_principal)) if currency_comparable and not requires_apply and not replacement_missing else None
    earnings = cockpit.get("ebitda") or {}
    source = earnings.get("headline") or {}
    stale = (earnings.get("source_selection") or {}).get("stale") is True
    pair = validated_annual_pair(cockpit) or {}
    primary = (cockpit.get("dscr") or {}).get("headline") or next(
        (row for row in (cockpit.get("dscr") or {}).get("candidates") or []
         if number(row.get("numerator")) is not None and row.get("currency_comparable") is True), {})
    source_income = number(source.get("annualized_value")) if not stale else None
    kind = source.get("kind")
    if not source and not stale and primary.get("key") == "bank_cash_flow":
        source_income, kind = number(primary.get("numerator")), "bank_cash_flow"
    earnings_label = "Tax-derived earnings estimate" if kind == "tax_estimate" else "Bank cash-flow proxy" if kind == "bank_cash_flow" else "EBITDA" if kind in {"computed_ebitda", "reported_ebitda"} else "Annual earnings"
    source_currency = source.get("currency") or primary.get("numerator_currency")
    same_currency = bool(primary.get("currency_comparable") is True and source_currency == currency == "USD")
    after_income = number(evaluation.get("income_after_annual")) if not stale else None
    before_service = _nonnegative(service.get("annual")) if accepted else None
    after_service = _nonnegative(evaluation.get("debt_service_after_annual"))
    if evaluation.get("coverage_unavailable_reason") or unresolved or requires_apply or not accepted or not currency_comparable or replacement_missing:
        after_service = None
    scenario_override = overrides.get("income_annual") is not None
    if not same_currency and not scenario_override:
        after_income = None
    if scenario_override:
        warn("income_override", "Projected coverage uses a staff income assumption. Historical source earnings and EBITDA remain unchanged.", review=True)
    if record.get("add_backs") or (evaluation.get("operating_plan") or {}).get("applied"):
        warn("earnings_adjustments", "Projected earnings include separate operating assumptions or reviewed improvements. Refinancing, principal advances and payoff cash do not increase historical EBITDA.")
    if stale:
        warn("source_stale", "Earnings evidence changed; review the selected current source before relying on projected coverage.", review=True)
    elif source_income is None:
        warn("earnings_unavailable", "Current annual source earnings are unavailable; payment terms do not establish earnings or DSCR.", review=True)
    elif not pair or source.get("provisional") or kind == "bank_cash_flow":
        warn("earnings_provisional", "The earnings basis is provisional and needs confirmation. It is not verified annual EBITDA.", review=True)
    if source_income is not None and not same_currency:
        warn("currency_comparison", "Confirm common source and debt-service currency before relying on coverage; no currency conversion is assumed.", review=True)
    comparison = coverage_comparison({"income_annual": source_income, "debt_service_annual": before_service},
        {"income_annual": after_income, "debt_service_annual": after_service},
        before_comparable=same_currency, after_comparable=same_currency or scenario_override)
    if not same_currency:
        comparison["before"]["dscr"] = None
    if not same_currency and not scenario_override:
        comparison["after"]["dscr"] = None
    if comparison.get("note"):
        warn("coverage_interpretation", comparison["note"])
    if (plan.get("terms_link") or {}).get("state") in {"differs", "recorded_not_in_plan"}:
        warn("terms_difference", "This saved plan differs from recorded terms. This illustration does not amend an issued agreement.", review=True)
    sources = []
    for ref in source.get("source_refs") or primary.get("source_refs") or []:
        sources.append(_pick(ref, ("file_id", "file_name", "analysis_id", "content_hash", "entity", "period_start", "period_end", "currency", "basis", "accepted", "pages")))
    safe_terms = _pick(terms, ("amount", "rate_pct", "term_months", "structure", "interest_only_months", "payments_per_year", "expected_funding_date", "maturity_date", "maturity_is_estimate", "payment_io", "payment_after", "total_interest", "total_paid"))
    snapshot = {"schema_version": SNAPSHOT_VERSION, "generated_at": _json(generated_at),
        "profile_id": str(profile_id) if profile_id is not None else None,
        "business_name": str(business_name)[:250], "title": str(title)[:180],
        "plan": {"saved": bool(record.get("updated_at")), "active": evaluation.get("active") is True,
                 "saved_at": record.get("updated_at"), "terms_state": (plan.get("terms_link") or {}).get("state"),
                 "terms_reference": _pick(record.get("terms_ref") or {}, ("kind", "id", "version", "treatment", "retained_annual_debt_service")),
                 "saved_plan_signature": _digest(_pick(record, ("retire", "exclude", "new_payment_monthly", "new_payment_source", "new_loan_amount", "new_loan_rate_pct", "new_loan_term_months", "new_loan_structure", "new_loan_interest_only_months", "new_loan_repayment_config", "new_loan_payments_per_year", "new_loan_expected_funding_date", "new_loan_maturity_date", "updated_at"))),
                 "source_signature": financial_authority(cockpit)["signature"]},
        "monthly": {"before": before_monthly, "removed": removed, "retained": retained_monthly,
                    "new_loan": new_monthly if currency_comparable else None, "other": other if currency_comparable else None, "after": after_monthly, "relief": relief,
                    "relief_pct": round(relief / before_monthly * 100, 2) if relief is not None and before_monthly else None,
                    "annualized_run_rate_relief": round(relief * 12, 2) if relief is not None else None,
                    "currency": currency, "complete": before_monthly is not None and after_monthly is not None,
                    "basis": "All active saved monthly responsibilities, including debts excluded from DSCR; regular replacement payment plus monthly equivalents of known new recurring costs. Balloons are separate."},
        "balances": {"before": totals["total_debt_balance"],
                     "retired": _sum(row["balance"] for row in retired) if accepted and not unresolved else None,
                     "payoffs": _sum(row["payoff"] for row in retired) if accepted and not unresolved else None,
                     "retained": retained_balance, "new_principal": new_principal if currency_comparable else None, "after": after_balance,
                     "currency": currency, "complete": totals["total_debt_balance"] is not None and after_balance is not None,
                     "basis": "Stated saved balances; illustrative balance after replacement equals retained stated balances plus new gross principal. No future amortization or closing cash is inferred."},
        "coverage": {"before": comparison["before"], "after": comparison["after"], "comparison": comparison,
                     "ebitda_annual": source_income if pair and kind in {"computed_ebitda", "reported_ebitda"} else None,
                     "source_earnings_annual": source_income, "projected_earnings_annual": after_income,
                     "earnings_kind": kind, "earnings_label": earnings_label, "currency": source_currency,
                     "after_currency": currency if scenario_override else source_currency,
                     "period": source.get("period") or primary.get("period"), "basis": source.get("basis"),
                     "months_covered": number(source.get("months_covered")),
                     "annualization_factor": number(source.get("annualization_factor")),
                     "after_label": "Illustrative coverage earnings", "debt_service_basis": "Saved model annual coverage window, including configured balloon/maturity stress and recurring financing charges; distinct from regular monthly payments."},
        "obligations": {"retired": retired, "retained": retained, "unresolved": unresolved},
        "loan": {"currency": "USD", "terms": safe_terms, "phases": phases, "balloons": balloon_rows,
                 "maturity_balloon": maturity, "coverage_basis": schedule.get("coverage_basis"),
                 "annual_coverage_debt_service": _nonnegative(evaluation.get("new_loan_annual_debt_service")),
                 "first_year_actual_debt_service": _nonnegative(schedule.get("first_year_actual_debt_service")),
                 "peak_rolling_12_month_debt_service": _nonnegative(schedule.get("peak_rolling_12_month_debt_service"))},
        "sources": sources, "warnings": warnings,
        "status": "needs_review" if any(row["requires_review"] for row in warnings) else "partial" if warnings or not (before_monthly is not None and after_monthly is not None) else "complete",
        "disclosures": ["This saved Coverage Plan is an illustration for discussion, not financing approval or a commitment.",
            "Monthly relief multiplied by 12 is an annualized run-rate illustration, not first-year or cumulative savings. Existing debts may mature and payments may change.",
            "Principal advances, payoff cash, reserves and closing proceeds are not operating earnings or EBITDA.",
            "Final payoff amounts, fees, funding dates, payment phases and balloon obligations require confirmation before closing."]}
    snapshot = _json(snapshot)
    snapshot["signature"] = _digest({key: value for key, value in snapshot.items() if key != "generated_at"})
    return snapshot
