"""Internal funding response clocks. No outbound authority or transport lives here."""

import hashlib
import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.enums import Role
from app.models.concierge import Conversation, ResponseAlert, ResponseEvent, ResponseLead
from app.services.ai import agent_settings
from app.services.communication_events import publish_communication_event
from app.services.concierge import alerts, state
from app.services.concierge.state import Bucket, Intake, utc
from app.services.pilot_campaign_attribution import intake_acquisition

log = logging.getLogger(__name__)
PHASES = {0: 60, 60: 90, 90: 120}
REASONS = {
    "verified_start",
    "referral",
    "submission",
    "preferences",
    "callback",
    "manual",
    "inbound",
}


def enabled():
    cfg = get_settings()
    return cfg.concierge_enabled and cfg.lead_response_enabled


def active_files():
    return (
        select(Intake)
        .join(Bucket, Bucket.id == Intake.bucket_id)
        .where(
            Intake.archived_at.is_(None),
            Intake.delete_requested_at.is_(None),
            Bucket.archived_at.is_(None),
        )
    )


def visible():
    return select(ResponseLead).where(
        ResponseLead.intake_id.in_(active_files().with_only_columns(Intake.id))
    )


async def covered(db, now):
    return state.coverage(await agent_settings.load_firm_communication_rules(db), now)


async def _lock(db, intake_id):
    # Serialize the very first insert too. Never merge two applications by phone.
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import func

        await db.execute(select(func.pg_advisory_xact_lock(346, func.hashtext(str(intake_id)))))
    return await db.get(ResponseLead, intake_id, with_for_update=True, populate_existing=True)


def _record(db, lead, kind, now, *, event_key=None, user=None):
    lead.version += 1
    lead.last_event, lead.last_event_at = kind, now
    db.add(
        ResponseEvent(
            intake_id=lead.intake_id,
            generation=lead.generation,
            kind=kind,
            at=now,
            dedupe=event_key or f"staff:{lead.version}",
            actor_id=user.id if user else None,
        )
    )


async def invalidate(db, lead):
    # An invalidation has no file identifier. Refetch under the current staff identity.
    recipients = set(
        await db.scalars(
            select(ResponseAlert.recipient_id).where(
                ResponseAlert.intake_id == lead.intake_id,
                ResponseAlert.generation == lead.generation,
                ResponseAlert.recipient_id.is_not(None),
            )
        )
    )
    if lead.owner_id:
        recipients.add(lead.owner_id)
    await publish_communication_event(db, recipient_user_ids=recipients, event_type="sync.required")


async def _notify(db, lead, now):
    # A transient bell failure must not roll back the borrower's save. The same
    # durable clock retries the current phase, never a backlog of stale pages.
    await db.flush()
    try:
        async with db.begin_nested():
            await alerts.enqueue(db, lead, now, covered=await covered(db, now))
    except Exception:
        log.error("Lead response notification deferred")
        lead.next_at = now + timedelta(seconds=5)
        return
    delay = PHASES.get(lead.phase)
    lead.next_at = utc(lead.started_at) + timedelta(seconds=delay) if delay else None


def satisfied(lead):
    return bool(
        lead.status == "closed"
        or lead.connected_at
        or (lead.mode == "assistant" and lead.assistant_accepted_at)
        or (lead.mode == "callback" and lead.callback_completed_at)
    )


async def _route(db, lead, row, now):
    if row.callback_requested:
        lead.mode = "callback"
        if not lead.callback_requested_at:
            lead.callback_requested_at = now
            _record(db, lead, "callback_requested", now)
    elif row.handoff or row.owner_id or lead.owner_id:
        lead.mode = "exception"
    elif row.sms or row.whatsapp:
        if not lead.assistant_eligible_at:
            lead.assistant_eligible_at = now
            _record(db, lead, "assistant_eligible", now)
        if row.status == "pending" and await covered(db, now):
            lead.mode, lead.assistant_status = "assistant", "pending"
            lead.assistant_event_id = await db.scalar(
                select(state.Event.id)
                .where(
                    state.Event.intake_id == row.intake_id,
                    state.Event.state.in_(("pending", "reserved")),
                    state.Event.kind.in_(("welcome", "inbound")),
                )
                .order_by(state.Event.at.desc())
                .limit(1)
            )
            return
        lead.mode = "exception"
    if lead.assistant_status == "pending":
        lead.assistant_status, lead.assistant_event_id = "blocked", None


