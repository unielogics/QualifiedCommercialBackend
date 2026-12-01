"""Which files' debts have paid down enough to be worth another look.

Balances fall every day and nobody re-types a debt schedule. A file that could
not be refinanced in September because three advances were at their fullest
may be a good file in December, and nothing told the desk. Once a week this
module carries every file's debts forward to today (``debt_paydown``), keeps
the result in one row per file (``debt_paydown_snapshots``) and lets the desk
list the files that stand out.

It is deliberately light. One query reads every debt row, the arithmetic runs
in memory, and one row per file is rewritten. No model is called, no document
is read, and nothing a review, a package or the debt schedule itself reads is
touched, so the run cannot make a file look changed to anything else.

Telling the desk
----------------
The day a file begins to stand out, the desk is told (``tell_desk``): one
desk-only line on the file's timeline, and one notice in the app for the super
admins and the underwriters seated on the file, which opens the file on its
Financials tab. No push and no email: the reading is taken in the small hours
and nothing in it is urgent. A file is announced once per stretch of standing
out and not again within ``ALERT_QUIET``, and a file the list would not show is
never announced. Beyond the readings these two rows are all the run writes;
neither is anything a review reads.

Which debts count
-----------------
The rows a person entered or confirmed: active, not a duplicate of another
row, and not an AI draft nobody has adopted. Closed and lost files are
included on purpose, because a file turned away for too much debt is exactly
the one worth finding again. Archived files and files flagged for removal are
left out of the list, not out of the run.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os.models import DealerDebt
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.debt_paydown_snapshot import DebtPaydownSnapshot
from app.models.file_event import VISIBILITY_DESK, FileEvent
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import debt_paydown, intake_lifecycle
from app.services.local_time import firm_today

log = logging.getLogger(__name__)

#: The statuses the desk's list shows unless it asks for more.
LISTED = (debt_paydown.READY, debt_paydown.SOON)
#: A run is due once the newest reading is this old. The scheduler knocks every
#: night; this is what makes the work weekly, and what lets a night that was
#: missed (a deploy, a restart) be made up the next one.
RUN_EVERY = timedelta(days=7)
LIST_LIMIT = 200
#: A file that began to stand out this recently is marked new on the list and
#: comes before the longer-standing ones: it is what the last notice was about.
NEW_FOR = timedelta(days=7)

#: The timeline line written the day a file's paydowns begin to stand out.
ALERT_KIND = "debt.paydowns_stand_out"
ALERT_TITLE = "Debts have paid down enough for another look"
#: The notice for one file follows the timeline's own naming (``file.<kind>``),
#: so the file's unread updates count it and marking the file read clears it.
ALERT_EVENT = f"file.{ALERT_KIND}"
#: The one notice the desk gets when a run finds many files at once.
ALERT_SUMMARY_EVENT = "debt_paydowns.stand_out"
ALERT_ACTOR = "Qualified Commercial"
#: A file is announced when it begins to stand out, and not again for this long
#: whatever its reading does in between (a schedule typed again and corrected,
#: a debt removed and put back).
ALERT_QUIET = timedelta(days=28)
#: Up to this many files in one run are announced one notice each. Beyond it
#: (the first reading on a new database, a change of rules) the desk gets one
#: notice naming them; the underwriters seated on a file still get their own.
ALERT_EACH_UP_TO = 3
#: Where the one notice for many files leads: the desk's list.
LIST_LINK = "/#debt-paydowns"

_ROW_FIELDS = (
    "id",
    "lender",
    "category",
    "balance",
    "balance_as_of",
    "original_amount",
    "originated_on",
    "rate",
    "factor_rate",
    "monthly_payment",
    "payment_amount",
    "payment_frequency",
    "maturity_on",
    "payment_status",
    "mca_modified",
    "count_in_dscr",
)


def row_dict(row: Any) -> dict[str, Any]:
    """A debt row as the arithmetic reads it."""
    return {field: getattr(row, field, None) for field in _ROW_FIELDS}


def _counts(row: Any) -> bool:
    """A row a person entered or confirmed, and the one copy of it."""
    return row.status == "active" and row.duplicate_of_id is None and row.origin != "ai_draft"


async def debts_by_profile(db: AsyncSession, profile_ids: list[UUID] | None = None) -> dict[UUID, list[dict[str, Any]]]:
    query = select(DealerDebt).where(DealerDebt.profile_id.is_not(None), DealerDebt.status == "active")
    if profile_ids is not None:
        query = query.where(DealerDebt.profile_id.in_(profile_ids))
    grouped: dict[UUID, list[dict[str, Any]]] = {}
    for row in (await db.execute(query.order_by(DealerDebt.lender, DealerDebt.id))).scalars():
        if _counts(row):
            grouped.setdefault(row.profile_id, []).append(row_dict(row))
    return grouped


def file_link(intake_id: Any) -> str:
    """The file, opened on its Financials tab (the coverage plan comes first there)."""
    return f"/files/{intake_id}?section=financials"


def _listable() -> tuple[Any, ...]:
    """A file the desk's list shows: its intake and its room are both live."""
    return (
        PublicUnderwritingIntake.archived_at.is_(None),
        PublicUnderwritingIntake.delete_requested_at.is_(None),
        Bucket.archived_at.is_(None),
    )


