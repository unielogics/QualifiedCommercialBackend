"""Funding-only desk projection, first-party application cohorts and supervised actions."""

from datetime import timedelta
from math import ceil

from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import get_settings
from app.models.concierge import Conversation, Event
from app.models.user import User
from app.services.ai import agent_settings
from app.services.ai import concierge_progress as program
from app.services.concierge import followup_log, state, worker
from app.services.concierge.channels import Channels
from app.services.concierge.state import utc

PAGE = 25
_SOCIAL = {
    "messenger": (
        "Review the Messenger conversation in Meta Business Suite.",
        "Revise la conversación de Messenger en Meta Business Suite.",
    ),
    "instagram": (
        "Review the Instagram conversation in Meta Business Suite.",
        "Revise la conversación de Instagram en Meta Business Suite.",
    ),
    "whatsapp": (
        "Review the conversation in WhatsApp Business.",
        "Revise la conversación en WhatsApp Business.",
    ),
}


async def social_review(db, row, locale):
    """Keep a pending social turn on its original channel, even after a claim."""
    if not row or not row.reply_at:
        return None
    # The inbound writer stamps reply_at and the event together. A new SMS
    # supersedes the old turn, while a staff action or consent edit does not.
    channel = await db.scalar(
        select(Event.channel)
        .where(
            Event.intake_id == row.intake_id,
            Event.kind == "inbound",
            Event.at == row.reply_at,
            Event.answered_at.is_(None),
            Event.channel.in_(tuple(_SOCIAL)),
        )
        .limit(1)
    )
    return _SOCIAL[channel][int(locale == "es")] if channel else None


async def alerts(db, now):
    """A count of deadlines for the funding inbox, never authority to contact."""
    deadlines = state.files().with_only_columns(
        Conversation.due_at, maintain_column_froms=True
    ).where(
        Conversation.due_at.is_not(None),
        Conversation.status.not_in(("closed", "suppressed")),
        state.Draft.submitted_at.is_(None),
        state.Draft.sms_verified_at.is_not(None),
        state.Draft.expires_at > now,
    ).subquery()
    waiting, overdue = (await db.execute(select(
        func.count(deadlines.c.due_at),
        func.count().filter(deadlines.c.due_at <= now),
    ))).one()
    return {"waiting": waiting, "overdue": overdue}


def distribution(pairs):
    seconds = sorted(max(0, (utc(end) - utc(start)).total_seconds()) for start, end in pairs if end)

    def percentile(p):
        return round(seconds[ceil(p * len(seconds)) - 1], 1) if seconds else None

    return {
        "p50_seconds": percentile(0.5),
        "p90_seconds": percentile(0.9),
        "within_120_pct": round(100 * sum(x <= 120 for x in seconds) / len(pairs), 1)
        if pairs
        else None,
    }


async def metrics(db, query, now):
    # Use only scoped IDs, event codes and timestamps, never the source JSON or SMS bodies.
    q = query.with_only_columns(
        Conversation.intake_id,
        Conversation.started_at,
        Conversation.accepted_at,
        Conversation.callback_at,
        Conversation.duplicates,
        Conversation.handoff,
        Conversation.status,
        state.Draft.submitted_at,
        maintain_column_froms=True,
    ).where(Conversation.started_at.is_not(None))
    rows = (await db.execute(q)).all()
    events = Event.intake_id.in_(select(q.subquery().c.intake_id))
    replies = (
        await db.execute(select(Event.at, Event.answered_at).where(events, Event.kind == "inbound"))
    ).all()
    recorded = dict((await db.execute(
        select(Event.intake_id, Event.at).where(events, Event.dedupe == "staff-welcome")
    )).all())
    pairs = [
        (r.started_at, min((utc(t) for t in (r.accepted_at, r.callback_at, recorded.get(r.intake_id)) if t), default=None))
        for r in rows
    ]
    oldest = await db.scalar(
        select(func.min(Event.at)).where(events, Event.state.in_(("reserved", "pending")))
    )
    errors = await db.scalar(
        select(func.count())
        .select_from(Event)
        .where(events, Event.state.in_(("uncertain", "dead_letter", "failed")))
    )
    health = {
        "oldest_seconds": int(max(0, (now - utc(oldest)).total_seconds())) if oldest else 0,
        "errors": errors,
        "duplicates": sum(r.duplicates for r in rows),
        "paused": not get_settings().concierge_automation,
    }
    return {
        "eligible": len(rows),
        "contacted": sum(bool(end) for _, end in pairs),
        "staff_sms_recorded": len(recorded),
        **distribution(pairs),
        "replies": len(replies),
        **{"reply_" + k: v for k, v in distribution(replies).items()},
        "submitted": sum(bool(r.submitted_at) for r in rows),
        "completed": sum(
            bool(r.submitted_at and utc(r.submitted_at) >= utc(r.started_at)) for r in rows
        ),
        "human_review": sum(
            r.status == "review" or (r.handoff and r.status not in ("closed", "suppressed"))
            for r in rows
        ),
    }, health


