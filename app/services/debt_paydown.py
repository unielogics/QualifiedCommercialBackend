"""What each debt most likely stands at today.

A debt schedule is a photograph. The balance on a row is true on the day
someone wrote it down, and a little less true every day after: an advance
that pays every weekday is a month closer to zero a month later, and the
schedule still shows the old number. Each row already says how much is paid
and how often, so the balance can be carried forward from the day it was
stated to today. That is all this module does. Nothing here reads the
database or calls a model, and nothing here changes a figure a person gave:
the stated balance stays the record, and the estimate is shown beside it.

How a balance is carried forward
--------------------------------
* The clock starts at ``balance_as_of``: the day the balance on the row was
  last written (``dos_debts.balance_as_of``, stamped whenever the balance
  changes). A row with no such day is not estimated.
* Payments are counted from that day to today in the row's own rhythm:
  every weekday that is not a bank holiday, every seven days, every fourteen
  days, or once for each whole month.
* No payment is counted before the loan started. When the schedule's start
  date is after the day the balance was stated, the clock starts at the
  start date instead; when the start date has not come yet, nothing is
  counted and the balance is shown as stated.
* An advance (and any debt priced by a factor) owes a fixed total, so every
  payment comes off the balance in full.
* A loan with an interest rate is amortised payment by payment: the interest
  for the period comes off the payment first and the rest reduces the balance.
* A revolving balance (a line, a card, a floorplan, factoring) moves with use
  and is never estimated. Neither is a debt marked delinquent, because the
  payments cannot be assumed.

What it says about the whole file
---------------------------------
``outlook`` adds the rows up and raises the signals the desk looks for when a
file may be worth another look: an advance past halfway, a debt that should be
paid off by now, a debt about to finish, and balances that have fallen a good
way since they were stated. The thresholds are the three constants below.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

from app.services import debt_types

#: Raise this whenever the thresholds or the wording of a signal change. A reading
#: stores the version it was made under, and readings made under an older one are
#: taken again shortly after the next start instead of waiting for the weekly run.
RULES_VERSION = 3

#: An advance this far repaid is one most funders will refinance or renew.
ADVANCE_READY_PAID_PCT = 50.0
#: All the file's balances together, down by this share since they were stated.
BALANCE_DOWN_READY_PCT = 20.0
#: A debt that finishes within this many days is about to free its payment.
PAYOFF_SOON_DAYS = 60

ADVANCE = "advance"
AMORTIZING = "amortizing"

ESTIMATED = "estimated"
INTEREST_ONLY = "interest_only"
REVOLVING = "revolving"
DELINQUENT = "delinquent"
NEEDS_DATE = "needs_date"
NEEDS_PAYMENT = "needs_payment"
NEEDS_RATE = "needs_rate"
NO_BALANCE = "no_balance"
#: The schedule's start date for the loan has not come yet.
NOT_STARTED = "not_started"

READY = "ready"
SOON = "soon"
WATCH = "watch"
UNKNOWN = "unknown"

#: Balances that move with use. They are shown as stated and never carried forward.
REVOLVING_TYPES = frozenset({"line_of_credit", "credit_card", "floorplan", "invoice_factoring"})
#: How the system has spelled an advance over time, beside the schedule's own two.
_ADVANCE_WORDS = frozenset({*debt_types.ADVANCE_DEBT_TYPES, "merchant_cash_advance", "cash_advance", "advance"})

_PERIODS_PER_YEAR = {"daily": 252, "weekly": 52, "biweekly": 26, "monthly": 12}
#: Far enough for a thirty-year loan paid monthly and a five-year one paid daily.
_MAX_PAYMENTS = 12_000
_STATUS_WORDS = {
    REVOLVING: "A revolving balance moves with use, so it is shown as stated.",
    DELINQUENT: "Marked delinquent, so payments are not assumed.",
    NEEDS_DATE: "The day this balance was stated is not on file.",
    NEEDS_PAYMENT: "Needs a payment amount to be carried forward.",
    NEEDS_RATE: "Needs an interest rate to be carried forward.",
    NO_BALANCE: "No balance on file.",
    NOT_STARTED: "The start date on the schedule has not come yet, so no payment is counted. Check that date.",
}


# ---------------------------------------------------------------------------
# Reading a row
# ---------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _money(value: float) -> str:
    return f"${value:,.0f}"


def _words_for(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def debt_kind(row: Mapping[str, Any]) -> str:
    """advance, revolving or amortizing: how this row's balance falls."""
    raw = str(row.get("debt_type") or row.get("category") or "").strip().casefold()
    slug = debt_types.normalize_debt_type(raw)
    if raw in _ADVANCE_WORDS or slug in _ADVANCE_WORDS:
        return ADVANCE
    if slug in REVOLVING_TYPES:
        return REVOLVING
    rate, factor = _num(row.get("rate")), _num(row.get("factor_rate"))
    if factor is not None and factor > 0 and not rate:
        return ADVANCE  # priced by a factor: a fixed total is owed, whatever the row is called
    if not rate and str(row.get("payment_frequency") or "").strip().lower() in {"daily", "weekly"}:
        # Paid every day or every week with no interest rate: an advance in all but
        # name, which is also how the cockpit reads such a row.
        return ADVANCE
    return AMORTIZING


