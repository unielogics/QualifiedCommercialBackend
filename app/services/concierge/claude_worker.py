"""Direct Claude assistance for the staff inbox. No messaging or billing tools.

The signal is a latency optimization. Only a fresh, saved, currently eligible
event can cause a request. Reserve and commit before the provider boundary,
then re-read ownership, disclosure, opt-outs and the file before showing a draft.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models.concierge import ClaudeAttempt, Conversation, Event, ResponseLead
from app.services.ai import concierge_progress as program
from app.services.concierge import (
    claude_api,
    claude_budget,
    claude_identity,
    lead_guidance,
    response,
    state,
    wakeup,
)

log = logging.getLogger(__name__)
_task = None
_LEASE = timedelta(seconds=45)


def enabled():
    cfg = get_settings()
    return bool(
        cfg.concierge_claude_enabled
        and response.enabled()
        and not cfg.concierge_automation
        and not cfg.concierge_bedrock
    )


def _window(now):
    cfg = get_settings()
    start, end = cfg.concierge_claude_start_at, cfg.concierge_claude_expires_at
    if not (enabled() and start and start.tzinfo and end and end.tzinfo and start <= now < end):
        return None
    return max(start, now - state.SLA), end


@dataclass(frozen=True)
class Work:
    event_id: UUID
    version: int
    locale: str
    intent: str
    progress: program.Progress


async def _snapshot(db, event, now, *, locked=False):
    if not event or event.state != "draft" or event.kind not in ("welcome", "inbound", "inactive"):
        return None
    window = _window(now)
    if not window or not window[0] <= state.utc(event.at) <= now:
        return None
    linked = await state.file_for(db, event.intake_id, lock=locked)
    if not linked:
        return None
    row, draft, intake = linked
    lead = await db.get(ResponseLead, row.intake_id)
    if (
        row.status != "draft"
        or row.handoff
        or row.owner_id
        or row.callback_requested
        or row.suggestion
        or row.intent not in ("status", "next", "resume")
        or not (row.sms or row.whatsapp)
        or (row.sms, row.whatsapp, row.locale) != (event.sms, event.whatsapp, event.locale)
        or draft.submitted_at
        or state.utc(draft.expires_at) <= now
        or intake.delete_requested_at
        or intake.client_contact_suppressed
        or not lead
        or lead.owner_id
        or response.satisfied(lead)
        or lead.submitted_at
        or lead.attempted_at
        or lead.mode == "callback"
        or (
            event.kind == "inactive"
            and (not row.inactive or not get_settings().concierge_reminders_approved)
        )
        or await state.blocked(db, row, draft, intake)
    ):
        return None
    latest = await db.scalar(
        select(Event)
        .where(Event.intake_id == row.intake_id, Event.kind == "preferences")
        .order_by(Event.at.desc(), Event.id.desc())
        .limit(1)
    )
    if (
        not latest
        or latest.disclosure != state.DISCLOSURE
        or (latest.sms, latest.whatsapp) != (row.sms, row.whatsapp)
        or state.utc(latest.at) > state.utc(event.at)
    ):
        return None
    try:
        progress = await program.project(db, draft, intake, inactive=row.inactive)
    except ValueError:
        return None
    if progress.review or progress.submitted:
        return None
    return Work(event.id, row.version, row.locale, row.intent, progress)


async def claim(db, now):
    window = _window(now)
    if not window:
        return None
    since, end = window
    # PostgreSQL's row lock serializes competing consumers. The attempt PK also
    # prevents an old snapshot from reserving the same event twice.
    event = await db.scalar(
        select(Event)
        .join(Conversation, Conversation.intake_id == Event.intake_id)
        .where(
            Event.state == "draft",
            Event.at >= since,
            Event.at <= now,
            Event.kind.in_(("welcome", "inbound", "inactive")),
            Conversation.status == "draft",
            Conversation.handoff.is_(False),
            Conversation.owner_id.is_(None),
            ~select(ClaudeAttempt.event_id).where(ClaudeAttempt.event_id == Event.id).exists(),
        )
        .order_by(Event.at, Event.id)
        .limit(1)
        .with_for_update(of=Event, skip_locked=True)
    )
    if event is None:
        return None
    work = await _snapshot(db, event, now)
    reserved = work is not None and await claude_budget.reserve(db, now)
    db.add(
        ClaudeAttempt(
            event_id=event.id,
            started_at=now,
            ends_at=end,
            status="reserved" if reserved else "staff",
        )
    )
    await db.flush()
    return work if reserved else False


async def finish(db, work, result, now):
    attempt = await db.get(
        ClaudeAttempt, work.event_id, with_for_update=True, populate_existing=True
    )
    if not attempt or attempt.status != "reserved":
        return
    if state.utc(attempt.ends_at) != get_settings().concierge_claude_expires_at:
        return
    await claude_budget.settle(db, now, result.cost_micros, result.status)
    attempt.status = result.status
    if result.status != "ok":
        return
    event = await db.get(Event, work.event_id, populate_existing=True)
    current = await _snapshot(db, event, now, locked=True)
    if (
        not current
        or current != work
        or result.text
        not in {
            lead_guidance.render(work.locale, a)
            for a in lead_guidance.options(work.progress, work.intent)
        }
    ):
        attempt.status = "stale"
        return
    row = await db.get(Conversation, event.intake_id)
    # ClaudeAttempt is the audit trail. A private suggestion must never
    # invalidate an applicant's outstanding consent or revocation form.
    row.suggestion, row.ai_assisted = result.text, True
    await response.invalidate(db, await db.get(ResponseLead, event.intake_id))


async def recover(db, now):
    # Interrupted inference is never replayed. Retain its full cost reservation.
    stale = (
        await db.scalars(
            select(ClaudeAttempt)
            .where(
                ClaudeAttempt.status == "reserved",
                ClaudeAttempt.started_at <= now - _LEASE,
                ClaudeAttempt.ends_at == get_settings().concierge_claude_expires_at,
            )
            .limit(8)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for job in stale:
        await claude_budget.settle(db, now, None, "uncertain")
        job.status = "uncertain"
    await claude_budget.maintain(db, now)


async def _current(work):
    async with SessionLocal() as db:
        attempt = await db.get(ClaudeAttempt, work.event_id)
        now = datetime.now(UTC)
        if (
            not attempt
            or attempt.status != "reserved"
            or state.utc(attempt.started_at) + _LEASE <= now
            or state.utc(attempt.ends_at) != get_settings().concierge_claude_expires_at
        ):
            return False
        budget = await claude_budget.health(db, now)
        if (
            budget["state"] not in ("ready", "busy")
            or budget["held_micros"] < claude_api.RESERVE_MICROS
        ):
            return False
        return await _snapshot(db, await db.get(Event, work.event_id), now) == work


async def _rank(work):
    # The hold is committed. Don't hold a DB transaction across either network hop.
    fallback = claude_api.Decision("", 0, "fallback")
    if not await _current(work):
        return fallback
    cfg = get_settings()
    if cfg.concierge_claude_wif_enabled:
        target = claude_identity.target(cfg)
        bearer = await claude_identity.acquire(cfg)
        if isinstance(bearer, claude_api.Decision):
            return bearer
        # STOP, takeover, progress or the budget may have changed during exchange.
        if not await _current(work) or target != claude_identity.target(get_settings()):
            return fallback
        return await claude_api.choose(work.progress, work.locale, work.intent, bearer=bearer)
    return await claude_api.choose(
        work.progress,
        work.locale,
        work.intent,
        api_key=cfg.concierge_claude_api_key.get_secret_value(),
    )


async def run():
    if not enabled():
        return
    async with SessionLocal.begin() as db:
        await recover(db, datetime.now(UTC))
    for _ in range(8):
        async with SessionLocal.begin() as db:
            work = await claim(db, datetime.now(UTC))
        if work is None:
            break
        if work is False:
            continue
        result = await _rank(work)
        async with SessionLocal.begin() as db:
            await finish(db, work, result, datetime.now(UTC))


async def _listen(signal):
    while True:
        try:
            await run()
        except Exception:
            log.error("Claude draft scan failed. Staff queue remains active.")
        try:
            await asyncio.wait_for(signal.wait(), timeout=10)
        except TimeoutError:
            pass


def start():
    global _task
    if not enabled() or (_task and not _task.done()):
        return
    wakeup.active = wakeup.QueueWakeup()
    _task = asyncio.create_task(_listen(wakeup.active), name="qc-claude-drafts")


async def stop():
    global _task
    wakeup.active = None
    if _task:
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
        _task = None


def display_draft(row, progress, locale):
    allowed = lead_guidance.options(progress, row.intent)
    if (
        row.ai_assisted
        and enabled()
        and row.locale == locale
        and not row.handoff
        and not row.owner_id
        and row.suggestion in {lead_guidance.render(locale, a) for a in allowed}
    ):
        return row.suggestion
    return lead_guidance.draft(progress, locale, row.intent)
