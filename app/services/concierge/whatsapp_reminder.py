"""One explicitly requested WhatsApp check-in per verified UltraFlex file.

No public sender. The isolated worker commits a claim before dispatch and
never replays a ticket. It alone can attest a signed 1951 callback or that
the exact approved template and recipient are eligible for a zero-cost send.
A service conversation is neither reminder consent nor evidence of cost.
"""

import asyncio
import re
from datetime import datetime, timedelta
from time import monotonic

from fastapi import HTTPException
from sqlalchemy import select, update

from app.config import get_settings
from app.dealer_os.models import DealerBusiness, DealerOwner
from app.models.concierge import Event, ResponseLead
from app.services.ai import agent_settings
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone, phone_identity_sql
from app.services.concierge import (
    automatic_consent,
    followup,
    followup_log,
    state,
    whatsapp_context,
)
from app.services.concierge.channels import Outcome
from app.services.contact_safety import is_retired_phone
from app.services.ultraflex_progress import PROGRESS_KEY
from app.services.ultraflex_verification import digest

DISCLOSURE = "uf-wa-reminder-v1"
GRANT, REVOKE = "wa_reminder_on", "wa_reminder_off"
TEMPLATE = "qc_application_resume_v1"
# A grant cannot be turned into a backlog after a coverage or worker outage.
MAX_IDLE = state.INACTIVITY + timedelta(days=1)


def _offered():
    cfg = get_settings()
    return (
        cfg.concierge_enabled and cfg.lead_response_enabled
        and cfg.concierge_whatsapp_inbound_consent and cfg.concierge_whatsapp_reminder_consent
    )


def _approved():
    return _offered() and get_settings().concierge_whatsapp_reminder_approved


def _proof(row, draft, intake, event, version, grant):
    # The existing inbound grant already signs the client, room, profile,
    # contact and bucket. Bind to its exact generation, never a later re-grant.
    return f"w1:{version:010d}:" + digest(
        DISCLOSURE, row.program, row.intake_id, intake.client_id, draft.profile_id,
        state.scope(draft), row.recipient_key, grant.dedupe, event.locale,
        state.utc(event.at).isoformat(), version,
    )


async def _selection(db, row):
    """UI evidence only. An unchecked or tampered grant is never send authority."""
    if not row:
        return None
    return await db.scalar(
        select(Event)
        .where(Event.intake_id == row.intake_id, Event.kind.in_((GRANT, REVOKE)))
        .order_by(Event.at.desc(), Event.dedupe.desc()).limit(1)
        .execution_options(populate_existing=True)
    )


async def _used(db, row):
    return await db.scalar(
        select(Event.id)
        .where(Event.intake_id == row.intake_id, Event.dedupe.in_((followup.KIND, "inactive")))
        .limit(1)
    )


async def _parent(db, row, draft, intake, now):
    """Require both earlier independent grants and the current verified recipient."""
    if (
        not _offered() or not row or not row.whatsapp or draft.applicant_role == "representative"
        or row.status not in ("draft", "accepted", "delivered") or row.escalated
        or not await whatsapp_context._preference(db, row, now)
        or await whatsapp_context._held(db, row)
    ):
        return None
    grants = await automatic_consent.effective_grants(db, row, draft, intake, now)
    grant = grants.get("whatsapp")
    phone = canonical_phone(draft.phone)
    if (
        not grant or grant.locale != row.locale or state.utc(grant.at) >= now
        or not phone or not re.fullmatch(r"\+1[2-9][0-9]{2}[2-9][0-9]{6}", phone)
        or is_retired_phone(phone) or await whatsapp_context._sender_hold(db, phone)
        or not await whatsapp_context.matches_file(db, phone, row.intake_id)
    ):
        return None
    # A second tenant's owner or business phone is a collision even if the
    # staged portal itself only sees one client and one application.
    for model in (DealerOwner, DealerBusiness):
        if await db.scalar(select(model.id).where(phone_identity_sql(model.phone) == phone).limit(1)):
            return None
    link = await whatsapp_context.verified_room(db, draft, now)
    if not link or state.utc(link.passcode_set_by_client_at) > now:
        return None
    return grant


