"""Android metadata ingress. Only fresh, explicitly scoped QC intents may reach the queue."""

import re
from datetime import datetime, timedelta

from sqlalchemy import select

from app.config import get_settings
from app.models.concierge import Conversation
from app.models.sms_message import SmsMessage
from app.services.concierge import state, worker
from app.services.concierge.channels import BUSINESS_LINE
from app.services.sms.optout import record_opt_out

INTENTS = {"stop", "next", "status", "resume", "callback", "handoff", "sensitive"}


async def receive(db, data, now):
    if not isinstance(data, dict) or any(not isinstance(v, str) for v in data.values()):
        return
    event, reference = data.get("event"), data.get("messageId", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", reference):
        return
    try:
        occurred = datetime.fromisoformat(data.get("occurredAt", ""))
    except ValueError:
        return
    if not occurred.tzinfo or not now - timedelta(minutes=5) <= occurred <= now + timedelta(
        seconds=15
    ):
        return
    cfg = get_settings()
    approved = cfg.concierge_android_ingress_approved and cfg.sms_provider == "android"
    base = {"event", "messageId", "occurredAt", "from"}
    phone = data.get("from", "")
    if event in ("sms:sent", "sms:delivered"):
        if not approved or phone != BUSINESS_LINE or set(data) != base:
            return
        # Never advance another provider's row, an unbound SMS, or an unknown ID.
        messages = (
            await db.scalars(
                select(SmsMessage)
                .where(
                    SmsMessage.provider == "android",
                    SmsMessage.provider_message_id == reference,
                    SmsMessage.direction == "outbound",
                    SmsMessage.status.in_(("queued", "sent")),
                    SmsMessage.intake_id.is_not(None) | SmsMessage.profile_id.is_not(None),
                )
                .limit(2)
                .with_for_update()
            )
        ).all()
        if len(messages) != 1:
            return
        if event == "sms:delivered":
            messages[0].status, messages[0].delivered_at = "delivered", now
            await worker.receipt(db, "android", reference, "delivered", now)
        else:
            messages[0].status = "sent"
        return
    if (
        event != "sms:received"
        or set(data) != base | {"intent", "to"}
        or data["to"] != BUSINESS_LINE
        or not re.fullmatch(r"\+1[2-9]\d{9}", phone)
        or phone == BUSINESS_LINE
        or data["intent"] not in INTENTS
    ):
        return
    if data["intent"] == "stop":
        await record_opt_out(db, phone_e164=phone, source="sms_reply")
        return
    if not approved or not cfg.concierge_enabled:
        return
    # Use a keyed lookup, not a CRM search or a new contact. Recheck identity under lock.
    await state.lock_recipient(db, phone)
    matches = (
        await db.execute(
            state.files()
            .where(
                Conversation.recipient_key == state.key(phone),
                Conversation.sms.is_(True),
                Conversation.started_at <= occurred,
                state.Draft.submitted_at.is_(None),
                state.Draft.expires_at > now,
                state.Draft.sms_verified_at <= occurred,
            )
            .limit(2)
            .with_for_update(of=Conversation)
        )
    ).all()
    if len(matches) != 1:
        return
    row, draft, intake = matches[0]
    # An old command cannot cross a revoke and re-grant boundary.
    latest = await db.scalar(
        select(state.Event.at)
        .where(state.Event.intake_id == row.intake_id, state.Event.kind == "preferences")
        .order_by(state.Event.at.desc())
        .limit(1)
    )
    if not latest or state.utc(latest) > occurred:
        return
    await state.inbound(
        db,
        phone=phone,
        to=BUSINESS_LINE,
        client_id=intake.client_id,
        provider="android",
        reference=reference,
        intent=data["intent"],
        now=now,
    )
