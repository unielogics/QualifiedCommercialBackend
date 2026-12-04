"""Narrow staff quote saves publish immutable versions without restating balances."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.models.bucket import BucketFile
from app.models.financial_form_version import FinancialFormFamily, FinancialFormVersion
from app.services import debt_balance_edit as balance
from app.services import financial_debt_actions as actions
from app.services import financial_workspace as workspace
from app.services.local_time import firm_today

RECEIPT = "coverage_payoff_edit"


def _error(message):
    return HTTPException(409, {"code": "debt_payoff_conflict", "message": message})


async def _state(db, profile, row_id):
    state = await balance._state(db, profile, row_id)
    raw = state["raw"]
    if state["accepted"] is None:
        raw = {**raw, "evidence_links": (await actions.debt_evidence_by_row(db, profile.id)).get(str(row_id), [])}
    review = actions.payoff_quote_metadata(raw)
    selected = next((link for link in raw.get("evidence_links", []) if link.get("role") == "payoff" and link.get("is_current")), {})
    source_id = review.get("source_file_id") if review else selected.get("file_id")
    try:
        source_id = UUID(str(source_id)) if source_id else None
    except (ValueError, TypeError):
        source_id = None
    source = (await db.execute(select(BucketFile).where(BucketFile.id == source_id)
        .execution_options(populate_existing=True))).scalar_one_or_none() if source_id else None
    source_stamp = {field: getattr(source, field, None) for field in ("id", "bucket_id", "status", "deleted_at",
        "document_version_status", "content_hash", "s3_key", "s3_version_id")} if source else None
    state.update(raw=raw, review=review, selected=selected, amount=balance._money(raw.get("payoff_amount")),
        source_id=source_id, source=source,
        digest=balance._hash({"schedule": state["digest"], "links": raw.get("evidence_links"), "source": source_stamp}))
    return state


async def read(db, profile, row_id):
    state = await _state(db, profile, row_id)
    base = balance._read_state(profile, row_id, state)
    raw, review, selected = state["raw"], state["review"], state["selected"]
    source_files = [file for file in await workspace.source_files_for_profile(db, profile)
        if file.bucket_id == profile.primary_bucket_id and (file.content_type or "").lower() == "application/pdf"
        and file.status == "uploaded" and actions.independent_payoff_source(file)]
    usable = await actions.reviewed_payoff_source_ids(db, {file.id for file in source_files})
    blocked = str(row_id) in await actions.superseded_payoff_debt_ids(db, profile.id)
    reason = actions.manual_payoff_review_reason(raw) if blocked else None
    if blocked and not reason:
        reason = "The selected payoff PDF changed or is unavailable. Review a current quote before using this amount."
    source_name = review.get("source_file_name") if isinstance(review.get("source_file_name"), str) else None
    if not source_name and state["source"] is not None and state["source"].bucket_id == profile.primary_bucket_id:
        source_name = state["source"].file_name
    return {key: base[key] for key in ("profile_id", "row_id", "lender", "currency", "balance", "balance_as_of", "can_edit",
        "unavailable_reason", "today", "earliest", "family_id", "current_version_id", "draft_revision")} | {
        "source_digest": state["digest"], "payoff_amount": state["amount"], "usable_payoff_amount": None if blocked else state["amount"],
        "quoted_on": balance._day(review.get("quoted_on") if review else raw.get("payoff_date") or selected.get("payoff_date")),
        "good_through": balance._day(review.get("good_through")), "source_file_id": state["source_id"], "source_file_name": source_name,
        "note": review.get("note") if isinstance(review.get("note"), str) else None, "payoff_requires_review": blocked, "payoff_review_reason": reason,
        "payoff_source": review.get("kind") if review.get("kind") in ("manual", "pdf") else "existing" if state["amount"] is not None else None,
        "reviewed_at": review.get("reviewed_at") if isinstance(review.get("reviewed_at"), str) else None,
        "reviewed_by": review.get("reviewed_by") if isinstance(review.get("reviewed_by"), str) else None,
        "source_files": [{"id": file.id, "file_name": file.file_name, "content_type": file.content_type,
            "created_at": file.created_at.isoformat()} for file in source_files if file.id in usable]}


async def _result(db, profile, row_id, version, replayed=False):
    from app.services.financial_cockpit import load_cockpit

    receipt = version.body[RECEIPT]
    return {"profile_id": profile.id, "row_id": row_id, **{key: receipt.get(key) for key in (
        "payoff_amount", "quoted_on", "good_through", "source_file_id")}, "saved_version_id": version.id,
        "version_number": version.version_number, "replayed": replayed, "cockpit": await load_cockpit(db, profile)}


async def save(db, profile, row_id, payload, actor):
    from app.services import application_profiles
    from app.services.financial_cockpit import accepted_schedule_currency

    actor = SimpleNamespace(id=actor.id, name=actor.name, email=actor.email, role=actor.role)
    bucket_id = profile.primary_bucket_id
    await workspace.lock_financial_profile(db, profile)
    await db.refresh(profile)
    if profile.primary_bucket_id != bucket_id:
        raise _error("The file's document room changed. Reload before saving its payoff.")
    request_key = f"coverage-payoff:{payload.idempotency_key}"
    fingerprint = balance._hash({"row_id": row_id, **payload.model_dump(mode="json", exclude={"idempotency_key"})})
    prior = (await db.execute(select(FinancialFormVersion).join(FinancialFormFamily,
        FinancialFormFamily.id == FinancialFormVersion.family_id).where(FinancialFormFamily.profile_id == profile.id,
        FinancialFormVersion.idempotency_key == request_key))).scalar_one_or_none()
    if prior:
        if prior.body.get(RECEIPT, {}).get("request_fingerprint") != fingerprint:
            raise _error("This retry key belongs to another payoff save.")
        return await _result(db, profile, row_id, prior, True)
    state = await _state(db, profile, row_id)
    if state["reason"]:
        raise _error(state["reason"])
    if (payload.expected_source_digest != state["digest"] or balance._money(payload.expected_payoff_amount) != state["amount"]
        or payload.expected_version_id != (state["accepted"].id if state["accepted"] else None)
        or payload.expected_draft_revision != (state["draft"].revision if state["draft"] else None)):
        raise _error("The payoff or debt schedule changed. Reload this row before saving.")
    today = firm_today()
    started = balance._day(state["raw"].get("originated_on"))
    earliest = max(today - balance.debt_balance_dates.OLDEST, started) if started and started <= today else today - balance.debt_balance_dates.OLDEST
    for day in (payload.quoted_on, payload.good_through):
        if day and day < earliest:
            raise HTTPException(422, "The quote date cannot precede the known loan start or be more than ten years old.")
    if payload.quoted_on and payload.quoted_on > today:
        raise HTTPException(422, "A quote as-of date cannot be in the future.")
    source = None
    if payload.source_file_id:
        source = await workspace.source_file_for_profile(db, profile, payload.source_file_id)
        if source.bucket_id != profile.primary_bucket_id or (source.content_type or "").lower() != "application/pdf" or not actions.independent_payoff_source(source):
            raise HTTPException(404, "Choose a PDF in this file's current document room.")
        if source.id not in await actions.reviewed_payoff_source_ids(db, {source.id}):
            raise _error("Review a current usable payoff PDF before selecting it.")
    try:
        family, draft = await workspace.resolve_family(db, profile, kind="debt_schedule",
            family_id=state["family"].id if state["family"] else None, actor=actor)
        body = deepcopy(draft.body)
        raw = next(row for row in body["debts"] if str(row["id"]) == str(row_id))
        links = []
        for original in raw.get("evidence_links", []):
            link = deepcopy(original)
            if link.get("role") == "payoff":
                link["is_current"] = False
                # Unavailable historical payoff references remain in the older
                # immutable receipt, rather than preventing a manual correction.
                try:
                    await workspace.source_file_for_profile(db, profile, UUID(str(link["file_id"])))
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                    continue
            links.append(link)
        amount = float(payload.payoff_amount) if payload.payoff_amount is not None else None
        quoted = payload.quoted_on.isoformat() if payload.quoted_on else None
        through = payload.good_through.isoformat() if payload.good_through else None
        if source:
            link = next((item for item in links if item.get("role") == "payoff" and str(item["file_id"]) == str(source.id)), None)
            if link is None:
                link = {"role": "payoff", "file_id": str(source.id)}
                links.append(link)
            link.update(is_current=True, payoff_amount=str(payload.payoff_amount), payoff_date=quoted)
        stamp = datetime.now(UTC).isoformat()
        review = {"kind": "pdf" if source else "manual" if amount is not None else "cleared", "amount": amount,
            "quoted_on": quoted, "good_through": through, "source_file_id": str(source.id) if source else None,
            "source_file_name": source.file_name if source else None,
            "source_hash": source.content_hash if source else None, "source_s3_key": source.s3_key if source else None,
            "source_s3_version_id": source.s3_version_id if source else None,
            "note": payload.note.strip() if payload.note else None, "reviewed_at": stamp,
            "reviewed_by": actor.name, "reviewed_by_user_id": str(actor.id)}
        raw.update(payoff_amount=str(payload.payoff_amount) if amount is not None else None,
            payoff_date=quoted, evidence_links=links, evidence={**(raw.get("evidence") or {}), actions.PAYOFF_REVIEW_KEY: review})
        if state["accepted"]:
            accepted = state["accepted"]
            currency = accepted_schedule_currency({"body": accepted.body, "key_facts": accepted.key_facts,
                "source": accepted.source, "status": accepted.status})["currency"]
            body.update({"currency": currency} if currency else {"currency_confirmation": "unconfirmed"})
        receipt = {"row_id": str(row_id), "request_fingerprint": fingerprint, "payoff_amount": amount,
            "quoted_on": quoted, "good_through": through, "source_file_id": str(source.id) if source else None,
            "previous_payoff_amount": state["amount"], "previous_review": {key: state["review"].get(key) for key in (
                "kind", "amount", "quoted_on", "good_through", "source_file_id", "source_file_name", "reviewed_at")},
            "actor_user_id": str(actor.id), "saved_at": stamp}
        body[RECEIPT] = receipt
        with actions.reviewed_payoff_transition(db, profile.id, row_id, review):
            await workspace.stage_draft(db, profile, family, draft, body, actor=actor)
        result = await workspace.publish_version(db, profile, kind="debt_schedule", family_id=family.id,
            expected_revision=draft.revision, base_version_id=draft.base_version_id, idempotency_key=request_key, actor=actor,
            include_workspace=False)
        version = await db.get(FinancialFormVersion, UUID(result["saved_version"]["id"]))
        projected = (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile.id, DealerDebt.id == row_id))).scalar_one()
        projected.evidence = {**(projected.evidence or {}), actions.PAYOFF_REVIEW_KEY: review}
        await db.flush()
        if source and str(row_id) in await actions.manual_payoff_review_debt_ids(db, profile.id, check_expiry=False):
            raise _error("The selected PDF changed during saving. Reload and review its latest version.")
        await application_profiles.log_profile_action(db, profile, actor, "financial_form.debt_payoff_edited",
            f"{'Cleared' if amount is None else 'Recorded'} {projected.lender}'s closing payoff; saved schedule v{version.version_number}.",
            target_type="financial_version", target_id=version.id, metadata=receipt)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return await _result(db, profile, row_id, version)
