"""One staged UltraFlex draft and one authenticated client room."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dealer_os.services import client_room
from app.models.activity import Activity
from app.models.bucket import Bucket, BucketUploadLink
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.program_display import ULTRAFLEX_PROGRAM_KEY, ULTRAFLEX_PROGRAM_NAME
from app.schemas.ultraflex_draft import DraftLoan, SaveDraft, StartDraft
from app.services import application_profiles, business_profile, ultraflex_business_source
from app.services import ultraflex_verification as verification
from app.services.person_names import displayed_owner_names, is_person_name
from app.services.pilot_campaign_attribution import file_campaign, google_search_labels
from app.services.ultraflex_progress import (
    GUIDE_KEY,
    PROGRESS_KEY,
    confirmed_applicant,
    saved_steps,
)
from app.services.ultraflex_tax_id import read_tax_id

PREFIX = "/public/small-business-loans/draft"
COOKIE = "__Secure-qc-ultraflex"
SESSION_TTL = timedelta(hours=12)
INITIAL_TTL = timedelta(hours=1)
DRAFT_TTL = timedelta(days=14)
CASE_STATE_KEY = "ultraflex_application"
UNNAMED_APPLICANT = "UltraFlex applicant"


def require_enabled():
    if not get_settings().ultraflex_staged_enabled:
        raise HTTPException(404, "The staged application is unavailable.")


def require_origin(request):
    origin = request.headers.get("origin")
    if origin is None:
        return
    public_url = urlsplit(get_settings().resource_marketing_url)
    allowed = {f"{public_url.scheme}://{public_url.netloc}"}
    if public_url.hostname == "qualifiedcommercial.com":
        allowed.add("https://www.qualifiedcommercial.com")
    if origin not in allowed:
        raise HTTPException(403, "Open the application on the Qualified Commercial website.")


def session_error():
    return HTTPException(401, {"code": "ultraflex_session_required", "message": "Start or resume your application."})


def _session_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _expired(timestamp, now):
    return timestamp.replace(tzinfo=timestamp.tzinfo or UTC) <= now


def _rotate_session(draft, response, *, protected):
    token = secrets.token_hex(32)
    ttl = SESSION_TTL if protected else INITIAL_TTL
    draft.session_hash = _session_hash(token)
    draft.session_expires_at = datetime.now(UTC) + ttl
    response.set_cookie(COOKIE, token, max_age=int(ttl.total_seconds()), secure=True, httponly=True,
                        samesite="lax", path=f"/api/v1{PREFIX}")


def _pin_configured(draft):
    return bool(draft.intake_id and draft.profile_id and draft.bucket_id and draft.room_link_id)


async def application_room(db: AsyncSession, draft: UltraFlexDraft, *, lock=False):
    stmt = (
        select(BucketUploadLink)
        .join(Bucket, Bucket.id == BucketUploadLink.bucket_id)
        .join(PublicUnderwritingIntake, PublicUnderwritingIntake.bucket_id == Bucket.id)
        .where(
            BucketUploadLink.id == draft.room_link_id,
            Bucket.id == draft.bucket_id,
            Bucket.archived_at.is_(None),
            PublicUnderwritingIntake.id == draft.intake_id,
            PublicUnderwritingIntake.bucket_upload_link_id == BucketUploadLink.id,
            PublicUnderwritingIntake.archived_at.is_(None),
        )
    )
    link = await db.scalar(stmt.with_for_update(of=BucketUploadLink) if lock else stmt)
    client_room.require_passcode_setup(link)
    return link


async def authorize(db: AsyncSession, request: Request, *, lock=False) -> UltraFlexDraft:
    require_enabled()
    require_origin(request)
    token = request.cookies.get(COOKIE, "")
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise session_error()
    stmt = select(UltraFlexDraft).where(UltraFlexDraft.session_hash == _session_hash(token))
    draft = await db.scalar(stmt.with_for_update() if lock else stmt)
    now = datetime.now(UTC)
    if not draft or _expired(draft.session_expires_at, now) or (not draft.intake_id and _expired(draft.expires_at, now)):
        raise session_error()
    if draft.room_link_id or draft.pin_configured_at:
        await application_room(db, draft)
    else:
        await _active_intake(db, draft)
    return draft


def _initial_contact_verified(draft):
    if verification.is_sms_first(draft):
        if verification.primary_channel(draft) == "email":
            return bool(draft.email_verified_at)
        return bool(draft.sms_verified_at)
    return bool(draft.email_verified_at and draft.sms_verified_at)


def _require_initial_contact(draft):
    if _initial_contact_verified(draft):
        return
    if verification.is_sms_first(draft):
        channel = "email" if verification.primary_channel(draft) == "email" else "mobile number"
        message = f"Verify your {channel} to continue."
    else:
        message = "Verify both your email and mobile number to continue."
    raise HTTPException(403, {"code": "ultraflex_contact_verification_required", "message": message})


def require_final_email(draft):
    if not draft.email_verified_at:
        raise HTTPException(403, {
            "code": "ultraflex_final_email_required",
            "message": "Verify your email before completing your application.",
        })


def require_banking_access(draft):
    _require_initial_contact(draft)
    if not _pin_configured(draft):
        raise HTTPException(409, {"code": "ultraflex_pin_required",
                                  "message": "Choose your six-digit PIN to continue."})


def banking_first(draft):
    return draft.verification.get("application_flow") == "banking_first"


def set_banking_result(draft, outcome, *, complete=False):
    if banking_first(draft):
        draft.verification = {**draft.verification, "bank_outcome": outcome, "banking_complete": complete}


def require_applicant_banking_complete(draft):
    if not draft.verification.get("banking_complete"):
        raise HTTPException(409, {
            "code": "ultraflex_banking_complete_required",
            "message": "Complete the business banking step before confirming who is applying.",
        })


def require_applicant_confirmation(draft):
    if banking_first(draft):
        require_applicant_banking_complete(draft)
        confirmed = confirmed_applicant(draft.verification) and draft.applicant_role
    else:
        confirmed = is_person_name(draft.full_name)
    if not confirmed:
        raise HTTPException(409, {
            "code": "ultraflex_applicant_confirmation_required",
            "message": "Confirm who is applying and their direct contact details before continuing.",
        })


def _public_owner(row):
    # Keep identifiers and all other saved fields for correction in place.
    result = dict(row)
    names = displayed_owner_names(SimpleNamespace(
        first_name=row.get("first_name"), last_name=row.get("last_name"),
    ))
    for field, value in zip(("first_name", "last_name"), names, strict=True):
        if not value:
            result.pop(field, None)
    return result


def public_state(draft):
    pin_ready = _pin_configured(draft)
    contacts_ready = _initial_contact_verified(draft)
    if draft.submitted_at:
        stage = "submitted"
    elif pin_ready and (draft.bank_qualified_at or draft.owners):
        stage = "application"
    elif pin_ready:
        stage = "banking"
    elif contacts_ready:
        stage = "pin"
    else:
        stage = "verification"
    business = ultraflex_business_source.apply_source(dict(draft.business or {}), draft.middesk_prefill)
    business_confirmed = business.pop("confirmed", False)
    initial_contact = draft.verification.get("quick_start")
    needs_business = bool(initial_contact and not business_confirmed and not draft.submitted_at)
    if needs_business and pin_ready:
        stage = "business"
    source = ultraflex_business_source.public_source(draft)
    contact_verification = {
        "email_verified": bool(draft.email_verified_at), "sms_verified": bool(draft.sms_verified_at),
    }
    flow = {}
    if verification.is_sms_first(draft):
        flow["verification_flow"] = "sms_first"
        contact_verification.update(
            primary_channel=verification.primary_channel(draft),
            scope=verification.digest("contact-ui", draft.id, draft.email, draft.phone),
        )
    if banking_first(draft):
        flow.update(
            application_flow="banking_first",
            banking_complete=bool(draft.verification.get("banking_complete")),
            bank_outcome=draft.verification.get("bank_outcome", "pending"),
        )
        if applicant := confirmed_applicant(draft.verification):
            flow["applicant"] = applicant
        elif initial_contact:
            flow["initial_contact"] = initial_contact
    return {
        **flow,
        **({"business_prefill": source} if source else {}),
        "revision": draft.revision, "stage": stage, "locale": draft.locale,
        "applicant_role": draft.applicant_role,
        "contact": {"email": draft.email, "phone": draft.phone,
                    "full_name": draft.full_name if is_person_name(draft.full_name) else None},
        "verification": contact_verification,
        "pin_configured": pin_ready, "banking_ready": contacts_ready and pin_ready and not needs_business,
        "business": business, "business_confirmed": business_confirmed,
        "loan": draft.loan or {}, "owners": [_public_owner(row) for row in draft.owners or []],
    }


async def protected_state(db, draft):
    state = public_state(draft)
    if not state["banking_ready"] or draft.pin_configured_at is None:
        return state
    try:
        tax_id = await read_tax_id(db, draft)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        state["tax_id_unavailable"] = True
    else:
        if tax_id is not None:
            state["tax_id"] = tax_id
    return state


async def _active_intake(db, draft, *, lock=False):
    stmt = (
        select(PublicUnderwritingIntake)
        .join(Bucket, Bucket.id == PublicUnderwritingIntake.bucket_id)
        .where(PublicUnderwritingIntake.id == draft.intake_id, Bucket.id == draft.bucket_id,
               PublicUnderwritingIntake.archived_at.is_(None), Bucket.archived_at.is_(None))
    )
    intake = await db.scalar(stmt.with_for_update(of=PublicUnderwritingIntake) if lock else stmt)
    if intake is None:
        raise HTTPException(404, "This application is unavailable.")
    return intake


async def sync_progress(db, draft, *, intake=None, contact_confirmed=False):
    """Save the minimal progress projection visible to staff on the canonical intake."""
    intake = intake or await _active_intake(db, draft, lock=True)
    now = datetime.now(UTC)
    draft.expires_at = now + DRAFT_TTL
    state = public_state(draft)
    stored = intake.intake_state or {}
    stage = state["stage"]
    if not draft.submitted_at and (stored.get(CASE_STATE_KEY) or {}).get("enhanced_program"):
        stage = "enhanced"
    elif stage == "verification" and not state["business_confirmed"]:
        stage = "started"
    intake.intake_state = {**stored, PROGRESS_KEY: {
        "stage": stage, "last_saved_at": now.isoformat(), "abandonment_after": draft.expires_at.isoformat(),
        "saved_steps": saved_steps(draft, stored),
        "applicant_role": state["applicant_role"],
        "email_verified": bool(draft.email_verified_at), "sms_verified": bool(draft.sms_verified_at),
        "pin_configured": state["pin_configured"],
        "annual_revenue": state["loan"].get("annual_revenue"),
        "use_of_funds": state["loan"].get("use_of_funds") or [],
    }}
    from app.services.concierge.state import saved

    await saved(db, draft, intake, now)
    if contact_confirmed and not draft.submitted_at:
        from app.services.concierge.response import ingest

        await ingest(db, intake, kind="verified_start", now=now)


async def _claim_contact_pair(db, email, phone, *, exclude=None):
    if db.get_bind().dialect.name == "postgresql":
        # Serialize new direct files against a concurrent reviewed purpose
        # import, including a second start with a different email.
        from app.services.concierge.state import lock_recipient

        await lock_recipient(db, phone)
        digest = verification.digest("protected-contact", email, phone)
        key = int.from_bytes(bytes.fromhex(digest[:16]), "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(key)))
    query = (
        select(UltraFlexDraft.id)
        .join(PublicUnderwritingIntake, PublicUnderwritingIntake.id == UltraFlexDraft.intake_id)
        .join(Bucket, Bucket.id == UltraFlexDraft.bucket_id)
        .where(UltraFlexDraft.email == email, UltraFlexDraft.phone == phone,
               UltraFlexDraft.submitted_at.is_(None), PublicUnderwritingIntake.archived_at.is_(None),
               Bucket.archived_at.is_(None))
    )
    if exclude is not None:
        query = query.where(UltraFlexDraft.id != exclude)
    if await db.scalar(query.limit(1)):
        raise HTTPException(409, {"code": "ultraflex_resume_required", "message": "Resume your saved application to continue."})


async def start(db, request, response, payload: StartDraft):
    require_enabled()
    require_origin(request)
    if request.cookies.get(COOKIE):
        try:
            current = await authorize(db, request, lock=True)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
        else:
            if (current.email, current.phone) != (payload.contact.email, payload.contact.phone):
                raise HTTPException(409, "An application is already open in this browser.")
            return current

    await verification.reserve_rate(db, request, "draft_started")
    await _claim_contact_pair(db, payload.contact.email, payload.contact.phone)
    # Reuse the single canonical file. A saved contact can be a representative,
    # and a typed business name has not passed the EIN review.
    quick = payload.quick_start
    name = f"{quick.first_name} {quick.last_name}" if quick else payload.contact.full_name
    draft = UltraFlexDraft(email=payload.contact.email, phone=payload.contact.phone,
                          full_name=name, locale=payload.locale,
                          business={"legal_name": quick.business_name} if quick and quick.business_name else {},
                          applicant_role=payload.applicant_role,
                          loan=DraftLoan(amount_requested=payload.amount_requested).model_dump(mode="json", exclude_none=True),
                          verification={
                              **({"flow": payload.verification_flow} if payload.verification_flow else {}),
                              **({"application_flow": payload.application_flow} if payload.application_flow else {}),
                              **({"quick_start": {"first_name": quick.first_name, "last_name": quick.last_name,
                                                  **({"owner_draft": True} if quick.owner_draft else {})}}
                                 if quick else {}),
                          },
                          expires_at=datetime.now(UTC) + DRAFT_TTL)
    _rotate_session(draft, response, protected=False)
    db.add(draft)
    await db.flush()
    await _provision_case(db, draft, payload)
    return draft


async def _save_contact(db, draft, contact):
    changes = {"email": draft.email != contact.email, "sms": draft.phone != contact.phone}
    if ((changes["email"] and draft.email_verified_at) or (changes["sms"] and draft.sms_verified_at)):
        raise HTTPException(409, "Verified contact details are locked to this application.")
    if any(changes.values()):
        await _claim_contact_pair(db, contact.email, contact.phone, exclude=draft.id)
    if changes["sms"] and verification.is_sms_first(draft) and not draft.email_verified_at:
        # Trying a corrected number starts a new mobile check before fallback email is verified.
        verification.consume(draft, "sms_fallback")
        verification.consume(draft, "email")
    for channel, changed in changes.items():
        if changed:
            verification.consume(draft, channel)
    draft.email, draft.phone = contact.email, contact.phone
    if contact.full_name:
        draft.full_name = contact.full_name


async def _sync_contact_projection(db, draft, intake):
    name = draft.full_name or UNNAMED_APPLICANT
    intake.email, intake.phone, intake.full_name = draft.email, draft.phone, name
    client = await db.get(Client, intake.client_id, with_for_update=True)
    if client is not None:
        client.email, client.phone, client.name = draft.email, draft.phone, name
    if banking_first(draft):
        bucket = await db.get(Bucket, draft.bucket_id, with_for_update=True)
        if bucket is not None:
            bucket.client_name = draft.full_name
        if draft.room_link_id:
            link = await application_room(db, draft, lock=True)
            link.recipient_name, link.recipient_email = name, draft.email


def _owners(draft, incoming):
    existing = {owner["id"] for owner in draft.owners}
    owners = []
    for owner in incoming:
        identity = str(owner.id) if owner.id is not None else str(uuid4())
        if owner.id is not None and identity not in existing:
            raise HTTPException(422, "That owner does not belong to this application.")
        owners.append({**owner.model_dump(mode="json", exclude_none=True), "id": identity})
    return owners


def _sync_business(intake, bucket, business):
    name = business.get("legal_name")
    intake.business_name = bucket.name = name if name and len(name) <= 180 else "UltraFlex application"
    address = business.get("address") or {}
    description = " ".join((business.get("industry_description") or "").split())
    declared = business_profile.state_entry(SimpleNamespace(
        business_street=", ".join(address[key] for key in ("line1", "line2") if address.get(key)),
        business_city=address.get("city"), business_state=address.get("state"), business_zip=address.get("zip"),
        business_phone=business.get("phone"), business_website=business.get("website"),
        business_description=description if len(description) >= business_profile.MIN_DESCRIPTION else None,
    ))
    state = dict(intake.intake_state or {})
    state.pop("business_profile", None)
    intake.intake_state = {**state, **declared}


async def save(db, draft, payload: SaveDraft):
    if draft.submitted_at:
        raise HTTPException(409, "This application has been submitted.")
    if draft.revision != payload.revision:
        raise HTTPException(409, {"code": "ultraflex_revision_conflict", "revision": draft.revision,
                                  "message": "Reload your saved application before continuing."})
    intake = await _active_intake(db, draft, lock=True)
    if ((intake.intake_state or {}).get(CASE_STATE_KEY) or {}).get("enhanced_program"):
        raise HTTPException(409, "Continue your application in its secure file room.")
    if banking_first(draft):
        if payload.applicant_role not in (None, draft.applicant_role) or (
            payload.contact and payload.contact.full_name not in (None, draft.full_name)
        ):
            raise HTTPException(422, "Confirm the applicant’s name and role in the applicant step.")
    elif payload.applicant is not None:
        raise HTTPException(422, "The applicant confirmation step is unavailable for this application.")
    elif payload.applicant_role is not None and payload.applicant_role != draft.applicant_role:
        if draft.applicant_role is not None or draft.owners:
            raise HTTPException(409, "The applicant role is locked to this application.")
        draft.applicant_role = payload.applicant_role
    previous_source = draft.middesk_prefill_id
    identity_changed, detached_source = await ultraflex_business_source.save_source(db, draft, payload)
    source_changed = previous_source != draft.middesk_prefill_id
    if payload.business is not None or source_changed or payload.business_confirmed:
        previous_business = dict(draft.business or {})
        was_confirmed = previous_business.pop("confirmed", False)
        business = (previous_business.copy() if payload.business is None
                    else payload.business.model_dump(mode="json", exclude_none=True))
        if detached_source is not None and not payload.business_confirmed:
            business = ultraflex_business_source.apply_source(business, detached_source, detach=True)
        business = ultraflex_business_source.apply_source(business, draft.middesk_prefill)
        identity_changed = identity_changed or any(previous_business.get(key) != business.get(key)
                                                   for key in ("legal_name", "entity_type"))
        if payload.business_confirmed:
            ultraflex_business_source.require_confirmable_business(business, matched=draft.middesk_prefill is not None)
            business["confirmed"] = True
        elif was_confirmed and not source_changed and (_pin_configured(draft) or business == previous_business):
            business["confirmed"] = True
        bucket = await db.get(Bucket, draft.bucket_id, with_for_update=True)
        if bucket is None or bucket.archived_at:
            raise HTTPException(409, "This application is unavailable.")
        _sync_business(intake, bucket, business)
        draft.business = business
    if identity_changed:
        draft.bank_qualified_at = None
        set_banking_result(draft, "pending")
        state = intake.intake_state or {}
        if isinstance(state.get(CASE_STATE_KEY), dict):
            intake.intake_state = {**state, CASE_STATE_KEY: {key: value for key, value in state[CASE_STATE_KEY].items()
                                                              if key not in {"bank_outcome", "evidence", "operating_account_key"}}}
    if applicant := payload.applicant:
        require_banking_access(draft)
        require_applicant_banking_complete(draft)
        if draft.applicant_role not in (None, applicant.role):
            raise HTTPException(409, "The applicant role is locked to this application.")
    if payload.contact is not None:
        await _save_contact(db, draft, payload.contact)
    if applicant:
        draft.full_name = f"{applicant.first_name} {applicant.last_name}"
        draft.applicant_role = applicant.role
        draft.verification = {**draft.verification, "applicant": {
            "first_name": applicant.first_name, "last_name": applicant.last_name,
        }}
        draft.verification.pop("quick_start", None)
    if payload.contact is not None or applicant:
        await _sync_contact_projection(db, draft, intake)
    if payload.loan is not None:
        # A later revenue or purpose edit must not erase the amount saved at start.
        # Explicit null still clears a field.
        loan = {**(draft.loan or {}), **payload.loan.model_dump(mode="json", exclude_unset=True)}
        draft.loan = {key: value for key, value in loan.items() if value is not None}
        if "amount_requested" in payload.loan.model_fields_set:
            intake.requested_loan_amount = payload.loan.amount_requested
    if payload.owners is not None:
        require_banking_access(draft)
        require_applicant_confirmation(draft)
        draft.owners = _owners(draft, payload.owners)
    draft.revision += 1
    await sync_progress(db, draft, intake=intake)
    return draft


async def _provision_case(db, draft, payload: StartDraft):
    from app.services.application_pages import form_attribution
    source_path = payload.source_path
    campaign_attribution = payload.campaign_attribution
    # Freeze the initial guide separately from both the form path and approved campaigns.
    guide = payload.guide_source if not campaign_attribution else None
    if guide and payload.guide_search_handoff:
        campaign_attribution = {
            **google_search_labels(payload.guide_search_content or "core_en"),
            **payload.guide_ad_metadata,
        }
    name = draft.full_name or UNNAMED_APPLICANT
    business = draft.business.get("legal_name") or "UltraFlex application"
    client = Client(name=name, email=draft.email, phone=draft.phone, referral_source="small_business_loans")
    bucket = Bucket(name=business, client_name=draft.full_name, bucket_type="main_street_intake", status="collecting_documents",
                    purpose=ULTRAFLEX_PROGRAM_NAME, ai_context={"requested_program_key": ULTRAFLEX_PROGRAM_KEY})
    db.add_all([client, bucket])
    await db.flush()
    intake = PublicUnderwritingIntake(
        id=draft.id, client_id=client.id, bucket_id=bucket.id,
        token_hash=secrets.token_hex(32), variant="main_street_v1", status="collecting", outcome_status="screening",
        source_kind="public_form", source_detail="UltraFlex staged application", referral_source="small_business_loans",
        full_name=name, email=draft.email, phone=draft.phone, business_name=business, preferred_language=draft.locale,
        loan_purpose=ULTRAFLEX_PROGRAM_NAME, requested_loan_amount=payload.amount_requested,
        intake_state={"experience_mode": "ultraflex_staged", "source": "small_business_loans",
                      "funding_intent": "working_capital", "requested_program_key": ULTRAFLEX_PROGRAM_KEY,
                      "messages": [],
                      **({GUIDE_KEY: guide} if guide else {}),
                      **({"signup_attribution": {
                          "page": ("/es" if draft.locale == "es" else "") + "/ultraflex",
                          **form_attribution("ultraflex", source_path),
                          **file_campaign(campaign_attribution),
                      }} if source_path or campaign_attribution else {})},
    )
    _sync_business(intake, bucket, draft.business)
    db.add(intake)
    await db.flush()
    profile = await application_profiles.provision_profile_for_intake(db, intake, seed_primary_owner=False)
    profile.funding_category = ULTRAFLEX_PROGRAM_KEY
    profile.program_selection_mode = "manual"
    draft.intake_id, draft.profile_id, draft.bucket_id = intake.id, profile.id, bucket.id
    await sync_progress(db, draft, intake=intake)
    db.add(Activity(client_id=client.id, actor_label="ultraflex_public", kind="ultraflex.draft_created",
                    summary="Started an unverified UltraFlex application", payload={"intake_id": str(intake.id)}))


async def setup_pin(db, draft, response, pin):
    _require_initial_contact(draft)
    if _pin_configured(draft):
        return draft
    problem = client_room.passcode_problem(pin)
    if problem:
        raise HTTPException(422, problem)
    intake = await _active_intake(db, draft, lock=True)
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id, with_for_update=True) if intake.bucket_upload_link_id else None
    if link is not None and (link.bucket_id != draft.bucket_id or not client_room.link_is_usable(link)):
        raise HTTPException(409, "The file's room access needs to be restored by your team.")
    if link is None:
        link = BucketUploadLink(bucket_id=draft.bucket_id, token=secrets.token_urlsafe(32), recipient_name=intake.full_name,
                                recipient_email=draft.email, status="active", allow_notes=False,
                                can_use_ai_chat=False, can_view_ai_tasks=False)
        db.add(link)
    await client_room.set_passcode(db, link, pin)
    intake.bucket_upload_link_id = draft.room_link_id = link.id
    draft.pin_configured_at = datetime.now(UTC)
    draft.revision += 1
    _rotate_session(draft, response, protected=True)
    await sync_progress(db, draft, intake=intake)
    db.add(Activity(client_id=intake.client_id, actor_label="ultraflex_public", kind="ultraflex.draft_protected",
                    summary="Secured the UltraFlex application room", payload={"intake_id": str(intake.id)}))
    return draft


async def _send_contact_code(db, request, draft, channel, *, mobile_check=False):
    value = verification.destination(draft, channel)
    await verification.reserve_rate(db, request, "verification_sent", destination_value=f"{channel}:{value}")
    challenge, code = verification.issue(draft, channel, mobile_check=mobile_check)
    locale = draft.locale
    await db.commit()
    delivered = await verification.deliver(channel, value, locale, code)
    return {
        "channel": channel, "challenge": challenge, "code_length": len(code),
        "resend_after": verification.CONTACT_RESEND_SECONDS,
    }, delivered


async def send_code(db, request, draft, channel, *, code_length=None):
    sms_first = verification.is_sms_first(draft)
    if sms_first and verification.primary_channel(draft) == "email":
        channel = "email"
    if (draft.email_verified_at if channel == "email" else draft.sms_verified_at):
        raise HTTPException(409, "That contact method is already verified.")
    if sms_first and channel == "email" and verification.primary_channel(draft) == "sms":
        if not (draft.sms_verified_at and _pin_configured(draft)):
            raise HTTPException(409, {
                "code": "ultraflex_mobile_verification_required",
                "message": "Verify your mobile number and choose a PIN before requesting an email code.",
            })
    mobile_check = channel == "sms" and (sms_first or code_length == verification.MOBILE_CODE_LENGTH)
    if mobile_check and not sms_first and not draft.email_verified_at:
        raise HTTPException(409, {
            "code": "ultraflex_email_verification_required",
            "message": "Verify your email before requesting a four-digit mobile code.",
        })
    session_hash = draft.session_hash
    result, delivered = await _send_contact_code(db, request, draft, channel, mobile_check=mobile_check)
    if not delivered and sms_first and channel == "sms":
        # A failed send may return after another browser action has replaced its challenge.
        draft = await db.get(UltraFlexDraft, draft.id, populate_existing=True, with_for_update=True)
        if (
            draft is None or draft.session_hash != session_hash or draft.sms_verified_at
            or (draft.verification or {}).get("sms", {}).get("challenge_hash")
            != verification.digest("challenge", result["challenge"])
        ):
            raise HTTPException(409, "Refresh your application to continue.")
        verification.consume(draft, "sms")
        draft.verification = {**draft.verification, "sms_fallback": True}
        try:
            result, delivered = await _send_contact_code(db, request, draft, "email")
        except HTTPException:
            # Keep the fallback choice when the email resend or rate limit is still active.
            await db.commit()
            raise
        channel = "email"
    if not delivered:
        code = "ultraflex_email_delivery_failed" if channel == "email" else "ultraflex_sms_delivery_failed"
        raise HTTPException(503, {
            "code": code, "message": "We could not deliver a code. Check the destination and try again.",
        }, headers={"Retry-After": str(verification.CONTACT_RESEND_SECONDS)})
    return result


async def confirm_code(db, draft, channel, challenge, code):
    outcome = verification.matches(draft, channel, challenge, code)
    if outcome is False:
        await verification.failed(db, draft, channel)
    if outcome is not True:
        raise HTTPException(403, "That code could not be verified. Check the latest message or request a new code.")
    verification.consume(draft, channel)
    first_contact = not (draft.email_verified_at or draft.sms_verified_at)
    if channel == "email":
        draft.email_verified_at = datetime.now(UTC)
    else:
        draft.sms_verified_at = datetime.now(UTC)
    draft.revision += 1
    await sync_progress(db, draft, contact_confirmed=first_contact)
    return draft


async def resume(db, request, email, background):
    require_enabled()
    require_origin(request)
    email = email.casefold()
    draft = await db.scalar(
        select(UltraFlexDraft)
        .join(PublicUnderwritingIntake, PublicUnderwritingIntake.id == UltraFlexDraft.intake_id)
        .join(Bucket, Bucket.id == UltraFlexDraft.bucket_id)
        .outerjoin(BucketUploadLink, BucketUploadLink.id == UltraFlexDraft.room_link_id)
        .where(UltraFlexDraft.email == email, PublicUnderwritingIntake.archived_at.is_(None), Bucket.archived_at.is_(None),
               or_(and_(UltraFlexDraft.room_link_id.is_(None), UltraFlexDraft.pin_configured_at.is_(None)),
                   and_(BucketUploadLink.status == "active", PublicUnderwritingIntake.bucket_upload_link_id == BucketUploadLink.id,
                        BucketUploadLink.bucket_id == Bucket.id, BucketUploadLink.passcode_set_by_client_at.is_not(None))))
        .order_by(UltraFlexDraft.created_at.desc()).limit(1).with_for_update(of=UltraFlexDraft)
    )
    fake = secrets.token_urlsafe(24)
    channel = verification.resume_channel(draft) if draft is not None else "email"
    destination = verification.destination(draft, channel) if draft is not None else email
    try:
        await verification.reserve_rate(db, request, "resume_requested", destination_value=destination)
        if draft is not None:
            challenge, code = verification.issue(draft, "resume")
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        return fake
    if draft is None:
        return fake
    await db.commit()
    background.add_task(
        verification.deliver, "resume", destination, draft.locale, code,
        pin_required=_pin_configured(draft), delivery_channel=channel,
    )
    return challenge


async def confirm_resume(db, request, response, challenge, code, pin):
    require_enabled()
    require_origin(request)
    draft = await db.scalar(select(UltraFlexDraft).where(
        UltraFlexDraft.resume_ticket_hash == verification.digest("challenge", challenge)
    ).with_for_update())
    error = HTTPException(403, "The code or PIN could not be verified. Check the latest message and try again.")
    if draft is None:
        raise error
    match = verification.matches(draft, "resume", challenge, code)
    if match is None:
        raise error
    if match is False:
        await verification.failed(db, draft, "resume")
        raise error
    protected = bool(draft.room_link_id or draft.pin_configured_at)
    try:
        intake = await _active_intake(db, draft, lock=True)
        if protected:
            require_banking_access(draft)
            link = await application_room(db, draft, lock=True)
    except HTTPException:
        raise error from None
    if protected:
        if pin is None:
            raise HTTPException(409, {"code": "ultraflex_resume_pin_required", "message": "Enter your six-digit application PIN."})
        if not await asyncio.to_thread(client_room.verify_passcode, pin, link.passcode_hash):
            await verification.failed(db, draft, "resume")
            raise error
    resume_via_email = (draft.verification or {}).get("resume", {}).get("channel", "email") == "email"
    first_contact = not (draft.email_verified_at or draft.sms_verified_at)
    if verification.is_sms_first(draft):
        if resume_via_email and (protected or verification.primary_channel(draft) == "email"):
            draft.email_verified_at = datetime.now(UTC)
            verification.consume(draft, "email")
    elif not protected:
        draft.email_verified_at = datetime.now(UTC)
        draft.sms_verified_at = None
        verification.consume(draft, "email")
        verification.consume(draft, "sms")
    verification.consume(draft, "resume")
    resume_base_revision = draft.revision if protected else None
    draft.revision += 1
    _rotate_session(draft, response, protected=protected)
    await sync_progress(db, draft, intake=intake, contact_confirmed=first_contact and bool(draft.email_verified_at))
    return draft, resume_base_revision


async def request_staff_resume(db, request, draft):
    """A caller who already authorized the staff action may send one exact-case resume message."""
    require_enabled()
    draft = await db.get(UltraFlexDraft, draft.id, with_for_update=True, populate_existing=True)
    if draft is None:
        raise HTTPException(404, "This application is unavailable.")
    await _active_intake(db, draft)
    protected = bool(draft.room_link_id or draft.pin_configured_at)
    if protected:
        await application_room(db, draft)
    if verification.is_sms_first(draft) and (protected or draft.sms_verified_at) and not draft.email_verified_at:
        raise HTTPException(409, {
            "code": "ultraflex_staff_resume_email_unverified",
            "message": "The applicant can resume with their verified mobile number. Staff resume email requires a verified email address.",
        })
    await verification.reserve_rate(db, request, "resume_requested", destination_value=draft.email)
    challenge, code = verification.issue(draft, "resume")
    email, locale = draft.email, draft.locale
    await db.commit()
    return await verification.deliver("resume", email, locale, code, pin_required=protected, resume_challenge=challenge)