def _file_name(intake: Any) -> str:
    return (getattr(intake, "business_name", None) or getattr(intake, "full_name", None) or "A file").strip() or "A file"


def _actor_id(actor: Any) -> UUID | None:
    if actor is None or isinstance(actor, UUID):
        return actor
    found = getattr(actor, "id", None)
    return found if isinstance(found, UUID) else None


async def tell_desk(
    db: AsyncSession,
    newly: list[tuple[UUID, dict[str, Any]]],
    *,
    now: datetime | None = None,
    actor: Any = None,
) -> int:
    """Tell the desk about the files whose paydowns have just begun to stand out.

    ``newly`` is each file's profile id with the reading that made it stand
    out. ``actor`` is the person whose own action took the reading (Update now,
    a corrected balance day): they are looking at the result already, so they
    get no notice. The timeline line is the system's either way.

    Returns how many files were announced. Never raises: the readings are kept
    whatever happens to the notices.
    """
    if not newly:
        return 0
    try:
        async with db.begin_nested():
            return await _tell_desk(db, newly, now=now or datetime.now(UTC), actor_id=_actor_id(actor))
    except Exception:  # noqa: BLE001 - a notice must never undo a reading
        log.exception("debt_outlook: telling the desk failed; the readings are kept")
        return 0


async def _tell_desk(db: AsyncSession, newly: list[tuple[UUID, dict[str, Any]]], *, now: datetime, actor_id: UUID | None) -> int:
    from app.enums import Role
    from app.services import file_events, file_team
    from app.services.notifications import notify_users, users_with_roles

    readings = dict(newly)
    told_lately = set(
        (
            await db.execute(
                select(FileEvent.profile_id).where(
                    FileEvent.kind == ALERT_KIND,
                    FileEvent.profile_id.in_(list(readings)),
                    FileEvent.created_at >= now - ALERT_QUIET,
                )
            )
        ).scalars()
    )
    rows = (
        await db.execute(
            select(ApplicationProfile, PublicUnderwritingIntake)
            .join(PublicUnderwritingIntake, PublicUnderwritingIntake.id == ApplicationProfile.intake_id)
            .join(Bucket, Bucket.id == PublicUnderwritingIntake.bucket_id)
            .where(ApplicationProfile.id.in_(list(readings)), *_listable())
            .order_by(PublicUnderwritingIntake.business_name, PublicUnderwritingIntake.id)
        )
    ).all()
    fresh = [(profile, intake, readings[profile.id]) for profile, intake in rows if profile.id not in told_lately]
    if not fresh:
        return 0

    admins = {user.id for user in await users_with_roles(db, Role.SUPER_ADMIN)}
    desk_roles = {role.value for role in file_team.DESK_ROLES}
    together = len(fresh) > ALERT_EACH_UP_TO
    for profile, intake, reading in fresh:
        team = await file_team.team_for(db, profile)
        # The notice names lenders and figures, so a seat alone is not enough: the
        # person must still hold a desk role today.
        seated = {member.user_id for member in team.underwriters if member.role in desk_roles}
        event = await file_events.emit(
            db,
            kind=ALERT_KIND,
            visibility=VISIBILITY_DESK,
            title=ALERT_TITLE,
            body=reading["headline"],
            profile=profile,
            actor_label=ALERT_ACTOR,
            target_type="intake",
            target_id=intake.id,
            meta={
                "signals": [signal["key"] for signal in reading["signals"]],
                "tracked": reading["tracked"],
                "paid_since": reading["paid_since"],
            },
            # Everyone the timeline would ping is told below (or not at all), with
            # the file's name and a link to its Financials tab.
            already_notified=team.user_ids(agent=False) | admins,
        )
        people = (seated - admins) if together else (seated | admins)
        if not people:
            continue
        await notify_users(
            db,
            recipient_ids=people,
            event_type=ALERT_EVENT,
            category="file",
            title=f"{_file_name(intake)[:150]}: debts have paid down enough for another look",
            body=reading["headline"],
            target_type=file_events.TARGET_TYPE,
            target_id=str(profile.id),
            deep_link=file_link(intake.id),
            meta={
                "profile_id": str(profile.id),
                "intake_id": str(intake.id),
                "kind": ALERT_KIND,
                **({"event_id": str(event.id)} if event is not None else {}),
            },
            push=False,
            actor_user_id=actor_id,
        )
    if together and admins:
        named = [f"{_file_name(intake)}: {reading['headline']}" for _profile, intake, reading in fresh[:6]]
        if len(fresh) > 6:
            named.append(f"and {len(fresh) - 6} more on the list")
        await notify_users(
            db,
            recipient_ids=admins,
            event_type=ALERT_SUMMARY_EVENT,
            category="underwriting",
            title=f"{len(fresh)} files' debts have paid down enough for another look",
            body="\n".join(named),
            deep_link=LIST_LINK,
            meta={"files": len(fresh), "intake_ids": [str(intake.id) for _profile, intake, _reading in fresh]},
            push=False,
            actor_user_id=actor_id,
        )
    return len(fresh)


