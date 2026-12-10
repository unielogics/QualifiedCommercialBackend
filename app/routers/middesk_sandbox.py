"""Staff-only fixture runs and a separately authenticated sandbox webhook."""

import hashlib
import hmac
import json
import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.middesk_sandbox import (
    MiddeskMonitoringRead,
    MiddeskMonitoringTarget,
    MiddeskMonitoringUpdate,
    MiddeskRead,
    MiddeskRunRead,
    MiddeskRunRequest,
)
from app.services import application_profiles as profiles
from app.services import middesk_monitoring
from app.services import middesk_sandbox as service
from app.services.middesk_sandbox_client import allowed_profile_ids, configuration_error

router = APIRouter(prefix="/application-profiles", tags=["middesk-sandbox"])
webhook_router = APIRouter(prefix="/webhooks/middesk", tags=["middesk-sandbox"])
MAX_WEBHOOK_BODY = 1_000_000
DB = Annotated[AsyncSession, Depends(get_db)]


def require_staff(user) -> None:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriting role required.")


@router.get("/{profile_id}/middesk", response_model=MiddeskRead)
async def get_middesk(profile_id: UUID, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        return MiddeskRead(enabled=False, block_reason="pilot_file_required")
    await profiles.load_profile(db, profile_id, user)
    return await service.read(db, profile_id)


@router.patch("/{profile_id}/middesk/monitoring", response_model=MiddeskMonitoringRead)
async def update_monitoring(profile_id: UUID, payload: MiddeskMonitoringUpdate, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    await profiles.load_profile(db, profile_id, user)
    return await middesk_monitoring.set_monitoring(
        db, profile_id, payload.run_id, enabled=payload.enabled,
    )


@router.post("/{profile_id}/middesk/monitoring/check", response_model=MiddeskMonitoringRead)
async def check_monitoring(profile_id: UUID, payload: MiddeskMonitoringTarget, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    await profiles.load_profile(db, profile_id, user)
    return await middesk_monitoring.check_now(db, profile_id, payload.run_id)


@router.post("/{profile_id}/middesk/runs", response_model=MiddeskRunRead)
async def start_middesk(profile_id: UUID, payload: MiddeskRunRequest, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    profile = await profiles.load_profile(db, profile_id, user)
    return await service.start(db, profile, user, payload)


@router.post("/{profile_id}/middesk/runs/{run_id}/refresh", response_model=MiddeskRunRead)
async def refresh_middesk(profile_id: UUID, run_id: UUID, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    await profiles.load_profile(db, profile_id, user)
    return await service.refresh(db, profile_id, run_id)


@router.get(
    "/{profile_id}/middesk/runs/{run_id}/report.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def get_middesk_report(profile_id: UUID, run_id: UUID, user: CurrentUser, db: DB):
    require_staff(user)
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    await profiles.load_profile(db, profile_id, user)
    pdf = await service.read_report(db, profile_id, run_id)
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="middesk-sandbox-{run_id}.pdf"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@webhook_router.post("/sandbox")
async def receive_middesk(request: Request, db: DB):
    settings = get_settings()
    secret = settings.middesk_sandbox_webhook_secret.get_secret_value()
    if configuration_error():
        raise HTTPException(503, "Middesk sandbox webhook is not enabled.")
    pieces, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_WEBHOOK_BODY:
            raise HTTPException(413, "Middesk event body is too large.")
        pieces.append(chunk)
    raw = b"".join(pieces)
    supplied = request.headers.get("X-Middesk-Signature-256", "")
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", supplied) or not hmac.compare_digest(
        supplied.lower(), expected
    ):
        raise HTTPException(403, "Invalid Middesk sandbox signature.")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid Middesk event JSON.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid Middesk event.")
    if not isinstance(payload.get("type"), str):
        raise HTTPException(400, "Invalid Middesk event type.")
    if payload["type"] not in service.EVENT_TYPES:
        return {"received": True, "ignored": True}
    await service.receive_event(db, payload, raw)
    return {"received": True, "ignored": False}
