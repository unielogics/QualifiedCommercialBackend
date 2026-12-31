"""Verified intake binding, consent evidence, ownership and application lifecycle."""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.config import get_settings
from app.dealer_os.models import DealerRepContact
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.concierge import Conversation, Event
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.services.ai import agent_settings, working_hours
from app.services.communication_scope import canonical_phone, phone_identity_sql
from app.services.concierge.channels import BUSINESS_LINE, Channels
from app.services.sms import is_opted_out
from app.services.ultraflex_verification import digest

PROGRAM = "ultraflex"
DISCLOSURE = "uf-assist-v1"
SLA = timedelta(seconds=120)
INACTIVITY = timedelta(hours=24)
ACTIVE = ("pending", "reserved", "draft", "dead_letter")


def utc(stamp):
    return stamp.replace(tzinfo=stamp.tzinfo or UTC) if stamp else None


def key(phone):
    return digest("concierge-identity", canonical_phone(phone))


def scope(draft):
    return digest("contact-ui", draft.id, draft.email, draft.phone)


def coverage(rules, now):
    return working_hours.is_within_window(rules, now)


async def deadline(db, now):
    rules = await agent_settings.load_firm_communication_rules(db)
    # Count only staffed seconds, including across weekends and clock changes.
    if coverage(rules, now) and coverage(rules, now + SLA):
        return now + SLA
    step = now.replace(second=0, microsecond=0)
    remaining = SLA
    for _ in range(8 * 1440):
        end = step + timedelta(minutes=1)
        if coverage(rules, step):
            remaining -= end - max(step, now)
            if remaining <= timedelta(0):
                return end + remaining
        step = end
    return None


def files():
    return (
        select(Conversation, Draft, Intake)
        .join(Draft, Draft.intake_id == Conversation.intake_id)
        .join(Intake, Intake.id == Draft.intake_id)
        .join(Bucket, Bucket.id == Draft.bucket_id)
        .join(ApplicationProfile, ApplicationProfile.id == Draft.profile_id)
        .where(
            Conversation.program == PROGRAM,
            Intake.archived_at.is_(None),
            Bucket.archived_at.is_(None),
            Intake.bucket_id == Draft.bucket_id,
            ApplicationProfile.intake_id == Intake.id,
            ApplicationProfile.dealer_id.is_(None),
            ApplicationProfile.primary_bucket_id == Draft.bucket_id,
            ApplicationProfile.client_id == Intake.client_id,
            Intake.bucket_upload_link_id == Draft.room_link_id,
            Draft.room_link_id.is_not(None),
            Draft.pin_configured_at.is_not(None),
        )
    )


async def file_for(db, intake_id, *, lock=False):
    query = files().where(Conversation.intake_id == intake_id)
    if lock:
        query = query.with_for_update(of=[Draft, Conversation]).execution_options(
            populate_existing=True
        )
    return (await db.execute(query)).one_or_none()


async def unique_identity(db, draft, intake):
    phone = canonical_phone(draft.phone)
    if (
        not phone
        or phone == BUSINESS_LINE
        or not draft.sms_verified_at
        or phone != canonical_phone(intake.phone)
        or not intake.client_id
        or intake.client_contact_suppressed
    ):
        return False
    # Treat a rep / alternate client / shared number as ambiguous. Never choose the latest.
    clients = (
        await db.scalars(
            select(Client.id).where(phone_identity_sql(Client.phone) == phone).limit(2)
        )
    ).all()
    if clients != [intake.client_id]:
        return False
    if await db.scalar(
        select(DealerRepContact.id)
        .where(phone_identity_sql(DealerRepContact.phone_e164) == phone)
        .limit(1)
    ):
        return False
    return not await db.scalar(
        select(Draft.id)
        .join(Intake, Intake.id == Draft.intake_id)
        .where(
            Draft.id != draft.id,
            Draft.phone == draft.phone,
            Intake.archived_at.is_(None),
            Draft.sms_verified_at.is_not(None),
        )
        .limit(1)
    )


async def blocked(db, row, draft, intake):
    from app.services.concierge import response
    from app.services.file_clients import NO_DIRECT_CONTACT

    return bool(
        (row and (row.recipient_key != key(draft.phone) or row.status == "suppressed"))
        or not await unique_identity(db, draft, intake)
        or (
            response.enabled()
            and await db.scalar(
                select(Client.contact_permission).where(Client.id == intake.client_id)
            )
            == NO_DIRECT_CONTACT
        )
        or await is_opted_out(db, canonical_phone(draft.phone))
    )


