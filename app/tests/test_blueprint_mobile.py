from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import fitz
import pytest
from fastapi import HTTPException

from app.services import blueprint_verification as verification
from app.services.blueprint_forecast import (
    evaluate_business_age_band,
    forecast_preview,
    loan_goal_table,
    post_funding_plan,
)
from app.services.blueprint_mobile import assessable_answers, evidence_progress
from app.services.blueprint_pdf import render_blueprint_pdf
from app.tests.test_blueprint_forecast import sample


def test_goal_comparison_uses_each_published_term_without_joining_programs():
    rows = loan_goal_table(250000, 25000, 300000, (24, 120), 12, 1500, 114400, 1.25,
                           None, None, None, "none", SimpleNamespace(fee_treatment="none"), 0, 0)
    assert [row["months"] for row in rows] == [24, 60, 120]
    assert [row["dscr"] for row in rows] == [0.72, 1.35, 1.87]
    assert round(rows[0]["cash_gap"]) == 84626
    assert round(rows[0]["capacity"]) == 130151


def test_business_age_band_is_known_only_when_complete_band_satisfies_rule():
    rules = {"fit": {"field": "business_age_years", "op": "gte", "value": 3}}
    assert evaluate_business_age_band(rules, {}, "2_to_4")[1]
    result, pending = evaluate_business_age_band(rules, {}, "5_plus")
    assert result.state == "pass"
    assert not pending


def test_mobile_requires_three_complete_plaid_months_and_never_takes_manual_bank_values():
    intake = SimpleNamespace(intake_state={"experience_mode": "blueprint", "blueprint": {"mobile": True}})
    answers = {"bank_months": [{"month": "2026-01", "deposits": 100000}]}
    evidence = {"bank_accounts": [{"key": "a", "label": "A · 1234", "plaid": True, "complete_months": 2}],
                "selected_bank_account_key": "a",
                "suggested_answers": {"bank_months": [{"month": f"2026-0{month}", "deposits": 20000, "complete_month": True}
                                                    for month in (7, 8, 9)]}}
    assert not evidence_progress(answers, evidence)["bank_ready"]
    assert "bank_months" not in assessable_answers(intake, answers, evidence)
    evidence["bank_accounts"][0]["complete_months"] = 3
    assert [row["deposits"] for row in assessable_answers(intake, answers, evidence)["bank_months"]] == [20000] * 3
    answers["bank_input_mode"] = "later"
    assert "bank_months" not in assessable_answers(intake, answers, evidence)


def test_mobile_tax_uses_the_uploaded_return_without_mixing_in_a_manual_draft():
    intake = SimpleNamespace(intake_state={"experience_mode": "blueprint", "blueprint": {"mobile": True}})
    answers = {"tax_input_mode": "upload", "tax_income": 85_000, "annual_revenue": 725_000, "operating_expenses": 400_000}
    processing = {"processing": True, "suggested_answers": {"tax_year": 2025, "tax_income": 90_000}}
    assert "tax_income" not in assessable_answers(intake, answers, processing)
    ready = {**processing, "tax_evidence": {"status": "ready"}, "selected_source_file_id": "return"}
    projected = assessable_answers(intake, answers, ready)
    assert projected["tax_income"] == 90_000
    assert "annual_revenue" not in projected
    assert "operating_expenses" not in projected
    assert assessable_answers(intake, {**answers, "tax_input_mode": "manual"}, ready)["tax_income"] == 85_000


@pytest.mark.asyncio
async def test_sms_code_consumed_once_and_new_number_requires_verification(monkeypatch):
    monkeypatch.setattr(verification, "_secret", lambda: b"fixture secret")
    intake = SimpleNamespace(id=uuid4(), phone="+12025550120", email="owner@example.invalid",
                             intake_state={"experience_mode": "blueprint", "blueprint": {"mobile": True}})
    now = datetime.now(UTC)
    verification._write(intake, {"sms": {"handle": "fixture-handle",
        "digest": verification._digest(intake.id, "sms", intake.phone, "fixture-handle", "312604"),
        "expires_at": (now + timedelta(minutes=10)).isoformat(), "attempts": 0}})
    with pytest.raises(HTTPException, match="Verify your mobile"):
        verification.require_sms(intake)
    await verification.verify(None, intake, "sms", "312604")
    verification.require_sms(intake)
    assert not verification.confirmed(intake, "email")
    with pytest.raises(HTTPException, match="expired"):
        await verification.verify(None, intake, "sms", "312604")
    intake.phone = "+12025550121"
    with pytest.raises(HTTPException, match="Verify your mobile"):
        verification.require_sms(intake)


def report_fixture(locale, confirmed=True):
    at = date(2026, 12, 9)
    answers = sample()
    answers.update(requested_amount=250000, current_monthly_debt_payments=1500,
        forecast_post_funding={"use": "Example operating equipment", "months": {"1": {
            "revenue": 82000, "cost_of_goods_sold": 33000, "operating_expenses": 29000,
            "continuing_payment": 1500, "new_payment": 5561,
        }}})
    draft = forecast_preview(answers, today=at)
    if confirmed:
        answers["forecast_confirmed_fingerprint"] = draft["fingerprint"]
    forecast = forecast_preview(answers, today=at)
    if not confirmed:
        forecast = {key: forecast[key] for key in ("confirmed", "baseline", "year", "filed_year", "missing")}
    program = {"program_key": "small_business_ez_term", "program_name": "EZ Term",
               "criteria_version": 4, "terms_version": 2, "goal_terms": loan_goal_table(
                   250000, 25000, 300000, (24, 120), 12, 1500, 114400, 1.25, None, None, None, "none",
                   SimpleNamespace(fee_treatment="none"), 0, 0)}
    return {"mobile": True, "sample": True, "facts": answers, "forecast": forecast,
            "prospective": {"program_results": [program]} if confirmed else None,
            "post_funding": post_funding_plan(answers),
            "actions": [{"key": "tax", "label": "Review the source schedule"}]}


@pytest.mark.parametrize("locale", ("en", "es"))
def test_rendered_forecast_and_debt_gap_reconcile(locale):
    pdf = render_blueprint_pdf(report_fixture(locale), {"name": "Example Owner"}, locale, datetime(2026, 12, 9, tzinfo=UTC))
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)
        for amount in ("$828,000", "$119,400", "$84,626", "$130,151", "$12,939"):
            assert amount in text
        assert "0.72x" in text
        for page in doc:
            for left, top, right, bottom, *_ in page.get_text("blocks"):
                assert left >= 40 and right <= 574 and top >= 20 and bottom <= 760
    withheld = render_blueprint_pdf(report_fixture(locale, confirmed=False), {}, locale, datetime(2026, 12, 9, tzinfo=UTC))
    with fitz.open(stream=withheld, filetype="pdf") as doc:
        assert all("$119,400" not in page.get_text() and "$84,626" not in page.get_text() for page in doc)
