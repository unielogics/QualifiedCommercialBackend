"""The one door every outbound email goes through.

Before this, eleven send paths recorded nothing at all and nine more recorded
that something went without recording what it said. There was no equivalent of
the SMS ledger, so "what did we send them?" had no answer.

The contract is the one `send_sms_checked` has kept since 0169: **a row either
way**. A refused, failed or blocked send is a row with a reason, not an absence.
An audit page whose only evidence is the successes is not an audit page.

Order matters here. The body is masked before it is encrypted and encrypted
before it is stored, and the row is written before the transport is called —
so a send that crashes mid-flight still leaves a record that it was attempted.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.models.message_send import MessageSend
from app.services.email.social_footer import with_social_footer
from app.services.email.user_inbox_sync import _encrypt_body
from app.services.messaging.redact import mask_all

log = logging.getLogger(__name__)
PERMISSION_REQUEST_CONTEXT = "marketing_permission"
CONNECTION_ALERT_CONTEXT = "plaid_connection_alert"
WORKING_CAPITAL_ALERT_CONTEXT = "working_capital_alert"
LEAD_ALERT_CONTEXT = "lead_activity_alert"


@dataclass
class SendOutcome:
    ok: bool
    detail: str
    message_id: str | None = None
    provider_thread_id: str | None = None
    #: The ledger row. None only if the ledger write itself failed, which never
    #: blocks the send.
    row: Any = None

    @property
    def error(self) -> str | None:
        return None if self.ok else self.detail


@dataclass
class Subject:
    """Who the message is about, and who on the desk owns it.

    Ownership is what the audit page filters on: an operator sees their own,
    a super admin sees everything. A message with no owner belongs to nobody
    and is shown to super admins alone.
    """

    owner_user_id: Any = None
    client_id: Any = None
    profile_id: Any = None
    dealer_id: Any = None
    loan_id: Any = None
    intake_id: Any = None
    prospect_id: Any = None
    contact_id: Any = None
    prospect_draft_id: Any = None

    def as_columns(self) -> dict[str, Any]:
        return {
            "owner_user_id": self.owner_user_id,
            "client_id": self.client_id,
            "profile_id": self.profile_id,
            "dealer_id": self.dealer_id,
            "loan_id": self.loan_id,
            "intake_id": self.intake_id,
            "prospect_id": self.prospect_id,
            "contact_id": self.contact_id,
            "prospect_draft_id": self.prospect_draft_id,
        }


@dataclass
class Draft:
    """What is about to be sent."""

    to: str
    subject: str
    body_text: str
    body_html: str | None = None
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    attachments: list[tuple] = field(default_factory=list)
    from_email: str | None = None
    from_name: str | None = None
    reply_to: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    artifact_locale: str = "en"
    #: Credentials this message carries — the token or PIN the caller just
    #: minted. Declared secrets are removed by exact match, which is the only
    #: layer that cannot miss.
    secrets: tuple = ()

    def with_social_footer(self) -> Draft:
        text, html = with_social_footer(self.body_text, self.body_html, self.artifact_locale, subject=self.subject)
        return replace(self, body_text=text, body_html=html)


async def record(
    db: AsyncSession,
    *,
    channel: str,
    status: str,
    draft: Draft | None = None,
    to_phone: str | None = None,
    context: str,
    template_key: str | None = None,
    provider: str = "",
    provider_message_id: str | None = None,
    detail: str = "",
    subject: Subject | None = None,
) -> MessageSend | None:
    """Write one ledger row. Never raises — a logging failure must not be the
    reason a message fails to send."""
    ctx = request_context.current()
    subj = subject or Subject()
    try:
        text_enc = html_enc = None
        provider_name = "fernet"
        masked = False
        row_subject = None
        cc = None
        attachments = None
        if draft is not None:
            (text, html), hits = mask_all(draft.body_text, draft.body_html, known=draft.secrets)
            masked = bool(hits)
            text_enc, provider_name = _encrypt_body(text)
            html_enc, _ = _encrypt_body(html)
            row_subject = (draft.subject or "")[:512]
            cc = list(draft.cc) or None
            attachments = [a[0] for a in draft.attachments] or None

        row = MessageSend(
            channel=channel,
            direction="outbound",
            context=(context or "")[:48],
            template_key=(template_key or None),
            artifact_locale=(
                draft.artifact_locale
                if draft is not None and draft.artifact_locale in {"en", "es"}
                else "en"
            ),
            to_email=(draft.to[:320] if draft else None),
            to_phone=to_phone,
            from_email=((draft.from_email or "")[:320] or None) if draft else None,
            reply_to_email=((draft.reply_to or "")[:320] or None) if draft else None,
            rfc_message_id=((draft.headers.get("Message-ID") or "")[:320] or None) if draft else None,
            cc_emails=cc,
            subject=row_subject,
            body_text_enc=text_enc,
            body_html_enc=html_enc,
            encryption_provider=provider_name,
            secrets_masked=masked,
            attachment_names=attachments,
            provider=provider[:24],
            provider_message_id=(provider_message_id or None),
            status=status,
            detail=(detail or "")[:500],
            actor_user_id=ctx.actor_user_id,
            actor_label=(ctx.actor_label or "system")[:24],
            request_id=ctx.request_id or None,
            job=(ctx.job or None),
            **_owned(subj, ctx),
        )
        db.add(row)
        await db.flush()
        return row
    except Exception:  # noqa: BLE001
        if context == LEAD_ALERT_CONTEXT:
            log.warning("Lead activity email ledger unavailable")
            return None
        log.exception(
            "message ledger write failed channel=%s status=%s context=%s — send outcome unaffected",
            channel, status, context,
        )
        return None


def _owned(subject: Subject, ctx) -> dict[str, Any]:
    """Ownership falls to the person who sent it; failing that, to whoever the
    subject file belongs to. Neither means nobody, and nobody means super
    admins only."""
    columns = subject.as_columns()
    if columns["owner_user_id"] is None and ctx.actor_label not in ("cron", "system", "public"):
        columns["owner_user_id"] = ctx.actor_user_id
    return columns


async def deliver_email(
    db: AsyncSession,
    draft: Draft,
    *,
    context: str,
    template_key: str | None = None,
    subject: Subject | None = None,
    sender_user_id: Any = None,
    recorded_row: MessageSend | None = None,
    durable_handoff: bool = False,
) -> SendOutcome:
    """Send one email and record it, whatever happens.

    `sender_user_id` routes through that person's connected Gmail when they
    have one, falling back to firm SES — the existing `send_as_user` behaviour.
    Without it the message goes from the firm address.
    """
    # Keep the original SES API selection for messages that were plain text.
    authored_html = bool(draft.body_html)
    # Permission requests deliberately contain only the recipient's choice.
    # The same context disables the firm transport's fallback signature.
    if context == PERMISSION_REQUEST_CONTEXT:
        if sender_user_id is not None or not draft.body_html:
            raise ValueError("Permission invitations require the firm's HTML email transport.")
    else:
        draft = draft.with_social_footer()
    to = (draft.to or "").strip()
    if not to or "@" not in to:
        row = recorded_row
        if row is None:
            row = await record(
                db, channel="email", status="blocked", draft=draft, context=context,
                template_key=template_key, detail=f"bad recipient: {draft.to!r}", subject=subject,
            )
        else:
            row.status = "blocked"
            row.detail = f"bad recipient: {draft.to!r}"[:500]
            await db.flush()
        return SendOutcome(False, "bad recipient", row=row)

    # The row goes in first, so a transport that dies mid-call still leaves
    # evidence that we tried.
    row = recorded_row
    if row is None:
        row = await record(
            db,
            channel="email",
            status="sending" if durable_handoff else "queued",
            draft=draft,
            context=context,
            template_key=template_key, subject=subject,
        )
    elif row.status in {"sent", "delivered"}:
        return SendOutcome(
            True,
            row.detail or "already sent",
            row.provider_message_id,
            row=row,
        )
    elif durable_handoff and row.status in {"sending", "uncertain"}:
        return SendOutcome(
            False,
            "delivery outcome is uncertain; create a fresh audited resend attempt",
            row.provider_message_id,
            row=row,
        )
    elif durable_handoff and row.status != "queued":
        return SendOutcome(
            False,
            "delivery attempt is closed; create a fresh audited resend attempt",
            row.provider_message_id,
            row=row,
        )
    else:
        row.status = "sending" if durable_handoff else "queued"
        row.detail = (
            "provider handoff in progress" if durable_handoff else ""
        )
        await db.flush()

    if durable_handoff:
        if row is None:
            return SendOutcome(
                False,
                "durable delivery claim is unavailable",
                row=None,
            )
        # Commit the claim before provider handoff. If the process or the
        # result commit fails after acceptance, the durable `sending` state
        # blocks an automatic duplicate; an explicit resend creates a new row.
        await db.commit()

    provider, message_id, provider_thread_id, ok, detail = "ses", None, None, False, ""
    try:
        if sender_user_id is not None:
            from app.services.email.user_mailer import send_as_user

            send_kwargs = {
                "to_emails": [to],
                "subject": draft.subject,
                "body_text": draft.body_text,
                "body_html": draft.body_html,
                "cc_emails": list(draft.cc),
                "bcc_emails": list(draft.bcc),
                "attachments": list(draft.attachments),
            }
            if draft.headers:
                send_kwargs["headers"] = dict(draft.headers)
            result = await send_as_user(db, sender_user_id, **send_kwargs)
            ok, message_id, detail = result.ok, result.message_id, result.detail
            provider_thread_id = getattr(result, "provider_thread_id", None)
            # Name the transport that actually ran. A Gmail failure used to be
            # filed under "ses" — which SES had never been asked to send — so
            # the row showed "failed · ses" beside a googleapis.com error and
            # sent whoever was debugging it to the wrong provider.
            if detail == "sent_gmail":
                provider = "gmail"
            elif detail.startswith("gmail_send_failed"):
                provider = "gmail"
            else:
                provider = "ses"
        else:
            from app.services.email import ses_client

            if (
                draft.cc
                or draft.bcc
                or draft.attachments
                or authored_html
                or draft.from_email
                or draft.reply_to
                or draft.headers
            ):
                result = await _send_ses(context, ses_client.send_raw_email,
                    to_emails=[to],
                    subject=draft.subject,
                    body_text=draft.body_text,
                    body_html=draft.body_html,
                    cc_emails=list(draft.cc),
                    bcc_emails=list(draft.bcc),
                    attachments=list(draft.attachments),
                    source_email=draft.from_email,
                    source_name=draft.from_name,
                    reply_to=draft.reply_to,
                    headers=dict(draft.headers),
                )
            else:
                result = await _send_ses(context, ses_client.send_email,
                    to_email=to,
                    subject=draft.subject,
                    body_text=draft.body_text,
                    body_html=draft.body_html,
                    source_email=draft.from_email,
                    source_name=draft.from_name,
                    reply_to=draft.reply_to,
                )
            ok, message_id, detail = result.ok, result.message_id, result.detail
    except Exception as exc:  # noqa: BLE001
        log.exception("email send raised context=%s", context)
        ok, detail = False, f"send_failed: {exc}"

    if row is not None:
        row.provider = provider
        row.provider_message_id = message_id
        row.status = "sent" if ok else (
            "uncertain" if durable_handoff else "failed"
        )
        row.detail = (detail or "")[:500]
        if not ok:
            row.failed_at = datetime.now(UTC)
        await db.flush()
        if durable_handoff:
            await db.commit()
    return SendOutcome(ok, detail, message_id, provider_thread_id, row)


async def _send_ses(context: str, transport, **kwargs):
    # A resource campaign batch must not block the API event loop while the
    # synchronous SES SDK waits on the network. No session or ORM object enters
    # this thread; only the transport's plain email arguments do.
    if context == PERMISSION_REQUEST_CONTEXT:
        kwargs["include_social_footer"] = False
    if context in {"resource_nurture", "email_marketing", PERMISSION_REQUEST_CONTEXT}:
        return await asyncio.to_thread(transport, **kwargs)
    return transport(**kwargs)


#: SES event types mapped onto the ledger's vocabulary. `Send` and `Reject` are
#: about the API call, which the row already records, so they are ignored.
SES_EVENT_STATUS = {
    "Delivery": "delivered",
    "Bounce": "bounced",
    "Complaint": "complained",
    "Open": "opened",
}


def _is_permanent(event: str, detail: str) -> bool:
    """Is this feedback a reason to stop writing to the address?

    A complaint always is. A bounce only when SES calls it Permanent — a
    Transient bounce is a full mailbox or a server having a bad hour, and
    suppressing on one of those quietly loses an address that was fine.
    """
    if event == "Complaint":
        return True
    return event == "Bounce" and detail.split("/", 1)[0] == "Permanent"


async def mark_delivery(
    db: AsyncSession,
    *,
    provider_message_id: str,
    event: str,
    detail: str = "",
    recipients: list[str] | None = None,
) -> bool:
    """Advance a row on an SES event.

    Mirrors the SMS ledger's rule and extends it: events arrive out of order, so
    a late `Delivery` must not undo a `Bounce`. A bounce or complaint is
    terminal — it can only be learned after the fact and it is the truer answer.
    An open is a hint, not a state, so it dates the row without changing it.

    `recipients` comes off the SES event itself, which matters because not every
    outbound email has a ledger row: fifteen call sites reach ses_client
    directly and only this module records a send. Six delivery events in one day
    arrived for ids we had never stored. A delivery we cannot attribute is
    merely untracked, but a hard bounce we cannot attribute is an address we
    will keep writing to — so the address in the event is honoured even when the
    id means nothing to us.
    """
    status = SES_EVENT_STATUS.get(event)
    if not provider_message_id or not status:
        return False
    row = (
        await db.execute(
            select(MessageSend).where(
                MessageSend.provider_message_id == provider_message_id,
                MessageSend.direction == "outbound",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        if _is_permanent(event, detail) and recipients:
            from app.services.prospect_outreach import set_suppression

            for address in recipients:
                try:
                    await set_suppression(
                        db,
                        email=address,
                        reason="bounce" if event == "Bounce" else "complaint",
                        source="ses_event",
                        details={
                            "provider_message_id": provider_message_id,
                            "detail": detail,
                            "unledgered": True,
                        },
                    )
                except Exception:  # noqa: BLE001
                    # One malformed address must not drop the rest of the
                    # feedback, and the event is not retried.
                    log.exception("message ledger: suppression failed for %s", address)
            log.warning(
                "message ledger: %s for unledgered id %s — suppressed %s",
                event, provider_message_id, ", ".join(recipients),
            )
            await db.flush()
            return True
        # A delivery or open we cannot attribute costs nothing; an unactionable
        # bounce is still worth seeing, so neither is silent but only one is loud.
        log.info("message ledger: %s event for unknown id %s", event, provider_message_id)
        return False

    now = datetime.now(UTC)
    context = getattr(row, "context", "")
    lead_alert = context == LEAD_ALERT_CONTEXT
    admin_alert = context in {CONNECTION_ALERT_CONTEXT, WORKING_CAPITAL_ALERT_CONTEXT, LEAD_ALERT_CONTEXT}
    if context == WORKING_CAPITAL_ALERT_CONTEXT and row.request_id and status != "opened":
        # A late delivery must never reopen a bounced or complained receipt.
        from app.models.working_capital_alert import WorkingCapitalAlert

        try:
            identifier = UUID(row.request_id)
        except ValueError:
            identifier = None
        if identifier is not None:
            alert = await db.get(WorkingCapitalAlert, identifier, with_for_update=True)
            if alert and alert.email_state in {"sent", "delivered"}:
                if status == "delivered" and row.status not in {"bounced", "complained"}:
                    alert.email_state = "delivered"
                elif status in {"bounced", "complained"}:
                    alert.email_state = "failed"
                    alert.email_error = status
    if status == "opened":
        # Image-blocking makes an unopened message indistinguishable from an
        # unloaded pixel, so this never becomes the row's status.
        row.opened_at = row.opened_at or now
    elif status == "delivered":
        if row.status not in ("bounced", "complained"):
            row.status = "delivered"
            row.delivered_at = now
    else:
        row.status = status
        row.failed_at = now
        if detail:
            row.detail = status if admin_alert else detail[:500]
        if (lead_alert or context == CONNECTION_ALERT_CONTEXT) and row.request_id:
            # The worker binds the event UUID as its ledger request ID.
            # Keep emailed_at as the time SES accepted this now-failed send.
            from app.models.connection_event import ConnectionEvent

            try:
                event_id = UUID(row.request_id)
            except ValueError:
                event_id = None
            from app.models.lead_alerts import LeadAlertDelivery

            model = LeadAlertDelivery if lead_alert else ConnectionEvent
            receipt = await db.get(model, event_id) if event_id else None
            if receipt and receipt.email_state == "sent":
                receipt.email_state = "failed"
                if not lead_alert:
                    receipt.email_error = status
        # Delivery feedback is a global safety signal, not merely a status
        # badge on one send. Future prospect drafts must be blocked.
        #
        # One change against the original: a Transient bounce no longer
        # suppresses. A full mailbox is not a dead address. Resource nurture
        # is explicitly educational outreach too. Other client transactional
        # mail remains outside this outreach suppression rule.
        outreach = row.prospect_id is not None or getattr(row, "context", "") in {
            "resource_nurture", "email_marketing", "pipeline_follow_up", PERMISSION_REQUEST_CONTEXT,
        }
        if (outreach or admin_alert) and row.to_email and _is_permanent(event, detail):
            from app.services.prospect_outreach import set_suppression

            await set_suppression(
                db,
                email=row.to_email,
                reason="bounce" if status == "bounced" else "complaint",
                source="ses_event",
                details={
                    "message_send_id": str(row.id),
                    "prospect_id": str(row.prospect_id) if row.prospect_id else None,
                    "provider_message_id": provider_message_id,
                    "detail": status if admin_alert else detail,
                },
            )
    await db.flush()
    return True