async def _manual_welcome(db, row, draft, progress, now):
    """Only a claimed, consented and still outstanding initial SMS can be attested.

    This records an action already performed by staff. It can never send, act
    as a delivery receipt, or reconcile an uncertain automated attempt.
    """
    if (
        not row.owner_id or not row.handoff or not row.due_at or row.status != "paused"
        or not row.sms or row.whatsapp or row.callback_requested or row.reply_at
        or row.accepted_at or row.callback_at or row.delivered_at
        or progress.review or progress.submitted or utc(draft.expires_at) <= now
    ):
        return False
    welcome = await db.scalar(
        select(Event).where(Event.intake_id == row.intake_id, Event.dedupe == "welcome")
    )
    return bool(
        welcome and welcome.sms and not welcome.whatsapp
        and welcome.state in ("draft", "cancelled") and not welcome.attempts
        and not await db.scalar(select(Event.id).where(
            Event.intake_id == row.intake_id,
            (Event.dedupe == "staff-welcome") | (Event.kind == "uncertain")
            | ((Event.kind == "preferences") & (Event.at > welcome.at)),
        ).limit(1))
    )


async def item(db, row, draft, intake, now):
    progress = await program.project(db, draft, intake, inactive=row.inactive)
    suppressed = await state.blocked(db, row, draft, intake)
    closed = suppressed or progress.submitted or row.status == "closed"
    history = (
        await db.execute(
            select(Event.kind, Event.at)
            .where(Event.intake_id == intake.id, ~Event.kind.startswith("auto_"))
            .order_by(Event.at.desc(), Event.id.desc())
            .limit(20)
        )
    ).all()
    owner = await db.get(User, row.owner_id) if row.owner_id else None
    review = await social_review(db, row, row.locale)
    preferred = None if review else "whatsapp" if row.whatsapp else "sms" if row.sms else None
    status = (
        "suppressed"
        if suppressed
        else "closed"
        if closed
        else "review"
        if progress.review
        else row.status
    )
    awaiting = not closed and not progress.review and bool(row.due_at)
    # Unclaimed suggestions belong exclusively to the duty-scoped response
    # queue. A manual suggestion here still requires a staff claim.
    manual = row.suggestion if row.owner_id and not review else None
    return {
        "intake_id": intake.id,
        "can_record_sms": bool(
            awaiting and not review and await _manual_welcome(db, row, draft, progress, now)
        ),
        "profile_id": draft.profile_id,
        "owner_id": row.owner_id,
        "owner_name": owner.name if owner else None,
        "stage": progress.stage,
        "progress": progress.status,
        "missing": progress.missing,
        "completed": progress.completed,
        "locale": row.locale,
        "verified": bool(draft.sms_verified_at),
        "sms": row.sms and not suppressed,
        "whatsapp": row.whatsapp and not suppressed,
        "channel": None
        if closed
        else preferred or ("callback" if row.callback_requested else None),
        "cohort": "assisted"
        if preferred
        else "callback"
        if row.callback_requested or row.callback_at
        else "assisted",
        "last_action": row.last_action,
        "last_action_at": utc(row.last_action_at),
        "started_at": utc(row.started_at),
        "due_at": None if closed else utc(row.due_at),
        "accepted_at": utc(row.accepted_at),
        "delivered_at": utc(row.delivered_at),
        "reply_at": utc(row.reply_at),
        "callback_at": utc(row.callback_at),
        "handoff": row.handoff,
        "escalated": row.escalated,
        "callback_requested": row.callback_requested and not closed,
        "status": status,
        "draft": ""
        if closed or not preferred or progress.review or (not awaiting and not row.inactive) or utc(draft.expires_at) <= now
        else manual or program.draft_text(progress, row.locale, row.intent),
        "guidance": review if review and not closed else program.explain(progress, row.locale),
        "ai_assisted": bool(manual and row.ai_assisted and not closed),
        "priority": "closed" if closed else "urgent" if row.escalated else "waiting",
        "timeline": [{"event": kind, "at": utc(at)} for kind, at in history],
        "followup_log": await followup_log.timeline(db, intake.id),
        "version": row.version,
    }


