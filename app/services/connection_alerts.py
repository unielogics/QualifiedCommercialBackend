"""Deliver a Plaid lifecycle event once to the desk and the designated admin.

The event, bell notices and encrypted outbound attempt commit before SES is
called. A worker crash after that commit can lose an email, but cannot safely
be distinguished from an accepted send. Never resubmit such a claim.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.config import get_settings
from app.db import SessionLocal
from app.dealer_os.services import plaid_client
from app.enums import Role
from app.models.connection_event import ConnectionEvent
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.services import connection_activity, notifications
from app.services.email import design, ses_client
from app.services.local_time import local_stamp
from app.services.messaging import outbox
from app.services.notification_groups import CONNECTION_ALERT_TARGET
from app.services.prospect_outreach import _lock_suppression_addresses, is_suppressed, valid_email

log = logging.getLogger(__name__)
_RETRY_MINUTES = (1, 5, 15, 60, 180)
_STALE_AFTER = timedelta(minutes=30)


@dataclass(frozen=True)
class _Attempt:
    event_id: UUID
    number: int
    ledger_id: UUID
    recipient_id: UUID
    draft: outbox.Draft


def _now() -> datetime:
    return datetime.now(UTC)


def render_connection_email(
    *, recipient: str, content: connection_activity.AlertContent, created_at: datetime,
) -> outbox.Draft:
    """Render a desk alert using only the pre-approved presentation fields."""
    when = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    lines = [content.body, f"Recorded {when.astimezone(UTC):%Y-%m-%d %H:%M UTC}"]
    base = get_settings().frontend_app_url.rstrip("/")
    subject = f"[Qualified Commercial] {content.title}"[:200]
    banking = content.banking_url if content.banking_url and content.banking_url.startswith("https://") else None
    actions = []
    if base.startswith("https://"):
        # A fresh sign-in cannot send a URL fragment to the server. Preserve
        # the allowlisted workspace as well as the in-page anchor.
        activity = f"{base}/?workspace=connection-activity#connection-activity"
        lines.append(f"Open connection activity: {activity}")
        actions.append(design.button("Open connection activity", activity, secondary=bool(banking)))
    if banking:
        lines.append(f"Review banking: {banking}")
        # Use the direct file link first. Both destinations come from desk configuration.
        actions.insert(0, design.button("Review banking", banking))
    summary = content.explanation if content.details else content.body
    details = [*content.details, ("Recorded", local_stamp(when, fmt="%b %-d, %Y at %-I:%M %p"))]
    return outbox.Draft(
        to=recipient, subject=subject,
        body_text="\n\n".join(lines),
        body_html=design.render(
            subject,
            (design.paragraph(summary) if summary else "") + design.facts(details) + "".join(actions),
            eyebrow="Bank connections",
            title=content.event_title or content.title,
            preheader=content.body,
        ),
    ).with_social_footer()


def _due(now: datetime):
    event = ConnectionEvent
    return (
        (event.environment == "production")
        & event.email_state.in_(("pending", "retry"))
        & event.emailed_at.is_(None)
        & or_(event.email_next_attempt_at.is_(None), event.email_next_attempt_at <= now)
    )


def _retry(event: ConnectionEvent, now: datetime, reason: str) -> None:
    event.email_error = reason
    if event.email_attempts > len(_RETRY_MINUTES):
        event.email_state = "failed"
        event.email_next_attempt_at = None
    else:
        event.email_state = "retry"
        event.email_next_attempt_at = now + timedelta(minutes=_RETRY_MINUTES[event.email_attempts - 1])


async def _recover_stale(db: AsyncSession, now: datetime) -> None:
    """Close stranded handoffs in both records without creating another send."""
    ids = list(await db.scalars(
        update(ConnectionEvent)
        .where(
            ConnectionEvent.environment == "production",
            ConnectionEvent.email_state == "sending",
            ConnectionEvent.emailed_at.is_(None),
            or_(ConnectionEvent.email_claimed_at.is_(None), ConnectionEvent.email_claimed_at <= now - _STALE_AFTER),
        )
        .values(email_state="uncertain", email_error="delivery_unconfirmed", email_next_attempt_at=None)
        .returning(ConnectionEvent.id)
    ))
    if ids:
        await db.execute(
            update(MessageSend)
            .where(
                MessageSend.context == outbox.CONNECTION_ALERT_CONTEXT,
                MessageSend.request_id.in_([event_id.hex for event_id in ids]),
                MessageSend.status == "sending",
            )
            .values(status="uncertain", detail="delivery_unconfirmed")
        )


async def _claim(db: AsyncSession, identifier: UUID, now: datetime) -> _Attempt | None:
    # The conditional update is the concurrency gate. Even a worker that read
    # the same list of candidates must win this write before creating a bell.
    event = await db.scalar(
        update(ConnectionEvent)
        .where(ConnectionEvent.id == identifier, _due(now))
        .values(email_state="sending", email_claimed_at=now, email_next_attempt_at=None, email_error=None)
        .returning(ConnectionEvent)
    )
    if event is None:
        return None
    content = await connection_activity.alert_content(db, event)
    if content is None:
        event.email_state = "skipped"
        event.email_error = "ineligible_event"
        return None

    recipients, primary = await connection_activity.alert_recipients(db)
    active = {
        user.id for user in recipients
        if user.role == Role.SUPER_ADMIN and user.account_status == "active" and not user.deleted_at
    }
    if active and event.notified_at is None:
        notices = await notifications.notify_users(
            db,
            recipient_ids=active,
            event_type=f"plaid_connection_{event.event_type}",
            category="system",
            priority="high" if event.event_type in {"reconnect_required", "revoked"} else "medium",
            target_type=CONNECTION_ALERT_TARGET,
            target_id=str(identifier),
            title=content.title,
            body=content.body,
            deep_link=content.deep_link,
            push=False,
            email=False,
        )
        if notices:
            event.notified_at = now
    event.email_attempts += 1
    if primary is None or primary.id not in active or not valid_email(primary.email):
        _retry(event, now, "primary_admin_unavailable")
        return None

    address = primary.email.strip()
    await _lock_suppression_addresses(db, [address])
    if await is_suppressed(db, address):
        event.email_state = "skipped"
        event.email_error = "address_suppressed"
        return None
    draft = render_connection_email(recipient=address, content=content, created_at=event.created_at)
    # No actor, owner or file IDs: the communications log restricts unowned
    # scheduled mail to super-admins. A missing ledger must prevent handoff.
    ledger = await outbox.record(
        db,
        channel="email",
        status="sending",
        context=outbox.CONNECTION_ALERT_CONTEXT,
        draft=draft,
        provider="ses",
    )
    if ledger is None:
        _retry(event, now, "ledger_unavailable")
        return None
    return _Attempt(identifier, event.email_attempts, ledger.id, primary.id, draft)


async def _send(draft: outbox.Draft) -> ses_client.SesSendResult:
    try:
        return await asyncio.to_thread(
            ses_client.send_email,
            to_email=draft.to,
            subject=draft.subject,
            body_text=draft.body_text,
            body_html=draft.body_html,
            single_attempt=True,
        )
    except Exception:
        return ses_client.SesSendResult(False, None, "delivery_unconfirmed")


async def _finish(
    db: AsyncSession, attempt: _Attempt, result: ses_client.SesSendResult, now: datetime,
) -> None:
    event = await db.scalar(
        select(ConnectionEvent).where(
            ConnectionEvent.id == attempt.event_id,
            ConnectionEvent.email_state.in_(("sending", "uncertain")),
            ConnectionEvent.email_attempts == attempt.number,
            ConnectionEvent.emailed_at.is_(None),
        ).with_for_update()
    )
    if event is None:
        return
    ledger = await db.get(MessageSend, attempt.ledger_id)
    if ledger is None:
        raise RuntimeError("Missing alert ledger")
    if result.ok and result.message_id:
        event.email_state = "sent"
        event.emailed_at = now
        event.email_error = None
        ledger.status = "sent"
        ledger.provider_message_id = result.message_id
        ledger.detail = ""
        await db.execute(
            update(Notification).where(
                Notification.target_type == CONNECTION_ALERT_TARGET,
                Notification.target_id == str(event.id),
                Notification.recipient_user_id == attempt.recipient_id,
            ).values(emailed_at=now, channels=["in_app", "email"])
        )
    elif not result.ok and not result.message_id and result.detail in {"not_configured", "ses_rejected"}:
        _retry(event, now, result.detail)
        ledger.status = "failed"
        ledger.failed_at = now
        ledger.detail = result.detail
    else:
        event.email_state = ledger.status = "uncertain"
        event.email_error = ledger.detail = "delivery_unconfirmed"


async def drain_connection_alerts() -> None:
    """Drain a bounded set, with independent transactions for each event."""
    if get_settings().app_env.lower() != "production" or plaid_client.environment() != "production":
        return
    now = _now()
    async with SessionLocal.begin() as db:
        await _recover_stale(db, now)
        identifiers = list(await db.scalars(
            select(ConnectionEvent.id).where(_due(now))
            .order_by(ConnectionEvent.created_at, ConnectionEvent.id).limit(100)
        ))
    for identifier in identifiers:
        try:
            with request_context.bind(request_id=identifier.hex, actor_label="cron", job="connection_alerts"):
                async with SessionLocal.begin() as db:
                    attempt = await _claim(db, identifier, _now())
                if attempt:
                    result = await _send(attempt.draft)
                    async with SessionLocal.begin() as db:
                        await _finish(db, attempt, result, _now())
        except Exception as exc:
            # A failed result commit leaves the durable sending state closed.
            # Never log arbitrary provider responses, addresses, or SQL params.
            log.warning("connection alert delayed event=%s error=%s", identifier, type(exc).__name__)
