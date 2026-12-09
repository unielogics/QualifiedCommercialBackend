"""Client-safe report actions for a PIN-protected Screening blueprint."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.dealer_os.services import client_room
from app.models.blueprint import BlueprintDelivery
from app.models.bucket import BucketShare
from app.models.public_underwriting_intake import PublicUnderwritingIntake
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
    content_type: str = Field(default="application/pdf", max_length=160)
    size_bytes: int = Field(ge=1, le=40 * 1024 * 1024)
    idempotency_key: UUID


class UploadComplete(Access):
    file_id: UUID


class RoomAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_token: str = Field(min_length=16, max_length=255, repr=False)
    passcode: str = Field(min_length=1, max_length=20, repr=False)
    snapshot_id: UUID | None = None


async def _owner(db, token, lock=False):
    intake, profile, link = await sessions.authorize(db, token, lock=lock)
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
    client_room.require_passcode_setup(link)
    return intake, profile, link


@router.post("/report")
async def report(payload: Access, db: AsyncSession = Depends(get_db)):
    intake, profile, _ = await _owner(db, payload.blueprint_token, True)
    row = await reports.snapshot_for(db, intake, profile)
    await db.commit()
    return reports.snapshot_read(row)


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


@router.post("/upload-init")
async def upload_init(payload: UploadInit, request: Request, db: AsyncSession = Depends(get_db)):
    import app.routers.dealer_ai_intake as core

    intake, _, _ = await _owner(db, payload.blueprint_token)
    if payload.content_type not in {"application/pdf", "image/jpeg", "image/png", "image/heic"}:
        raise HTTPException(422, "Upload a PDF or a supported return image")
    return await core._start_upload(
        db,
        intake,
        core.DealerFileUploadInit(**payload.model_dump(exclude={"blueprint_token"})),
        request,
        actor_name=intake.full_name,
        actor_email=intake.email,
        source_kind="client_room",
        source_detail="Blueprint tax-return upload",
    )


@router.post("/upload-complete")
async def upload_complete(
    payload: UploadComplete, request: Request, db: AsyncSession = Depends(get_db)
):
    import app.routers.dealer_ai_intake as core
    from app.schemas.bucket import BucketFileRead

    intake, _, _ = await _owner(db, payload.blueprint_token)
    file = await core._complete_upload(
        db,
        intake,
        core.DealerUploadComplete(file_id=payload.file_id),
        request,
        actor_name=intake.full_name,
        actor_email=intake.email,
    )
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
async def room_report(payload: RoomAccess, request: Request, db: AsyncSession = Depends(get_db)):
    intake, profile, _ = await _room(db, payload, request)
    row = await reports.snapshot_for(db, intake, profile)
    await db.commit()
    result = reports.snapshot_read(row)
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
