"""Client-safe report actions for a PIN-protected Screening blueprint."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.dealer_os.services import client_room
from app.models.blueprint import BlueprintDelivery
from app.models.bucket import BucketFile, BucketRequestedDocument, BucketShare
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import blueprint_mobile, blueprint_verification, working_capital_alerts
from app.services import blueprint_reports as reports
from app.services import blueprint_sessions as sessions

# ruff: noqa: B008


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


router = APIRouter(
    prefix="/public/resources/blueprint",
    tags=["funding-blueprint"],
    dependencies=[Depends(no_store)],
)


class Access(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blueprint_token: str = Field(min_length=32, max_length=255, repr=False)


class PdfAccess(Access):
    snapshot_id: UUID | None = None


class ShareAccess(Access):
    snapshot_id: UUID
    accountant_name: str = Field(min_length=2, max_length=180)
    accountant_email: EmailStr
    share_authorized: Literal[True]
    idempotency_key: UUID


class ShareAction(Access):
    delivery_id: UUID


class ReferralAccess(Access):
    requested: Literal[True]


class UploadInit(Access):
    file_name: str = Field(min_length=1, max_length=255)
    document_kind: Literal["bank_statement", "tax_return"] | None = None
    content_type: str = Field(default="application/pdf", max_length=160)
    size_bytes: int = Field(ge=1, le=40 * 1024 * 1024)
    idempotency_key: UUID


class TaxPacket(Access):
    file_ids: list[UUID] = Field(min_length=1, max_length=20)


class RoomTaxPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_token: str = Field(min_length=16, max_length=255, repr=False)
    passcode: str = Field(min_length=1, max_length=20, repr=False)
    file_ids: list[UUID] = Field(min_length=1, max_length=20)


class UploadComplete(Access):
    file_id: UUID


class RoomPhotoUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_token: str = Field(min_length=16, max_length=255, repr=False)
    passcode: str = Field(min_length=1, max_length=20, repr=False)
    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(max_length=160)
    size_bytes: int = Field(ge=1, le=12 * 1024 * 1024)
    idempotency_key: UUID


class RoomPhotoComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_token: str = Field(min_length=16, max_length=255, repr=False)
    passcode: str = Field(min_length=1, max_length=20, repr=False)
    file_id: UUID


class RoomAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_token: str = Field(min_length=16, max_length=255, repr=False)
    passcode: str = Field(min_length=1, max_length=20, repr=False)
    snapshot_id: UUID | None = None


async def _owner(db, token, lock=False):
    intake, profile, link = await sessions.authorize(db, token, lock=lock)
    blueprint_verification.require_sms(intake)
    client_room.require_passcode_setup(link)
    return intake, profile, link


async def _room(db, payload, request):
    from app.routers.application_profiles import _public_application_room

    link, profile = await _public_application_room(
        db, payload.room_token, payload.passcode, request
    )
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    if (
        intake is None
        or intake.bucket_id != link.bucket_id
        or intake.bucket_upload_link_id != link.id
        or (intake.intake_state or {}).get("experience_mode") != "blueprint"
    ):
        raise HTTPException(404, "Blueprint room not found")
    blueprint_verification.require_sms(intake)
    client_room.require_passcode_setup(link)
    return intake, profile, link


@router.post("/progress")
async def mobile_progress(payload: Access, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await sessions.authorize(db, payload.blueprint_token)
    if not blueprint_verification.mobile(intake):
        raise HTTPException(404, "Mobile playbook unavailable.")
    answers = sessions.blueprint_data(intake).get("answers") or {}
    evidence = await reports.suggested_evidence(db, intake)
    return blueprint_mobile.evidence_progress(answers, evidence)


@router.post("/tax-packet")
async def tax_packet(payload: TaxPacket, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, link = await sessions.authorize(db, payload.blueprint_token, lock=True)
    if not blueprint_verification.mobile(intake):
        raise HTTPException(404, "Mobile playbook unavailable.")
    return await blueprint_mobile.create_tax_packet(db, intake, link, payload.file_ids, request)


@router.post("/room/tax-packet")
async def room_tax_packet(payload: RoomTaxPacket, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, link = await _room(db, payload, request)
    intake = (await db.execute(select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id == intake.id)
                              .with_for_update().execution_options(populate_existing=True))).scalar_one()
    if not blueprint_verification.mobile(intake):
        raise HTTPException(404, "Mobile playbook unavailable.")
    return await blueprint_mobile.create_tax_packet(db, intake, link, payload.file_ids, request)


@router.post("/room/photo-init")
async def room_photo_init(payload: RoomPhotoUpload, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, link = await _room(db, payload, request)
    if not blueprint_verification.mobile(intake) or payload.content_type not in blueprint_mobile.IMAGE_TYPES:
        raise HTTPException(422, "Add a JPG, PNG or WebP image of the tax return.")
    from app.routers import dealer_ai_intake as core

    doc = (await db.execute(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == link.bucket_id,
        BucketRequestedDocument.requirement_key == "business_tax_return",
        BucketRequestedDocument.status != "not_applicable",
    ).limit(1))).scalar_one_or_none()
    if doc is None:
        raise HTTPException(409, "The return request is unavailable.")
    return await core._start_upload(db, intake, core.DealerFileUploadInit(
        **payload.model_dump(exclude={"room_token", "passcode"}), requested_document_id=doc.id), request,
        actor_name=intake.full_name, actor_email=intake.email, source_kind="client_room",
        source_detail=blueprint_mobile.PHOTO_SOURCE)


@router.post("/room/photo-complete")
async def room_photo_complete(payload: RoomPhotoComplete, request: Request, db: AsyncSession = Depends(get_db)):
    from app.routers import dealer_ai_intake as core

    intake, _, link = await _room(db, payload, request)
    file = await db.get(BucketFile, payload.file_id)
    if (not blueprint_verification.mobile(intake) or file is None or file.bucket_id != intake.bucket_id
            or file.upload_link_id != link.id or file.source_detail != blueprint_mobile.PHOTO_SOURCE):
        raise HTTPException(404, "Return photo not found.")
    await core._complete_upload(db, intake, core.DealerUploadComplete(file_id=file.id), request,
                                actor_name=intake.full_name, actor_email=intake.email)
    return {"id": str(file.id), "status": file.status}


async def _save_report(db, intake, profile, background: BackgroundTasks):
    row, receipt = await reports.snapshot_for(db, intake, profile)
    await db.commit()
    if receipt is not None:
        background.add_task(working_capital_alerts.deliver_receipt, receipt)
    return row


@router.post("/report")
async def report(payload: Access, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    intake, profile, _ = await _owner(db, payload.blueprint_token, True)
    row = await _save_report(db, intake, profile, background)
    result = reports.snapshot_read(row)
    if blueprint_verification.mobile(intake):
        result["cover_url"] = reports.cover_url(intake, row)
    return result


@router.post("/pdf")
async def pdf(payload: PdfAccess, response: Response, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token)
    result = await reports.pdf_link(db, intake, payload.snapshot_id)
    if "url" not in result:
        response.status_code = 202
    return result


@router.post("/evidence")
async def evidence(payload: Access, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token)
    return await reports.suggested_evidence(db, intake)


_PLAYBOOK_DOCUMENTS = {"bank_statement": "bank_statements", "tax_return": "business_tax_return"}
_PLAYBOOK_UPLOADS = {"Blueprint bank-statement upload", "Blueprint tax-return upload"}


@router.post("/upload-init")
async def upload_init(payload: UploadInit, request: Request, db: AsyncSession = Depends(get_db)):
    import app.routers.dealer_ai_intake as core

    intake, _, link = await sessions.authorize(db, payload.blueprint_token)
    mobile = blueprint_verification.mobile(intake)
    tax_photo = payload.content_type in blueprint_mobile.IMAGE_TYPES
    if mobile and (payload.document_kind != "tax_return" or not (tax_photo or payload.content_type == "application/pdf")
                   or tax_photo and payload.size_bytes > 12 * 1024 * 1024):
        raise HTTPException(422, "Add a tax-return PDF or photos in JPG, PNG or WebP format.")
    # A scoped blueprint token can supply a new document before PIN setup.
    # Reading source analysis, downloading and sharing still use _owner.
    if payload.document_kind is None:
        client_room.require_passcode_setup(link)
    if payload.document_kind == "bank_statement" and payload.content_type != "application/pdf":
        raise HTTPException(422, "Upload a business bank statement PDF")
    if payload.content_type not in {"application/pdf", "image/jpeg", "image/png", "image/heic", *blueprint_mobile.IMAGE_TYPES}:
        raise HTTPException(422, "Upload a PDF or a supported return image")

    doc = None
    if payload.document_kind is not None:
        doc = (await db.execute(select(BucketRequestedDocument).where(
            BucketRequestedDocument.bucket_id == intake.bucket_id,
            BucketRequestedDocument.requirement_key == _PLAYBOOK_DOCUMENTS[payload.document_kind],
            BucketRequestedDocument.status != "not_applicable",
        ).limit(1))).scalar_one_or_none()
        if doc is None:
            raise HTTPException(409, "The document request is unavailable. Refresh your playbook and retry.")
    label = ("Blueprint bank-statement upload" if payload.document_kind == "bank_statement"
             else blueprint_mobile.PHOTO_SOURCE if mobile and tax_photo else "Blueprint tax-return upload")
    return await core._start_upload(
        db,
        intake,
        core.DealerFileUploadInit(
            **payload.model_dump(exclude={"blueprint_token", "document_kind"}),
            requested_document_id=doc.id if doc is not None else None,
        ),
        request,
        actor_name=intake.full_name,
        actor_email=intake.email,
        source_kind="client_room",
        source_detail=label,
    )


@router.post("/upload-complete")
async def upload_complete(
    payload: UploadComplete, request: Request, db: AsyncSession = Depends(get_db)
):
    import app.routers.dealer_ai_intake as core
    from app.schemas.bucket import BucketFileRead

    intake, _, link = await sessions.authorize(db, payload.blueprint_token)
    pre_pin = client_room.passcode_needs_setup(link)
    if pre_pin:
        pending = await db.get(BucketFile, payload.file_id)
        if (pending is None or pending.bucket_id != intake.bucket_id or pending.upload_link_id != link.id
                or pending.source_detail not in {*_PLAYBOOK_UPLOADS, blueprint_mobile.PHOTO_SOURCE} or pending.requested_document_id is None):
            raise HTTPException(404, "Upload not found in this playbook")
    file = await core._complete_upload(
        db,
        intake,
        core.DealerUploadComplete(file_id=payload.file_id),
        request,
        actor_name=intake.full_name,
        actor_email=intake.email,
    )
    if pre_pin or blueprint_verification.mobile(intake):
        return {"id": str(file.id), "status": file.status}
    return BucketFileRead.model_validate(file)


@router.post("/share", status_code=202)
async def share(payload: ShareAccess, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token, True)
    row = await reports.create_share(
        db,
        intake,
        payload.snapshot_id,
        payload.accountant_name.strip(),
        str(payload.accountant_email).casefold(),
        payload.idempotency_key,
    )
    await db.commit()
    return {"delivery_id": str(row.id), "share_id": str(row.share_id), "status": row.status}


@router.post("/shares")
async def shares(payload: Access, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token)
    rows = (
        (
            await db.execute(
                select(BlueprintDelivery)
                .where(
                    BlueprintDelivery.intake_id == intake.id, BlueprintDelivery.kind == "accountant"
                )
                .order_by(BlueprintDelivery.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "shares": [
            {
                "delivery_id": str(r.id),
                "recipient_name": r.recipient_name,
                "recipient_email": r.recipient_email,
                "snapshot_id": str(r.snapshot_id),
                "status": r.status,
            }
            for r in rows
        ]
    }


@router.post("/share/revoke")
async def revoke(payload: ShareAction, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token, True)
    row = await db.get(BlueprintDelivery, payload.delivery_id)
    if row is None or row.intake_id != intake.id or row.kind != "accountant":
        raise HTTPException(404, "Share not found")
    grant = await db.get(BucketShare, row.share_id)
    if grant:
        grant.status = "revoked"
    row.status = "revoked"
    await db.commit()
    return {"status": "revoked"}


@router.post("/referral", status_code=202)
async def referral(payload: ReferralAccess, db: AsyncSession = Depends(get_db)):
    from datetime import UTC, datetime

    intake, profile, _ = await _owner(db, payload.blueprint_token, True)
    state = dict(intake.intake_state or {})
    if not state.get("blueprint_accountant_referral"):
        state["blueprint_accountant_referral"] = {
            "status": "requested",
            "requested_at": datetime.now(UTC).isoformat(),
            "financial_sharing_authorized": False,
        }
        intake.intake_state = state
        from app.services.application_profiles import log_profile_action

        await log_profile_action(
            db,
            profile,
            None,
            "blueprint.accountant_referral_requested",
            "Client requested an accountant introduction; no financial documents shared",
        )
    await db.commit()
    return {"status": "requested"}


@router.post("/room/report")
async def room_report(payload: RoomAccess, request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    intake, profile, _ = await _room(db, payload, request)
    row = await _save_report(db, intake, profile, background)
    result = reports.snapshot_read(row)
    result["mobile"] = blueprint_verification.mobile(intake)
    progress = (intake.intake_state or {}).get("blueprint", {})
    result["progress"] = {
        key: progress.get(key) for key in ("revision", "current_step", "answers", "updated_at")
    }
    return result


@router.post("/room/pdf")
async def room_pdf(
    payload: RoomAccess, request: Request, response: Response, db: AsyncSession = Depends(get_db)
):
    intake, _, _ = await _room(db, payload, request)
    result = await reports.pdf_link(db, intake, payload.snapshot_id)
    if "url" not in result:
        response.status_code = 202
    return result


class RoomSave(RoomAccess):
    expected_revision: int = Field(ge=1)
    answers: dict = Field(default_factory=dict)


class RoomForecast(RoomAccess):
    expected_revision: int | None = Field(default=None, ge=1)
    drivers: dict | None = None
    monthly_actuals: dict | None = None
    calendar_year_confirmed: bool | None = None
    confirmed_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cpa_review: dict | None = None
    post_funding: dict | None = None


@router.post("/room/forecast")
async def room_forecast(payload: RoomForecast, request: Request, db: AsyncSession = Depends(get_db)):
    from datetime import UTC, datetime

    from app.services.blueprint_forecast import (
        DRIVERS,
        MONTH_FIELDS,
        clean_post_funding,
        forecast_preview,
    )
    from app.services.resource_assessments import validate_json_object

    intake, _, _ = await _room(db, payload, request)
    if not blueprint_verification.mobile(intake):
        raise HTTPException(404, "Forecast review is unavailable for this playbook.")
    editing = payload.expected_revision is not None
    if editing:
        intake = (await db.execute(select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id == intake.id)
                                  .with_for_update().execution_options(populate_existing=True))).scalar_one()
        blueprint_verification.require_sms(intake)
    data = dict(sessions.blueprint_data(intake))
    answers = dict(data.get("answers") or {})
    if editing:
        sessions._reject_revision(data, payload.expected_revision)
        if payload.drivers is not None:
            answers["forecast_drivers"] = {key: payload.drivers[key] for key in DRIVERS if key in payload.drivers}
        if payload.monthly_actuals is not None:
            answers["forecast_monthly_actuals"] = {
                key: {field: row[field] for field in MONTH_FIELDS if field in row}
                for key, row in payload.monthly_actuals.items() if isinstance(row, dict) and len(key) == 7
            }
        if payload.post_funding is not None:
            answers["forecast_post_funding"] = clean_post_funding(payload.post_funding)
        if payload.calendar_year_confirmed is not None:
            answers["forecast_calendar_year_confirmed"] = payload.calendar_year_confirmed
    validate_json_object(answers)
    evidence = await reports.suggested_evidence(db, intake, answers=answers)
    draft = forecast_preview(blueprint_mobile.assessable_answers(intake, answers, evidence), evidence)
    if editing:
        if payload.confirmed_fingerprint:
            if not draft["ready_for_review"] or payload.confirmed_fingerprint != draft["fingerprint"]:
                raise HTTPException(409, "Refresh the forecast and review the latest evidence before confirming.")
            answers["forecast_confirmed_fingerprint"] = draft["fingerprint"]
            draft["confirmed"] = True
        if payload.cpa_review is not None:
            if not draft["confirmed"]:
                raise HTTPException(422, "Confirm the forecast assumptions before adding an accountant-reviewed what-if.")
            from app.services.blueprint_forecast import allowed_tax_what_if

            answers["forecast_cpa_review"] = {**payload.cpa_review, "forecast_fingerprint": draft["fingerprint"]}
            if not allowed_tax_what_if(answers, draft):
                raise HTTPException(422, "Add the accountant's documented alternative, source, and supported amount.")
        validate_json_object(answers)
        data.update(answers=answers, revision=data.get("revision", 1) + 1, updated_at=datetime.now(UTC).isoformat())
        intake.intake_state = {**intake.intake_state, "blueprint": data}
        await db.commit()
    return {"forecast": draft, "revision": data.get("revision", 1),
            "drivers": answers.get("forecast_drivers") or {}, "monthly_actuals": answers.get("forecast_monthly_actuals") or {},
            "calendar_year_confirmed": answers.get("forecast_calendar_year_confirmed") is True,
            "cpa_review": answers.get("forecast_cpa_review"), "post_funding": answers.get("forecast_post_funding")}


@router.post("/email", status_code=202)
async def email_pdf(payload: PdfAccess, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _owner(db, payload.blueprint_token, True)
    if not blueprint_verification.mobile(intake) or not blueprint_verification.confirmed(intake, "email"):
        raise HTTPException(403, "Verify your email address to request delivery.")
    row = await reports.scoped_snapshot(db, intake, payload.snapshot_id)
    if row.pdf_status != "ready":
        raise HTTPException(409, "Your PDF is still being prepared.")
    await reports.queue_owner_delivery(db, intake, row)
    await db.commit()
    return {"status": "queued"}


class RoomShare(RoomAccess):
    snapshot_id: UUID
    accountant_name: str = Field(min_length=2, max_length=180)
    accountant_email: EmailStr
    share_authorized: Literal[True]
    idempotency_key: UUID


@router.post("/room/save")
async def room_save(payload: RoomSave, request: Request, db: AsyncSession = Depends(get_db)):
    from types import SimpleNamespace

    intake, profile, link = await _room(db, payload, request)
    intake = (
        await db.execute(
            select(PublicUnderwritingIntake)
            .where(PublicUnderwritingIntake.id == intake.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    patch = SimpleNamespace(
        expected_revision=payload.expected_revision,
        answers=payload.answers,
        current_step=None,
        contact=None,
    )
    return await sessions.save_authorized(db, intake, profile, link, patch)


@router.post("/room/share", status_code=202)
async def room_share(payload: RoomShare, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _room(db, payload, request)
    row = await reports.create_share(
        db,
        intake,
        payload.snapshot_id,
        payload.accountant_name.strip(),
        str(payload.accountant_email).casefold(),
        payload.idempotency_key,
    )
    await db.commit()
    return {"delivery_id": str(row.id), "share_id": str(row.share_id), "status": row.status}


@router.post("/room/evidence")
async def room_evidence(payload: RoomAccess, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _room(db, payload, request)
    return await reports.suggested_evidence(db, intake)


class RoomShareAction(RoomAccess):
    delivery_id: UUID


@router.post("/room/shares")
async def room_shares(payload: RoomAccess, request: Request, db: AsyncSession = Depends(get_db)):
    intake, _, _ = await _room(db, payload, request)
    rows = (
        (
            await db.execute(
                select(BlueprintDelivery)
                .where(
                    BlueprintDelivery.intake_id == intake.id, BlueprintDelivery.kind == "accountant"
                )
                .order_by(BlueprintDelivery.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "shares": [
            {
                "delivery_id": str(r.id),
                "recipient_name": r.recipient_name,
                "recipient_email": r.recipient_email,
                "status": r.status,
            }
            for r in rows
        ]
    }


@router.post("/room/share/revoke")
async def room_revoke(
    payload: RoomShareAction, request: Request, db: AsyncSession = Depends(get_db)
):
    intake, _, _ = await _room(db, payload, request)
    row = await db.get(BlueprintDelivery, payload.delivery_id)
    if row is None or row.intake_id != intake.id or row.kind != "accountant":
        raise HTTPException(404, "Share not found")
    grant = await db.get(BucketShare, row.share_id)
    if grant:
        grant.status = "revoked"
    row.status = "revoked"
    await db.commit()
    return {"status": "revoked"}


@router.post("/room/referral", status_code=202)
async def room_referral(payload: RoomAccess, request: Request, db: AsyncSession = Depends(get_db)):
    from datetime import UTC, datetime

    from app.services.application_profiles import log_profile_action

    intake, profile, _ = await _room(db, payload, request)
    await db.execute(
        select(PublicUnderwritingIntake.id)
        .where(PublicUnderwritingIntake.id == intake.id)
        .with_for_update()
    )
    state = dict(intake.intake_state or {})
    if not state.get("blueprint_accountant_referral"):
        state["blueprint_accountant_referral"] = {
            "status": "requested",
            "requested_at": datetime.now(UTC).isoformat(),
            "financial_sharing_authorized": False,
        }
        intake.intake_state = state
        await log_profile_action(
            db,
            profile,
            None,
            "blueprint.accountant_referral_requested",
            "Client requested an accountant introduction; no financial documents shared",
        )
    await db.commit()
    return {"status": "requested"}


@router.post("/room/retry-pdf", status_code=202)
async def room_retry_pdf(payload: RoomAccess, request: Request, db: AsyncSession = Depends(get_db)):
    from datetime import UTC, datetime

    intake, _, _ = await _room(db, payload, request)
    row = await reports.scoped_snapshot(db, intake, payload.snapshot_id)
    if row.pdf_status == "failed":
        row.pdf_status, row.attempts, row.next_attempt_at, row.error = (
            "queued",
            0,
            datetime.now(UTC),
            None,
        )
    await db.commit()
    return {"status": row.pdf_status}
