"""Enforce educational blueprint boundaries on existing financial routes."""
# ruff: noqa: B008
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.application_profile import ApplicationOwner, ApplicationProfile
from app.models.bucket import BucketRequestedDocument, BucketUploadLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake

BLOCKED = ("credit", "contract", "agreement", "offer", "payment", "promote", "pipeline-move",
           "prepare-banker", "requested-documents/sign", "application", "signatures", "execute", "underwriting", "outcome-status")


def require_capability(intake, capability: str):
    state = getattr(intake, "intake_state", None) or {}
    if state.get("experience_mode") == "blueprint":
        raise HTTPException(403, {"code": "blueprint_capability_restricted",
            "message": "This Screening file is a blueprint. Ask the funding team to change its file type before continuing.",
            "capability": capability})


async def guard(request: Request, db: AsyncSession = Depends(get_db)):
    """Fail closed on old write paths too; an invisible button is not a boundary."""
    if request.method not in {"POST", "PATCH", "PUT", "DELETE"}:
        return
    path = request.url.path
    segments = path.split("/")
    if "/public/resources/blueprint/" in path or path.endswith("/change-type"):
        return
    dangerous = next((key for key in BLOCKED if key in segments or (key != "application" and key in path)), None)
    if dangerous is None:
        return
    values = dict(request.path_params)
    # Some older routes carry their file ID in a JSON command rather than its path.
    if request.headers.get("content-type", "").startswith("application/json"):
        raw = await request.body()
        if len(raw) <= 65536:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    values = {**body, **values}
            except (ValueError, TypeError):
                pass
    intake = None
    profile = None
    def identifier(key):
        try:
            return UUID(str(values.get(key)))
        except (ValueError, TypeError):
            return None
    profile_id = identifier("profile_id") or identifier("application_profile_id")
    if profile_id:
        profile = await db.get(ApplicationProfile, profile_id)
    elif identifier("owner_id"):
        owner = await db.get(ApplicationOwner, identifier("owner_id"))
        if owner is not None:
            profile = await db.get(ApplicationProfile, owner.profile_id)
    intake_id = identifier("intake_id")
    if values.get("source_kind") in {"intake", "intakes", "ai_intake"}:
        intake_id = intake_id or identifier("source_id")
    if intake_id:
        intake = await db.get(PublicUnderwritingIntake, intake_id)
    bucket_id = identifier("bucket_id")
    if values.get("token"):
        link = (await db.execute(select(BucketUploadLink).where(
            BucketUploadLink.token == str(values["token"])))).scalar_one_or_none()
        if link is not None:
            bucket_id = link.bucket_id
        else:
            from app.routers.dealer_ai_intake import _hash_token
            intake = (await db.execute(select(PublicUnderwritingIntake).where(
                PublicUnderwritingIntake.token_hash == _hash_token(str(values["token"]))))).scalar_one_or_none()
    if identifier("requested_document_id") and bucket_id is None:
        document = await db.get(BucketRequestedDocument, identifier("requested_document_id"))
        bucket_id = document.bucket_id if document else None
    if profile and profile.intake_id:
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
    if intake is None and bucket_id:
        intake = (await db.execute(select(PublicUnderwritingIntake).where(
            PublicUnderwritingIntake.bucket_id == bucket_id,
            PublicUnderwritingIntake.intake_state["experience_mode"].astext == "blueprint"))).scalars().first()
    if intake is not None:
        require_capability(intake, dangerous)
