"""Keep a file's AI review current without anyone pressing Re-run.

A review reads a file at one moment: its documents, what the AI read in each
of them, and the answers the file holds. When any of those change, the review
is out of date. A document change even hides it (``document_versions
.mark_received`` clears it from the file), which left Live intelligence blank
until someone noticed and pressed Re-run. This module notices instead.

How it decides
--------------
Every review records a fingerprint of what it read (``review_inputs`` on the
review's context snapshot). The review worker stamps it, so a review a person
started counts as well. Once a minute ``sweep`` looks at the open files that
saw any activity lately and compares that fingerprint with what a review would
read now. A difference, or a file with documents and no current review, is a
reason to run one.

What keeps it calm and cheap
----------------------------
* It waits for the file to go quiet (``quiet_minutes``) and for new documents
  to finish being read, so ten uploads make one review and not ten.
* One file is reviewed by itself at most once every ``min_interval_minutes``
  and ``daily_limit`` times a day; all files together at most
  ``daily_total_limit`` times a day.
* The same file state is tried at most ``MAX_ATTEMPTS_PER_STATE`` times, so a
  review that keeps failing, or keeps finishing out of date, stops and waits
  for a person.
* It never runs where a person must decide: a closed or archived file, a file
  with no documents, or an MCA refinance held for manual desk review (the
  client was told no automatic underwriting runs there).

Nothing here calls the model. A review is queued as a row, and the one-minute
drain that already runs queued reviews (``bucket_ai.drain_bucket_ai_reviews``)
picks it up.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, with_loader_criteria

from app.models.bucket import (
    Bucket,
    BucketActivityLog,
    BucketAIReview,
    BucketFile,
    BucketFileAnalysis,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake

log = logging.getLogger(__name__)

SETTINGS_KEY = "auto_review"
#: On a review's context snapshot: the fingerprint of what the review read.
INPUTS_KEY = "review_inputs"
#: On a review's context snapshot: present when this module queued the review.
MARK_KEY = "auto_review"
#: The activity-log line written for every review this module queues. The
#: limits are counted from these lines, so they hold across restarts.
QUEUED_ACTION = "ai_review_auto_queued"
ACTOR_NAME = "Qualified Commercial"

DEFAULT_QUIET_MINUTES = 2
DEFAULT_MIN_INTERVAL_MINUTES = 10
DEFAULT_DAILY_LIMIT = 12
DEFAULT_DAILY_TOTAL_LIMIT = 100

#: Only files that saw some activity this recently are looked at. A file
#: nobody has touched since before this existed is left as it is.
RECENT = timedelta(hours=72)
#: Documents still being read hold a review back, but not for ever: after this
#: long the review goes ahead and reads what is left itself.
MAX_READING_WAIT = timedelta(minutes=20)
MAX_ATTEMPTS_PER_STATE = 2
EVALUATIONS_PER_SWEEP = 12
QUEUED_PER_SWEEP = 3
SWEEP_SECONDS = 60

OFF = "off"
CLOSED = "closed"
#: Held for the desk: a person reviews this file, so no review runs by itself.
BLOCKED = "blocked"
#: An answer the review cannot start without is still missing. It starts by
#: itself once the answer is on the file.
NEEDS_ANSWERS = "needs_answers"
EMPTY = "empty"
CURRENT = "current"
RUNNING = "running"
READING = "reading"
WAITING = "waiting"
DUE = "due"
PAUSED = "paused"

#: States that only a change to the file can move. A file in one of these is
#: not looked at again until its activity stamp changes.
#: A file that could not be looked at. Not a state anyone is shown: only a
#: mark, so the same failure is logged once and not every minute.
_UNREADABLE = "unreadable"
_SETTLED = frozenset({OFF, CLOSED, BLOCKED, NEEDS_ANSWERS, EMPTY, CURRENT, PAUSED, _UNREADABLE})

REASON_FIRST = "the file has documents and has not been reviewed yet"
REASON_DOCUMENTS = "documents were added, replaced or removed"
REASON_READINGS = "a document was read again"
REASON_ANSWERS = "the file's answers changed"
REASON_REQUEST = "the funding request changed"
REASON_FINANCIALS = "financial figures were updated"
REASON_RETRY = "the last review did not finish"

_STALE_FLAGS = (
    ("document_versions_stale", REASON_DOCUMENTS),
    ("funding_request_stale", REASON_REQUEST),
    ("financial_versions_stale", REASON_FINANCIALS),
)

#: The answers a review reads. Derived values a review writes back (program
#: fit, the result snapshot, the file's status) are deliberately left out: a
#: review must never look like a change to its own inputs.
ANSWER_COLUMNS = (
    "variant",
    "business_name",
    "loan_purpose",
    "requested_loan_amount",
    "estimated_credit_score",
    "asset_rows",
)
ANSWER_STATE_KEYS = (
    "business_profile",
    "capital_readiness_diagnostic",
    "chat_facts",
    "current_funding_request",
    "dealer_details",
    "desk_facts",
    "entity_structure",
    "equipment_financing_details",
    "foreclosure_rescue",
    "funding_goal",
    "funding_intent",
    "funding_review_basics",
    "funding_review_details",
    "main_street_details",
    "mca_details",
    "mca_funding_declaration",
    "mca_qualification",
    "mca_terms_summary",
    "merchant_processing_offer",
    "requested_funding_program",
    "years_in_business",
)
_CREDIT_KEYS = ("fico", "fico_source", "status")
_FINISHED_READINGS = ("completed", "failed", "skipped")


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ── settings ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Config:
    enabled: bool = True
    quiet: timedelta = timedelta(minutes=DEFAULT_QUIET_MINUTES)
    min_interval: timedelta = timedelta(minutes=DEFAULT_MIN_INTERVAL_MINUTES)
    daily_limit: int = DEFAULT_DAILY_LIMIT
    daily_total_limit: int = DEFAULT_DAILY_TOTAL_LIMIT
    #: What the panel says while ``enabled`` is False.
    off_reason: str = "Automatic review is switched off in Settings."


#: The AI spend switches a review needs: the master switch, automations, and
#: document scanning. Missing means on, as in ``AISpendSettings``.
_AI_SWITCHES = ("master_enabled", "automations_enabled", "document_scanning_enabled")


def _whole(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return default
    return value


def config_from(section: Any) -> Config:
    """The settings section as limits, with every bad value read as its default."""
    section = _mapping(section)
    enabled = section.get("enabled")
    return Config(
        enabled=enabled if isinstance(enabled, bool) else True,
        quiet=timedelta(minutes=_whole(section.get("quiet_minutes"), DEFAULT_QUIET_MINUTES, 1, 60)),
        min_interval=timedelta(
            minutes=_whole(section.get("min_interval_minutes"), DEFAULT_MIN_INTERVAL_MINUTES, 1, 1440)
        ),
        daily_limit=_whole(section.get("daily_limit"), DEFAULT_DAILY_LIMIT, 1, 96),
        daily_total_limit=_whole(section.get("daily_total_limit"), DEFAULT_DAILY_TOTAL_LIMIT, 1, 5000),
    )


async def load_config(db: AsyncSession) -> Config:
    from app.models.app_settings import AppSettings

    row = (await db.execute(select(AppSettings).limit(1))).scalar_one_or_none()
    data = _mapping(getattr(row, "data", None) if row is not None else None)
    config = config_from(data.get(SETTINGS_KEY))
    # A review is an AI document scan (``ai/usage.assert_ai_allowed``). While
    # the desk has AI paused, queueing one would only produce a failed review.
    spend = _mapping(data.get("ai_spend"))
    if any(spend.get(key) is False for key in _AI_SWITCHES):
        return replace(
            config,
            enabled=False,
            off_reason="AI is paused in Settings (AI spend), so no review runs by itself until it is switched back on.",
        )
    return config


# ── the fingerprint of what a review reads ──────────────────────────────────


def answers_digest(intake: Any) -> str:
    """The file's own answers, as one value that changes when any of them does."""
    state = _mapping(getattr(intake, "intake_state", None))
    credit = _mapping(state.get("credit_pull"))
    return _digest(
        {
            "columns": {key: getattr(intake, key, None) for key in ANSWER_COLUMNS},
            "state": {
                key: state[key] for key in ANSWER_STATE_KEYS if state.get(key) not in (None, "", [], {})
            },
            "credit": {key: credit[key] for key in _CREDIT_KEYS if credit.get(key) is not None},
        }
    )


