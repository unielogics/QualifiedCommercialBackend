"""/buckets/client/intakes — route handlers of the AI intake.

Moved out of app/routers/dealer_ai_intake.py, which keeps every helper,
constant, router object and service import: thirty-one test files patch names
there, so those references go through `core` and resolve at call time, and the
old module still exposes these handlers by name. Importing this module is what
registers the routes.
"""

from __future__ import annotations

# ruff: noqa: B008, E501
import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Body, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.routers.dealer_ai_intake as core
from app.schemas.phone import RequiredPhone
from app.services import (
    business_profile,
    onboarding_consent,
    real_estate_vocabulary,
    subject_property,
    user_acknowledgment,
)
from app.services.main_street_programs import MAIN_STREET_INTENTS
from app.services.user_access import is_funding_client

__all__ = [
    "claim_capital_readiness_diagnostic",
    "start_my_dealer_intake",
    "list_my_dealer_intakes",
    "get_my_dealer_intake",
    "my_dealer_room_status",
    "my_dealer_secure_room",
    "my_dealer_intake_chat",
    "execute_my_intake_chat_action",
    "download_my_intake_chat_template",
    "my_dealer_upload_init",
    "my_dealer_upload_complete",
    "my_dealer_submit_pfs",
    "my_dealer_submit_debt_schedule",
    "read_client_financial_statement",
    "save_client_financial_statement"
]


class ClientApplicationStart(core.ClientRoomPinChoice):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    idempotency_key: UUID
    confirmed_existing_intake_id: UUID | None = None
    full_name: str = Field(min_length=1, max_length=180)
    phone: RequiredPhone
    requested_amount: float = Field(strict=True, gt=0, le=100_000_000)
    locale: Literal["en", "es"]
    secure_room_pin: str = Field(pattern=r"^[0-9]{6}$", repr=False)
    terms_accepted: StrictBool
    privacy_accepted: StrictBool
    terms_version: str = Field(min_length=1, max_length=32)
    privacy_version: str = Field(min_length=1, max_length=32)
    application_email_consent: StrictBool
    sms_transactional_consent: StrictBool = False
    sms_marketing_consent: StrictBool = False
    email_marketing_consent: StrictBool = False


class ClientBusinessStart(business_profile.RequiredBusinessProfileFields, ClientApplicationStart):
    business_name: str = Field(min_length=1, max_length=180)
    employee_count: int = Field(strict=True, ge=0, le=2147483647)
    business_phone: RequiredPhone


class ClientDealerStart(ClientBusinessStart):
    variant: Literal["dealer"]


class ClientMainStreetStart(ClientBusinessStart):
    variant: Literal["main_street"]
    intent: str

    @field_validator("intent")
    @classmethod
    def valid_intent(cls, value: str) -> str:
        if value not in MAIN_STREET_INTENTS or MAIN_STREET_INTENTS[value]["kind"] != "lending":
            raise ValueError("Choose a Main Street funding purpose.")
        return value


class ClientRealEstateStart(ClientApplicationStart):
    variant: Literal["real_estate"]
    investor_name: str = Field(min_length=1, max_length=180)
    target_property_address: str = Field(min_length=1, max_length=subject_property.MAX_ADDRESS)
    transaction_type: str = Field(min_length=1, max_length=64)

    @field_validator("transaction_type")
    @classmethod
    def valid_transaction(cls, value: str) -> str:
        if value not in real_estate_vocabulary.TRANSACTION_TYPES:
            raise ValueError(real_estate_vocabulary.TRANSACTION_MESSAGE)
        return value


class ClientStartResponse(BaseModel):
    intake_id: UUID
    created: bool