async def pause(db, row, now, *, revoked=False, deadline_elapsed=False):
    if not enabled():
        return
    lead = await _lock(db, row.intake_id)
    if (
        lead
        and lead.status == "open"
        and (revoked or (not satisfied(lead) and lead.mode in {"assistant", "callback"}))
    ):
        # Missing the response target leaves the requested call outstanding.
        # STOP and submission still retire it through the ordinary pause path.
        if (
            deadline_elapsed
            and not revoked
            and lead.mode == "callback"
            and lead.callback_requested_at
            and row.callback_requested
            and not lead.submitted_at
        ):
            return
        if revoked:
            lead.status, lead.next_at = "closed", None
        lead.mode, lead.assistant_status, lead.assistant_event_id = "review", "blocked", None
        _record(db, lead, "paused", now)
        await invalidate(db, lead)


async def transition(db, event, name, now):
    """Bind staff metrics to the exact reserved message. Never reuse a prior receipt."""
    if not enabled() or event.kind not in {"welcome", "inbound"}:
        return True
    lead = await _lock(db, event.intake_id)
    if not lead:
        return name != "attempted"
    if lead.assistant_event_id != event.id or lead.mode != "assistant":
        # A receipt can arrive while a later request is waiting. Credit only
        # the original acceptance, never the new cycle or its active timer.
        if name in {"delivered", "failed"} and event.receipt:
            prior = await db.scalar(
                select(ResponseEvent.generation).where(
                    ResponseEvent.intake_id == event.intake_id,
                    ResponseEvent.dedupe == f"accept:{event.id}",
                )
            )
            if prior:
                db.add(
                    ResponseEvent(
                        intake_id=event.intake_id,
                        generation=prior,
                        kind="assistant_" + name,
                        at=now,
                        dedupe=f"receipt:{event.id}",
                    )
                )
                await invalidate(db, lead)
        return False
    if name == "attempted":
        if (
            satisfied(lead)
            or lead.owner_id
            or lead.assistant_status != "pending"
            or now >= utc(lead.assistant_eligible_at) + state.SLA
        ):
            return False
        lead.assistant_attempted_at = lead.assistant_attempted_at or now
    elif name == "accepted":
        lead.assistant_accepted_at, lead.next_at, lead.assistant_status = now, None, "accepted"
    elif name == "delivered":
        lead.assistant_delivered_at, lead.assistant_status = now, "delivered"
    elif name == "failed":
        lead.mode, lead.assistant_status = "exception", "review"
        if not satisfied(lead):
            lead.next_at = now
    else:
        raise ValueError("Invalid response transition")
    _record(
        db,
        lead,
        "assistant_" + name,
        now,
        event_key=f"accept:{event.id}" if name == "accepted" else None,
    )
    await invalidate(db, lead)
    return True


