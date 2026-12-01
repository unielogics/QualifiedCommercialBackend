"""A debt's balance carried forward from the day it was stated to today.

The schedule keeps what a person wrote down. These tests pin how
``services/debt_paydown.py`` reads on from there: how payments are counted in
each rhythm, how an advance and an interest-bearing loan fall differently,
which debts are never estimated, and what makes a file stand out. Every
lender here is made up.
"""

from __future__ import annotations

from datetime import date

import pytest

from app.services import debt_paydown as paydown

TODAY = date(2026, 12, 1)


def _advance(**changes):
    row = {
        "id": "a1",
        "lender": "Sample Funding",
        "category": "mca",
        "balance": 60_000,
        "balance_as_of": date(2026, 9, 1),
        "original_amount": 100_000,
        "factor_rate": 1.4,
        "payment_amount": 500,
        "payment_frequency": "daily",
        "count_in_dscr": True,
    }
    row.update(changes)
    return row


def _loan(**changes):
    row = {
        "id": "l1",
        "lender": "Example Bank",
        "category": "term_loan",
        "balance": 120_000,
        "balance_as_of": date(2026, 6, 1),
        "original_amount": 200_000,
        "rate": 9.0,
        "monthly_payment": 4_151.67,
        "count_in_dscr": True,
    }
    row.update(changes)
    return row


# ── counting payments ───────────────────────────────────────────────────────


def test_a_daily_payment_is_drawn_on_weekdays_that_are_not_bank_holidays():
    # Mon Nov 23 to Mon Nov 30, 2026: Tue, Wed, Fri and the next Monday. Thanksgiving is skipped.
    assert paydown.payments_between(date(2026, 11, 23), date(2026, 11, 30), "daily") == 4
    assert date(2026, 11, 26) in paydown.bank_holidays(2026)


def test_a_holiday_on_a_sunday_is_kept_on_the_monday_and_one_on_a_saturday_is_not_moved():
    assert date(2027, 7, 5) in paydown.bank_holidays(2027)  # July 4, 2027 is a Sunday
    assert date(2026, 7, 3) not in paydown.bank_holidays(2026)  # July 4, 2026 is a Saturday
    assert all(day.weekday() < 5 for day in paydown.bank_holidays(2026))


@pytest.mark.parametrize(
    ("start", "end", "frequency", "expected"),
    [
        (date(2026, 9, 1), date(2026, 9, 1), "weekly", 0),
        (date(2026, 9, 1), date(2026, 9, 7), "weekly", 0),
        (date(2026, 9, 1), date(2026, 9, 8), "weekly", 1),
        (date(2026, 9, 1), date(2026, 9, 29), "biweekly", 2),
        (date(2026, 9, 15), date(2026, 12, 14), "monthly", 2),
        (date(2026, 9, 15), date(2026, 12, 15), "monthly", 3),
        (date(2026, 12, 1), date(2026, 9, 1), "monthly", 0),
    ],
)
def test_payments_are_counted_in_the_rows_own_rhythm(start, end, frequency, expected):
    assert paydown.payments_between(start, end, frequency) == expected


# ── an advance ──────────────────────────────────────────────────────────────


def test_every_payment_on_an_advance_comes_off_the_balance():
    today = paydown.project(_advance(), today=TODAY)
    due = paydown.payments_between(date(2026, 9, 1), TODAY, "daily")
    assert today["status"] == paydown.ESTIMATED and today["kind"] == paydown.ADVANCE
    assert today["payments"] == due
    assert today["balance"] == 60_000 - due * 500
    assert today["paid_since"] == due * 500
    assert today["stated_balance"] == 60_000  # what the person wrote is never changed


def test_an_advance_is_measured_against_its_payback_when_the_factor_is_known():
    today = paydown.project(_advance(), today=TODAY)
    payback = 100_000 * 1.4
    assert today["paid_pct_basis"] == "payback"
    assert today["paid_pct"] == round((payback - today["balance"]) / payback * 100, 1)


def test_without_a_factor_an_advance_is_measured_against_the_amount_funded():
    today = paydown.project(_advance(factor_rate=None), today=TODAY)
    assert today["paid_pct_basis"] == "original"
    assert today["paid_pct"] == round((100_000 - today["balance"]) / 100_000 * 100, 1)


def test_an_advance_that_has_run_out_is_paid_off_and_says_when():
    today = paydown.project(_advance(balance=10_000), today=TODAY)
    assert today["balance"] == 0 and today["paid_off"] is True
    assert today["payments"] == 20  # only the payments it took, not every one since
    assert today["payoff_on"] == "2026-09-30"  # twenty bank days after Sep 1 (Labor Day skipped)
    assert "paid off by now" in today["note"]


