"""Deterministic current-year forecast from reviewed books, filed facts and bank evidence."""
from __future__ import annotations

import calendar
import hashlib
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.services.blueprint_bank_metrics import number

FORECAST_VERSION = 2
BUSINESS_AGE_BANDS = {"under_1": (0.0, 1.0), "1_to_2": (1.0, 2.0),
                      "2_to_4": (2.0, 5.0), "5_plus": (5.0, float("inf"))}
LINES = ("revenue", "cost_of_goods_sold", "gross_profit", "operating_expenses", "ebitda",
         "interest", "depreciation", "amortization", "profit")
DRIVERS = ("earlier_sales_growth_pct", "earlier_expense_growth_pct", "cost_ratio_pct",
           "remaining_monthly_sales", "remaining_monthly_expenses", "annual_interest",
           "annual_depreciation", "annual_amortization", "downside_sales_pct", "upside_sales_pct")
MONTH_FIELDS = ("revenue", "cost_of_goods_sold", "operating_expenses")
POST_FIELDS = (*MONTH_FIELDS, "continuing_payment", "new_payment")


def clean_post_funding(value):
    if not isinstance(value, dict):
        return {"use": "", "months": {}}
    months = value.get("months") if isinstance(value.get("months"), dict) else {}
    return {"use": str(value.get("use") or "")[:240], "months": {
        str(index): {key: amount for key in POST_FIELDS if (amount := number(row.get(key))) is not None}
        for index in range(1, 13) if isinstance(row := months.get(str(index)), dict)
    }}


def post_funding_plan(answers):
    value = clean_post_funding(answers.get("forecast_post_funding"))
    rows = []
    for key, month in value["months"].items():
        amount = _less(month.get("revenue"), *(month.get(field) for field in POST_FIELDS[1:]))
        rows.append({"month": int(key), **month, "after_debt": amount})
    return {"use": value["use"], "rows": rows}
EXPENSES = ("interest", "depreciation", "amortization")


def _sum(values):
    return round(sum(values), 2) if all(value is not None for value in values) else None


def _less(value, *costs):
    cost = _sum(costs)
    return round(value - cost, 2) if value is not None and cost is not None else None


def _positive_percentage(value, *, signed=False):
    value = number(value, negative=signed)
    return value if value is not None and -100 <= value <= (1000 if signed else 100) else None


def _annual_lines(revenue, cogs, operating_expenses, interest, depreciation, amortization):
    gross = _less(revenue, cogs)
    ebitda = _less(gross, operating_expenses)
    return dict(zip(LINES, (revenue, cogs, gross, operating_expenses, ebitda, interest, depreciation,
                            amortization, _less(ebitda, interest, depreciation, amortization)), strict=True))