async def control(db, row, draft, intake, now, *, explicit=False, restricted=False):
    previous = await _selection(db, row)
    selected = bool(previous and previous.kind == GRANT)
    available = bool(
        not restricted and row and _offered() and not await _used(db, row)
        and await _parent(db, row, draft, intake, now)
    )
    if explicit or selected or available:
        return {"selected": selected, "available": available, "disclosure_version": DISCLOSURE}
    return None


async def revoke(db, row, now):
    previous = await _selection(db, row)
    if not previous or previous.kind != GRANT:
        return
    event = state.record(db, row, REVOKE, now, disclosure=DISCLOSURE)
    event.channel = "whatsapp"
    event.dedupe = f"w1:{row.version:010d}:off"
    await db.execute(
        update(Event)
        .where(
            Event.intake_id == row.intake_id, Event.kind == followup.KIND,
            Event.channel == "whatsapp", Event.state.in_(state.ACTIVE),
        ).values(state="cancelled", next_at=None)
    )


async def save(db, row, draft, intake, agree, locale, now):
    """Caller holds the verified session, recipient and conversation locks."""
    if agree is False:
        await revoke(db, row, now)
        return
    grant = await _parent(db, row, draft, intake, now)
    if (
        agree is not True or not grant or row.locale != locale or await _used(db, row)
        or state.utc(draft.session_expires_at) <= now
    ):
        raise HTTPException(409, "Reminder unavailable.")
    current = await _selection(db, row)
    if current and current.kind == GRANT:
        return
    event = state.record(db, row, GRANT, now, disclosure=DISCLOSURE)
    event.channel = "whatsapp"
    event.dedupe = _proof(row, draft, intake, event, row.version, grant)
    row.idle_at = now + state.INACTIVITY


async def _eligible(db, row, draft, intake, event, now):
    if (
        not event or event.kind != GRANT or event.channel != "whatsapp"
        or not event.whatsapp or event.locale != row.locale or event.actor_id is not None
        or event.disclosure != DISCLOSURE or event.state != "recorded"
        or row.due_at or await db.get(ResponseLead, row.intake_id, populate_existing=True) is None
    ):
        return False
    parent = await _parent(db, row, draft, intake, now)
    match = re.fullmatch(r"w1:([0-9]{10}):[a-f0-9]{64}", event.dedupe)
    if not parent or not match or not 0 < int(match[1]) <= row.version:
        return False
    if event.dedupe != _proof(row, draft, intake, event, int(match[1]), parent):
        return False
    try:
        saved = datetime.fromisoformat(intake.intake_state[PROGRESS_KEY]["last_saved_at"])
        if saved.utcoffset() is None or saved < state.utc(draft.created_at):
            return False
        activity = max(
            saved, state.utc(event.at), state.utc(row.reply_at) or saved,
            state.utc(draft.sms_verified_at), state.utc(draft.pin_configured_at),
        )
        if not state.INACTIVITY <= now - activity < MAX_IDLE:
            return False
        progress = await program.project(db, draft, intake, inactive=True)
    except (KeyError, ValueError, TypeError):
        return False
    return not (progress.submitted or progress.review or progress.next_step in ("review", "submitted"))


async def _office(db, now):
    rules = await agent_settings.load_firm_communication_rules(db)
    return state.coverage(rules, now) and state.coverage(rules, now + followup.LEASE)


async def schedule(db, row, draft, intake, now):
    """Called under the normal conversation lock. Never fall back on failure."""
    selected = await _selection(db, row)
    if not selected or selected.kind != GRANT:
        return False
    if not row.idle_at or now < state.utc(row.idle_at):
        return True
    row.idle_at = None
    if await _used(db, row) or not await _eligible(db, row, draft, intake, selected, now):
        return True
    row.inactive = True
    if not await _office(db, now):
        row.idle_at = await state.deadline(db, now + followup.LEASE)
        return True
    job = state.record(db, row, followup.KIND, now, dedupe=followup.KIND, disclosure=DISCLOSURE)
    job.channel = "whatsapp"
    job.state, job.next_at = ("pending", now) if _approved() else ("draft", None)
    await db.flush()
    if job.state == "draft":
        await followup_log.record_result(db, row, job, now, status="blocked")
    return True