def _apply(snapshot: DebtPaydownSnapshot, reading: dict[str, Any], *, today: date, now: datetime) -> None:
    was_ready = snapshot.status == debt_paydown.READY and snapshot.ready_since is not None
    snapshot.status = reading["status"]
    snapshot.ready_since = (snapshot.ready_since if was_ready else today) if reading["status"] == debt_paydown.READY else None
    snapshot.computed_on = today
    snapshot.computed_at = now
    snapshot.rules_version = debt_paydown.RULES_VERSION
    snapshot.debts = reading["debts"]
    snapshot.tracked = reading["tracked"]
    snapshot.as_of_earliest = date.fromisoformat(reading["as_of_earliest"]) if reading["as_of_earliest"] else None
    snapshot.stated_total = reading["stated_total"]
    snapshot.estimated_total = reading["estimated_total"]
    snapshot.paid_since = reading["paid_since"]
    snapshot.monthly_stated = reading["monthly_stated"]
    snapshot.monthly_freed = reading["monthly_freed"]
    snapshot.headline = reading["headline"]
    snapshot.signals = reading["signals"]


async def sweep(db: AsyncSession, *, today: date | None = None, now: datetime | None = None, actor: Any = None) -> dict[str, int]:
    """Carry every file's debts forward and rewrite its reading.

    A file whose schedule no longer has a debt that counts loses its reading,
    so the list never shows a file for debts it no longer carries. The files
    that begin to stand out in this run are announced to the desk
    (``tell_desk``); ``actor`` is the person who asked for the run, if anyone.
    """
    today = today or firm_today()
    now = now or datetime.now(UTC)
    grouped = await debts_by_profile(db)
    existing = {row.profile_id: row for row in (await db.execute(select(DebtPaydownSnapshot))).scalars()}
    report = {"files": 0, "ready": 0, "soon": 0, "newly_ready": 0, "removed": 0, "announced": 0}
    newly: list[tuple[UUID, dict[str, Any]]] = []
    for profile_id, rows in grouped.items():
        reading = debt_paydown.outlook(rows, today=today)
        if not reading["debts"]:
            continue
        snapshot = existing.pop(profile_id, None)
        was_ready = snapshot is not None and snapshot.status == debt_paydown.READY
        if snapshot is None:
            snapshot = DebtPaydownSnapshot(profile_id=profile_id, status=reading["status"], computed_on=today)
            db.add(snapshot)
        _apply(snapshot, reading, today=today, now=now)
        report["files"] += 1
        if reading["status"] == debt_paydown.READY:
            report["ready"] += 1
            if not was_ready:
                report["newly_ready"] += 1
                newly.append((profile_id, reading))
        elif reading["status"] == debt_paydown.SOON:
            report["soon"] += 1
    for stale in existing.values():
        await db.delete(stale)
        report["removed"] += 1
    await db.flush()
    report["announced"] = await tell_desk(db, newly, now=now, actor=actor)
    return report