def _payment(row: Mapping[str, Any]) -> tuple[float | None, str]:
    """The amount of one payment and how often it is made."""
    native, frequency = _num(row.get("payment_amount")), str(row.get("payment_frequency") or "").strip().lower()
    if native is not None and native > 0 and frequency in _PERIODS_PER_YEAR:
        return native, frequency
    monthly = _num(row.get("monthly_payment"))
    return (monthly, "monthly") if monthly is not None and monthly > 0 else (None, "monthly")


# ---------------------------------------------------------------------------
# The calendar
# ---------------------------------------------------------------------------


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


@lru_cache(maxsize=64)
def bank_holidays(year: int) -> frozenset[date]:
    """The weekdays the banks are closed, so no daily payment is drawn.

    A holiday on a Sunday is kept on the Monday. One on a Saturday is not
    moved: the banks are open the Friday before.
    """
    fixed = [date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25)]
    days = {day + timedelta(days=1) if day.weekday() == 6 else day for day in fixed}
    days.update(
        {
            _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
            _nth_weekday(year, 2, 0, 3),  # Presidents' Day
            _last_weekday(year, 5, 0),  # Memorial Day
            _nth_weekday(year, 9, 0, 1),  # Labor Day
            _nth_weekday(year, 10, 0, 2),  # Columbus Day
            _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        }
    )
    return frozenset(day for day in days if day.weekday() < 5)


def _is_business_day(day: date) -> bool:
    return day.weekday() < 5 and day not in bank_holidays(day.year)


def payments_between(start: date, end: date, frequency: str) -> int:
    """Payments that came due after ``start``, up to and including ``end``."""
    if end <= start:
        return 0
    days = (end - start).days
    if frequency == "daily":
        return sum(1 for offset in range(1, days + 1) if _is_business_day(start + timedelta(days=offset)))
    if frequency == "weekly":
        return days // 7
    if frequency == "biweekly":
        return days // 14
    months = (end.year - start.year) * 12 + end.month - start.month - (1 if end.day < start.day else 0)
    return max(0, months)


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    following = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, min(day.day, (following - timedelta(days=1)).day))


def _date_after(start: date, payments: int, frequency: str) -> date:
    if frequency == "daily":
        day, left = start, payments
        while left > 0:
            day += timedelta(days=1)
            if _is_business_day(day):
                left -= 1
        return day
    if frequency == "weekly":
        return start + timedelta(days=7 * payments)
    if frequency == "biweekly":
        return start + timedelta(days=14 * payments)
    return _add_months(start, payments)


# ---------------------------------------------------------------------------
# One balance, carried forward
# ---------------------------------------------------------------------------


def _run(balance: float, payment: float, payments: int, *, per_period_rate: float) -> tuple[float, int]:
    """The balance after up to ``payments`` payments, and how many it took."""
    made = 0
    while made < payments and balance > 0.005:
        principal = payment - balance * per_period_rate
        if principal <= 0:
            break
        balance = max(0.0, balance - principal)
        made += 1
    return (0.0 if balance <= 0.005 else balance), made


def _paid_share(kind: str, original: float | None, factor: float | None, balance: float) -> tuple[float | None, str | None]:
    """How much of the whole debt is repaid: of the payback for an advance whose
    factor is known, otherwise of the amount first borrowed or funded."""
    if original is None or original <= 0:
        return None, None
    whole, basis = (original * factor, "payback") if kind == ADVANCE and factor and factor >= 1 else (original, "original")
    return round(min(100.0, max(0.0, (whole - balance) / whole * 100)), 1), basis


