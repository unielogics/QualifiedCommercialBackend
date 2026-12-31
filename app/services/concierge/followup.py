"""One inactivity reminder per file. The ordinary staff sender is never a fallback."""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models.concierge import Event, ResponseLead
from app.services.ai import agent_settings
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone
from app.services.concierge import automatic_consent as consent
from app.services.concierge import followup_log, lead_guidance, state
from app.services.concierge.channels import Outcome

KIND = "auto_reminder"
# Existing automation grants authorize only SMS/email reminders. A separate
# WhatsApp opt-in and approved zero-cost template share their one-file cap.
PRIORITY = ("sms", "email")
LEASE = timedelta(seconds=60)


class Transport:
    """No live route meets all current conditions. No credentials or general mail access."""

    def offered(self):
        return frozenset()

    async def free_reminder(self, db, intake_id, channel, now):
        # A service conversation does not authorize a proactive WhatsApp template.
        return False

    async def submit(self, *, channel, intake_id, event_id, text):
        return Outcome("blocked")


def assistance_enabled():
    cfg = get_settings()
    return bool(
        cfg.concierge_enabled
        and cfg.concierge_automation
        and getattr(cfg, "lead_response_enabled", False)
    )


def enabled():
    return assistance_enabled() and get_settings().concierge_reminders_approved


def available(draft):
    cfg = get_settings()
    offered = set()
    if assistance_enabled():
        offered = set(Transport().offered()) & consent.CHANNELS
        if not cfg.concierge_reminders_approved:
            offered -= set(PRIORITY)
        if not draft.email_verified_at:
            offered.discard("email")
    # Independently offer the inbound-only disclosure, without enabling the
    # global worker or making WhatsApp a candidate for an inactivity reminder.
    if (
        getattr(cfg, "concierge_whatsapp_inbound_consent", False)
        and cfg.concierge_enabled and cfg.lead_response_enabled
        and draft.pin_configured_at and draft.sms_verified_at
        and not draft.submitted_at
    ):
        now = datetime.now(UTC)
        if (
            state.utc(draft.created_at) <= state.utc(draft.pin_configured_at) <= now
            and state.utc(draft.created_at) <= state.utc(draft.sms_verified_at) <= now
            and now < state.utc(draft.expires_at)
        ):
            offered.add("whatsapp")
    return offered


async def selections(db, row):
    return await consent.selections(db, row) if row else set()


async def changed(db, row, selected, now):
    await db.execute(
        update(Event)
        .where(
            Event.intake_id == row.intake_id,
            Event.kind == KIND,
            Event.state.in_(("pending", "reserved", "draft")),
        )
        .values(state="cancelled", next_at=None)
    )
    if selected:
        row.started_at = row.started_at or now
        row.idle_at = now + state.INACTIVITY
    elif not row.sms and not row.whatsapp:
        row.idle_at = None


async def _eligible(db, row, draft, intake, now):
    if not enabled() or row.handoff or row.owner_id or row.callback_requested:
        return {}
    lead = await db.get(ResponseLead, intake.id, populate_existing=True)
    if not lead or (
        lead.status != "open"
        or lead.owner_id
        or lead.connected_at
        or lead.submitted_at
        or lead.attempted_at
        or lead.callback_requested_at
    ):
        return {}
    if row.reply_at and now - state.utc(row.reply_at) < state.INACTIVITY:
        return {}
    grants = await consent.effective_grants(db, row, draft, intake, now)
    return {
        channel: grant for channel, grant in grants.items()
        if channel in PRIORITY and now - state.utc(grant.at) >= state.INACTIVITY
    }


async def inactive(db, row, draft, intake, now):
    """Called under the conversation lock from the normal ten-second worker."""
    from app.services.concierge import whatsapp_reminder

    if await whatsapp_reminder.schedule(db, row, draft, intake, now):
        return True
    if not await selections(db, row):
        return False
    if not row.idle_at or now < state.utc(row.idle_at):
        return True
    due = state.utc(row.idle_at)
    row.idle_at = None
    if now - due > timedelta(days=1) or await db.scalar(
        select(Event.id)
        .where(Event.intake_id == row.intake_id, Event.dedupe.in_((KIND, "inactive")))
        .limit(1)
    ):
        return True
    grants = await _eligible(db, row, draft, intake, now)
    if not grants:
        return True
    if not state.coverage(await agent_settings.load_firm_communication_rules(db), now):
        deadline = await state.deadline(db, now)
        if deadline and deadline <= due + timedelta(days=1):
            row.idle_at = deadline
        return True
    try:
        progress = await program.project(db, draft, intake, inactive=True)
    except ValueError:
        return True
    if progress.review or progress.submitted or progress.next_step in ("review", "submitted"):
        return True
    route = Transport()
    chosen = None
    for channel in PRIORITY:
        if (
            channel in grants
            and channel in available(draft)
            and (await route.free_reminder(db, intake.id, channel, now) is True)
        ):
            chosen = channel
            break
    channel = chosen or next(ch for ch in PRIORITY if ch in grants)
    row.inactive = True
    event = state.record(db, row, KIND, now, dedupe=KIND, disclosure=consent.DISCLOSURE)
    event.channel, event.locale = channel, grants[channel].locale
    event.state, event.next_at = ("pending", now) if chosen else ("draft", None)
    await db.flush()
    if not chosen:
        await followup_log.record_result(db, row, event, now, status="blocked")
    return True