def test_a_weekly_advance_falls_once_every_seven_days():
    row = _advance(payment_amount=2_000, payment_frequency="weekly")
    today = paydown.project(row, today=TODAY)
    assert today["payments"] == 13 and today["balance"] == 60_000 - 13 * 2_000


def test_the_payoff_date_is_the_day_the_last_payment_comes_due():
    today = paydown.project(_advance(balance=31_000 + 500 * 5, balance_as_of=TODAY), today=TODAY)
    assert today["payments"] == 0 and today["balance"] == 33_500
    # 67 payments left, counted in bank days from today.
    assert today["payoff_on"] == paydown._date_after(TODAY, 67, "daily").isoformat()
    assert today["months_left"] > 3


def test_a_debt_priced_by_a_factor_falls_like_an_advance_whatever_it_is_called():
    row = _loan(category="term_loan", rate=None, factor_rate=1.25, monthly_payment=5_000)
    today = paydown.project(row, today=TODAY)
    assert today["kind"] == paydown.ADVANCE
    assert today["balance"] == 120_000 - 6 * 5_000


def test_a_debt_paid_daily_with_no_rate_is_read_as_an_advance():
    row = _advance(category="loan", factor_rate=None)
    today = paydown.project(row, today=TODAY)
    assert today["kind"] == paydown.ADVANCE and today["status"] == paydown.ESTIMATED
    # With a rate it is a loan again, however often it is paid.
    assert paydown.debt_kind(_advance(category="loan", factor_rate=None, rate=18)) == paydown.AMORTIZING


# ── a loan with an interest rate ────────────────────────────────────────────


def test_interest_comes_off_each_loan_payment_before_the_balance_falls():
    today = paydown.project(_loan(), today=TODAY)
    balance = 120_000.0
    for _ in range(6):
        balance -= 4_151.67 - balance * 0.09 / 12
    assert today["kind"] == paydown.AMORTIZING and today["payments"] == 6
    assert today["balance"] == round(balance, 2)
    assert today["paid_pct"] == round((200_000 - balance) / 200_000 * 100, 1)
    assert today["paid_pct_basis"] == "original"


def test_a_loan_at_no_interest_falls_by_the_whole_payment():
    today = paydown.project(_loan(rate=0, monthly_payment=1_000), today=TODAY)
    assert today["balance"] == 114_000


def test_a_payment_that_only_covers_interest_leaves_the_balance_where_it_was():
    today = paydown.project(_loan(monthly_payment=900), today=TODAY)  # 120,000 at 9% is 900 a month
    assert today["status"] == paydown.INTEREST_ONLY
    assert today["balance"] == 120_000 and today["paid_since"] == 0
    assert today["payoff_on"] is None and "only covers the interest" in today["note"]


def test_a_loan_past_its_maturity_says_the_rest_may_be_due():
    today = paydown.project(_loan(maturity_on="2026-10-01"), today=TODAY)
    assert today["matured"] is True and "maturity" in today["note"]


# ── what is never estimated ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"category": "line_of_credit"}, paydown.REVOLVING),
        ({"category": "credit_card"}, paydown.REVOLVING),
        ({"category": "Floorplan"}, paydown.REVOLVING),
        ({"payment_status": "delinquent"}, paydown.DELINQUENT),
        ({"balance_as_of": None}, paydown.NEEDS_DATE),
        ({"monthly_payment": None}, paydown.NEEDS_PAYMENT),
        ({"rate": None}, paydown.NEEDS_RATE),
        ({"balance": None}, paydown.NO_BALANCE),
    ],
)
def test_some_balances_are_shown_as_stated_and_say_why(changes, status):
    today = paydown.project(_loan(**changes), today=TODAY)
    assert today["status"] == status
    assert today["balance"] is None and today["note"]


def test_a_loan_whose_start_date_has_not_come_yet_is_shown_as_stated():
    # The schedule says the advance starts tomorrow: a slip, or a loan still to come.
    # Either way nothing has been paid, so nothing is counted and no share is claimed.
    today = paydown.project(_advance(originated_on=date(2026, 12, 2)), today=TODAY)
    assert today["status"] == paydown.NOT_STARTED
    assert today["balance"] is None and today["payments"] is None and today["paid_pct"] is None
    assert today["stated_balance"] == 60_000
    assert today["note"] == "The start date on the schedule has not come yet, so no payment is counted. Check that date."
    # The day it starts, it is carried forward like any other (no payment has come due yet).
    starting = paydown.project(_advance(originated_on=TODAY), today=TODAY)
    assert starting["status"] == paydown.ESTIMATED and starting["balance"] == 60_000


