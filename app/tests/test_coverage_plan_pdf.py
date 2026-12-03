"""Render the actual branded client report, including long tables and warnings."""

from copy import deepcopy

import fitz

from app.services.coverage_plan_pdf import _day, _phase_payment, render_coverage_plan_pdf
from app.tests.test_coverage_plan_snapshot import sample_cockpit, snapshot


def test_client_pdf_has_branding_every_page_and_saved_version_without_private_notes():
    value = snapshot()
    value["package"] = {"id": "package-1", "version": 3, "created_at": "2026-12-04T01:00:00Z"}
    original = deepcopy(value)
    raw = render_coverage_plan_pdf(value)
    document = fitz.open(stream=raw, filetype="pdf")
    assert len(document) >= 4
    for index, page in enumerate(document):
        text = page.get_text()
        assert "QUALIFIED COMMERCIAL" in text and "Version 3" in text
        assert f"Page {index + 1} of {len(document)}" in text
        assert page.get_images()
        assert "PRIVATE" not in text
        for word in page.get_text("words"):
            assert word[0] >= 0 and word[1] >= 0 and word[2] <= page.rect.width + 1 and word[3] <= page.rect.height + 1
    text = " ".join(" ".join(page.get_text().split()) for page in document)
    for label in ("Monthly responsibility", "Annualized run-rate relief", "not first-year or cumulative savings",
                  "Excluded from DSCR", "Maturity balloon", "Separate balloon cash", "Actual per payment", "Sources, confirmations",
                  "Total scheduled loan interest", "Total scheduled repayment cash"):
        assert label in text
    assert value == original
    changed = deepcopy(value)
    changed["package"]["version"] = 4
    assert render_coverage_plan_pdf(changed) != raw


def test_negative_and_incomplete_report_never_hides_unknowns_or_operating_loss():
    value = snapshot(sample_cockpit(negative=True, partial=True))
    text = " ".join(" ".join(page.get_text().split()) for page in fitz.open(stream=render_coverage_plan_pdf(value), filetype="pdf"))
    for label in ("Not established", "zero or negative", "shortfall", "Conditional illustration",
                  "payoff cash never increase historical EBITDA", "not a financing commitment"):
        assert label in text
    assert "Covers debt" not in text


def test_long_obligation_table_splits_cleanly_and_uses_row_currency():
    value = snapshot()
    row = value["obligations"]["retained"][0]
    value["obligations"]["retained"] = [{**row, "lender": f"Example lender {i} with a longer client-visible obligation description", "currency": "EUR"} for i in range(55)]
    document = fitz.open(stream=render_coverage_plan_pdf(value), filetype="pdf")
    assert len(document) > 4
    text = " ".join(page.get_text() for page in document)
    assert "Example lender 54" in text and "EUR 120,000.00" in text
    assert all("QUALIFIED COMMERCIAL" in page.get_text() for page in document)


def test_timestamp_dates_follow_the_firm_timezone_without_shifting_calendar_dates():
    assert _day("2026-12-04T01:00:00Z") == "Dec 03, 2026"
    assert _day("2026-12-04") == "Dec 04, 2026"


def test_variable_phase_payments_are_a_range_instead_of_a_constant_each_payment():
    text = _phase_payment({"payment": 3336.67, "payment_min": 2505.51,
        "payment_max": 3336.67, "payment_count": 33}, "USD")
    assert text == "$2,505.51 - $3,336.67 per payment\n(33 payments)"
    assert "each" not in text
