"""An explicitly requested suggestion, carried into a *new* protected UltraFlex draft.

Only the private, sender-restricted verifier may call stage after a fresh signed
request to prepare this exact choice. No HTTP ingestion, message body, contact
grant, lender call or send. The caller owns the transaction for every action.
"""

import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.models.application_profile import ApplicationProfile
from app.models.client import Client
from app.models.concierge import Conversation, DraftSuggestion, ResponseLead
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.sms_opt_out import SmsOptOut
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.schemas.ultraflex_draft import DraftLoan, SaveDraft
from app.services import ultraflex_sessions as sessions
from app.services import ultraflex_verification as verification
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone, phone_identity_sql
from app.services.concierge import draft_contact, draft_details, state, whatsapp_context
from app.services.concierge.channels import BUSINESS_LINE
from app.services.contact_safety import is_retired_phone
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.ultraflex_verification import digest

DISCLOSURE = "uf-draft-v1"
DETAILS_DISCLOSURE = draft_details.DISCLOSURE
TTL = timedelta(minutes=45)
PURPOSES = frozenset(
    ("expansion", "purchase_inventory", "equipment_technology", "marketing_campaign")
)
_DIGEST = re.compile("[a-f0-9]{64}")
_PENDING = ("pending", "reviewed")


def _phone(value):
    return (
        type(value) is str
        and re.fullmatch(r"\+1[2-9][0-9]{2}[2-9][0-9]{6}", value)
        and value != BUSINESS_LINE
        and not is_retired_phone(value)
    )


