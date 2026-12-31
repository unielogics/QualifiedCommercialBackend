"""Bounded durable dispatch. Reserve before I/O, require proof of non-acceptance to retry."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models.concierge import Conversation, Event
from app.services.ai import agent_settings
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone
from app.services.concierge import draft_suggestion, followup, response, scoped_mcp, state
from app.services.concierge.channels import Channels, Outcome

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE = timedelta(seconds=60)
BATCH = 12


async def maintain(db, now):
    await draft_suggestion.prune(db, now)
    due = (
        await db.scalars(
            select(Conversation)
            .where(
                or_(
                    (Conversation.due_at <= now) & Conversation.escalated.is_(False),
                    Conversation.idle_at <= now,
                )
            )
            .order_by(Conversation.due_at.asc().nullslast(), Conversation.idle_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in due:
        linked = await state.file_for(db, row.intake_id)
        if not linked:
            await state.stop(db, row, now)
            continue
        _, draft, intake = linked
        if draft.submitted_at:
            await state.stop(db, row, now, submitted=True)
            continue
        if await state.blocked(db, row, draft, intake):
            await state.stop(db, row, now)
            continue
        if row.due_at and state.utc(row.due_at) <= now and not row.escalated:
            # The response center owns reassignment for enrolled requests.
            if response.enabled() and await db.get(response.ResponseLead, row.intake_id):
                row.escalated = True
                row.handoff = True
                await response.pause(db, row, now, deadline_elapsed=True)
                await state.cancel(db, row)
                state.record(db, row, "escalate", now)
            else:
                await escalate(db, row, now)
        if row.idle_at and state.utc(row.idle_at) <= now:
            if await followup.inactive(db, row, draft, intake, now):
                continue
            row.idle_at = None
            if (
                row.handoff
                or row.status in {"closed", "suppressed", "review"}
                or not (row.sms or row.whatsapp)
                or state.utc(draft.expires_at) <= now
            ):
                continue
            if not await db.scalar(
                select(Event.id).where(Event.intake_id == row.intake_id, Event.dedupe == "inactive")
            ):
                try:
                    progress = await program.project(db, draft, intake)
                except ValueError:
                    await state.stop(db, row, now)
                    continue
                if not (progress.submitted or progress.review):
                    row.inactive, row.intent = True, "resume"
                    await state.cancel(db, row)
                    await state.enqueue(db, row, "inactive", now, dedupe="inactive")


async def escalate(db, row, now, actor=None):
    # Reassign to the shared, restricted funding queue, never another tenant.
    if row.status != "dead_letter":
        await state.cancel(db, row)
    row.handoff, row.escalated, row.owner_id = True, True, None
    if row.status not in {"review", "dead_letter"}:
        row.status = "paused"
    state.record(db, row, "escalate", now, actor=actor)


async def reserve(db, now):
    event = await db.scalar(
        select(Event)
        .join(Conversation, Conversation.intake_id == Event.intake_id)
        .where(
            Event.kind.in_(("welcome", "inbound", "inactive")),
            Event.state.in_(("pending", "reserved")), Event.next_at <= now,
        )
        .order_by(Event.next_at, Event.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not event:
        return None
    if event.state == "reserved":
        # A process may have died after crossing the network boundary.
        event.state, event.next_at = "uncertain", None
        row = await db.get(Conversation, event.intake_id, with_for_update=True)
        row.status, row.handoff = "review", True
        state.record(db, row, "uncertain", now)
        await response.transition(db, event, "failed", now)
        return None
    event.state, event.next_at = "reserved", now + LEASE
    return event.id, event.intake_id


async def answered(db, row, now):
    await db.execute(
        update(Event)
        .where(
            Event.intake_id == row.intake_id,
            Event.kind == "inbound",
            Event.answered_at.is_(None),
            Event.at <= now,
        )
        .values(answered_at=now)
        .execution_options(synchronize_session="fetch")
    )
    row.due_at = None
    row.escalated = False


async def dispatch(db, reservation, now, *, channels=None):
    channels = channels or Channels()
    event_id, intake_id = reservation
    phone = await db.scalar(
        select(state.Draft.phone).where(state.Draft.intake_id == intake_id).with_for_update()
    )
    if phone:
        await state.lock_recipient(db, canonical_phone(phone))
    linked = await state.file_for(db, intake_id, lock=True)
    event = await db.get(Event, event_id, with_for_update=True, populate_existing=True)
    if not event or event.intake_id != intake_id or event.state != "reserved" or event.kind not in (
        "welcome", "inbound", "inactive"
    ):
        return
    event.next_at = None
    if not linked:
        event.state = "cancelled"
        return
    row, draft, intake = linked
    if not get_settings().concierge_enabled or row.handoff or row.owner_id:
        event.state = "cancelled"
        return
    if draft.submitted_at:
        await state.stop(db, row, now, submitted=True)
        return
    if await state.blocked(db, row, draft, intake):
        await state.stop(db, row, now)
        return
    progress = await program.project(db, draft, intake, inactive=row.inactive)
    rules = await agent_settings.load_firm_communication_rules(db)
    invalid = (
        progress.review
        or progress.submitted
        or state.utc(draft.expires_at) <= now
        or (
            event.kind == "inactive"
            and (not row.inactive or not get_settings().concierge_reminders_approved)
        )
        or (event.sms, event.whatsapp) != (row.sms, row.whatsapp)
        or not event.channel
        or event.channel != await channels.route(db, row, event, now)
        or not state.coverage(rules, now)
        or (row.due_at and state.utc(row.due_at) <= now)
        or now - state.utc(event.at) > timedelta(minutes=5)
    )
    if invalid:
        row.status = event.state = "draft"
        await response.transition(db, event, "failed", now)
        return
    # One attempt per recipient per 30 seconds. Never send a stale replay in a burst.
    prior = await db.scalar(
        select(Event.at)
        .where(Event.intake_id == intake_id, Event.kind == "accepted")
        .order_by(Event.at.desc())
        .limit(1)
    )
    if prior and state.utc(prior) + timedelta(seconds=30) > now:
        event.state, event.next_at = "pending", state.utc(prior) + timedelta(seconds=30)
        return
    mediated = response.enabled() and event.kind in ("welcome", "inbound")
    outcome = Outcome("blocked")

    async def send_reserved():
        nonlocal outcome
        if mediated:
            if not await response.transition(db, event, "attempted", now):
                return
            text, ranked = await program.suggest(
                progress, row.locale, row.intent, use_bedrock=get_settings().concierge_bedrock
            )
            if ranked:
                state.record(db, row, "ranked", now)
        else:
            text = program.draft_text(progress, row.locale, row.intent)
        if not text or (mediated and not response.enabled()):
            return
        event.attempts += 1
        outcome = await channels.send(
            db, channel=event.channel, draft=draft, intake=intake, text=text, key=event.id
        )

    try:
        async with asyncio.timeout(18):
            if mediated:
                await scoped_mcp.invoke(
                    "send_step", send_reserved, progress=progress, locale=row.locale
                )
            else:
                await send_reserved()
    except Exception:
        outcome = Outcome("unknown")
    if (
        outcome.status == "accepted"
        and outcome.provider
        and outcome.reference
        and len(outcome.reference) <= 64
    ):
        event.state, event.provider, event.receipt = "accepted", outcome.provider, outcome.reference
        accepted = max(now, datetime.now(UTC))
        row.status, row.accepted_at = "accepted", row.accepted_at or accepted
        await answered(db, row, accepted)
        state.record(db, row, "accepted", accepted)
        await response.transition(db, event, "accepted", accepted)
    elif outcome.status == "refused":
        if event.attempts >= MAX_ATTEMPTS:
            row.status = event.state = "dead_letter"
        else:
            event.state, event.next_at = (
                "pending",
                now + timedelta(seconds=10 * 2 ** (event.attempts - 1)),
            )
        state.record(db, row, "failed", now)
    elif outcome.status == "blocked":
        row.status = event.state = "draft"
    else:
        event.state, row.status, row.handoff = "uncertain", "review", True
        state.record(db, row, "uncertain", now)
    if event.state in {"uncertain", "dead_letter", "draft"}:
        await response.transition(db, event, "failed", now)


async def receipt(db, provider, reference, status, now):
    if (
        not reference or status not in ("delivered", "failed")
        or not isinstance(provider, str) or provider.startswith("auto:")
    ):
        return
    match = await db.scalar(
        select(Event.intake_id).where(Event.provider == provider, Event.receipt == reference)
    )
    if not match:
        return
    row = await db.get(Conversation, match, with_for_update=True)
    event = await db.scalar(
        select(Event)
        .where(Event.provider == provider, Event.receipt == reference)
        .with_for_update()
    )
    if not row or not event or event.state != "accepted":
        return
    event.state = status
    if not await response.transition(db, event, status, now):
        return
    if status == "delivered":
        row.delivered_at = row.delivered_at or now
        if row.status == "accepted":
            row.status = "delivered"
    elif row.status not in ("closed", "suppressed"):
        row.status, row.handoff, row.escalated = "review", True, True
    state.record(db, row, status, now)


async def run():
    if not get_settings().concierge_enabled:
        return
    async with SessionLocal.begin() as db:
        await maintain(db, datetime.now(UTC))
    await followup.tick()
    for _ in range(BATCH):
        async with SessionLocal.begin() as db:
            reservation = await reserve(db, datetime.now(UTC))
        if not reservation:
            break
        try:
            async with SessionLocal.begin() as db:
                await dispatch(db, reservation, datetime.now(UTC))
        except Exception:
            # Leave an expired lease for review. No exception or SQL parameters in logs.
            log.error("Concierge dispatch interrupted. Reconcile the reservation.")
