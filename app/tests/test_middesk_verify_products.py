"""Middesk product evidence from synthetic business payloads only."""

import json

import pytest

from app.services.middesk_verify_evidence import ucc_result
from app.services.middesk_verify_products import product_results


def test_ucc_summary_never_links_by_truncated_reference():
    entry = {
        "type": "ucc", "file_number": "A" * 81, "status_category": "active",
        "secured_parties": [{"organization_name": "Fictional Advance LLC"}],
    }
    result = ucc_result({"status": "completed"}, {"id": "this", "liens": [entry]})
    filing = result["filings"][0]
    assert filing["filing_number"] is None
    assert filing["secured_parties"] == ["Fictional Advance LLC"]
    assert filing["status"] == "active"


def test_ucc_summary_preserves_only_reported_amounts_for_this_business():
    liens = [
        {"type": "ucc", "file_number": "1", "loan_principal_amount_cents": 105051, "liability_cents": 0},
        {"type": "ucc", "file_number": "2"},
        {"type": "ucc", "file_number": "3", "loan_principal_amount_cents": True, "liability_cents": -5},
        {"type": "ucc", "file_number": "4", "loan_principal_amount_cents": 102.5, "liability_cents": 2**53},
        {"type": "ucc", "file_number": "5", "business_id": "other", "liability_cents": 123},
        {"type": "federal", "liability_cents": 123},
    ]
    result = ucc_result({"status": "completed"}, {"id": "this", "liens": liens})
    assert [(f["filing_number"], f["loan_principal_amount_cents"], f["liability_cents"])
            for f in result["filings"]] == [
        ("1", 105051, 0), ("2", None, None), ("3", None, None), ("4", None, None)
    ]



def _fields(record):
    return {field["label"]: field["value"] for field in record["fields"]}


def test_distinguish_business_ucc_and_federal_state_tax_in_same_payload():
    business = {
        "id": "business",
        "liens": [
            {
                "type": "ucc", "state": "nj", "status": "open", "file_number": "202412345678",
                "filing_date": "2024-11-15", "lapse_date": "2029-11-15", "negative_pledge": False,
                "secured_parties": [{"name": "Example Bank"}],
                "loan_principal_amount_cents": 25000000,
                "documents": [{"url": "https://secret.example/signature"}],
            },
            {"type": "state", "state": "PA", "status_category": "closed", "liability_cents": 0},
            {
                "type": "federal", "state": "NJ", "status": "open", "liability_cents": 110001,
                "owner_type": "Business", "owner_id": "business", "business_id": "business",
            },
            {"type": "judgment"},
            {"type": "attachment"},
        ],
    }
    count, ucc = product_results(business, "ucc_liens")
    assert count == len(ucc) == 1
    assert _fields(ucc[0]) == {
        "Filing number": "202412345678", "State": "NJ", "Status": "open",
        "Filed": "2024-11-15", "Lapse date": "2029-11-15", "Negative pledge": "No",
        "Secured parties": "Example Bank", "Loan principal": "$250,000.00",
    }
    count, tax = product_results(business, "tax_liens")
    assert count == len(tax) == 2
    assert [row["title"] for row in tax] == ["State tax lien", "Federal tax lien"]
    assert _fields(tax[0]) == {"State": "PA", "Status": "closed", "Liability": "$0.00"}
    assert _fields(tax[1])["Liability"] == "$1,100.01"
    assert "secret" not in json.dumps([ucc, tax])


@pytest.mark.parametrize(
    "product, business",
    [
        ("litigations", {"litigations": []}),
        ("bankruptcies", {"bankruptcies": []}),
        ("tax_liens", {"liens": [{"type": "ucc", "state": "TX"}]}),
        ("ucc_liens", {"liens": [{"type": "federal", "state": "NJ"}]}),
        ("industry_classification", {"industry_classification": {"categories": [], "status": "completed"}}),
    ],
)
def test_only_explicit_results_can_prove_zero(product, business):
    assert product_results(business, product) == (0, [])
    assert product_results({}, product) == (None, [])