def documents_digest(files: list[Any]) -> str:
    """Which documents a review reads and which checklist item each sits on.

    A document's bytes never change under one id (a replacement is a new
    document), so the ids are enough; what was read from them is ``readings``.
    """
    return _digest(sorted((str(file.id), str(file.requested_document_id or "")) for file in files))


async def readings_digest(db: AsyncSession, files: list[Any]) -> str:
    """What the AI last read in each document: a new reading changes this."""
    ids = [file.id for file in files]
    if not ids:
        return _digest([])
    rows = (
        await db.execute(
            select(
                BucketFileAnalysis.bucket_file_id,
                BucketFileAnalysis.content_hash,
                BucketFileAnalysis.analysis_version,
                BucketFileAnalysis.status,
                BucketFileAnalysis.classification,
                BucketFileAnalysis.analyzed_at,
                BucketFileAnalysis.created_at,
            ).where(
                BucketFileAnalysis.bucket_file_id.in_(ids),
                BucketFileAnalysis.status.in_(_FINISHED_READINGS),
            )
        )
    ).all()
    latest: dict[str, tuple[datetime, tuple[Any, ...]]] = {}
    floor = datetime.min.replace(tzinfo=UTC)
    for row in rows:
        when = _as_utc(row.analyzed_at) or _as_utc(row.created_at) or floor
        key = str(row.bucket_file_id)
        reading = (row.content_hash, row.analysis_version, row.status, row.classification)
        if key not in latest or when >= latest[key][0]:
            latest[key] = (when, reading)
    return _digest(sorted((key, *value[1]) for key, value in latest.items()))


