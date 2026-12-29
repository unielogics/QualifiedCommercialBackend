"""Private Field Desk transport. Only the consented link action may originate a send."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.models.sms_message import SmsMessage
from app.services.sms import SmsResult, is_opted_out, ledger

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
    if state == "delivered":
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
        detail="Awaiting gateway confirmation.",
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
    """Poll only persisted Field Desk IDs. Never fetch the inbox or send a retry."""
    from app.db import SessionLocal

    async with SessionLocal() as db:
        rows = (await db.scalars(
            select(SmsMessage).where(
                SmsMessage.context == CONTEXT,
                SmsMessage.provider == "android",
                SmsMessage.direction == "outbound",
                SmsMessage.provider_message_id.like("fd%"),
                SmsMessage.status.in_(("queued", "sent")),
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

