"""Banking, evidence, and submission for a verified UltraFlex draft."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.config import get_settings
from app.db import get_db
from app.dealer_os.services import plaid_client
from app.dealer_os.services.client_room import room_url
from app.deps import require_role
from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import (
    ApplicationOwner,
    ApplicationPlaidItem,
    ApplicationProfile,
    PlaidAssetReport,
)
from app.models.bucket import Bucket, BucketFile, BucketFileAnalysis, BucketRequestedDocument
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.user import User
from app.routers.ultraflex_documents import (
    CompleteRequest,
    UploadReceipt,
    UploadRequest,
    UploadStart,
)
from app.schemas.quidity_documents import DocumentSelectionWrite
from app.schemas.quidity_submission import (
    Address,
    CapturedOwner,
    Contact,
    QuidityCapture,
    SafeValidationRoute,
)
from app.schemas.ultraflex_draft import APPLICANT_NAME_PATTERN
from app.services import (
    business_ein,
    quidity_client,
    quidity_documents,
    quidity_submissions,
    ultraflex_business_source,
    ultraflex_policy,
)
from app.services.ultraflex_bank_screen import evaluate_profile_bank_screen
from app.services.ultraflex_clock import decision_deadline, next_open, remaining_business_seconds
from app.services.ultraflex_owner_authorizations import OWNER_LICENSE
from app.services.ultraflex_sessions import (
    application_room,
    authorize,
    banking_first,
    require_applicant_confirmation,
    require_banking_access,
    require_enabled,
    require_final_email,
    require_origin,
    set_banking_result,
    sync_progress,
)
from app.services.ultraflex_tax_id import read_tax_id

router = APIRouter(prefix="/draft", route_class=SafeValidationRoute)
admin_router = APIRouter(prefix="/ultraflex-cases", route_class=SafeValidationRoute)
DB = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[User, Depends(require_role(Role.SUPER_ADMIN))]
NO_STORE = {"Cache-Control": "no-store"}
SOURCE = "UltraFlex staged application"
PROGRAM = "small_business_fast_working_capital"
CASE_KEY = "ultraflex_application"
STATEMENT = "ultraflex_staged_bank_statement"
REQUIRED_BANK_STATEMENTS = 3
CLOSING_CHECK = "ultraflex_closing_voided_check"
Alternatives = Literal["small_business_ez_term", "small_business_secured_mca_refinancing", "small_business_jumbo_term"]
ENHANCED_DOCUMENTS = [
    ("ultraflex_business_returns", "Business tax returns · two most recently filed years", "business_tax_return", True),
    ("ultraflex_personal_return", "Most recent filed personal tax return", "personal_tax_return", False),
    ("ultraflex_pfs", "Personal financial statement", "personal_financial_statement", False),
    ("ultraflex_debt", "Current business debt schedule", "debt_schedule", False),
    ("ultraflex_pnl", "Year-to-date profit and loss statement", "profit_and_loss", False),
]


class StageUpload(UploadRequest):
    owner_id: UUID | None = None

    @model_validator(mode="after")
    def valid_scope(self):
        if self.kind == "bank_statement" and (self.owner_id is not None or self.content_type != "application/pdf"):
            raise ValueError("Upload an original bank statement PDF.")
        if self.kind == "drivers_license" and self.owner_id is None:
            raise ValueError("Select the owner whose license you are uploading.")
        # These formats can be delivered through the existing Quidity adapter.
        if self.kind == "drivers_license" and self.content_type not in quidity_client.FILE_CONTENT_TYPES:
            raise ValueError("Choose a JPEG, PNG, TIFF, or PDF copy of the front of the license.")
        if self.size_bytes > quidity_client.MAX_DOCUMENT_BYTES:
            raise ValueError("Choose a file that is 25 MB or smaller.")
        return self


class ScreenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operating_account_key: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class OwnerPhoto(UploadRequest):
    token: SecretStr = Field(min_length=43, max_length=43)
    kind: Literal["drivers_license"] = "drivers_license"

    @model_validator(mode="after")
    def supported_photo(self):
        if self.content_type not in quidity_client.FILE_CONTENT_TYPES or self.size_bytes > quidity_client.MAX_DOCUMENT_BYTES:
            raise ValueError("Choose a JPEG, PNG, TIFF, or PDF up to 25 MB.")
        return self


class OwnerPhotoComplete(CompleteRequest):
    token: SecretStr = Field(min_length=43, max_length=43)


class StagedOwner(CapturedOwner):
    home_address: Address | None = None


class StagedContact(Contact):
    first_name: str = Field(min_length=1, max_length=40, pattern=APPLICANT_NAME_PATTERN)
    last_name: str = Field(min_length=1, max_length=80, pattern=APPLICANT_NAME_PATTERN)


class StagedCapture(QuidityCapture):
    contact: StagedContact
    owners: list[StagedOwner] = Field(min_length=1, max_length=25)

    @model_validator(mode="after")
    def require_primary_address(self):
        if self.owners[0].home_address is None:
            raise ValueError("The primary owner's home address is required.")
        return self


class FinalApplication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    application: StagedCapture
    owner_ids: list[UUID] = Field(min_length=1, max_length=25)
    credit_consent: Literal[True]
    quidity_consent: Literal[True]
    quidity_environment: Literal["sandbox", "live"]
    notify_email: bool = False
    notify_sms: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def require_person_names(self):
        self.application.require_person_names()
        return self


class EnhancedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    program_key: Alternatives
    email_resume: bool = False


class LenderDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "declined"]
    approved_amount: Decimal | None = Field(default=None, gt=0, le=250000, max_digits=10, decimal_places=2)
    evidence_file_id: UUID

    @model_validator(mode="after")
    def match_amount(self):
        if (self.decision == "approved") != (self.approved_amount is not None):
            raise ValueError("Enter the actual approved amount for an approval.")
        return self


class ManualRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=8, max_length=500)


def case_data(intake: PublicUnderwritingIntake) -> dict:
    return dict((intake.intake_state or {}).get(CASE_KEY) or {})


def set_case(intake: PublicUnderwritingIntake, **changes) -> None:
    intake.intake_state = {**(intake.intake_state or {}), CASE_KEY: {**case_data(intake), **changes}}


async def _scope(request: Request, response: Response, db: AsyncSession, *, lock=False):
    response.headers.update(NO_STORE)
    draft = await authorize(db, request, lock=lock)
    require_banking_access(draft)
    if banking_first(draft) and not (draft.business or {}).get("confirmed"):
        raise HTTPException(409, "Confirm the business details before continuing to banking.")
    intake = await db.get(PublicUnderwritingIntake, draft.intake_id)
    profile = await db.get(ApplicationProfile, draft.profile_id)
    if (
        intake is None or intake.archived_at or profile is None
        or intake.bucket_id != draft.bucket_id or profile.intake_id != intake.id
    ):
        raise HTTPException(404, "This application is unavailable.")
    return draft, intake, profile


async def _requirement(db, bucket_id, key, name, category, *, multiple=False):
    row = await db.scalar(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == bucket_id,
        BucketRequestedDocument.requirement_key == key,
    ))
    if row is None:
        row = BucketRequestedDocument(
            bucket_id=bucket_id, requirement_key=key, name=name, category=category,
            required=True, allow_multiple_files=multiple, is_custom=True,
        )
        db.add(row)
        await db.flush()
    return row


@router.post("/documents/upload-init", response_model=UploadStart)
async def start_stage_upload(payload: StageUpload, request: Request, response: Response, db: DB):
    draft, intake, _ = await _scope(request, response, db, lock=True)
    if draft.submitted_at is not None:
        raise HTTPException(409, "Open the secure room to add documents after submission.")
    link = await application_room(db, draft, lock=True)
    if payload.kind == "drivers_license":
        require_applicant_confirmation(draft)
        owner_id = str(payload.owner_id)
        if owner_id not in {str(owner["id"]) for owner in draft.owners}:
            raise HTTPException(404, "This owner is unavailable.")
        slot = await _requirement(db, intake.bucket_id, OWNER_LICENSE + owner_id, "Front of driver's license", "identity")
    else:
        slot = await _requirement(db, intake.bucket_id, STATEMENT, "Three business bank statements", "bank_statement", multiple=True)
    return await _start_stage_file(db, intake, link, request, payload, slot, intake.full_name, draft.email)


async def _start_stage_file(db, intake, link, request, payload, slot, actor_name, actor_email):
    from app.routers.dealer_ai_intake import DealerFileUploadInit, _start_upload

    prior = await db.scalar(select(BucketFile).where(
        BucketFile.bucket_id == intake.bucket_id, BucketFile.upload_idempotency_key == payload.idempotency_key,
    ))
    if prior is not None:
        if (
            prior.requested_document_id != slot.id or prior.upload_link_id != link.id or prior.source_detail != SOURCE
            or prior.deleted_at is not None or prior.file_name != payload.file_name
            or prior.content_type != payload.content_type or prior.size_bytes != payload.size_bytes
        ):
            raise HTTPException(409, "Choose the file again for a new upload.")
        if prior.status == "uploaded":
            return UploadStart(file_id=prior.id, upload_url="", required_headers={}, already_uploaded=True)
    else:
        count = await db.scalar(select(func.count()).select_from(BucketFile).where(
            BucketFile.bucket_id == intake.bucket_id, BucketFile.source_detail == SOURCE,
            BucketFile.status.in_(("uploading", "uploaded")), BucketFile.deleted_at.is_(None),
        ))
        if count >= 45:
            raise HTTPException(409, "The application has reached its upload limit.")
    started = await _start_upload(
        db, intake,
        DealerFileUploadInit(
            requested_document_id=slot.id, idempotency_key=payload.idempotency_key,
            file_name=payload.file_name, content_type=payload.content_type, size_bytes=payload.size_bytes,
        ),
        request, actor_name=actor_name, actor_email=actor_email, source_kind="public_form",
        source_detail=SOURCE, bind_size=True, upload_link=link,
    )
    return UploadStart(
        file_id=started.file_id, upload_url=started.upload_url,
        required_headers=started.required_headers, already_uploaded=started.already_uploaded,
    )


@router.post("/documents/complete", response_model=UploadReceipt)
async def complete_stage_upload(payload: CompleteRequest, request: Request, response: Response, db: DB):
    from app.routers.dealer_ai_intake import DealerUploadComplete, _complete_upload

    draft, intake, _ = await _scope(request, response, db, lock=True)
    link = await application_room(db, draft, lock=True)
    file = await db.scalar(select(BucketFile).where(
        BucketFile.id == payload.file_id, BucketFile.bucket_id == intake.bucket_id,
        BucketFile.upload_link_id == link.id, BucketFile.source_detail == SOURCE,
        BucketFile.deleted_at.is_(None),
    ))
    if file is None:
        raise HTTPException(404, "This upload is unavailable.")
    if file.status != "uploaded":
        if draft.submitted_at is not None:
            raise HTTPException(409, "Open the secure room to add documents after submission.")
        await _complete_upload(
            db, intake, DealerUploadComplete(file_id=file.id), request,
            actor_name=intake.full_name, actor_email=draft.email, upload_link=link,
        )
    return UploadReceipt(file_id=payload.file_id)


async def _owner_photo_scope(db, request, response, token):
    from app.services.ultraflex_owner_authorizations import _owner_scope

    require_enabled()
    require_origin(request)
    response.headers.update(NO_STORE)
    draft, owner, authorization = await _owner_scope(db, token.get_secret_value(), lock=True)
    intake = await db.get(PublicUnderwritingIntake, draft.intake_id)
    link = await application_room(db, draft, lock=True)
    return intake, link, owner, OWNER_LICENSE + str(authorization.owner_id)


@router.post("/owner/license/upload-init", response_model=UploadStart)
async def start_owner_photo(payload: OwnerPhoto, request: Request, response: Response, db: DB):
    intake, link, owner, key = await _owner_photo_scope(db, request, response, payload.token)
    slot = await _requirement(db, intake.bucket_id, key, "Front of driver's license", "identity")
    return await _start_stage_file(db, intake, link, request, payload, slot,
        f"{owner['first_name']} {owner['last_name']}", owner["email"])


@router.post("/owner/license/complete", response_model=UploadReceipt)
async def complete_owner_photo(payload: OwnerPhotoComplete, request: Request, response: Response, db: DB):
    from app.routers.dealer_ai_intake import DealerUploadComplete, _complete_upload

    intake, link, owner, key = await _owner_photo_scope(db, request, response, payload.token)
    file = await db.scalar(select(BucketFile).join(
        BucketRequestedDocument, BucketRequestedDocument.id == BucketFile.requested_document_id,
    ).where(BucketFile.id == payload.file_id, BucketFile.bucket_id == intake.bucket_id,
        BucketFile.upload_link_id == link.id, BucketFile.source_detail == SOURCE, BucketFile.deleted_at.is_(None),
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.requirement_key == key))
    if file is None:
        raise HTTPException(404, "This upload is unavailable.")
    if file.status != "uploaded":
        await _complete_upload(db, intake, DealerUploadComplete(file_id=file.id), request,
            actor_name=f"{owner['first_name']} {owner['last_name']}", actor_email=owner["email"], upload_link=link)
    return UploadReceipt(file_id=payload.file_id)


async def _case_documents(db, draft):
    rows = (await db.execute(select(BucketFile, BucketRequestedDocument.requirement_key)
        .join(BucketRequestedDocument, BucketRequestedDocument.id == BucketFile.requested_document_id)
        .where(BucketFile.bucket_id == draft.bucket_id, BucketFile.source_detail == SOURCE,
            BucketFile.deleted_at.is_(None), BucketFile.status.in_(("uploading", "uploaded")))
        .order_by(BucketFile.created_at))).all()
    owners = {str(owner["id"]) for owner in draft.owners}
    result = []
    for file, key in rows:
        owner = key.removeprefix(OWNER_LICENSE) if key and key.startswith(OWNER_LICENSE) else None
        if key != STATEMENT and owner not in owners:
            continue
        result.append({"id": file.id, "kind": "drivers_license" if owner else "bank_statement",
            "owner_id": owner, "name": file.file_name, "status": file.status,
            **({"source": "manual"} if not owner else {})})
    plaid_files = await db.scalars(select(BucketFile).where(
        BucketFile.bucket_id == draft.bucket_id, BucketFile.plaid_statement_id.is_not(None),
        BucketFile.deleted_at.is_(None), BucketFile.status == "uploaded", BucketFile.content_type == "application/pdf",
    ).order_by(BucketFile.created_at))
    result.extend({"id": file.id, "kind": "bank_statement", "owner_id": None,
        "name": file.file_name, "status": file.status, "source": "plaid"} for file in plaid_files)
    return result


async def _check_bank(db, profile, account_key):
    policy = await ultraflex_policy.read_policy(db)
    result = await evaluate_profile_bank_screen(db, profile, selected_account_key=account_key, config=policy.bank)
    snapshot = result.model_dump(mode="json")
    outcome = {"pass": "prequalified", "enhanced": "not_matched", "manual": "review_needed"}[result.status]
    if outcome == "not_matched" and policy.clear_miss_action == "manual":
        outcome = "review_needed"
    return outcome, {"policy_version": policy.version, "policy": policy.model_dump(mode="json"),
        "checked_at": datetime.now(UTC).isoformat(), "assessment": snapshot}


def _account_choices(profile, state) -> dict:
    choices = ((state.get("evidence") or {}).get("assessment") or {}).get("account_choices") or []
    return {quidity_documents.opaque(profile.id, "ultraflex-screen-account", choice["key"]): choice
        for choice in choices if choice.get("verified") and choice.get("key")}


def _can_continue_banking(state, choices) -> bool:
    return state.get("bank_outcome") in {"prequalified", "review_needed"} and (
        len(choices) <= 1 or bool(state.get("operating_account_key"))
    )


async def _plaid_stage(db, draft, profile) -> str:
    """Expose import progress for this verified file without requesting Plaid data."""
    if not plaid_client.enabled():
        return "not_connected"
    environment = plaid_client.environment()
    items = (await db.execute(select(
        ApplicationPlaidItem.id, ApplicationPlaidItem.status, ApplicationPlaidItem.last_pulled_at,
        ApplicationPlaidItem.next_refresh_at, ApplicationPlaidItem.update_mode_reason,
    ).where(
        ApplicationPlaidItem.profile_id == profile.id,
        ApplicationPlaidItem.environment == environment,
        ApplicationPlaidItem.status.not_in(("removed", "revoked")),
    ))).all()
    if not items:
        return "not_connected"
    reports = (await db.execute(select(
        PlaidAssetReport.status, PlaidAssetReport.source_item_ids, BucketFile.id,
    ).outerjoin(BucketFile, (BucketFile.id == PlaidAssetReport.bucket_file_id)
        & (BucketFile.bucket_id == draft.bucket_id) & BucketFile.deleted_at.is_(None)
        & (BucketFile.status == "uploaded"))
        .where(
            PlaidAssetReport.profile_id == profile.id,
            PlaidAssetReport.environment == environment,
            PlaidAssetReport.removed_at.is_(None),
        ).order_by(PlaidAssetReport.created_at.desc()))).all()
    item_ids = [item.id for item in items if item.status == "active"]
    active_ids = {str(item_id) for item_id in item_ids}
    report = next((row for row in reports if set(row.source_item_ids or []) & active_ids), None)
    if report is not None and report.status == "ingested" and report.id is not None:
        return "ready"
    statements = (await db.execute(select(
        BucketFile.statement_period, BucketFileAnalysis.status,
    ).outerjoin(BucketFileAnalysis, (BucketFileAnalysis.bucket_file_id == BucketFile.id)
        & (BucketFileAnalysis.content_hash == BucketFile.content_hash)).where(
            BucketFile.bucket_id == draft.bucket_id,
            BucketFile.application_plaid_item_id.in_(item_ids),
            BucketFile.plaid_statement_id.is_not(None),
            BucketFile.deleted_at.is_(None),
            BucketFile.status == "uploaded",
            BucketFile.document_version_status == "current",
        ))).all()
    periods = {period for period, status in statements if period and status == "completed"}
    if len(periods) >= REQUIRED_BANK_STATEMENTS:
        return "ready"
    if (report is not None and report.status in {"pending", "ready"}) or any(
        item.status == "active" and item.next_refresh_at and not item.last_pulled_at
        and not item.update_mode_reason for item in items
    ):
        return "importing"
    if any(status in {None, "pending"} for _, status in statements):
        return "analyzing"
    return "needs_attention"


async def _manual_bank_statement_count(db, draft) -> int:
    total = await db.scalar(select(func.count(func.distinct(BucketFile.content_hash)))
        .join(BucketRequestedDocument, BucketRequestedDocument.id == BucketFile.requested_document_id)
        .where(
            BucketFile.bucket_id == draft.bucket_id,
            BucketFile.source_detail == SOURCE,
            BucketFile.status == "uploaded",
            BucketFile.deleted_at.is_(None),
            BucketFile.content_type == "application/pdf",
            BucketFile.document_version_status == "current",
            BucketRequestedDocument.requirement_key == STATEMENT,
        ))
    return total or 0


async def _bank_sources(db, draft, profile, state):
    choices = [
        {"key": token, "label": choice.get("label") or "Business operating account"}
        for token, choice in _account_choices(profile, state).items()
    ]
    periods = ((state.get("evidence") or {}).get("assessment") or {}).get("periods") or []
    versions = {UUID(ref["analysis_id"]): ref for period in periods for ref in period.get("evidence", [])
        if ref.get("analysis_id") and ref.get("file_id")}
    if not versions:
        return choices, []
    rows = await db.scalars(select(BucketFileAnalysis).join(BucketFile, BucketFile.id == BucketFileAnalysis.bucket_file_id)
        .where(BucketFileAnalysis.id.in_(versions), BucketFileAnalysis.status == "completed",
            BucketFile.bucket_id == draft.bucket_id, BucketFile.deleted_at.is_(None),
            BucketFile.content_hash == BucketFileAnalysis.content_hash))
    addresses = {}
    for row in rows:
        facts = (row.analysis or {}).get("key_facts") or {}
        if not isinstance(facts, dict):
            continue
        candidate = facts.get("account_holder_address")
        if not isinstance(candidate, dict):
            continue
        try:
            address = Address.model_validate(candidate).model_dump(mode="json", exclude_none=True)
        except ValidationError:
            continue
        addresses[tuple(sorted(address.items()))] = {"source": "statement", "address": address}
    return choices, list(addresses.values())[:5]


@router.post("/bank-screen")
async def screen_bank(payload: ScreenRequest, request: Request, response: Response, db: DB):
    draft, intake, profile = await _scope(request, response, db, lock=True)
    if draft.submitted_at is not None:
        raise HTTPException(409, "The application has already been submitted.")
    requested = _account_choices(profile, case_data(intake)).get(payload.operating_account_key)
    if payload.operating_account_key and requested is None:
        raise HTTPException(409, "Refresh and select an available operating account.")
    plaid_stage = await _plaid_stage(db, draft, profile)
    manual_statement_count = await _manual_bank_statement_count(db, draft)
    if plaid_stage != "ready" and manual_statement_count < REQUIRED_BANK_STATEMENTS:
        if banking_first(draft) and draft.verification.get("bank_outcome", "pending") != "pending":
            set_banking_result(draft, "pending")
            draft.bank_qualified_at = None
            set_case(intake, bank_outcome="pending", evidence=None, operating_account_key=None)
            await sync_progress(db, draft, intake=intake)
            await db.commit()
        return {"bank_outcome": "pending", "can_continue": False, "plaid_stage": plaid_stage,
            "manual_statement_count": manual_statement_count}
    account_key = requested["key"] if requested else None
    outcome, evidence = await _check_bank(db, profile, account_key)
    draft.bank_qualified_at = datetime.now(UTC) if outcome == "prequalified" else None
    set_case(intake, bank_outcome=outcome, evidence=evidence,
        operating_account_key=evidence["assessment"].get("selected_account_key"))
    state = case_data(intake)
    choices, addresses = await _bank_sources(db, draft, profile, state)
    can_continue = _can_continue_banking(state, choices)
    set_banking_result(draft, outcome, complete=can_continue or outcome == "not_matched")
    await sync_progress(db, draft, intake=intake)
    await db.commit()
    return {
        "bank_outcome": outcome, "can_continue": can_continue,
        "plaid_stage": plaid_stage, "manual_statement_count": manual_statement_count,
        "account_choices": choices, "address_choices": addresses,
    }


@router.post("/plaid")
async def open_bank_room(request: Request, response: Response, db: DB):
    draft, _, _ = await _scope(request, response, db)
    if not plaid_client.enabled():
        raise HTTPException(409, "Bank connection is unavailable. Upload the original bank statements instead.")
    link = await application_room(db, draft)
    return {"room_url": room_url(link.token) + "?tab=banking"}


@router.post("/enhanced")
async def open_enhanced_room(payload: EnhancedRequest, request: Request, response: Response, db: DB):
    draft, intake, profile = await _scope(request, response, db, lock=True)
    require_applicant_confirmation(draft)
    require_final_email(draft)
    state = case_data(intake)
    if draft.submitted_at is not None or state.get("bank_outcome") != "not_matched":
        raise HTTPException(409, "Enhanced review is unavailable at this stage.")
    link = await application_room(db, draft, lock=True)
    selected = state.get("enhanced_program")
    if selected and selected != payload.program_key:
        raise HTTPException(409, "This application already has an enhanced review program.")
    if not selected:
        profile.funding_category = payload.program_key
        profile.program_selection_mode = "manual"
        tax_id = await read_tax_id(db, draft)
        if tax_id:
            await business_ein.record_application(db, profile, tax_id)
        set_case(intake, enhanced_program=payload.program_key)
        intake.intake_state = {**intake.intake_state, "application_completion": "client"}
        await sync_progress(db, draft, intake=intake)
        intake.intake_state = {**intake.intake_state, "ultraflex_draft_progress": {
            **intake.intake_state["ultraflex_draft_progress"], "stage": "enhanced",
        }}
        for key, name, category, multiple in ENHANCED_DOCUMENTS:
            await _requirement(db, intake.bucket_id, key, name, category, multiple=multiple)
        await db.commit()
    url = room_url(link.token) + "?tab=application"
    emailed = False
    if payload.email_resume:
        from app.services.ultraflex_notifications import send_enhanced_link

        emailed = await send_enhanced_link(db, intake, url)
    return {"room_url": url, "emailed": emailed}


def _display_review(state, delivery, now: datetime) -> dict:
    result = state.get("result")
    deadline_value = state.get("deadline")
    deadline = datetime.fromisoformat(deadline_value) if deadline_value else None
    if result:
        status = result["decision"]
    elif state.get("enhanced_program"):
        status = "enhanced"
    elif delivery is not None and delivery.status == "submitted":
        status = "submitted"
    elif state.get("submitted_at"):
        status = "manual_review" if state.get("manual_review") or (
            delivery is not None and delivery.status in {"needs_attention", "pending_completion"}
        ) else "queued"
    elif state.get("bank_outcome") == "review_needed":
        status = "manual_review"
    else:
        status = "not_submitted"
    if result:
        deadline = None
    return {
        "status": status, "server_time": now, "target_at": deadline, "result": result,
        "remaining_seconds": remaining_business_seconds(now, deadline) if deadline else None,
        "next_open_at": next_open(now) if deadline and next_open(now) > now else None,
        "overdue": bool(deadline and now >= deadline),
    }


@router.get("/status")
async def applicant_status(request: Request, response: Response, db: DB):
    draft, intake, profile = await _scope(request, response, db)
    state = case_data(intake)
    choices, addresses = await _bank_sources(db, draft, profile, state)
    plaid_stage = await _plaid_stage(db, draft, profile)
    manual_statement_count = await _manual_bank_statement_count(db, draft)
    can_continue = _can_continue_banking(state, choices)
    prior_outcome = state.get("bank_outcome", "pending")
    if not draft.submitted_at and plaid_stage != "ready" and manual_statement_count < REQUIRED_BANK_STATEMENTS:
        if banking_first(draft) or prior_outcome in {"prequalified", "review_needed"}:
            prior_outcome = "pending"
            choices = []
            addresses = []
            can_continue = False
    return {
        "bank_outcome": prior_outcome,
        "can_continue": can_continue,
        "plaid_stage": plaid_stage,
        "manual_statement_count": manual_statement_count,
        "documents": await _case_documents(db, draft),
        "review": _display_review(state, await quidity_submissions.latest(db, profile.id), datetime.now(UTC)),
        "soft_pull_confirmed": get_settings().ultraflex_soft_pull_confirmed,
        "account_choices": choices, "address_choices": addresses,
    }


@router.get("/configuration")
async def staged_configuration(response: Response):
    response.headers.update(NO_STORE)
    settings = get_settings()
    return {"enabled": settings.ultraflex_staged_enabled, "soft_pull_confirmed": settings.ultraflex_soft_pull_confirmed}


async def _persist_application(db, draft, intake, profile, application, owner_ids):
    if len(owner_ids) != len(application.owners) or list(map(str, owner_ids)) != [str(owner["id"]) for owner in draft.owners]:
        raise HTTPException(409, "Owner details changed. Review the current owners before submitting.")
    contact = application.contact
    if (
        re.sub(r"\D", "", contact.phone)[-10:] != re.sub(r"\D", "", draft.phone)[-10:]
        or " ".join(f"{contact.first_name} {contact.last_name}".split()).casefold()
        != " ".join((draft.full_name or "").split()).casefold()
        or len({str(owner.email).casefold() for owner in application.owners}) != len(application.owners)
        or any(owner.ssn_ref for owner in application.owners)
    ):
        raise HTTPException(422, "Verify the application contact and provide separate contact and identity details for each owner.")
    primary_owner_id = await db.scalar(select(ApplicationOwner.id).where(
        ApplicationOwner.profile_id == profile.id, ApplicationOwner.is_primary.is_(True),
        ApplicationOwner.archived_at.is_(None),
    ).with_for_update())
    if primary_owner_id is not None and primary_owner_id != owner_ids[0]:
        raise HTTPException(409, "An owner was added to this file by staff. Contact the application team before submitting.")
    for owner_id, owner in zip(owner_ids, application.owners, strict=True):
        row = await db.get(ApplicationOwner, owner_id)
        if row is not None and (row.profile_id != profile.id or row.archived_at is not None):
            raise HTTPException(409, "An owner is unavailable.")
        if row is None:
            row = ApplicationOwner(id=owner_id, profile_id=profile.id)
            db.add(row)
        row.first_name, row.last_name = owner.first_name, owner.last_name
        row.email, row.phone, row.ownership_pct = str(owner.email), owner.phone, owner.ownership_percentage
        row.is_primary, row.is_guarantor = owner_id == owner_ids[0], True
    intake.business_name = application.business.legal_name
    intake.requested_loan_amount = application.loan.amount_requested
    intake.loan_purpose = application.loan.purpose
    declared_business = quidity_submissions.public_business_state(
        application, draft.business.get("industry_description"), website=draft.business.get("website")
    )
    intake.intake_state = {**(intake.intake_state or {}), **declared_business}
    profile.entity_type = application.business.entity_type
    bucket = await db.get(Bucket, intake.bucket_id)
    if bucket is not None:
        bucket.name = intake.business_name
    await db.flush()


async def _with_owner_authorizations(db, draft, application: StagedCapture) -> StagedCapture:
    if len(application.owners) == 1:
        return application
    from app.services.ultraflex_owner_authorizations import identity_for

    data = application.wire()
    for index, (owner, draft_owner) in enumerate(zip(data["owners"][1:], draft.owners[1:], strict=True), start=1):
        # Only the separately authenticated owner can provide owner identity.
        for key in ("date_of_birth", "ssn", "home_address"):
            owner.pop(key, None)
        if (
            str(owner["email"]).casefold() == str(draft_owner.get("email") or "").casefold()
            and str(owner["first_name"]).casefold() == str(draft_owner.get("first_name") or "").casefold()
            and str(owner["last_name"]).casefold() == str(draft_owner.get("last_name") or "").casefold()
        ):
            identity = await identity_for(db, draft, UUID(str(draft_owner["id"])), expected_owner=application.owners[index])
            if identity is not None:
                owner.update(identity)
    try:
        return StagedCapture.model_validate(data)
    except ValidationError:
        raise HTTPException(422, "Check the applicant and owner identity details before submitting.") from None


async def _eligible_delivery_files(db, draft, profile, evidence, owner_ids):
    manifest, items, _, _ = await quidity_documents.inventory(db, profile, lock=True)
    # The evaluator's sources are the periods authorized for the initial delivery.
    periods = evidence["assessment"].get("periods", [])
    bank_sources = {
        str(source["file_id"]) for period in periods for source in period.get("evidence", [])
        if source.get("file_id")
    }
    statements = [
        item for item in items if item["file_id"] in bank_sources and item["eligible"]
        and item["document_type"] == "bank_statement" and item["_file"].content_type == "application/pdf"
        and (item["_file"].source_kind != "plaid" or item["_file"].plaid_statement_id is not None)
    ]
    newest = {}
    for item in statements:
        newest.setdefault(item["statement_month"], item)
    if len(newest) != evidence["policy"]["bank"]["required_periods"]:
        return None
    documents = await _case_documents(db, draft)
    license_files = {str(item["id"]): item["owner_id"] for item in documents if item["kind"] == "drivers_license"}
    licenses = {}
    for item in items:
        owner = license_files.get(item["file_id"])
        if owner and item["eligible"] and item["document_type"] == "drivers_license":
            licenses.setdefault(owner, item)
    if set(licenses) != set(map(str, owner_ids)):
        return None
    selected = list(newest.values()) + list(licenses.values())
    await quidity_documents.save_selection(db, profile, DocumentSelectionWrite.model_validate({
        "expected_revision": manifest.revision,
        "items": [{key: row[key] for key in ("item_id", "document_type", "statement_month")} for row in selected],
    }))
    return selected


@router.post("/submit")
async def submit_application(payload: FinalApplication, request: Request, response: Response, db: DB):
    draft, intake, profile = await _scope(request, response, db, lock=True)
    require_applicant_confirmation(draft)
    if draft.applicant_role == "representative":
        raise HTTPException(409, {
            "code": "ultraflex_owner_submission_required",
            "message": "The application team can help the business owner complete their authorization.",
        })
    previous = case_data(intake)
    delivery = await quidity_submissions.latest(db, profile.id)
    if draft.submitted_at is not None:
        return {"review": _display_review(previous, delivery, datetime.now(UTC)), "bank_outcome": previous["bank_outcome"]}
    require_final_email(draft)
    if draft.revision != payload.revision or previous.get("enhanced_program"):
        raise HTTPException(409, "Refresh and review the current application before submitting.")
    if payload.quidity_environment != quidity_client.environment():
        raise HTTPException(409, {"code": "quidity_environment_mismatch"})
    if not Decimal(50000) <= payload.application.loan.amount_requested <= Decimal(250000):
        raise HTTPException(422, "UltraFlex loan requests must be between $50,000 and $250,000.")
    tax_id = payload.application.business.tax_id.get_secret_value()
    confirmed_tax_id = await read_tax_id(db, draft)
    if confirmed_tax_id != tax_id and (confirmed_tax_id or draft.middesk_prefill_id):
        raise HTTPException(409, "Return to your business details to review the saved EIN before submitting.")
    source_identity = ultraflex_business_source.require_submittable_source(draft, payload.application.business)
    uploaded_owners = {
        item["owner_id"] for item in await _case_documents(db, draft)
        if item["kind"] == "drivers_license" and item["status"] == "uploaded"
    }
    if not set(map(str, payload.owner_ids)).issubset(uploaded_owners):
        raise HTTPException(422, "Upload the front of every owner's driver's license before submitting.")
    original_statement_count = await db.scalar(select(func.count(func.distinct(BucketFile.content_hash))).where(
        BucketFile.bucket_id == draft.bucket_id, BucketFile.deleted_at.is_(None), BucketFile.status == "uploaded",
        BucketFile.content_type == "application/pdf",
        (BucketFile.plaid_statement_id.is_not(None)) | (
            (BucketFile.source_detail == SOURCE) & BucketFile.requested_document_id.in_(select(BucketRequestedDocument.id).where(
                BucketRequestedDocument.bucket_id == draft.bucket_id, BucketRequestedDocument.requirement_key == STATEMENT,
            ))
        ),
    ))
    if original_statement_count < 3:
        raise HTTPException(422, "Provide three distinct original bank statements before submitting.")
    if len(payload.owner_ids) != len(payload.application.owners) or list(map(str, payload.owner_ids)) != [str(owner["id"]) for owner in draft.owners]:
        raise HTTPException(409, "Owner details changed. Review the current owners before submitting.")
    if any(owner.ssn_ref for owner in payload.application.owners):
        raise HTTPException(422, "Supply the primary owner's identity in this application.")
    application = await _with_owner_authorizations(db, draft, payload.application)
    if source_identity:
        application = application.model_copy(update={"business": application.business.model_copy(update=source_identity)})
    await _persist_application(db, draft, intake, profile, application, payload.owner_ids)
    outcome, evidence = await _check_bank(db, profile, previous.get("operating_account_key"))
    set_banking_result(draft, outcome, complete=True)
    if outcome == "not_matched":
        set_case(intake, bank_outcome=outcome, evidence=evidence)
        await db.commit()
        return {"review": _display_review(case_data(intake), None, datetime.now(UTC)), "bank_outcome": outcome}
    await business_ein.record_application(db, profile, tax_id)
    _, readiness = quidity_submissions.vendor_projection(application.wire())
    matches = (outcome == "prequalified" and readiness["ready"]
        and get_settings().quidity_public_enabled and quidity_client.configured())
    selected = await _eligible_delivery_files(db, draft, profile, evidence, payload.owner_ids) if matches else None
    now = datetime.now(UTC)
    audit = {"locale": draft.locale, "credit_authorized": True, "case": "ultraflex_staged"}
    if selected:
        delivery = await quidity_submissions.enqueue(
            db, profile, application, source="public_ultraflex_staged", audit=audit,
            initial_file_ids=[item["file_id"] for item in selected],
        )
    else:
        # Keep applicant identity encrypted even when staff must complete the handoff.
        delivery = await quidity_submissions.enqueue(
            db, profile, application, source="public_ultraflex_staged", audit=audit, hold_for_review=True,
        )
    due = decision_deadline(now) if selected and get_settings().ultraflex_decision_sla_enabled else None
    set_case(intake, bank_outcome=outcome, evidence=evidence, submitted_at=now.isoformat(),
        deadline=due.isoformat() if due else None, manual_review=not bool(selected),
        notifications={"email": payload.notify_email, "sms": payload.notify_sms})
    draft.submitted_at = now
    draft.revision += 1
    intake.outcome_status = "submitted"
    await sync_progress(db, draft, intake=intake)
    from app.services.concierge.response import ingest

    await ingest(db, intake, kind="submission", now=now)
    await db.commit()
    # One transient deduplication value only on the committed transition. Never
    # store it with a file or regenerate it for a retry, resume or bank review.
    return {
        "review": _display_review(case_data(intake), delivery, now),
        "bank_outcome": outcome,
        "google_submission_nonce": str(uuid4()),
    }


async def _staff_scope(db, profile_id, *, lock=False):
    stmt = select(UltraFlexDraft).where(
        UltraFlexDraft.profile_id == profile_id, UltraFlexDraft.submitted_at.is_not(None),
    )
    draft = await db.scalar(stmt.with_for_update() if lock else stmt)
    if draft is None:
        raise HTTPException(404, "No staged UltraFlex submission was found.")
    intake = await db.get(PublicUnderwritingIntake, draft.intake_id)
    profile = await db.get(ApplicationProfile, profile_id)
    if intake is None or intake.archived_at or profile is None:
        raise HTTPException(404, "The application is unavailable.")
    return draft, intake, profile


@admin_router.post("/{profile_id}/resume-email")
async def staff_resume_email(profile_id: UUID, request: Request, response: Response, db: DB, user: Admin):
    from app.services.ultraflex_sessions import request_staff_resume

    response.headers.update(NO_STORE)
    draft = await db.scalar(select(UltraFlexDraft).where(UltraFlexDraft.profile_id == profile_id).with_for_update())
    intake = await db.get(PublicUnderwritingIntake, draft.intake_id) if draft else None
    if intake is None or intake.archived_at or intake.client_contact_suppressed:
        raise HTTPException(404, "The applicant's contact is unavailable.")
    if not await request_staff_resume(db, request, draft):
        raise HTTPException(503, "The resume email could not be delivered.")
    db.add(Activity(client_id=intake.client_id, actor_id=user.id, actor_label="staff",
        kind="ultraflex.resume_sent", summary="Sent UltraFlex application resume instructions",
        payload={"intake_id": str(intake.id), "profile_id": str(profile_id)}))
    await db.commit()
    return {"sent": True}


@admin_router.get("/{profile_id}")
async def review_for_staff(profile_id: UUID, response: Response, db: DB, _: Admin):
    response.headers.update(NO_STORE)
    draft, intake, profile = await _staff_scope(db, profile_id)
    state = case_data(intake)
    proof = await db.scalars(select(BucketFile).where(
        BucketFile.bucket_id == draft.bucket_id, BucketFile.status == "uploaded",
        BucketFile.uploaded_by_user_id.is_not(None), BucketFile.deleted_at.is_(None),
    ).order_by(BucketFile.created_at.desc()).limit(100))
    delivery = await quidity_submissions.latest(db, profile.id)
    return {
        **_display_review(state, delivery, datetime.now(UTC)),
        "bank_outcome": state.get("bank_outcome"),
        "bank_evidence": state.get("evidence"),
        "can_record_decision": bool(delivery and delivery.status == "submitted" and delivery.reference_id and not state.get("result")),
        "can_release": bool(delivery and delivery.status == "pending_completion" and (delivery.readiness or {}).get("ultraflex_held_for_review")),
        "evidence_files": [{"id": file.id, "name": file.file_name} for file in proof],
    }


@admin_router.post("/{profile_id}/decision")
async def publish_lender_decision(profile_id: UUID, payload: LenderDecision, response: Response, db: DB, user: Admin):
    response.headers.update(NO_STORE)
    draft, intake, profile = await _staff_scope(db, profile_id, lock=True)
    state = case_data(intake)
    delivery = await quidity_submissions.latest(db, profile.id)
    if state.get("result") or delivery is None or delivery.status != "submitted" or not delivery.reference_id:
        raise HTTPException(409, "An accepted Quidity application is required before posting a lender decision.")
    file = await db.get(BucketFile, payload.evidence_file_id)
    if (
        file is None or file.bucket_id != draft.bucket_id or file.status != "uploaded"
        or file.deleted_at or file.uploaded_by_user_id is None
    ):
        raise HTTPException(422, "Attach the lender decision to this application first.")
    result = {"decision": payload.decision}
    if payload.approved_amount is not None:
        result["approved_amount"] = float(payload.approved_amount)
        await _requirement(db, draft.bucket_id, CLOSING_CHECK, "Voided business check", "voided_check")
    now = datetime.now(UTC)
    set_case(intake, result=result, result_recorded_at=now.isoformat(),
        decision_proof={"file_id": str(file.id), "actor_id": str(user.id), "reference": delivery.reference_id})
    quidity_submissions.activity(db, profile, "decision_published", actor_id=str(user.id),
        document_id=str(file.id), decision=payload.decision, reference_id=delivery.reference_id)
    await db.commit()
    return _display_review(case_data(intake), delivery, now)


@admin_router.post("/{profile_id}/release")
async def release_manual_review(profile_id: UUID, payload: ManualRelease, response: Response, db: DB, user: Admin):
    response.headers.update(NO_STORE)
    draft, intake, profile = await _staff_scope(db, profile_id, lock=True)
    saved = await db.scalar(select(QuiditySubmission)
        .options(undefer(QuiditySubmission.encrypted_payload))
        .where(QuiditySubmission.profile_id == profile.id)
        .order_by(QuiditySubmission.created_at.desc()).limit(1).with_for_update())
    if (
        saved is None or saved.status != "pending_completion" or saved.attempts
        or not (saved.readiness or {}).get("ultraflex_held_for_review")
        or saved.environment != quidity_client.environment()
        or not get_settings().quidity_public_enabled or not quidity_client.configured()
    ):
        raise HTTPException(409, "This application cannot be released to Quidity.")
    data = await quidity_submissions.decrypt(profile.id, saved.id, saved.encrypted_payload)
    captured = StagedCapture.model_validate({key: data[key] for key in ("business", "contact", "loan", "owners", "sole_twenty_percent_owner") if key in data})
    refreshed = await _with_owner_authorizations(db, draft, captured)
    data = {**data, **refreshed.wire()}
    _, readiness = quidity_submissions.vendor_projection(data)
    if not readiness["ready"]:
        raise HTTPException(422, "Complete the lender-required application details before release.")
    state = case_data(intake)
    _, bank = await _check_bank(db, profile, state.get("operating_account_key"))
    selected = await _eligible_delivery_files(db, draft, profile, bank, [UUID(str(owner["id"])) for owner in draft.owners])
    if not selected:
        raise HTTPException(422, "Confirm the three statement periods and each owner's license before release.")
    await quidity_documents.bind_initial(db, profile, saved, file_ids=[item["file_id"] for item in selected])
    now = datetime.now(UTC)
    saved.encrypted_payload = await quidity_submissions.encrypt(profile.id, saved.id, data)
    saved.payload_hash = hashlib.sha256(quidity_submissions.canonical(data)).hexdigest()
    saved.status, saved.readiness, saved.next_attempt_at = "queued", readiness, now
    set_case(intake, manual_review=False, release={"actor_id": str(user.id), "reason": payload.reason, "at": now.isoformat()})
    quidity_submissions.activity(db, profile, "staged_release", actor_id=str(user.id), submission_id=str(saved.id))
    await db.commit()
    return _display_review(case_data(intake), saved, now)


async def require_closing_check(db, profile):
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    if intake is None or not case_data(intake).get("submitted_at"):
        return
    items, _, _ = await quidity_documents.discover(db, profile)
    if not any(item["eligible"] and item["document_type"] == "voided_check" for item in items):
        raise HTTPException(422, "An accepted voided business check is required before closing UltraFlex.")