def _origination(
    row: Mapping[str, Any], kind: str, payment: float, frequency: str, stated: float, as_of: date
) -> dict[str, Any] | None:
    """Whether the stated balance is where the payments since origination would leave it."""
    started, original = _day(row.get("originated_on")), _num(row.get("original_amount"))
    if started is None or original is None or original <= 0 or started >= as_of:
        return None
    made = payments_between(started, as_of, frequency)
    rate, factor = _num(row.get("rate")), _num(row.get("factor_rate"))
    if kind == ADVANCE:
        if not factor or factor < 1:
            return None  # the total owed was never stated
        expected = max(0.0, original * factor - made * payment)
    elif rate is not None and rate >= 0:
        expected, _made = _run(original, payment, made, per_period_rate=rate / 100 / _PERIODS_PER_YEAR[frequency])
    else:
        return None
    gap = round(stated - expected, 2)
    allowed = max(original * 0.05, payment * _PERIODS_PER_YEAR[frequency] / 12)
    reading = "consistent" if abs(gap) <= allowed else "behind" if gap > 0 else "ahead"
    since = _words_for(started)
    words = {
        "consistent": None,
        # Said as a question for the desk, not a finding: a schedule a client filled in
        # is as likely to carry a wrong date or amount as the loan is to have changed.
        "behind": f"The balance is {_money(gap)} above what the payments since {since} would leave. "
        "It may have been deferred, renewed or modified, payments may have been missed, "
        "or the schedule's date or amount is off.",
        "ahead": f"The balance is {_money(-gap)} below what the payments since {since} would leave. "
        "Extra may have been paid, or the schedule's date, amount or payment is off.",
    }[reading]
    return {"expected_balance": round(expected, 2), "gap": gap, "reading": reading, "note": words}