async def fingerprint(db: AsyncSession, intake: Any, files: list[Any]) -> dict[str, str]:
    """What a review of this file would read right now."""
    stamp = {"documents": documents_digest(files), "readings": await readings_digest(db, files)}
    if intake is not None:
        stamp["answers"] = answers_digest(intake)
    return stamp


def state_digest(stamp: dict[str, str]) -> str:
    """One short value for a whole fingerprint, used to count attempts on it."""
    return _digest(stamp)[:16]


# ── what the review worker records (bucket_ai.run_bucket_ai_review) ─────────


def started_inputs(context_snapshot: Any, intake: Any) -> dict[str, str]:
    """The answers part of the fingerprint, for a review that is starting.

    A review queued through the intake's own queue step fixed its answers
    then, and that record is kept. Any other review reads the file as it is
    at this moment.
    """
    inputs = dict(_mapping(_mapping(context_snapshot).get(INPUTS_KEY)))
    try:
        if intake is not None and not inputs.get("answers"):
            inputs["answers"] = answers_digest(intake)
    except Exception:  # noqa: BLE001 - bookkeeping must never cost a review
        log.exception("auto_review: could not fingerprint the answers of intake=%s", getattr(intake, "id", None))
    return inputs


async def finished_context(
    db: AsyncSession, context_snapshot: Any, inputs: dict[str, str], files: list[Any]
) -> dict[str, Any]:
    """The review's context with the whole fingerprint of what it read.

    Taken when the review finishes, after every document has been read: the
    readings this review itself produced are part of what it read, and taking
    them earlier would make its own work look like a later change.
    """
    context = dict(_mapping(context_snapshot))
    try:
        context[INPUTS_KEY] = {
            **inputs,
            "documents": documents_digest(files),
            "readings": await readings_digest(db, files),
        }
    except Exception:  # noqa: BLE001 - a review without a fingerprint is still a review
        log.exception("auto_review: could not fingerprint a finished review")
        context.pop(INPUTS_KEY, None)
    return context


