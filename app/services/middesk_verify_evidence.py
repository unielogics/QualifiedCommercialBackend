"""Project provider responses into the staff research fields we can safely show."""

import re
from datetime import date
from urllib.parse import urlsplit
from uuid import UUID

from app.schemas.middesk_verify_research import VerifyResearchDetails, VerifyUccRead

VERIFY_CHECK_STATUS = {
    "success": "match", "warning": "review", "failure": "no_match", "pending": "pending",
}
UCC_PRODUCT = "ucc_liens"
UCC_ORDER_STATUS = {
    "created": "pending", "pending": "pending", "audited": "pending", "rejected": "failed",
    "completed": "complete", "approved": "complete",
}
MAX_ITEMS = 50


def _object(value):
    return value if isinstance(value, dict) else {}


def _rows(value, limit=MAX_ITEMS):
    if isinstance(value, list):
        return [row for row in value[:limit] if isinstance(row, dict)]
    return []


def _text(value, limit=180):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or re.search(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", value):
        return None
    return value[:limit]


def _key(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) else None


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T[^ ]+)?", value):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _state(value):
    return value.upper() if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{2}", value) else None


def _strings(entries):
    return list(dict.fromkeys(entry for entry in entries if entry is not None))


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _sources(item):
    raw = item.get("sources")
    return [raw] if isinstance(raw, dict) else _rows(raw, 100)


def _source_types(item):
    return _strings(_key(source.get("type")) for source in _sources(item))


def _lien_references(item):
    liens = [source for source in _sources(item) if source.get("type") == "lien"]
    return {
        "lien_source_count": len(liens) if liens else None,
        "lien_source_states": _strings(_state(_object(source.get("metadata")).get("state")) for source in liens),
    }


def _website(value):
    url = _text(value.get("url") if isinstance(value, dict) else value, 255)
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None:
            return parsed.netloc
    except ValueError:
        pass
    return None


def _check_label(value):
    text = _text(value, 160)
    if text and not re.search(r"(?:\d[\d ()-]{7,}\d)|[@<>{}]|https?://|mk_(?:live|test)_", text, flags=re.I):
        return text
    return None


def _check(row):
    key = _key(row.get("key"))
    category = _key(row.get("category"))
    status = row.get("status")
    if key is None or category is None or not isinstance(status, str):
        return None
    # Task messages can contain submitted identifiers. Use the short provider labels
    # with a check-key fallback and omit the raw message.
    label = _check_label(row.get("label")) or " ".join(
        part.upper() if part in {"sos", "tin", "ucc", "ofac", "ein", "usps"} else part.capitalize()
        for part in key.split("_") if part
    )
    result = VERIFY_CHECK_STATUS.get(status, "unavailable")
    if category == "business_connections" and result == "no_match":
        result = "review"
    return {"category": category, "label": label, "sub_label": _check_label(row.get("sub_label")), "status": result}


def website_host(data: dict) -> str | None:
    return _website(_object(data.get("submitted")).get("website")) or _website(data.get("website"))


def details_for(data: dict) -> dict:
    names = [
        {"name": name, "type": _key(row.get("type")),
         "submitted": row["submitted"] if isinstance(row.get("submitted"), bool) else None,
         "source_types": _source_types(row), **_lien_references(row)}
        for row in _rows(data.get("names")) if (name := _text(row.get("name")))
    ]
    addresses = []
    for row in _rows(data.get("addresses")):
        line1 = _text(row.get("address_line1"), 255)
        full_address = _text(row.get("full_address"), 350)
        if line1 or full_address:
            addresses.append({
                "line1": line1, "line2": _text(row.get("address_line2"), 255), "city": _text(row.get("city")),
                "state": _state(row.get("state")), "postal_code": _text(row.get("postal_code"), 15),
                "full_address": full_address, "property_type": _text(row.get("property_type"), 60),
                "deliverable": row["deliverable"] if isinstance(row.get("deliverable"), bool) else None,
                "risk_rating": _text(_object(row.get("rating")).get("risk_rating"), 60),
                "location_count": _count(row.get("location_count")),
                "source_types": _source_types(row), **_lien_references(row),
            })
    people = [
        {"name": name, "titles": _strings(_text(title.get("title"), 80) for title in _rows(row.get("titles"), 20)),
         "source_types": _source_types(row)}
        for row in _rows(data.get("people")) if (name := _text(row.get("name")))
    ]
    registrations = [
        {"name": _text(row.get("name")), "state": _state(row.get("state")), "status": _text(row.get("status"), 80),
         "sub_status": _text(row.get("sub_status"), 80), "jurisdiction": _text(row.get("jurisdiction"), 80),
         "entity_type": _text(row.get("entity_type"), 80), "file_number": _text(row.get("file_number"), 80),
         "filing_date": _date(row.get("registration_date"))}
        for row in _rows(data.get("registrations"))
    ]
    formation = _object(data.get("formation"))
    return VerifyResearchDetails(
        name=_text(data.get("name")), website=website_host(data), names=names,
        addresses=addresses, people=people, registrations=[row for row in registrations if any(row.values())],
        formation={"date": _date(formation.get("formation_date")), "state": _state(formation.get("formation_state")),
                   "entity_type": _text(formation.get("entity_type"), 80), "status": _text(formation.get("status"), 80)}
        if formation else None,
        checks=[check for task in _rows(_object(data.get("review")).get("tasks"), 100) if (check := _check(task))],
        watchlist_hit_count=_count(_object(data.get("watchlist")).get("hit_count")),
    ).model_dump(mode="json", exclude_none=True)