def test_no_payment_is_counted_before_the_loan_started():
    # The balance was written down on Sep 1 and the schedule says the advance started on Nov 2:
    # the figure is the opening balance, and payments run from Nov 2, not from Sep 1.
    since_start = paydown.payments_between(date(2026, 11, 2), TODAY, "daily")
    since_stated = paydown.payments_between(date(2026, 9, 1), TODAY, "daily")
    assert 0 < since_start < since_stated
    today = paydown.project(_advance(originated_on=date(2026, 11, 2)), today=TODAY)
    assert today["status"] == paydown.ESTIMATED and today["as_of"] == "2026-09-01"
    assert today["payments"] == since_start
    assert today["balance"] == 60_000 - since_start * 500
    assert "Payments are counted from the start date on the schedule" in today["note"]
    # The last payment is counted from the start date too.
    whole = paydown.project(_advance(originated_on=date(2026, 11, 2), balance=500 * (since_start + 5)), today=TODAY)
    assert whole["payoff_on"] == paydown.project(_advance(balance_as_of=date(2026, 11, 2), balance=500 * (since_start + 5)), today=TODAY)["payoff_on"]
    # A start date on or before the day the balance was stated changes nothing.
    usual = paydown.project(_advance(originated_on=date(2026, 3, 2)), today=TODAY)
    assert usual["payments"] == since_stated and "start date" not in (usual["note"] or "")


def test_a_loan_that_has_not_started_is_not_counted_as_tracked():
    view = paydown.outlook([_advance(originated_on=date(2026, 12, 2))], today=TODAY)
    assert view["status"] == paydown.UNKNOWN and view["signals"] == []
    assert view["tracked"] == 0 and view["stated_total"] == view["estimated_total"] == 60_000


def test_a_balance_stated_today_has_not_moved():
    today = paydown.project(_advance(balance_as_of=TODAY), today=TODAY)
    assert today["balance"] == 60_000 and today["payments"] == 0 and today["days"] == 0


def test_a_date_in_the_future_is_read_as_today():
    today = paydown.project(_advance(balance_as_of=date(2026, 12, 9)), today=TODAY)
    assert today["balance"] == 60_000 and today["days"] == 0


def test_the_day_can_arrive_as_text_or_as_a_timestamp():
    as_text = paydown.project(_advance(balance_as_of="2026-09-01"), today=TODAY)
    assert as_text["balance"] == paydown.project(_advance(), today=TODAY)["balance"]


# ── origination ─────────────────────────────────────────────────────────────


def test_a_balance_that_matches_the_payments_since_origination_says_nothing():
    started = date(2026, 3, 2)
    made = paydown.payments_between(started, date(2026, 9, 1), "daily")
    row = _advance(originated_on=started, balance=140_000 - made * 500)
    origin = paydown.project(row, today=TODAY)["origination"]
    assert origin["reading"] == "consistent" and origin["note"] is None


def test_a_balance_well_above_what_the_payments_would_leave_is_called_out():
    row = _advance(originated_on=date(2026, 1, 5), balance=110_000)
    today = paydown.project(row, today=TODAY)
    assert today["origination"]["reading"] == "behind"
    assert "deferred, renewed or modified" in today["note"] and "schedule's date or amount is off" in today["note"]


def test_a_balance_well_below_what_the_payments_would_leave_is_called_out_too():
    row = _loan(originated_on=date(2026, 1, 1), balance=120_000)
    today = paydown.project(row, today=TODAY)
    assert today["origination"]["reading"] == "ahead"
    assert "Extra may have been paid" in today["note"]


def test_a_share_repaid_that_the_origination_facts_contradict_is_not_a_signal():
    # Funded a month before it was stated, yet already most of the way down: the amount or the date is off.
    doubtful = _advance(originated_on=date(2026, 8, 3), balance=30_000)
    today = paydown.project(doubtful, today=TODAY)
    assert today["origination"]["reading"] == "ahead"
    assert today["paid_pct"] > 50 and today["paid_pct_doubtful"] is True
    result = paydown.outlook([doubtful, _loan()], today=TODAY)
    assert "advance_halfway" not in {signal["key"] for signal in result["signals"]}
    # The same advance with facts that agree is raised.
    made = paydown.payments_between(date(2026, 3, 2), date(2026, 9, 1), "daily")
    sound = _advance(originated_on=date(2026, 3, 2), balance=140_000 - made * 500)
    assert paydown.project(sound, today=TODAY)["paid_pct_doubtful"] is False
    assert "advance_halfway" in {signal["key"] for signal in paydown.outlook([sound], today=TODAY)["signals"]}


def test_an_advance_with_no_factor_has_no_origination_reading():
    assert paydown.project(_advance(originated_on=date(2026, 3, 2), factor_rate=None), today=TODAY)["origination"] is None


# ── the whole file ──────────────────────────────────────────────────────────


def test_an_advance_past_halfway_makes_the_file_ready():
    result = paydown.outlook([_advance()], today=TODAY)
    assert result["status"] == paydown.READY
    assert [signal["key"] for signal in result["signals"]][0] == "advance_halfway"
    assert "Sample Funding" in result["headline"]