def project(row: Mapping[str, Any], *, today: date) -> dict[str, Any]:
    """One row's balance carried forward to ``today``.

    Always answers, and always says why when it cannot estimate (``status`` and
    ``note``). ``balance`` is the estimate, or None when there is none; the
    stated balance is never changed.
    """
    stated = _num(row.get("balance") if row.get("balance") is not None else row.get("current_balance"))
    as_of = _day(row.get("balance_as_of"))
    kind = debt_kind(row)
    payment, frequency = _payment(row)
    original, factor, rate = _num(row.get("original_amount")), _num(row.get("factor_rate")), _num(row.get("rate"))
    maturity = _day(row.get("maturity_on") or row.get("maturity_date"))
    started = _day(row.get("originated_on"))
    out: dict[str, Any] = {
        "on": today.isoformat(),
        "as_of": as_of.isoformat() if as_of else None,
        "days": max(0, (today - as_of).days) if as_of else None,
        "kind": kind,
        "status": ESTIMATED,
        "stated_balance": stated,
        "balance": None,
        "payments": None,
        "payment": payment,
        "frequency": frequency if payment is not None else None,
        "paid_since": None,
        "paid_since_pct": None,
        "paid_pct": None,
        "paid_pct_basis": None,
        # True when the row's own origination facts contradict the share repaid: the
        # balance is well below what the payments since origination explain, so the
        # amount or the date behind the share is in doubt. The share is still shown.
        "paid_pct_doubtful": False,
        "payoff_on": None,
        "months_left": None,
        "paid_off": False,
        "matured": bool(maturity and maturity < today),
        "origination": None,
        "note": None,
    }

    def cannot(status: str) -> dict[str, Any]:
        out["status"], out["note"] = status, _STATUS_WORDS[status]
        if stated is not None and status not in {NO_BALANCE, REVOLVING, NOT_STARTED}:
            # Still worth saying how far along it was on the day it was stated.
            out["paid_pct"], out["paid_pct_basis"] = _paid_share(kind, original, factor, stated)
        return out

    if stated is None:
        return cannot(NO_BALANCE)
    if kind == REVOLVING:
        return cannot(REVOLVING)
    if str(row.get("payment_status") or "").strip().lower() == DELINQUENT:
        return cannot(DELINQUENT)
    if as_of is None:
        return cannot(NEEDS_DATE)
    if started is not None and started > today:
        # A loan cannot have been paid before it started. The date is a slip on the
        # schedule or the loan is still to come; either way nothing has been paid.
        return cannot(NOT_STARTED)
    if payment is None:
        return cannot(NEEDS_PAYMENT)
    if kind == AMORTIZING and rate is None:
        return cannot(NEEDS_RATE)

    per_period = 0.0 if kind == ADVANCE else (rate or 0.0) / 100 / _PERIODS_PER_YEAR[frequency]
    # No payment falls due before the loan started: a balance written down ahead of
    # the start date is the opening balance, and the clock runs from that date.
    clock = started if started is not None and started > as_of else as_of
    due = payments_between(clock, today, frequency)
    balance, made = _run(stated, payment, due, per_period_rate=per_period)
    if stated > 0.005 and payment <= stated * per_period:
        # Every payment goes to interest: the balance is not falling.
        out["status"] = INTEREST_ONLY
        out["note"] = "The payment only covers the interest, so the balance is not falling."
    balance = round(balance, 2)
    out.update(
        balance=balance,
        payments=made,
        paid_since=round(stated - balance, 2),
        paid_since_pct=round((stated - balance) / stated * 100, 1) if stated > 0 else None,
        paid_off=stated > 0 and balance <= 0,
    )
    out["paid_pct"], out["paid_pct_basis"] = _paid_share(kind, original, factor, balance)
    out["origination"] = _origination(row, kind, payment, frequency, stated, as_of)
    out["paid_pct_doubtful"] = bool(
        kind == ADVANCE and out["paid_pct"] is not None and (out["origination"] or {}).get("reading") == "ahead"
    )

    if out["status"] == ESTIMATED and balance > 0:
        _left, more = _run(balance, payment, _MAX_PAYMENTS, per_period_rate=per_period)
        if _left <= 0:
            # Payments fall due in step with the day the clock started,
            # so the last one is counted from there, not from today.
            finish = _date_after(clock, made + more, frequency)
            out["payoff_on"] = finish.isoformat()
            out["months_left"] = round((finish - today).days / 30.4375, 1)
    elif out["paid_off"]:
        # The day the last payment came due, counted from the day the clock started.
        out["payoff_on"] = _date_after(clock, made, frequency).isoformat()
        out["months_left"] = 0.0

    notes = [out["note"]] if out["note"] else []
    if clock != as_of:
        notes.append("Payments are counted from the start date on the schedule, which is after the day this balance was stated.")
    if out["paid_off"]:
        notes.append("Should be paid off by now. Confirm it with the client and take it off the schedule.")
    elif out["matured"]:
        notes.append("Past its maturity date: what is left may be due in full.")
    if row.get("mca_modified") is True:
        notes.append("The funder modified this advance, so check the payment still stands.")
    origin = out["origination"]
    if origin and origin["note"]:
        notes.append(origin["note"])
    out["note"] = " ".join(notes) or None
    return out


# ---------------------------------------------------------------------------
# The whole file
# ---------------------------------------------------------------------------


def _signal(key: str, row: Mapping[str, Any] | None, label: str, **extra: Any) -> dict[str, Any]:
    return {
        "key": key,
        "debt_id": str(row.get("id")) if row is not None and row.get("id") else None,
        "lender": (str(row.get("lender") or "").strip() or None) if row is not None else None,
        "label": label,
        **extra,
    }


def _reading(row: Mapping[str, Any], today: date) -> dict[str, Any]:
    """A row's reading for today: the one it already carries, or a fresh one."""
    carried = row.get("today")
    if isinstance(carried, dict) and carried.get("on") == today.isoformat() and "stated_balance" in carried:
        return carried
    return project(row, today=today)


