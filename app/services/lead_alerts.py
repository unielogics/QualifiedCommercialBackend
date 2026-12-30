"""Personal QC file and contact notifications. No recipient list or global cursor."""

import logging
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.enums import Role
from app.models.activity import Activity
from app.models.lead_alerts import LeadAlertDelivery as Delivery
from app.models.lead_alerts import LeadAlertPreference as Preference
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.user import User
from app.schemas.lead_alerts import LeadAlertRead, LeadAlertUpdate
from app.services import notifications
from app.services.email import ses_client
from app.services.local_time import local_stamp
from app.services.notification_groups import LEAD_ALERT_TARGET

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
_BATCH = 50


def _utc(stamp: datetime) -> datetime:
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def eligible(user: User) -> bool:
    return bool(
        user
        and user.role == Role.SUPER_ADMIN
        and user.account_status == "active"
        and not user.deleted_at
        and user.clerk_id
        and not user.clerk_id.startswith("pending:")
    )


async def preferences(
    db: AsyncSession,
    user: User,
    payload: LeadAlertUpdate | None = None,
    *,
    now: datetime | None = None,
) -> LeadAlertRead:
    if not eligible(user):
        raise HTTPException(403, "Active Super Admin account required")
    now = now or datetime.now(UTC)
    if payload is not None:
        await db.execute(insert(Preference).values(user_id=user.id).on_conflict_do_nothing())
        pref = await db.get(Preference, user.id, with_for_update=True, populate_existing=True)
        if payload.new_leads != pref.new_leads:
            pref.leads_since = now if payload.new_leads else None
        if payload.daily_report != pref.daily_report or payload.report_hour != pref.report_hour:
            pref.reports_since = now if payload.daily_report else None
        for key, value in payload.model_dump().items():
            setattr(pref, key, value)
        disabled = [
            kind
            for kind, enabled in (("lead", pref.new_leads), ("daily", pref.daily_report))
            if not enabled or pref.channel == "bell"
        ]
        if disabled:
            await db.execute(
                update(Delivery)
                .where(
                    Delivery.user_id == user.id,
                    Delivery.kind.in_(disabled),
                    Delivery.email_state.in_(("pending", "retry")),
                )
                .values(email_state="skipped", email_next_attempt_at=None)
            )
        await db.flush()
    else:
        pref = await db.get(Preference, user.id)
    values = (
        LeadAlertUpdate.model_validate(pref, from_attributes=True)
        if pref
        else LeadAlertUpdate(new_leads=False, daily_report=False, channel="both", report_hour=18)
    )
    latest = dict(
        (
            await db.execute(
                select(Delivery.kind, func.max(Delivery.created_at))
                .where(Delivery.user_id == user.id)
                .group_by(Delivery.kind)
            )
        ).all()
    )
    configured = ses_client.ses_configured()
    status = "off"
    if values.channel != "bell" and (values.new_leads or values.daily_report):
        last = await db.scalar(
            select(Delivery.email_state)
            .where(Delivery.user_id == user.id, Delivery.email_state.not_in(("off", "skipped")))
            .order_by(Delivery.created_at.desc(), Delivery.id.desc())
            .limit(1)
        )
        status = (
            "unconfigured"
            if not configured
            else {
                "sent": "sent",
                "failed": "failed",
                "unconfirmed": "unconfirmed",
                None: "ready",
            }.get(last, "pending")
        )
    return LeadAlertRead(
        **values.model_dump(),
        email_configured=configured,
        email_status=status,
        destination=user.email or None,
        last_alert_at=_utc(latest["lead"]) if latest.get("lead") else None,
        last_report_at=_utc(latest["daily"]) if latest.get("daily") else None,
    )


