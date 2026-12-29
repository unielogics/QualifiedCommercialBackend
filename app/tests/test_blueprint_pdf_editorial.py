"""Render-level checks for the reference-led personalized PDF edition."""
from datetime import UTC, datetime

import fitz
import pytest

from app.services.blueprint_accountant import accountant_worksheet
from app.services.blueprint_pdf import render_blueprint_pdf

STAMP = datetime(2026, 12, 9, tzinfo=UTC)


def editorial_sample(locale="en", *, configured=False, evidence=True):
    facts = {"requested_amount": 180000, "has_term_loans": True, "more_than_two_mcas": False}
    if evidence:
        facts.update(tax_form="1120s", tax_year=2025, period_months=12, annual_revenue=710000,
                     tax_income=74000, interest=7000, depreciation=11000, amortization=0,
                     current_monthly_debt_payments=1800,
                     bank_months=[{"month": f"2026-{month:02d}", "deposits": gross, "excluded_deposits": excluded}
                                  for month, gross, excluded in ((6, 59000, 4000), (7, 66000, 6000), (8, 61000, 10000),
                                                                (9, 71000, 11000), (10, 63000, 3000), (11, 68000, 8000))])
    program = {"program_key": "small_business_ez_term", "program_name": "EZ Term",
               "criteria_version": 5, "terms_version": 2,
               "readiness": {"capabilities": {"capacity": True, "future_planning": True}},
               "earnings_bridge": {"qualifying_annual_earnings": 74000, "allowed_addbacks": []},
               "required_annual_earnings": {"minimum": 94000, "maximum": 117000, "within_program_amount_limits": True},
               "scenarios": [{"financing_amount": 76000, "net_cash": 73000, "monthly_payment": 1800, "term_months": 24},
                             {"financing_amount": 120000, "net_cash": 114000, "monthly_payment": 3100, "term_months": 60}]}
    current = {"program_results": [program] if configured else []}
    report = {"facts": facts, "program_results": current["program_results"], "sample": True,
              "reference": "EXAMPLE", "accountant_worksheet": accountant_worksheet(facts, current, locale=locale, today=STAMP.date()),
              "actions": [{"label": "Confirm the complete source records." if locale == "en" else "Confirme los documentos completos."},
                          {"label": "Share the reviewed blueprint with your accountant." if locale == "en" else "Comparta el plan revisado con su contador."}],
              "resources": [{"label": "Funding blueprint workbook (English PDF)" if locale == "en" else "Cuaderno financiero (PDF en inglés)", "url": "https://qualifiedcommercial.com/resources/funding-blueprint.pdf"},
                            {"label": "Preparation guide" if locale == "en" else "Guía de preparación", "url": f"https://qualifiedcommercial.com/resources/funding-preparation-guide-{locale}.pdf"}]}
    if configured:
        report["goal_comparison"] = {"requested_amount": 180000, "minimum": 76000, "maximum": 120000}
    return report


@pytest.mark.parametrize("locale", ["en", "es"])
@pytest.mark.parametrize("configured,evidence", [(False, False), (False, True), (True, True)])
def test_editorial_report_preserves_actual_figures_links_and_page_bounds(locale, configured, evidence):
    report = editorial_sample(locale, configured=configured, evidence=evidence)
    pdf = render_blueprint_pdf(report, {"business_name": "Example Business LLC", "name": "María Example"}, locale, STAMP)
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)
        assert 6 <= len(doc) <= 8
        assert "María Example" in text and "Example Business LLC" in text
        assert "+18623841951" in text and "WhatsApp" not in text
        assert "275 Huyler St" in text and "Hackensack" in text and "support@qualifiedcommercial.com" in text
        assert ("FICTITIOUS FIGURES" if locale == "en" else "CIFRAS FICTICIAS") in text
        assert ("EZ Term" in text) is configured
        assert ("$710,000" in text) is evidence
        if configured:
            assert "$76,000 - $120,000" in text
            assert "Policy 5 | Terms 2" in text
            assert "$94,000 - $117,000" in text
        if not evidence:
            assert "$0" not in text and "$250,000" not in text
            assert "Plaid" in text
        links = [link["uri"] for page in doc for link in page.get_links() if "uri" in link]
        assert "https://qualifiedcommercial.com/resources/funding-blueprint.pdf" in links
        for page in doc:
            for block in page.get_text("blocks"):
                assert block[0] >= 40 and block[2] <= 574, block
                assert block[1] >= 20 and block[3] <= 760, block


@pytest.mark.parametrize("locale", ["en", "es"])
def test_queued_snapshot_uses_current_support_without_modifying_saved_branding(locale, monkeypatch):
    from app.services import contact_safety

    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    report = editorial_sample(locale)
    legacy = {"support_phone": "tel:+1-202-555-0147;ext=4", "support_email": "",
              "address_line1": "Contact 1 (202) 555-0147"}
    report["branding"] = legacy.copy()
    with fitz.open(stream=render_blueprint_pdf(report, {}, locale, STAMP), filetype="pdf") as doc:
        for page in doc:
            text = page.get_text()
            assert "support@qualifiedcommercial.com" in text
            assert "0147" not in text and "WhatsApp" not in text
    assert report["branding"] == legacy


def test_observed_bank_comparison_draws_from_confirmed_months_only():
    report = editorial_sample()
    with fitz.open(stream=render_blueprint_pdf(report, {}, "en", STAMP), filetype="pdf") as doc:
        bank_page = next(page for page in doc if "NAVY: gross deposits" in page.get_text())
        bars = [drawing for drawing in bank_page.get_drawings() if drawing["rect"].x0 >= 434
                and drawing["rect"].x1 <= 558 and 4 <= drawing["rect"].height <= 6]
        assert len(bars) == 12
        assert all(drawing["rect"].width > 0 for drawing in bars)
    missing = editorial_sample(evidence=False)
    with fitz.open(stream=render_blueprint_pdf(missing, {}, "en", STAMP), filetype="pdf") as doc:
        assert not any("NAVY: gross deposits" in page.get_text() for page in doc)


def test_long_names_and_large_confirmed_goal_stay_inside_cover():
    report = editorial_sample(evidence=False)
    report["facts"]["requested_amount"] = 10000000
    contact = {"business_name": "Example Business " * 10, "name": "María Example"}
    with fitz.open(stream=render_blueprint_pdf(report, contact, "es", STAMP), filetype="pdf") as doc:
        assert "$10,000,000" in doc[0].get_text()
        for block in doc[0].get_text("blocks"):
            assert block[0] >= 40 and block[2] <= 574
