"""The day a debt balance is from, when someone knows better than the day it was saved.

Every debt row stamps the day its balance was written
(``dos_debts.balance_as_of``), and each balance is carried forward from that
day (``debt_paydown``). The day a balance was saved is not always the day it
is from:

* a schedule the client uploaded says "as of October 31", and the desk turns
  its lines into rows three weeks later;
* the client read the figures off last month's statements;
* the day on file is simply wrong.

Two things here put the right day on a row.

**The desk sets it.** ``read`` lists the file's balances with the day each is
from, where that day came from, and a suggestion when an uploaded schedule
carries the same figure for the same lender. ``apply`` writes the days the
desk chose, one loan or all of them.

**An uploaded schedule sets it.** When a schedule is saved and a desk row's
balance is the very figure an uploaded schedule states for that lender,
``date_from_documents`` dates it from the document: the date printed on it
when that reads sensibly, otherwise the day it was uploaded, since a figure
cannot be newer than the paper it is on. A figure the desk changed is the
desk's own and keeps the day it was saved.

Where a day came from is kept beside it on the row (``evidence
["balance_dated"]``) together with the day it describes, so a note left over
from an older balance is never read as describing the new one.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProfile
from app.services import debt_types
from app.services.local_time import firm_today

#: Who or what said which day a balance is from.
SOURCE_DESK = "desk"
SOURCE_DOCUMENT = "document"
SOURCE_SAVED = "saved"
PROVENANCE_KEY = "balance_dated"

#: A date printed on a schedule is believed when it is no later than the upload
#: (a day's grace for time zones) and no more than this long before it.
PRINTED_MAX_AGE = timedelta(days=400)
#: A day typed by the desk further back than this is a slip of the keyboard.
OLDEST = timedelta(days=3660)

_MONTHS = {name.lower(): index for index, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): index for index, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9
_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASHED = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4}|\d{2})\b")
_WORDED = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
_WORDED_DAY_FIRST = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b")
_MONTH_YEAR = re.compile(r"\b([A-Za-z]{3,9})\.?,?\s+(\d{4})\b")


# ---------------------------------------------------------------------------
# Reading a date a person or a document wrote
# ---------------------------------------------------------------------------


def _day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_days(text: Any) -> list[date]:
    """Every calendar day written in a piece of text, in the order found.

    Reads what a schedule prints: ``2026-10-31``, ``10/31/2026``, ``10/31/26``,
    ``October 31, 2026``, ``31 Oct 2026`` and ``October 2026`` (the last day of
    that month, as a statement dated by its month means). Numbers with slashes
    are read month first, the way these documents are written.
    """
    if isinstance(text, datetime):
        return [text.date()]
    if isinstance(text, date):
        return [text]
    source = " ".join(str(text or "").split())
    if not source:
        return []
    found: list[tuple[int, date]] = []
    taken: list[tuple[int, int]] = []

    def keep(match: re.Match[str], day: date | None) -> None:
        if day is None or any(start < match.end() and match.start() < end for start, end in taken):
            return
        taken.append((match.start(), match.end()))
        found.append((match.start(), day))

    for match in _ISO.finditer(source):
        keep(match, _day(int(match[1]), int(match[2]), int(match[3])))
    for match in _SLASHED.finditer(source):
        year = int(match[3])
        keep(match, _day(year + 2000 if year < 100 else year, int(match[1]), int(match[2])))
    for match in _WORDED.finditer(source):
        month = _MONTHS.get(match[1].lower())
        keep(match, _day(int(match[3]), month, int(match[2])) if month else None)
    for match in _WORDED_DAY_FIRST.finditer(source):
        month = _MONTHS.get(match[2].lower())
        keep(match, _day(int(match[3]), month, int(match[1])) if month else None)
    for match in _MONTH_YEAR.finditer(source):
        month = _MONTHS.get(match[1].lower())
        year = int(match[2])
        keep(match, _day(year, month, calendar.monthrange(year, month)[1]) if month and 1990 <= year <= 2100 else None)
    return [day for _position, day in sorted(found, key=lambda item: item[0])]


def _local_day(value: Any) -> date | None:
    """The firm's calendar day for a moment or an ISO stamp."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            days = parse_days(value)
            return days[0] if days else None
    if isinstance(value, datetime):
        return firm_today(value if value.tzinfo else value.replace(tzinfo=UTC))
    return value if isinstance(value, date) else None


