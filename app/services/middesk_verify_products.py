"""Allowlisted evidence from completed, business-level Middesk orders."""

import re

from app.services.middesk_verify_evidence import (
    MAX_ITEMS,
    _belongs_to_business,
    _check_label,
    _date,
    _object,
    _rows,
    _state,
    _website,
)


def _record(title: str, fields: dict, *, name: str | None = None) -> dict | None:
    if not any(fields.values()) and not name:
        return None
    return {
        "title": name or title,
        "fields": [{"label": k, "value": v} for k, v in fields.items() if v],
    }


def _yes_no(value) -> str | None:
    return ("Yes" if value else "No") if isinstance(value, bool) else None


def _reference(value) -> str | None:
    # Court and filing numbers may be long digit strings. Limit this exception
    # to those specific identifiers, never arbitrary provider messages.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ./()_:#-]{0,79}", value):
        if not re.search(r"mk_(live|test)_|://", value, flags=re.I):
            return value
    return None


def _amount(cents) -> str | None:
    if type(cents) is int and 0 <= cents < 10**18:
        return f"${cents // 100:,}.{cents % 100:02d}"
    return None


def _join(values) -> str:
    text = ", ".join(item for item in values if item)
    return text if len(text) <= 240 else text[:239] + "…"


def _lien(row: dict) -> dict | None:
    title = {"ucc": "UCC filing", "federal": "Federal tax lien", "state": "State tax lien"}[row["type"]]
    fields = {
        "Filing number": _reference(row.get("file_number")),
        "State": _state(row.get("state")),
        "Status": _check_label(row.get("status")) or _check_label(row.get("status_category")),
        "Filed": _date(row.get("filing_date")),
        "Secured parties": _join(
            _check_label(party.get("name")) or _check_label(party.get("organization_name"))
            for party in _rows(row.get("secured_parties"), 20)
        ),
    }
    if row["type"] == "ucc":
        fields.update({
            "Lapse date": _date(row.get("lapse_date")),
            "Collateral type": _check_label(row.get("collateral_type")),
            "Negative pledge": _yes_no(row.get("negative_pledge")),
            "Loan principal": _amount(row.get("loan_principal_amount_cents")),
        })
    else:
        fields["Liability"] = _amount(row.get("liability_cents"))
    return _record(title, fields)


def _litigation(row: dict) -> dict | None:
    # Middesk's legal records guide and object reference use different
    # spellings. Report judgment amounts individually, never as a balance due.
    judgments = _rows(row.get("judgments", row.get("judgment")), 20)
    return _record("Litigation", {
        "Case number": _reference(row.get("case_number")),
        "Status": _check_label(row.get("case_status")),
        "Case type": _check_label(row.get("case_type")),
        "Business role": _check_label(row.get("party_type")),
        "Filed": _date(row.get("filing_date")),
        "Jurisdiction": _check_label(row.get("jurisdiction")) or _check_label(row.get("jurisdictions")),
        "State": _state(row.get("jurisdiction_state")),
        "Judgment amounts": _join(_amount(item.get("amount_cents")) for item in judgments),
    }, name=_check_label(row.get("case_name")))


def _bankruptcy(row: dict) -> dict | None:
    chapter = row.get("chapter")
    return _record("Bankruptcy", {
        "Case number": _reference(row.get("case_number")),
        "Chapter": str(chapter) if type(chapter) in (int, str) and re.fullmatch(r"[0-9]{1,2}", str(chapter)) else None,
        "Court": _check_label(row.get("court")),
        "Filed": _date(row.get("filing_date")),
        "Status": _check_label(row.get("status")),
        "Closed": _date(row.get("closed_date")),
        "Disposition": _check_label(row.get("disposition")),
    })


def _codes(values) -> str:
    if not isinstance(values, list):
        return ""
    return _join(code for code in values[:20] if isinstance(code, str) and re.fullmatch(r"[0-9]{2,6}", code))


def _industry(row: dict) -> dict | None:
    score = row.get("score")
    labels = row.get("prohibited_labels")
    return _record("Industry", {
        "Classification": _check_label(row.get("classification_system")),
        "Sector": _check_label(row.get("sector")),
        "NAICS": _codes(row.get("naics_codes")),
        "SIC": _codes(row.get("sic_codes")),
        "MCC": _codes(row.get("mcc_codes")),
        "Confidence": f"{score:.1%}" if type(score) in (float, int) and 0 <= score <= 1 else None,
        "High risk": _yes_no(row.get("high_risk")),
        "Prohibited labels": _join(_check_label(label) for label in labels[:20]) if isinstance(labels, list) else None,
    }, name=_check_label(row.get("name")))


def _web(row: dict) -> dict | None:
    domain = _object(row.get("domain"))
    host = domain.get("domain") or _website(row) or row.get("url")
    if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.-]{1,160}", host):
        host = None
    return _record("Web analysis", {
        "Domain": host,
        "Status": _check_label(row.get("status")),
        "Category": _check_label(row.get("category")),
        "Created": _date(domain.get("creation_date")),
        "Expires": _date(domain.get("expiration_date")),
        "Parked": _yes_no(row.get("parked")),
        "Redirected": _yes_no(domain.get("redirected")),
        "Business name match": _yes_no(row.get("business_name_match")),
    })


_PROJECTORS = {
    "web_analysis": _web,
    "industry_classification": _industry,
    "ucc_liens": _lien,
    "tax_liens": _lien,
    "litigations": _litigation,
    "bankruptcies": _bankruptcy,
}
_LIEN_TYPES = {"ucc_liens": ("ucc",), "tax_liens": ("federal", "state")}


def product_results(business: dict, product: str) -> tuple[int | None, list[dict]]:
    """Call only for an associated, completed order. A missing array is unknown."""
    project = _PROJECTORS.get(product)
    if project is None:
        return None, []
    if product == "web_analysis":
        rows = [business.get("website")]
    elif product == "industry_classification":
        industry = _object(business.get(product))
        if industry.get("status", "completed") != "completed" or not _belongs_to_business(industry, business):
            return None, []
        rows = industry.get("categories")
    elif product in _LIEN_TYPES:
        rows = business.get("liens")
    else:
        rows = business.get(product)
    if not isinstance(rows, list):
        return None, []

    records = []
    count = 0
    certain = True
    for row in rows:
        if not isinstance(row, dict) or not _belongs_to_business(row, business):
            certain = False
            continue
        if product in _LIEN_TYPES:
            if row.get("type") not in ("ucc", "federal", "state", "attachment", "judgment"):
                certain = False
                continue
            if row["type"] not in _LIEN_TYPES[product]:
                continue
        count += 1
        if len(records) < MAX_ITEMS:
            result = project(row)
            if result is not None:
                records.append(result)
            else:
                certain = False
    return count if certain else None, records
