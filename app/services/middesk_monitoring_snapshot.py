"""Derive bounded, stable fields from a verified sandbox business response."""

import re

FINDING_STATES = frozenset({"passed", "needs_review", "failed", "pending"})
BUSINESS_STATES = {
    "in_review": "In review",
    "approved": "Approved",
    "rejected": "Rejected",
}


def _text(value, limit=160) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value[:2000]).split())
    value = re.sub(r"\b(?:\d{3}-\d{2}-\d{4}|\d{2}-?\d{7})\b", "[tax identifier]", value)
    return value[:limit] or None


def _address(row: dict) -> str | None:
    if full_address := _text(row.get("full_address"), 350):
        return full_address
    street = _text(row.get("address_line1"))
    if not street:
        return None
    locality = " ".join(
        part for key in ("state", "postal_code") if (part := _text(row.get(key), 20))
    )
    return ", ".join(part for part in (street, _text(row.get("city")), locality) if part)


def _registration(row: dict) -> str | None:
    jurisdiction = _text(row.get("state") or row.get("jurisdiction"), 80)
    status = _text(row.get("status"), 80)
    if not jurisdiction and not status:
        return None
    return " · ".join(
        part
        for part in (
            jurisdiction, status, _text(row.get("sub_status"), 120),
            _text(row.get("registration_type"), 80), _text(row.get("name"), 120),
            _collection(row.get("addresses"), _address),
        )
        if part
    )[:400]


def _collection(value, describe) -> str | None:
    if not isinstance(value, list) or len(value) > 100:
        return None
    formatted = [describe(row) for row in value if isinstance(row, dict)]
    entries = sorted({item for item in formatted if item}, key=lambda item: (item.casefold(), item))
    if not entries:
        return None if value else "None reported"
    if len(entries) > 12:
        entries = [*entries[:12], f"{len(entries) - 12} more"]
    return " / ".join(entries)[:1500]


def snapshot_for(findings: list, data: dict) -> list[dict]:
    rows = {}
    for finding in findings[:20]:
        if not isinstance(finding, dict) or finding.get("status") not in FINDING_STATES:
            continue
        key = finding.get("key")
        if isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key):
            rows[key] = {
                "key": key,
                "label": _text(finding.get("label")) or key,
                "status": finding["status"],
                "detail": _text(finding.get("detail"), 500),
            }

    formation = data.get("formation")
    formation_detail = None
    if isinstance(formation, dict):
        formation_detail = " · ".join(
            part for key in ("entity_type", "formation_state", "formation_date")
            if (part := _text(formation.get(key), 80))
        ) or None
    for key, label, detail in (
        ("fact:business_name", "Reported business name", _text(data.get("name"))),
        ("fact:business_status", "Business record status", BUSINESS_STATES.get(str(data.get("status")))),
        ("fact:office_addresses", "Reported business addresses", _collection(data.get("addresses"), _address)),
        ("fact:formation", "Business formation", formation_detail),
        ("fact:registrations", "Reported registrations", _collection(data.get("registrations"), _registration)),
    ):
        if detail is not None:
            rows[key] = {"key": key, "label": label, "status": "observed", "detail": detail}
    return [rows[key] for key in sorted(rows)]


def compare(previous: list[dict], current: list[dict]) -> tuple[list[dict], list[dict]]:
    before = {row["key"]: row for row in previous}
    after = {row["key"]: row for row in current}
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if key.startswith("fact:") and not (old and new):
            # Older reports and some provider snapshots omit optional business fields.
            # Learn a first observed value or retain the last one without a false change.
            if old is not None:
                after[key] = old
            continue

        def value(row):
            return {"status": row["status"], "detail": row["detail"]} if row else None

        old_value, new_value = value(old), value(new)
        if old_value != new_value:
            changes.append({
                "key": key,
                "label": (new or old)["label"],
                "before": old_value,
                "after": new_value,
            })
    return [after[key] for key in sorted(after)], changes
