"""Staff-only review status for already scoped Pipeline and Files rows."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select

from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.arf_channel import ARFReferral
from app.models.blueprint import BlueprintSnapshot as Snapshot
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.schemas.operator_file import PlaybookLead, WorkingCapitalSummary
from app.services import quidity_published_screen, working_capital_alerts
from app.services.application_pages import public_path
from app.services.pipeline_intake import public_playbooks

STAFF = {Role.LOAN_EXEC, Role.SUPER_ADMIN}


def delivery(user, alert):
    if user.role != Role.SUPER_ADMIN or alert is None:
        return {}
    return {"email_status": alert.email_state, "emailed_at": alert.emailed_at}


async def referral_pages(db, bucket_ids):
    if not bucket_ids:
        return {}
    rows = await db.execute(
        select(Profile.primary_bucket_id, ARFReferral.attribution)
        .join(ARFReferral, ARFReferral.profile_id == Profile.id)
        .where(Profile.primary_bucket_id.in_(bucket_ids))
    )
    return {key: public_path(tags.get("page")) for key, tags in rows if isinstance(tags, dict)}


def _intake_id(row):
    # Files identifies an intake directly. The unified list uses a composite string id.
    return row.id if isinstance(row.id, UUID) else row.intake_id


async def _playbook_rows(db, intake_ids, *, lock=False):
    first_report = (
        select(func.min(Snapshot.created_at))
        .where(Snapshot.intake_id == Intake.id, Snapshot.pdf_status != "waiting_evidence")
        .correlate(Intake)
        .scalar_subquery()
    )
    query = (
        public_playbooks()
        .with_only_columns(Intake.id, Intake.created_at, first_report, Alert)
        .select_from(Intake)
        .join(Alert, Alert.intake_id == Intake.id)
        .where(Intake.id.in_(intake_ids))
        .order_by(Alert.kind == "playbook_signup", Alert.id)
    )
    if lock:
        query = query.with_for_update(of=Alert)
    return (await db.execute(query)).all()


def _playbook_summary(user, row):
    _, created, report, alert = row
    completed = alert.kind == "playbook_completed"
    return PlaybookLead(
        stage="completed" if completed else "signup",
        alert_id=alert.id,
        acknowledged_at=alert.acknowledged_at,
        received_at=(report or alert.created_at) if completed else created,
        **delivery(user, alert),
    )


async def decorate_leads(db, user, rows):
    if user.role not in STAFF or not rows:
        return
    profile_ids = {row.profile_id for row in rows if row.profile_id}
    intake_ids = {key for row in rows if (key := _intake_id(row))}
    summaries = {}
    if profile_ids:
        from app.routers.quidity_reviews import queue_item

        reviews = (
            await db.execute(
                select(Review, Alert)
                .outerjoin(Alert, Alert.review_id == Review.id)
                .where(Review.profile_id.in_(profile_ids))
                .order_by(Review.created_at.desc(), Review.id)
            )
        ).all()
        # Don't count a closed website submission as outstanding in the UI
        # after it has left the email reminder population.
        waiting = {
            r.id
            for r, _ in reviews
            if r.status == "received"
            and (r.consent or {}).get("disclosure") == "working-capital-contact-v1"
        }
        if waiting:
            active = set(
                await db.scalars(working_capital_alerts._pending().where(Review.id.in_(waiting)))
            )
            reviews = [(r, a) for r, a in reviews if r.id not in waiting or r.id in active]
        policies = await quidity_published_screen.policies_for_profiles(
            db,
            list({review.profile_id for review, _ in reviews}),
        )
        for review, alert in reviews:
            if review.profile_id in summaries:
                continue
            current = queue_item(review, policies.get(review.profile_id))
            summaries[review.profile_id] = WorkingCapitalSummary(
                id=review.id,
                status=current["status"],
                screening=current["screen"],
                received_at=review.created_at,
                **delivery(user, alert),
            )
    leads = {}
    if intake_ids:
        for lead in await _playbook_rows(db, intake_ids):
            if lead[0] not in leads:
                leads[lead[0]] = _playbook_summary(user, lead)
    for row in rows:
        row.working_capital_review = summaries.get(row.profile_id)
        row.playbook_lead = leads.get(_intake_id(row))


async def review_playbook(db, user, intake_id, alert_id):
    if user.role not in STAFF or user.deleted_at or user.account_status != "active":
        raise HTTPException(403, "Staff access required.")
    # Match the snapshot writer's lock order. A stale tab must never clear a newer lead.
    intake = await db.scalar(
        public_playbooks().where(Intake.id == intake_id).with_for_update(of=Intake)
    )
    events = await _playbook_rows(db, [intake_id], lock=True) if intake else []
    if not events:
        raise HTTPException(404, "Active Funding Playbook lead not found.")
    latest = events[0][-1]
    if latest.id != alert_id:
        raise HTTPException(409, "The Playbook has changed. Reload and review the latest update.")
    if not latest.acknowledged_at:
        now = datetime.now(UTC)
        for event in events:
            alert = event[-1]
            if not alert.acknowledged_at:
                alert.acknowledged_at = now
                alert.acknowledged_by_user_id = user.id
        db.add(
            Activity(
                actor_id=user.id,
                actor_label="underwriting",
                kind="funding_playbook.reviewed",
                summary="Funding Playbook lead reviewed",
                payload={
                    "intake_id": str(intake_id),
                    "alert_id": str(alert_id),
                    "event": latest.kind,
                },
            )
        )
    result = _playbook_summary(user, events[0])
    await db.commit()
    return result
