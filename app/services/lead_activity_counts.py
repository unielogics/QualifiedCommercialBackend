"""Aggregate first-party QC activity for a closed, firm-local reporting day.

The caller supplies the two instants. All comparisons use [start, end) UTC.
This report describes recorded events, not unique people or a signup cohort.
No contact details, document names or message content leave the database.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import String, and_, cast, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketActivityLog, BucketAIMessage
from app.models.client_form import ClientFormVersion
from app.models.event import CalendarEvent
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft
from app.services.pilot_campaign_attribution import google_pmax_file, google_search_file

_CONTACT_REQUESTS = (
    "resource.lead_received",
    "mca.lead_received",
    "arf.referral_captured",
    "merchant_processing.fee_review",
    "tax_funding_readiness.requested",
)
_BOOKINGS = (
    "public_booking",
    "dealer_ai_intake",
    "funding_review_intake",
    "mca_refinance_intake",
)


def _utc(stamp: datetime) -> datetime:
    if stamp.utcoffset() is None:
        raise ValueError("A timezone-aware reporting boundary is required")
    return stamp.astimezone(UTC)


def contact_request_filter(ends_before: datetime):
    """Activity predicate for contact requests without a QC file at cutoff.

    Add a lower bound on Activity.occurred_at when polling. Count each saved
    request independently. Exclude clients with any intake before cutoff,
    including earlier files. Never infer a link by email or phone. The separate
    working-capital profile review has no Activity.client_id and is out of scope.
    """
    end = _utc(ends_before)
    has_file = (
        select(Intake.id)
        .where(Intake.client_id == Activity.client_id, Intake.created_at < end)
        .correlate(Activity)
        .exists()
    )
    return and_(
        Activity.kind.in_(_CONTACT_REQUESTS),
        Activity.occurred_at < end,
        Activity.client_id.is_not(None),
        ~has_file,
    )


def submission_events(start: datetime, end: datetime):
    """First documented submission in this window per file, across all evidence.

    Room updates log a durable intake target, even on files opened much earlier.
    The legacy small-business form creates the request on submission. Omit
    status-only changes, saves, lender sends and any source without one of
    these dated submission records. A later day's re-submission is new activity.
    """

    def key(column):
        # Log targets are strings. PostgreSQL UUIDs include dashes, SQLite's do not.
        return func.replace(cast(column, String), "-", "").label("intake_id")

    log = BucketActivityLog
    intake_id = Activity.payload["intake_id"].as_string()
    events = union_all(
        select(key(log.target_id), log.created_at.label("submitted_at")).where(
            log.action == "application.submitted.application_room",
            log.target_type == "intake",
            log.target_id != "",
            log.created_at >= start,
            log.created_at < end,
        ),
        select(key(UltraFlexDraft.intake_id), UltraFlexDraft.submitted_at).where(
            UltraFlexDraft.intake_id.is_not(None),
            UltraFlexDraft.submitted_at >= start,
            UltraFlexDraft.submitted_at < end,
        ),
        select(key(intake_id), Activity.occurred_at).where(
            Activity.kind.in_(("merchant.application_submitted", "small_business_loan.requested")),
            intake_id != "",
            Activity.occurred_at >= start,
            Activity.occurred_at < end,
        ),
        select(key(ApplicationProfile.intake_id), ClientFormVersion.created_at)
        .join(ClientFormVersion, ClientFormVersion.profile_id == ApplicationProfile.id)
        .where(
            ApplicationProfile.intake_id.is_not(None),
            ClientFormVersion.submitted_by == "client",
            ClientFormVersion.created_at >= start,
            ClientFormVersion.created_at < end,
        ),
    ).subquery()
    return select(
        events.c.intake_id, func.min(events.c.submitted_at).label("submitted_at")
    ).group_by(events.c.intake_id).subquery()


async def daily_counts(
    db: AsyncSession, *, starts_at: datetime, ends_before: datetime
) -> dict[str, int]:
    """Count all intake origins, including staff and partner-created files.

    Playbook and staged UltraFlex starts are subsets of new_files. The saved
    blueprint survives conversion. Funding is the current positive confirmation
    per profile by confirmation time, regardless of approval or disbursement date.
    Uploads count distinct completed room/intake files, excluding admin-only
    actions. Messages count client-authored room chat only, excluding desk/AI
    replies, email and SMS. Bookings count new public/intake appointments by
    creation, regardless of appointment date or a later cancellation.
    """
    start, end = _utc(starts_at), _utc(ends_before)
    if start >= end:
        raise ValueError("Reporting end must follow start")

    def during(column):
        return and_(column >= start, column < end)

    def count_rows(source, *criteria, distinct_id=None):
        total = func.count() if distinct_id is None else func.count(distinct_id.distinct())
        return select(total).select_from(source).where(*criteria).scalar_subquery()

    # A single statement keeps the counters on the same database snapshot.
    funding = ActualFundingConfirmation
    log = BucketActivityLog
    state = Intake.intake_state
    query = (
        select(
            func.count().label("new_files"),
            func.count().filter(google_pmax_file(state)).label("google_pmax_files"),
            func.count().filter(google_search_file(state)).label("google_search_files"),
            func.count()
            .filter(state["blueprint"].as_string().like("{%"))
            .label("playbook_signups"),
            func.count()
            .filter(state["experience_mode"].as_string() == "ultraflex_staged")
            .label("ultraflex_starts"),
            count_rows(Activity, Activity.occurred_at >= start, contact_request_filter(end)).label(
                "contact_requests"
            ),
            count_rows(submission_events(start, end)).label("submissions"),
            count_rows(
                funding,
                during(funding.confirmed_at),
                funding.superseded_at.is_(None),
                funding.actual_funded_amount > 0,
                distinct_id=funding.application_profile_id,
            ).label("funding_confirmations"),
            count_rows(
                log,
                during(log.created_at),
                log.action.in_(("dealer_ai_file_uploaded", "file_uploaded")),
                log.target_type == "file",
                log.target_id != "",
                distinct_id=log.target_id,
            ).label("uploads"),
            count_rows(
                BucketAIMessage,
                during(BucketAIMessage.created_at),
                BucketAIMessage.role == "user",
                BucketAIMessage.sender_kind == "client",
                BucketAIMessage.audience == "uploader",
            ).label("messages"),
            count_rows(
                CalendarEvent,
                during(CalendarEvent.created_at),
                CalendarEvent.external_ref_kind.in_(_BOOKINGS),
            ).label("bookings"),
        )
        .select_from(Intake)
        .where(during(Intake.created_at))
    )
    return dict((await db.execute(query)).mappings().one())
