"""Private Field Desk transport. Only the consented link action may originate a send."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.models.sms_message import SmsMessage
from app.services.sms import SmsResult, is_opted_out, ledger

WAITING = "waiting_for_field_gateway"
EXPIRED = "Field Desk link expired before dispatch."
ATTEMPT = "Awaiting gateway confirmation."
WINDOW = timedelta(minutes=5)
CONTEXT = "field_application_link"
LINE = "+18623841951"
MASK = "Qualified Commercial · Requested application [link removed]"


async def _relay(action, reference, phone, message=None):
    cfg = get_settings()
    root = (cfg.relay_sms_url or "").rstrip("/")
    if (
        cfg.sms_provider != "android"
        or not cfg.relay_auth_token
        or root not in {"http://172.17.0.1:3000", "http://localhost:3000", "http://127.0.0.1:3000"}
        or not re.fullmatch("fd[a-f0-9]{32}", reference)
    ):
        return "blocked"
    payload = {"id": reference, "to": phone, "from": LINE}
    if message is not None:
        payload["message"] = message
    try:
        async with httpx.AsyncClient(timeout=14, trust_env=False, follow_redirects=False) as client:
            response = await client.post(
                f"{root}/field/{action}",
                headers={"Authorization": f"Bearer {cfg.relay_auth_token}"},
                json=payload,
            )
            # Only an authenticated pre-dispatch refusal may be deferred.
            if response.status_code == 425 and action == "send":
                proof = response.json()
                if proof == {"id": reference, "dispatch": "not_started"}:
                    return "waiting"
            if response.status_code in (400, 401, 403, 404, 409, 422, 429):
                return "blocked"
            response.raise_for_status()
            result = response.json()
            if (
                result.get("id") == reference and result.get("from") == LINE
                and result.get("to") == phone
                and result.get("state") in ("queued", "sent", "delivered", "failed")
            ):
                return result["state"]
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    return "unknown"


def _apply(row, state):
    if row.status not in {"queued", "sent"}:
        return
    if state == "waiting" and row.status == "queued":
        row.detail = WAITING
    elif state == "queued":
        row.detail = "Accepted by the handset gateway."
    elif state == "delivered":
        row.delivered_at = datetime.now(UTC)
        row.status, row.detail = "delivered", "Delivery confirmed by the handset gateway."
    elif state == "failed":
        row.status, row.detail = "failed", "Handset reported failure."
    elif state == "sent":
        row.status, row.detail = "sent", "Sent. Awaiting a delivery report."


async def send_link(db, phone, body):
    """Called after the one-link claim commits. Never retry an ambiguous POST."""
    from app.services.concierge.state import lock_recipient

    reference = "fd" + uuid4().hex
    row = await ledger.record(
        db, direction="outbound", phone_e164=phone, body=MASK, context=CONTEXT,
        provider="android", provider_message_id=reference, status="queued",
        detail=ATTEMPT,
    )
    if row is None:
        raise RuntimeError("SMS reservation unavailable")
    await db.commit()
    await lock_recipient(db, phone)
    state = "blocked" if await is_opted_out(db, phone) else await _relay("send", reference, phone, body)
    if state == "blocked":
        row.status, row.detail = "blocked", "Application link unavailable or suppressed."
    else:
        _apply(row, state)
    return SmsResult(state in {"queued", "sent", "delivered"}, "android", reference, row.detail, row.id)


async def check_field_receipts():
    """Separate unsent claims from read-only receipt checks."""
    from app.db import SessionLocal

    async with SessionLocal() as db:
        rows = (await db.scalars(
            select(SmsMessage).where(
                SmsMessage.context == CONTEXT,
                SmsMessage.provider == "android",
                SmsMessage.direction == "outbound",
                SmsMessage.provider_message_id.like("fd%"),
                SmsMessage.status.in_(("queued", "sent")),
                SmsMessage.detail != WAITING,
                SmsMessage.created_at > datetime.now(UTC) - timedelta(hours=24),
            ).order_by(SmsMessage.updated_at).limit(8)
        )).all()
        for offset in range(0, len(rows), 2):
            batch = rows[offset:offset + 2]
            results = await asyncio.gather(*(
                _relay("status", row.provider_message_id, row.phone_e164) for row in batch
            ))
            for row, state in zip(batch, results, strict=True):
                await db.refresh(row, with_for_update=True)
                _apply(row, state)
                row.updated_at = datetime.now(UTC)
            await db.commit()



def expired(row):
    created = row.created_at
    return datetime.now(UTC) - (created if created.tzinfo else created.replace(tzinfo=UTC)) >= WINDOW


async def _rebuild(db, row):
    from app.models.dealer_prospect import DealerProspectActivity as Event
    from app.models.user import User
    from app.services import field_links as links

    result = (await db.scalars(select(Event).where(
        Event.kind == "field_link_result",
        Event.metadata_json["ledger_id"].as_string() == str(row.id),
    ).limit(2))).all()
    if len(result) != 1:
        return None
    event = result[0]
    info = event.metadata_json
    if info.get("channel") != "sms" or info.get("result") != "waiting" or not event.actor_user_id:
        return None
    actor = await db.get(User, event.actor_user_id)
    if not actor or actor.account_status != "active":
        return None
    try:
        links.prospects.require_pipeline_enabled()
        h, prospect, contact = await links.load(db, actor, UUID(info["handoff_id"]), lock=True)
        if (prospect.id != event.prospect_id or str(contact.id) != info["contact_id"]
                or contact.sms_opted_out_at or prospect.do_not_contact
                or row.phone_e164 != prospect.phone_normalized
                or row.phone_e164 != links.prospects.normalize_phone(contact.phone_e164 or "")
                or row.phone_e164 != links.prospects.normalize_phone(h.request_snapshot.get("phone") or "")):
            return None
        grants = (await db.scalars(select(Event).where(
            Event.kind == "field_link_requested", Event.prospect_id == prospect.id,
            Event.actor_user_id == actor.id, Event.metadata_json["handoff_id"].as_string() == str(h.id),
            Event.metadata_json["channel"].as_string() == "sms",
        ).limit(2))).all()
        if len(grants) != 1:
            return None
        grant = grants[0].metadata_json
        if (grant.get("applicant_opt_in") is not True or grant.get("version") != links.VERSION
                or grant.get("scope") != "one_application_link" or grant.get("method") != "in_person"
                or grant.get("contact_id") != str(contact.id) or expired(grants[0])):
            return None
        origin = get_settings().resource_marketing_url.rstrip("/")
        if origin not in {"https://qualifiedcommercial.com", "https://www.qualifiedcommercial.com"}:
            return None
        agent = await links.load_agent_branding(db, actor)
        return links.link_text(agent, links.application_url(h, origin), h.locale == "es")
    except (HTTPException, links.OutreachBlocked, KeyError, ValueError, TypeError):
        return None


async def service_waiting():
    from app.db import SessionLocal

    await drain_waiting(SessionLocal)


async def drain_waiting(session):
    """Consume one pre-dispatch claim. Commit before I/O, so a crash cannot replay it."""
    from app.services.concierge.state import lock_recipient

    async with session() as db:
        row = await db.scalar(select(SmsMessage).where(
            SmsMessage.context == CONTEXT, SmsMessage.direction == "outbound",
            SmsMessage.provider == "android", SmsMessage.provider_message_id.like("fd%"),
            SmsMessage.status == "queued", SmsMessage.detail == WAITING,
        ).order_by(SmsMessage.updated_at).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return
        if expired(row):
            row.status, row.detail = "blocked", EXPIRED
            await db.commit()
            return
        row.detail = ATTEMPT
        await db.commit()
        body = await _rebuild(db, row)
        await lock_recipient(db, row.phone_e164)
        if not body or expired(row) or await is_opted_out(db, row.phone_e164):
            state = "blocked"
        else:
            state = await _relay("send", row.provider_message_id, row.phone_e164, body)
        if state == "blocked":
            row.status, row.detail = "blocked", "Request expired or permissions changed."
        else:
            _apply(row, state)
        await db.commit()

