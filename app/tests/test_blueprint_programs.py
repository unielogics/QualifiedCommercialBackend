from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError

from app.schemas.funding_program import FundingProgramAnalysisConfig
from app.services.blueprint_programs import (
    analyze_program,
    blueprint_branding_health,
    build_blueprint_program_report,
    program_readiness,
)
from app.services.funding_resource_calculations import payment, present_value

TODAY = date(2026, 12, 9)


def program(**changes):
    terms = dict(status="published", version=4, minimum_amount=10_000, maximum_amount=350_000,
        minimum_term_months=36, maximum_term_months=60, pricing_basis="interest_rate",
        minimum_pricing=10, maximum_pricing=15, source_reference="Approved lender sheet",
        effective_date=date(2026, 10, 1), analysis_config=dict(amortization="level_payment", pricing_mode="fixed",
        fee_treatment="deducted", fee_basis="gross_principal", minimum_fee_pct=5, maximum_fee_pct=6,
        minimum_fixed_fee=100, maximum_fixed_fee=200, sizing_method="dscr", minimum_dscr=1.2,
        earnings_basis="reported_profit", policy_source="Approved capacity policy"))
    row = dict(program_key="ez_term", name="Example term program", status="active",
        scopes=[SimpleNamespace(vertical="main_street", is_active=True, intake_variants=[], intent_keys=[],
            industry_keys=[], naics_prefixes=[], excluded_naics_prefixes=[], required_fact_keys=[])],
        published_version=dict(status="published", version=3, rules={"fit": {"field": "annual_revenue", "op": "gte", "value": 100000}}),
        published_commercial_terms=terms)
    row.update(changes)
    return row


def facts(**changes):
    return dict(requested_amount=100000, annual_revenue=250000, tax_income=90000,
                period_months=12, debts=[dict(type="other", payment=2000, balance=30000, frequency="monthly")], **changes)


def test_readiness_is_configuration_only_and_missing_income_does_not_change_it():
    row = program()
    assert program_readiness(row, today=TODAY).status == "ready"
    missing = analyze_program(row, {}, today=TODAY)
    assert missing["readiness"]["status"] == "ready"
    assert missing["status"] == "needs_information" and missing["scenarios"] == []
    assert program_readiness(row, today=TODAY).status == "ready"


def test_published_terms_without_explicit_model_never_use_fallback_rates():
    row = program()
    row["published_commercial_terms"]["analysis_config"] = None
    report = analyze_program(row, facts(), today=TODAY)
    assert report["readiness"]["status"] == "partial"
    assert report["scenarios"] == []
    assert any(issue["code"] == "analysis_missing" for issue in report["readiness"]["issues"])


def test_capacity_subtracts_retained_debt_then_amortizes_using_exact_policy():
    result = analyze_program(program(), facts(), today=TODAY)
    conservative = result["scenarios"][0]
    monthly_capacity = 90000 / 1.2 / 12 - 2000
    expected = present_value(monthly_capacity, 15, 36)
    assert conservative["financing_amount"] == pytest.approx(expected, abs=0.01)
    assert conservative["monthly_payment"] == pytest.approx(monthly_capacity, abs=0.01)
    assert conservative["net_cash"] == pytest.approx(expected * .94 - 200, abs=0.01)
    target = result["required_annual_earnings"]
    assert target["minimum"] == pytest.approx((payment(100000, 10, 60) + 2000) * 12 * 1.2, abs=.01)


def test_explicit_scalar_zero_debt_differs_from_unknown_and_still_gives_income_target():
    values = facts()
    values.pop("debts")
    values["current_monthly_debt_payments"] = 0
    values["tax_income"] = None
    missing_income = analyze_program(program(), values, today=TODAY)
    assert missing_income["scenarios"] == []
    assert missing_income["required_annual_earnings"]["minimum"] > 0
    values.pop("current_monthly_debt_payments")
    unknown_debt = analyze_program(program(), values, today=TODAY)
    assert unknown_debt["required_annual_earnings"] is None


def test_financed_fee_on_net_proceeds_uses_gross_note_for_payment():
    row = program()
    row["published_commercial_terms"]["analysis_config"].update(fee_treatment="financed", fee_basis="net_proceeds")
    quote = analyze_program(row, {"requested_amount": 100000}, quote_only=True, today=TODAY)
    upper = quote["scenarios"][1]
    assert upper["financing_amount"] == 100000
    assert upper["net_cash"] == pytest.approx((100000 - 100) / 1.05, abs=.01)
    assert upper["monthly_payment"] == pytest.approx(payment(100000, 10, 60), abs=.01)