async def inbox(db, intake_id, offset, now):
    query = state.files().where(Conversation.started_at.is_not(None))
    if intake_id:
        query = query.where(Conversation.intake_id == intake_id)
    summary, health = await metrics(db, query, now)
    rows = (
        await db.execute(
            query.order_by(
                Conversation.due_at.asc().nullslast(),
                Conversation.last_action_at.desc(),
                Conversation.intake_id,
            )
            .offset(offset)
            .limit(PAGE)
        )
    ).all()
    items = []
    for row, draft, intake in rows:
        try:
            items.append(await item(db, row, draft, intake, now))
        except ValueError:
            continue
    rules = await agent_settings.load_firm_communication_rules(db)
    return {
        "now": now,
        "coverage_open": state.coverage(rules, now),
        "transport": Channels().availability(),
        "ai_available": get_settings().concierge_bedrock,
        "items": items,
        "metrics": summary,
        "health": health,
        "total": summary["eligible"],
    }


async def action(db, intake_id, user, payload, now):
    linked = await state.file_for(db, intake_id, lock=True)
    if not linked:
        raise HTTPException(404, "Application unavailable.")
    row, draft, intake = linked
    try:
        progress = await program.project(db, draft, intake, inactive=row.inactive)
    except ValueError:
        raise HTTPException(404, "Application unavailable.") from None
    if (
        row.version != payload.version
        or progress.submitted
        or row.status == "closed"
        or await state.blocked(db, row, draft, intake)
    ):
        raise HTTPException(409, "The application or permissions changed. Refresh the queue.")
    if row.owner_id and row.owner_id != user.id:
        raise HTTPException(409, "Already assigned.")
    name = payload.action
    if name not in ("claim", "handoff", "escalate") and row.owner_id != user.id:
        raise HTTPException(409, "Claim this request first.")
    if name in ("suggest", "sms_recorded", "retry") and await social_review(db, row, row.locale):
        raise HTTPException(409, "Review the request on its original channel.")
    from app.services.concierge import response
    await response.legacy_action(db, row, user, name, now)
    if name == "escalate":
        await worker.escalate(db, row, now, user.id)
        return
    if name in ("claim", "handoff", "release"):
        if name == "release" and (
            row.callback_requested or row.status == "review" or progress.review
        ):
            raise HTTPException(409, "Staff attention is still required.")
        # Cancel unsent work. Explicit release never replays old drafts.
        if row.status != "dead_letter":
            await state.cancel(db, row)
        row.owner_id = user.id if name == "claim" else None
        row.handoff = name != "release"
        if row.status not in ("review", "dead_letter"):
            row.status = "paused" if row.handoff else "draft"
    elif name == "sms_recorded":
        if not await _manual_welcome(db, row, draft, progress, now):
            raise HTTPException(409, "No outstanding first message to record.")
        await worker.answered(db, row, now)
        # Deliberately separate from provider acceptance and carrier delivery.
        event = state.record(db, row, name, now, actor=user.id, dedupe="staff-welcome")
        event.channel = "sms"
        return
    elif name == "callback_done":
        if not row.callback_requested:
            raise HTTPException(409, "No requested callback.")
        row.callback_at = row.callback_at or now
        row.callback_requested = False
        await worker.answered(db, row, now)
        if not (row.sms or row.whatsapp):
            row.status = "closed"
    elif name == "suggest":
        if not (row.sms or row.whatsapp):
            raise HTTPException(409, "No messaging permission.")
        if await db.scalar(
            select(Event.id)
            .where(
                Event.intake_id == row.intake_id,
                Event.kind == name,
                Event.at > now - timedelta(seconds=30),
            )
            .limit(1)
        ):
            raise HTTPException(429, "Please wait before requesting another suggestion.")
        row.suggestion, row.ai_assisted = await program.suggest(
            progress, row.locale, row.intent, use_bedrock=get_settings().concierge_bedrock
        )
    elif name == "retry":
        failed = await db.scalar(
            select(Event)
            .where(
                Event.intake_id == row.intake_id,
                Event.state == "dead_letter",
                Event.receipt.is_(None),
            )
            .with_for_update()
        )
        if not failed or failed.channel in _SOCIAL or row.status != "dead_letter":
            raise HTTPException(409, "Only confirmed non-acceptance can be recovered.")
        # Recovery restores a supervised draft. Never auto-resend from a staff action.
        failed.state, row.status = "draft", "paused"
    state.record(db, row, name, now, actor=user.id)