def connections_for(data: dict) -> dict:
    connections = []
    for row in _rows(data.get("data")):
        if not (name := _text(row.get("name"))):
            continue
        confidence = row.get("confidence")
        connections.append({
            "name": name,
            "confidence": confidence if type(confidence) in (int, float) and 0 <= confidence <= 1 else None,
            "people": _strings(_text(item.get("name")) for item in _rows(row.get("connecting_people"), 20)),
            "addresses": _strings(_text(item.get("full_address"), 350)
                                   for item in _rows(row.get("connecting_addresses"), 20)),
            "businesses": _strings(_text(item.get("name")) for item in _rows(row.get("connecting_businesses"), 20)),
        })
    total = data.get("total_count")
    count = total if type(total) is int and len(connections) <= total <= 250 else None
    if count is None and data.get("has_more") is False:
        count = len(connections)
    return {"connections": connections, "connections_count": count}


def provider_order_id(order: dict) -> str | None:
    order_id = order.get("id")
    if isinstance(order_id, str):
        try:
            return str(UUID(order_id))
        except ValueError:
            pass
    return None


def _reported_cents(value: object) -> int | None:
    # Preserve zero and reject floats, booleans, or values unsafe for JSON clients.
    return value if type(value) is int and 0 <= value <= 9007199254740991 else None


def _filing(row):
    documents = row.get("documents")
    # A truncated number could incorrectly match a different debt link on refresh.
    number = _text(row.get("file_number"), 81)
    return {
        "loan_principal_amount_cents": _reported_cents(row.get("loan_principal_amount_cents")),
        "liability_cents": _reported_cents(row.get("liability_cents")),
        "filing_number": number if number and len(number) <= 80 else None,
        "status": _text(row.get("status"), 80) or _text(row.get("status_category"), 80),
        "state": _state(row.get("state")), "filing_date": _date(row.get("filing_date")), "lapse_date": _date(row.get("lapse_date")),
        "secured_parties": _strings(
            _text(party.get("name")) or _text(party.get("organization_name"))
            for party in _rows(row.get("secured_parties"), 20)
        ),
        "collateral": _text(row.get("collateral"), 500), "collateral_type": _text(row.get("collateral_type"), 120),
        "document_count": len(documents) if isinstance(documents, list) else 0,
    }


def _belongs_to_business(row: dict, business: dict) -> bool:
    # Some embedded records omit the redundant parent ID. When present it
    # must agree with the business and must never be a people search result.
    return (
        row.get("owner_type") in (None, "Business", "business")
        and row.get("business_id", business.get("id")) == business.get("id")
        and row.get("owner_id", business.get("id")) == business.get("id")
    )


def ucc_result(order: dict, business: dict) -> dict:
    liens = business.get("liens")
    status = order.get("status")
    state = UCC_ORDER_STATUS.get(status, "unavailable") if isinstance(status, str) else "unavailable"
    if state != "complete" or not isinstance(liens, list):
        return VerifyUccRead(status=state).model_dump(mode="json")
    business_liens = [row for row in liens if isinstance(row, dict) and row.get("type") == "ucc" and _belongs_to_business(row, business)]
    typed = all(isinstance(row, dict) and _belongs_to_business(row, business) and row.get("type") in ("ucc", "state", "federal") for row in liens)
    return VerifyUccRead(
        status=state, filing_count=len(business_liens) if typed else None,
        filings=[_filing(row) for row in business_liens[:MAX_ITEMS]],
    ).model_dump(mode="json")