async def _queue(
    db: AsyncSession,
    pref: Preference,
    *,
    key: str,
    title: str,
    body: str,
    link: str,
    now: datetime,
    source_id: UUID | None = None,
    existing_bell: bool = False,
    existing_mail: bool = False,
) -> None:
    kind = "daily" if source_id is None else "lead"
    wants_email = pref.channel in {"both", "email"} and not existing_mail
    # An uncommitted delivery and its bell record are visible together or not at all.
    delivery = await db.scalar(
        insert(Delivery)
        .values(
            user_id=pref.user_id,
            event_key=key,
            kind=kind,
            source_id=source_id,
            title=title,
            body=body,
            deep_link=link,
            created_at=now,
            email_state="pending" if wants_email else "off",
        )
        .on_conflict_do_nothing(index_elements=["user_id", "event_key"])
        .returning(Delivery)
    )
    if delivery is None or existing_bell or pref.channel not in {"both", "bell"}:
        return
    rows = await notifications.notify_users(
        db,
        recipient_ids={pref.user_id},
        event_type="qc_daily_activity" if kind == "daily" else "qc_new_lead",
        category="system",
        priority="medium" if kind == "daily" else "high",
        title=title,
        body=body,
        target_type=LEAD_ALERT_TARGET,
        target_id=str(delivery.id),
        deep_link=link,
        push=False,
        email=False,
    )
    if len(rows) != 1:
        raise RuntimeError("Personal alert could not be queued")
    delivery.notification_id = rows[0].id


def _existing_delivery(row, user: User) -> tuple[bool, bool] | None:
    """Respect the existing dealer and equipment start dispatch for this recipient."""
    audit = row.audit if isinstance(row.audit, dict) else {}
    record = audit.get("intake_started") or row.legacy
    if not isinstance(record, dict):
        if row.source_detail in {"Equipment Financing intake form", "Dealer intake form"}:
            return None
        return False, False
    if record.get("status") == "dispatching":
        # An older nested claim can still say dispatching even after the
        # dedicated start handler has saved the final recipient list separately.
        if not isinstance(row.legacy, dict) or not row.legacy.get("deliveries"):
            return None
        record = row.legacy
    bell = mail = False
    for item in record.get("deliveries") or []:
        if not isinstance(item, dict):
            continue
        if (
            item.get("user_id") == str(user.id)
            or str(item.get("recipient", "")).strip().casefold() == user.email.strip().casefold()
        ):
            bell |= bool(item.get("in_app_notification_id"))
            mail |= bool(item.get("email_enabled"))
    return bell, mail


def _unseen(pref: Preference, column):
    return ~exists(
        select(Delivery.id).where(Delivery.user_id == pref.user_id, Delivery.source_id == column)
    )


async def _leads(db: AsyncSession, pref: Preference, user: User, now: datetime) -> None:
    from app.models.application_profile import ApplicationProfile
    from app.models.working_capital_alert import WorkingCapitalAlert
    from app.models.working_capital_review import WorkingCapitalReview
    from app.services.connection_activity import alert_recipients
    from app.services.lead_activity_counts import contact_request_filter

    # The primary reviewer already has a dedicated alert in the intake's
    # transaction. Claim both channels even when its SES handoff is pending.
    # An unrelated intake or a different subscriber keeps the normal dispatch.
    _, primary = await alert_recipients(db)
    dedicated = or_(
        exists(select(WorkingCapitalAlert.id).where(WorkingCapitalAlert.intake_id == Intake.id)),
        exists(
            select(WorkingCapitalAlert.id)
            .join(WorkingCapitalReview, WorkingCapitalReview.id == WorkingCapitalAlert.review_id)
            .join(ApplicationProfile, ApplicationProfile.id == WorkingCapitalReview.profile_id)
            .where(ApplicationProfile.intake_id == Intake.id)
        ),
    )
    state = Intake.intake_state
    # Request only system markers, never contact details, application payloads or notes.
    files = await db.execute(
        select(
            Intake.id,
            Intake.created_at,
            Intake.source_detail,
            dedicated.label("pipeline_alert"),
            state["notification_delivery_audit"].label("audit"),
            state["super_admin_intake_started_email"].label("legacy"),
            state["blueprint"].as_string().like("{%").label("blueprint"),
            state["experience_mode"].as_string().label("mode"),
        )
        .where(
            Intake.created_at >= pref.leads_since, Intake.created_at < now, _unseen(pref, Intake.id)
        )
        .order_by(Intake.created_at, Intake.id)
        .limit(_BATCH)
    )
    for row in files:
        prior = (
            (True, True) if row.pipeline_alert and primary and primary.id == user.id
            else _existing_delivery(row, user)
        )
        # These two flows commit an intake before claiming their dedicated start
        # alert. Allow that claim to settle before checking per-recipient channels.
        if prior is None:
            if now - _utc(row.created_at) < timedelta(minutes=10):
                continue
            # Never replay a possibly accepted email after an interrupted handoff.
            prior = (False, True)
        label = (
            "Playbook signup"
            if row.blueprint
            else "UltraFlex start"
            if row.mode == "ultraflex_staged"
            else "New file"
        )
        await _queue(
            db,
            pref,
            key=f"file:{row.id}",
            source_id=row.id,
            title="New QC file",
            body=f"{label} · {local_stamp(row.created_at, ET)}. Open Files to review.",
            link=f"/files/{row.id}",
            now=now,
            existing_bell=prior[0],
            existing_mail=prior[1],
        )

    contacts = await db.execute(
        select(Activity.id, Activity.client_id, Activity.occurred_at)
        .where(
            Activity.occurred_at >= pref.leads_since,
            contact_request_filter(now),
            _unseen(pref, Activity.id),
        )
        .order_by(Activity.occurred_at, Activity.id)
        .limit(_BATCH)
    )
    for row in contacts:
        await _queue(
            db,
            pref,
            key=f"contact:{row.id}",
            source_id=row.id,
            title="New contact request",
            body=f"Contact request · {local_stamp(row.occurred_at, ET)}. Open Clients to review.",
            link=f"/clients/{row.client_id}",
            now=now,
        )