def test_index_observation_must_be_valid_today_and_is_used_with_approved_margin():
    row = program()
    config = row["published_commercial_terms"]["analysis_config"]
    config.update(pricing_mode="indexed", index_name="Prime", index_rate_pct=7.25,
        index_as_of="2026-12-01", index_valid_through="2026-12-31", minimum_margin_pct=6.5, maximum_margin_pct=7.5)
    quote = analyze_program(row, {"requested_amount": 50000}, quote_only=True, today=TODAY)
    assert [item["annual_rate_pct"] for item in quote["scenarios"]] == [14.75, 13.75]
    config["index_valid_through"] = "2026-12-08"
    expired = analyze_program(row, {"requested_amount": 50000}, quote_only=True, today=TODAY)
    assert expired["scenarios"] == []
    assert any(item["code"] == "index_unavailable" for item in expired["readiness"]["issues"])


def test_revenue_limit_and_balance_subtraction_are_program_specific():
    row = program()
    row["published_commercial_terms"]["analysis_config"].update(sizing_method="revenue_percentage", revenue_multiplier=.4, debt_balance_treatment="subtract")
    assert all(item["financing_amount"] == 70000 for item in analyze_program(row, facts(), today=TODAY)["scenarios"])
    del row["published_commercial_terms"]["analysis_config"]["debt_balance_treatment"]
    assert analyze_program(row, facts(), today=TODAY)["scenarios"] == []


def test_program_addbacks_require_explicit_values_and_cannot_be_silently_assumed():
    row = program()
    row["published_commercial_terms"]["analysis_config"].update(earnings_basis="profit_plus_addbacks", allowed_addbacks=["depreciation"])
    assert analyze_program(row, facts(), today=TODAY)["scenarios"] == []
    assert analyze_program(row, {**facts(), "depreciation": 0}, today=TODAY)["scenarios"]


def test_unsupported_legacy_rules_block_analysis_instead_of_becoming_permanent_unknown():
    row = program()
    row["published_version"]["rules"] = {"fit": {"field": "invented_metric", "op": "gte", "value": 1}}
    result = analyze_program(row, facts(), today=TODAY)
    assert result["readiness"]["status"] == "blocked" and result["scenarios"] == []


def test_apr_is_not_substituted_for_note_interest_and_no_fee_is_explicit():
    row = program()
    row["published_commercial_terms"]["pricing_basis"] = "apr"
    assert analyze_program(row, facts(), today=TODAY)["scenarios"] == []
    with pytest.raises(ValidationError):
        FundingProgramAnalysisConfig(fee_treatment="none", minimum_fee_pct=2)


def test_no_fee_policy_cannot_silently_exclude_the_configured_qc_fee():
    row = program()
    row["published_commercial_terms"]["qc_fee_default_percent"] = 2
    row["published_commercial_terms"]["analysis_config"].update(fee_treatment="none", minimum_fee_pct=0, maximum_fee_pct=0, minimum_fixed_fee=0, maximum_fixed_fee=0)
    result = analyze_program(row, facts(), today=TODAY)
    assert result["scenarios"] == []
    assert any(issue["code"] == "fee_conflict" for issue in result["readiness"]["issues"])


def test_revenue_sizing_still_requires_earnings_when_published_minimum_demands_them():
    row = program()
    row["published_version"]["financial_limits"] = {"minimum_annual_ebitda": 50000}
    row["published_commercial_terms"]["analysis_config"].update(sizing_method="revenue_percentage", revenue_multiplier=.4, debt_balance_treatment="none")
    assert analyze_program(row, {**facts(), "tax_income": None}, today=TODAY)["scenarios"] == []
    assert analyze_program(row, {**facts(), "tax_income": 49000}, today=TODAY)["scenarios"] == []
    assert analyze_program(row, {**facts(), "tax_income": 50000}, today=TODAY)["scenarios"]


@pytest.mark.parametrize("basis", ["current", "prospective"])
def test_partial_period_never_becomes_annual_earnings_in_any_scenario(basis):
    result = analyze_program(program(), {**facts(), "period_months": 6, "scenario_basis": basis}, today=TODAY)
    assert result["scenarios"] == []
    assert result["status"] == "needs_information"


