"""File-scoped check-in evidence. No transport, webhook, message or contact access.

Only a trusted adapter may report a result or receipt. It must authenticate the
provider, account and callback before passing the original outbound reference.
YCloud receipts require the signed WhatsApp boundary and exact recipient.
The caller owns the transaction and the authorization check for the timeline.
"""

import re
from datetime import datetime

from sqlalchemy import case, func, select

from app.models.concierge import Conversation, Event
from app.services.concierge import state
from app.services.ultraflex_verification import digest

_CHANNELS = ("sms", "whatsapp", "email")
_PROVIDERS = {"synthetic": _CHANNELS, "ycloud": ("whatsapp",)}
_REFERENCE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._:-]{0,159}")
_RESULTS = ("accepted", "blocked", "uncertain", "failed")
_OUTCOMES = {"auto_" + s: s for s in (*_RESULTS, "delivered", "reply")}
_MARKERS = ("auto_grant", "auto_revoke", "auto_reminder", "wa_reminder_on", "wa_reminder_off")
_RESPONSES = (
    "inbound", "sms_recorded", "callback_requested", "callback_done",
    "response_claim", "response_takeover", "response_release", "response_close",
    "response_resume", "response_attempt", "response_connected", "handoff", "suppressed",
)
_STATES = ("recorded", "draft", "pending", "reserved", "cancelled", "delivered", *_RESULTS)


def _binding(channel, provider, reference):
    if (
        type(provider) is not str
        or type(channel) is not str
        or channel not in _PROVIDERS.get(provider, ())
        or type(reference) is not str
        or not _REFERENCE.fullmatch(reference)
    ):
        return None
    # Separate the receipt namespace from legacy callbacks. Reused IDs from a
    # provider cannot bind a second application, even through another channel.
    return "auto:" + provider, digest("auto-reminder-receipt", provider, reference)


async def _locked(db, intake_id, event_id):
    """Same conversation-before-event lock order as suppression and takeover."""
    row = await db.get(Conversation, intake_id, with_for_update=True, populate_existing=True)
    if not row or row.program != state.PROGRAM:
        return None
    event = await db.scalar(
        select(Event)
        .where(
            Event.id == event_id,
            Event.intake_id == intake_id,
            Event.kind == "auto_reminder",
            Event.dedupe == "auto_reminder",
            Event.channel.in_(_CHANNELS),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (row, event) if event else None


async def _append(db, row, event, status, now):
    # One check-in per file. Receipts do not claim a lead, revive a revoked
    # grant or count as the first human response on the original SLA clock.
    kind = "auto_" + status
    stamp = state.record(db, row, kind, now, dedupe=kind)
    stamp.channel = event.channel
    await db.flush()
    return True


async def record_result(db, row, event, now, *, status, provider="", reference=""):
    """Finalize once. A missing or conflicting acceptance ID is never retried."""
    if (
        not isinstance(now, datetime) or now.utcoffset() is None
        or row.intake_id != event.intake_id or not event.id
        or type(status) is not str
    ):
        return False
    await db.flush()
    pair = await _locked(db, row.intake_id, event.id)
    if not pair:
        return False
    row, event = pair
    if (
        not (event.state == "reserved" or (event.state == "draft" and status == "blocked"))
        or event.provider is not None or event.receipt is not None
        or now < state.utc(event.at)
    ):
        return False
    if status == "accepted":
        binding = _binding(event.channel, provider, reference)
        if binding:
            name, key = binding
            # Serialize competing files before checking the global unique
            # constraint. Never attach the same provider receipt twice.
            if db.get_bind().dialect.name == "postgresql":
                await db.execute(select(func.pg_advisory_xact_lock(1952, func.hashtext(key))))
            if await db.scalar(select(Event.id).where(Event.provider == name, Event.receipt == key)):
                binding = None
        if binding:
            event.provider, event.receipt = binding
        else:
            status = "uncertain"
    elif status not in _RESULTS:
        status = "uncertain"
    event.state, event.next_at = status, None
    return await _append(db, row, event, status, now)


async def receipt(db, *, channel, provider, reference, status, now, verified=False, recipient=None):
    """Record independent delivery and first linked reply evidence, never a body."""
    binding = _binding(channel, provider, reference)
    if (
        not binding or not isinstance(now, datetime) or now.utcoffset() is None
        or type(status) is not str or status not in ("delivered", "failed", "reply", "received")
        or (provider == "ycloud" and (
            verified is not True or status not in ("delivered", "failed")
            or type(recipient) is not str
            or not re.fullmatch(r"\+1[2-9][0-9]{2}[2-9][0-9]{6}", recipient)
        ))
    ):
        return False
    name, key = binding
    match = (await db.execute(
        select(Event.intake_id, Event.id).where(
            Event.provider == name, Event.receipt == key, Event.channel == channel,
            Event.kind == "auto_reminder",
        )
    )).one_or_none()
    if not match:
        return False
    pair = await _locked(db, *match)
    if not pair:
        return False
    row, event = pair
    if (
        (event.provider, event.receipt, event.channel) != (name, key, channel)
        or event.state not in ("accepted", "delivered")
        or (provider == "ycloud" and (
            row.recipient_key != state.key(recipient) or event.disclosure != "uf-wa-reminder-v1"
        ))
    ):
        return False
    accepted = await db.scalar(select(Event.at).where(
        Event.intake_id == row.intake_id, Event.channel == channel,
        Event.kind == "auto_accepted", Event.dedupe == "auto_accepted",
    ))
    if not accepted or now < state.utc(accepted):
        return False
    if status in ("reply", "received"):
        if event.answered_at:
            return False
        event.answered_at, status = now, "reply"
    else:
        if event.state != "accepted" or (status == "failed" and event.answered_at):
            return False
        event.state = status
    return await _append(db, row, event, status, now)


async def timeline(db, intake_id):
    """Only call after verifying the viewer can see this exact application."""
    # The draft and its block can be recorded in the same worker tick. Show
    # the outcome first. Consent keys contain the padded grant sequence.
    phase = case(
        (Event.kind == "auto_reply", 4),
        (Event.kind.in_(("auto_delivered", "auto_failed")), 3),
        (Event.kind.in_(tuple(_OUTCOMES)), 2),
        (Event.kind == "auto_reminder", 1),
        else_=0,
    )
    events = await db.execute(
        select(Event.channel, Event.kind, Event.at, Event.state)
        .where(
            Event.intake_id == intake_id,
            Event.kind.in_((*_MARKERS, *_OUTCOMES, *_RESPONSES)),
            Event.state.in_(_STATES),
            Event.channel.in_(_CHANNELS)
            | (Event.kind.in_(_RESPONSES) & Event.channel.is_(None)),
        )
        .order_by(Event.at.desc(), phase.desc(), Event.dedupe.desc())
        .limit(20)
    )
    return [
        {"channel": channel, "kind": kind, "at": state.utc(at), "status": _OUTCOMES.get(kind, status)}
        for channel, kind, at, status in events
    ]