async def refresh_profile(
    db: AsyncSession, profile_id: UUID, *, today: date | None = None, now: datetime | None = None, actor: Any = None
) -> str | None:
    """Take one file's reading again, after something the weekly run would only
    see next week (the desk corrected the day a balance is from). Does not
    commit. Returns the file's status, or None when it has no debt that counts.

    A file that begins to stand out here is announced like one the weekly run
    finds; ``actor``, the person who made the change, gets no notice."""
    today = today or firm_today()
    now = now or datetime.now(UTC)
    rows = (await debts_by_profile(db, [profile_id])).get(profile_id) or []
    reading = debt_paydown.outlook(rows, today=today) if rows else None
    snapshot = await db.get(DebtPaydownSnapshot, profile_id)
    if reading is None or not reading["debts"]:
        if snapshot is not None:
            await db.delete(snapshot)
            await db.flush()
        return None
    was_ready = snapshot is not None and snapshot.status == debt_paydown.READY
    if snapshot is None:
        snapshot = DebtPaydownSnapshot(profile_id=profile_id, status=reading["status"], computed_on=today)
        db.add(snapshot)
    _apply(snapshot, reading, today=today, now=now)
    await db.flush()
    if reading["status"] == debt_paydown.READY and not was_ready:
        await tell_desk(db, [(profile_id, reading)], now=now, actor=actor)
    return reading["status"]


async def is_due(db: AsyncSession, *, now: datetime | None = None) -> bool:
    """Whether a week has gone by since the last run (or there has never been one)."""
    latest = (await db.execute(select(DebtPaydownSnapshot.computed_at).order_by(DebtPaydownSnapshot.computed_at.desc()).limit(1))).scalar()
    if latest is None:
        return True
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - latest >= RUN_EVERY


async def has_current_reading(db: AsyncSession) -> bool:
    """Whether readings exist and all of them were made under today's rules."""
    versions = set((await db.execute(select(DebtPaydownSnapshot.rules_version).distinct())).scalars())
    return bool(versions) and versions == {debt_paydown.RULES_VERSION}


async def run_scheduled_sweep(*, force: bool = False, first_only: bool = False) -> dict[str, int] | None:
    """The scheduler's nightly knock: does the work once a week, nothing otherwise.

    ``first_only`` is the knock made shortly after the process starts. It works
    only while there has never been a reading, or while the readings on file
    were made under older rules (a threshold or a wording changed with this
    release). Otherwise a restart in the working day does nothing.
    """
    from app.db import SessionLocal

    async with SessionLocal() as db:
        try:
            if first_only and await has_current_reading(db):
                await db.rollback()
                return None
            if not force and not first_only and not await is_due(db):
                await db.rollback()
                return None
            report = await sweep(db)
            await db.commit()
        except Exception:
            await db.rollback()
            log.exception("debt_outlook: the weekly run failed; rolled back")
            return None
    log.info("debt_outlook: %s", report)
    return report


def _money(value: Any) -> float | None:
    return None if value is None else float(value)


def is_new(status: str, ready_since: date | None, today: date) -> bool:
    """Whether a file began to stand out within the last ``NEW_FOR``."""
    return status == debt_paydown.READY and ready_since is not None and timedelta(0) <= today - ready_since < NEW_FOR