def document_day(source: dict[str, Any], *, today: date) -> tuple[date | None, str | None]:
    """The day an uploaded schedule's figures are from, and why: ``printed`` on
    it, or the day it was ``uploaded``.

    A printed date is believed only when it sits where a real one would: not
    after the upload and not more than about a year before it. A range ("Jan 1
    to Oct 31") gives its last day. Never later than today.
    """
    uploaded = _local_day(source.get("uploaded_at"))
    if uploaded is not None and uploaded > today:
        uploaded = today
    ceiling = (uploaded or today) + timedelta(days=1)
    floor = (uploaded or today) - PRINTED_MAX_AGE
    printed = [day for day in parse_days(source.get("schedule_date")) if floor <= day <= ceiling]
    if printed:
        return min(max(printed), today), "printed"
    return (uploaded, "uploaded") if uploaded is not None else (None, None)


# ---------------------------------------------------------------------------
# Where a row's day came from
# ---------------------------------------------------------------------------


def _same_money(a: Any, b: Any) -> bool:
    try:
        return a is not None and b is not None and abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return False


def provenance(row: Any) -> dict[str, Any]:
    """Where the row's day came from, as far as the row can say.

    The note is trusted only while it describes the day the row carries now;
    anything else means the balance was written again since, and the day is
    simply the day that happened.
    """
    evidence = getattr(row, "evidence", None)
    note = evidence.get(PROVENANCE_KEY) if isinstance(evidence, dict) else None
    day = getattr(row, "balance_as_of", None)
    if isinstance(note, dict) and day is not None and note.get("on") == day.isoformat():
        return {key: note.get(key) for key in ("source", "basis", "by_name", "at", "file_id", "file_name")}
    return {"source": SOURCE_SAVED if day is not None else None, "basis": None, "by_name": None, "at": None, "file_id": None, "file_name": None}


def mark(row: Any, day: date, *, source: str, **note: Any) -> None:
    """Put a day on a row and say where it came from.

    The row would otherwise stamp today when its balance is written in the
    same flush; ``_balance_day_given`` tells it the day was given on purpose,
    even when it happens to equal the day already there.
    """
    row.balance_as_of = day
    row._balance_day_given = True
    evidence = getattr(row, "evidence", None)
    row.evidence = {
        **(evidence if isinstance(evidence, dict) else {}),
        PROVENANCE_KEY: {"on": day.isoformat(), "source": source, "at": datetime.now(UTC).isoformat(), **note},
    }


def problem(row: Any, day: date, *, today: date) -> str | None:
    """Why this day cannot be the day the row's balance is from, in a sentence."""
    lender = str(getattr(row, "lender", "") or "This loan").strip()
    if getattr(row, "balance", None) is None:
        return f"{lender} has no balance to date."
    if day > today + timedelta(days=1):
        return f"{lender}: a balance cannot be from a day that has not come yet."
    if day < today - OLDEST:
        return f"{lender}: that date is more than ten years back. Check the year."
    started = _started(row, today)
    if started is not None and day < started:
        return f"{lender}: the balance cannot be from before the loan started ({started:%b} {started.day}, {started.year})."
    return None


def _started(row: Any, today: date) -> date | None:
    """The day the loan started, when the schedule gives one that can be right.

    A start date that has not come yet is a slip on the schedule. Holding a
    balance to it would make every day wrong for that row, so it is not used
    as a bound.
    """
    started = getattr(row, "originated_on", None)
    return started if started is not None and started <= today else None


# ---------------------------------------------------------------------------
# What the uploaded schedules say
# ---------------------------------------------------------------------------


def _matches(row: Any, line: dict[str, Any]) -> bool:
    """The line is this lender's and states the very balance the row carries."""
    from app.services import financial_statements as fs
    from app.services.payee_classification import match_names

    mine, theirs = str(getattr(row, "lender", "") or ""), str(line.get("lender") or "")
    same_lender = bool(fs._lender_key(mine)) and (fs._lender_key(mine) == fs._lender_key(theirs) or match_names(mine, theirs))
    return same_lender and _same_money(getattr(row, "balance", None), line.get("balance"))