async def ingest(db, intake, *, kind, reference=None, now=None, user=None, conversation=None):
    """Private transaction hook. The caller authenticates the event, never a public event API."""
    if not enabled() or kind not in REASONS:
        return None
    if conversation is not None and conversation.intake_id != intake.id:
        return None
    if kind in {"callback", "inbound"} and not reference:
        return None
    from app.services.concierge.sources import eligible_origin

    now = now or datetime.now(UTC)
    await db.flush()
    if not await db.scalar(
        active_files().with_only_columns(Intake.id).where(Intake.id == intake.id)
    ):
        return None
    if kind in {"verified_start", "referral", "submission"} and not await eligible_origin(
        db, intake, kind
    ):
        return None
    if kind == "manual" and (
        not user
        or not await alerts.allowed(db, user)
        or not await eligible_origin(db, intake, "manual")
    ):
        return None
    lead = await _lock(db, intake.id)
    if kind == "manual" and lead:
        raise HTTPException(409, "Already in the response center.")
    # References are stable internal event IDs. No raw message, UTM or destination is persisted.
    key = hashlib.sha256(f"{kind}:{reference or ''}".encode()).hexdigest()
    if lead and await db.scalar(
        select(ResponseEvent.id).where(
            ResponseEvent.intake_id == intake.id, ResponseEvent.dedupe == key
        )
    ):
        return lead
    first = lead is None
    if first:
        lead = ResponseLead(
            intake_id=intake.id,
            generation=1,
            version=0,
            source=intake_acquisition(intake)["source"],
            status="open",
            phase=0,
            kind=kind,
            started_at=now,
            due_at=now + state.SLA,
        )
        db.add(lead)
    elif kind in {"inbound", "callback"} and (
        satisfied(lead)
        or (
            now >= utc(lead.due_at)
            and not lead.owner_id
            and (kind != "callback" or not lead.callback_requested_at)
        )
    ):
        # Only a genuinely new request after resolution gets a new cycle.
        lead.generation += 1
        lead.status, lead.phase, lead.kind = "open", 0, kind
        lead.started_at, lead.due_at = now, now + state.SLA
        lead.owner_id = lead.acknowledged_at = lead.attempted_at = lead.connected_at = None
        lead.mode, lead.assistant_status, lead.assistant_event_id = "review", "blocked", None
        lead.assistant_eligible_at = None
        lead.assistant_attempted_at = None
        lead.assistant_accepted_at = None
        lead.assistant_delivered_at = None
        lead.callback_requested_at = None
        lead.callback_completed_at = None
        first = True
    if kind == "submission":
        lead.submitted_at = lead.submitted_at or now
    _record(db, lead, kind, now, event_key=key, user=user)
    # Flush parent before any routing query can autoflush a child event.
    if first:
        await db.flush([lead])
    # A secure chat on the file never grants SMS authority or inherits its intent.
    if conversation and not satisfied(lead):
        if first and conversation.owner_id:
            lead.owner_id = conversation.owner_id
        await _route(db, lead, conversation, now)
    if first:
        await _notify(db, lead, now)
    else:
        await invalidate(db, lead)
    await db.flush()
    return lead


async def advance(db, now):
    leads = list(
        await db.scalars(
            select(ResponseLead)
            .where(
                ResponseLead.status == "open",
                ResponseLead.connected_at.is_(None),
                ResponseLead.next_at <= now,
            )
            .order_by(ResponseLead.next_at, ResponseLead.intake_id)
            .limit(64)
            .with_for_update(skip_locked=True)
        )
    )
    for lead in leads:
        if not await db.scalar(
            active_files().with_only_columns(Intake.id).where(Intake.id == lead.intake_id)
        ):
            lead.status, lead.next_at = "closed", None
            _record(db, lead, "archived", now)
            continue
        elapsed = (now - utc(lead.started_at)).total_seconds()
        # After downtime, page for today's severity once. Never send three alerts together.
        phase = max(p for p in (0, 60, 90, 120) if p <= max(0, elapsed))
        if phase > lead.phase:
            lead.phase = phase
            _record(db, lead, {60: "backup", 90: "supervisor", 120: "missed"}[phase], now)
        await _notify(db, lead, now)
    await db.flush()


async def tick():
    if enabled():
        async with SessionLocal.begin() as db:
            await advance(db, datetime.now(UTC))


def actions(lead, user, *, suppressed):
    if lead.status == "closed":
        if suppressed:
            return []
        return ["resume"] if lead.owner_id == user.id or user.role == Role.SUPER_ADMIN else []
    if not lead.owner_id:
        return ["claim"]
    if lead.owner_id != user.id:
        return ["takeover"] if user.role == Role.SUPER_ADMIN or lead.phase >= 60 else []
    result = ["release", "close"]
    if not suppressed and lead.mode == "callback" and not lead.callback_completed_at:
        result.append("callback_done")
    if not lead.connected_at and not suppressed:
        if not lead.attempted_at:
            result.append("attempt")
        result.append("connected")
    return result


