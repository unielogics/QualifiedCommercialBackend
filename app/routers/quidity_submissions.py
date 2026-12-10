"""Underwriting-controlled Quidity handoff on an existing internal application file."""

from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.db import get_db
from app.deps import require_role
from app.enums import Role
from app.models.user import User
from app.schemas.quidity_documents import DocumentSelectionWrite, DocumentSend
from app.schemas.quidity_submission import ManualSubmission, SafeValidationRoute
from app.services import application_profiles
from app.services import quidity_documents as documents
from app.services import quidity_submissions as service

router = APIRouter(
    prefix="/application-profiles", tags=["quidity"], route_class=SafeValidationRoute
)
Db = Annotated[AsyncSession, Depends(get_db)]
Underwriter = Annotated[User, Depends(require_role(Role.SUPER_ADMIN, Role.LOAN_EXEC))]


@router.get("/{profile_id}/quidity")
async def read(profile_id: UUID, response: Response, db: Db, user: Underwriter):
    response.headers["Cache-Control"] = "no-store"
    profile = await application_profiles.load_profile(db, profile_id, user)
    return await service.state(db, profile)


@router.put("/{profile_id}/quidity/documents/selection")
async def save_document_selection(
    profile_id: UUID,
    payload: DocumentSelectionWrite,
    response: Response,
    db: Db,
    user: Underwriter,
):
    response.headers["Cache-Control"] = "no-store"
    profile = await application_profiles.load_profile(db, profile_id, user)
    await documents.save_selection(db, profile, payload)
    await db.commit()
    return await service.state(db, profile)


@router.post("/{profile_id}/quidity/documents/send")
async def send_documents(
    profile_id: UUID,
    payload: DocumentSend,
    response: Response,
    db: Db,
    user: Underwriter,
):
    response.headers["Cache-Control"] = "no-store"
    profile = await application_profiles.load_profile(db, profile_id, user)
    await documents.queue_selected(
        db, profile, expected_revision=payload.expected_revision, actor_id=user.id
    )
    await db.commit()
    # The durable worker drains committed uploads without tying a browser
    # request to a potentially long multi-document provider operation.
    return await service.state(db, profile)


@router.post("/{profile_id}/quidity/refresh")
@router.post("/{profile_id}/quidity/documents/reconcile")
async def refresh_status(profile_id: UUID, response: Response, db: Db, user: Underwriter):
    response.headers["Cache-Control"] = "no-store"
    profile = await application_profiles.load_profile(db, profile_id, user)
    await documents.refresh_provider(db, profile)
    await db.commit()
    return await service.state(db, profile)


@router.post("/{profile_id}/quidity")
async def submit(
    profile_id: UUID,
    payload: ManualSubmission,
    request: Request,
    response: Response,
    db: Db,
    user: Underwriter,
):
    response.headers["Cache-Control"] = "no-store"
    profile = await application_profiles.load_profile(db, profile_id, user)
    if payload.application is None:
        row = await service.retry(db, profile)
    else:
        application = await service.resolve_capture(db, profile, payload.application)
        row = await service.enqueue(
            db,
            profile,
            application,
            source="underwriting_action",
            actor_id=user.id,
            audit={"ip": request_context.client_ip(request)},
        )
    identifier = row.id
    # The remote handoff cannot precede this commit. A failed provider or response
    # leaves the internal file and immutable retry snapshot available to the desk.
    await db.commit()
    try:
        await service.dispatch(identifier)
    except Exception:  # noqa: BLE001 - durable worker recovers a committed queued/leased job
        logging.getLogger(__name__).warning(
            "Quidity delivery deferred submission_id=%s", identifier
        )
    await db.refresh(row)
    return await service.state(db, profile)