@pytest.mark.asyncio
async def test_report_versions_and_program_specific_results_are_returned(monkeypatch):
    monkeypatch.setattr("app.services.funding_programs.admin_catalog", AsyncMock(return_value=[program()]))
    report = await build_blueprint_program_report(SimpleNamespace(), facts())
    assert report["version"] == "published_term_programs_v1"
    assert report["scenarios"][0]["terms_version"] == 4
    assert report["program_results"][0]["criteria_version"] == 3
    assert "annual_rates_pct" not in report["assumptions"]


def test_pdf_branding_accepts_email_only_support_and_filters_retired_numbers(monkeypatch):
    from app.schemas.settings import AppSettingsData, AppSettingsUpdate
    from app.services import contact_safety

    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    branding = AppSettingsData().blueprint_branding
    assert branding.company_name == "Qualified Commercial LLC"
    assert branding.address_line1 == "275 Huyler St"
    assert branding.address_line2 == "Hackensack, NJ 07606"
    assert str(branding.support_email) == "support@qualifiedcommercial.com"
    assert branding.support_phone == "+18623841951"
    for value in ["+12025550147", "(202) 555-0147", "tel:%2B12025550147", None]:
        assert AppSettingsData(blueprint_branding={"support_phone": value}).blueprint_branding.support_phone == ""
    old = AppSettingsData(blueprint_branding={
        "company_name": "QC | Tel. (202) 555-0147", "support_email": "12025550147@example.com",
        "support_phone": "+1 202 555 0155",
    }).blueprint_branding
    assert old.company_name == branding.company_name and old.support_email == branding.support_email
    assert old.support_phone == "+1 202 555 0155"
    assert blueprint_branding_health(None, logo_available=True)["status"] == "ok"
    patch = AppSettingsUpdate(blueprint_branding={"support_phone": ""})
    assert blueprint_branding_health(patch.blueprint_branding.model_dump(mode="json"), logo_available=True)["status"] == "ok"
    assert blueprint_branding_health(None, logo_available=False)["status"] == "fail"
    assert blueprint_branding_health({"support_email": "invalid"}, logo_available=True)["status"] == "fail"


