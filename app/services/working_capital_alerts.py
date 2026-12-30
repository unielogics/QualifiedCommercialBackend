"""Atomic public receipts and one morning reminder for outstanding website reviews.

Both the post-commit kick and the fallback scheduler compete for the same
durable receipt. Commit the bell and encrypted sending ledger before SES. An
ambiguous handoff stays closed even after a process restart.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.config import get_settings
from app.db import SessionLocal
from app.dealer_os.models import DealerBusiness
from app.enums import LoanStage
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.loan import Loan
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.services import connection_activity, notifications
from app.services.email import design, ses_client
from app.services.messaging import outbox
from app.services.notification_groups import WORKING_CAPITAL_ALERT_TARGET
from app.services.prospect_outreach import _lock_suppression_addresses, is_suppressed, valid_email

log = logging.getLogger(__name__)
_EASTERN = ZoneInfo("America/New_York")
_RETRY_MINUTES = (1, 5, 15, 60, 180)
_CLOSED = (
    "archived", "closed", "closed_won", "closed_lost", "disqualified", "funded",
    "declined", "denied", "withdrawn", "suspended", "canceled", "cancelled",
)


@dataclass(frozen=True)
class _Notice:
    title: str
    body: str
    link: str
    heading: str
    details: tuple[tuple[str, str], ...]
    instruction: str
    action: str
    numeric: bool = False
    # Filled only after the committed, aggregate-only reminder claim.
    detail_html: str = ""
    detail_text: str = ""


@dataclass(frozen=True)
class _Attempt:
    alert_id: UUID
    number: int
    ledger_id: UUID
    draft: outbox.Draft
    dashboard_origin: str
    reminder_recipient: UUID | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def queue_receipt(db: AsyncSession, row: Review) -> UUID:
    """Run only for new public submissions, in the review's own transaction."""
    identifier = uuid4()
    db.add(Alert(id=identifier, review_id=row.id, review=row, kind="received", created_at=_now()))
    return identifier


async def queue_playbook(db: AsyncSession, intake_id: UUID, *, completed: bool = False) -> UUID | None:
    """After intake flush, enqueue at most one receipt for each public milestone."""
    kind = "playbook_completed" if completed else "playbook_signup"
    if not completed and await db.scalar(
        select(Alert.id).where(Alert.intake_id == intake_id, Alert.kind == "playbook_completed")
    ):
        return None
    identifier = await db.scalar(
        insert(Alert).values(id=uuid4(), intake_id=intake_id, kind=kind, created_at=_now())
        .on_conflict_do_nothing(index_elements=[Alert.intake_id, Alert.kind]).returning(Alert.id)
    )
    if completed and identifier:
        # If both milestones happened before the first email went out, one
        # completion alert is enough. Never invalidate an in-flight handoff.
        await db.execute(
            update(Alert).where(
                Alert.intake_id == intake_id, Alert.kind == "playbook_signup",
                Alert.email_state.in_(("pending", "retry")),
            ).values(email_state="skipped", email_error="superseded", email_next_attempt_at=None)
        )
    return identifier


def _open_file():
    p, i = ApplicationProfile, PublicUnderwritingIntake
    # Funding may be confirmed independently of the intake status. An intake
    # marked completed can still be open for staff review.
    funded = select(Loan.id).where(
        Loan.stage == LoanStage.FUNDED,
        or_(Loan.source_intake_id == i.id, Loan.id == i.promoted_loan_id, Loan.id == p.loan_id),
    ).correlate(i, p).exists()
    confirmed = select(ActualFundingConfirmation.id).where(
        ActualFundingConfirmation.application_profile_id == p.id,
        ActualFundingConfirmation.superseded_at.is_(None),
    ).correlate(p).exists()
    return (
        ~funded, ~confirmed,
        p.underwriting_status.not_in(_CLOSED),
        i.archived_at.is_(None), i.delete_requested_at.is_(None),
        i.status.not_in(_CLOSED), i.outcome_status.not_in(_CLOSED),
        Bucket.archived_at.is_(None), Bucket.status.not_in(_CLOSED),
    )


