from datetime import date

from app.services.blueprint_forecast import forecast_preview, projected_answers


def sample():
    return {"tax_year": 2025, "period_months": 12, "forecast_calendar_year_confirmed": True,
            "annual_revenue": 720000, "cost_of_goods_sold": 288000, "tax_income": 75000,
            "interest": 10000, "depreciation": 12000, "amortization": 3000,
            "forecast_drivers": {"earlier_sales_growth_pct": 10, "earlier_expense_growth_pct": 5,
                                 "remaining_monthly_expenses": 30000},
            "bank_months": [{"month": f"2026-{month:02d}", "complete_month": True,
                             "deposits": 100000, "excluded_deposits": 25000,
                             "cost_of_goods_sold_cash": 30000, "operating_expenses_cash": 30000}
                            for month in (9, 10, 11)]}


def test_reference_forecast_and_revisioned_confirmation():
    as_of = date(2026, 12, 9)
    data = sample()
    draft = forecast_preview(data, today=as_of)
    assert draft["scenarios"]["base"] == {
        "revenue": 828000, "cost_of_goods_sold": 331200, "gross_profit": 496800,
        "operating_expenses": 352400, "ebitda": 144400, "interest": 10000,
        "depreciation": 12000, "amortization": 3000, "profit": 119400,
    }
    assert projected_answers(data, draft) is None
    data["forecast_confirmed_fingerprint"] = draft["fingerprint"]
    confirmed = forecast_preview(data, today=as_of)
    assert projected_answers(data, confirmed)["tax_income"] == 119400
    data["forecast_monthly_actuals"] = {"2026-01": {"revenue": 70000, "cost_of_goods_sold": 28000,
                                                    "operating_expenses": 29000}}
    revised = forecast_preview(data, today=as_of)
    assert revised["monthly"][0]["source"] == "books"
    assert revised["scenarios"]["base"]["revenue"] == 832000
    assert not revised["confirmed"]


def test_insufficient_history_and_unknown_costs_hold_the_forecast():
    data = sample()
    data["bank_months"].pop()
    insufficient = forecast_preview(data, today=date(2026, 12, 9))
    assert insufficient["scenarios"]["base"]["revenue"] is None
    assert "bank_history_or_books" in insufficient["missing"]
    assert not insufficient["ready_for_review"]


def test_stale_filing_cannot_confirm_a_current_forecast_even_with_historical_bank_data():
    data = sample()
    data["tax_year"] = 2024
    for month in data["bank_months"]:
        month["month"] = month["month"].replace("2026-", "2025-")
    today = date(2026, 12, 9)
    draft = forecast_preview(data, today=today)
    data["forecast_confirmed_fingerprint"] = draft["fingerprint"]
    assert draft["period"] == ["2026-01", "2026-12"]
    assert draft["filed_year"] == 2024
    assert "filed_period" in draft["missing"]
    assert projected_answers(data, forecast_preview(data, today=today)) is None


def test_closes_only_complete_months_with_reconciled_receipts_and_reviewed_costs():
    data = sample()
    today = date(2026, 12, 9)
    data["bank_months"].extend([
        {"month": "2026-12", "complete_month": True, "eligible_deposits": 900_000},
        {"month": "2027-01", "complete_month": True, "eligible_deposits": 900_000},
    ])
    draft = forecast_preview(data, today=today)
    assert draft["bank_months"] == 3
    assert draft["assumptions"]["remaining_monthly_sales"] == 75_000
    assert draft["monthly"][-1]["source"] == "remaining_forecast"
    data["bank_months"][0]["eligible_deposits"] = 95_000  # Does not reconcile to deposits less exclusions.
    incomplete_bank = forecast_preview(data, today=today)
    assert "bank_history_or_books" in incomplete_bank["missing"]
    assert not incomplete_bank["ready_for_review"]

    data["bank_months"][0].pop("eligible_deposits")
    data["forecast_drivers"]["annual_interest"] = None
    incomplete_costs = forecast_preview(data, today=today)
    assert "expense_assumptions" in incomplete_costs["missing"]
    data["forecast_confirmed_fingerprint"] = incomplete_costs["fingerprint"]
    assert projected_answers(data, forecast_preview(data, today=today)) is None


def test_next_fiscal_period_can_span_calendar_years_if_it_is_current():
    data = sample()
    evidence = {"tax_evidence": {"status": "ready", "period_start": "2025-07-01", "period_end": "2026-06-30"}}
    draft = forecast_preview(data, evidence, today=date(2026, 12, 9))
    assert draft["period"] == ["2026-07", "2027-06"]
    assert draft["year"] == 2027
    assert draft["ready_for_review"]
