"""File-specific email conversations. Enrollment is separate from staff notifications."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import SessionLocal
from app.dealer_os.models import DealerRepInboxMessage
from app.enums import Role
from app.models.activity import Activity
from app.models.app_settings import AppSettings
from app.models.application_profile import ApplicationProfile as Profile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.email_marketing import MarketingEnrollment, MarketingSubscriber
from app.models.email_message import EmailMessage
from app.models.message_send import MessageSend
from app.models.pipeline_follow_up import PipelineFollowUp as Follow
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.sms_message import SmsMessage
from app.models.user import User
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.schemas.phone import normalize as normalize_phone
from app.services import (
    application_programs,
    blueprint_verification,
    email_marketing,
    email_marketing_delivery,
    pipeline_email,
    resource_assessments,
    working_capital_alerts,
)
from app.services.blueprint_pdf import DEFAULT_BRANDING
from app.services.email import ses_client
from app.services.messaging import outbox
from app.services.pipeline_intake import PROGRAM
from app.services.prospect_outreach import _lock_suppression_addresses, normalize_email, valid_email

log = logging.getLogger(__name__)
CONTEXT = "pipeline_follow_up"
OPTOUT = "The client stopped follow-up emails."
REVIEWED = "Staff already reviewed this request."
STOPPED = "Stopped by staff."
UNCERTAIN = (
    "Delivery could not be confirmed. Check the message history before contacting the client."
)
FAILED = "Email delivery failed. Check the address and message history."
CONTACT = "Contact was recorded on this file."
CLOSED = "The file is closed, funded, archived or no longer in this program."
DELAY = timedelta(minutes=15)


def now_utc():
    return datetime.now(UTC)


def active():
    settings = get_settings()
    return (
        settings.app_env.lower() == "production"
        and settings.pipeline_client_followup_enabled
        and settings.email_marketing_enabled
    )


def address_key(email):
    return hashlib.sha256(normalize_email(email).encode()).hexdigest()


async def enroll(db, intake_id, email, *, first_at=None):
    """Called only for a new public request or an explicitly authorized intake."""
    if not active() or not valid_email(email):
        return False
    now = now_utc()
    await db.execute(
        insert(Follow)
        .values(
            id=uuid4(),
            intake_id=intake_id,
            address_key=address_key(email),
            created_at=now,
            status="scheduled",
            next_at=first_at or now + DELAY,
        )
        .on_conflict_do_nothing(index_elements=[Follow.intake_id])
    )
    return True


async def owns_welcome(db, email):
    """Do not send the old social welcome in parallel with the file conversation."""
    return bool(
        await db.scalar(
            select(Follow.id)
            .where(
                Follow.address_key == address_key(email),
                or_(
                    Follow.status.in_(("scheduled", "sending")),
                    Follow.opted_out_at.is_not(None),
                    Follow.created_at >= now_utc() - timedelta(days=7),
                ),
            )
            .limit(1)
        )
    )


def stop_token(identifier: UUID) -> str:
    # Dedicated random sequence ID, unrelated to the file's access credentials.
    signature = hmac.new(
        resource_assessments._secret(), b"stop-pipeline-v1:" + identifier.bytes, hashlib.sha256
    ).hexdigest()
    return identifier.hex + "." + signature


def verify_token(token):
    try:
        identifier = UUID(hex=token.split(".", 1)[0])
        if hmac.compare_digest(stop_token(identifier).encode(), token.encode()):
            return identifier
    except (ValueError, AttributeError):
        pass
    raise HTTPException(404, "Invalid follow-up link.")


def halt(seq, reason, *, status="stopped"):
    seq.status, seq.reason, seq.next_at = status, reason, None


async def opt_out(db, token):
    identifier = verify_token(token)
    row = await db.get(Follow, identifier)
    if not row:
        raise HTTPException(404, "Invalid follow-up link.")
    # Stop this address's follow-ups, without changing access to transactional notices.
    await db.execute(
        update(Follow)
        .where(Follow.address_key == row.address_key, Follow.opted_out_at.is_(None))
        .values(opted_out_at=now_utc(), status="stopped", reason=OPTOUT, next_at=None)
    )
    await db.commit()


@dataclass
class Case:
    intake: Intake
    profile: Profile
    client: Client
    kind: str
    review: Review | None
    alert: Alert | None
    open: bool

    @property
    def email(self):
        return normalize_email(self.intake.email)

    @property
    def reference(self):
        return "QC-I-" + self.intake.id.hex[:8].upper()

    @property
    def locale(self):
        return "es" if self.intake.preferred_language == "es" else "en"


async def load_case(db, intake_id):
    row = (
        await db.execute(
            select(Intake, Profile, Client)
            .join(Profile, Profile.intake_id == Intake.id)
            .join(Client, Client.id == Intake.client_id)
            .where(
                Intake.id == intake_id,
                Intake.source_kind == "public_form",
                Profile.dealer_id.is_(None),
                Intake.referral_source.in_((PROGRAM, "capital_blueprint")),
            )
        )
    ).one_or_none()
    if not row:
        return None
    intake, profile, client = row
    open_file = bool(
        await db.scalar(
            select(Intake.id)
            .join(Profile, Profile.intake_id == Intake.id)
            .join(Bucket, Bucket.id == Intake.bucket_id)
            .where(Intake.id == intake.id, *working_capital_alerts._open_file())
        )
    )
    review = alert = None
    if intake.referral_source == PROGRAM:
        review = await db.scalar(select(Review).where(Review.profile_id == profile.id))
        if not review or (review.consent or {}).get("disclosure") != "working-capital-contact-v1":
            return None
        kind = "working_capital"
    else:
        if (intake.intake_state or {}).get("experience_mode") != "blueprint":
            open_file = False
        alert = await db.scalar(
            select(Alert)
            .where(Alert.intake_id == intake_id)
            .order_by(Alert.kind == "playbook_signup")
            .limit(1)
        )
        kind = (
            "playbook_completed"
            if alert and alert.kind == "playbook_completed"
            else "playbook_signup"
        )
    return Case(intake, profile, client, kind, review, alert, open_file)


async def _contacted(db, case):
    i = case.intake
    # Check metadata only. A direct inbox or WhatsApp conversation outside QC
    # can also be recorded by staff using the stop control.
    return any(
        (
            await db.execute(
                select(
                    select(EmailMessage.id)
                    .where(
                        EmailMessage.direction == "inbound",
                        func.lower(EmailMessage.from_email) == case.email,
                        func.lower(EmailMessage.mailbox)
                        == normalize_email(get_settings().primary_super_admin_email),
                        func.coalesce(EmailMessage.received_at, EmailMessage.created_at)
                        >= i.created_at,
                    )
                    .exists(),
                    select(SmsMessage.id)
                    .where(
                        SmsMessage.created_at >= i.created_at,
                        or_(SmsMessage.intake_id == i.id, SmsMessage.client_id == i.client_id),
                        or_(
                            SmsMessage.direction == "inbound",
                            and_(
                                SmsMessage.direction == "outbound",
                                SmsMessage.portal_message_id.is_not(None),
                                SmsMessage.phone_e164 == normalize_phone(i.phone),
                                SmsMessage.status.in_(("sent", "delivered")),
                            ),
                        ),
                    )
                    .exists(),
                    select(DealerRepInboxMessage.id)
                    .where(
                        DealerRepInboxMessage.profile_id == case.profile.id,
                        DealerRepInboxMessage.created_at >= i.created_at,
                        or_(
                            and_(
                                DealerRepInboxMessage.direction == "inbound",
                                func.lower(DealerRepInboxMessage.sender) == case.email,
                            ),
                            and_(
                                DealerRepInboxMessage.direction == "outbound",
                                DealerRepInboxMessage.owner_user_id.is_not(None),
                                DealerRepInboxMessage.delivery_status.in_(("sent", "delivered")),
                                func.lower(DealerRepInboxMessage.recipient) == case.email,
                            ),
                        ),
                    )
                    .exists(),
                    select(MessageSend.id)
                    .where(
                        MessageSend.intake_id == i.id,
                        MessageSend.created_at >= i.created_at,
                        MessageSend.actor_user_id.is_not(None),
                        func.lower(MessageSend.to_email) == case.email,
                        MessageSend.context != CONTEXT,
                        MessageSend.status.in_(("sent", "delivered")),
                    )
                    .exists(),
                )
            )
        ).one()
    )


async def reason(db, case, seq=None):
    if not case or not case.open:
        return CLOSED
    i, client, email = case.intake, case.client, case.email
    if (
        not valid_email(email)
        or len(email) > 254
        or normalize_email(client.email) != email
        or (seq and seq.address_key != address_key(email))
        or (case.profile.client_id and case.profile.client_id != client.id)
    ):
        return "The contact address has changed or does not match this file."
    if (
        email == normalize_email(get_settings().primary_super_admin_email)
        or email.endswith(
            (
                "@qualifiedcommercial.com",
                "@unielogics.com",
                "@example.com",
                "@example.org",
                ".invalid",
                ".test",
            )
        )
        or await db.scalar(
            select(User.id)
            .where(
                func.lower(User.email) == email,
                User.role.in_(
                    (
                        Role.SUPER_ADMIN,
                        Role.LOAN_EXEC,
                        Role.REGIONAL_MANAGER,
                        Role.FIELD_REP,
                    )
                ),
            )
            .limit(1)
        )
    ):
        return "Internal and test accounts do not receive client follow-ups."
    if case.review:
        if case.review.status != "received":
            return REVIEWED
        if (case.review.consent or {}).get("email") is not True or normalize_email(
            case.review.applicant_data.get("email")
        ) != email:
            return "Email consent is missing for this request."
    else:
        if case.alert and case.alert.acknowledged_at:
            return REVIEWED
        if (
            not case.alert
            or ((i.intake_state or {}).get("legal_acceptance") or {}).get("email_marketing_consent")
            is not True
        ):
            return "The client did not opt in to Playbook emails."
        if blueprint_verification.mobile(i) and not blueprint_verification.confirmed(i, "email"):
            return "Email verification is required."
        enrollment = await db.scalar(
            select(MarketingEnrollment.id)
            .join(MarketingSubscriber)
            .where(
                MarketingEnrollment.intake_id == i.id,
                MarketingEnrollment.source == "capital_blueprint",
                MarketingSubscriber.email == email,
                MarketingSubscriber.unsubscribed_at.is_(None),
            )
            .limit(1)
        )
        if not enrollment:
            return "No active Playbook email permission for this address."
        if await db.scalar(
            select(Intake.id)
            .where(
                func.lower(Intake.email) == email,
                Intake.created_at > i.created_at,
                Intake.archived_at.is_(None),
                Intake.referral_source == "small_business_loans",
                or_(
                    Intake.intake_state["experience_mode"]
                    .as_string()
                    .is_distinct_from("ultraflex_staged"),
                    Intake.intake_state["ultraflex_draft_progress"]["stage"]
                    .as_string()
                    .in_(("submitted", "enhanced")),
                ),
            )
            .limit(1)
        ):
            return "A later funding application was submitted."
    if (
        i.client_contact_suppressed
        or await db.scalar(select(email_marketing.contact_hold_reason(literal(email))))
        or (await application_programs.email_is_suppressed(db, client.id))
        or await db.scalar(
            select(MarketingSubscriber.id).where(
                MarketingSubscriber.email == email, MarketingSubscriber.unsubscribed_at.is_not(None)
            )
        )
    ):
        return "The client has a contact restriction or has unsubscribed."
    if await db.scalar(
        select(Follow.id)
        .where(Follow.address_key == address_key(email), Follow.opted_out_at.is_not(None))
        .limit(1)
    ):
        return OPTOUT
    if await _contacted(db, case):
        return CONTACT
    if await db.scalar(
        select(MessageSend.id)
        .where(
            MessageSend.intake_id == i.id,
            MessageSend.context == CONTEXT,
            MessageSend.status.in_(("bounced", "complained")),
        )
        .limit(1)
    ):
        return FAILED
    return None


def file_label(case):
    raw = " ".join((case.intake.business_name or "").split())
    # Never include applicant names, document names, private IDs or contact
    # details from free text in the external WhatsApp URL.
    if (
        raw
        and len(raw) <= 80
        and raw.casefold() != (case.intake.full_name or "").strip().casefold()
        and (
            re.fullmatch(r"[\w .,&'()’À-ÿ-]+", raw)
            and not re.search(r"\.\w|\d{5}|https?|www|[0-9a-f]{8}-", raw, re.I)
        )
    ):
        return raw
    if case.kind == "working_capital":
        return "Capital de trabajo" if case.locale == "es" else "Working Capital"
    return "Plan de financiamiento" if case.locale == "es" else "Funding Playbook"


async def phone(db):
    data = await db.scalar(select(AppSettings.data).limit(1))
    brand = (data or {}).get("blueprint_branding") or {}
    value = brand.get("support_phone", DEFAULT_BRANDING["support_phone"])
    number = re.sub(r"[ .()-]", "", str(value))
    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", number):
        raise ValueError("Invalid WhatsApp destination")
    return number[1:]


def compose(case, step, number, *, seq=None, kind=None):
    cfg = get_settings()
    base = cfg.public_api_url.rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.query
        or parsed.fragment
        or parsed.path
    ):
        raise ValueError("Invalid unsubscribe origin")
    label = file_label(case)
    message = (
        f"Hola, quisiera hablar con Qualified Commercial sobre mi expediente {label} ({case.reference})."
        if case.locale == "es"
        else f"Hi, I'd like to talk to Qualified Commercial about my file {label} ({case.reference})."
    )
    token = stop_token(seq.id) if seq else "preview"
    return pipeline_email.compose(
        kind=kind or case.kind,
        step=step,
        locale=case.locale,
        file_label=label,
        reference=case.reference,
        to_email=case.email if seq else "preview@example.com",
        reply_to=cfg.primary_super_admin_email.strip(),
        whatsapp_url=f"https://wa.me/{number}?text={quote(message, safe='')}",
        stop_url=f"{base}/api/v1/public/pipeline-follow-up/stop?token={token}",
        address=cfg.prospect_mailing_address,
    )


def as_utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def describe(db, intake_id, *, stop_by=None):
    seq = await db.scalar(
        select(Follow).where(Follow.intake_id == intake_id).with_for_update()
        if stop_by
        else select(Follow).where(Follow.intake_id == intake_id)
    )
    case = await load_case(db, intake_id)
    if not case:
        raise HTTPException(404, "File not eligible for client follow-up.")
    if stop_by and seq and seq.status in ("sending", "scheduled", "attention"):
        halt(seq, STOPPED)
        db.add(
            Activity(
                actor_id=stop_by.id,
                actor_label="underwriting",
                client_id=case.client.id,
                kind="pipeline_follow_up.stopped",
                summary="Client email follow-up stopped by staff",
                payload={"intake_id": str(intake_id)},
            )
        )
        await db.commit()
    status = seq.status if seq else "preview"
    note = seq.reason if seq else "This file is not enrolled."
    if status in ("preview", "scheduled", "sending"):
        blocked = await reason(db, case, seq)
        if blocked:
            status, note = "ineligible", blocked
        elif not active():
            status, note = "preview", "Automatic follow-up is paused."
        elif status == "sending":
            status, note = "scheduled", "A message has been claimed for delivery."
    sent = {}
    for entry in await db.scalars(
        select(MessageSend)
        .where(MessageSend.context == CONTEXT, MessageSend.intake_id == intake_id)
        .order_by(MessageSend.created_at)
    ):
        if entry.status in ("bounced", "complained") and status not in ("stopped", "ineligible"):
            status, note = "attention", FAILED
        if entry.status in ("sent", "delivered", "bounced", "complained") and entry.template_key:
            kind, _, step = entry.template_key.partition(":")
            sent[step] = (kind, as_utc(entry.created_at))
    messages = []
    try:
        number = await phone(db)
        for step in (1, 2, 3):
            kind, stamp = sent.get(str(step), (case.kind, None))
            draft = compose(case, step, number, kind=kind)
            messages.append(
                dict(
                    step=step,
                    subject=draft.subject,
                    text=draft.body_text,
                    html=draft.body_html,
                    sent_at=stamp,
                )
            )
    except ValueError:
        status, note = "attention", "Please check the email and WhatsApp settings."
    return dict(
        status=status,
        reason=note,
        next_at=as_utc(seq.next_at) if seq and seq.next_at and status == "scheduled" else None,
        sent_count=seq.sent_count if seq else 0,
        reference=case.reference,
        locale=case.locale,
        emails=messages,
    )


def due(now):
    return Follow.status.in_(("scheduled", "sending")) & (Follow.next_at <= now)


async def _claim(db, identifier, now):
    seq = await db.scalar(
        select(Follow).where(Follow.id == identifier, due(now)).with_for_update(skip_locked=True)
    )
    if not seq:
        return None
    if seq.status == "sending":
        # A crashed worker may already have handed the message to SES.
        halt(seq, UNCERTAIN, status="attention")
        ledger = await db.get(MessageSend, seq.last_message_id) if seq.last_message_id else None
        if ledger and ledger.status == "sending":
            ledger.status, ledger.detail = "uncertain", "delivery_unconfirmed"
        return None
    if seq.sent_count >= 3 or now - as_utc(seq.created_at) > timedelta(days=14):
        halt(seq, "The follow-up window ended.", status="completed")
        return None
    case = await load_case(db, seq.intake_id)
    if not case:
        halt(seq, CLOSED)
        return None
    await _lock_suppression_addresses(db, [case.email])
    block = await reason(db, case, seq)
    if block:
        halt(seq, block, status="ineligible" if not seq.sent_count else "stopped")
        return None
    # One active conversation per address. Prefer the newest client request.
    other = await db.scalar(
        select(Follow.id)
        .where(
            Follow.address_key == seq.address_key,
            Follow.id != seq.id,
            Follow.status.in_(("scheduled", "sending")),
            or_(
                Follow.created_at > seq.created_at,
                (Follow.created_at == seq.created_at) & (Follow.id > seq.id),
            ),
        )
        .limit(1)
    )
    if other:
        halt(seq, "Another file is handling follow-up for this address.")
        return None
    latest = await db.scalar(
        select(func.max(MessageSend.created_at)).where(
            func.lower(MessageSend.to_email) == case.email,
            MessageSend.context.in_(
                (CONTEXT, "email_marketing", "resource_nurture", "blueprint_delivery")
            ),
            MessageSend.created_at > now - timedelta(hours=24),
            MessageSend.status.in_(("sent", "delivered", "sending", "uncertain")),
        )
    )
    if latest:
        seq.next_at = as_utc(latest) + timedelta(hours=24)
        seq.reason = "Spaced after another recent email."
        return None
    step = seq.sent_count + 1
    try:
        draft = compose(case, step, await phone(db), seq=seq)
    except ValueError:
        halt(seq, "Check the address and delivery settings.", status="attention")
        return None
    ledger = await outbox.record(
        db,
        channel="email",
        status="sending",
        context=CONTEXT,
        provider="ses",
        draft=draft,
        template_key=f"{case.kind}:{step}",
        subject=outbox.Subject(
            client_id=case.client.id, profile_id=case.profile.id, intake_id=seq.intake_id
        ),
    )
    if not ledger:
        halt(seq, "Unable to record this email.", status="attention")
        return None
    seq.status, seq.reason, seq.last_message_id = "sending", None, ledger.id
    seq.attempts += 1
    seq.next_at = now + timedelta(minutes=15)
    return ledger.id, draft


async def _handoff(db, identifier, ledger_id, draft):
    seq = await db.get(Follow, identifier, with_for_update=True)
    ledger = await db.get(MessageSend, ledger_id, with_for_update=True)
    if not ledger or ledger.status != "sending":
        return
    if not seq or seq.status != "sending" or seq.last_message_id != ledger_id:
        ledger.status, ledger.detail = "blocked", "claim_inactive"
        return
    await _lock_suppression_addresses(db, [draft.to])
    case = await load_case(db, seq.intake_id)
    block = await reason(db, case, seq)
    if block or not active() or not email_marketing_delivery.delivery_readiness()[0]:
        halt(seq, block or "Delivery is paused.")
        ledger.status, ledger.detail = "blocked", "claim_inactive"
        return
    # A Playbook may have completed between reservation and handoff.
    if draft != compose(case, seq.sent_count + 1, await phone(db), seq=seq):
        ledger.status, ledger.detail = "blocked", "file_changed"
        seq.status, seq.next_at = "scheduled", now_utc() + timedelta(minutes=1)
        return
    result = await asyncio.to_thread(
        ses_client.send_raw_email,
        to_emails=[draft.to],
        subject=draft.subject,
        body_text=draft.body_text,
        body_html=draft.body_html,
        source_name=draft.from_name,
        reply_to=draft.reply_to,
        headers=draft.headers,
        single_attempt=True,
        include_social_footer=False,
    )
    now = now_utc()
    if result.ok and result.message_id:
        ledger.provider_message_id, ledger.status = result.message_id, "sent"
        seq.sent_count += 1
        seq.attempts = 0
        if seq.sent_count == 3:
            seq.status, seq.next_at = "completed", None
        else:
            seq.status = "scheduled"
            seq.next_at = now + timedelta(days=2 if seq.sent_count == 1 else 3)
    elif (
        not result.ok
        and not result.message_id
        and result.detail in ("throttled", "ses_rejected", "not_configured")
    ):
        ledger.status, ledger.detail, ledger.failed_at = "failed", result.detail, now
        if result.detail == "throttled" and seq.attempts < 4:
            seq.status, seq.next_at = "scheduled", now + timedelta(minutes=15 * seq.attempts)
            seq.reason = "Provider busy. Retry scheduled."
        else:
            halt(seq, FAILED, status="attention")
    else:
        ledger.status, ledger.detail = "uncertain", "delivery_unconfirmed"
        halt(seq, UNCERTAIN, status="attention")


async def drain():
    if not active() or not email_marketing_delivery.delivery_readiness()[0]:
        return
    async with SessionLocal() as db:
        ids = list(
            await db.scalars(
                select(Follow.id).where(due(now_utc())).order_by(Follow.next_at).limit(50)
            )
        )
    for identifier in ids:
        try:
            async with SessionLocal.begin() as db:
                attempt = await _claim(db, identifier, now_utc())
            if attempt:
                async with SessionLocal.begin() as db:
                    await _handoff(db, identifier, *attempt)
        except Exception as exc:
            log.warning("Pipeline follow-up delayed id=%s cause=%s", identifier, type(exc).__name__)