def _pending():
    """Staff-opened program reviews never carry the website contact disclosure."""
    p, i = ApplicationProfile, PublicUnderwritingIntake
    return (
        select(Review.id, Review.created_at)
        .join(p, p.id == Review.profile_id)
        .join(i, i.id == p.intake_id)
        .join(Bucket, Bucket.id == i.bucket_id)
        .outerjoin(DealerBusiness, DealerBusiness.id == p.dealer_id)
        .where(
            Review.status == "received",
            Review.consent["disclosure"].as_string() == "working-capital-contact-v1",
            *_open_file(),
            DealerBusiness.archived_at.is_(None), DealerBusiness.is_training.is_not(True),
        )
    )


def _pending_playbooks():
    # Only the latest milestone requires follow-up. A completion following an
    # acknowledged signup is a new event and deserves a fresh notification.
    p, i = ApplicationProfile, PublicUnderwritingIntake
    complete = Alert.__table__.alias("complete")
    newer = select(complete.c.id).where(
        complete.c.intake_id == Alert.intake_id, complete.c.kind == "playbook_completed",
    ).exists()
    return (
        select(i.id, i.created_at, i.business_name.label("business")).select_from(i)
        .join(Alert, Alert.intake_id == i.id)
        .join(Bucket, Bucket.id == i.bucket_id)
        .join(p, p.intake_id == i.id)
        .where(
            *_open_file(),
            i.source_kind == "public_form", i.referral_source == "capital_blueprint",
            i.intake_state["experience_mode"].as_string() == "blueprint",
            p.dealer_id.is_(None), Alert.acknowledged_at.is_(None),
            or_(Alert.kind == "playbook_completed", ~newer),
        )
    )


async def _digest(
    db: AsyncSession, alert: Alert, now: datetime, *,
    detail_origin: str | None = None, owner_id: UUID | None = None,
) -> _Notice | None:
    local = now.astimezone(_EASTERN)
    # Re-check on every retry. Yesterday's digest must not go out today.
    if not get_settings().working_capital_daily_reminders_enabled or local.date() != alert.reminder_date:
        return None
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    prior = (
        (Alert.created_at < midnight)
        & Alert.email_state.not_in(("pending", "retry", "sending"))
        & or_(Alert.emailed_at.is_(None), Alert.emailed_at < midnight)
    )
    waiting = _pending().outerjoin(Alert, Alert.review_id == Review.id).where(
        Review.created_at < midnight, or_(Alert.id.is_(None), prior),
    )
    pending_playbooks = _pending_playbooks().where(prior)
    leads = pending_playbooks.subquery()
    reviews = await db.scalar(select(func.count()).select_from(waiting.subquery()))
    playbooks = await db.scalar(select(func.count(func.distinct(leads.c.id))))
    if not reviews and not playbooks:
        return None
    notice = _reminder_notice(reviews or 0, playbooks or 0)
    if detail_origin and owner_id is not None:
        from app.services import lead_digest

        if detail_origin == lead_digest.STAFF_ORIGIN:
            try:
                # A failed detail query must not invalidate the existing
                # aggregate reminder or leak exception values into logs.
                async with db.begin_nested():
                    rows = await lead_digest.pending_rows(db, waiting, pending_playbooks, owner_id=owner_id)
                    html, text = lead_digest.render(
                        rows, detail_origin, (reviews or 0) + (playbooks or 0), pending=True, now=now,
                    )
                notice = replace(notice, detail_html=html, detail_text=text)
            except Exception as exc:
                log.warning("Pipeline reminder details unavailable (%s)", type(exc).__name__)
    return notice


def _reminder_notice(reviews: int, playbooks: int) -> _Notice:
    items = []
    if reviews:
        items.append(f"{reviews} working capital " + ("application" if reviews == 1 else "applications"))
    if playbooks:
        items.append(f"{playbooks} Funding Playbook " + ("lead" if playbooks == 1 else "leads"))
    total = reviews + playbooks
    instruction = "Save a working capital review or acknowledge a Playbook lead to stop reminders for that file."
    return _Notice(
        "Pipeline follow-up · " + " and ".join(items),
        f"Open the pending files in your pipeline. {instruction}",
        "/pipeline?attention=pending",
        heading=f"{total} " + ("file needs your review" if total == 1 else "files need your review"),
        details=(("Working capital applications", str(reviews)), ("Funding Playbook leads", str(playbooks))),
        instruction=instruction,
        action="Review pending files",
        numeric=True,
    )


