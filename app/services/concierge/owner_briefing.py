"""Read-only owner aggregates. The calling endpoint must authorize the primary owner.

Three SELECTs return one activity row, at most one row per fixed acquisition label,
and one row per fixed routing stage. No event, file or user identifiers leave SQL.
"""

from datetime import UTC, datetime, timedelta
from typing import get_args
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.concierge import ResponseEvent as Event
from app.models.concierge import ResponseLead as Lead
from app.services.application_funnel import MIN_GROUP, Source
from app.services.concierge import response, response_desk, state

_ET = ZoneInfo("America/New_York")
_SOURCES = get_args(Source)
_ACTIVITY = {
    "inbound": ("inbound",),
    "human_attempted": ("attempt", "connected", "callback_done"),
    "human_connected": ("connected",),
    "callback_requested": ("callback_requested",),
    "callback_completed": ("callback_done",),
    "assistant_eligible": ("assistant_eligible",),
    "assistant_attempted": ("assistant_attempted",),
    "assistant_accepted": ("assistant_accepted",),
    "assistant_delivered": ("assistant_delivered",),
    "assistant_failed": ("assistant_failed",),
    "submitted": ("submission",),
}
_DEFINITIONS = {
    "coverage": "Only verified Lead Response Center events. Social attribution is not an inbox. Email, social DMs and ad clicks are not independently tracked by this report.",
    "within_120_by_action": "Counts of new files with each event inside the first 120 seconds, through period end. A file can have multiple actions. Never add them together.",
    "period": "Start inclusive, end exclusive. Seven days includes today and six prior local dates.",
    "activity": "Distinct visible files per event during the period, including older files. Human attempts include recorded connections and completed callbacks. Claims do not count.",
    "assistant": "Response center attempts record dispatch starting. Accepted requires a provider reference. Delivered requires a separate receipt. Failed includes blocked or uncertain dispatches. A missing receipt alone proves neither delivery nor failure.",
    "first_response": "New files by first response clock. First connection, completed callback or assistant acceptance in that initial clock before period end. The 120-second percentage excludes pending clocks. Percentiles cover responded files only.",
    "conversion": "Submission after entry and before period end divided by new files that were not already submitted at entry.",
    "queue_now": "Current open, unsatisfied response clocks across all dates. Stages group work other than pending callbacks. No count grants contact permission.",
    "privacy": "Sources show acquisition labels for new files. Small groups, complementary groups and percentiles with too few responses are withheld.",
}


def _window(period, now):
    midnight = now.astimezone(_ET).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if period == "today":
        return midnight.astimezone(UTC), now
    if period == "yesterday":
        return (midnight - timedelta(days=1)).astimezone(UTC), midnight.astimezone(UTC)
    if period == "last_7_days":
        return (midnight - timedelta(days=6)).astimezone(UTC), now
    if period == "last_24_hours":
        return now - timedelta(hours=24), now
    raise ValueError("Unsupported briefing period")


def _protected(counts):
    """Hide a second nonempty group when subtracting from the total could undo redaction."""
    visible = {key: count for key, count in counts.items() if count >= MIN_GROUP}
    hidden = len(counts) - len(visible)
    residual = sum(counts.values()) - sum(visible.values())
    if visible and (hidden == 1 or 0 < residual < MIN_GROUP):
        del visible[min(visible, key=lambda key: (visible[key], key))]
    return dict(sorted(visible.items())), bool(hidden)


async def _activity(db, start, end):
    visible = response.visible().with_only_columns(Lead.intake_id)
    query = select(
        *(
            func.count(Event.intake_id.distinct()).filter(Event.kind.in_(kinds)).label(key)
            for key, kinds in _ACTIVITY.items()
        )
    ).where(Event.at >= start, Event.at < end, Event.intake_id.in_(visible))
    return dict((await db.execute(query)).mappings().one())


def _elapsed(db, start, end):
    if db.get_bind().dialect.name == "sqlite":
        # SQLite's Julian day arithmetic rounds around the 120-second cutoff.
        # The local SQLAlchemy datetime representation has six fractional digits.
        def micros(stamp):
            seconds = func.strftime("%s", func.substr(stamp, 1, 19)).cast(BigInteger)
            return seconds * 1_000_000 + func.substr(stamp, 21, 6).cast(BigInteger)

        return (micros(end) - micros(start)) / 1_000_000.0
    return func.extract("epoch", end - start)


def _first_clocks(start, end):
    # Reopening a resolved file starts another generation. Never credit its
    # later receipt to the first clock, or count it again as new business.
    previous = aliased(Event)
    qualifying = tuple(sorted(response.REASONS))
    earlier = (
        select(previous.intake_id)
        .where(
            previous.intake_id == Event.intake_id,
            previous.generation == 1,
            previous.kind.in_(qualifying),
            previous.at < start,
        )
        .exists()
    )
    started = func.min(Event.at).filter(Event.kind.in_(qualifying))
    responded = func.min(Event.at).filter(
        Event.kind.in_(("connected", "callback_done", "assistant_accepted"))
    )
    source = case({key: key for key in _SOURCES}, value=Lead.source, else_="unknown")
    return (
        response.visible()
        .with_only_columns(
            source.label("source"),
            Lead.submitted_at,
            started.label("started"),
            responded.label("responded"),
            *(
                func.min(Event.at).filter(Event.kind.in_(_ACTIVITY[key])).label(key)
                for key in _TIMED
            ),
            maintain_column_froms=True,
        )
        .join(Event, Event.intake_id == Lead.intake_id)
        .where(Event.generation == 1, Event.at >= start, Event.at < end, ~earlier)
        .group_by(Lead.intake_id, Lead.source, Lead.submitted_at)
        .having(started.is_not(None))
        .subquery()
    )


