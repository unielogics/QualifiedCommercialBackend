"""Rendering checks for complete, legible financial statements."""

from copy import deepcopy
from io import BytesIO

import fitz
from pypdf import PdfReader

from app.services.loan_investor_report_pdf import _money, render_report


def snapshot():
    history = [
        {"id": "receipt", "method": "manual", "date": "2026-11-01", "amount_cents": 12345,
         "credited_cents": 12345, "status": "received", "reference": "Receipt & <literal>"},
        {"id": "credit", "method": "client_credit", "date": "2026-11-02", "amount_cents": 1005,
         "credited_cents": 1005, "status": "credited", "reason": "Approved noncash adjustment"},
    ]
    return {
        "loan": {"id": "facility-a", "business_name": "Example & Sons", "borrower_name": "Example owner",
                 "status": "overdue", "as_of": "2026-12-02", "currency": "USD", "closing_reference": "LOAN-123",
                 "original_principal_cents": 100000, "outstanding_principal_cents": None,
                 "past_due_cents": 36650, "days_past_due": 1, "next_due_on": "2026-12-01",
                 "next_due_cents": 36650, "closed_on": "2026-10-01", "maturity_date": "2027-01-01",
                 "rate_pct": 8, "creditor_name": "Example lender", "internal_note": "STAFF-ONLY-SECRET"},
        "ledger": {"summary": {"installment_count": 2, "scheduled_cents": 100000,
                               "paid_cents": 13350, "remaining_scheduled_cents": 86650, "refinanced_cents": 0},
                   "installments": [{"sequence": i, "due_date": "2026-12-01", "amount_cents": 50000,
                                     "principal_cents": None, "paid_cents": 13350 if i == 1 else 0,
                                     "remaining_cents": 36650 if i == 1 else 50000,
                                     "refinanced_cents": 0, "status": "overdue"} for i in (1, 2)],
                   "history": history, "charges": [], "late_fees": [],
                   "cash_received_cents": 12345, "noncash_credits_cents": 1005},
        "period": {"from_date": "2026-11-01", "to_date": "2026-11-30", "label": "November 2026"},
        "period_history": history, "period_refunds": [], "period_late_fees": [],
        "period_summary": {"gross_settled_cash_cents": 12345, "net_cash_credited_cents": 12345,
                           "noncash_credits_cents": 1005, "completed_refunds_cents": 0,
                           "refunds_recorded_cents": 0, "known_refunds_recorded_cents": 0,
                           "pending_cents": 0, "returned_cents": 0, "failed_cents": 0,
                           "late_fees_assessed_cents": 0, "late_fees_waived_cents": 0},
        "generated_at": "2026-12-02T18:00:00Z", "notes": ["Current balances; selected activity only."],
    }


def text(pdf):
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)


def assert_inside_pages(pdf):
    pages = fitz.open(stream=pdf, filetype="pdf")
    for page in pages:
        for box in page.get_text("blocks"):
            assert box[0] >= 39 and box[2] <= 573
            assert box[1] >= 13 and box[3] <= 778


def test_pdf_keeps_cents_noncash_unknown_values_and_escaped_references():
    result = render_report(snapshot())
    rendered = text(result)
    assert result.startswith(b"%PDF-")
    for value in ("Investor loan report", "Example & Sons", "$123.45", "$10.05", "Not established",
                  "Receipt & <literal>", "Approved noncash adjustment", "November 2026", "Dec 2, 2026"):
        assert value in rendered
    assert "STAFF-ONLY-SECRET" not in rendered
    assert "historical balances" in rendered
    assert_inside_pages(result)


def test_full_activity_and_schedule_survive_multiple_pages_with_numbered_footers():
    data = snapshot()
    template = data["ledger"]["installments"][0]
    data["ledger"]["installments"] = [dict(template, sequence=i) for i in range(1, 121)]
    data["ledger"]["summary"]["installment_count"] = 120
    data["period_history"] = [dict(data["period_history"][0], id=f"row-{i}",
                                   reference=f"Unique receipt {i:03d} " + "longreference" * 15) for i in range(60)]
    result = render_report(data)
    reader = PdfReader(BytesIO(result))
    rendered = text(result)
    assert len(reader.pages) > 4
    assert "Unique receipt 059" in rendered and "120" in rendered
    for index, page in enumerate(reader.pages, 1):
        assert f"Page {index} of {len(reader.pages)}" in page.extract_text()
    assert_inside_pages(result)


def test_missing_schedule_is_unknown_instead_of_zero_and_undated_refund_is_explicit():
    data = deepcopy(snapshot())
    data["loan"].update(status="needs_schedule", next_due_cents=0, past_due_cents=0)
    data["ledger"]["installments"] = []
    data["ledger"]["summary"].update(installment_count=0, scheduled_cents=0, paid_cents=0, remaining_scheduled_cents=0)
    data["period_summary"].update(refunds_recorded_cents=None, known_refunds_recorded_cents=1200, undated_refund_count=1)
    rendered = text(render_report(data))
    assert "No contractual schedule recorded" in rendered
    assert "No contractual repayment schedule is recorded" in rendered
    assert "known dated subtotal is $12.00" in rendered
    assert rendered.count("Not established") >= 7


def test_money_formats_exact_cents_and_keeps_unknown_and_negative_values():
    assert _money(1005) == "$10.05"
    assert _money(-1) == "-$0.01"
    assert _money(0) == "$0.00"
    assert _money(None) == "Not established"
    assert _money("NaN") == "Not established"
    assert _money("bad") == "Not established"
    assert _money("1.25", cents=False) == "$1.25"
