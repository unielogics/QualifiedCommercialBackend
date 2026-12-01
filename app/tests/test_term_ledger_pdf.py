"""The two schedules preserve row detail and uncertainty across page boundaries."""

from uuid import uuid4

import fitz

from app.services import term_ledger_pdf


def render(kind, **source):
    layout = term_ledger_pdf.print_layout(kind, **source)
    return term_ledger_pdf.print_documents({kind: layout})[kind]


def sample_pdf(kind, rows):
    assets = [
        {
            "id": str(index),
            "asset_type": "jewelry",
            "description": f"Jewelry lot {index:03d}",
            "owner_name": "López & Sons",
            "estimated_value": "2500.00",
            "existing_liens_total": 0,
            "available_lien_amount": 1700,
            "proposed_pledge_amount": 1500,
            "currency": "USD",
        }
        for index in range(rows)
    ]
    costs = [
        {
            "id": str(index),
            "category": "closing_cost",
            "label": f"Inspection {index:03d}",
            "payer": "borrower",
            "recipient": "Survey & Co.",
            "value": 125,
            "timing": "closing",
            "settlement": "separate",
            "method": "fixed",
        }
        for index in range(rows)
    ]
    calculation = {
        "gross_loan_amount": 25000,
        "loan_currency": "USD",
        "investor_funding_amount": 18000,
        "rows": [
            {"id": row["id"], "total_amount": 125, "closing_amount": 125, "status": "calculated"}
            for row in costs
        ],
        "closing_costs_by_payer": {"borrower": 125 * rows, "investor": None, "sponsor": 0},
    }
    snapshot = (
        {"enabled": True, "assets": assets}
        if kind == "collateral_schedule"
        else {"currency": "USD", "rows": costs, "funding_mode": "single_investor"}
    )
    return render(
        kind,
        snapshot=snapshot,
        calculation=calculation,
        profile_id=uuid4(),
        version=7,
        term_kind="application_term_sheet",
        business_name="López & Sons",
    )


def test_long_schedules_are_separate_complete_and_paginated():
    for kind, label in (
        ("collateral_schedule", "Jewelry lot"),
        ("investment_closing_costs", "Inspection"),
    ):
        with fitz.open(stream=sample_pdf(kind, 55), filetype="pdf") as doc:
            assert len(doc) > 1
            pages = [page.get_text() for page in doc]
            text = " ".join(" ".join(pages).split())
            for index in range(55):
                assert f"{label} {index:03d}" in text
            assert all(f"Page {index} of {len(doc)}" in page for index, page in enumerate(pages, 1))
            assert "López & Sons" in text
            if kind == "collateral_schedule":
                assert "82,500.00" in text and "60.00%" in text and "Inspection" not in text
            else:
                assert "6,875.00" in text and "Unknown" in text and "Jewelry" not in text


def test_excluded_collateral_suppresses_retained_row_details():
    pdf = render(
        "collateral_schedule",
        snapshot={"enabled": False, "assets": [{"description": "Previously pledged jewelry"}]},
        calculation={},
        profile_id=uuid4(),
        version=1,
        term_kind="production_term_sheet",
    )
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = doc[0].get_text()
    assert "excludes collateral" in text and "Previously pledged" not in text


def test_long_unbroken_asset_identifier_keeps_amounts_on_the_page():
    asset = {
        "id": str(uuid4()),
        "description": "LOT" + "X" * 275 + "END",
        "currency": "USD",
        "estimated_value": 999999999999,
        "existing_liens_total": 199999999999,
        "available_lien_amount": 999999999999,
        "proposed_pledge_amount": 899999999999,
    }
    pdf = render(
        "collateral_schedule",
        snapshot={"enabled": True, "assets": [asset]},
        calculation={},
        profile_id=uuid4(),
        version=1,
        term_kind="application_term_sheet",
    )
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = doc[0].get_text()
        assert "END" in text and "899,999,999,999.00" in text and "90.00%" in text