def from_documents(rows: Iterable[Any], lines: list[dict[str, Any]], sources: list[dict[str, Any]], *, today: date) -> dict[str, dict[str, Any]]:
    """For each row whose balance an uploaded schedule states, the day that schedule is from.

    Keyed by row id. A row nothing matches, or whose loan started after the
    document's day, is left out.
    """
    by_file = {str(source.get("file_id")): source for source in sources}
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        line = next((line for line in lines if _matches(row, line)), None)
        if line is None:
            continue
        source = by_file.get(str(line.get("file_id")))
        if source is None:
            continue
        day, basis = document_day(source, today=today)
        started = _started(row, today)
        if day is None or (started is not None and day < started):
            continue
        found[str(row.id)] = {"day": day, "basis": basis, "file_id": source.get("file_id"), "file_name": source.get("file_name") or None}
    return found


async def _document_lines(db: AsyncSession, profile: ApplicationProfile) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from app.services import debt_schedule_review

    return debt_schedule_review.document_lines(await debt_schedule_review.schedule_documents(db, profile))


async def date_from_documents(db: AsyncSession, profile: ApplicationProfile, rows: list[Any], *, today: date | None = None) -> int:
    """Date freshly written desk balances from the uploaded schedule that states them.

    Called while a schedule is being saved, for the desk's rows whose balance
    was just written. Returns how many rows were dated.
    """
    if not rows:
        return 0
    today = today or firm_today()
    lines, sources = await _document_lines(db, profile)
    if not lines:
        return 0
    dated = 0
    for row_id, match in from_documents(rows, lines, sources, today=today).items():
        row = next(row for row in rows if str(row.id) == row_id)
        mark(row, match["day"], source=SOURCE_DOCUMENT, basis=match["basis"], file_id=match["file_id"], file_name=match["file_name"])
        dated += 1
    return dated


# ---------------------------------------------------------------------------
# The desk's own view and its corrections
# ---------------------------------------------------------------------------


async def _rows(db: AsyncSession, profile: ApplicationProfile) -> list[Any]:
    from app.dealer_os.models import DealerDebt

    found = (
        await db.execute(
            select(DealerDebt)
            .where(DealerDebt.profile_id == profile.id, DealerDebt.status == "active", DealerDebt.duplicate_of_id.is_(None))
            .order_by(DealerDebt.lender, DealerDebt.id)
        )
    ).scalars()
    return [row for row in found if row.balance is not None]


async def read(db: AsyncSession, profile: ApplicationProfile, *, today: date | None = None) -> dict[str, Any]:
    """The file's balances with the day each is from, for the desk to check."""
    today = today or firm_today()
    rows = await _rows(db, profile)
    lines, sources = await _document_lines(db, profile) if rows else ([], [])
    suggested = from_documents(rows, lines, sources, today=today)
    out = []
    for row in rows:
        source = provenance(row)
        hint = suggested.get(str(row.id))
        # Nothing to suggest where the desk already chose a day, or the row already carries the document's.
        if hint is not None and (source["source"] == SOURCE_DESK or hint["day"] == row.balance_as_of):
            hint = None
        out.append(
            {
                "id": row.id,
                "lender": row.lender,
                "debt_type_label": debt_types.debt_type_label(row.category) or None,
                "balance": float(row.balance),
                "balance_as_of": row.balance_as_of,
                "originated_on": row.originated_on,
                "source": source,
                "suggestion": {"day": hint["day"], "basis": hint["basis"], "file_name": hint["file_name"]} if hint else None,
            }
        )
    return {"today": today, "earliest": today - OLDEST, "rows": out}


async def apply(db: AsyncSession, profile: ApplicationProfile, user: Any, dates: list[tuple[Any, date]], *, today: date | None = None) -> list[Any]:
    """Write the days the desk chose. Does not commit. Returns the rows that changed.

    Every day is checked before any is written, so a slip on one loan does not
    leave the others half done.
    """
    today = today or firm_today()
    by_id = {str(row.id): row for row in await _rows(db, profile)}
    chosen: list[tuple[Any, date]] = []
    problems: list[str] = []
    for row_id, day in dates:
        row = by_id.get(str(row_id))
        if row is None:
            raise HTTPException(404, "That loan is not on this file's debt schedule.")
        issue = problem(row, day, today=today)
        if issue:
            problems.append(issue)
        chosen.append((row, day))
    if problems:
        raise HTTPException(422, " ".join(problems))
    name = getattr(user, "name", None) or getattr(user, "email", None) or None
    changed = []
    for row, day in chosen:
        if row.balance_as_of == day and provenance(row)["source"] == SOURCE_DESK:
            continue
        mark(row, day, source=SOURCE_DESK, by=str(getattr(user, "id", "") or "") or None, by_name=name)
        changed.append(row)
    if changed:
        await db.flush()
    return changed