def test_an_advance_measured_against_the_amount_funded_says_so():
    known = paydown.outlook([_advance()], today=TODAY)["signals"][0]
    assert known["label"].startswith("Sample Funding is about ") and known["label"].endswith("% repaid")
    assert known["basis"] == "payback"
    unknown = paydown.outlook([_advance(factor_rate=None)], today=TODAY)["signals"][0]
    assert unknown["label"].endswith("% repaid (of the amount funded)") and unknown["basis"] == "original"


def test_a_debt_that_should_be_gone_frees_its_payment():
    row = _advance(balance=10_000, monthly_payment=10_500)
    result = paydown.outlook([row, _loan()], today=TODAY)
    assert result["status"] == paydown.READY
    assert result["monthly_freed"] == 10_500
    assert result["signals"][0]["key"] == "paid_off"
    assert "$10,500 a month" in result["signals"][0]["label"]


def test_balances_well_down_since_they_were_stated_make_the_file_ready():
    row = _loan(rate=0, monthly_payment=5_000, original_amount=None)
    result = paydown.outlook([row], today=TODAY)
    assert result["paid_since"] == 30_000 and result["paid_since_pct"] == 25.0
    assert result["status"] == paydown.READY
    assert result["signals"][-1]["key"] == "balance_down"
    assert "since Jun 1, 2026" in result["headline"]


def test_a_debt_about_to_finish_is_soon_not_ready():
    row = _loan(balance=10_000, rate=0, monthly_payment=600, original_amount=None, balance_as_of=date(2026, 9, 1))
    # 10,000 less three payments is 8,200: down 18%, under the line, and far from finishing.
    assert paydown.outlook([row], today=TODAY)["status"] == paydown.WATCH
    closing = _loan(balance=100_000, rate=0, monthly_payment=9_500, original_amount=None, balance_as_of=date(2026, 11, 1))
    result = paydown.outlook([closing], today=date(2026, 11, 30))
    assert result["status"] == paydown.WATCH  # ten months left
    nearly = _loan(balance=10_000, rate=0, monthly_payment=9_000, original_amount=None, balance_as_of=date(2026, 11, 1))
    result = paydown.outlook([nearly], today=date(2026, 11, 30))
    assert result["status"] == paydown.SOON and result["signals"][0]["key"] == "payoff_soon"
    # Two payments from the day it was stated: Dec 1, then Jan 1.
    assert result["rows"]["l1"]["payoff_on"] == "2027-01-01"


def test_a_file_whose_balances_cannot_be_carried_forward_is_unknown():
    result = paydown.outlook([_loan(balance_as_of=None), _loan(category="credit_card")], today=TODAY)
    assert result["status"] == paydown.UNKNOWN and result["tracked"] == 0
    assert result["stated_total"] == result["estimated_total"] == 240_000


def test_totals_keep_the_stated_balance_for_a_debt_that_is_not_estimated():
    result = paydown.outlook([_advance(), _loan(category="line_of_credit")], today=TODAY)
    advance = result["rows"]["a1"]
    assert result["stated_total"] == 180_000
    assert result["estimated_total"] == advance["balance"] + 120_000
    assert result["as_of_earliest"] == "2026-09-01"


def test_the_headline_is_whole_sentences_with_what_matters_most_first():
    gone = _advance(id="gone", lender="Example Capital", balance=10_000, monthly_payment=10_500)
    result = paydown.outlook([_advance(), gone], today=TODAY)
    first, second, third = result["headline"].rstrip(".").split(". ")
    assert first == "Example Capital should be paid off by now: $10,500 a month of payments should have stopped"
    assert second.startswith("Sample Funding is about ") and second.endswith("% repaid")
    assert third.startswith("Balances are down about ")
    many = [_advance(id=f"a{index}", lender=f"Sample Funder {index}") for index in range(5)]
    assert paydown.outlook(many, today=TODAY)["headline"].endswith(". 3 more stand out on the file.")
    assert paydown.outlook(many[:3], today=TODAY)["headline"].endswith(". 1 more stands out on the file.")


def test_a_debt_left_out_of_coverage_frees_no_payment():
    row = _advance(balance=10_000, monthly_payment=10_500, count_in_dscr=False)
    result = paydown.outlook([row], today=TODAY)
    assert result["monthly_freed"] == 0 and result["monthly_stated"] == 0
    assert "a month" not in result["signals"][0]["label"]


def test_the_outlook_never_changes_the_rows_it_reads():
    row = _advance()
    before = dict(row)
    paydown.outlook([row], today=TODAY)
    assert row == before


def test_the_thresholds_are_the_ones_the_desk_was_told():
    assert (paydown.ADVANCE_READY_PAID_PCT, paydown.BALANCE_DOWN_READY_PCT, paydown.PAYOFF_SOON_DAYS) == (50.0, 20.0, 60)