def is_automatic(context_snapshot: Any) -> bool:
    return isinstance(_mapping(context_snapshot).get(MARK_KEY), dict)


def completion_title(context_snapshot: Any, previous_result: Any, probability: str) -> str | None:
    """The timeline line for a finished review, or None to stay off the timeline.

    A review someone started is always announced. One that started by itself
    is announced only when its verdict moved: a review that confirms what the
    file already said would be a notice about nothing, several times a day.
    """
    probability = (probability or "").strip()
    plain = f"Review completed: {probability}" if probability else "Review completed"
    if not is_automatic(context_snapshot):
        return plain
    before = str(_mapping(previous_result).get("probability_status") or "").strip()
    if not before:
        return plain
    if before == probability:
        return None
    return f"Review updated by itself: {probability}" if probability else "Review updated by itself"


async def source_files(db: AsyncSession, intake: Any) -> list[Any]:
    """The documents a review of this file reads: the same selection, in the
    same order of steps, as ``bucket_ai.run_bucket_ai_review``."""
    from app.services import provenance
    from app.services.financial_workspace import filter_current_files
    from app.services.operator_file_links import selected_files_for_intake

    files = [
        file for file in intake.bucket.files if file.status == "uploaded" and file.deleted_at is None
    ]
    linked = await selected_files_for_intake(db, intake.id)
    files = list({file.id: file for file in [*files, *linked]}.values())
    files = [file for file in files if not (
        provenance.is_internal_package_output(file) or provenance.is_manual_partner_supplement(file)
    )]
    return await filter_current_files(db, files, include_pending_document_versions=True)


# ── one file's standing ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Activity:
    """When each part of a file last changed, read in one query."""

    intake_at: datetime | None = None
    files_at: datetime | None = None
    readings_at: datetime | None = None
    reviews_at: datetime | None = None

    @property
    def latest(self) -> datetime | None:
        known = [value for value in (self.intake_at, self.files_at, self.readings_at, self.reviews_at) if value]
        return max(known) if known else None

    @property
    def stamp(self) -> tuple[Any, ...]:
        return (self.intake_at, self.files_at, self.readings_at, self.reviews_at)


@dataclass
class Check:
    """Where one file's review stands, and what happens next."""

    state: str
    message: str
    reasons: list[str] = field(default_factory=list)
    #: When the next automatic review may start (waiting), else None.
    starts_at: datetime | None = None
    #: The review being run right now (running), else None.
    review_id: UUID | None = None
    progress: dict[str, Any] | None = None
    #: When the review the file shows was finished, if it shows one.
    reviewed_at: datetime | None = None
    #: The fingerprint behind this verdict; kept for the queue step.
    stamp: dict[str, str] | None = None

    def read(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "message": self.message,
            "reasons": list(self.reasons),
            "starts_at": self.starts_at,
            "review_id": self.review_id,
            "progress": self.progress,
            "reviewed_at": self.reviewed_at,
        }