def outlook(rows: Iterable[Mapping[str, Any]], *, today: date) -> dict[str, Any]:
    """Every debt on a file carried forward, added up, with what stands out.

    ``status`` is ``ready`` when the paydowns alone make the file worth another
    look (an advance past halfway, a debt that should be gone, balances well
    down), ``soon`` when a debt is about to finish, ``watch`` when the balances
    are tracked and nothing stands out yet, ``unknown`` when no row could be
    carried forward.
    """
    items = [(row, _reading(row, today)) for row in rows]
    stated_total = estimated_total = monthly_stated = monthly_freed = 0.0
    tracked = 0
    stamps: list[date] = []
    signals: list[dict[str, Any]] = []
    for row, today_row in items:
        stated = today_row["stated_balance"]
        if stated is None:
            continue
        estimate = today_row["balance"]
        stated_total += stated
        estimated_total += stated if estimate is None else estimate
        counted = row.get("count_in_dscr") is not False
        monthly = _num(row.get("monthly_payment"))
        if monthly is None and today_row["payment"] is not None:
            monthly = today_row["payment"] * _PERIODS_PER_YEAR[today_row["frequency"]] / 12
        if counted and monthly:
            monthly_stated += monthly
        if estimate is None:
            continue
        tracked += 1
        stamp = _day(today_row["as_of"])
        if stamp is not None:
            stamps.append(stamp)
        lender = str(row.get("lender") or "A debt").strip() or "A debt"
        if today_row["paid_off"]:
            if counted and monthly:
                monthly_freed += monthly
            freed = f": {_money(monthly)} a month of payments should have stopped" if counted and monthly else ""
            signals.append(_signal("paid_off", row, f"{lender} should be paid off by now{freed}", monthly=monthly))
            continue
        share = today_row["paid_pct"]
        # A share the row's own origination facts contradict is not raised: a file is not
        # put in front of the desk on a figure the schedule itself puts in doubt.
        if today_row["kind"] == ADVANCE and share is not None and share >= ADVANCE_READY_PAID_PCT and not today_row["paid_pct_doubtful"]:
            # Of the payback when the factor is known. Without one the share is of the
            # amount funded, which understates it, so the sentence says so.
            basis = today_row["paid_pct_basis"]
            of = "" if basis == "payback" else " (of the amount funded)"
            signals.append(_signal("advance_halfway", row, f"{lender} is about {share:.0f}% repaid{of}", paid_pct=share, basis=basis))
        finish = _day(today_row["payoff_on"])
        if finish is not None and (finish - today).days <= PAYOFF_SOON_DAYS:
            signals.append(_signal("payoff_soon", row, f"{lender} finishes around {_words_for(finish)}", payoff_on=finish.isoformat()))

    paid_since = round(stated_total - estimated_total, 2)
    paid_since_pct = round(paid_since / stated_total * 100, 1) if stated_total > 0 else None
    earliest = min(stamps) if stamps else None
    if paid_since_pct is not None and paid_since_pct >= BALANCE_DOWN_READY_PCT:
        since = f" since {_words_for(earliest)}" if earliest else ""
        signals.append(
            _signal("balance_down", None, f"Balances are down about {_money(paid_since)} ({paid_since_pct:.0f}%){since}", paid_since=paid_since)
        )

    keys = {signal["key"] for signal in signals}
    status = (
        UNKNOWN
        if not tracked
        else READY
        if keys & {"paid_off", "advance_halfway", "balance_down"}
        else SOON
        if "payoff_soon" in keys
        else WATCH
    )
    return {
        "on": today.isoformat(),
        "status": status,
        "debts": sum(1 for _row, today_row in items if today_row["stated_balance"] is not None),
        "tracked": tracked,
        "as_of_earliest": earliest.isoformat() if earliest else None,
        "as_of_latest": max(stamps).isoformat() if stamps else None,
        "stated_total": round(stated_total, 2),
        "estimated_total": round(estimated_total, 2),
        "paid_since": paid_since,
        "paid_since_pct": paid_since_pct,
        "monthly_stated": round(monthly_stated, 2),
        "monthly_freed": round(monthly_freed, 2),
        "signals": signals,
        "headline": headline(status, signals, tracked=tracked, paid_since=paid_since, earliest=earliest),
        "rows": {str(row.get("id")): today_row for row, today_row in items if row.get("id")},
    }


def headline(status: str, signals: list[dict[str, Any]], *, tracked: int, paid_since: float, earliest: date | None) -> str:
    """The outlook in one sentence, for a list of files."""
    if status == UNKNOWN:
        return "The balances cannot be carried forward yet: they need a payment and the day they were stated."
    if not signals:
        since = f" since {_words_for(earliest)}" if earliest else ""
        if paid_since >= 1:
            return f"Balances are down about {_money(paid_since)}{since}. Nothing stands out yet."
        return "Balances are as stated. Nothing stands out yet."
    order = {"paid_off": 0, "advance_halfway": 1, "balance_down": 2, "payoff_soon": 3}
    ranked = sorted(signals, key=lambda signal: order.get(signal["key"], 9))
    sentences = [signal["label"] for signal in ranked[:3]]
    more = len(ranked) - len(sentences)
    if more > 0:
        sentences.append(f"{more} more {'stands' if more == 1 else 'stand'} out on the file")
    return ". ".join(sentences) + "."
