"""Consent-based UltraFlex status messages without loan or identity data."""

from datetime import UTC, datetime, timedelta
from uuid import uuid5

from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal
from app.enums import Role
from app.models.activity import Activity
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.services import notifications, quidity_submissions
from app.services.messaging import outbox
from app.services.sms import send_sms_checked
from app.services.ultraflex_clock import remaining_business_seconds

KEY = "ultraflex_application"

_MESSAGES = {
    "received": ("We received your UltraFlex application.", "Recibimos su solicitud de UltraFlex."),
    "underwriting": ("Your UltraFlex application has reached Quidity.", "Su solicitud de UltraFlex llegó a Quidity."),
    "manual": ("Your UltraFlex application is with our review team.", "Nuestro equipo está revisando su solicitud de UltraFlex."),
    "decision": ("A decision is available for your UltraFlex application.", "Ya hay una decisión sobre su solicitud de UltraFlex."),
}


def _status_link(locale: str) -> str:
    origin = get_settings().resource_marketing_url.rstrip("/")
    return origin + ("/es" if locale == "es" else "") + "/ultraflex?resume=1#apply"


def _update(intake, state: dict) -> None:
    intake.intake_state = {**(intake.intake_state or {}), KEY: state}


async def send_enhanced_link(db, intake, url: str) -> bool:
    # Lock and commit the reservation before transport. A lost response must not
    # send duplicate emails when a browser retries the same selection.
    locked = await db.scalar(select(PublicUnderwritingIntake).where(
        PublicUnderwritingIntake.id == intake.id,
    ).execution_options(populate_existing=True).with_for_update())
    state = dict(locked.intake_state[KEY])
    if state.get("enhanced_email"):
        return state["enhanced_email"] == "sent"
    state["enhanced_email"] = "sending"
    _update(locked, state)
    await db.commit()
    es = intake.preferred_language == "es"
    token = url.split("/buckets/request/", 1)[-1].split("?", 1)[0]
    result = await outbox.deliver_email(
        db, outbox.Draft(
            to=intake.email,
            subject="Continúe su solicitud" if es else "Continue your application",
            body_text=("Abra el expediente con el PIN que eligió." if es else "Open the secure file with the PIN you chose.") + "\n\n" + url,
            artifact_locale="es" if es else "en", secrets=(token,),
        ),
        context="ultraflex_enhanced_resume", template_key="ultraflex_enhanced_resume",
        subject=outbox.Subject(client_id=intake.client_id, intake_id=intake.id), durable_handoff=True,
    )
    locked = await db.get(PublicUnderwritingIntake, intake.id, populate_existing=True, with_for_update=True)
    _update(locked, {**locked.intake_state[KEY], "enhanced_email": "sent" if result.ok else "failed"})
    await db.commit()
    return result.ok


async def _next_status(db, *, now):
    state = PublicUnderwritingIntake.intake_state[KEY]
    pair = (await db.execute(
        select(UltraFlexDraft, PublicUnderwritingIntake)
        .join(PublicUnderwritingIntake, PublicUnderwritingIntake.id == UltraFlexDraft.intake_id)
        .where(UltraFlexDraft.submitted_at >= now - timedelta(days=60),
            PublicUnderwritingIntake.archived_at.is_(None),
            func.coalesce(state["notifications_complete"].as_string(), "") != "yes",
            func.coalesce(state["last_notification_check"].as_string(), "") < (now - timedelta(minutes=2)).isoformat())
        .order_by(func.coalesce(state["last_notification_check"].as_string(), ""), PublicUnderwritingIntake.id)
        .limit(1).with_for_update(of=PublicUnderwritingIntake, skip_locked=True)
    )).one_or_none()
    if pair is None:
        return None
    draft, intake = pair
    state = dict(intake.intake_state[KEY])
    delivery = await quidity_submissions.latest(db, draft.profile_id)
    status = (
        "decision" if state.get("result")
        else "underwriting" if delivery and delivery.status == "submitted"
        else "manual" if state.get("manual_review") or (
            delivery and delivery.status in {"needs_attention", "pending_completion"}
        ) else "received"
    )
    deadline = datetime.fromisoformat(state["deadline"]) if state.get("deadline") else None
    if deadline is not None and status != "decision":
        alert = "overdue" if now >= deadline else "due_soon" if remaining_business_seconds(now, deadline) <= 900 else None
        field = f"staff_alert_{alert}"
        if alert and not state.get(field):
            state[field] = now.isoformat()
            title = "UltraFlex decision is overdue" if alert == "overdue" else "UltraFlex decision is due soon"
            details = {"intake_id": str(intake.id), "profile_id": str(draft.profile_id), "due_at": deadline.isoformat()}
            db.add(Activity(id=uuid5(intake.id, "ultraflex." + alert), client_id=intake.client_id, actor_label="workflow",
                kind="ultraflex." + alert, summary=title, payload=details))
            reviewers = await notifications.users_with_roles(db, Role.SUPER_ADMIN)
            await notifications.notify_users(
                db, recipient_ids={reviewer.id for reviewer in reviewers}, event_type="ultraflex_" + alert,
                category="ai_intake", priority="high", title=title,
                body="Open the file to check the lender decision and update the applicant's status.",
                target_type="dealer_ai_intake", target_id=str(intake.id),
                deep_link=f"/files/{intake.id}", meta=details, push=False,
            )
    attempted = dict(state.get("notification_attempts") or {})
    consent = state.get("notifications") or {}
    channels = [
        channel for channel, verified in (("email", draft.email_verified_at), ("sms", draft.sms_verified_at))
        if verified and consent.get(channel) is True and f"{status}:{channel}" not in attempted
    ]
    for channel in channels:
        attempted[f"{status}:{channel}"] = "reserved"
    state["notification_attempts"] = attempted
    state["last_notification_check"] = now.isoformat()
    if status == "decision":
        state["notifications_complete"] = "yes"
    _update(intake, state)
    await db.commit()
    return draft, intake, status, channels


async def drain_updates(limit: int = 10) -> None:
    if not get_settings().ultraflex_staged_enabled:
        return
    for _ in range(limit):
        async with SessionLocal() as db:
            item = await _next_status(db, now=datetime.now(UTC))
            if item is None:
                return
            draft, intake, status, channels = item
            es = draft.locale == "es"
            message = _MESSAGES[status][int(es)]
            body = f"Qualified Commercial. {message}\n{_status_link(draft.locale)}"
            for channel in channels:
                if channel == "email":
                    await outbox.deliver_email(
                        db, outbox.Draft(to=draft.email, subject="Actualización de UltraFlex" if es else "UltraFlex update",
                            body_text=body, artifact_locale=draft.locale),
                        context="ultraflex_progress", template_key=f"ultraflex_{status}",
                        subject=outbox.Subject(client_id=intake.client_id, intake_id=intake.id, profile_id=draft.profile_id),
                        durable_handoff=True,
                    )
                else:
                    await send_sms_checked(db, to_phone=draft.phone, body=body,
                        intake_id=intake.id, client_id=intake.client_id, profile_id=draft.profile_id, context="ultraflex_progress")
                await db.commit()
