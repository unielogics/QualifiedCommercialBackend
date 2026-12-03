"""Pure, evidence-bound funding review signals; never a funding decision.

Current source earnings and accepted debt stay separate from financing plans,
bank proxies, projected paydowns and operating improvements. A changed source
period is a new baseline, not evidence that the business improved.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from typing import Any

from app.services.financial_calculation_policy import financial_authority
from app.services.financial_metric_reporting import validated_annual_pair

RULES_VERSION = 2
VERSION = RULES_VERSION
_EBITDA_KINDS = {"computed_ebitda", "reported_ebitda"}
_CLOSED_GAPS = {"verified", "waived", "not_applicable"}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(_json(value), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _currency(value: Any) -> str | None:
    value = str(value or "").strip().upper()
    return value if re.fullmatch(r"[A-Z]{3}", value) and value != "XXX" else None


def _debt_totals(cockpit: dict) -> dict:
    """All saved obligations, independently of inclusion in the DSCR divisor.

    Accepted cockpit rows already exclude dismissed rows and linked aliases.
    Legacy projections lose that lineage and currency, so they cannot establish
    these totals. Document aggregates can silently omit unknown balances; payoff
    amounts, bank observations and date-based estimates are different figures.
    """
    debt = cockpit.get("debt") or {}
    service = debt.get("service") or {}
    authoritative = service.get("schedule_authoritative") is True
    currency = _currency(service.get("currency"))
    result = {"monthly_responsibility": None, "total_debt_balance": None,
              "debt_totals_currency": currency, "monthly_responsibility_complete": False,
              "total_debt_balance_complete": False,
              "debt_totals_basis": "accepted_debt_schedule" if authoritative else "unavailable",
              "debt_totals_source_version_id": str(service["version_id"]) if authoritative and service.get("version_id") else None,
              "debt_totals_reason": None}
    rows = [row for row in debt.get("rows") or [] if isinstance(row, dict)
            and row.get("status", "active") == "active" and not row.get("duplicate_of_id")]
    declared_none = (service.get("declared_none") is True
                     and (authoritative or service.get("source") == "declared_none"))
    if service.get("identity_association_conflict") or service.get("declaration_conflict"):
        result["debt_totals_reason"] = "Reconcile the saved debt schedule's business association or no-debt declaration."
        return result
    if declared_none and not rows:
        # A confirmed absence of obligations is a known zero in any currency.
        return {**result, "monthly_responsibility": 0.0, "total_debt_balance": 0.0,
                "monthly_responsibility_complete": True, "total_debt_balance_complete": True,
                "debt_totals_basis": "declared_none"}
    if not authoritative:
        result["debt_totals_reason"] = "A current accepted debt schedule is needed to establish all monthly responsibilities and saved balances."
        return result
    if not rows or declared_none:
        result["debt_totals_reason"] = "The saved schedule needs active obligations or an unambiguous no-debt declaration."
        return result
    if currency is None or service.get("currency_basis") in {
            "conflicting_accepted_schedule", "unconfirmed_accepted_schedule"}:
        result["debt_totals_reason"] = "Confirm a common debt-schedule currency before totaling balances and monthly responsibilities."
        return result
    seen, active = {}, []
    for row in rows:
        row_currency = _currency(row.get("currency"))
        if row_currency is not None and row_currency != currency:
            result["debt_totals_currency"] = None
            result["debt_totals_reason"] = "Reconcile conflicting debt-schedule currencies before showing totals."
            return result
        key = str(row.get("id") or "")
        identity = (str(row.get("lender") or "").strip().casefold(),
                    _number(row.get("balance")), _number(row.get("monthly_payment")))
        if key and key in seen:
            if seen[key] != identity:
                result["debt_totals_reason"] = "Reconcile conflicting duplicate obligation IDs before showing totals."
                return result
            continue
        if key:
            seen[key] = identity
        active.append(row)
    missing = []
    for field, target, complete, label in (
            ("balance", "total_debt_balance", "total_debt_balance_complete", "saved balances"),
            ("monthly_payment", "monthly_responsibility", "monthly_responsibility_complete", "monthly payments")):
        amounts = [_number(row.get(field)) for row in active]
        if any(value is None or value < 0 for value in amounts):
            missing.append(label)
            continue
        try:
            total = math.fsum(amounts)
        except OverflowError:
            total = math.inf
        if not math.isfinite(total):
            missing.append(label)
            continue
        result[target], result[complete] = round(total, 2), True
    if missing:
        result["debt_totals_reason"] = f"Some active obligations have unknown or invalid {' and '.join(missing)}; an incomplete subtotal is not shown as a total."
    return result


def _source_scope(metrics: dict) -> tuple | None:
    refs = metrics.get("source_refs") or []
    if not metrics.get("period") or not metrics.get("basis") or not metrics.get("currency") or not refs:
        return None
    # File/analysis IDs may change when the same reporting source is replaced.
    # Entity, period, accounting basis and currency must continue to match.
    scope = []
    for ref in refs:
        if not isinstance(ref, dict) or not ref.get("entity"):
            return None
        scope.append(tuple(str(ref.get(key) or "").strip().casefold() for key in
                           ("entity", "period_start", "period_end", "statement_period", "currency", "basis")))
    return (str(metrics["period"]), str(metrics["basis"]), metrics["currency"],
            metrics.get("earnings_kind"), tuple(sorted(set(scope))))


def _program_state(candidate: dict) -> dict:
    fields = ("program_key", "program_name", "key", "name", "playbook_version", "policy_version",
              "criteria_status", "scope_status", "rule_state", "eligible", "requires_review",
              "evidence_gaps", "gaps", "verified_gaps", "rule_results")
    return _json({key: candidate.get(key) for key in fields})


def _screened(candidate: dict) -> bool:
    return (candidate.get("criteria_status") == "published"
            and candidate.get("scope_status") == "matched"
            and candidate.get("rule_state") == "pass"
            and candidate.get("eligible") is True)


def _potential(candidate: dict) -> bool:
    return (candidate.get("criteria_status") == "published"
            and candidate.get("scope_status") == "matched"
            and candidate.get("rule_state") == "pass"
            and (candidate.get("eligible") is True or candidate.get("requires_review") is True))


def _supported(candidate: dict) -> bool:
    # Known unresolved requirements matter; absent package metadata does not
    # turn a supported financial review into an assertion of closing readiness.
    return (_screened(candidate) and candidate.get("requires_review") is False
            and not candidate.get("evidence_gaps") and not candidate.get("gaps")
            and all(isinstance(gap, dict) and gap.get("status") in _CLOSED_GAPS
                    for gap in candidate.get("verified_gaps") or []))


def _current_staff_review(cockpit: dict, primary: dict) -> bool:
    key = f"dscr.{primary.get('key')}"
    for calculation in (cockpit.get("metric_review") or {}).get("calculations") or []:
        if calculation.get("key") != key or not calculation.get("selected"):
            continue
        recipe = calculation.get("recipe") or {}
        event = recipe.get("current_event") or {}
        if (not recipe.get("stale") and recipe.get("source_stamp")
                and event.get("source_stamp") == recipe["source_stamp"]):
            return True
    return False


def evaluate(cockpit: dict, candidates: list[dict], previous: dict | None = None) -> dict:
    """Classify the current file without I/O, mutation, clocks or workflow work."""
    cockpit = cockpit if isinstance(cockpit, dict) else {}
    candidates = [row for row in candidates if isinstance(row, dict)]
    earnings = cockpit.get("ebitda") or {}
    selection = earnings.get("source_selection") or {}
    source = earnings.get("headline") or {}
    coverage = cockpit.get("dscr") or {}
    primary = coverage.get("headline") or {}
    debt = (cockpit.get("debt") or {}).get("service") or {}
    pair = validated_annual_pair(cockpit) or {}
    authority = financial_authority(cockpit)
    stale = selection.get("stale") is True
    if stale:
        source = {}
        pair = {}
        primary = {}
    kind = source.get("kind")
    annual_earnings = _number(source.get("annualized_value"))
    refs = deepcopy(source.get("source_refs") or [])
    currency = _currency(source.get("currency"))
    if not source and primary.get("key") == "bank_cash_flow":
        kind, annual_earnings = "bank_cash_flow", _number(primary.get("numerator"))
        refs = deepcopy(primary.get("source_refs") or [])
        currency = _currency(primary.get("numerator_currency"))
    annual_service = _number(debt.get("annual"))
    monthly_service = _number(debt.get("monthly"))
    annual_service = annual_service if annual_service is not None and annual_service >= 0 else None
    monthly_service = monthly_service if monthly_service is not None and monthly_service >= 0 else None
    debt_currency = _currency(debt.get("currency"))
    currency_good = bool(currency == debt_currency == "USD" and refs
                         and all(_currency(ref.get("currency")) == "USD" for ref in refs)
                         and debt.get("currency_basis") not in {
                             "conflicting_accepted_schedule", "unconfirmed_accepted_schedule"})
    validated_source = bool(pair and not stale and annual_earnings is not None
                            and _number(pair.get("ebitda_annual")) == annual_earnings
                            and kind in {*_EBITDA_KINDS, "tax_estimate"})
    debt_good = bool(pair.get("debt_service_validated") and annual_service is not None
                     and _number(pair.get("annual_debt_service")) == annual_service
                     and monthly_service is not None and not debt.get("identity_association_conflict"))
    current_good = validated_source and debt_good and currency_good
    ratio = _number(primary.get("value")) if currency_good else None
    expected_key = "tax_return" if kind == "tax_estimate" else "profit_and_loss"
    source_ids = {str(ref["file_id"]) for ref in refs if ref.get("file_id")}
    primary_ids = {str(ref["file_id"]) for ref in primary.get("source_refs") or [] if ref.get("file_id")}
    if primary.get("source_file_id"):
        primary_ids.add(str(primary["source_file_id"]))
    coverage_good = bool(current_good and ratio is not None and annual_service and annual_service > 0
                         and primary.get("key") == expected_key and primary.get("currency_comparable") is True
                         and source_ids and primary_ids.intersection(source_ids)
                         and _number(primary.get("numerator")) == annual_earnings
                         and abs(ratio - annual_earnings / annual_service) <= .011)
    coverage_conflict = bool(current_good and annual_service > 0 and not coverage_good)
    if coverage_conflict:
        # A separately reviewed numerator must not silently replace source
        # earnings in a before/after comparison of current financial results.
        ratio = None
    # A provisional selected calculation needs an existing, current staff receipt.
    provisional = bool(source.get("provisional") or primary.get("provisional"))
    review_current = not provisional or _current_staff_review(cockpit, primary)
    label = "Tax-derived earnings estimate" if kind == "tax_estimate" else "Bank cash-flow proxy" if kind == "bank_cash_flow" else "EBITDA" if kind in _EBITDA_KINDS else source.get("label") or "Annual earnings"
    metrics = {
        "dscr": ratio, "ebitda_annual": annual_earnings if validated_source and kind in _EBITDA_KINDS else None,
        "earnings_annual": annual_earnings, "earnings_kind": kind, "earnings_label": label,
        "currency": currency, "annual_debt_service": annual_service, "monthly_debt_service": monthly_service,
        "annual_shortfall": round(max(0, annual_service - annual_earnings), 2) if current_good else None,
        "period": source.get("period") or primary.get("period"), "basis": source.get("basis"),
        "source_refs": _json(pair.get("source_refs") or refs),
        "source_signature": authority["signature"] if current_good and not coverage_conflict and review_current else None,
        **_debt_totals(cockpit),
    }
    reasons: list[dict[str, str]] = []

    def reason(code: str, message: str) -> None:
        if not any(row["code"] == code for row in reasons):
            reasons.append({"code": code, "message": message})

    if stale:
        reason("source_stale", "Financial evidence changed. Review the current earnings source before relying on this signal.")
    elif annual_earnings is None:
        reason("earnings_unavailable", "Current source-supported annual earnings are unavailable.")
    elif not validated_source:
        reason("source_review", "The current earnings figure is provisional or needs source, identity, period or reconciliation review.")
    if annual_earnings is not None and not currency_good:
        reason("currency_review", "Confirm a common USD earnings and debt-service basis; no currency conversion is assumed.")
    if annual_earnings is not None and not debt_good:
        reason("debt_review", "Confirm the current accepted debt schedule and its included contractual payments.")
    if provisional and not review_current:
        reason("calculation_review", "The provisional current coverage calculation needs a current staff review.")
    if coverage_conflict:
        reason("coverage_review", "Reconcile the selected coverage calculation with current source earnings and accepted debt service before comparing it.")

    prior = previous.get("metrics") if isinstance(previous, dict) and previous.get("signature") else None
    prior = prior if isinstance(prior, dict) else {}
    scope, prior_scope = _source_scope(metrics), _source_scope(prior)
    comparable = bool(metrics["source_signature"] and prior.get("source_signature")
                      and scope is not None and scope == prior_scope)
    changes = []
    for key, title, unit in (("dscr", "Current DSCR", "x"), ("earnings_annual", label, "currency/year"),
                             ("monthly_debt_service", "Monthly debt service", "currency/month"),
                             ("annual_shortfall", "Annual coverage shortfall", "currency/year")):
        before, after = _number(prior.get(key)), _number(metrics.get(key))
        if prior and before != after:
            changes.append({"metric": key, "label": title, "before": before, "after": after,
                            "delta": round(after - before, 4 if key == "dscr" else 2) if before is not None and after is not None else None,
                            "unit": unit, "comparable": comparable and before is not None and after is not None})
    if prior and scope != prior_scope:
        reason("baseline_updated", "Baseline updated: the earnings source period, business, currency or accounting basis changed; this is not a comparable business improvement.")
    positive = False
    coverage_worsened = False
    if comparable:
        before_earnings = _number(prior.get("earnings_annual"))
        before_ratio, before_monthly = _number(prior.get("dscr")), _number(prior.get("monthly_debt_service"))
        before_shortfall = _number(prior.get("annual_shortfall"))
        if (before_earnings is not None and before_earnings > 0 and annual_earnings > 0
                and before_ratio is not None and ratio is not None and ratio - before_ratio >= .10 - 1e-9):
            reason("coverage_improved", "Current DSCR improved by at least 0.10x on a comparable positive-earnings basis.")
            positive = True
        if (before_earnings is not None and annual_earnings - before_earnings >= max(1000, abs(before_earnings) * .05) - .005):
            reason("earnings_improved", "Comparable annual source earnings increased by at least 5% and $1,000.")
            positive = True
        if (before_monthly is not None and monthly_service is not None
                and before_monthly - monthly_service >= max(100, before_monthly * .05) - .005):
            reason("payment_relief", "Accepted monthly debt service fell by at least 5% and $100; this does not itself increase EBITDA.")
            positive = True
        if (before_earnings is not None and (before_earnings <= 0 or annual_earnings <= 0)
                and before_shortfall is not None and metrics["annual_shortfall"] is not None
                and before_shortfall - metrics["annual_shortfall"] >= max(1000, before_shortfall * .05) - .005):
            reason("shortfall_reduced", "The annual coverage shortfall fell materially. With nonpositive earnings, compare the shortfall and payment savings rather than DSCR direction.")
            positive = True
        before_service = _number(prior.get("annual_debt_service"))
        if before_earnings is not None and before_service is not None:
            before_surplus = before_earnings - before_service
            surplus_change = annual_earnings - annual_service - before_surplus
            coverage_worsened = surplus_change <= -max(1000, abs(before_surplus) * .05) + .005
            if coverage_worsened:
                reason("mixed_changes" if positive else "coverage_worsened",
                       "A beneficial metric change is outweighed by materially worse earnings less debt service. Review the combined changes before treating them as a funding improvement."
                       if positive else "Comparable earnings less debt service worsened materially. Review current earnings and contractual payments together.")
                positive = False
    supported = sorted([{"key": row.get("program_key") or row.get("key"),
                         "name": row.get("program_name") or row.get("name") or row.get("program_key"),
                         "policy_version": row.get("playbook_version") or row.get("policy_version")}
                        for row in candidates if _supported(row)], key=lambda row: str(row["key"]))
    potential = any(_potential(row) for row in candidates)
    outlook = (cockpit.get("debt") or {}).get("outlook") or {}
    estimate = outlook.get("status") in {"ready", "soon"}
    if estimate:
        reason("estimated_paydown", "Estimated scheduled paydown suggests a funding review may be timely. Confirm actual balances and payments; this is an estimate, not verified payment relief.")
    if potential and not supported:
        reason("program_review", "Published screening suggests a potential fit, with evidence or staff review still required.")
    configured_healthy = (coverage.get("thresholds") or {}).get("healthy", 1.25)
    healthy = _number(configured_healthy)
    if healthy is None or healthy <= 0:
        reason("policy_review", "The current healthy-coverage threshold needs review.")
    green = bool(coverage_good and review_current and not coverage_worsened and annual_earnings > 0 and ratio > 0
                 and healthy is not None and healthy > 0 and ratio >= healthy and supported)
    if green:
        state, state_label = "opportunity", "Review funding"
        headline = "Current trusted coverage and published screening support a funding review; this is not an approval or a complete-package finding."
    elif coverage_worsened:
        state, state_label = "needs_review", "Review changed coverage"
        headline = next(row["message"] for row in reasons if row["code"] in {"mixed_changes", "coverage_worsened"})
    elif not current_good or not review_current or coverage_conflict:
        state, state_label = ("needs_review", "Review needed") if source or primary or stale or estimate else ("unavailable", "Not assessed")
        headline = reasons[0]["message"] if reasons else "Current financial evidence is unavailable."
    elif positive:
        state, state_label = "improving", "Improving coverage"
        headline = next(row["message"] for row in reasons if row["code"] in {"coverage_improved", "earnings_improved", "payment_relief", "shortfall_reduced"})
    elif potential or estimate or healthy is None or healthy <= 0:
        state, state_label = "needs_review", "Review needed"
        headline = "Current information suggests a funding review; confirm the displayed evidence, coverage and program requirements."
    else:
        state, state_label = "watch", "Monitor coverage"
        headline = "Keep monitoring current earnings and scheduled payments; no supported funding-review opportunity is established."
    if annual_earnings is not None and annual_earnings <= 0:
        reason("nonpositive_earnings", "Current earnings are zero or negative. Payment relief does not resolve the operating earnings gap by itself.")
    if current_good and annual_service == 0:
        reason("no_debt_service", "No included current debt service remains. DSCR is unavailable rather than infinite; operating earnings remain unchanged.")
    if not reasons:
        reason("supported_review" if green else "monitor", headline)
    signature = _digest({"rules_version": RULES_VERSION, "authority": authority,
                         "healthy_threshold": healthy, "programs": sorted([_program_state(row) for row in candidates], key=_digest),
                         "outlook": {key: outlook.get(key) for key in ("status", "stated_total", "estimated_total", "paid_since", "paid_since_pct", "monthly_stated", "monthly_freed")},
                         "metrics": metrics})
    return {"state": state, "label": state_label, "reason": headline, "reasons": reasons,
            "metrics": metrics, "changes": changes, "supported_programs": supported,
            "requires_review": state in {"needs_review", "improving"}, "material_positive": positive,
            "signature": signature}
