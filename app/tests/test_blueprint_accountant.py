"""Accountant preparation separates facts, source conflicts and approved models."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import fitz
import pytest

from app.services.blueprint_accountant import accountant_worksheet
from app.services.blueprint_bank_metrics import bank_metrics
from app.services.blueprint_pdf import render_blueprint_pdf
from app.services.blueprint_programs import analyze_program
from app.services.blueprint_reports import fingerprint, prospective_answers, report_copy
from app.services.blueprint_tax_evidence import tax_suggestions
from app.tests.test_blueprint_programs import TODAY, facts, program


def document(**changes):
    values = dict(tax_form="1120S", tax_year=2025, entity_name="Example Business LLC",
                  gross_receipts=420000, ordinary_business_income=48000,
                  period_start="2025-01-01", period_end="2025-12-31", **changes)
    return (SimpleNamespace(id=uuid4(), file_name="private-identifier.pdf", content_hash="current"),
            SimpleNamespace(status="completed", classification="tax_return", content_hash="current",
                            analysis={"key_facts": values, "fact_citations": {
                                "ordinary_business_income": [{"page": 1, "line_label": "Line 21 Ordinary business income"}]}}))


def change_document(**changes):
    file, analysis = document()
    analysis.analysis["key_facts"].update(changes)
    return file, analysis


def tax_values(rows, **kwargs):
    return tax_suggestions(rows, {}, **kwargs)


def section(worksheet, key):
    return next(row for row in worksheet["sections"] if row["key"] == key)


def row(worksheet, key):
    return next(item for group in worksheet["sections"] for item in group["rows"] if item["key"] == key)


def test_latest_filed_year_wins_over_upload_order_without_cross_year_fill():
    old = change_document(tax_year=2024, ordinary_business_income=90000, depreciation=17000)
    latest = document()
    suggested = tax_values([old, latest])
    assert suggested["suggested_answers"]["tax_year"] == 2025
    assert suggested["suggested_answers"]["tax_income"] == 48000
    assert "depreciation" not in suggested["suggested_answers"]
    assert suggested["selection_required"] is False


def test_latest_same_year_conflicting_return_never_proposes_filing_values():
    data = tax_values([document(), change_document(ordinary_business_income=70000)])
    assert data["suggested_answers"] == {}
    assert data["selected_source_file_id"] is None
    assert data["tax_evidence"]["status"] == "conflict"
    assert "latest_return_conflict" in data["tax_evidence"]["review_reasons"]


@pytest.mark.parametrize("form", ["1040 Schedule C", "Schedule K-1", "unknown"])
def test_personal_or_ambiguous_packets_are_not_business_profit(form):
    data = tax_values([change_document(tax_form=form, net_income=999999, taxable_income=999999)])
    assert data["suggested_answers"] == {}
    assert data["tax_evidence"]["status"] == "conflict"
    assert "unsupported_form_or_year" in data["tax_evidence"]["review_reasons"]


def test_form_qualified_values_do_not_collapse_corporate_taxable_and_ordinary_income():
    corporate = change_document(tax_form="1120", taxable_income=77000, net_income=99000)
    assert "tax_income" not in tax_values([corporate])["suggested_answers"]
    corporate[1].analysis["key_facts"]["taxable_income_before_nol_and_special_deductions"] = 55000
    assert tax_values([corporate])["suggested_answers"]["tax_income"] == 55000
    schedule_c = change_document(tax_form="schedule_c", net_profit=38000)
    assert tax_values([schedule_c])["suggested_answers"]["tax_form"] == "schedule_c"
    assert tax_values([schedule_c])["suggested_answers"]["tax_income"] == 38000


@pytest.mark.parametrize("start,end,months", [("2025-01-01", "2025-12-31", 12), ("2025-04-01", "2025-12-31", 9), ("2024-07-01", "2025-06-30", 12)])
def test_explicit_complete_source_dates_prove_duration(start, end, months):
    data = tax_values([change_document(period_start=start, period_end=end)])
    assert data["suggested_answers"]["period_months"] == months


def test_year_alone_never_proves_annual_period_but_explicit_duration_can():
    filing = document()
    values = filing[1].analysis["key_facts"]
    values.pop("period_start")
    values.pop("period_end")
    assert "period_months" not in tax_values([filing])["suggested_answers"]
    values["reporting_period_months"] = 12
    assert tax_values([filing])["suggested_answers"]["period_months"] == 12


def test_conflicting_period_or_entity_requires_review_without_older_fallback():
    invalid = change_document(period_months=9)
    data = tax_values([invalid, change_document(tax_year=2024)])
    assert data["suggested_answers"] == {}
    assert data["tax_evidence"]["status"] == "conflict"
    mismatch = tax_values([document()], business_name="Unrelated Business")
    assert mismatch["suggested_answers"] == {}
    assert "entity_mismatch" in mismatch["tax_evidence"]["review_reasons"]


def test_stale_analysis_cannot_supply_provenance_or_values():
    filing = document()
    filing[1].content_hash = "superseded"
    assert tax_values([filing])["suggested_answers"] == {}


def test_confirmed_deposit_reconciliation_derives_only_known_exclusions():
    answers = {"bank_months": [{"month": "2026-11", "deposits": 50000, "excluded_deposits": 8000}]}
    worksheet = accountant_worksheet(answers, {})
    assert row(worksheet, "total_eligible_deposits")["value"] == 42000
    assert row(worksheet, "2026-11_0_eligible_deposits")["state"] == "calculated"
    assert "without annualizing" in row(worksheet, "total_eligible_deposits")["note"]
    answers["bank_months"][0].pop("excluded_deposits")
    assert row(accountant_worksheet(answers, {}), "total_eligible_deposits")["value"] is None


def test_inconsistent_or_duplicate_months_fail_closed_for_reconciliation_and_sizing():
    answers = {"bank_months": [{"month": "2026-11", "deposits": 50000,
                                "excluded_deposits": 8000, "eligible_deposits": 49000}]}
    worksheet = accountant_worksheet(answers, {})
    assert section(worksheet, "bank_reconciliation")["status"] == "conflict"
    assert row(worksheet, "total_eligible_deposits")["value"] is None
    metrics, _ = bank_metrics(answers, 1, today=TODAY)
    assert "annualized_eligible_deposits" not in metrics
    answers["bank_months"].append(deepcopy(answers["bank_months"][0]))
    rows = section(accountant_worksheet(answers, {}), "bank_reconciliation")["rows"]
    assert len({item["key"] for item in rows}) == len(rows)


def test_current_source_disagreements_are_visible_not_accepted_or_auto_applied():
    evidence = tax_values([document()])
    answers = {**evidence["suggested_answers"], "tax_income": 60000}
    worksheet = accountant_worksheet(answers, {}, evidence)
    profit = row(worksheet, "tax_income")
    assert profit["value"] == 60000 and profit["source_value"] == 48000
    assert profit["state"] == "conflict"
    assert profit["sources"] == [{"reference": "Return source 1", "form": "1120-S", "page": 1, "line": "21"}]
    assert answers["tax_income"] == 60000


def test_worksheet_omits_identifiers_and_never_repeats_raw_source_labels():
    evidence = tax_values([document()])
    evidence["sources"]["tax_income"]["line_label"] = "Jane SSN 123-45-6789 private company"
    worksheet = accountant_worksheet({**evidence["suggested_answers"], "name": "Jane SSN 123-45-6789",
                                      "email": "private@example.com", "account_last4": "0987"}, {}, evidence)
    serialized = str(worksheet)
    for private in ("123-45-6789", "private@example.com", "0987", "Example Business", "private-identifier.pdf", evidence["selected_source_file_id"]):
        assert private not in serialized
    assert row(worksheet, "tax_income")["sources"] == [{"reference": "Return source 1", "form": "1120-S", "page": 1}]


@pytest.mark.parametrize("bad", [{"value": "1120s"}, ["1120s"], True, None])
def test_malformed_manual_tax_form_cannot_crash_report(bad):
    worksheet = accountant_worksheet({"tax_form": bad}, {})
    assert row(worksheet, "tax_form")["value"] is None


def test_policy_earnings_bridge_only_adds_approved_explicit_values():
    policy = program()
    policy["published_commercial_terms"]["analysis_config"].update(earnings_basis="profit_plus_addbacks", allowed_addbacks=["interest", "depreciation"])
    values = facts()
    values.update(interest=8000, depreciation=6000, amortization=999000)
    result = analyze_program(policy, values, today=TODAY)
    assert result["earnings_bridge"]["qualifying_annual_earnings"] == 104000
    assert result["earnings_bridge"]["allowed_addbacks"] == ["interest", "depreciation"]
    assert result["earnings_bridge"]["source_acceptance"] == "owner_confirmed_assessment_only"
    values.pop("depreciation")
    assert analyze_program(policy, values, today=TODAY)["earnings_bridge"]["qualifying_annual_earnings"] is None


def test_next_return_gap_uses_versioned_target_and_continuing_debt():
    values = facts()
    values["tax_income"] = 10000
    result = analyze_program(program(), values, today=TODAY)
    worksheet = accountant_worksheet(values, {"program_results": [result]})
    target = worksheet["next_return_targets"][0]
    assert target["status"] == "conditional"
    assert target["additional_earnings_needed_min"] == pytest.approx(max(0, result["required_annual_earnings"]["minimum"] - 10000))
    assert target["criteria_version"] == 3 and target["terms_version"] == 4
    assert result["earnings_bridge"]["continuing_monthly_debt_payments"] == 2000


def test_ten_million_goal_stays_pending_without_approved_jumbo_model():
    jumbo = program(program_key="small_business_jumbo_term", name="Jumbo term")
    jumbo["published_commercial_terms"].update(minimum_amount=150000, maximum_amount=15000000,
        minimum_term_months=24, maximum_term_months=24, pricing_basis="file_specific", effective_date=None, analysis_config=None)
    values = facts()
    values["requested_amount"] = 10000000
    result = analyze_program(jumbo, values, today=TODAY)
    worksheet = accountant_worksheet(values, {"program_results": [result]})
    target = worksheet["next_return_targets"][0]
    assert values["requested_amount"] == 10000000
    assert result["scenarios"] == [] and result["required_annual_earnings"] is None
    assert target["status"] == "pending" and target["target_earnings_min"] is None
    # An explicitly approved, dated fixture can model the same amount. No live policy is changed.
    configured = program()
    configured["published_commercial_terms"].update(maximum_amount=15000000)
    result = analyze_program(configured, values, today=TODAY)
    target = accountant_worksheet(values, {"program_results": [result]})["next_return_targets"][0]
    assert target["status"] == "conditional" and target["target_earnings_min"] > 0


def test_out_of_range_or_source_conflicted_goal_never_becomes_next_return_gap():
    values = facts()
    values["requested_amount"] = 10000000
    result = analyze_program(program(), values, today=TODAY)
    worksheet = accountant_worksheet(values, {"program_results": [result]})
    assert worksheet["next_return_targets"] == [] and worksheet["pending_program_count"] == 1
    values["requested_amount"] = 100000
    result = analyze_program(program(), values, today=TODAY)
    evidence = tax_values([document(), change_document(ordinary_business_income=70000)])
    target = accountant_worksheet(values, {"program_results": [result]}, evidence)["next_return_targets"][0]
    assert target["current_qualifying_earnings"] is None and target["additional_earnings_needed_min"] is None


def test_future_full_year_never_inherits_historical_revenue_or_deductions():
    values = facts()
    values.update(period_months=9, interest=8000, depreciation=6000, amortization=2000, planned_tax_income=140000)
    planned = prospective_answers(values)
    assert planned["period_months"] == 12 and planned["tax_income"] == 140000
    assert all(planned[key] is None for key in ("annual_revenue", "interest", "depreciation", "amortization"))
    assert planned["debts"] == values["debts"]
    values.update(planned_interest=1000, planned_annual_revenue=800000)
    assert prospective_answers(values)["interest"] == 1000
    assert prospective_answers(values)["annual_revenue"] == 800000
    assert values["tax_income"] == 90000 and values["period_months"] == 9


@pytest.mark.parametrize("locale", ["en", "es"])
def test_worksheet_pdf_contains_provenance_and_all_rows_within_page_bounds(locale):
    evidence = tax_values([document()])
    values = {**facts(), **evidence["suggested_answers"]}
    values["bank_months"] = [{"month": f"2026-{month:02d}", "deposits": 50000, "excluded_deposits": 8000} for month in range(1, 12)]
    result = analyze_program(program(), values, today=TODAY)
    report = report_copy(values, {"program_results": [result]}, None, locale, evidence=evidence)
    pdf = render_blueprint_pdf(report, {}, locale, datetime(2026, 12, 9, tzinfo=UTC))
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)
        assert ("Return source 1" if locale == "en" else "Declaración fuente 1") in text
        assert "$42,000" in text and "2026-11" in text
        for page in doc:
            for block in page.get_text("blocks"):
                assert block[0] >= 40 and block[2] <= 574
                assert block[1] >= 20 and block[3] <= 760
    assert report["resources"][0]["url"].endswith("/funding-blueprint.pdf")
    assert report["resources"][1]["url"].endswith(f"funding-preparation-guide-{locale}.pdf")


def test_evidence_refresh_changes_snapshot_only_if_meaningful_payload_changes():
    evidence = tax_values([document()])
    values = {**evidence["suggested_answers"]}
    report = report_copy(values, {}, None, "en", evidence=evidence)
    stable = report_copy(values, {}, None, "en", evidence=deepcopy(evidence))
    assert fingerprint(report) == fingerprint(stable)
    changed = deepcopy(evidence)
    changed["suggested_answers"]["tax_income"] += 1000
    assert fingerprint(report) != fingerprint(report_copy(values, {}, None, "en", evidence=changed))


def test_known_business_requires_source_identity_and_draft_is_not_filed():
    filing = document()
    filing[1].analysis["key_facts"].pop("entity_name")
    missing = tax_values([filing], business_name="Example Business")
    assert missing["suggested_answers"] == {}
    assert "entity_not_identified" in missing["tax_evidence"]["review_reasons"]
    draft = tax_values([change_document(return_status="draft")])
    assert draft["suggested_answers"] == {}
    assert "not_filed_return" in draft["tax_evidence"]["review_reasons"]


def test_many_pending_programs_have_one_amount_fit_example_only():
    values = facts()
    values["requested_amount"] = 10000000
    programs = []
    for i in range(16):
        policy = program(program_key=f"term_{i}")
        policy["published_commercial_terms"]["analysis_config"] = None
        programs.append(analyze_program(policy, values, today=TODAY))
    jumbo = program(program_key="small_business_jumbo_term")
    jumbo["published_commercial_terms"].update(minimum_amount=150000, maximum_amount=15000000, analysis_config=None)
    programs.append(analyze_program(jumbo, values, today=TODAY))
    worksheet = accountant_worksheet(values, {"program_results": programs})
    assert worksheet["pending_program_count"] == 17
    assert len(worksheet["next_return_targets"]) == 1
    assert worksheet["next_return_targets"][0]["program_key"] == "small_business_jumbo_term"
    assert "not select or recommend" in worksheet["planning_note"]


def test_current_and_future_bank_months_never_enter_worksheet_totals():
    values = {"bank_months": [{"month": "2026-11", "deposits": 50000, "excluded_deposits": 8000},
                             {"month": "2026-12", "deposits": 999000, "excluded_deposits": 0},
                             {"month": "2027-01", "deposits": 999000, "excluded_deposits": 0}]}
    worksheet = accountant_worksheet(values, {}, today=TODAY)
    assert row(worksheet, "total_deposits")["value"] == 50000
    assert row(worksheet, "total_eligible_deposits")["value"] == 42000
    assert section(worksheet, "bank_reconciliation")["period_label"] == "2026-11 - 2026-11"
    assert any(issue["key"] == "bank_period" for issue in worksheet["conflicts"])


def test_disagreeing_form_or_year_aliases_cannot_choose_a_filing_measure():
    for filing in (change_document(form_type="1065"), change_document(return_year=2024)):
        data = tax_values([filing])
        assert data["suggested_answers"] == {}
        assert "conflicting_source_identity" in data["tax_evidence"]["review_reasons"]


def test_explicit_fiscal_year_alias_keeps_explicit_full_year_source_period():
    filing = document()
    values = filing[1].analysis["key_facts"]
    values.pop("tax_year")
    values.update(fiscal_year=2025, period_start="2024-07-01", period_end="2025-06-30")
    data = tax_values([filing])
    assert data["suggested_answers"]["tax_year"] == 2025
    assert data["suggested_answers"]["period_months"] == 12