async def _notice(db: AsyncSession, alert: Alert, now: datetime) -> _Notice | None:
    if alert.kind == "reminder":
        return await _digest(db, alert, now)

    if alert.intake_id:
        query = _pending_playbooks().where(Alert.id == alert.id).limit(1)
    else:
        query = _pending().add_columns(Review.applicant_data["business_name"].as_string().label("business")).where(
            Review.id == alert.review_id
        )
    row = (await db.execute(query)).one_or_none()
    if row is None:
        return None
    return _lead_notice(alert.kind, row.id, row.business, row.created_at, now)


def _lead_notice(event: str, identifier: UUID, business: str | None, received: datetime, now: datetime) -> _Notice:
    if received.tzinfo is None:
        received = received.replace(tzinfo=UTC)
    received = received.astimezone(_EASTERN)
    # Public text must never supply an email header or clickable link.
    name = " ".join((business or "").split())
    if not re.fullmatch(r"[\w &,’'.()-]{1,120}", name) or re.search(r"\.\w{2,}|\d{7}", name):
        name = ""
    label = name or f"File {identifier.hex[:8]}"
    kind = "Outstanding" if now - received >= timedelta(hours=1) else "New"
    reference = identifier.hex[:8].upper()
    stamp = f"{received:%b %d, %Y at %I:%M %p %Z}"
    details = (("Business", name),) if name else ()
    details += (("Reference", reference),)
    if event in {"playbook_completed", "playbook_signup"}:
        title = (
            "Funding Playbook completed" if event == "playbook_completed"
            else f"{kind} Funding Playbook signup"
        )
        instruction = "Open the lead in your pipeline and acknowledge it after follow-up."
        return _Notice(
            f"{title} · {reference}",
            f"{label} · Signed up {stamp}. {instruction}",
            f"/pipeline?playbook={identifier}",
            heading=title,
            details=(*details, ("Signed up", stamp)),
            instruction=instruction,
            action="Review Playbook lead",
        )
    title = f"{kind} working capital application"
    instruction = "Open the application in the pipeline and record your review."
    return _Notice(
        f"{title} · {reference}",
        f"{label} · Received {stamp} through the Quidity Direct form on Qualified Commercial. {instruction}",
        f"/pipeline?review={identifier}",
        heading=title,
        details=(*details, ("Received", stamp), ("Source", "Quidity Direct form on Qualified Commercial")),
        instruction=instruction,
        action="Review application",
    )


def _draft(address: str, base: str, content: _Notice) -> outbox.Draft:
    subject = f"[Qualified Commercial] {content.title}"
    destination = base + content.link
    lines = "\n\n" + content.detail_text if content.detail_text else ""
    return outbox.Draft(
        to=address, subject=subject,
        body_text=f"{content.body}{lines}\n\nOpen the pipeline\n{destination}",
        body_html=design.render(
            subject,
            content.detail_html
            + design.facts(list(content.details), numeric=content.numeric)
            + design.paragraph(content.instruction)
            + design.button(content.action, destination),
            eyebrow="Loan pipeline",
            title=content.heading,
            preheader=content.body,
        ),
    ).with_social_footer()


def _due(now: datetime):
    return (
        Alert.email_state.in_(("pending", "retry"))
        & Alert.emailed_at.is_(None)
        & or_(Alert.email_next_attempt_at.is_(None), Alert.email_next_attempt_at <= now)
    )


def _retry(row: Alert, now: datetime, reason: str) -> None:
    row.email_error = reason
    if row.email_attempts > len(_RETRY_MINUTES):
        row.email_state = "failed"
        row.email_next_attempt_at = None
    else:
        row.email_state = "retry"
        row.email_next_attempt_at = now + timedelta(minutes=_RETRY_MINUTES[row.email_attempts - 1])