def _month(index):
    return date(index // 12, index % 12 + 1, 1)


def _projected_months(answers, tax, year):
    start, end = tax.get("period_start"), tax.get("period_end")
    if not start and not end:
        return [_month((year + 1) * 12 + offset) for offset in range(12)] if answers.get("forecast_calendar_year_confirmed") is True else []
    try:
        beginning, ending = date.fromisoformat(start), date.fromisoformat(end)
    except (ValueError, TypeError):
        return []
    start_index = beginning.year * 12 + beginning.month - 1
    end_index = ending.year * 12 + ending.month - 1
    if (end_index - start_index != 11 or year not in {beginning.year, ending.year} or beginning.day != 1
            or ending.day != calendar.monthrange(ending.year, ending.month)[1]):
        return []
    return [_month(end_index + 1 + offset) for offset in range(12)]


def _filed(answers, tax):
    source = tax.get("values") if isinstance(tax.get("values"), dict) else {}
    values = {}
    for key in ("annual_revenue", "cost_of_goods_sold", "operating_expenses", "tax_income", *EXPENSES):
        values[key] = number(answers.get(key, source.get(key)), negative=key == "tax_income")
    profit = values["tax_income"]
    ebitda = _sum([profit, *(values[key] for key in EXPENSES)])
    op = values["operating_expenses"]
    gross = _less(values["annual_revenue"], values["cost_of_goods_sold"])
    if op is None and gross is not None and ebitda is not None:
        op = _less(gross, ebitda)
        if op is not None and op < 0:
            op = None
    return {**_annual_lines(values["annual_revenue"], values["cost_of_goods_sold"], op,
                            *(values[key] for key in EXPENSES)),
            "profit": profit, "ebitda": ebitda}


def _bank_sales(row):
    if number(row.get("unclassified_deposits")):
        return None
    deposits = number(row.get("deposits"))
    excluded = number(row.get("excluded_deposits"))
    eligible = number(row.get("eligible_deposits"))
    reconciled = _less(deposits, excluded)
    if eligible is None:
        return reconciled if reconciled is not None and reconciled >= 0 else None
    if ((deposits is not None and eligible > deposits)
            or (reconciled is not None and abs(eligible - reconciled) > 0.01)):
        return None
    return eligible


def forecast_preview(answers, evidence=None, *, today=None):
    """Draft a reviewable forecast. Saved confirmation never survives a source/input change."""
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    evidence = evidence or {}
    tax = evidence.get("tax_evidence") or evidence.get("tax_review") or {}
    source = evidence.get("suggested_answers") or {}
    tax_mode = answers.get("tax_input_mode")
    if tax_mode in {"manual", "later"} or (tax_mode == "upload" and tax.get("status") != "ready"):
        tax, source = {}, {}
    year = number(answers.get("tax_year", source.get("tax_year")))
    coverage = number(answers.get("period_months", source.get("period_months")))
    baseline = _filed(answers, {**tax, "values": source})
    bank = {row.get("month"): row for row in answers.get("bank_months") or []
            if isinstance(row, dict) and row.get("complete_month") is True}
    actual_rows = answers.get("forecast_monthly_actuals")
    actuals = actual_rows if isinstance(actual_rows, dict) else {}
    driver_values = answers.get("forecast_drivers")
    drivers = driver_values if isinstance(driver_values, dict) else {}
    filed_year = int(year) if year and year == int(year) and 1900 <= year <= today.year else None
    projected_months = _projected_months(answers, tax, filed_year) if filed_year is not None else []
    current_month = today.replace(day=1)
    period_current = bool(projected_months and projected_months[0] <= current_month <= projected_months[-1])
    forecast_year = projected_months[-1].year if period_current else today.year
    month_dates = projected_months if period_current else [_month(forecast_year * 12 + offset) for offset in range(12)]
    closed_months = {month.strftime("%Y-%m") for month in month_dates if month < current_month}
    scoped_bank = {month: item for month, item in bank.items() if month in closed_months}
    bank_sales = {month: amount for month, row in scoped_bank.items() if (amount := _bank_sales(row)) is not None}
    base_sales = baseline["revenue"]
    base_cogs = baseline["cost_of_goods_sold"]
    base_expenses = baseline["operating_expenses"]
    baseline_usable = (coverage == 12 and period_current and tax.get("status") != "conflict"
                       and (tax_mode != "upload" or tax.get("status") == "ready"))
    driver_assumptions = {
        "earlier_sales_growth_pct": _positive_percentage(drivers.get("earlier_sales_growth_pct", 0), signed=True),
        "earlier_expense_growth_pct": _positive_percentage(drivers.get("earlier_expense_growth_pct", 0), signed=True),
        "cost_ratio_pct": _positive_percentage(drivers.get("cost_ratio_pct",
                                             round(100 * base_cogs / base_sales, 4) if base_sales and base_cogs is not None else None)),
    }
    driver_assumptions.update({key: number(drivers.get(key)) for key in DRIVERS if key not in driver_assumptions})
    if len(bank_sales) >= 3 and driver_assumptions["remaining_monthly_sales"] is None:
        driver_assumptions["remaining_monthly_sales"] = round(sum(bank_sales.values()) / len(bank_sales), 2)
    if any(value is not None for value in (base_sales, base_cogs, base_expenses)):
        for key in EXPENSES:
            if f"annual_{key}" not in drivers:
                driver_assumptions[f"annual_{key}"] = baseline[key]

    months = []
    missing = []
    if not baseline_usable:
        missing.append("filed_period")
    book_months = [month for month, values in actuals.items()
                   if isinstance(values, dict) and month in closed_months
                   and all(number(values.get(key)) is not None for key in MONTH_FIELDS)]
    if len(bank_sales) < 3 and len(book_months) < 3:
        missing.append("bank_history_or_books")
    basis_ready = not missing
    for month in month_dates:
        key = month.strftime("%Y-%m")
        cutoff = key in closed_months
        observed = actuals.get(key) if isinstance(actuals.get(key), dict) and cutoff else {}
        source_row = scoped_bank.get(key, {}) if cutoff else {}
        growth = driver_assumptions["earlier_sales_growth_pct"]
        cost_growth = driver_assumptions["earlier_expense_growth_pct"]
        month_sales = number(observed.get("revenue"))
        status = "books" if month_sales is not None else "missing"
        if month_sales is None and key in bank_sales:
            month_sales, status = bank_sales[key], "bank_proxy"
        if month_sales is None and basis_ready:
            if cutoff and base_sales is not None and growth is not None:
                month_sales, status = round(base_sales / 12 * (1 + growth / 100), 2), "earlier_estimate"
            elif not cutoff and driver_assumptions["remaining_monthly_sales"] is not None:
                month_sales, status = driver_assumptions["remaining_monthly_sales"], "remaining_forecast"
        cogs = number(observed.get("cost_of_goods_sold"))
        if cogs is None:
            cogs = number(source_row.get("cost_of_goods_sold_cash"))
        ratio = driver_assumptions["cost_ratio_pct"]
        if cogs is None and basis_ready and month_sales is not None and ratio is not None:
            cogs = round(month_sales * ratio / 100, 2)
        operating = number(observed.get("operating_expenses"))
        if operating is None:
            operating = number(source_row.get("operating_expenses_cash"))
        if operating is None and basis_ready:
            if not cutoff and driver_assumptions["remaining_monthly_expenses"] is not None:
                operating = driver_assumptions["remaining_monthly_expenses"]
            elif base_expenses is not None and cost_growth is not None:
                operating = round(base_expenses / 12 * (1 + cost_growth / 100), 2)
        months.append({"month": key, "source": status, "revenue": month_sales,
                       "cost_of_goods_sold": cogs, "operating_expenses": operating,
                       "field_sources": {
                           "revenue": status,
                           "cost_of_goods_sold": "books" if number(observed.get("cost_of_goods_sold")) is not None else
                           "bank_proxy" if number(source_row.get("cost_of_goods_sold_cash")) is not None else
                           "assumption" if cogs is not None else "missing",
                           "operating_expenses": "books" if number(observed.get("operating_expenses")) is not None else
                           "bank_proxy" if number(source_row.get("operating_expenses_cash")) is not None else
                           "assumption" if operating is not None else "missing",
                       }})
    base = _annual_lines(*(_sum([month[key] for month in months]) for key in MONTH_FIELDS),
                         *(driver_assumptions[f"annual_{key}"] for key in EXPENSES))
    if base["revenue"] is None:
        missing.append("revenue_assumptions")
    if base["profit"] is None:
        missing.append("expense_assumptions")
    scenarios = {"base": base}
    for name, key, sign in (("downside", "downside_sales_pct", -1), ("upside", "upside_sales_pct", 1)):
        change = _positive_percentage(driver_assumptions[key])
        ratio = driver_assumptions["cost_ratio_pct"]
        if change is None or change <= 0 or base["profit"] is None or ratio is None:
            continue
        sales_delta = round(sum(row["revenue"] for row in months
                                if row["source"] in ("earlier_estimate", "remaining_forecast")) * sign * change / 100, 2)
        if sales_delta:
            scenarios[name] = _annual_lines(round(base["revenue"] + sales_delta, 2),
                                            round(base["cost_of_goods_sold"] + sales_delta * ratio / 100, 2),
                                            base["operating_expenses"], *(base[key] for key in EXPENSES))
    tax_sources = {key: value for key, value in (evidence.get("sources") or {}).items()
                   if key in source and key in {"tax_year", "period_months", "annual_revenue", "cost_of_goods_sold", "tax_income", *EXPENSES}}
    proof = {"version": FORECAST_VERSION, "year": forecast_year, "filed_year": filed_year,
             "baseline": baseline, "tax_sources": tax_sources, "bank": scoped_bank,
             "period": [month_dates[0].strftime("%Y-%m"), month_dates[-1].strftime("%Y-%m")],
             "actuals": actuals, "monthly": months, "assumptions": driver_assumptions,
             "scenarios": scenarios, "missing": missing}
    fingerprint = hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ready_for_review = not missing
    confirmed = ready_for_review and answers.get("forecast_confirmed_fingerprint") == fingerprint
    return {**proof, "fingerprint": fingerprint, "confirmed": confirmed, "ready_for_review": ready_for_review,
            "bank_months": len(scoped_bank), "book_months": sum(row["source"] == "books" for row in months)}


def projected_answers(answers, forecast):
    if not forecast["confirmed"]:
        return None
    base = forecast["scenarios"]["base"]
    return {**answers, "scenario_basis": "prospective", "tax_year": forecast["year"],
            "period_months": 12, "annual_revenue": base["revenue"], "tax_income": base["profit"],
            **{key: base[key] for key in EXPENSES}}


def evaluate_business_age_band(rules, context, band):
    from app.services.program_rules import evaluate_rules

    if not isinstance(band, str) or band not in BUSINESS_AGE_BANDS:
        return evaluate_rules(rules, context), False
    low, high = BUSINESS_AGE_BANDS[band]
    boundaries = {low}

    def visit(node):
        if isinstance(node, dict):
            if node.get("field") in {"business_age_years", "years_in_business"}:
                value = node.get("value")
                for item in value if isinstance(value, list) else [value]:
                    reference = number(item, negative=True)
                    if reference is not None and low <= reference < high:
                        boundaries.add(reference)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit((rules or {}).get("fit"))
    points = sorted(boundaries)
    candidates = points + [(a + b) / 2 for a, b in zip(points, points[1:], strict=False)]
    candidates.append((points[-1] + high) / 2 if high != float("inf") else points[-1] + 1)
    evaluations = [evaluate_rules(rules, {**context, "business_age_years": age, "years_in_business": age})
                   for age in candidates]
    return evaluations[0], len({result.state for result in evaluations}) > 1


def loan_goal_table(request, minimum, maximum, months, rate, retained, annual, dscr,
                    revenue_multiplier, revenue, balances, balance_treatment, configuration, fee, fixed_fee):
    from app.services.blueprint_programs import _net, payment, present_value

    if request is None or not minimum <= request <= maximum:
        return []
    rows = []
    for months_count in sorted({months[0], months[1], *(term for term in (24, 60, 120) if months[0] <= term <= months[1])}):
        monthly = payment(request, rate, months_count)
        annual_debt = (monthly + retained) * 12 if retained is not None else None
        cash_required = annual_debt * dscr if annual_debt is not None and dscr is not None else None
        capacity = maximum
        if dscr is not None and annual is not None and retained is not None:
            capacity = min(capacity, present_value(max(0, annual / dscr / 12 - retained), rate, months_count))
        if revenue_multiplier is not None and revenue is not None:
            capacity = min(capacity, revenue * revenue_multiplier - ((balances or 0) if balance_treatment == "subtract" else 0))
        net = _net(request, fee, fixed_fee, configuration)
        rows.append({"months": months_count, "rate": rate, "requested": request, "payment": round(monthly, 2),
                     "annual_cash_required": round(cash_required, 2) if cash_required is not None else None,
                     "annual_continuing_debt": round(retained * 12, 2) if retained is not None else None,
                     "dscr_required": dscr, "cash_available": annual if dscr is not None else None,
                     "dscr": round(annual / annual_debt, 2) if dscr is not None and annual is not None and annual_debt else None,
                     "cash_gap": round(max(0, cash_required - annual), 2) if cash_required is not None and annual is not None else None,
                     "capacity": round(capacity, 2) if capacity >= minimum else None,
                     "fee": round(request - net, 2), "net_proceeds": round(net, 2),
                     "total_interest": round(monthly * months_count - request, 2)})
    return rows


def allowed_tax_what_if(answers, forecast):
    review = answers.get("forecast_cpa_review")
    if not forecast["confirmed"] or not isinstance(review, dict):
        return None
    if review.get("confirmed_by_accountant") is not True or review.get("forecast_fingerprint") != forecast["fingerprint"]:
        return None
    reference = str(review.get("reference") or "").strip()
    basis = str(review.get("explanation") or "").strip()
    change = number(review.get("projected_profit_change"), negative=True)
    base = forecast["scenarios"]["base"]["profit"]
    if not reference or not basis or change is None or base is None:
        return None
    return {"reference": reference[:180], "explanation": basis[:900], "profit_change": change,
            "projected_profit": round(base + change, 2)}