async def test_branding_api_preserves_current_support_and_rejects_retired_numbers(monkeypatch):
    from unittest.mock import Mock
    from uuid import uuid4

    import httpx
    from fastapi import FastAPI

    from app.db import get_db
    from app.deps import get_current_user
    from app.enums import Role
    from app.routers import settings
    from app.services import contact_safety

    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    app = FastAPI()
    app.include_router(settings.router)
    user = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    db = Mock(flush=AsyncMock(), refresh=AsyncMock())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    legacy = {"support_phone": "+1 (862) 384-1951", "support_email": "desk@example.com"}
    row = SimpleNamespace(data={"blueprint_branding": dict(legacy)})
    monkeypatch.setattr(settings, "_get_or_create", AsyncMock(return_value=row))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        read = await client.get("/settings")
        assert read.status_code == 200
        assert read.json()["data"]["blueprint_branding"]["support_phone"] == legacy["support_phone"]
        assert row.data["blueprint_branding"] == legacy
        unrelated = await client.patch("/settings", json={"auto_review": {"enabled": False}})
        assert unrelated.status_code == 200
        assert unrelated.json()["data"]["blueprint_branding"]["support_phone"] == legacy["support_phone"]
        assert row.data["blueprint_branding"] == legacy
        patch = {"blueprint_branding": {"support_phone": "+18623841951"}}
        user.role = Role.CLIENT
        assert (await client.patch("/settings", json=patch)).status_code == 403
        user.role = Role.SUPER_ADMIN
        valid = await client.patch("/settings", json=patch)
        assert valid.json()["data"]["blueprint_branding"]["support_phone"] == "+18623841951"
        assert valid.json()["data"]["blueprint_branding"]["support_email"] == "desk@example.com"
        email_patch = {"blueprint_branding": {"support_email": "newdesk@example.com"}}
        updated = await client.patch("/settings", json=email_patch)
        assert updated.json()["data"]["blueprint_branding"]["support_phone"] == "+18623841951"
        assert db.add.call_args.args[0].payload == email_patch
        for retired in ("+12025550147", "tel:%2B12025550147", "202.555.0147 x2",
                        "https://api.whatsapp.com/send?phone=12025550147"):
            reject = await client.patch("/settings", json={"blueprint_branding": {"support_phone": retired}})
            assert reject.status_code == 422 and "0147" not in reject.text
            assert row.data["blueprint_branding"]["support_phone"] == "+18623841951"
        cleared = await client.patch("/settings", json={"blueprint_branding": {"support_phone": ""}})
        assert cleared.json()["data"]["blueprint_branding"]["support_phone"] == ""
        assert cleared.json()["data"]["blueprint_branding"]["support_email"] == "newdesk@example.com"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("switch", "script", "secret", "redirect", "products", "expected"),
    [
        (False, "", "", "", ["assets"], ("warn", "fail", "fail")),
        (True, "https://synthetic.us-east-1.sdk.awswaf.com/test/challenge.js", "", "https://example.com/funding-playbook", ["assets"], ("fail", "fail", "ok")),
        (True, "https://synthetic.us-east-1.sdk.awswaf.com/test/challenge.js", "test-origin-secret-" + "x" * 32, "https://example.com/funding-playbook", ["statements"], ("fail", "ok", "ok")),
        (True, "https://synthetic.us-east-1.sdk.awswaf.com/test/challenge.js", "test-origin-secret-" + "x" * 32, "https://example.com/funding-playbook", ["assets"], ("ok", "ok", "ok")),
    ],
)
async def test_configuration_reports_mobile_launch_without_disclosing_provider_values(
    monkeypatch, switch, script, secret, redirect, products, expected
):
    from app.services.blueprint_programs import configuration_health

    monkeypatch.setattr("app.services.funding_programs.admin_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(
        s3_bucket="private-test-bucket", resource_token_secret="test-resource-secret", clerk_secret_key="test-encryption",
        provider_secrets_encryption_key="", ses_from_address="support@example.com", gmail_service_account_path="", gmail_delegated_user="",
        sms_provider="aws", sms_origination_number="+12125550123", sms_production=True, bedrock_enabled=True,
        blueprint_mobile_enabled=switch, blueprint_waf_script_url=script,
        blueprint_waf_proxy_secret=SecretStr(secret), blueprint_plaid_redirect_uri=redirect))
    monkeypatch.setattr("app.dealer_os.services.plaid_client.enabled", lambda: bool(switch))
    monkeypatch.setattr("app.dealer_os.services.plaid_client.products", lambda: products)
    monkeypatch.setattr("app.dealer_os.services.plaid_client.environment", lambda: "production")
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
    result = await configuration_health(db)
    checks = {row["key"]: row["status"] for row in result["checks"]}
    assert checks["banking"] == ("ok" if switch and "assets" in products else "fail" if switch else "warn")
    assert tuple(checks[key] for key in ("mobile_playbook", "mobile_bot_check", "mobile_plaid_redirect")) == expected
    for private_value in (script, secret, redirect):
        if private_value:
            assert private_value not in str(result)


def bank_facts():
    return {"bank_months": [dict(month=f"2026-{month:02}", deposits=40000, excluded_deposits=5000,
        withdrawals=30000, average_daily_balance=6000, ending_balance=4000,
        negative_balance_days=0, nsf_count=0) for month in (9, 10, 11)]}


def bank_program(**changes):
    row = program()
    row["published_commercial_terms"]["analysis_config"].update(sizing_method="revenue_percentage",
        revenue_basis="bank_deposits", revenue_multiplier=.4, debt_balance_treatment="none",
        bank_lookback_months=3)
    row["published_commercial_terms"]["analysis_config"].update(changes)
    return row


def test_bank_deposit_product_sizes_without_tax_profit_annual_revenue_or_debt():
    result = analyze_program(bank_program(), bank_facts(), today=TODAY)
    assert result["status"] == "preliminary" and result["scenarios"][0]["financing_amount"] == 168000
    assert result["required_annual_earnings"] is None
    assert result["input_requirements"]["tax_earnings"] is False
    assert result["input_requirements"]["debt_payments"] is False
    assert result["missing_information"] == []
    assert "average_monthly_withdrawals" not in result["bank_metrics"]


