"""Short-lived assistance for one reviewed, dual-verified draft.

Private worker only. No lookup by phone alone, general messaging grant,
file contents, channel access, or model calls. The worker verifies the
original sender, service window, recent chat activity and spend separately.
"""

from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import noload

from app.config import get_settings
from app.models.bucket import BucketFile
from app.models.concierge import DraftSuggestion, ResponseLead
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.sms_opt_out import SmsOptOut
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.services.ai import concierge_progress as program
from app.services.communication_scope import canonical_phone
from app.services.concierge import draft_contact, draft_suggestion, state, whatsapp_context
from app.services.ultraflex_progress import PROGRESS_KEY

IDLE = timedelta(minutes=10)
_TASKS = {
    "contact": "contact", "business": "business", "verification": "contact", "pin": "contact",
    "applicant": "applicant", "owners": "owners", "owner_authorization": "authorization",
    "owner_documents": "documents", "statements": "statements", "loan": "request",
    "email": "contact", "submit": "finish",
}


def _step(progress):
    if progress.review or progress.submitted:
        return None
    if progress.next_step == "banking":
        if progress.status.get("banking") == "in_progress":
            return "processing"
        if progress.status.get("statements") == "received":
            return "bank_review"
        if progress.status.get("connection") == "connected":
            return "bank_review"
        return "bank"
    if progress.next_step == "statements" and progress.status.get("statements") == "in_progress":
        return "processing"
    if progress.next_step == "owner_authorization" and (
        progress.status.get("owner_authorization") == "in_progress"
    ):
        return "processing"
    return _TASKS.get(progress.next_step)


async def _eligible(db, phone, item, draft, intake, now, *, lock):
    occurred = state.utc(item.occurred_at)
    decided = state.utc(item.decided_at)
    if (
        not draft or not intake or not occurred < decided <= now
        or canonical_phone(draft.phone) != phone or draft.id != intake.id
        or not all(
            stamp and occurred < state.utc(stamp) <= decided
            for stamp in (
                draft.created_at, intake.created_at, draft.sms_verified_at,
                draft.email_verified_at, draft.pin_configured_at,
            )
        )
        or not draft.expires_at or now >= state.utc(draft.expires_at)
        or draft.applicant_role not in (None, "owner") or draft.submitted_at
        or intake.source_kind != "public_form" or intake.broker_id
        or intake.referral_partner_company_id or not intake.client_id
        or intake.completed_at or intake.archived_at or intake.delete_requested_at
        or intake.client_contact_suppressed or await state.is_opted_out(db, phone)
        or await db.scalar(select(SmsOptOut.id).where(
            SmsOptOut.phone_e164 == phone, SmsOptOut.cleared_at >= occurred,
        ).limit(1))
        or await whatsapp_context._sender_hold(db, phone)
        or not await draft_suggestion._lineage(db, draft, intake, phone, occurred)
        or item.contact_binding != await draft_contact.binding(
            db, phone, occurred, item.event_key, draft=draft, intake=intake, lock=lock,
        )
    ):
        return False
    lead = await db.get(ResponseLead, intake.id, with_for_update=lock, populate_existing=True)
    if lead and (
        lead.status != "open" or lead.owner_id or lead.mode == "callback" or lead.attempted_at
        or lead.connected_at or lead.submitted_at or lead.callback_requested_at
    ):
        return False
    room = await whatsapp_context.verified_room(db, draft, now)
    return bool(room and occurred < state.utc(room.passcode_set_by_client_at) <= decided)


async def _idle(db, draft, intake, item, now):
    # A new file, deletion or saved edit postpones the one allowed reminder.
    try:
        saved = datetime.fromisoformat(intake.intake_state[PROGRESS_KEY]["last_saved_at"])
        if saved.utcoffset() is None or saved < state.utc(draft.created_at):
            return False
        updated = await db.scalar(
            select(func.max(BucketFile.updated_at)).where(BucketFile.bucket_id == draft.bucket_id)
        )
        changed = max(saved, state.utc(draft.updated_at), state.utc(item.decided_at),
                      state.utc(updated) or saved)
        return now - changed >= IDLE
    except (KeyError, ValueError, TypeError):
        return False


async def project(db, *, phone_e164, event_key, now, operation="help", expected=None):
    """Return one coarse action. Reserve once, inside the caller's transaction.

    help is an answer to a fresh inbound question. due and reserve always
    require the separate, explicit reminder choice in the verified form.
    An indeterminate reservation is consumed and may never be retried.
    """
    lock = operation == "reserve"
    if not (
        get_settings().concierge_enabled and draft_suggestion._phone(phone_e164)
        and type(event_key) is str and draft_suggestion._DIGEST.fullmatch(event_key)
        and draft_suggestion._timestamp(now) and operation in ("help", "due", "reserve")
        and (type(expected) is str if lock else expected is None)
    ):
        return None
    key = state.key(phone_e164)
    file_id = await db.scalar(select(DraftSuggestion.pilot_draft_id).where(
        DraftSuggestion.recipient_key == key, DraftSuggestion.event_key == event_key,
        DraftSuggestion.status == "accepted", DraftSuggestion.expires_at > now,
    ))
    if not file_id:
        return None
    # Match portal lock order. Do not select the business lookup snapshot.
    query = select(Draft).options(noload(Draft.middesk_prefill)).where(Draft.id == file_id)
    draft = await db.scalar((query.with_for_update() if lock else query).execution_options(
        populate_existing=True
    ))
    if lock:
        await state.lock_recipient(db, phone_e164)
    intake = await db.get(Intake, file_id, with_for_update=lock, populate_existing=True)
    item = await db.get(DraftSuggestion, key, with_for_update=lock, populate_existing=True)
    if (
        not item or item.event_key != event_key or item.pilot_draft_id != file_id
        or item.status != "accepted" or item.disclosure != draft_suggestion.DETAILS_DISCLOSURE
        or not item.contact_binding or not item.review_binding or not item.review_id
        or not item.decided_at or item.pilot_revoked_at
        or not now < state.utc(item.expires_at) <= state.utc(item.occurred_at) + draft_suggestion.TTL
        or (operation != "help" and (
            not item.pilot_opt_in_at or state.utc(item.pilot_opt_in_at) != state.utc(item.decided_at)
            or item.pilot_reserved_at
        ))
        or not await _eligible(db, phone_e164, item, draft, intake, now, lock=lock)
    ):
        return None
    try:
        task = _step(await program.project(db, draft, intake))
    except ValueError:
        return None
    if not task or operation == "help":
        return task
    if task == "processing" or not await _idle(db, draft, intake, item, now):
        return None
    if not lock:
        return task
    if task != expected:
        return None
    won = await db.scalar(update(DraftSuggestion).where(
        DraftSuggestion.recipient_key == key, DraftSuggestion.event_key == event_key,
        DraftSuggestion.pilot_draft_id == file_id, DraftSuggestion.status == "accepted",
        DraftSuggestion.pilot_opt_in_at == item.decided_at,
        DraftSuggestion.pilot_revoked_at.is_(None), DraftSuggestion.pilot_reserved_at.is_(None),
        DraftSuggestion.expires_at > now,
    ).values(pilot_reserved_at=now).returning(DraftSuggestion.recipient_key)
        .execution_options(synchronize_session=False))
    return task if won == key else None