def _pct(count, denominator):
    return round(count * 100 / denominator, 1) if denominator else None


_TIMED = (
    "human_attempted",
    "human_connected",
    "callback_completed",
    "assistant_attempted",
    "assistant_accepted",
    "assistant_delivered",
)


async def _cohort(db, start, end):
    clocks = _first_clocks(start, end)
    c = clocks.c
    delay = _elapsed(db, c.started, c.responded)
    # Global nearest ranks, before grouping the result by safe source in SQL.
    ranked = select(
        clocks,
        delay.label("delay"),
        func.row_number().over(order_by=delay.asc().nulls_last()).label("position"),
        func.count(c.responded).over().label("responses"),
    ).subquery()
    r = ranked.c
    goals = (
        select(
            r.source,
            func.count().label("new"),
            func.count(r.responded).label("responded"),
            func.count().filter(r.delay <= state.SLA.total_seconds()).label("within_120"),
            *(
                func.count()
                .filter(_elapsed(db, r.started, r[key]).between(0, state.SLA.total_seconds()))
                .label(key)
                for key in _TIMED
            ),
            func.count()
            .filter(r.responded.is_(None), r.started > end - state.SLA)
            .label("pending"),
            func.count().filter(r.submitted_at <= r.started).label("already_submitted"),
            func.count()
            .filter(r.submitted_at > r.started, r.submitted_at < end)
            .label("converted"),
            func.min(r.delay).filter(r.position * 2 >= r.responses).label("median"),
            func.min(r.delay).filter(r.position * 10 >= r.responses * 9).label("p90"),
        )
        .group_by(r.source)
        .limit(len(_SOURCES))
    )
    rows = (await db.execute(goals)).mappings().all()
    metrics = {
        key: sum(row[key] for row in rows)
        for key in ("new", "responded", "within_120", "pending", "already_submitted", "converted")
    }
    assessed = metrics["new"] - metrics["pending"]
    metrics["within_120_by_action"] = {key: sum(row[key] for row in rows) for key in _TIMED}
    metrics["missed"] = assessed - metrics["within_120"]
    metrics["within_120_pct"] = _pct(metrics["within_120"], assessed)
    metrics["submission_pct"] = _pct(
        metrics["converted"], metrics["new"] - metrics["already_submitted"]
    )
    for key, label in (("median", "p50_seconds"), ("p90", "p90_seconds")):
        metrics[label] = (
            round(float(min(row[key] for row in rows if row[key] is not None)), 1)
            if metrics["responded"] >= MIN_GROUP
            else None
        )
    sources, hidden = _protected({row["source"]: row["new"] for row in rows})
    return metrics, [{"source": key, "new": value} for key, value in sources.items()], hidden


async def _queue(db, now):
    # Same pending predicate and scope as the live response center. Routing
    # stages describe staff work, never a guess about private document gaps.
    stage = case(
        ((Lead.mode == "callback") & Lead.callback_requested_at.is_not(None), "callback"),
        (Lead.submitted_at.is_not(None), "submission_review"),
        (Lead.attempted_at.is_not(None), "follow_up"),
        (Lead.mode == "assistant", "assistant_pending"),
        (Lead.mode == "exception", "handoff"),
        else_="review",
    ).label("stage")
    query = (
        response.visible()
        .with_only_columns(
            stage,
            func.count().label("open"),
            func.count().filter(Lead.owner_id.is_(None)).label("unclaimed"),
            func.count().filter(Lead.due_at <= now).label("overdue"),
            func.min(Lead.started_at).label("oldest"),
            maintain_column_froms=True,
        )
        .where(Lead.status == "open", Lead.started_at <= now, response_desk._pending())
        .group_by(stage)
        .limit(6)
    )
    rows = (await db.execute(query)).mappings().all()
    metrics = {key: sum(row[key] for row in rows) for key in ("open", "unclaimed", "overdue")}
    oldest = min((state.utc(row["oldest"]) for row in rows), default=now)
    metrics["oldest_seconds"] = max(0, int((now - oldest).total_seconds()))
    counts = {row["stage"]: row["open"] for row in rows}
    metrics["pending_callbacks"] = counts.pop("callback", 0)
    metrics["stages"], hidden = _protected(counts)
    return metrics, hidden


async def owner_briefing(db: AsyncSession, period: str, *, now: datetime | None = None) -> dict:
    """Return only aggregate facts from visible Lead Response Center files."""
    now = now or datetime.now(UTC)
    if now.utcoffset() is None or type(period) is not str:
        raise ValueError("Invalid briefing request")
    now = now.astimezone(UTC)
    start, end = _window(period, now)
    with db.no_autoflush:
        activity = await _activity(db, start, end)
        first, sources, source_hidden = await _cohort(db, start, end)
        queue, stage_hidden = await _queue(db, now)
    return {
        "period": period,
        "timezone": _ET.key,
        "start": start.astimezone(_ET).isoformat(),
        "end": end.astimezone(_ET).isoformat(),
        "minimum_group": MIN_GROUP,
        "small_groups_hidden": source_hidden or stage_hidden,
        "activity": activity,
        "first_response": first,
        "queue_now": queue,
        "sources": sources,
        "definitions": dict(_DEFINITIONS),
    }