def report_window(day: date, hour: int) -> tuple[datetime, datetime, datetime]:
    """Use consecutive local cutoffs so DST never creates a missing or repeated hour."""
    due = datetime.combine(day, time(hour), ET)
    end = due if hour == 18 else datetime.combine(day, time.min, ET)
    return _utc(due), _utc(end - timedelta(days=1)), _utc(end)


def window_label(start: datetime, end: datetime) -> str:
    return (
        local_stamp(start, ET, fmt="%b %-d, %-I %p", label=False)
        + " – "
        + local_stamp(end, ET, fmt="%b %-d, %-I %p")
    )


async def _daily(db: AsyncSession, pref: Preference, now: datetime) -> None:
    from app.services.lead_activity_counts import daily_counts

    day = now.astimezone(ET).date()
    due, start, end = report_window(day, pref.report_hour)
    if due > now:
        day -= timedelta(days=1)
        due, start, end = report_window(day, pref.report_hour)
    if due < _utc(pref.reports_since):
        return
    key = f"daily:{day.isoformat()}"
    if await db.scalar(
        select(Delivery.id).where(Delivery.user_id == pref.user_id, Delivery.event_key == key)
    ):
        return
    totals = await daily_counts(db, starts_at=start, ends_before=end)
    label = window_label(start, end)
    body = (
        f"{label}\n"
        f"New files {totals['new_files']} · Contact requests without files {totals['contact_requests']}\n"
        f"Of the new files, {totals['playbook_signups']} Playbook signups and {totals['ultraflex_starts']} UltraFlex starts\n"
        f"New UltraFlex files tagged Google Performance Max · {totals['google_pmax_files']}\n"
        f"New UltraFlex files tagged Google Search · {totals['google_search_files']}\n"
        f"Applications received {totals['submissions']} · Confirmed funding {totals['funding_confirmations']}\n"
        f"Uploads {totals['uploads']} · Client chats {totals['messages']} · Bookings {totals['bookings']}"
    )
    await _queue(
        db,
        pref,
        key=key,
        title="QC daily activity",
        body=body,
        link="/admin/ai-underwriter-leads",
        now=now,
    )


async def queue_lead_alerts(*, now: datetime | None = None) -> None:
    """Post-commit scan. Serialize preference edits and isolate failures by recipient and kind."""
    now = now or datetime.now(UTC)
    async with SessionLocal() as db:
        users = list(
            await db.scalars(
                select(Preference.user_id).where(or_(Preference.new_leads, Preference.daily_report))
            )
        )
    for uid in users:
        for kind in ("lead", "daily"):
            try:
                async with SessionLocal.begin() as db:
                    pref = await db.get(Preference, uid, with_for_update=True)
                    if not pref:
                        continue
                    user = await db.get(User, uid)
                    if not eligible(user):
                        pref.new_leads = pref.daily_report = False
                        pref.leads_since = pref.reports_since = None
                        continue
                    if kind == "lead" and pref.new_leads and pref.leads_since:
                        await _leads(db, pref, user, now)
                    elif kind == "daily" and pref.daily_report and pref.reports_since:
                        await _daily(db, pref, now)
            except Exception as exc:
                log.warning("QC activity %s queue delayed (%s)", kind, type(exc).__name__)