async def reserve(db, now):
    from app.services.concierge import whatsapp_reminder

    event = await db.scalar(
        select(Event)
        .where(
            Event.kind == KIND,
            Event.dedupe == KIND,
            Event.disclosure.is_distinct_from(whatsapp_reminder.DISCLOSURE),
            Event.next_at <= now,
            Event.state.in_(("pending", "reserved")),
        )
        .order_by(Event.next_at, Event.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not event:
        return None
    if event.state == "pending":
        event.state, event.next_at = "reserved", now + LEASE
    # An expired lease can only be reconciled. No retry after ambiguous acceptance.
    return event.id, event.intake_id


async def dispatch(db, ticket, now):
    from app.services.concierge import whatsapp_reminder

    event_id, file_id = ticket
    phone = await db.scalar(
        select(state.Draft.phone).where(state.Draft.intake_id == file_id).with_for_update()
    )
    if phone:
        await state.lock_recipient(db, canonical_phone(phone))
    linked = await state.file_for(db, file_id, lock=True)
    event = await db.get(Event, event_id, with_for_update=True, populate_existing=True)
    if not event or (
        event.intake_id != file_id
        or event.kind != KIND
        or event.dedupe != KIND
        or event.disclosure == whatsapp_reminder.DISCLOSURE
        or event.state != "reserved"
    ):
        return
    if not linked or event.channel not in PRIORITY:
        event.state, event.next_at = "cancelled", None
        return
    row, draft, intake = linked
    if not event.next_at or now >= state.utc(event.next_at) or event.attempts:
        await followup_log.record_result(db, row, event, now, status="uncertain")
        return
    grants = await _eligible(db, row, draft, intake, now)
    grant = grants.get(event.channel)
    if not grant or (
        not row.inactive
        or row.idle_at
        or event.disclosure != consent.DISCLOSURE
        or state.utc(grant.at) >= state.utc(event.at)
        or event.locale != grant.locale
        or not timedelta(0) <= now - state.utc(event.at) < state.SLA
    ):
        event.state, event.next_at = "cancelled", None
        return
    route = Transport()
    if (
        not state.coverage(await agent_settings.load_firm_communication_rules(db), now)
        or event.channel not in available(draft)
        or await route.free_reminder(db, file_id, event.channel, now) is not True
    ):
        await followup_log.record_result(db, row, event, now, status="blocked")
        return
    try:
        progress = await program.project(db, draft, intake, inactive=True)
    except ValueError:
        progress = None
    if (
        not progress
        or progress.review
        or progress.submitted
        or (
            lead_guidance.options(progress, "resume") not in (("resume", "help"), ("check", "help"))
        )
    ):
        event.state, event.next_at = "cancelled", None
        return
    # Only locally rendered copy and a clean public re-verification link.
    text = lead_guidance.draft(progress, event.locale, "resume")
    event.attempts += 1
    try:
        async with asyncio.timeout(12):
            result = await route.submit(
                channel=event.channel,
                intake_id=file_id,
                event_id=event.id,
                text=text,
            )
    except Exception:
        result = Outcome("unknown")
    await followup_log.record_result(
        db,
        row,
        event,
        now,
        status={"accepted": "accepted", "blocked": "blocked", "refused": "failed"}.get(
            result.status, "uncertain"
        ),
        provider=result.provider,
        reference=result.reference,
    )


async def tick():
    if not enabled() or not Transport().offered():
        return
    for _ in range(6):
        async with SessionLocal.begin() as db:
            ticket = await reserve(db, datetime.now(UTC))
        if not ticket:
            return
        async with SessionLocal.begin() as db:
            await dispatch(db, ticket, datetime.now(UTC))
