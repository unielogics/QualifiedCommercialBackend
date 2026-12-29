"""Safe milestones for a linked Field Desk referral. Never dispatch a loan or a message."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import aliased, load_only

from app.dealer_os.models import DealerRepContact
from app.dealer_os.services import prospects
from app.models.application_profile import ApplicationProfile
from app.models.dealer_prospect import DealerProspect
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.user import User
from app.services.notifications import notify_users
from app.services.ultraflex_progress import PROGRESS_KEY


def milestone(intake, delivery=None):
    if not intake:
        return "Waiting for applicant", None
    if intake.archived_at or intake.delete_requested_at:
        return "File unavailable", None
    state = intake.intake_state or {}
    case = state.get("ultraflex_application") or {}
    progress = state.get(PROGRESS_KEY) or {}
    submitted = case.get("submitted_at")
    if state.get("experience_mode") == "ez_term_direct":
        submitted = intake.created_at
        if submitted and not submitted.tzinfo:
            submitted = submitted.replace(tzinfo=UTC)
    if isinstance(submitted, str):
        try:
            submitted = datetime.fromisoformat(submitted)
        except ValueError:
            submitted = None
    if case.get("result"):
        return "Decision recorded", submitted
    if delivery and delivery.environment == "live":
        if delivery.status == "submitted" and delivery.reference_id:
            return "Received by Quidity", submitted
        return {
            "queued": "Queued for Quidity",
            "sending": "Submitting to Quidity",
            "retry_pending": "Quidity retry pending",
            "needs_attention": "Staff follow-up",
            "pending_completion": "More information needed",
        }.get(delivery.status, "Staff review"), submitted
    if submitted:
        return "Submitted for review", submitted
    return {
        "pin": "Private access setup",
        "verification": "Contact verification",
        "application": "Application in progress",
        "enhanced": "Additional review",
        "business": "Business details",
        "banking": "Banking in progress",
        "owners": "Owner details",
        "loan": "Loan details",
        "review": "Final review",
    }.get(progress.get("stage"), "Applicant connected"), None


async def deliveries(db, ids):
    if not ids:
        return {}
    q = QuiditySubmission
    profile = ApplicationProfile
    query = (
        select(profile.intake_id, q.status, q.environment, q.reference_id, q.attempts, q.id)
        .join(q, q.profile_id == profile.id)
        .where(profile.intake_id.in_(ids), q.environment == "live")
        .order_by(q.created_at.desc(), q.id.desc())
    )
    result = {}
    for item in await db.execute(query):
        result.setdefault(item.intake_id, item)
    return result


async def sync_batch(db, cursor=None):
    h = FieldDeskHandoff
    p = DealerProspect
    i = PublicUnderwritingIntake
    first = aliased(FieldDeskHandoff)
    query = (
        select(h, i, User)
        .join(i, h.intake_id == i.id)
        .join(p, h.prospect_id == p.id)
        .join(User, User.id == h.actor_id)
        .join(DealerRepContact, DealerRepContact.id == p.primary_contact_id)
        .options(
            load_only(h.actor_id, h.id),
            load_only(i.id, i.created_at, i.intake_state, i.archived_at, i.delete_requested_at),
        )
        .where(
            DealerRepContact.archived_at.is_(None),
            p.owner_user_id == h.actor_id,
            p.archived_at.is_(None),
            select(first.id)
            .where(
                first.prospect_id == p.id,
                first.intake_id == p.converted_intake_id,
                first.actor_id == h.actor_id,
            )
            .exists(),
            i.archived_at.is_(None),
            i.delete_requested_at.is_(None),
        )
        .order_by(h.id)
        .limit(100)
        .with_for_update(of=h, skip_locked=True)
    )
    if cursor:
        query = query.where(h.id > cursor)
    rows = (await db.execute(query)).all()
    latest = await deliveries(db, [item.id for _, item, _ in rows])
    events = {}
    for visit, intake, actor in rows:
        if not prospects.pipeline_effective_enabled(actor):
            continue
        delivery = latest.get(intake.id)
        label, submitted = milestone(intake, delivery)
        labels = []
        if submitted:
            labels.append("Submitted for review")
        if (
            delivery
            and delivery.environment == "live"
            and delivery.attempts
            and delivery.status in {"sending", "submitted", "retry_pending", "needs_attention"}
        ):
            labels.append("Submitting to Quidity")
            if delivery.status == "submitted" and delivery.reference_id:
                labels.append("Received by Quidity")
        if (intake.intake_state or {}).get("field_desk_handoff", {}).get(
            "room_text"
        ) == "requested":
            labels.append("Document room text requested")
        labels.append(label)
        for status in labels:
            # Repeated polls, read notifications and overlapping workers must not re-alert.
            key = f"field:{visit.id}:{status}"
            events[key] = (visit, status)
    if events:
        existing = set(
            (
                await db.scalars(
                    select(Notification.batch_key).where(Notification.batch_key.in_(list(events)))
                )
            ).all()
        )
        for key, (visit, label) in events.items():
            if key not in existing:
                await notify_users(
                    db,
                    recipient_ids={visit.actor_id},
                    event_type="field.application",
                    title="Field Desk · Application update",
                    body=label,
                    category="application",
                    target_type="field_handoff",
                    target_id=str(visit.id),
                    deep_link=f"/applications/field/{visit.id}",
                    batch_key=key,
                    push=False,
                    email=False,
                )
    return rows[-1][0].id if len(rows) == 100 else None


async def drain():
    from app.db import SessionLocal

    cursor = None
    while True:
        async with SessionLocal() as db:
            cursor = await sync_batch(db, cursor)
            await db.commit()
        if cursor is None:
            break
