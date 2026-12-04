"""Proposed collateral is an audited disclosure, never a title/lien approval."""
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile
from app.models.financial_form_version import FinancialFormFamily, FinancialFormVersion
from app.schemas.investor_collateral import CollateralPatch, CollateralRead

EDIT_ROLES = {Role.SUPER_ADMIN, Role.LOAN_EXEC}


def require_staff(user):
    if user.role not in EDIT_ROLES:
        raise HTTPException(403, "Only authorized underwriting staff can manage proposed collateral")


def stored(profile):
    value = getattr(profile, "investor_collateral", None)
    return deepcopy(value) if isinstance(value, dict) else {}


def snapshot(profile):
    """Freeze the proposal, without UI options or inferred lendable amounts."""
    value = stored(profile)
    return {"enabled": bool(value.get("enabled")), "properties": value.get("properties") or [],
        "assets": value.get("assets") or [], "revision": int(value.get("revision") or 0),
        "updated_at": value.get("updated_at"), "updated_by_user_id": value.get("updated_by_user_id")}


def _amount(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result >= 0 else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def _percentage(numerator, denominator):
    if numerator is None or not denominator:
        return None
    return str((100 * numerator / denominator).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _money_text(amount):
    return format(amount, ".2f") if amount is not None else None


def collateral_ledger(snapshot, *, loan_amount=None, loan_currency=None):
    """Analyze only the supplied version. Missing amounts and currencies cannot be inferred."""
    amount_keys = ("estimated_value", "existing_liens_total", "available_lien_amount", "proposed_pledge_amount")
    groups = defaultdict(list)
    rows = {}
    for entry in [*(snapshot.get("properties") or []), *(snapshot.get("assets") or [])]:
        if not isinstance(entry, dict):
            continue
        amounts = {key: _amount(entry.get(key)) for key in amount_keys}
        value, liens = amounts["estimated_value"], amounts["existing_liens_total"]
        equity = max(Decimal(0), value - liens) if value is not None and liens is not None else None
        amounts["net_equity"] = equity
        groups[entry.get("currency") or "Unconfirmed"].append(amounts)
        if entry.get("id") is not None:
            rows[str(entry["id"])] = {"net_equity": _money_text(equity),
                                      "advance_pct": _percentage(amounts["proposed_pledge_amount"], value)}

    totals = {}
    loan_ltv = None
    for currency, entries in groups.items():
        sums = {}
        for key in (*amount_keys, "net_equity"):
            values = [entry[key] for entry in entries]
            sums[key] = sum(values) if currency != "Unconfirmed" and None not in values else None
        totals[currency] = {**{key: _money_text(value) for key, value in sums.items()},
                            "row_count": len(entries),
                            "advance_pct": _percentage(sums["proposed_pledge_amount"], sums["estimated_value"])}
        if snapshot.get("enabled") and len(groups) == 1 and currency == loan_currency and currency != "Unconfirmed":
            loan_ltv = _percentage(_amount(loan_amount), sums["estimated_value"])
    return {"rows": rows, "totals": totals, "loan_to_value_pct": loan_ltv}


async def property_options(db, profile):
    rows = (await db.execute(select(FinancialFormFamily, FinancialFormVersion).join(
        FinancialFormVersion, FinancialFormVersion.id == FinancialFormFamily.current_version_id).where(
        FinancialFormFamily.profile_id == profile.id, FinancialFormFamily.kind == "real_estate_schedule",
        FinancialFormVersion.status == "published"))).all()
    result = []
    for _family, version in rows:
        body = version.body or {}
        for row in body.get("properties") or []:
            mortgages = [item for item in body.get("mortgages") or [] if str(item.get("property_row_id")) == str(row.get("id")) and item.get("status") != "paid_off"]
            balances = [_amount(item.get("balance")) for item in mortgages]
            liens = sum(balances) if balances and all(value is not None for value in balances) else 0 if row.get("mortgage_status") == "free_clear" and not mortgages else None
            address = {"street": str(row.get("address") or ""), "city": str(row.get("city") or ""), "state": str(row.get("state") or ""), "postal_code": str(row.get("postal_code") or "")}
            estimated_value = _amount(row.get("estimated_value"))
            result.append({"id": str(row.get("id")), "label": ", ".join(value for value in address.values() if value), "address": address,
                "owner_name": row.get("legal_owner") or body.get("owner_name"), "property_type": row.get("property_type"),
                "estimated_value": float(estimated_value) if estimated_value is not None else None,
                "existing_liens_total": float(liens) if liens is not None else None,
                "currency": body.get("currency"), "currency_needs_confirmation": not bool(body.get("currency")), "version_id": str(version.id), "version_number": version.version_number,
                "valuation_date": row.get("valuation_date"), "source_file_ids": [str(version.pdf_file_id)] if version.pdf_file_id else []})
    return result


async def read(db, profile, user=None):
    from app.services.investor_report import safe_label
    from app.services.provenance import is_internal_package_output
    value = stored(profile)
    files = list((await db.execute(select(BucketFile).where(BucketFile.bucket_id == profile.primary_bucket_id,
        BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None)).order_by(BucketFile.created_at.desc()))).scalars().all()) if profile.primary_bucket_id else []
    warnings = ["Staff-disclosed collateral only. Title, valuation, lien priority and available lending capacity require review."]
    for row in [*(value.get("properties") or []), *(value.get("assets") or [])]:
        amount, estimated, liens = (_amount(row.get(key)) for key in ("available_lien_amount", "estimated_value", "existing_liens_total"))
        if amount is not None and estimated is not None and liens is not None and amount > max(0, estimated - liens):
            warnings.append("A declared available lien amount exceeds estimated value less disclosed liens; reconcile valuation and lien evidence.")
        pledge = _amount(row.get("proposed_pledge_amount"))
        if pledge is not None and amount is not None and pledge > amount:
            warnings.append("A proposed pledge exceeds the declared available lien amount.")
        if pledge is not None and estimated is not None and liens is not None and pledge > max(0, estimated - liens):
            warnings.append("A proposed pledge exceeds estimated value less disclosed liens.")
    return CollateralRead(profile_id=profile.id, enabled=value.get("enabled", False), properties=value.get("properties") or [], assets=value.get("assets") or [],
        revision=value.get("revision", 0), updated_at=value.get("updated_at"), updated_by_user_id=value.get("updated_by_user_id"),
        can_edit=bool(user and user.role in EDIT_ROLES), property_options=await property_options(db, profile),
        source_file_options=[{"id": str(file.id), "label": safe_label(file.file_name),
            "created_at": file.created_at.isoformat() if getattr(file, "created_at", None) else None}
            for file in files if not is_internal_package_output(file)],
        warnings=list(dict.fromkeys(warnings)), ledger=collateral_ledger(value))


def _save_rows(rows, previous):
    saved = {str(row["id"]): row for row in previous}
    result = []
    for row in rows:
        body = row.model_dump(mode="json")
        # Editors released before pledge allocation omit the field. Only an
        # explicit null clears a previously entered amount on the same row.
        if "proposed_pledge_amount" not in row.model_fields_set:
            body["proposed_pledge_amount"] = saved.get(str(row.id), {}).get("proposed_pledge_amount")
        result.append(body)
    return result


async def update(db, profile, payload: CollateralPatch, user):
    require_staff(user)
    locked = (await db.execute(select(ApplicationProfile).where(ApplicationProfile.id == profile.id).with_for_update()
        .execution_options(populate_existing=True))).scalar_one()
    before = stored(locked)
    if int(before.get("revision", 0)) != payload.expected_revision:
        raise HTTPException(409, "Collateral changed; reload the saved details before saving")
    properties = _save_rows(payload.properties, before.get("properties") or [])
    # Legacy property-only clients must never erase newer asset disclosures.
    assets = (_save_rows(payload.assets, before.get("assets") or []) if "assets" in payload.model_fields_set
        else deepcopy(before.get("assets") or []))
    # An exclusion toggle from older clients keeps the evidence in both lists.
    if not payload.enabled:
        if not properties:
            properties = deepcopy(before.get("properties") or [])
        if not assets:
            assets = deepcopy(before.get("assets") or [])
    if payload.removed_row_ids:
        removed = {str(row_id) for row_id in payload.removed_row_ids}
        properties = [row for row in properties if str(row["id"]) not in removed]
        assets = [row for row in assets if str(row["id"]) not in removed]
    rows = [*properties, *assets]
    if len({str(row["id"]) for row in rows}) != len(rows):
        raise HTTPException(422, "Collateral requires distinct row IDs")
    source_ids = {UUID(str(file_id)) for row in [*payload.properties, *payload.assets] for file_id in row.source_file_ids}
    if source_ids:
        from app.services.provenance import is_internal_package_output
        scoped = {file.id for file in (await db.execute(select(BucketFile).where(BucketFile.id.in_(source_ids),
            BucketFile.bucket_id == locked.primary_bucket_id, BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None)))).scalars().all() if not is_internal_package_output(file)}
        if scoped != source_ids:
            raise HTTPException(422, "Link only available documents from this application")
    valid_properties = {item["id"] for item in await property_options(db, locked)}
    retained_properties = {str(row.get("real_estate_property_id")) for row in before.get("properties", [])}
    if any(row.real_estate_property_id and str(row.real_estate_property_id) not in valid_properties | retained_properties for row in payload.properties):
        raise HTTPException(422, "Choose a property from this file's published real estate schedule")
    locked.investor_collateral = {"enabled": payload.enabled, "properties": properties, "assets": assets,
        "revision": payload.expected_revision + 1, "updated_at": datetime.now(UTC).isoformat(), "updated_by_user_id": str(user.id)}
    from app.services.application_profiles import log_profile_action
    await log_profile_action(db, locked, user, "investor_collateral.update", "Updated proposed collateral",
        metadata={"before": before, "after": locked.investor_collateral, "revision": payload.expected_revision + 1})
    await db.flush()
    return await read(db, locked, user)