def record(db, row, kind, now, *, actor=None, dedupe=None, disclosure=None):
    row.version += 1
    row.last_action, row.last_action_at = kind, now
    event = Event(
        intake_id=row.intake_id,
        at=now,
        kind=kind,
        actor_id=actor,
        dedupe=dedupe or f"{kind}:{row.version}",
        locale=row.locale,
        disclosure=disclosure,
        sms=row.sms,
        whatsapp=row.whatsapp,
    )
    db.add(event)
    return event


async def cancel(db, row):
    await db.execute(
        update(Event)
        .where(Event.intake_id == row.intake_id, Event.state.in_(ACTIVE))
        .values(state="cancelled", next_at=None)
    )
    row.suggestion, row.ai_assisted = None, False


async def stop(db, row, now, *, submitted=False):
    await cancel(db, row)
    from app.services.concierge import response, whatsapp_reminder

    if row.whatsapp:
        await whatsapp_reminder.revoke(db, row, now)
    await response.pause(db, row, now, revoked=not submitted)
    row.idle_at = row.due_at = None
    row.callback_requested, row.handoff = False, True
    if submitted:
        row.status = "closed"
        record(db, row, "submitted", now)
    else:
        row.sms = row.whatsapp = False
        row.status = "suppressed"
        record(db, row, "suppressed", now, disclosure=DISCLOSURE)


async def suppress_phone(db, phone):
    # The existing global SMS suppression table remains authoritative even without enrollment.
    if not await db.scalar(select(Conversation.intake_id).limit(1)):
        return
    rows = (
        await db.scalars(
            select(Conversation)
            .where(Conversation.recipient_key == key(phone), Conversation.status != "suppressed")
            .order_by(Conversation.intake_id)
            .with_for_update()
        )
    ).all()
    for row in rows:
        await stop(db, row, datetime.now(UTC))


async def enqueue(db, row, kind, now, *, dedupe=None, channels=None, inbound_channel=None):
    channels = channels or Channels()
    event = record(db, row, kind, now, dedupe=dedupe)
    # Only the authenticated inbound handler can bind a reply channel.
    if kind == "inbound":
        event.channel = inbound_channel
    route = await channels.route(db, row, event, now)
    if kind != "inbound":
        event.channel = route
    allowed = (
        route and route == event.channel
        and not row.handoff
        and (kind != "inactive" or get_settings().concierge_reminders_approved)
    )
    event.state = "pending" if allowed else "draft"
    event.next_at = now if allowed else None
    row.status = event.state
    return event


async def preferences(db, row, payload, now, *, restricted=False):
    if (row.sms, row.whatsapp) == (payload.sms, payload.whatsapp):
        return
    await cancel(db, row)
    if row.whatsapp and (not payload.whatsapp or row.locale != payload.locale):
        from app.services.concierge import whatsapp_reminder

        await whatsapp_reminder.revoke(db, row, now)
    row.sms, row.whatsapp, row.locale = payload.sms, payload.whatsapp, payload.locale
    record(db, row, "preferences", now, disclosure=DISCLOSURE)
    if restricted:
        row.idle_at = row.due_at = None
        return
    if not (row.sms or row.whatsapp):
        if not row.callback_requested:
            from app.services.concierge import response

            await response.pause(db, row, now, revoked=True)
        row.idle_at = None
        if not row.callback_requested:
            row.due_at = None
            row.status = "closed"
        return
    row.idle_at = now + INACTIVITY
    if row.started_at is None:
        row.started_at = now
        row.due_at = await deadline(db, now)
    # A new checkbox or a revoked/re-granted channel never creates a second welcome.
    if not await db.scalar(
        select(Event.id).where(Event.intake_id == row.intake_id, Event.dedupe == "welcome")
    ):
        await enqueue(db, row, "welcome", now, dedupe="welcome")
    else:
        row.status = "paused" if row.handoff else "draft"