def test_raw_deposits_do_not_establish_eligible_deposit_base_without_exclusions():
    answers = bank_facts()
    for row in answers["bank_months"]:
        row.pop("excluded_deposits")
    result = analyze_program(bank_program(), answers, today=TODAY)
    assert result["scenarios"] == [] and result["status"] == "needs_information"
    assert any("non-revenue exclusions" in value for value in result["missing_information"])


def test_only_enabled_bank_checks_require_values_and_enforce_their_limits():
    answers = bank_facts()
    answers["bank_months"][0].pop("withdrawals")
    assert analyze_program(bank_program(), answers, today=TODAY)["scenarios"]
    selected = bank_program(bank_checks=[dict(metric="average_monthly_withdrawals", maximum=50000)])
    result = analyze_program(selected, answers, today=TODAY)
    assert result["scenarios"] == []
    assert result["bank_check_results"][0]["state"] == "unknown"
    assert any("withdrawals" in value for value in result["missing_information"])
    answers["bank_months"][0]["withdrawals"] = 100000
    result = analyze_program(selected, answers, today=TODAY)
    assert result["status"] == "manual_review" and result["scenarios"] == []
    assert result["bank_check_results"][0]["state"] == "fail"
    selected["published_commercial_terms"]["analysis_config"]["bank_checks"] = []
    assert analyze_program(selected, answers, today=TODAY)["scenarios"]


def test_bank_metrics_require_current_consecutive_nonduplicate_months():
    from app.services.blueprint_bank_metrics import bank_metrics

    values = bank_facts()
    values["bank_months"][0]["month"] = "2026-08"
    assert bank_metrics(values, 3, today=TODAY)[1]
    values = bank_facts()
    values["bank_months"].append(values["bank_months"][0])
    assert bank_metrics(values, 3, today=TODAY)[1]


def test_bank_daily_balance_weights_calendar_days_and_missing_counts_stay_unknown():
    from app.services.blueprint_bank_metrics import bank_metrics

    values = bank_facts()
    values["bank_months"][0].update(average_daily_balance=1000, nsf_count=None)
    result, missing = bank_metrics(values, 3, today=TODAY)
    assert not missing
    assert result["average_daily_balance"] == pytest.approx((1000*30+6000*31+6000*30)/91)
    assert "nsf_or_overdraft_count" not in result
    assert result["negative_balance_days"] == 0


def test_bank_configuration_only_blocks_selected_capabilities_and_leaves_payment_quotes_available():
    row = bank_program(bank_lookback_months=None, bank_checks=[dict(metric="negative_balance_days")])
    readiness = program_readiness(row, today=TODAY)
    assert readiness.capabilities["payment"] is True
    assert readiness.capabilities["capacity"] is False
    assert {"bank_period_missing", "bank_check_limits"} <= {item["code"] for item in readiness.issues}
    quote = analyze_program(row, {"requested_amount": 50000}, quote_only=True, today=TODAY)
    assert quote["scenarios"]


def test_bank_configuration_rejects_duplicate_metrics_and_impossible_count_limits():
    for changes in [dict(bank_checks=[dict(metric="negative_balance_days", maximum=-1)]),
                    dict(bank_checks=[dict(metric="nsf_or_overdraft_count", maximum=1.5)]),
                    dict(bank_checks=[dict(metric="average_daily_balance", minimum=10, maximum=5)]),
                    dict(bank_checks=[dict(metric="average_monthly_deposits")]*2),
                    dict(bank_lookback_months=0)]:
        with pytest.raises(ValidationError):
            FundingProgramAnalysisConfig(**changes)


def test_bank_only_blueprint_action_plan_does_not_require_tax_or_debt_inputs():
    from app.services.blueprint_reports import report_copy

    result = analyze_program(bank_program(), {}, today=TODAY)
    report = report_copy({}, {"program_results": [result]}, None, "en")
    keys = {action["key"] for action in report["actions"]}
    assert "bank" in keys and "tax" not in keys and "debt" not in keys


def test_playbook_scope_excludes_other_programs_and_hides_unconfigured_models():
    from app.services.blueprint_programs import PLAYBOOK_PROGRAM_KEYS, published_playbook_programs

    eligible = [program(program_key=key) for key in PLAYBOOK_PROGRAM_KEYS]
    blocked = eligible.pop(2)
    blocked["published_commercial_terms"]["analysis_config"] = None
    other = program(program_key="unrelated_configured_program")
    assert published_playbook_programs([other, *reversed(eligible), blocked]) == eligible