def _listed(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _sentence(reasons: list[str]) -> str:
    if not reasons:
        return "The file changed"
    listed = _listed(reasons)
    return listed[0].upper() + listed[1:]


def _held_for_the_desk(policy: dict[str, Any]) -> Check:
    """Why the MCA refinance rules keep this file out of the automatic review,
    in the desk's words (``mca_refinance_policy.evaluate`` gives the codes)."""
    codes = set(policy.get("reason_codes") or [])
    if policy.get("review_mode") != "manual_review":
        missing = [
            words
            for code, words in (
                ("active_mca_count_required", "the number of active MCAs"),
                ("requested_amount_required", "the requested amount"),
            )
            if code in codes
        ] or ["the MCA details"]
        return Check(
            NEEDS_ANSWERS,
            f"Confirm {_listed(missing)} on this file. The review starts by itself once that is done.",
            reasons=[f"{item} is not confirmed yet" for item in missing],
        )
    limits = (
        ("more_than_two_active_mcas", f"it has more than {policy.get('max_active_mcas', 2)} active MCAs"),
        ("amount_above_program_maximum", f"the amount is above the program's ${int(policy.get('max_amount', 350000)):,} maximum"),
        ("term_above_program_maximum", f"the term is longer than the program's {int(policy.get('max_term_months', 120)) // 12} years"),
        ("manual_review_requested", "it was sent to the desk for a manual review"),
    )
    why = [words for code, words in limits if code in codes] or ["it is outside the standard MCA refinance program"]
    return Check(
        BLOCKED,
        f"Automatic review is off for this file because {_listed(why)}. "
        "Under the MCA refinance rules the desk reviews it by hand.",
        reasons=why,
    )


def _activity_columns():
    intake = PublicUnderwritingIntake
    files_at = (
        select(func.max(BucketFile.updated_at)).where(BucketFile.bucket_id == intake.bucket_id).scalar_subquery()
    )
    readings_at = (
        select(func.max(BucketFileAnalysis.updated_at))
        .where(BucketFileAnalysis.bucket_id == intake.bucket_id)
        .scalar_subquery()
    )
    reviews_at = (
        select(func.max(BucketAIReview.updated_at))
        .where(BucketAIReview.bucket_id == intake.bucket_id)
        .scalar_subquery()
    )
    return intake.updated_at, files_at, readings_at, reviews_at


def _activity_of(row: Any) -> Activity:
    return Activity(*(_as_utc(value) for value in row))


async def activity(db: AsyncSession, intake_id: UUID) -> Activity:
    row = (
        await db.execute(select(*_activity_columns()).where(PublicUnderwritingIntake.id == intake_id))
    ).first()
    return _activity_of(row) if row is not None else Activity()


async def load(db: AsyncSession, intake_id: UUID) -> Any | None:
    """The file with only what ``check`` reads: its own row, its room and the
    room's documents. The page asks every few seconds while a review is on its
    way, so this leaves out the notes, requests and last result that the full
    file loader brings."""
    return (
        await db.execute(
            select(PublicUnderwritingIntake)
            .where(PublicUnderwritingIntake.id == intake_id)
            .execution_options(populate_existing=True)
            .options(
                selectinload(PublicUnderwritingIntake.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one_or_none()


def reviewed_variants() -> frozenset[str]:
    """The kinds of file whose review has its own context: dealer, real estate,
    Main Street and MCA refinance. Anything else (a foreclosure rescue) would be
    reviewed as if it were a dealer file, so it is left to the desk."""
    from app.routers import dealer_ai_intake as core

    return frozenset({core.DEALER_VARIANT, core.FUNDING_VARIANT, core.MAIN_STREET_VARIANT, core.MCA_VARIANT})


async def _reviews(db: AsyncSession, bucket_id: UUID) -> list[Any]:
    """The room's last few reviews, newest first, without their (large) results."""
    return list(
        (
            await db.execute(
                select(
                    BucketAIReview.id,
                    BucketAIReview.status,
                    BucketAIReview.context_snapshot,
                    BucketAIReview.progress,
                    BucketAIReview.created_at,
                    BucketAIReview.completed_at,
                )
                .where(BucketAIReview.bucket_id == bucket_id)
                .order_by(BucketAIReview.created_at.desc())
                .limit(4)
            )
        ).all()
    )


def _is_stale(review: Any) -> bool:
    context = _mapping(review.context_snapshot)
    return any(context.get(flag) is True for flag, _ in _STALE_FLAGS)


async def _closed(db: AsyncSession, intake: Any) -> bool:
    from app.routers.dealer_ai_intake import _closed_intake_lifecycle_clause

    return bool(
        (
            await db.execute(
                select(
                    exists().where(
                        PublicUnderwritingIntake.id == intake.id, _closed_intake_lifecycle_clause()
                    )
                )
            )
        ).scalar()
    )


async def _still_reading(db: AsyncSession, files: list[Any]) -> bool:
    ids = [file.id for file in files]
    if not ids:
        return False
    waiting = or_(
        BucketFileAnalysis.status == "running",
        and_(BucketFileAnalysis.status == "pending", BucketFileAnalysis.content_hash.like("pending%")),
    )
    return bool(
        (
            await db.execute(
                select(func.count())
                .select_from(BucketFileAnalysis)
                .where(BucketFileAnalysis.bucket_file_id.in_(ids), waiting)
            )
        ).scalar()
    )


async def _queued_lines(db: AsyncSession, bucket_id: UUID, since: datetime) -> list[tuple[datetime, str]]:
    rows = (
        await db.execute(
            select(BucketActivityLog.created_at, BucketActivityLog.detail)
            .where(
                BucketActivityLog.bucket_id == bucket_id,
                BucketActivityLog.action == QUEUED_ACTION,
                BucketActivityLog.created_at >= since,
            )
            .order_by(BucketActivityLog.created_at.desc())
        )
    ).all()
    return [(_as_utc(row.created_at) or since, str(row.detail or "")) for row in rows]


def _why(reviews: list[Any], live: dict[str, str]) -> tuple[list[str], Any]:
    """The reasons a new review is owed, and the review the file can show now."""
    finished = [review for review in reviews if review.status == "completed"]
    if not finished:
        failed = any(review.status == "failed" for review in reviews)
        return ([REASON_RETRY] if failed else [REASON_FIRST]), None
    newest = finished[0]
    recorded = _mapping(_mapping(newest.context_snapshot).get(INPUTS_KEY))
    reasons = [reason for flag, reason in _STALE_FLAGS if _mapping(newest.context_snapshot).get(flag) is True]
    for part, reason in (("documents", REASON_DOCUMENTS), ("readings", REASON_READINGS), ("answers", REASON_ANSWERS)):
        # A review from before fingerprints were recorded has nothing to
        # compare, and is trusted until something flags it.
        if recorded.get(part) and live.get(part) and recorded[part] != live[part] and reason not in reasons:
            reasons.append(reason)
    return reasons, (None if _is_stale(newest) else newest)


async def check(
    db: AsyncSession,
    intake: Any,
    *,
    now: datetime | None = None,
    config: Config | None = None,
    seen: Activity | None = None,
) -> Check:
    """Where this file's review stands. Reads only; never queues anything.

    ``intake`` comes from ``load`` (or any loader that brings its room and the
    room's documents).
    """
    from app.services import mca_refinance_policy

    now = now or datetime.now(UTC)
    config = config or await load_config(db)
    if not config.enabled:
        return Check(OFF, config.off_reason)
    if intake.variant not in reviewed_variants():
        return Check(OFF, "Automatic review does not cover this kind of file.")
    bucket = intake.bucket
    if bucket is None or bucket.archived_at is not None or await _closed(db, intake):
        return Check(CLOSED, "This file is closed, so its review no longer updates by itself.")
    # Read with ``evaluate``, which only reads: ``for_bucket`` also writes the
    # verdict back onto the file, and a look must never change what it looks at.
    policy = (
        mca_refinance_policy.evaluate(intake, bucket=bucket)
        if mca_refinance_policy.is_mca_refinance(intake, bucket)
        else None
    )
    if policy is not None and not policy["auto_underwriting_allowed"]:
        return _held_for_the_desk(policy)
    reviews = await _reviews(db, bucket.id)
    if reviews and reviews[0].status in {"queued", "running"}:
        return Check(
            RUNNING,
            "Reviewing the file now.",
            review_id=reviews[0].id,
            progress=_mapping(reviews[0].progress) or None,
        )
    files = await source_files(db, intake)
    if not files:
        return Check(EMPTY, "No documents yet. The review starts by itself once documents arrive.")
    live = await fingerprint(db, intake, files)
    reasons, shown = _why(reviews, live)
    reviewed_at = _as_utc(shown.completed_at) if shown is not None else None
    if not reasons:
        return Check(CURRENT, "Up to date with the file.", reviewed_at=reviewed_at, stamp=live)

    seen = seen or await activity(db, intake.id)
    changed_at = seen.latest or now
    if await _still_reading(db, files) and now - changed_at < MAX_READING_WAIT:
        return Check(
            READING,
            "New documents are still being read. The review starts when they are done.",
            reasons=reasons,
            reviewed_at=reviewed_at,
            stamp=live,
        )
    lines = await _queued_lines(db, bucket.id, now - timedelta(hours=24))
    attempts = sum(1 for _, detail in lines if detail.startswith(state_digest(live)))
    if attempts >= MAX_ATTEMPTS_PER_STATE:
        return Check(
            PAUSED,
            "The automatic review ran twice on the file as it stands and did not settle. Run it by hand.",
            reasons=reasons,
            reviewed_at=reviewed_at,
            stamp=live,
        )
    if len(lines) >= config.daily_limit:
        return Check(
            PAUSED,
            f"This file was reviewed {len(lines)} times in the last day, the limit for automatic reviews. "
            "Run it by hand if you need another.",
            reasons=reasons,
            reviewed_at=reviewed_at,
            stamp=live,
        )
    ready_at = changed_at + config.quiet
    if lines:
        ready_at = max(ready_at, lines[0][0] + config.min_interval)
    if now < ready_at:
        return Check(
            WAITING,
            f"{_sentence(reasons)}. A new review starts by itself shortly.",
            reasons=reasons,
            starts_at=ready_at,
            reviewed_at=reviewed_at,
            stamp=live,
        )
    return Check(
        DUE,
        f"{_sentence(reasons)}. A new review is starting.",
        reasons=reasons,
        starts_at=now,
        reviewed_at=reviewed_at,
        stamp=live,
    )


# ── the sweep ───────────────────────────────────────────────────────────────


#: What the last look at each file found, by its activity stamp. Only a
#: shortcut: lost on restart, and then every recent file is looked at once.
_seen: dict[UUID, tuple[tuple[Any, ...], str]] = {}


def forget() -> None:
    """Drop the shortcut memory (tests, and a settings change)."""
    _seen.clear()


async def _candidates(db: AsyncSession, now: datetime) -> list[tuple[UUID, Activity]]:
    """Open files with documents, no review in flight, and some recent activity."""
    from app.routers.dealer_ai_intake import _closed_intake_lifecycle_clause

    intake = PublicUnderwritingIntake
    since = now - RECENT
    intake_at, files_at, readings_at, reviews_at = _activity_columns()
    has_documents = exists().where(
        BucketFile.bucket_id == intake.bucket_id, BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None)
    )
    in_flight = exists().where(
        BucketAIReview.bucket_id == intake.bucket_id, BucketAIReview.status.in_(("queued", "running"))
    )
    rows = (
        await db.execute(
            select(intake.id, intake_at, files_at, readings_at, reviews_at)
            .join(Bucket, Bucket.id == intake.bucket_id)
            .where(
                Bucket.archived_at.is_(None),
                intake.variant.in_(sorted(reviewed_variants())),
                ~_closed_intake_lifecycle_clause(),
                has_documents,
                ~in_flight,
                or_(intake_at >= since, files_at >= since, readings_at >= since, reviews_at >= since),
            )
            .order_by(intake_at.desc())
            .limit(400)
        )
    ).all()
    return [(row[0], _activity_of(row[1:])) for row in rows]


async def _queued_today(db: AsyncSession, now: datetime) -> int:
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(BucketActivityLog)
                .where(
                    BucketActivityLog.action == QUEUED_ACTION,
                    BucketActivityLog.created_at >= now - timedelta(hours=24),
                )
            )
        ).scalar()
        or 0
    )


async def queue(db: AsyncSession, intake: Any, verdict: Check) -> BucketAIReview | None:
    """Queue the review a ``due`` verdict asks for. Commits. None when the file
    moved under us (a review was started meanwhile, or the desk took it over)."""
    from fastapi import HTTPException

    from app.routers import dealer_ai_intake as core

    in_flight = (
        await db.execute(
            select(func.count())
            .select_from(BucketAIReview)
            .where(BucketAIReview.bucket_id == intake.bucket_id, BucketAIReview.status.in_(("queued", "running")))
        )
    ).scalar()
    if in_flight:
        return None
    stamp = verdict.stamp or {}
    try:
        return await core._create_queued_review(
            db,
            intake,
            request=None,
            actor_name=ACTOR_NAME,
            actor_email=None,
            actor_role="system",
            log_event=QUEUED_ACTION,
            # The state digest leads the line: attempts on one file state are counted by it.
            detail=f"{state_digest(stamp)} Review started by itself: {_sentence(verdict.reasons).lower()}",
            extra_context={MARK_KEY: {"reasons": list(verdict.reasons), "state": state_digest(stamp)}},
        )
    except HTTPException:
        # The MCA gate closed between the check and the queue: leave it to the desk.
        await db.rollback()
        return None


async def sweep(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """Look at recently active files and queue a review where one is owed."""
    from app.routers import dealer_ai_intake as core

    now = now or datetime.now(UTC)
    report = {"looked_at": 0, "queued": 0, "waiting": 0}
    config = await load_config(db)
    if not config.enabled:
        return report
    candidates = await _candidates(db, now)
    live_ids = {intake_id for intake_id, _ in candidates}
    for intake_id in [key for key in _seen if key not in live_ids]:
        _seen.pop(intake_id, None)
    budget = config.daily_total_limit - await _queued_today(db, now)
    for intake_id, seen in candidates:
        if report["looked_at"] >= EVALUATIONS_PER_SWEEP or report["queued"] >= QUEUED_PER_SWEEP:
            break
        remembered = _seen.get(intake_id)
        if remembered is not None and remembered[0] == seen.stamp and remembered[1] in _SETTLED:
            continue
        report["looked_at"] += 1
        try:
            intake = await load(db, intake_id)
            if intake is None:
                continue
            verdict = await check(db, intake, now=now, config=config, seen=seen)
            if verdict.state == DUE and budget > 0:
                # Queueing builds the review's context, which reads the whole file.
                intake = await core._load_admin_dealer_lead(db, intake_id, refresh=True)
                review = await queue(db, intake, verdict)
                if review is not None:
                    report["queued"] += 1
                    budget -= 1
                    log.info(
                        "auto_review: queued review=%s intake=%s reasons=%s", review.id, intake_id, verdict.reasons
                    )
                _seen.pop(intake_id, None)
                continue
            if verdict.state in {WAITING, READING, DUE}:
                report["waiting"] += 1
            _seen[intake_id] = (seen.stamp, verdict.state)
        except Exception:  # noqa: BLE001 - one file must never stop the others
            await db.rollback()
            log.exception("auto_review: could not look at intake=%s", intake_id)
            # Tried again when the file next changes, not every minute.
            _seen[intake_id] = (seen.stamp, _UNREADABLE)
    return report


async def run_scheduled_sweep() -> dict[str, int] | None:
    from app.db import SessionLocal

    async with SessionLocal() as db:
        try:
            report = await sweep(db)
            await db.commit()
        except Exception:  # noqa: BLE001
            await db.rollback()
            log.exception("auto_review: sweep failed; rolled back")
            return None
    if report["queued"]:
        log.info("auto_review: sweep %s", report)
    return report
