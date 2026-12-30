"""Role-scoped staff queue. Return program codes, never applicant identities or message content."""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import get_settings
from app.enums import Role
from app.models.concierge import Conversation, ResponseAlert, ResponseEvent
from app.models.concierge import ResponseLead as Lead
from app.models.user import User
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone
from app.services.concierge import (
    claude_budget,
    claude_worker,
    desk,
    followup_log,
    response,
    scoped_mcp,
    state,
)
from app.services.concierge.state import Draft, Intake, utc
from app.services.sms import is_opted_out


async def suppressed_contact(db, intake, row):
    if intake.client_contact_suppressed or (row and row.status == "suppressed"):
        return True
    phone = canonical_phone(intake.phone)
    if phone and await is_opted_out(db, phone):
        return True
    if row:
        draft = await db.scalar(select(Draft).where(Draft.intake_id == intake.id))
        return not draft or await state.blocked(db, row, draft, intake)
    return False


def _seconds(now, stamp):
    return max(0, int((now - utc(stamp)).total_seconds())) if stamp else 0


def _pending():
    return (
        Lead.connected_at.is_(None)
        & ((Lead.mode != "assistant") | Lead.assistant_accepted_at.is_(None))
        & ((Lead.mode != "callback") | Lead.callback_completed_at.is_(None))
    )


async def summary(db, now):
    waiting = response.visible().where(Lead.status == "open", _pending())
    q = waiting.subquery()
    count, unclaimed, missed, urgent, oldest = (
        await db.execute(
            select(
                func.count(),
                func.count().filter(q.c.owner_id.is_(None)),
                func.count().filter(q.c.due_at <= now),
                func.count().filter(q.c.started_at <= now - timedelta(seconds=60)),
                func.min(q.c.started_at),
            ).select_from(q)
        )
    ).one()
    return {
        "now": now,
        "coverage_open": await response.covered(db, now),
        "open": count,
        "unclaimed": unclaimed,
        "missed": missed,
        "urgent": urgent,
        "oldest_seconds": _seconds(now, oldest),
        "next_id": await db.scalar(
            waiting.with_only_columns(Lead.intake_id)
            .order_by(Lead.started_at, Lead.intake_id)
            .limit(1)
        ),
    }


def _cohort(rows):
    attempts = desk.distribution([(r.started, r.attempted) for r in rows])
    assistant = [(r.assistant_eligible, r.assistant_accepted) for r in rows if r.assistant_eligible]
    calls = [(r.callback_requested, r.callback_completed) for r in rows if r.callback_requested]
    return {
        **{
            name: sum(bool(getattr(r, name)) for r in rows)
            for name in (
                "assistant_eligible",
                "assistant_attempted",
                "assistant_accepted",
                "assistant_delivered",
                "callback_requested",
                "callback_completed",
            )
        },
        "assistant_within_120_pct": desk.distribution(assistant)["within_120_pct"],
        "callback_within_120_pct": desk.distribution(calls)["within_120_pct"],
        "eligible": len(rows),
        "attempted": sum(bool(r.attempted) for r in rows),
        "connected": sum(bool(r.connected) for r in rows),
        **attempts,
        "completed_after_contact": sum(
            bool(r.connected and r.submitted_at and utc(r.submitted_at) > utc(r.connected))
            for r in rows
        ),
    }


async def metrics(db, now):
    # First qualifying event and first actual human actions per file across all
    # reopens. Claims, deliveries and assistant acknowledgements are never contact.
    visible = response.visible().subquery()
    e = ResponseEvent
    rows = (
        await db.execute(
            select(
                visible.c.source,
                visible.c.submitted_at,
                func.min(e.at).label("started"),
                func.min(e.at)
                .filter(e.kind.in_(("attempt", "connected", "callback_done")))
                .label("attempted"),
                func.min(e.at).filter(e.kind == "connected").label("connected"),
                func.min(e.at)
                .filter(e.kind.in_(("connected", "callback_done", "assistant_accepted")))
                .label("responded"),
                func.min(e.at).filter(e.kind == "assistant_eligible").label("assistant_eligible"),
                func.min(e.at).filter(e.kind == "assistant_attempted").label("assistant_attempted"),
                func.min(e.at).filter(e.kind == "assistant_accepted").label("assistant_accepted"),
                func.min(e.at).filter(e.kind == "assistant_delivered").label("assistant_delivered"),
                func.min(e.at).filter(e.kind == "callback_requested").label("callback_requested"),
                func.min(e.at).filter(e.kind == "callback_done").label("callback_completed"),
            )
            .select_from(visible)
            .join(e, e.intake_id == visible.c.intake_id)
            .group_by(visible.c.intake_id, visible.c.source, visible.c.submitted_at)
        )
    ).all()
    stats = await summary(db, now)
    connected = desk.distribution([(r.started, r.connected) for r in rows])
    return {
        **_cohort(rows),
        "claude": await claude_budget.health(db, now) if claude_worker.enabled() else None,
        **{"connected_" + k: v for k, v in connected.items()},
        **{k: stats[k] for k in ("open", "unclaimed", "oldest_seconds")},
        "missed": sum(
            (
                utc(r.responded) > utc(r.started) + state.SLA
                if r.responded
                else now >= utc(r.started) + state.SLA
            )
            for r in rows
        ),
        "push_failures": await db.scalar(
            select(func.count())
            .select_from(ResponseAlert)
            .where(
                ResponseAlert.intake_id.in_(select(visible.c.intake_id)),
                ResponseAlert.state.in_(("unavailable", "uncertain", "failed")),
            )
        ),
        "sources": [
            {"source": s, **_cohort([r for r in rows if r.source == s])}
            for s in sorted({r.source for r in rows})
        ],
    }


