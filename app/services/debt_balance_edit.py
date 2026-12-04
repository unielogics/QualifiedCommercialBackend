"""Publish one balance correction through the immutable schedule boundary."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.models.bucket import Bucket
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.services import debt_balance_dates, debt_paydown
from app.services import financial_workspace as workspace
from app.services.financial_debt_actions import active_debt
from app.services.financial_version_selection import (
    accepted_debt_schedule_snapshot,
    debt_schedule_completion,
)
from app.services.local_time import firm_today

RECEIPT = "coverage_balance_edit"
LEGACY_FIELDS = ("id", "lender", "original_amount", "balance", "rate", "monthly_payment", "originated_on",
    "maturity_on", "secured", "payment_status", "collateral", "mca_modified", "mca_modification_note", "notes",
    "status", "origin", "vendor_key", "evidence", "count_in_dscr", "payment_amount", "payment_frequency",
    "factor_rate", "payoff_amount", "document_id", "duplicate_of_id", "balance_as_of", "updated_at")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False).encode()).hexdigest()


def _day(value):
    if isinstance(value, datetime):
        return firm_today(value.replace(tzinfo=value.tzinfo or UTC))
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def _money(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
        return float(number) if number.is_finite() and number >= 0 else None
    except Exception:  # noqa: BLE001 - historical malformed amounts stay unknown
        return None


def _conflict(message):
    return HTTPException(409, {"code": "debt_balance_conflict", "message": message})


async def _state(db, profile, row_id):
    """Read the accepted source and draft tokens without creating a workspace."""
    accepted = await accepted_debt_schedule_snapshot(db, profile.id)
    family = (await db.execute(select(FinancialFormFamily).where(FinancialFormFamily.id == accepted.family_id)
        .execution_options(populate_existing=True))).scalar_one() if accepted else await workspace.existing_family(db, profile.id, "debt_schedule")
    draft = (await db.execute(select(FinancialFormDraft).where(FinancialFormDraft.family_id == family.id)
        .execution_options(populate_existing=True))).scalar_one_or_none() if family else None
    projected = (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile.id)
        .execution_options(populate_existing=True))).scalars().all()
    legacy = [{**{key: getattr(row, key, None) for key in LEGACY_FIELDS}, "debt_type": row.category} for row in projected]
    body = deepcopy(accepted.body) if accepted else {"debts": legacy}
    raw = next((row for row in body.get("debts", []) if str(row.get("id")) == str(row_id)), None)
    if raw is None:
        raise HTTPException(404, "That obligation is not on this file's current debt schedule")
    stored = next((row for row in projected if row.id == row_id), None)
    balance = _money(raw.get("balance"))
    from app.services.financial_cockpit import accepted_schedule_currency, stated_on

    as_of = _day(stated_on(raw, {"balance": stored.balance, "balance_as_of": stored.balance_as_of,
        "evidence": stored.evidence} if stored is not None else None, accepted.created_at if accepted else None))
    row = {**raw, "balance": balance, "balance_as_of": as_of,
           "category": raw.get("debt_type") or raw.get("category") or "loan"}
    bucket = await db.get(Bucket, profile.primary_bucket_id) if profile.primary_bucket_id else None
    reason = None
    if not active_debt(raw):
        reason = "Paid, removed or duplicate obligations are read-only. Review their history in the full debt schedule."
    elif bucket is None or bucket.archived_at is not None:
        reason = "Attach an active document room before saving a revised debt schedule."
    elif accepted:
        currency = accepted_schedule_currency({"body": accepted.body, "key_facts": accepted.key_facts,
            "source": accepted.source, "status": accepted.status})
        if currency["currency_basis"] == "conflicting_accepted_schedule":
            reason = "Reconcile conflicting debt currencies in the full schedule before saving a revised balance."
        elif draft and (draft.base_version_id != accepted.id or workspace.body_hash(draft.body) != accepted.body_sha256):
            reason = "The debt schedule has other working changes. Save or discard those in the full schedule before editing this balance."
    elif family:
        reason = "Review and save the working debt schedule first; a balance edit cannot publish its other pending changes."
    elif any(item.get("origin") == "ai_draft" and active_debt(item) for item in legacy) or not debt_schedule_completion(body)["complete"]:
        reason = "Complete and save the curated debt schedule before editing a balance here. Uploaded or provisional lines need review in the full schedule."
    if not accepted and not family and profile.dealer_id:
        dealer_only = (await db.execute(select(DealerDebt.id).where(DealerDebt.dealer_id == profile.dealer_id,
            DealerDebt.profile_id.is_(None), DealerDebt.status == "active").limit(1))).scalar_one_or_none()
        if dealer_only:
            reason = "Review older dealer-only obligations in the full debt schedule before saving a balance here."
    digest = _hash({"profile": profile.id, "bucket": profile.primary_bucket_id, "family": family.id if family else None,
        "version": accepted.id if accepted else None, "body": body, "row_balance": balance, "row_date": as_of,
        "accepted_metadata": {"source": accepted.source, "status": accepted.status, "facts": accepted.key_facts} if accepted else None,
        "draft_revision": draft.revision if draft else None, "draft_body": draft.body if draft else None})
    return {"raw": row, "body": body, "family": family, "draft": draft, "accepted": accepted,
            "balance": balance, "as_of": as_of, "reason": reason, "digest": digest}


def _read_state(profile, row_id, state):
    from app.services.financial_cockpit import accepted_schedule_currency

    today = firm_today()
    started = _day(state["raw"].get("originated_on"))
    earliest = max(today - debt_balance_dates.OLDEST, started) if started and started <= today else today - debt_balance_dates.OLDEST
    estimate = debt_paydown.project(state["raw"], today=today)
    estimated, stated = _money(estimate.get("balance")), state["balance"]
    bounded = (estimate.get("status") in {debt_paydown.ESTIMATED, debt_paydown.INTEREST_ONLY}
        and state["as_of"] is not None and state["as_of"] <= today
        and estimated is not None and stated is not None and estimated <= stated)
    accepted = state["accepted"]
    currency = accepted_schedule_currency({"body": accepted.body, "key_facts": accepted.key_facts,
        "source": accepted.source, "status": accepted.status}).get("currency") if accepted else "USD"
    return {"profile_id": profile.id, "row_id": row_id, "lender": state["raw"].get("lender") or "Unnamed lender", "currency": currency,
        "balance": stated, "balance_as_of": state["as_of"], "originated_on": started, "today": today, "earliest": earliest,
        "can_edit": state["reason"] is None, "unavailable_reason": state["reason"], "source_digest": state["digest"],
        "family_id": state["family"].id if state["family"] else None,
        "current_version_id": state["accepted"].id if state["accepted"] else None,
        "draft_revision": state["draft"].revision if state["draft"] else None,
        "estimate": estimate, "estimated_payoff_low": estimated if bounded else None,
        "estimated_payoff_high": stated if bounded else None}


async def read(db, profile, row_id):
    return _read_state(profile, row_id, await _state(db, profile, row_id))


async def _result(db, profile, row_id, version, *, replayed=False):
    from app.services.financial_cockpit import load_cockpit

    receipt = version.body[RECEIPT]
    return {"profile_id": profile.id, "row_id": row_id, "balance": receipt["balance"],
        "balance_as_of": receipt["balance_as_of"], "saved_version_id": version.id,
        "version_number": version.version_number, "replayed": replayed, "cockpit": await load_cockpit(db, profile)}


async def save(db, profile, row_id, payload, actor):
    from app.services import application_profiles, debt_outlook

    actor = SimpleNamespace(id=actor.id, name=actor.name, email=actor.email, role=actor.role)
    bucket_id = profile.primary_bucket_id
    await workspace.lock_financial_profile(db, profile)
    await db.refresh(profile)
    if profile.primary_bucket_id != bucket_id:
        raise _conflict("The file's document room changed. Reload before saving its balance.")
    request_key = f"coverage-balance:{payload.idempotency_key}"
    fingerprint = _hash({"row_id": row_id, **payload.model_dump(mode="json", exclude={"idempotency_key"})})
    prior = (await db.execute(select(FinancialFormVersion).join(FinancialFormFamily,
        FinancialFormFamily.id == FinancialFormVersion.family_id).where(FinancialFormFamily.profile_id == profile.id,
        FinancialFormVersion.idempotency_key == request_key))).scalar_one_or_none()
    if prior:
        receipt = prior.body.get(RECEIPT) or {}
        if receipt.get("request_fingerprint") != fingerprint or receipt.get("row_id") != str(row_id):
            raise _conflict("This retry key belongs to another balance save.")
        return await _result(db, profile, row_id, prior, replayed=True)
    state = await _state(db, profile, row_id)
    if state["reason"]:
        raise _conflict(state["reason"])
    if (payload.expected_source_digest != state["digest"]
        or payload.expected_version_id != (state["accepted"].id if state["accepted"] else None)
        or payload.expected_draft_revision != (state["draft"].revision if state["draft"] else None)
        or _money(payload.expected_balance) != state["balance"] or payload.expected_balance_as_of != state["as_of"]):
        raise _conflict("The balance or debt schedule changed. Reload this row before saving.")
    today = firm_today()
    day = payload.balance_as_of
    validation = SimpleNamespace(lender=state["raw"].get("lender"), balance=float(payload.balance),
        originated_on=_day(state["raw"].get("originated_on")))
    problem = debt_balance_dates.problem(validation, day, today=today)
    if day > today or problem:
        raise HTTPException(422, problem or "A balance cannot be from a future date.")
    try:
        family, draft = await workspace.resolve_family(db, profile, kind="debt_schedule",
            family_id=state["family"].id if state["family"] else None, actor=actor)
        body = deepcopy(draft.body)
        raw = next((row for row in body.get("debts", []) if str(row.get("id")) == str(row_id)), None)
        if raw is None or not active_debt(raw):
            raise _conflict("The obligation is no longer editable. Reload the current schedule.")
        stamp = datetime.now(UTC).isoformat()
        receipt = {"row_id": str(row_id), "request_fingerprint": fingerprint, "balance": float(payload.balance),
            "balance_as_of": day.isoformat(), "previous_balance": state["balance"],
            "previous_balance_as_of": state["as_of"].isoformat() if state["as_of"] else None,
            "actor_user_id": str(actor.id), "actor_name": actor.name, "saved_at": stamp}
        raw.update(balance=str(payload.balance), balance_as_of=day.isoformat())
        if state["accepted"]:
            from app.services.financial_cockpit import accepted_schedule_currency

            accepted = state["accepted"]
            currency = accepted_schedule_currency({"body": accepted.body, "key_facts": accepted.key_facts,
                "source": accepted.source, "status": accepted.status})["currency"]
            if currency:
                body["currency"] = currency
            else:
                body["currency_confirmation"] = "unconfirmed"
        body[RECEIPT] = receipt
        await workspace.stage_draft(db, profile, family, draft, body, actor=actor)
        result = await workspace.publish_version(db, profile, kind="debt_schedule", family_id=family.id,
            expected_revision=draft.revision, base_version_id=draft.base_version_id, idempotency_key=request_key, actor=actor,
            include_workspace=False)
        version = await db.get(FinancialFormVersion, UUID(result["saved_version"]["id"]))
        projected = (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile.id, DealerDebt.id == row_id))).scalar_one()
        # Projection helpers may date a matching amount from its old source.
        # This explicit correction owns its newly entered day instead.
        debt_balance_dates.mark(projected, day, source=debt_balance_dates.SOURCE_DESK,
            by=str(actor.id), by_name=actor.name, basis="coverage_plan_balance_edit")
        await db.flush()
        await debt_outlook.refresh_profile(db, profile.id, actor=actor)
        await application_profiles.log_profile_action(db, profile, actor, "financial_form.debt_balance_edited",
            f"Updated {projected.lender}'s reported balance and its as-of date; saved debt schedule v{version.version_number}.",
            target_type="financial_version", target_id=version.id, metadata=receipt)
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await _result(db, profile, row_id, version)