@pytest.mark.parametrize(
    "product, business",
    [
        ("litigations", {"id": "a", "litigations": [{"business_id": "b", "case_name": "wrong business"}]}),
        ("bankruptcies", {"bankruptcies": [None, {}, 1]}),
        ("tax_liens", {"liens": [{"type": "personal"}]}),
        ("tax_liens", {"liens": [{"owner_type": "Person", "type": "state", "status": "open"}]}),
        ("ucc_liens", {"liens": [{"type": ["ucc"]}]}),
        ("web_analysis", {"website": {}}),
        ("web_analysis", {"website": {"url": "https://user:password@private.example"}}),
        ("industry_classification", {"industry_classification": {"categories": [], "status": "failed"}}),
        ("industry_classification", {"industry_classification": {"categories": [], "status": "pending"}}),
        ("people_bankruptcies", {"people_bankruptcies": [{"court": "other"}]}),
    ],
)
def test_malformed_incomplete_or_unrelated_evidence_is_unknown(product, business):
    assert product_results(business, product) == (None, [])


def test_legal_cases_report_role_judgments_and_chapter_without_docket_text():
    business = {
        "litigations": [
            {
                "case_name": "Example Bank v. Example Company", "case_number": "2024-CV-12",
                "case_status": "CLOSED", "case_type": "Debt collection", "party_type": "defendant",
                "jurisdiction": "Federal", "jurisdiction_state": "NJ", "filing_date": "2024-06-03",
                "judgments": [{"amount_cents": 501023, "text": "secret"}],
            },
            {
                "judgment": [{"amount_cents": None}, {"amount_cents": 200}],
                "jurisdictions": "Example Court",
            },
        ],
        "bankruptcies": [{
            "case_number": "24-234", "chapter": 11, "court": "Example Court",
            "status": "open", "closed_date": "2024-02-31", "case_updates": [{"description": "secret"}],
        }],
    }
    count, cases = product_results(business, "litigations")
    assert count == 2
    assert cases[0]["title"] == "Example Bank v. Example Company"
    assert _fields(cases[0]) == {
        "Case number": "2024-CV-12", "Status": "CLOSED", "Case type": "Debt collection",
        "Business role": "defendant", "Jurisdiction": "Federal", "State": "NJ", "Filed": "2024-06-03",
        "Judgment amounts": "$5,010.23",
    }
    assert _fields(cases[1]) == {"Judgment amounts": "$2.00", "Jurisdiction": "Example Court"}
    count, filings = product_results(business, "bankruptcies")
    assert count == 1
    assert _fields(filings[0]) == {
        "Case number": "24-234", "Chapter": "11", "Court": "Example Court", "Status": "open",
    }
    assert "secret" not in json.dumps([cases, filings])


def test_website_and_industry_are_independent_and_omit_sensitive_fields():
    business = {
        "website": {
            "url": "https://example.org/?token=secret",
            "pages": [{"text": "secret"}], "error": "secret",
            "parked": False, "status": "online", "business_name_match": True,
            "domain": {"creation_date": "2010-07-30T01:02:03.000Z", "redirected": True},
        },
        "industry_classification": {
            "status": "completed", "categories": [{
                "name": "Software", "classification_system": "NAICS", "score": 0.85,
                "naics_codes": ["511210", "secret"], "mcc_codes": ["5734"], "sic_codes": ["7372"],
                "high_risk": True, "prohibited_labels": ["Sensitive", "secret@example.org"],
            }],
        },
    }
    count, websites = product_results(business, "web_analysis")
    assert count == 1
    assert _fields(websites[0]) == {
        "Domain": "example.org", "Status": "online", "Created": "2010-07-30", "Redirected": "Yes",
        "Parked": "No", "Business name match": "Yes",
    }
    count, categories = product_results(business, "industry_classification")
    assert count == 1
    assert categories[0]["title"] == "Software"
    assert _fields(categories[0]) == {
        "Classification": "NAICS", "Confidence": "85.0%", "NAICS": "511210", "MCC": "5734",
        "SIC": "7372", "High risk": "Yes", "Prohibited labels": "Sensitive",
    }
    assert "secret" not in json.dumps([websites, categories])


def test_limit_records_without_undercounting_or_hiding_partial_results():
    cases = [{"case_number": f"CV-{i}"} for i in range(60)]
    count, rows = product_results({"litigations": cases}, "litigations")
    assert count == 60 and len(rows) == 50
    count, rows = product_results({"litigations": [None, cases[0]]}, "litigations")
    assert count is None and len(rows) == 1
