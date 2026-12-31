"""Read-only QC context for a verified, fresh 1951 inbound event.

Internal only. The webhook first verifies the WABA, destination, signature,
timestamp, deduplication and sender. A phone number is a lookup key only.
Never serialize this object into a prompt, HTTP response, log or outbox.
Re-read under the sender/file locks before dispatch and compare the binding.
Provider limits, live switches and sender opt-outs still apply independently.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload

from app.config import get_settings
from app.dealer_os.models import DealerRepContact
from app.dealer_os.services.client_room import link_is_usable
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketUploadLink
from app.models.client import Client
from app.models.concierge import Conversation, Event, ResponseLead, SocialPrincipal
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.services.ai import concierge_progress as program
from app.services.communication_scope import phone_identity_sql
from app.services.concierge import automatic_consent, state
from app.services.concierge.channels import BUSINESS_LINE
from app.services.concierge.social_inbound import Route
from app.services.contact_safety import is_retired_phone
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.sms import is_opted_out
from app.services.ultraflex_progress import PROGRESS_KEY, confirmed_applicant
from app.services.ultraflex_sessions import SESSION_TTL
from app.services.ultraflex_verification import digest


@dataclass(frozen=True, slots=True)
class WhatsAppContext:
    match: Literal["new", "verified", "unverified", "ambiguous", "blocked"] = "blocked"
    blocked: bool = True
    human_hold: bool = False
    verified: bool = False
    whatsapp: bool = False
    automation: bool = False
    # The WhatsApp disclosure grants inbound answers only. An SMS or email
    # reminder grant does not authorize a WhatsApp follow-up.
    reminder: Literal[False] = field(default=False, init=False)
    inactive: bool = False
    locale: Literal["en", "es"] | None = None
    stage: program.Stage | None = None
    next_step: program.Step | None = None
    first_name: str | None = field(default=None, repr=False)
    binding: str | None = field(default=None, repr=False)


async def _sender_hold(db, phone):
    """Honor previous YCloud opt-outs and handset takeover even without a file."""
    cfg = get_settings()
    asset = cfg.concierge_social_waba_id
    key = cfg.concierge_social_key.get_secret_value().encode()
    if len(key) < 32 or not re.fullmatch(r"[1-9][0-9]{0,19}", asset):
        if await db.scalar(
            select(SocialPrincipal.key).where(SocialPrincipal.channel == "whatsapp").limit(1)
        ):
            return WhatsAppContext()
        return None
    identity = Route("whatsapp", asset, key, b"", "", "", "", "review").identity(phone)
    principal = await db.get(SocialPrincipal, identity, populate_existing=True)
    if principal and (
        principal.channel != "whatsapp" or principal.paused or principal.suppressed
        or principal.intake_id or principal.linked_at
    ):
        return WhatsAppContext(human_hold=principal.paused)
    return None


async def _identity(db, phone):
    # Count before scoping. Filtering out other products, tenants, archived
    # files or unverified starts first could make a shared number look unique.
    if await db.scalar(
        select(DealerRepContact.id)
        .where(phone_identity_sql(DealerRepContact.phone_e164) == phone).limit(1)
    ):
        return WhatsAppContext(match="ambiguous")
    clients = (await db.execute(
        select(Client.id, Client.contact_permission, Client.broker_id)
        .where(phone_identity_sql(Client.phone) == phone).limit(2)
    )).all()
    intakes = (await db.scalars(
        select(Intake.id).where(phone_identity_sql(Intake.phone) == phone).limit(2)
    )).all()
    drafts = (await db.scalars(
        select(Draft.intake_id).where(phone_identity_sql(Draft.phone) == phone).limit(2)
    )).all()
    recipients = (await db.scalars(
        select(Conversation.intake_id).where(Conversation.recipient_key == state.key(phone)).limit(2)
    )).all()
    if not (clients or intakes or drafts or recipients):
        return WhatsAppContext(match="new", blocked=False)
    if any(len(rows) > 1 for rows in (clients, intakes, drafts, recipients)):
        return WhatsAppContext(match="ambiguous")
    if clients and (clients[0].contact_permission == NO_DIRECT_CONTACT or clients[0].broker_id):
        return WhatsAppContext()
    if not clients or not intakes or intakes != drafts or intakes != recipients:
        return WhatsAppContext(match="unverified")
    # Use the portal's exact non-dealer profile, room, bucket and intake joins.
    # Do not eager-load the business lookup, credentials or underwriting results.
    query = state.files().where(
        Conversation.intake_id == intakes[0],
        Conversation.recipient_key == state.key(phone),
        Draft.phone == phone[2:],
        Intake.client_id == clients[0].id,
        Intake.source_kind == "public_form",
        Intake.broker_id.is_(None),
        Intake.referral_partner_company_id.is_(None),
        ApplicationProfile.funding_category == ULTRAFLEX_PROGRAM_KEY,
    )
    return query


async def _match(db, phone):
    query = await _identity(db, phone)
    if isinstance(query, WhatsAppContext):
        return query
    query = query.options(
        raiseload("*"),
        load_only(
            Draft.email, Draft.phone, Draft.intake_id, Draft.bucket_id, Draft.profile_id,
            Draft.room_link_id, Draft.created_at, Draft.expires_at, Draft.session_expires_at,
            Draft.sms_verified_at, Draft.email_verified_at, Draft.pin_configured_at,
            Draft.submitted_at, Draft.revision, Draft.applicant_role, raiseload=True,
        ),
        load_only(
            Intake.phone, Intake.email, Intake.client_id, Intake.client_contact_suppressed,
            Intake.bucket_id, Intake.bucket_upload_link_id, Intake.delete_requested_at,
            Intake.archived_at, Intake.completed_at, Intake.status, Intake.outcome_status,
            Intake.promoted_loan_id, Intake.intake_state, raiseload=True,
        ),
    ).execution_options(populate_existing=True)
    return (await db.execute(query)).one_or_none() or WhatsAppContext()


async def matches_file(db, phone, intake_id):
    """Same collision and lineage checks as inbound, without loading customer fields."""
    query = await _identity(db, phone)
    if isinstance(query, WhatsAppContext):
        return False
    return (await db.execute(query.with_only_columns(Conversation.intake_id))).scalar_one_or_none() == intake_id


async def _held(db, row):
    if row.handoff or row.owner_id or row.callback_requested or row.status == "paused":
        return True
    lead = await db.get(ResponseLead, row.intake_id, populate_existing=True)
    return bool(lead and (
        lead.status != "open" or lead.owner_id or lead.mode == "callback"
        or lead.attempted_at or lead.connected_at or lead.submitted_at or lead.callback_requested_at
    ))


async def _preference(db, row, occurred):
    if not row.whatsapp or row.locale not in ("en", "es"):
        return False
    events = (await db.execute(
        select(Event.kind, Event.at, Event.disclosure, Event.actor_id, Event.whatsapp, Event.locale)
        .where(Event.intake_id == row.intake_id, Event.kind.in_(("preferences", "suppressed")))
        .order_by(Event.at.desc()).limit(2)
    )).all()
    if not events or (len(events) == 2 and events[0].at == events[1].at):
        return False
    event = events[0]
    return bool(
        event.kind == "preferences" and event.whatsapp and event.actor_id is None
        and event.disclosure == state.DISCLOSURE and event.locale == row.locale
        and state.utc(event.at) < occurred
    )


def _name(draft, intake):
    # Only the contact's own explicit applicant confirmation, never a business,
    # owner roster, address-book label, social profile or inferred name.
    applicant = confirmed_applicant(draft.verification)
    if not applicant or draft.applicant_role != "owner":
        return None
    first, last = applicant["first_name"], applicant["last_name"]
    if not (draft.full_name == intake.full_name == f"{first} {last}"):
        return None
    if not re.fullmatch(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{2,24}", first):
        return None
    return first


async def _resolve(db, phone, now, occurred):
    if await is_opted_out(db, phone):
        return WhatsAppContext()
    hold = await _sender_hold(db, phone)
    if hold:
        return hold
    match = await _match(db, phone)
    if isinstance(match, WhatsAppContext):
        return match
    row, draft, intake = match
    if await _held(db, row):
        return WhatsAppContext(human_hold=True)
    if (
        row.status not in ("draft", "accepted", "delivered")
        or draft.applicant_role == "representative"
        or draft.submitted_at or intake.completed_at or intake.delete_requested_at
        or intake.client_contact_suppressed or state.utc(draft.expires_at) <= now
    ):
        return WhatsAppContext()
    if not await _preference(db, row, occurred):
        return WhatsAppContext(match="unverified")
    grants = await automatic_consent.effective_grants(db, row, draft, intake, now)
    grant = grants.get("whatsapp")
    if not grant or grant.locale != row.locale or state.utc(grant.at) >= occurred:
        return WhatsAppContext(match="unverified", whatsapp=True)
    link = await verified_room(db, draft, now)
    if not link:
        return WhatsAppContext()
    saved = datetime.fromisoformat(intake.intake_state[PROGRESS_KEY]["last_saved_at"])
    if saved.utcoffset() is None or not state.utc(draft.created_at) <= saved <= now:
        return WhatsAppContext()
    inactive = now - saved >= state.INACTIVITY
    # No name, locale or checklist from a stale session, even on a unique match.
    if not (
        state.utc(draft.sms_verified_at) < occurred
        and state.utc(draft.pin_configured_at) < occurred
        and state.utc(link.passcode_set_by_client_at) < occurred
        and now < state.utc(draft.session_expires_at) <= occurred + SESSION_TTL
    ):
        return WhatsAppContext(match="unverified", inactive=inactive, whatsapp=True)
    # Load only the fields the existing server-side projection actually needs,
    # after verifying both grants and the private file lineage.
    await db.refresh(draft, ["business", "loan", "verification", "owners",
                             "middesk_prefill_id", "full_name"])
    await db.refresh(intake, ["full_name"])
    progress = await program.project(db, draft, intake, inactive=inactive)
    if progress.submitted or progress.review or progress.next_step in ("submitted", "review"):
        return WhatsAppContext()
    return WhatsAppContext(
        match="verified", blocked=False, verified=True, whatsapp=True, automation=True,
        inactive=progress.inactive, locale=grant.locale, stage=progress.stage,
        next_step=progress.next_step, first_name=_name(draft, intake),
        binding=digest(
            "whatsapp-context-v1", intake.id, draft.profile_id, draft.revision, row.version,
            grant.dedupe, state.utc(draft.session_expires_at).isoformat(), progress.next_step,
        ),
    )


async def verified_room(db, draft, now):
    """Check a non-revoked room without fetching its token or passcode."""
    link = (await db.execute(
        select(
            BucketUploadLink.status, BucketUploadLink.expires_at, BucketUploadLink.completed_at,
            BucketUploadLink.allow_multiple_sessions, BucketUploadLink.passcode_set_by_client_at,
        ).where(
            BucketUploadLink.id == draft.room_link_id, BucketUploadLink.bucket_id == draft.bucket_id
        )
    )).one_or_none()
    return link if (
        link and link.passcode_set_by_client_at and link_is_usable(link, now=now)
    ) else None


async def resolve_context(
    db: AsyncSession, phone_e164: str, *, now: datetime, occurred: datetime | None = None,
) -> WhatsAppContext:
    """No writes, no transport calls. Supply signed occurred at intake and on recheck.

    A new sender may receive only public conversation under the independent
    inbound policy. A verified result never authorizes a proactive message.
    """
    if occurred is None:
        occurred = now
    if (
        type(phone_e164) is not str
        or not re.fullmatch(r"\+1[2-9][0-9]{2}[2-9][0-9]{6}", phone_e164)
        or phone_e164 == BUSINESS_LINE or is_retired_phone(phone_e164)
        or not isinstance(now, datetime) or now.utcoffset() is None
        or not isinstance(occurred, datetime) or occurred.utcoffset() is None
        or occurred > now or now - occurred >= state.SLA
    ):
        return WhatsAppContext()
    try:
        # populate_existing would otherwise overwrite an unflushed takeover.
        # Call only from a clean transaction or after the caller's own flush.
        if db.new or db.dirty or db.deleted:
            return WhatsAppContext()
        with db.no_autoflush:
            return await _resolve(db, phone_e164, now, occurred)
    except Exception:
        # Stale, malformed and unavailable state must never become a new lead.
        # Driver errors may contain bound personal data. Do not log them.
        return WhatsAppContext()