async def item(db, lead, intake, user, now):
    owner = await db.get(User, lead.owner_id) if lead.owner_id else None
    row = await db.get(Conversation, lead.intake_id)
    blocked = await suppressed_contact(db, intake, row)
    locale = "es" if intake.preferred_language == "es" else "en"
    stage = "submitted" if lead.submitted_at else "review"
    missing, guidance, draft_text, resume, channel = (
        [],
        "Review the secure file and confirm contact permission.",
        "",
        None,
        None,
    )
    verified = lead.kind == "verified_start"
    draft = await db.scalar(select(Draft).where(Draft.intake_id == intake.id))
    if draft:
        try:
            progress = await program.project(db, draft, intake, inactive=bool(row and row.inactive))
        except ValueError:
            # Moved, mismatched or ambiguous identities can never expose a draft.
            verified, blocked = False, True
        else:
            locale = "es" if draft.locale == "es" else "en"
            verified = bool(draft.sms_verified_at or draft.email_verified_at)
            stage, missing = progress.stage, progress.missing
            if verified:
                guidance = program.explain(progress, locale)
            if (
                verified
                and not blocked
                and lead.status == "open"
                and not response.satisfied(lead)
                and not progress.submitted
                and not progress.review
                and utc(draft.expires_at) > now
            ):
                review = await desk.social_review(db, row, locale)
                if review:
                    guidance = review
                else:
                    resume = scoped_mcp.resume_url(locale)
                if row and row.status not in ("closed", "suppressed", "review", "dead_letter"):
                    if row.callback_requested:
                        channel = "callback"
                    elif not review and (row.whatsapp or row.sms):
                        channel = "whatsapp" if row.whatsapp else "sms"
                        draft_text = claude_worker.display_draft(row, progress, locale)
    history = await db.execute(
        select(ResponseEvent.kind, ResponseEvent.at)
        .where(ResponseEvent.intake_id == lead.intake_id)
        .order_by(ResponseEvent.at.desc(), ResponseEvent.id.desc())
        .limit(30)
    )
    return {
        **{
            key: getattr(lead, key)
            for key in (
                "intake_id",
                "version",
                "generation",
                "source",
                "kind",
                "status",
                "owner_id",
                "mode",
                "assistant_status",
                "phase",
                "last_event",
            )
        },
        **{
            key: utc(getattr(lead, key))
            for key in (
                "started_at",
                "due_at",
                "acknowledged_at",
                "attempted_at",
                "assistant_eligible_at",
                "assistant_attempted_at",
                "assistant_accepted_at",
                "assistant_delivered_at",
                "callback_requested_at",
                "callback_completed_at",
                "connected_at",
                "submitted_at",
                "last_event_at",
            )
        },
        "locale": locale,
        "stage": stage,
        "missing": missing,
        "guidance": guidance,
        "draft": draft_text,
        "resume_url": resume,
        "channel": channel,
        "verified": verified,
        "suppressed": blocked,
        "owner_name": owner.name if owner and not owner.deleted_at else None,
        "allowed_actions": response.actions(lead, user, suppressed=blocked),
        "timeline": [{"event": name, "at": utc(at)} for name, at in history],
        "followup_log": await followup_log.timeline(db, lead.intake_id) if row else [],
    }


async def inbox(db, user, intake_id, offset, view, now):
    query = response.visible()
    if intake_id:
        query = query.where(Lead.intake_id == intake_id)
        offset = 0
    elif view != "all":
        query = query.where(Lead.status == view)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    if intake_id and not total:
        from app.services.concierge.sources import eligible_origin

        intake = await db.scalar(response.active_files().where(Intake.id == intake_id))
        if not intake or not await eligible_origin(db, intake, "manual"):
            raise HTTPException(404, "File unavailable.")
    result = await db.execute(
        query.add_columns(Intake)
        .join(Intake, Intake.id == Lead.intake_id)
        .order_by(_pending().desc(), Lead.started_at, Lead.intake_id)
        .offset(offset)
        .limit(desk.PAGE)
    )
    return {
        "now": now,
        "total": total,
        "coverage_open": await response.covered(db, now),
        "push_enabled": get_settings().lead_response_push_enabled,
        "items": [await item(db, lead, intake, user, now) for lead, intake in result],
        "metrics": await metrics(db, now) if user.role == Role.SUPER_ADMIN else None,
    }