async def _claim(db: AsyncSession, identifier: UUID, now: datetime) -> _Attempt | None:
    row = await db.scalar(
        update(Alert).where(Alert.id == identifier, _due(now))
        .values(email_state="sending", email_claimed_at=now, email_next_attempt_at=None, email_error=None)
        .returning(Alert)
    )
    if row is None:
        return None
    content = await _notice(db, row, now)
    if not content:
        row.email_state = "skipped"
        row.email_error = "no_pending_reviews"
        return None
    row.email_attempts += 1
    _, primary = await connection_activity.alert_recipients(db)
    if not primary or not valid_email(primary.email):
        _retry(row, now, "primary_admin_unavailable")
        return None

    if not row.notified_at:
        notices = await notifications.notify_users(
            db, recipient_ids={primary.id}, event_type=f"working_capital_{row.kind}",
            category="pipeline", priority="high", target_type=WORKING_CAPITAL_ALERT_TARGET,
            target_id=str(identifier), title=content.title, body=content.body, deep_link=content.link,
            push=False, email=False,
        )
        if notices:
            row.notified_at = now
    address = primary.email.strip()
    await _lock_suppression_addresses(db, [address])
    if await is_suppressed(db, address):
        row.email_state = "skipped"
        row.email_error = "address_suppressed"
        return None
    base = get_settings().frontend_app_url.rstrip("/")
    try:
        origin = urlsplit(base)
    except ValueError:
        origin = None
    if not origin or origin.scheme != "https" or not origin.hostname or origin.username is not None or origin.path or origin.query or origin.fragment:
        _retry(row, now, "dashboard_unavailable")
        return None
    draft = _draft(address, base, content)
    # Do not attach this private admin email to an applicant's message history.
    ledger = await outbox.record(
        db, channel="email", status="sending", context=outbox.WORKING_CAPITAL_ALERT_CONTEXT,
        draft=draft, provider="ses",
    )
    if ledger is None:
        _retry(row, now, "ledger_unavailable")
        return None
    return _Attempt(
        identifier, row.email_attempts, ledger.id, draft, base,
        reminder_recipient=primary.id if row.kind == "reminder" else None,
    )


async def _finish(db: AsyncSession, attempt: _Attempt, result: ses_client.SesSendResult, now: datetime) -> None:
    row = await db.scalar(
        select(Alert).where(
            Alert.id == attempt.alert_id, Alert.email_attempts == attempt.number,
            Alert.email_state.in_(("sending", "uncertain")), Alert.emailed_at.is_(None),
        ).with_for_update()
    )
    if row is None:
        return
    ledger = await db.get(MessageSend, attempt.ledger_id)
    if ledger is None:
        raise RuntimeError("Missing working capital alert ledger")
    if result.ok and result.message_id:
        row.email_state = ledger.status = "sent"
        row.emailed_at, row.email_error = now, None
        ledger.provider_message_id, ledger.detail = result.message_id, ""
        await db.execute(
            update(Notification).where(
                Notification.target_type == WORKING_CAPITAL_ALERT_TARGET,
                Notification.target_id == str(row.id),
            ).values(emailed_at=now, channels=["in_app", "email"])
        )
    elif not result.ok and not result.message_id and result.detail in {"not_configured", "ses_rejected"}:
        _retry(row, now, result.detail)
        ledger.status, ledger.failed_at, ledger.detail = "failed", now, result.detail
    else:
        row.email_state = ledger.status = "uncertain"
        row.email_error = ledger.detail = "delivery_unconfirmed"


async def _send(draft: outbox.Draft) -> ses_client.SesSendResult:
    try:
        return await asyncio.to_thread(
            ses_client.send_email, to_email=draft.to, subject=draft.subject,
            body_text=draft.body_text, body_html=draft.body_html, single_attempt=True,
        )
    except Exception:
        return ses_client.SesSendResult(False, None, "delivery_unconfirmed")