async def watch_list(
    db: AsyncSession, *, statuses: tuple[str, ...] = LISTED, limit: int = LIST_LIMIT, today: date | None = None
) -> dict[str, Any]:
    """The files whose paydowns stand out: the ones that began to this week
    first (``is_new``), then the longest-standing.

    Read from the weekly readings, so opening the list costs one query. A file
    with no live intake (archived, or flagged for removal) is left out.
    """
    today = today or firm_today()
    rows = (
        await db.execute(
            select(DebtPaydownSnapshot, ApplicationProfile, PublicUnderwritingIntake, Bucket)
            .join(ApplicationProfile, ApplicationProfile.id == DebtPaydownSnapshot.profile_id)
            .join(PublicUnderwritingIntake, PublicUnderwritingIntake.id == ApplicationProfile.intake_id)
            .join(Bucket, Bucket.id == PublicUnderwritingIntake.bucket_id)
            .where(DebtPaydownSnapshot.status.in_(statuses), *_listable())
            .order_by(DebtPaydownSnapshot.status, DebtPaydownSnapshot.ready_since, DebtPaydownSnapshot.paid_since.desc())
            .limit(limit)
        )
    ).all()
    files: list[dict[str, Any]] = []
    computed_at: datetime | None = None
    for snapshot, profile, intake, bucket in rows:
        state, reason = intake_lifecycle.intake_workspace_state(
            bucket_archived_at=bucket.archived_at,
            intake_status=intake.status,
            outcome_status=intake.outcome_status,
            foreclosure_status=intake.foreclosure_rescue_status,
            underwriting_status=profile.underwriting_status,
        )
        if computed_at is None or (snapshot.computed_at and snapshot.computed_at > computed_at):
            computed_at = snapshot.computed_at
        files.append(
            {
                "profile_id": profile.id,
                "intake_id": intake.id,
                "business_name": intake.business_name,
                "full_name": intake.full_name,
                "variant": intake.variant,
                "workspace_state": state,
                "workspace_state_reason": reason,
                "status": snapshot.status,
                "ready_since": snapshot.ready_since,
                "is_new": is_new(snapshot.status, snapshot.ready_since, today),
                "computed_on": snapshot.computed_on,
                "debts": snapshot.debts,
                "tracked": snapshot.tracked,
                "as_of_earliest": snapshot.as_of_earliest,
                "stated_total": _money(snapshot.stated_total),
                "estimated_total": _money(snapshot.estimated_total),
                "paid_since": _money(snapshot.paid_since),
                "monthly_stated": _money(snapshot.monthly_stated),
                "monthly_freed": _money(snapshot.monthly_freed),
                # Worded from the stored signals when the list is read, so a change of
                # wording reaches the desk at once and not at the next weekly run.
                "headline": debt_paydown.headline(
                    snapshot.status,
                    list(snapshot.signals or []),
                    tracked=snapshot.tracked,
                    paid_since=float(snapshot.paid_since or 0),
                    earliest=snapshot.as_of_earliest,
                ),
                "signals": list(snapshot.signals or []),
            }
        )
    order = {status: index for index, status in enumerate((debt_paydown.READY, debt_paydown.SOON, debt_paydown.WATCH, debt_paydown.UNKNOWN))}
    files.sort(
        key=lambda item: (order.get(item["status"], 9), not item["is_new"], item["ready_since"] or date.max, -(item["paid_since"] or 0))
    )
    return {
        "computed_at": computed_at,
        "ready": sum(1 for item in files if item["status"] == debt_paydown.READY),
        "new": sum(1 for item in files if item["is_new"]),
        "soon": sum(1 for item in files if item["status"] == debt_paydown.SOON),
        "thresholds": {
            "advance_paid_pct": debt_paydown.ADVANCE_READY_PAID_PCT,
            "balance_down_pct": debt_paydown.BALANCE_DOWN_READY_PCT,
            "payoff_soon_days": debt_paydown.PAYOFF_SOON_DAYS,
        },
        "files": files,
    }
