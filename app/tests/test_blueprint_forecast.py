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