async def _handoff_reminder(db: AsyncSession, attempt: _Attempt) -> None:
    """Keep the recipient and suppression locks through the single SES attempt."""
    row = await db.get(Alert, attempt.alert_id, with_for_update=True)
    ledger = await db.get(MessageSend, attempt.ledger_id, with_for_update=True)
    if not ledger or ledger.status != "sending":
        return
    if (
        not row or row.kind != "reminder" or row.email_state != "sending"
        or row.email_attempts != attempt.number or row.emailed_at
    ):
        ledger.status, ledger.detail = "blocked", "claim_inactive"
        return

    def skip(reason: str) -> None:
        row.email_state, row.email_error = "skipped", reason
        ledger.status, ledger.detail = "blocked", reason

    # Re-resolve the single configured primary, including active role and
    # Clerk binding. Never redirect an existing claim to a new account.
    locked = await db.scalar(select(User.id).where(User.id == attempt.reminder_recipient).with_for_update())
    _, primary = await connection_activity.alert_recipients(db)
    address = attempt.draft.to
    clerk = (primary.clerk_id or "").strip().casefold() if primary else ""
    if (
        not primary or primary.id != locked or not clerk
        or clerk.startswith("pending:") or primary.email.strip() != address
        or not valid_email(address) or re.search(r'[\x00-\x20\x7f,;:<>"\\\[\]]', address)
    ):
        skip("recipient_ineligible")
        return
    await _lock_suppression_addresses(db, [address])
    if await is_suppressed(db, address):
        skip("address_suppressed")
        return

    settings = get_settings()
    base = settings.frontend_app_url.rstrip("/")
    if settings.app_env.lower() != "production" or base != attempt.dashboard_origin:
        skip("dashboard_changed")
        return
    # Acknowledgments and closures can arrive between claim and handoff.
    # Do not copy individual details back to the bell, ledger or subject.
    content = await _digest(db, row, _now(), detail_origin=base, owner_id=primary.id)
    if not content:
        skip("no_pending_reviews")
        return
    result = await _send(_draft(address, base, content))
    await _finish(db, attempt, result, _now())


async def deliver_receipt(identifier: UUID) -> None:
    """Best-effort immediate delivery after commit. A scheduler picks up pending work."""
    if get_settings().app_env.lower() != "production":
        return
    try:
        with request_context.bind(request_id=identifier.hex, actor_label="system", job="working_capital_alerts"):
            async with SessionLocal.begin() as db:
                attempt = await _claim(db, identifier, _now())
            if attempt is None:
                return
            if attempt.reminder_recipient is not None:
                async with SessionLocal.begin() as db:
                    await _handoff_reminder(db, attempt)
                return
            result = await _send(attempt.draft)
            async with SessionLocal.begin() as db:
                await _finish(db, attempt, result, _now())
    except Exception as exc:
        log.warning("Working capital alert delayed alert=%s error=%s", identifier, type(exc).__name__)


async def drain_working_capital_alerts() -> None:
    settings = get_settings()
    if settings.app_env.lower() != "production":
        return
    now = _now()
    local = now.astimezone(_EASTERN)
    async with SessionLocal.begin() as db:
        # A crashed worker could already have reached the provider. Close both
        # records for review rather than replaying an ambiguous handoff.
        ids = list(await db.scalars(
            update(Alert).where(
                Alert.email_state == "sending", Alert.emailed_at.is_(None),
                or_(Alert.email_claimed_at.is_(None), Alert.email_claimed_at <= now - timedelta(minutes=30)),
            ).values(email_state="uncertain", email_error="delivery_unconfirmed").returning(Alert.id)
        ))
        if ids:
            await db.execute(update(MessageSend).where(
                MessageSend.context == outbox.WORKING_CAPITAL_ALERT_CONTEXT,
                MessageSend.request_id.in_([identifier.hex for identifier in ids]),
                MessageSend.status == "sending",
            ).values(status="uncertain", detail="delivery_unconfirmed"))
        if settings.working_capital_daily_reminders_enabled and local.hour >= 9:
            # Unique per Eastern calendar day including daylight saving changes.
            await db.execute(
                insert(Alert).values(id=uuid4(), kind="reminder", reminder_date=local.date(), created_at=now)
                .on_conflict_do_nothing(index_elements=[Alert.reminder_date])
            )
        due = list(await db.scalars(
            select(Alert.id).where(_due(now)).order_by(Alert.created_at, Alert.id).limit(100)
        ))
    for identifier in due:
        await deliver_receipt(identifier)