async def claim_due(db, now):
    """Claim one scheduled job. Commit the transaction before any provider I/O."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    event = await db.scalar(
        select(Event)
        .where(
            Event.kind == followup.KIND, Event.dedupe == followup.KIND,
            Event.channel == "whatsapp", Event.disclosure == DISCLOSURE,
            Event.next_at <= now, Event.state.in_(("pending", "reserved")),
        )
        .order_by(Event.next_at, Event.id).limit(1).with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if not event:
        return None
    if event.state == "reserved" or event.attempts:
        # A previous worker may already have crossed the network boundary.
        event.state, event.next_at = "uncertain", None
        return None
    if not _approved() or not timedelta(0) <= now - state.utc(event.at) < state.SLA:
        event.state, event.next_at = "blocked", None
        return None
    event.state, event.next_at = "reserved", now + followup.LEASE
    return event.id, event.intake_id


async def _current(db, linked, event, now):
    row, draft, intake = linked
    selected = await _selection(db, row)
    return bool(
        selected and event.state == "reserved" and event.next_at and not event.attempts
        and state.utc(selected.at) < state.utc(event.at) <= now < state.utc(event.next_at)
        and row.inactive and not row.idle_at and event.whatsapp and event.locale == row.locale
        and now - state.utc(event.at) < state.SLA
        and await _eligible(db, row, draft, intake, selected, now)
    )


async def dispatch(db, ticket, now, transport):
    """Recheck under the ordinary lock order. Never send text, URLs or file fields."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return
    started = monotonic()
    event_id, file_id = ticket
    mobile = await db.scalar(
        select(state.Draft.phone).where(state.Draft.intake_id == file_id).with_for_update()
    )
    phone = canonical_phone(mobile) if mobile else None
    if phone:
        await state.lock_recipient(db, phone)
    linked = await state.file_for(db, file_id, lock=True)
    event = await db.get(Event, event_id, with_for_update=True, populate_existing=True)
    if not event or (
        event.intake_id != file_id or event.kind != followup.KIND or event.dedupe != followup.KIND
        or event.channel != "whatsapp" or event.disclosure != DISCLOSURE or event.state != "reserved"
    ):
        return
    if not linked or not phone:
        event.state, event.next_at = "cancelled", None
        return
    row = linked[0]
    if not event.next_at or now >= state.utc(event.next_at) or event.attempts:
        await followup_log.record_result(db, row, event, now, status="uncertain")
        return
    if not await _current(db, linked, event, now):
        event.state, event.next_at = "cancelled", None
        return
    kwargs = {"recipient": phone, "template": TEMPLATE, "locale": event.locale}
    result = Outcome("blocked")
    if _approved() and await _office(db, now):
        try:
            async with asyncio.timeout(12):
                if await transport.free_template(**kwargs, now=now) is True:
                    # Provider checks can take time. Do not reuse permission from
                    # before that await, even if the local lease looked fresh.
                    fresh = await state.file_for(db, file_id, lock=True)
                    at = now + timedelta(seconds=monotonic() - started)
                    if (
                        fresh and canonical_phone(fresh[1].phone) == phone
                        and await _current(db, fresh, event, at)
                        and await _office(db, at) and _approved()
                    ):
                        event.attempts = 1
                        result = await transport.submit(**kwargs, key=event.id)
        except Exception:
            result = Outcome("unknown" if event.attempts else "blocked")
    if (
        not isinstance(result, Outcome) or result.provider not in ("", "ycloud")
        or type(result.status) is not str
    ):
        result = Outcome("unknown")
    await followup_log.record_result(
        db, row, event, now,
        status={"accepted": "accepted", "refused": "failed", "blocked": "blocked"}.get(
            result.status, "uncertain"
        ),
        provider=result.provider, reference=result.reference,
    )


async def receipt(db, *, reference, status, now, verified, recipient):
    """Private adapter only, after signed fresh 1951 account/event validation."""
    return await followup_log.receipt(
        db, channel="whatsapp", provider="ycloud", reference=reference, status=status,
        now=now, verified=verified, recipient=recipient,
    )
