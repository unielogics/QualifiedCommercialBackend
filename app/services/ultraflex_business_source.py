"""Bind a saved business to the Middesk response the applicant reviewed."""

from fastapi import HTTPException

from app.services.middesk_prefill import BusinessSuggestions
from app.services.middesk_prefill_cache import bind_snapshot
from app.services.ultraflex_tax_id import read_tax_id, save_tax_id


def _source_fields(snapshot):
    suggestions = snapshot.suggestions
    industry = suggestions.get("industry") or {}
    return {
        "legal_name": suggestions["legal_name"],
        "dba_name": suggestions.get("dba_name"),
        "entity_type": suggestions.get("entity_type"),
        "formation_date": suggestions.get("formation_date"),
        "industry_description": industry.get("description"),
        "naics_code": industry.get("naics"),
        "website": suggestions.get("website"),
        # Registration is distinct from the operating start date.
        "start_month": None,
        "start_year": None,
    }


def public_source(draft):
    snapshot = draft.middesk_prefill
    if snapshot is None:
        return None
    return {
        "lookup_id": str(snapshot.id),
        "fetched_at": snapshot.fetched_at,
        "suggestions": BusinessSuggestions.model_validate(snapshot.suggestions).model_dump(mode="json"),
    }


def apply_source(business, snapshot, *, detach=False):
    if snapshot is None:
        return business
    fields = _source_fields(snapshot)
    result = {key: value for key, value in business.items() if key not in fields}
    if not detach:
        result.update({key: value for key, value in fields.items() if value is not None})
    return result


async def save_source(db, draft, payload):
    """Record the receipt and discard the old binding when the company changes."""
    original = draft.middesk_prefill
    ein_supplied = "tax_id" in payload.model_fields_set
    if not ein_supplied and payload.prefill_id is None:
        return False, None
    prior_ein = await read_tax_id(db, draft) if original is not None and ein_supplied else None
    if ein_supplied:
        ein = payload.tax_id.get_secret_value() if payload.tax_id else None
    else:
        ein = await read_tax_id(db, draft)
    changed_ein = ein_supplied and (original is None or ein != prior_ein)
    selected = None if changed_ein else original
    if payload.prefill_id is not None and (selected is None or selected.id != payload.prefill_id):
        selected = await bind_snapshot(db, payload.prefill_id, ein) if ein else None
        if selected is None:
            raise HTTPException(409, {
                "code": "ultraflex_prefill_lookup_required",
                "message": "Look up the current EIN again and review the returned business details.",
            })
    if changed_ein:
        await save_tax_id(draft, payload.tax_id)
    if selected is not original:
        draft.middesk_prefill = selected
        draft.middesk_prefill_id = selected.id if selected is not None else None
    detached = original if changed_ein and selected is None else None
    return changed_ein, detached


def require_confirmable_business(business, *, matched):
    address = business.get("address") or {}
    if not (business.get("legal_name") and business.get("entity_type")
            and all(address.get(key) for key in ("line1", "city", "state", "zip"))):
        if matched and not business.get("entity_type"):
            raise HTTPException(422, {
                "code": "ultraflex_prefill_review_required",
                "message": "Middesk did not return a supported business type. Contact our team to review the record.",
            })
        raise HTTPException(422, "Confirm the complete legal name, business type, and address.")
    if not matched and any(len(business.get(key) or "") > 50 for key in ("legal_name", "dba_name")):
        raise HTTPException(422, "Business names can be up to 50 characters on a manually entered application.")


def require_submittable_source(draft, business):
    """Reject stale client identity before validation can create a lender submission."""
    snapshot = draft.middesk_prefill
    if snapshot is None:
        return {}
    if not (draft.business or {}).get("confirmed"):
        raise HTTPException(409, {
            "code": "ultraflex_prefill_business_changed",
            "message": "Review the saved Middesk business details before submitting.",
        })
    fields = _source_fields(snapshot)
    if not fields["entity_type"] or any(len(fields[key] or "") > 50 for key in ("legal_name", "dba_name")):
        raise HTTPException(422, {
            "code": "ultraflex_prefill_review_required",
            "message": "The saved Middesk business details need to be reviewed by our team before submission.",
        })
    identity = {key: fields[key] for key in ("legal_name", "dba_name", "entity_type", "start_month", "start_year")}
    for key in ("legal_name", "dba_name"):
        expected = (identity[key] or "").strip()
        received = (getattr(business, key) or "").strip()
        if expected != received:
            raise HTTPException(409, {
                "code": "ultraflex_prefill_business_changed",
                "message": "Review the saved Middesk business name before submitting.",
            })
    if business.entity_type != identity["entity_type"]:
        raise HTTPException(409, {
            "code": "ultraflex_prefill_business_changed",
            "message": "Review the saved Middesk business type before submitting.",
        })
    return identity