async def request_callback(db, row, now):
    if row.callback_requested:
        return
    if row.callback_at and await db.scalar(
        select(Event.id)
        .where(
            Event.intake_id == row.intake_id,
            Event.kind == "callback_done",
            Event.at > now - timedelta(hours=1),
        )
        .limit(1)
    ):
        raise HTTPException(429, "A callback was recently recorded.")
    await cancel(db, row)
    row.handoff = row.callback_requested = True
    row.status, row.intent = "paused", "callback"
    row.started_at = row.started_at or now
    row.due_at = row.due_at or await deadline(db, now)
    row.escalated = False
    record(db, row, "callback_requested", now)


async def saved(db, draft, intake, now):
    if not draft.pin_configured_at or not get_settings().concierge_enabled:
        return
    row = await db.scalar(
        select(Conversation).where(Conversation.intake_id == intake.id).with_for_update()
    )
    if not row or row.status in ("closed", "suppressed"):
        return
    if draft.submitted_at:
        await stop(db, row, now, submitted=True)
        return
    if (intake.intake_state or {}).get("ultraflex_application", {}).get("enhanced_program"):
        await cancel(db, row)
        row.status, row.handoff, row.idle_at = "review", True, None
        record(db, row, "review", now)
        return
    if row.whatsapp and (row.inactive or (row.idle_at and utc(row.idle_at) <= now)):
        # Returning after abandonment cancels even an off-hours check-in that
        # has not reached the dispatch queue. Earlier inbound consent remains.
        from app.services.concierge import whatsapp_reminder

        await whatsapp_reminder.revoke(db, row, now)
    if row.inactive:
        await cancel(db, row)
        row.inactive = False
        if row.intent == "resume" and not row.handoff:
            row.intent = "next"
        row.status = "paused" if row.handoff else "draft"
        record(db, row, "resumed", now)
    row.suggestion, row.ai_assisted = None, False
    from app.services.concierge import followup

    if row.sms or row.whatsapp or await followup.selections(db, row):
        row.idle_at = now + INACTIVITY


async def inbound(db, *, phone, to, client_id, provider, reference, intent, now):
    if (
        not get_settings().concierge_enabled
        or to != BUSINESS_LINE
        or not reference
        or not client_id
    ):
        return
    matches = (
        await db.execute(
            files()
            .where(
                Conversation.recipient_key == key(phone),
                Intake.client_id == client_id,
                Draft.submitted_at.is_(None),
                Conversation.sms.is_(True),
            )
            .limit(2)
            .with_for_update(of=Conversation)
        )
    ).all()
    if len(matches) != 1:
        return
    row, draft, intake = matches[0]
    if await blocked(db, row, draft, intake):
        return
    dedupe = digest("concierge-inbound", provider, reference)
    if await db.scalar(
        select(Event.id).where(Event.intake_id == row.intake_id, Event.dedupe == dedupe)
    ):
        row.duplicates += 1
        return
    from app.services.concierge import response, scoped_mcp

    if intent == "stop":
        from app.services.sms.optout import record_opt_out

        await record_opt_out(db, phone_e164=canonical_phone(phone), source="sms_reply")
        return
    if intent not in ("callback", "handoff", "sensitive", "status", "next", "resume"):
        intent = "handoff"

    async def apply_intent():
        await _record_inbound(db, row, intake, dedupe, now, intent)

    if response.enabled():
        await scoped_mcp.incoming(intent, apply_intent)
    else:
        await apply_intent()


async def _record_inbound(db, row, intake, dedupe, now, intent):
    await cancel(db, row)
    row.reply_at, row.intent = now, intent
    row.due_at = row.due_at or await deadline(db, now)
    row.escalated = False
    # Never auto-answer sensitive, ambiguous or human requests. Never send a reply on a different channel.
    row.handoff = row.handoff or intent not in ("status", "next", "resume") or row.whatsapp
    # A real reply ends the old inactivity period, including a queued check-in.
    row.inactive = False
    row.idle_at = None if row.handoff else now + INACTIVITY
    if intent == "callback":
        row.callback_requested = True
    await enqueue(db, row, "inbound", now, dedupe=dedupe, inbound_channel="sms")
    from app.services.concierge import response

    await response.ingest(db, intake, kind="inbound", reference=dedupe, now=now, conversation=row)
    if row.handoff:
        row.status = "paused"


async def lock_recipient(db, phone):
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            select(func.pg_advisory_xact_lock(1951, func.hashtext(canonical_phone(phone))))
        )
