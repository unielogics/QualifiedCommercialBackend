"""Program-selected bank metrics; raw deposits never become tax earnings."""
from __future__ import annotations

import calendar
import re
from datetime import date

from app.services.funding_resource_calculations import number as financial_number

BANK_METRIC_LABELS = {
    "average_monthly_deposits": "average monthly deposits",
    "annualized_eligible_deposits": "annualized eligible business deposits",
    "average_monthly_withdrawals": "average monthly withdrawals",
    "average_daily_balance": "average daily balance",
    "negative_balance_days": "negative-balance days",
    "nsf_or_overdraft_count": "NSF / overdraft events",
    "average_ending_balance": "average ending balance",
}


def number(value, *, negative=False):
    try:
        return financial_number(value, negative=negative)
    except ValueError:
        return None


def bank_metrics(answers: dict, months: int | None, *, today: date) -> tuple[dict, list[str]]:
    """Use the latest consecutive closed calendar months of one confirmed account.

    Unknown figures stay unknown. A zero exclusion or event count must be explicit.
    Month-level daily balances are weighted by calendar days, never ending balances.
    """
    if months is None:
        return {}, ["The program's bank lookback period is not configured."]
    source = answers.get("bank_months")
    if not isinstance(source, list) or len(source) > 60:
        return {}, [f"Confirm {months} consecutive completed bank-statement months for one operating account."]
    rows: dict[str, dict] = {}
    duplicates: set[str] = set()
    for row in source:
        if not isinstance(row, dict) or not isinstance(row.get("month"), str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", row["month"]):
            continue
        key = row["month"]
        if key in rows:
            duplicates.add(key)
        rows[key] = row
    end = today.year * 12 + today.month - 2
    expected = [f"{(end-i)//12:04d}-{(end-i)%12+1:02d}" for i in range(months)]
    if any(key not in rows or key in duplicates for key in expected):
        return {}, [f"Confirm {months} consecutive completed bank-statement months ending with {expected[0]}; resolve duplicate months first."]
    selected = [rows[key] for key in expected]
    if any(row.get("complete_month") is False for row in selected):
        return {}, ["The bank source has an incomplete calendar month. Add complete statements or confirm the corrected full-month figures before using this period."]

    def values(key, *, signed=False, counts=False):
        output = [number(row.get(key), negative=signed) for row in selected]
        if any(value is None for value in output):
            return None
        if counts and any(value != int(value) for value in output):
            return None
        return output

    result: dict = {"months": months, "period_start": expected[-1], "period_end": expected[0]}
    for source_key, target in (("deposits", "average_monthly_deposits"), ("withdrawals", "average_monthly_withdrawals"),
                               ("ending_balance", "average_ending_balance")):
        amounts = values(source_key, signed=source_key == "ending_balance")
        if amounts is not None:
            result[target] = sum(amounts) / months
    for source_key, target in (("negative_balance_days", "negative_balance_days"), ("nsf_count", "nsf_or_overdraft_count")):
        amounts = values(source_key, counts=True)
        if amounts is not None:
            if source_key != "negative_balance_days" or all(value <= calendar.monthrange(int(key[:4]), int(key[5:]))[1] for key, value in zip(expected, amounts, strict=True)):
                result[target] = sum(amounts)
    daily = values("average_daily_balance", signed=True)
    days = [calendar.monthrange(int(key[:4]), int(key[5:]))[1] for key in expected]
    if daily is not None:
        result["average_daily_balance"] = sum(value * count for value, count in zip(daily, days, strict=True)) / sum(days)
    eligible = []
    for row in selected:
        total = number(row.get("deposits"))
        adjusted = number(row.get("eligible_deposits"))
        excluded = number(row.get("excluded_deposits"))
        if adjusted is None and total is not None and excluded is not None and excluded <= total:
            adjusted = total - excluded
        if (adjusted is None or (total is not None and adjusted > total)
                or total is not None and excluded is not None and adjusted is not None and abs(total - excluded - adjusted) > 0.01):
            break
        eligible.append(adjusted)
    if len(eligible) == months:
        result["annualized_eligible_deposits"] = sum(eligible) / months * 12
    return result, []
