import calendar
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.services.blueprint_evidence import bank_and_contact_suggestions


def source(months, profile_facts=None):
    file = SimpleNamespace(id=uuid4(), content_hash="bytes", file_name="Plaid report.pdf")
    analysis = SimpleNamespace(content_hash="bytes", status="completed", classification="bank_statement",
        analysis={"key_facts": {"source": "plaid_assets", "months": months}, "profile_facts": profile_facts or {}})
    return file, analysis


def recent():
    now = datetime.now(ZoneInfo("America/New_York"))
    index = now.year * 12 + now.month - 2
    return [f"{(index - n) // 12:04d}-{(index - n) % 12 + 1:02d}" for n in range(6)]


def month(period, bank="Source Bank", mask="1234", **changes):
    return {"month": period, "bank": bank, "account_last4": mask, "total_deposits_and_credits": 30000,
            "beginning_balance": 10000, "ending_balance": 15000, "nsf_or_overdraft_count": 0, "transaction_period_complete": True,
            "ending_balance_date": f"{period}-{calendar.monthrange(int(period[:4]), int(period[5:]))[1]:02d}", **changes}


def test_single_plaid_account_supplies_confirmable_bank_rows_not_income():
    data = bank_and_contact_suggestions([source([month(period) for period in recent()])], {})
    values = data["suggested_answers"]
    assert len(values["bank_months"]) == values["bank_statement_months"] == 6
    assert values["nsf_or_overdraft_count"] == 0
    assert values["bank_months"][0]["deposits"] == 30000
    assert all(key not in values for key in ("annual_revenue", "tax_income", "ebitda", "debts", "average_daily_balance"))
    assert data["sources"]["bank_months"]["requires_confirmation"] is True


def test_multiple_accounts_require_selection_and_never_sum_deposits():
    first = source([month(period) for period in recent()])
    second = source([month(period, mask="9999", total_deposits_and_credits=100000) for period in recent()])
    data = bank_and_contact_suggestions([first, second], {})
    assert data["bank_account_selection_required"] and data["suggested_answers"] == {}
    chosen = data["bank_accounts"][0]["key"]
    selected = bank_and_contact_suggestions([first, second], {"bank_account_key": chosen})
    assert selected["suggested_answers"]["bank_months"][0]["deposits"] == 30000


def test_duplicate_account_month_with_conflicting_totals_is_withheld():
    first = source([month(recent()[0])])
    conflicting = source([month(recent()[0], total_deposits_and_credits=90000)])
    data = bank_and_contact_suggestions([first, conflicting], {})
    assert data["bank_conflicts"] and data["suggested_answers"] == {}


def test_unknown_account_and_stale_periods_cannot_establish_current_coverage():
    unknown = bank_and_contact_suggestions([source([month(recent()[0], mask="")])], {})
    assert unknown["suggested_answers"] == {}
    stale = bank_and_contact_suggestions([source([month("2020-01")])], {})
    assert "bank_statement_months" not in stale["suggested_answers"]
    assert "nsf_or_overdraft_count" not in stale["suggested_answers"]


def test_missing_nsf_does_not_become_zero_and_contact_fields_are_separate():
    file = source([month(period, nsf_or_overdraft_count=None) for period in recent()],
                  {"legal_entity_name": {"value": "Example Business"}, "email": {"value": "owner@example.com"}})
    data = bank_and_contact_suggestions([file], {})
    assert "nsf_or_overdraft_count" not in data["suggested_answers"]
    assert data["contact_suggestions"]["business_name"] == "Example Business"
    assert "email" not in data["suggested_answers"]
    assert data["contact_sources"]["email"]["requires_confirmation"]



def test_plaid_partial_daily_history_never_supplies_a_full_month_daily_balance():
    period = recent()[0]
    data = bank_and_contact_suggestions([source([month(period, average_ledger_balance=1000,
        balance_days_observed=3, negative_balance_dates=[])])], {})
    row = data["suggested_answers"]["bank_months"][0]
    assert row["complete_month"] is True
    assert row["average_daily_balance"] is None and row["negative_balance_days"] is None


def test_statement_bank_metrics_preserve_unknowns_and_confirmable_zero_counts():
    file, analysis = source([month(recent()[0], total_withdrawals_and_debits=12000,
        average_daily_balance=2000, negative_balance_dates=[], eligible_business_deposits=25000)])
    analysis.analysis["key_facts"]["source"] = "statement"
    result = bank_and_contact_suggestions([(file, analysis)], {})["suggested_answers"]["bank_months"][0]
    assert result["withdrawals"] == 12000 and result["average_daily_balance"] == 2000
    assert result["negative_balance_days"] == 0 and result["eligible_deposits"] == 25000


def test_plaid_deposit_coverage_is_independent_of_selected_daily_balance_checks():
    from datetime import date

    from app.services.blueprint_bank_metrics import bank_metrics

    periods = recent()[:3]
    raw = [month(period, average_ledger_balance=1000, balance_days_observed=3,
                 negative_balance_dates=[], eligible_deposits=25000, ending_balance_date=period + "-15")
           for period in periods]
    rows = bank_and_contact_suggestions([source(raw)], {})["suggested_answers"]["bank_months"]
    now = datetime.now(ZoneInfo("America/New_York"))
    metrics, missing = bank_metrics({"bank_months": rows}, 3, today=date(now.year, now.month, 1))
    assert not missing and metrics["average_monthly_deposits"] == 30000
    assert metrics["annualized_eligible_deposits"] == 300000
    assert "average_daily_balance" not in metrics and "negative_balance_days" not in metrics
    assert "average_ending_balance" not in metrics


def test_plaid_unconfirmed_transaction_coverage_cannot_power_deposit_range():
    period = recent()[0]
    raw = month(period, transaction_period_complete=False, balance_days_observed=31)
    row = bank_and_contact_suggestions([source([raw])], {})["suggested_answers"]["bank_months"][0]
    assert row["complete_month"] is False
