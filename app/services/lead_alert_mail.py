"""Deliver opt-in desk mail through a committed, single-attempt SES handoff.

A worker can die between SES acceptance and recording the result. Never resend
an ambiguous claim. Only a known refusal or a failed preparation can be retried.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.config import get_settings
from app.db import SessionLocal
from app.enums import Role
from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.models.user import User
from app.services.email import design, ses_client
from app.services.local_time import local_stamp
from app.services.messaging import outbox
from app.services.prospect_outreach import _lock_suppression_addresses, is_suppressed, valid_email

log = logging.getLogger(__name__)
_RETRY_MINUTES = (1, 5, 15, 60, 180)
_STALE_AFTER = timedelta(minutes=30)


@dataclass(frozen=True)
class _Attempt:
    delivery_id: UUID
    number: int
    ledger_id: UUID
    draft: outbox.Draft


def _now() -> datetime:
    return datetime.now(UTC)


def _valid_content(row: LeadAlertDelivery) -> bool:
    # The producer supplies system copy only. Never use an arbitrary subject,
    # redirect, query parameter or credential-bearing link from a queued row.
    if not row.body.strip() or re.search(r"@|://|[\x00-\x08\x0b-\x1f\x7f]", row.body):
        return False
    if row.kind == "daily":
        return row.title == "QC daily activity" and row.deep_link == "/admin/ai-underwriter-leads"
    prefix = {"New QC file": "/files/", "New contact request": "/clients/"}.get(row.title)
    if row.kind != "lead" or not prefix or not row.deep_link.startswith(prefix):
        return False
    suffix = row.deep_link[len(prefix) :]
    try:
        return str(UUID(suffix)) == suffix
    except ValueError:
        return False


def _daily_report(body: str):
    # Pending deliveries store the bell's exact snapshot. Never re-query today's
    # counters for a delayed email or guess at the fields of an older snapshot.
    return re.fullmatch(
        r"(?P<window>[^\n]+)\n"
        r"New files (?P<files>[0-9]+) · Contact requests without files (?P<contacts>[0-9]+)\n"
        r"Of the new files, (?P<playbook>[0-9]+) Playbook signups and (?P<flex>[0-9]+) UltraFlex starts\n"
        r"New UltraFlex files tagged Google Performance Max · (?P<pmax>[0-9]+)\n"
        r"New UltraFlex files tagged Google Search · (?P<search>[0-9]+)\n"
        r"Applications received (?P<applications>[0-9]+) · Confirmed funding (?P<funded>[0-9]+)\n"
        r"Uploads (?P<uploads>[0-9]+) · Client chats (?P<chats>[0-9]+) · Bookings (?P<bookings>[0-9]+)",
        body,
    )


def _daily_summary(body: str, destination: str, details: str = "") -> str:
    report = _daily_report(body)
    action = design.button("View lead activity", destination)
    if not report:
        return "".join(design.paragraph(line) for line in body.splitlines()) + action
    metrics = (
        ("New files", report["files"]),
        ("Applications received", report["applications"]),
        ("Confirmed funding", report["funded"]),
    )
    tiles = "".join(
        '<td width="33%" align="center" valign="top" bgcolor="#edf8f6" '
        'style="padding:16px 3px;color:#102b43;font:12px/17px Arial,sans-serif;overflow-wrap:anywhere">'
        f'<div style="margin:0 0 5px;color:#00685f;font:bold 26px/30px Arial,sans-serif">{value}</div>'
        f"{label}</td>"
        for label, value in metrics
    )
    return (
        design.paragraph(report["window"])
        + details
        + '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" '
        + f'style="table-layout:fixed;border-collapse:collapse;margin-bottom:18px"><tr>{tiles}</tr></table>'
        + action
        + design.section("New file breakdown")
        + design.facts(
            [("Playbook signups", report["playbook"]), ("UltraFlex starts", report["flex"])],
            numeric=True,
        )
        + design.section("UltraFlex campaigns")
        + design.facts(
            [("Google Performance Max", report["pmax"]), ("Google Search", report["search"])],
            numeric=True,
        )
        + design.section("Client activity")
        + design.facts(
            [
                ("Contact requests without files", report["contacts"]),
                ("Uploads", report["uploads"]),
                ("Client chats", report["chats"]),
                ("Bookings", report["bookings"]),
            ],
            numeric=True,
        )
    )


def _alert_html(row: LeadAlertDelivery, subject: str, destination: str, details: str = "") -> str:
    recorded = local_stamp(row.created_at, fmt="%b %-d, %Y at %-I:%M %p")
    if row.kind == "daily":
        title = "Daily activity"
        summary = _daily_summary(row.body, destination, details)
        preheader = " · ".join(row.body.splitlines()[:2])
    else:
        event = re.fullmatch(
            r"(Playbook signup|UltraFlex start|New file|Contact request) · ([^\n]+)\. Open (Files|Clients) to review\.",
            row.body,
        )
        title = row.title
        action = "Review contact request" if row.title == "New contact request" else "Review file"
        if event:
            summary = design.facts([("Activity", event[1]), ("Received", event[2])])
        else:
            summary = "".join(design.paragraph(line) for line in row.body.splitlines())
        summary += design.button(action, destination)
        preheader = row.body
    return design.render(
        subject,
        summary,
        eyebrow=f"Operator console · {recorded}",
        title=title,
        preheader=preheader,
        social=False,
    )


def _draft(recipient: str, row: LeadAlertDelivery, details: tuple[str, str] = ("", "")) -> outbox.Draft | None:
    origin = get_settings().frontend_app_url.removesuffix("/")
    if not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*(?::[0-9]{1,5})?", origin):
        return None
    when = row.created_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    subject = f"[Qualified Commercial] {row.title}"
    destination = origin + row.deep_link
    body = row.body
    if row.kind == "daily" and details[1]:
        # Leave the first two aggregate lines in front of the plain-text preview.
        window, totals, metrics = body.split("\n", 2)
        body = f"{window}\n{totals}\n\n{details[1]}\n\nActivity totals\n{metrics}"
    return outbox.Draft(
        to=recipient,
        subject=subject,
        body_text=(
            f"{body}\n\nRecorded {when.astimezone(UTC):%Y-%m-%d %H:%M UTC}"
            f"\n\nOpen in Qualified Commercial\n{destination}"
        ),
        body_html=_alert_html(row, subject, destination, details[0]),
    )


def _due(now: datetime):
    row = LeadAlertDelivery
    return (
        row.email_state.in_(("pending", "retry"))
        & row.emailed_at.is_(None)
        & (row.created_at <= now)
        & or_(row.email_next_attempt_at.is_(None), row.email_next_attempt_at <= now)
    )


def _retry(row: LeadAlertDelivery, now: datetime) -> None:
    if row.email_attempts > len(_RETRY_MINUTES):
        row.email_state = "failed"
        row.email_next_attempt_at = None
    else:
        row.email_state = "retry"
        row.email_next_attempt_at = now + timedelta(minutes=_RETRY_MINUTES[row.email_attempts - 1])


async def _recover_stale(db: AsyncSession, now: datetime) -> None:
    row = LeadAlertDelivery
    ids = list(
        await db.scalars(
            update(row)
            .where(
                row.email_state == "sending",
                row.emailed_at.is_(None),
                or_(row.email_claimed_at.is_(None), row.email_claimed_at <= now - _STALE_AFTER),
            )
            .values(email_state="unconfirmed", email_next_attempt_at=None)
            .returning(row.id)
        )
    )
    if ids:
        await db.execute(
            update(MessageSend)
            .where(
                MessageSend.context == outbox.LEAD_ALERT_CONTEXT,
                MessageSend.request_id.in_([identifier.hex for identifier in ids]),
                MessageSend.status == "sending",
            )
            .values(status="uncertain", detail="delivery_unconfirmed")
        )


async def _recipient(
    db: AsyncSession, row: LeadAlertDelivery, *, handoff: bool = False
) -> str | None:
    prefs = LeadAlertPreference
    if row.kind == "lead":
        enabled, since = prefs.new_leads, prefs.leads_since
    else:
        enabled, since = prefs.daily_report, prefs.reports_since
    # A disabled and re-enabled alert starts a new subscription. An old
    # pending item cannot be delivered under that new opt-in.
    query = (
        select(User.email, User.clerk_id)
        .join(prefs, prefs.user_id == User.id)
        .where(
            User.id == row.user_id,
            User.role == Role.SUPER_ADMIN,
            User.deleted_at.is_(None),
            User.account_status == "active",
            User.clerk_id.is_not(None),
            prefs.channel.in_(("both", "email")),
            enabled.is_(True),
            since <= row.created_at,
        )
    )
    # Preferences are edited before pending rows are canceled. Avoid taking
    # these locks in reverse order while claiming a still-pending delivery.
    if handoff:
        query = query.with_for_update()
    account = (await db.execute(query)).one_or_none()
    if not account:
        return None
    clerk = account.clerk_id.strip().casefold()
    if not clerk or clerk.startswith("pending:"):
        return None
    address = account.email
    if (
        not address
        or not valid_email(address)
        or re.search(r'[\x00-\x20\x7f,;:<>"\\\[\]]', address)
    ):
        return None
    await _lock_suppression_addresses(db, [address])
    return None if await is_suppressed(db, address) else address


async def _claim(db: AsyncSession, identifier: UUID, now: datetime) -> _Attempt | None:
    row = await db.scalar(
        update(LeadAlertDelivery)
        .where(LeadAlertDelivery.id == identifier, _due(now))
        .values(email_state="sending", email_claimed_at=now, email_next_attempt_at=None)
        .returning(LeadAlertDelivery)
    )
    if row is None:
        return None
    recipient = await _recipient(db, row) if _valid_content(row) else None
    if not recipient:
        row.email_state = "skipped"
        return None
    row.email_attempts += 1
    draft = _draft(recipient, row)
    if draft is None:
        _retry(row, now)
        return None
    # Keep a ledger failure local to its savepoint so we can still record a
    # bounded pre-send retry. No actor or borrower IDs belong on this ledger.
    async with db.begin_nested():
        ledger = await outbox.record(
            db,
            channel="email",
            status="sending",
            context=outbox.LEAD_ALERT_CONTEXT,
            draft=draft,
            provider="ses",
        )
    if ledger is None:
        _retry(row, now)
        return None
    return _Attempt(identifier, row.email_attempts, ledger.id, draft)


async def _send(draft: outbox.Draft) -> ses_client.SesSendResult:
    try:
        return await asyncio.to_thread(
            ses_client.send_email,
            to_email=draft.to,
            subject=draft.subject,
            body_text=draft.body_text,
            body_html=draft.body_html,
            single_attempt=True,
            include_social_footer=False,
        )
    except Exception:
        return ses_client.SesSendResult(False, None, "delivery_unconfirmed")


async def _finish(
    db: AsyncSession,
    row: LeadAlertDelivery,
    ledger: MessageSend,
    result: ses_client.SesSendResult,
    now: datetime,
) -> None:
    if result.ok and result.message_id:
        row.email_state = "sent"
        row.emailed_at = now
        ledger.status = "sent"
        ledger.provider_message_id = result.message_id
        if row.notification_id:
            notice = await db.scalar(
                select(Notification)
                .where(
                    Notification.id == row.notification_id,
                    Notification.recipient_user_id == row.user_id,
                )
                .with_for_update()
            )
            if notice:
                notice.emailed_at = now
                if "email" not in notice.channels:
                    notice.channels = [*notice.channels, "email"]
    elif (
        not result.ok
        and not result.message_id
        and result.detail in {"not_configured", "ses_rejected"}
    ):
        _retry(row, now)
        ledger.status, ledger.failed_at, ledger.detail = "failed", now, result.detail
    else:
        row.email_state = "unconfirmed"
        ledger.status, ledger.detail = "uncertain", "delivery_unconfirmed"


async def _daily_draft(db: AsyncSession, row: LeadAlertDelivery, aggregate: outbox.Draft) -> outbox.Draft:
    from app.services import lead_alerts, lead_digest

    # Resolve only the exact period captured by the producer, even on a later
    # retry or after a preference edit. Older message formats stay aggregate.
    origin = get_settings().frontend_app_url.removesuffix("/")
    report = _daily_report(row.body)
    if (origin != lead_digest.STAFF_ORIGIN or not report or not _valid_content(row)
            or not re.fullmatch(r"daily:\d{4}-\d{2}-\d{2}", row.event_key)):
        return aggregate
    try:
        day = date.fromisoformat(row.event_key[6:])
    except ValueError:
        return aggregate
    for cutoff in (18, 0):
        _, start, end = lead_alerts.report_window(day, cutoff)
        if report["window"] != lead_alerts.window_label(start, end):
            continue
        created = row.created_at
        if not created.tzinfo:
            created = created.replace(tzinfo=UTC)
        if not end <= created < end + timedelta(days=2):
            return aggregate
        total = sum(int(report[key]) for key in ("files", "contacts", "applications"))
        rows = await lead_digest.daily_rows(db, start, end, owner_id=row.user_id)
        older = await lead_digest.older_pending(db, owner_id=row.user_id, start=start)
        details = lead_digest.render(rows, origin, total, now=_now(), older=older)
        return _draft(aggregate.to, row, details) or aggregate
    return aggregate


async def _handoff(db: AsyncSession, attempt: _Attempt) -> None:
    row = await db.get(LeadAlertDelivery, attempt.delivery_id, with_for_update=True)
    ledger = await db.get(MessageSend, attempt.ledger_id, with_for_update=True)
    if not ledger or ledger.status != "sending":
        return
    # The first transaction committed before SES. Recheck eligibility under
    # the user, preference and suppression locks immediately before handoff.
    if (
        not row
        or row.email_state != "sending"
        or row.emailed_at
        or row.email_attempts != attempt.number
    ):
        ledger.status, ledger.detail = "blocked", "claim_inactive"
        return
    if await _recipient(db, row, handoff=True) != attempt.draft.to:
        row.email_state = "skipped"
        ledger.status, ledger.detail = "blocked", "recipient_ineligible"
        return
    # Keep named details out of the durable notification, push and audit copy.
    draft = attempt.draft
    if row.kind == "daily":
        try:
            async with db.begin_nested():
                draft = await _daily_draft(db, row, draft)
        except Exception as exc:
            log.warning("Daily report using aggregate only error=%s", type(exc).__name__)
    result = await _send(draft)
    await _finish(db, row, ledger, result, _now())


async def drain_lead_alert_mail() -> None:
    """Claim a bounded batch, isolating each delivery and its result."""
    if get_settings().app_env.lower() != "production":
        return
    now = _now()
    async with SessionLocal.begin() as db:
        await _recover_stale(db, now)
        identifiers = list(
            await db.scalars(
                select(LeadAlertDelivery.id)
                .where(_due(now))
                .order_by(LeadAlertDelivery.created_at, LeadAlertDelivery.id)
                .limit(100)
            )
        )
    for identifier in identifiers:
        try:
            with request_context.bind(
                request_id=identifier.hex, actor_label="cron", job="lead_activity_mail"
            ):
                async with SessionLocal.begin() as db:
                    attempt = await _claim(db, identifier, _now())
                if attempt:
                    async with SessionLocal.begin() as db:
                        await _handoff(db, attempt)
        except Exception as exc:
            # A result commit failure leaves the original durable claim closed.
            log.warning("lead alert delayed id=%s error=%s", identifier, type(exc).__name__)