def _timestamp(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


async def prune(db, now):
    """Bounded expiry also removes abandoned requests that never acquired a file."""
    ids = (
        select(DraftSuggestion.recipient_key)
        .where(DraftSuggestion.expires_at <= now)
        .order_by(DraftSuggestion.expires_at)
        .limit(50)
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        delete(DraftSuggestion)
        .where(DraftSuggestion.recipient_key.in_(ids))
        .execution_options(synchronize_session=False)
    )


async def enrolled_available(db, *, phone_e164: str, now: datetime) -> bool:
    """Private preflight only. Nothing about a contact is returned or staged."""
    if not (get_settings().concierge_enabled and _phone(phone_e164) and _timestamp(now)):
        return False
    context = await whatsapp_context.resolve_context(db, phone_e164, occurred=now, now=now)
    if context.match != "ambiguous" or context.human_hold:
        return False
    if await db.scalar(
        select(DraftSuggestion.recipient_key).where(
            DraftSuggestion.recipient_key == state.key(phone_e164), DraftSuggestion.expires_at > now
        )
    ):
        return False
    return bool(await draft_contact.binding(db, phone_e164, now, "preflight"))


async def stage(
    db, *, phone_e164: str, purpose: str | None, event_key: str, occurred: datetime, now: datetime,
    enrolled_owner: bool = False, details: dict | None = None,
) -> bool:
    """An internal invocation attests to explicit request, sender enrollment and signature."""
    if not (
        get_settings().concierge_enabled
        and type(enrolled_owner) is bool
        and _phone(phone_e164)
        and (
            (type(purpose) is str and purpose in PURPOSES)
            or (purpose is None and details is not None)
        )
        and type(event_key) is str
        and _DIGEST.fullmatch(event_key)
        and _timestamp(occurred)
        and _timestamp(now)
        and occurred <= now < occurred + state.SLA
    ):
        return False
    if details is not None:
        if not enrolled_owner or not draft_details.valid(details, occurred):
            return False
        details = details.copy()
    await state.lock_recipient(db, phone_e164)
    context = await whatsapp_context.resolve_context(db, phone_e164, occurred=occurred, now=now)
    contact_binding = None
    if enrolled_owner:
        # The private caller has already compared the full enrolled sender
        # digest. A missing or changed contact cannot fall back to a new lead.
        if context.match != "ambiguous" or context.human_hold:
            return False
        contact_binding = await draft_contact.binding(
            db, phone_e164, occurred, event_key, lock=True
        )
        if not contact_binding:
            return False
    elif context.match != "new" or context.blocked or context.human_hold:
        return False
    key = state.key(phone_e164)
    encrypted = None
    if details is not None:
        encrypted = draft_details.seal(key, event_key, contact_binding, occurred, purpose, details)
    previous = await db.get(DraftSuggestion, key, with_for_update=True, populate_existing=True)
    if previous:
        if state.utc(previous.expires_at) > now or previous.event_key == event_key:
            return False
        await db.delete(previous)
        await db.flush()
    # The unique event and recipient constraints also cover competing workers.
    created = await db.scalar(
        insert(DraftSuggestion)
        .values(
            recipient_key=key,
            event_key=event_key,
            contact_binding=contact_binding,
            purpose=None if encrypted else purpose,
            encrypted_details=encrypted,
            status="pending",
            occurred_at=occurred,
            expires_at=occurred + TTL,
        )
        .on_conflict_do_nothing()
        .returning(DraftSuggestion.recipient_key)
    )
    return created == key


async def revoke(db, *, phone_e164: str, now: datetime) -> bool:
    """A stop or manual takeover also wins against a delayed, pre-file event."""
    if not _phone(phone_e164) or not _timestamp(now):
        return False
    await state.lock_recipient(db, phone_e164)
    key = state.key(phone_e164)
    item = await db.get(DraftSuggestion, key, with_for_update=True, populate_existing=True)
    if not item:
        item = DraftSuggestion(recipient_key=key, occurred_at=now)
        db.add(item)
    elif item.status in ("accepted", "dismissed"):
        if item.pilot_draft_id and not item.pilot_revoked_at:
            item.pilot_revoked_at = now
            await db.flush()
        return True
    item.status, item.decided_at, item.expires_at = "revoked", now, now + TTL
    item.purpose = item.review_id = item.review_binding = item.contact_binding = None
    item.encrypted_details = None
    await db.flush()
    return True


async def _lineage(db, draft, intake, phone, occurred):
    # Do not filter by product, archive or dealer before testing uniqueness.
    # The new direct application creates one client. A pre-existing client or
    # any other tenant, file or conversation must never inherit the suggestion.
    if await db.scalar(
        select(Draft.id)
        .where(Draft.id != draft.id, phone_identity_sql(Draft.phone) == phone)
        .limit(1)
    ):
        return False
    if await db.scalar(
        select(Intake.id)
        .where(
            Intake.id != intake.id,
            or_(Intake.client_id == intake.client_id, phone_identity_sql(Intake.phone) == phone),
        )
        .limit(1)
    ):
        return False
    if await db.scalar(
        select(Conversation.intake_id)
        .where(
            Conversation.intake_id != intake.id,
            Conversation.recipient_key == state.key(phone),
        )
        .limit(1)
    ):
        return False
    if await db.scalar(select(Loan.id).where(Loan.client_id == intake.client_id).limit(1)):
        return False
    profiles = (
        await db.execute(
            select(
                ApplicationProfile.id,
                ApplicationProfile.funding_category,
                ApplicationProfile.dealer_id,
            )
            .where(ApplicationProfile.client_id == intake.client_id)
            .limit(2)
        )
    ).all()
    if profiles != [(draft.profile_id, ULTRAFLEX_PROGRAM_KEY, None)]:
        return False
    client = (
        await db.execute(
            select(
                Client.created_at,
                Client.contact_permission,
                Client.broker_id,
                Client.user_id,
            ).where(Client.id == intake.client_id)
        )
    ).one_or_none()
    return bool(
        client
        and not client.broker_id
        and not client.user_id
        and client.contact_permission != NO_DIRECT_CONTACT
        and occurred < state.utc(client.created_at)
    )


async def eligible(db, draft, intake, row, progress, now, *, lock=False, prompt=False):
    """Read-only offer. An absent Conversation is normal without messaging opt-in."""
    phone = canonical_phone(draft.phone)
    loan = draft.loan or {}
    if (
        not _phone(phone)
        or (draft.applicant_role != "owner" and not draft_details.guided(draft))
        or draft.submitted_at
        or progress.review
        or progress.submitted
        or not draft.sms_verified_at
        or not draft.pin_configured_at
        or not draft.session_expires_at
        or now >= state.utc(draft.session_expires_at)
        or not draft.expires_at
        or now >= state.utc(draft.expires_at)
        or draft.id != intake.id
        or intake.source_kind != "public_form"
        or intake.broker_id
        or intake.referral_partner_company_id
        or intake.completed_at
        or intake.archived_at
        or intake.delete_requested_at
    ):
        return None
    item = await db.get(
        DraftSuggestion, state.key(phone), with_for_update=lock, populate_existing=True
    )
    if not item or item.status not in _PENDING:
        return None
    # The guided path is an optional, pre-EIN owner review only. It neither
    # confirms the business nor replaces applicant confirmation after banking.
    if item.encrypted_details is not None:
        if (
            not item.contact_binding or item.purpose is not None or not draft_details.guided(draft)
            or not await db.scalar(
                select(Draft.encrypted_tax_id.is_(None)).where(Draft.id == draft.id)
            )
        ):
            return None
    elif (
        item.purpose not in PURPOSES or draft.applicant_role != "owner"
        or loan.get("purpose") not in (None, "")
        or loan.get("use_of_funds") not in (None, [])
    ):
        return None
    occurred = state.utc(item.occurred_at)
    if (
        not item.event_key
        or not _DIGEST.fullmatch(item.event_key)
        or not occurred < now < state.utc(item.expires_at) <= occurred + TTL
        or not occurred < state.utc(draft.created_at) <= now
        or not occurred < state.utc(intake.created_at) <= now
        or not occurred < state.utc(draft.sms_verified_at) <= now
        or not occurred < state.utc(draft.pin_configured_at) <= now
    ):
        return None
    if item.encrypted_details is None:
        try:
            sessions.require_applicant_confirmation(draft)
        except HTTPException:
            return None
    if item.contact_binding is not None:
        # A suppressed Field Desk identity remains suppressed everywhere.
        # No conversation, preference or contact permission is created here.
        if (
            row is not None
            or not intake.client_id or intake.client_contact_suppressed
            or await state.is_opted_out(db, phone)
            or (not draft.email_verified_at and not (prompt and verification.is_sms_first(draft)))
            or (
                draft.email_verified_at
                and not occurred < state.utc(draft.email_verified_at) <= now
            )
            or item.contact_binding != await draft_contact.binding(
                db, phone, occurred, item.event_key, draft=draft, intake=intake, lock=lock
            )
        ):
            return None
    elif await state.blocked(db, row, draft, intake):
        return None
    if (
        # A later re-opt-in cannot resurrect an older authorization.
        await db.scalar(
            select(SmsOptOut.id).where(
                SmsOptOut.phone_e164 == phone, SmsOptOut.cleared_at >= occurred
            )
        )
        or await whatsapp_context._sender_hold(db, phone)
        or not await _lineage(db, draft, intake, phone, occurred)
        or (
            row
            and (
                row.program != state.PROGRAM
                or row.status not in ("draft", "accepted", "delivered")
                or row.handoff
                or row.owner_id
                or row.callback_requested
            )
        )
    ):
        return None
    lead = await db.get(ResponseLead, intake.id, with_for_update=lock, populate_existing=True)
    if lead and (
        lead.status != "open"
        or lead.owner_id
        or lead.mode == "callback"
        or lead.attempted_at
        or lead.connected_at
        or lead.submitted_at
        or lead.callback_requested_at
    ):
        return None
    link = await whatsapp_context.verified_room(db, draft, now)
    if not link or not occurred < state.utc(link.passcode_set_by_client_at) <= now:
        return None
    return item


async def offer(db, draft, intake, row, progress, now):
    """Email verification is optional. Only an exact dual match reveals a choice."""
    item = await eligible(db, draft, intake, row, progress, now, prompt=True)
    if not item:
        return {}
    if item.contact_binding is None:
        return {"draft_suggestion": True}
    flags = {"draft_details": True} if item.encrypted_details is not None else {}
    if not draft.email_verified_at:
        return {"draft_verify_email": True, **flags}
    return {"draft_suggestion": True, "draft_email_bound": True, **flags}


def _binding(item, draft, intake, locale, selected):
    # Bind the reviewed values, language, file and authenticated session, never
    # the cookie itself. Session rotation always requires a new review.
    return digest(
        item.disclosure,
        item.recipient_key,
        item.event_key,
        item.contact_binding,
        item.purpose,
        item.review_id,
        draft.id,
        intake.client_id,
        draft.profile_id,
        draft.room_link_id,
        draft.revision,
        draft.session_hash,
        state.scope(draft),
        locale,
        *(
            (item.encrypted_details.hex(), draft_details.canonical(selected))
            if item.encrypted_details is not None else ()
        ),
    )


async def _consume(db, item, now, *, applying, pilot_draft_id=None, reminder=False):
    """Atomic compare-and-set. A failing draft save rolls this back too."""
    key = await db.scalar(
        update(DraftSuggestion)
        .where(
            DraftSuggestion.recipient_key == item.recipient_key,
            DraftSuggestion.status == "reviewed",
            DraftSuggestion.review_id == item.review_id,
            DraftSuggestion.review_binding == item.review_binding,
            DraftSuggestion.expires_at > now,
        )
        .values(
            status="accepted" if applying else "dismissed", decided_at=now,
            encrypted_details=None, pilot_draft_id=pilot_draft_id,
            pilot_opt_in_at=now if pilot_draft_id and reminder else None,
        )
        .returning(DraftSuggestion.recipient_key)
        .execution_options(synchronize_session=False)
    )
    return key == item.recipient_key


def _conflict(locale):
    message = (
        "Actualiza tu solicitud y vuelve a revisar la sugerencia."
        if locale == "es"
        else "Refresh your application and review the suggestion again."
    )
    raise HTTPException(409, message)


async def portal(db, request, payload):
    draft = await sessions.authorize(db, request, lock=True)
    sessions.require_banking_access(draft)
    scope = state.scope(draft)
    if scope != payload.scope or draft.revision != payload.revision:
        _conflict(payload.locale)
    await state.lock_recipient(db, draft.phone)
    intake = await sessions._active_intake(db, draft, lock=True)
    row = await db.get(Conversation, intake.id, with_for_update=True, populate_existing=True)
    try:
        progress = await program.project(db, draft, intake)
    except ValueError:
        _conflict(payload.locale)
    now = datetime.now(UTC)
    item = await eligible(db, draft, intake, row, progress, now, lock=True)
    now = datetime.now(UTC)
    if not item or now >= min(state.utc(item.expires_at), state.utc(draft.session_expires_at)):
        _conflict(payload.locale)
    enhanced = item.encrypted_details is not None
    disclosure = DETAILS_DISCLOSURE if enhanced else DISCLOSURE
    if payload.disclosure_version != disclosure or (enhanced and not payload.pilot_owner):
        _conflict(payload.locale)
    selected = (
        draft_details.choices(item, draft, intake, PURPOSES)
        if enhanced else {"purpose": item.purpose}
    )
    if not selected:
        _conflict(payload.locale)
    result = {"scope": scope, "revision": draft.revision, "applied": False}
    if payload.action == "review":
        item.status, item.reviewed_at, item.review_id = "reviewed", now, uuid4()
        item.locale, item.disclosure = payload.locale, disclosure
        item.review_binding = _binding(item, draft, intake, payload.locale, selected)
        await db.flush()
        return {**result, **selected, "review_id": str(item.review_id)}
    if not (
        item.status == "reviewed"
        and str(item.review_id) == payload.review_id
        and item.disclosure == disclosure
        and item.locale == payload.locale
        and item.reviewed_at
        and state.utc(item.reviewed_at) <= now
        and item.review_binding == _binding(item, draft, intake, payload.locale, selected)
    ):
        _conflict(payload.locale)
    applying = payload.action == "accept"
    if not await _consume(
        db, item, now, applying=applying,
        pilot_draft_id=draft.id if enhanced and applying else None,
        reminder=payload.pilot_reminder,
    ):
        _conflict(payload.locale)
    if not applying:
        return result
    purpose = item.purpose
    await sessions.save(
        db,
        draft,
        draft_details.patch(draft, selected) if enhanced else SaveDraft(
            revision=payload.revision,
            loan=DraftLoan(purpose=purpose, use_of_funds=[purpose]),
        ),
    )
    return {
        **result, "revision": draft.revision, "applied": True, **selected,
        **({"pilot_reminder": payload.pilot_reminder} if enhanced else {}),
    }