@core.client_router.post("/start", response_model=ClientStartResponse, status_code=status.HTTP_201_CREATED)
async def start_my_dealer_intake(
    payload: Annotated[ClientMainStreetStart | ClientDealerStart | ClientRealEstateStart, Body(discriminator="variant")],
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> ClientStartResponse:
    """Open a separate file for the authenticated funding client only."""
    if user.role != core.Role.CLIENT or not is_funding_client(user):
        raise HTTPException(403, "Funding client account required")
    onboarding_consent.require_application_choices(payload, business_answers=payload.variant != "real_estate")
    if not payload.terms_accepted or not payload.privacy_accepted:
        raise HTTPException(422, "Terms and Privacy Policy acceptance is required.")

    # Serialize first use and retries on the durable parent, including when a
    # client record hasn't been created yet. Never adopt a record by email.
    owner = (await db.execute(
        select(core.User).where(core.User.id == user.id, core.User.deleted_at.is_(None))
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if owner is None or owner.role != core.Role.CLIENT or not is_funding_client(owner):
        raise HTTPException(403, "Funding client account required")
    client = (await db.execute(
        select(core.Client).where(core.Client.user_id == owner.id).with_for_update()
    )).scalar_one_or_none()
    if client is None:
        client = core.Client(
            user_id=owner.id, name=payload.full_name[:160], email=owner.email,
            phone=payload.phone, language="Spanish" if payload.locale == "es" else "English",
            referral_source="client_application",
        )
        db.add(client)
        await db.flush()

    # A PIN never appears in JSON or in a low-entropy request fingerprint.
    # The existing salted room hash verifies exact retries without changing it.
    request_hash = hashlib.sha256(json.dumps(
        payload.model_dump(mode="json", exclude={"secure_room_pin"}),
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    Intake = core.PublicUnderwritingIntake
    previous = (await db.execute(
        select(Intake).where(
            Intake.client_id == client.id, Intake.source_user_id == owner.id,
            Intake.intake_state["client_application"]["idempotency_key"].as_string() == str(payload.idempotency_key),
        )
    )).scalar_one_or_none()
    if previous is not None:
        stamp = previous.intake_state["client_application"]
        link = await db.get(core.BucketUploadLink, previous.bucket_upload_link_id)
        if (stamp["request_hash"] != request_hash or link is None
                or not core.client_room.verify_passcode(payload.secure_room_pin, link.passcode_hash)):
            raise HTTPException(409, "That request was already used. Open the existing application.")
        return ClientStartResponse(intake_id=previous.id, created=False)

    # An exact replay above preserves its original consent evidence. Every
    # new file must reflect the versions currently shown by the client app.
    if (payload.terms_version != user_acknowledgment.TERMS_VERSION
            or payload.privacy_version != user_acknowledgment.PRIVACY_VERSION):
        raise HTTPException(422, "Refresh this page and accept the current Terms and Privacy Policy.")

    active_id = (await db.execute(
        select(Intake.id).join(core.Bucket, core.Bucket.id == Intake.bucket_id)
        .where(
            Intake.client_id == client.id, Intake.variant == core._ADMIN_VARIANT_CONSTANTS[payload.variant],
            Intake.archived_at.is_(None), core.Bucket.archived_at.is_(None),
            Intake.outcome_status.not_in(("closed", "denied")),
        )
        .order_by(Intake.created_at.desc(), Intake.id.desc()).limit(1)
    )).scalar_one_or_none()
    if active_id != payload.confirmed_existing_intake_id:
        if active_id is None:
            raise HTTPException(409, "The active application changed. Review your applications and try again.")
        raise HTTPException(409, {
            "message": "An active application already exists. Open it or confirm you want a separate application.",
            "intake_id": str(active_id),
        })

    # Only this ownership-scoped check can authorize a second file. The
    # operator's email-based lookup could expose an unrelated customer's ID.
    create = core.AdminLeadCreate(
        **payload.model_dump(include={
            "variant", "full_name", "phone", "requested_amount", "secure_room_pin", "intent",
            "business_name", "investor_name", "target_property_address", "transaction_type",
        }),
        **business_profile.payload_fields(payload),
        email=owner.email, preferred_language=core.Language(payload.locale),
        application_completion="client", invitation_channels=[], force_new=True,
    )
    intake = await core._create_admin_ai_lead_core(
        create, request, owner, db, commit=False, client_override=client, client_start=True,
    )
    intake.intake_state = {
        **intake.intake_state,
        "client_application": {
            "idempotency_key": str(payload.idempotency_key), "request_hash": request_hash,
            "confirmed_existing_intake_id": str(active_id) if active_id else None,
        },
        "legal_acceptance": {
            "terms_accepted": True, "privacy_accepted": True, "credit_pull_authorized": False,
            "terms_version": payload.terms_version, "privacy_version": payload.privacy_version,
            "user_id": str(owner.id), **core._request_audit(request),
            **onboarding_consent.choices_record(payload, email=intake.email),
        },
    }
    profile = await core.profiles_service.provision_profile_for_intake(db, intake)
    profile.communication_locale_source = "borrower_selection"
    await onboarding_consent.enroll_intake(db, intake, payload, source="client_application", program=payload.variant)
    await onboarding_consent.record_choices(
        db, profile, phone=payload.phone, consenter_name=payload.full_name,
        payload=payload, request=request, entry="opening their application",
    )
    await core.capital_readiness_service.advisory_recompute_profiles(
        db, [profile], event_key=f"client-start:{intake.id}",
    )
    from app.services.concierge.response import ingest

    await ingest(db, intake, kind="verified_start")
    await db.commit()
    return ClientStartResponse(intake_id=intake.id, created=True)


async def _claim_room_pin(db, intake, new_passcode: str | None):
    """Accept the owned client's initial choice; retries never rotate it."""
    link = await db.get(core.BucketUploadLink, intake.bucket_upload_link_id)
    if new_passcode is None:
        return link
    core.client_room.require_room_access(link)
    link = (await db.execute(select(core.BucketUploadLink).where(
        core.BucketUploadLink.id == link.id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    core.client_room.require_room_access(link)
    if not core.client_room.passcode_needs_setup(link):
        if not core.client_room.verify_passcode(new_passcode, link.passcode_hash):
            raise HTTPException(409, {"code": "room_pin_already_configured",
                "message": "Your existing application's room PIN is already configured. Use your existing PIN; contact your team if it needs to be reset."})
        return link
    if problem := core.client_room.passcode_problem(new_passcode):
        raise HTTPException(422, problem)
    await core.client_room.set_passcode(db, link, new_passcode)
    return link


@core.client_router.post(
    "/capital-readiness/claim",
    response_model=core.CapitalReadinessClaimResponse,
    status_code=status.HTTP_201_CREATED,
)
async def claim_capital_readiness_diagnostic(
    payload: core.CapitalReadinessClaimRequest,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.CapitalReadinessClaimResponse:
    """Create one real Main Street intake from a consented public diagnostic.

    The browser-computed result is retained only as self-reported evidence. It
    never becomes the canonical score; the readiness engine recalculates from
    the typed answers and gives them lower confidence until reviewed evidence
    arrives.
    """

    if user.role != core.Role.CLIENT:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Client account required")
    onboarding_consent.require_application_choices(payload)
    if not payload.terms_accepted or not payload.privacy_accepted:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Terms and Privacy Policy acceptance is required.",
        )
    diagnostic = payload.capital_readiness_diagnostic
    if diagnostic.answers.business_type != "main_street":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "This claim endpoint accepts Main Street diagnostics only.",
        )
    # A client row may not exist yet for invited/legacy accounts.  Lock the
    # durable parent first so two first-use claim requests cannot both observe
    # no Client and race the unique clients.user_id constraint.
    locked_user = (
        await db.execute(select(core.User).where(core.User.id == user.id).with_for_update())
    ).scalar_one()
    client = (
        await db.execute(
            select(core.Client).where(core.Client.user_id == user.id).with_for_update()
        )
    ).scalar_one_or_none()
    if client is None:
        client = core.Client(
            user_id=user.id,
            name=(
                payload.full_name
                or locked_user.name
                or locked_user.email.split("@", 1)[0]
            ).strip(),
            email=locked_user.email.lower(),
            phone=payload.phone,
            language="Spanish" if diagnostic.locale == "es" else "English",
            referral_source="capital_readiness_diagnostic",
        )
        db.add(client)
        await db.flush()

    claim_values = payload.model_dump(
        mode="json", exclude={"secure_room_pin"} if payload.email_marketing_consent
        else {"secure_room_pin", "email_marketing_consent"},
    )
    # Existing requests with no explicit versions used May defaults in the
    # retry key. Keep that representation only in the key. The newly recorded
    # consent below uses the published version, or the version actually sent.
    for field in ("terms_version", "privacy_version"):
        if field not in payload.model_fields_set:
            claim_values[field] = "2026-05-19"
    # Older version-1 diagnostics had no legal-structure answer. Preserve their
    # exact retry hash without dropping any other existing/defaulted fields.
    if not diagnostic.answers.legal_structure:
        claim_values["capital_readiness_diagnostic"]["answers"].pop("legal_structure", None)
    claim_hash = hashlib.sha256(
        json.dumps(
            claim_values,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    existing_rows = list(
        (
            await db.execute(
                select(core.PublicUnderwritingIntake)
                .where(
                    core.PublicUnderwritingIntake.client_id == client.id,
                    core.PublicUnderwritingIntake.variant == core.MAIN_STREET_VARIANT,
                )
                .order_by(core.PublicUnderwritingIntake.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for existing in existing_rows:
        claim = (existing.intake_state or {}).get("capital_readiness_claim") or {}
        if claim.get("idempotency_key") != str(payload.idempotency_key):
            continue
        if claim.get("request_hash") != claim_hash:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "That idempotency key was already used with different answers.",
            )
        room_link = await _claim_room_pin(db, existing, payload.secure_room_pin)
        profile = await core.profiles_service.provision_profile_for_intake(db, existing)
        snapshot = await core.capital_readiness_service.recompute(
            db,
            profile,
            idempotency_key=f"claim:{payload.idempotency_key}",
            expected_snapshot_version=None,
        )
        await db.commit()
        return core.CapitalReadinessClaimResponse(
            intake_id=existing.id,
            profile_id=profile.id,
            created=False,
            communication_locale=profile.communication_locale,
            readiness=core.capital_readiness_service.read_snapshot(
                snapshot, client_safe=True
            ),
            room_pin_setup_required=core.client_room.passcode_needs_setup(room_link),
        )

    purpose = diagnostic.answers.funding_purpose
    intent = payload.intent or {
        "working_capital": "working_capital",
        "equipment": "equipment",
        "debt_refinance": "refinance_debt",
        "mca_refinance": "refinance_debt",
    }.get(purpose, "not_sure")
    create_payload = core.AdminLeadCreate(
        **business_profile.payload_fields(payload),
        variant="main_street",
        full_name=(payload.full_name or locked_user.name or client.name).strip(),
        email=client.email or locked_user.email,
        phone=payload.phone,
        business_name=payload.business_name,
        intent=intent,
        preferred_language=core.Language(diagnostic.locale),
        capital_readiness_diagnostic=diagnostic,
        secure_room_pin=payload.secure_room_pin or core._generate_passcode(),
        notify_client=False,
        force_new=False,
    )
    created_response = await core._create_admin_ai_lead_core(
        create_payload,
        request=request,
        user=user,
        db=db,
        commit=False,
        client_override=client,
    )
    intake = await db.get(core.PublicUnderwritingIntake, created_response.intake.id)
    if intake is None:  # pragma: no cover - defensive transactional invariant
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Intake creation failed")
    room_link = await _claim_room_pin(db, intake, payload.secure_room_pin)
    state = dict(intake.intake_state or {})
    state["capital_readiness_claim"] = {
        "idempotency_key": str(payload.idempotency_key),
        "request_hash": claim_hash,
        "consented_at": core._now().isoformat(),
        "user_id": str(user.id),
        "terms_version": payload.terms_version,
        "privacy_version": payload.privacy_version,
    }
    state["capital_readiness_claim"] = {**state["capital_readiness_claim"], **onboarding_consent.choices_record(payload, email=intake.email)}
    await onboarding_consent.enroll_intake(
        db, intake, payload, source="capital_readiness_diagnostic",
        program="main_street",
    )
    state.update(business_profile.state_entry(payload))
    intake.intake_state = state
    intake.source_kind = "client_capital_readiness"
    intake.source_detail = "Consented Capital Readiness diagnostic"
    profile = await core.profiles_service.provision_profile_for_intake(db, intake)
    try:
        async with db.begin_nested():
            await onboarding_consent.record_choices(
                db,
                profile,
                phone=payload.phone,
                consenter_name=(payload.full_name or locked_user.name or client.name),
                payload=payload,
                request=request,
                entry="opening their Main Street application",
            )
    except Exception:  # noqa: BLE001 - the claim must complete either way
        core.log.exception("onboarding consent could not be recorded claim=%s", payload.idempotency_key)
    snapshot = await core.capital_readiness_service.recompute(
        db,
        profile,
        idempotency_key=f"claim:{payload.idempotency_key}",
        expected_snapshot_version=None,
    )
    await db.commit()
    return core.CapitalReadinessClaimResponse(
        intake_id=intake.id,
        profile_id=profile.id,
        created=True,
        communication_locale=profile.communication_locale,
        readiness=core.capital_readiness_service.read_snapshot(snapshot, client_safe=True),
        room_pin_setup_required=core.client_room.passcode_needs_setup(room_link),
    )

@core.client_router.get("", response_model=list[core.DealerIntakeRead])
async def list_my_dealer_intakes(user: core.CurrentUser, db: AsyncSession = Depends(core.get_db)) -> list[core.DealerIntakeRead]:
    if user.role != core.Role.CLIENT or not is_funding_client(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Client account required")
    if user.client is None:
        return []
    rows = (
        await db.execute(
            select(core.PublicUnderwritingIntake)
            .where(core.PublicUnderwritingIntake.client_id == user.client.id)
            .order_by(core.PublicUnderwritingIntake.updated_at.desc())
        )
    ).scalars().all()
    return [business_profile.apply_read(core.DealerIntakeRead.model_validate(row), row) for row in rows]

@core.client_router.get("/{intake_id}", response_model=core.DealerIntakeResponse)
async def get_my_dealer_intake(intake_id: UUID, user: core.CurrentUser, db: AsyncSession = Depends(core.get_db)) -> core.DealerIntakeResponse:
    intake = await core._load_client_intake(db, user, intake_id, allow_pending_signing=True)
    return await core._response(db, intake, token=None)


@core.client_router.get("/{intake_id}/secure-room", response_model=core.SecureRoomStatusResponse)
async def my_dealer_room_status(
    intake_id: UUID,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.SecureRoomStatusResponse:
    """Read only the owned room's setup state; never return its credential."""
    intake = await core._load_client_intake(db, user, intake_id, allow_pending_signing=True)
    link = intake.bucket_upload_link
    return core.SecureRoomStatusResponse(
        room_pin_setup_required=core.client_room.passcode_needs_setup(link),
        room_url=core.client_room.room_url(link.token) if link is not None else None,
    )


@core.client_router.post("/{intake_id}/secure-room", response_model=core.SecureRoomHandoffResponse)
async def my_dealer_secure_room(
    intake_id: UUID,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
    payload: core.SecureRoomHandoffRequest | None = None,
) -> core.SecureRoomHandoffResponse:
    """Set up the signed-in client's existing room without another application."""
    intake = await core._load_client_intake(db, user, intake_id, allow_pending_signing=True)
    return await core._secure_room_handoff(db, intake, request, tab="todo",
        **({"new_passcode": payload.new_passcode} if payload and payload.new_passcode else {}))


@core.client_router.post("/{intake_id}/chat", response_model=core.DealerIntakeResponse)
async def my_dealer_intake_chat(
    intake_id: UUID,
    payload: core.DealerChatRequest,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.DealerIntakeResponse:
    intake = await core._load_client_intake(db, user, intake_id)
    update_data = payload.updates.model_dump(exclude_unset=True) if payload.updates else {}
    core._apply_updates(intake, payload.updates)
    await core._ensure_equipment_evidence_for_update(db, intake, payload.updates)
    core._record_chat_fact(intake, payload.message)
    await core._log_dealer_update_events(db, intake, update_data, request=request, user=user)
    messages = []
    assistant_message = None
    if payload.message and payload.message.strip():
        chat_messages, assistant_message, _paused = await core._client_chat_turn(
            db, intake, payload.message.strip(), actor_name=user.name or intake.full_name, user=user
        )
        if chat_messages:
            from app.services.concierge.sources import portal_inbound

            await portal_inbound(db, chat_messages[0], intake=intake, user=user)
        messages = chat_messages
    await db.commit()
    intake = await core._load_client_intake(db, user, intake_id, allow_pending_signing=True)
    return await core._response(
        db,
        intake,
        token=None,
        assistant_message=assistant_message,
        messages=messages,
    )

@core.client_router.post("/{intake_id}/chat-actions/{action_id}", response_model=core.IntakeChatActionResult)
async def execute_my_intake_chat_action(
    intake_id: UUID,
    action_id: UUID,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.IntakeChatActionResult:
    intake = await core._load_client_intake(db, user, intake_id)
    action = await core._intake_chat_action(db, intake, action_id)
    if intake.bucket_upload_link is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This intake has no active secure room")
    result = await core.execute_room_action(
        db,
        action=action,
        link=intake.bucket_upload_link,
        download_url_override=(
            f"/api/v1/buckets/client/intakes/{intake.id}/chat-actions/{action.id}/template"
        ),
    )
    await core._log(
        db,
        intake.bucket_id,
        f"chat_action_{result.status}",
        request=request,
        user=user,
        target_type="chat_action",
        target_id=str(action.id),
        detail=f"{action.action_type}: {result.detail}"[:500],
    )
    await db.commit()
    return result

@core.client_router.get("/{intake_id}/chat-actions/{action_id}/template")
async def download_my_intake_chat_template(
    intake_id: UUID,
    action_id: UUID,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> Response:
    intake = await core._load_client_intake(db, user, intake_id)
    action = await core._intake_chat_action(db, intake, action_id)
    if action.action_type != "download_template":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Template not found")
    template = core.template_for_action(action)
    action.status = "executed"
    action.executed_at = action.executed_at or core._now()
    action.result = action.result or {"detail": "Template downloaded"}
    await core._log(
        db,
        intake.bucket_id,
        "chat_template_downloaded",
        request=request,
        user=user,
        target_type="chat_action",
        target_id=str(action.id),
        detail=template.filename,
    )
    await db.commit()
    return Response(
        content=template.content,
        media_type=template.content_type,
        headers={"Content-Disposition": f'attachment; filename="{template.filename}"'},
    )

@core.client_router.post("/{intake_id}/files/upload-init", response_model=core.BucketFileUploadInitResponse)
async def my_dealer_upload_init(
    intake_id: UUID,
    payload: core.DealerFileUploadInit,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.BucketFileUploadInitResponse:
    intake = await core._load_client_intake(db, user, intake_id)
    core.client_room.require_passcode_setup(intake.bucket_upload_link)
    return await core._start_upload(db, intake, payload, request, actor_name=user.name or intake.full_name, actor_email=user.email,
                               source_kind="client_room", actor=None)

@core.client_router.post("/{intake_id}/files/complete", response_model=core.BucketFileRead)
async def my_dealer_upload_complete(
    intake_id: UUID,
    payload: core.DealerUploadComplete,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.BucketFile:
    intake = await core._load_client_intake(db, user, intake_id)
    return await core._complete_upload(db, intake, payload, request, actor_name=user.name or intake.full_name, actor_email=user.email)

@core.client_router.post("/{intake_id}/requested-documents/pfs", response_model=core.BucketFileRead)
async def my_dealer_submit_pfs(
    intake_id: UUID,
    payload: core.DealerPfsSubmission,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.BucketFile:
    intake = await core._load_client_intake(db, user, intake_id)
    core.client_room.require_passcode_setup(intake.bucket_upload_link)
    return await core._submit_pfs_form(db, intake, payload, request, actor_name=user.name or intake.full_name, actor_email=user.email)

@core.client_router.post("/{intake_id}/requested-documents/debt-schedule", response_model=core.BucketFileRead)
async def my_dealer_submit_debt_schedule(
    intake_id: UUID,
    payload: core.DealerDebtScheduleSubmission,
    request: Request,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> core.BucketFile:
    intake = await core._load_client_intake(db, user, intake_id)
    core.client_room.require_passcode_setup(intake.bucket_upload_link)
    return await core._submit_debt_schedule_form(db, intake, payload, request, actor_name=user.name or intake.full_name, actor_email=user.email)

@core.client_router.get("/{intake_id}/financial-statement")
async def read_client_financial_statement(
    intake_id: UUID,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> dict:
    """The client's own statement, on their own file.

    Scoped through `_load_client_intake`, so a signed-in client reaches their
    file and nobody else's. The staff endpoints are profile-scoped and refuse
    the CLIENT role outright; this is the same data through the door a client
    actually has.
    """
    from app.services import application_profiles as profile_service
    from app.services import financial_statements, pfs_schema

    intake = await core._load_client_intake(db, user, intake_id, allow_pending_signing=True)
    profile = await profile_service.provision_profile_for_intake(db, intake)
    statement = await financial_statements.latest_for_profile(db, profile.id)
    from app.services.financial_workspace_legacy import managed_snapshot

    managed = await managed_snapshot(db, profile, "pfs")
    await db.commit()
    return {
        "schema": pfs_schema.describe(),
        "room_pin_setup_required": core.client_room.passcode_needs_setup(intake.bucket_upload_link),
        "statement_id": str(statement.id) if statement else None,
        "status": statement.status if statement else None,
        "body": managed["body"] if managed else (statement.body if statement else None) or pfs_schema.empty_body(),
    }

@core.client_router.put("/{intake_id}/financial-statement")
async def save_client_financial_statement(
    intake_id: UUID,
    payload: core.DealerFinancialStatementSave,
    user: core.CurrentUser,
    db: AsyncSession = Depends(core.get_db),
) -> dict:
    """Save what the client has entered, and file it.

    One button for them, as asked: saving is finishing. The rows are kept either
    way, so a client who spots a wrong figure reopens the page and corrects it
    rather than starting again.
    """
    from app.services import application_profiles as profile_service
    from app.services import financial_statements

    intake = await core._load_client_intake(db, user, intake_id)
    if payload.submit:
        core.client_room.require_passcode_setup(intake.bucket_upload_link)
    profile = await profile_service.provision_profile_for_intake(db, intake)
    from app.services.financial_workspace_legacy import managed_snapshot, stage_legacy_body

    managed = await managed_snapshot(db, profile, "pfs")
    if managed is not None:
        await stage_legacy_body(db, profile, managed, {**(payload.body or {}), "as_of": payload.statement_date}, public=True, submit=payload.submit)
        statement = await financial_statements.latest_for_profile(db, profile.id)
        await db.commit()
        return {"statement_id": str(statement.id) if statement else None, "submitted": bool(payload.submit)}
    statement = await financial_statements.latest_for_profile(db, profile.id)
    saved = await financial_statements.save_statement(
        db,
        profile,
        body=payload.body,
        statement_date=payload.statement_date,
        status=statement.status if statement else "draft",
        statement=statement,
    )
    if payload.submit:
        req = next(
            (doc for doc in intake.bucket.requested_documents if doc.category == "Personal Financials"),
            None,
        )
        if req is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A personal financial statement is not requested on this file",
            )
        from app.services import dealer_forms_pdf, drafted_forms, pfs_schema

        statement_date = (
            saved.statement_date.isoformat() if saved.statement_date else "not stated"
        )
        applicant = (payload.body or {}).get("applicant") or {}
        label = f"Personal Financial Statement — {applicant.get('name') or user.name or 'applicant'}"
        stored = await drafted_forms.store_form_pdf(
            db,
            bucket_id=intake.bucket_id,
            upload_link_id=intake.bucket_upload_link_id,
            requested_document=req,
            pdf_bytes=dealer_forms_pdf.render_pfs_413_pdf(
                body=payload.body or {}, statement_date=statement_date
            ),
            file_label=label,
            classification="personal_financial_statement",
            key_facts=pfs_schema.key_facts(payload.body or {}, statement_date=statement_date),
            actor_name=user.name or user.email,
            actor_email=user.email,
            summary=f"{label} submitted by the client from their own account.",
        )
        # `submitted_by_user_id` stays null: the client filled this in
        # themselves, and `filled_by_staff` must not claim otherwise just
        # because they happened to be signed in.
        await financial_statements.save_statement(
            db, profile, body=payload.body or {}, status="submitted", statement=saved
        )
        saved.bucket_file_id = stored.id
    await db.commit()
    return {"statement_id": str(saved.id), "submitted": bool(payload.submit)}