async def sync_conversation(db, row, lead, now):
    """One staff owner across Messages and the response queue. No new sendable work."""
    if not row:
        return
    if row.status != "dead_letter":
        await state.cancel(db, row)
    row.owner_id, row.handoff = lead.owner_id, True
    if row.status not in {"closed", "suppressed", "review", "dead_letter"}:
        row.status = "paused"
    if lead.attempted_at or lead.status == "closed":
        row.due_at = None
    if lead.last_event == "callback_done":
        from app.services.concierge import worker

        if not row.callback_requested:
            raise HTTPException(409, "No requested callback.")
        row.callback_at, row.callback_requested = now, False
        await worker.answered(db, row, now)
        state.record(db, row, "callback_done", now, actor=lead.owner_id)
    else:
        state.record(db, row, "response_" + lead.last_event, now, actor=lead.owner_id)


async def _operate(db, lead, user, name, now):
    if name in {"claim", "takeover"}:
        if lead.mode == "assistant" and not lead.assistant_accepted_at:
            lead.mode, lead.assistant_status, lead.assistant_event_id = "exception", "blocked", None
        lead.owner_id = user.id
        lead.acknowledged_at = lead.acknowledged_at or now
    elif name == "release":
        lead.owner_id = None
    elif name == "close":
        lead.status, lead.next_at = "closed", None
    elif name == "resume":
        lead.status, lead.owner_id = "open", user.id
        if not satisfied(lead) and lead.phase < 120:
            lead.next_at = utc(lead.started_at) + timedelta(seconds=PHASES[lead.phase])
    elif name in {"connected", "attempt", "callback_done"}:
        lead.attempted_at = lead.attempted_at or now
        if name == "callback_done":
            lead.callback_completed_at, lead.next_at = now, None
        if name == "connected":
            lead.connected_at, lead.next_at = now, None
    _record(db, lead, name, now, user=user)
    await invalidate(db, lead)


async def action(db, intake_id, user, payload, now):
    from app.services.concierge.response_desk import suppressed_contact

    intake = await db.scalar(active_files().where(Intake.id == intake_id))
    if not intake:
        raise HTTPException(404, "File unavailable.")
    if payload.action == "manual":
        if payload.version or not await ingest(db, intake, kind="manual", user=user, now=now):
            raise HTTPException(404, "No eligible file.")
        return
    # Match the existing desk's lock order. Old versions are never replayed.
    row = await db.get(Conversation, intake_id, with_for_update=True, populate_existing=True)
    lead = await _lock(db, intake_id)
    if not lead:
        raise HTTPException(404, "File unavailable.")
    if lead.version != payload.version or payload.action not in actions(
        lead, user, suppressed=await suppressed_contact(db, intake, row)
    ):
        raise HTTPException(409, "Ownership, status or permission changed. Refresh the queue.")
    await _operate(db, lead, user, payload.action, now)
    await sync_conversation(db, row, lead, now)
    await db.flush()


async def legacy_action(db, row, user, name, now):
    """The existing conservative desk can attest performed actions, never AI acceptance."""
    if not enabled():
        return
    lead = await _lock(db, row.intake_id)
    if not lead:
        return
    if not await alerts.allowed(db, user):
        raise HTTPException(403, "Duty access required.")
    op = {
        "claim": "claim",
        "handoff": "release",
        "escalate": "release",
        "release": "release",
        "sms_recorded": "attempt",
        "callback_done": "callback_done",
    }.get(name)
    if lead.status != "open" or (lead.owner_id and lead.owner_id != user.id):
        raise HTTPException(409, "Check the response center for the current owner.")
    if op:
        await _operate(db, lead, user, op, now)
