"""No-login merchant applications with a short-lived, write-only capability."""

import re
from pathlib import PurePath
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.merchant_application import (
    MerchantApplicationFields,
    MerchantApplicationStart,
    MerchantApplicationSubmit,
)
from app.schemas.quidity_submission import SafeValidationRoute
from app.services import merchant_public_intake as service


class MerchantApplicationRoute(SafeValidationRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return guarded


router = APIRouter(prefix="/public/merchant-processing/applications", tags=["merchant-applications"],
                   route_class=MerchantApplicationRoute)
Db = Annotated[AsyncSession, Depends(get_db)]
Capability = Annotated[str | None, Header(alias="X-Merchant-Application-Token")]
CONTENT_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".png": "image/png", ".tif": "image/tiff", ".tiff": "image/tiff",
                 ".heic": "image/heic", ".heif": "image/heif"}


class MerchantUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="", max_length=100)
    size_bytes: int = Field(gt=0, le=25 * 1024 * 1024)
    idempotency_key: UUID

    @model_validator(mode="after")
    def document_type(self):
        if re.search(r"[/\\\x00-\x1f\x7f]", self.file_name):
            raise ValueError("Choose a file with a valid name.")
        expected = CONTENT_TYPES.get(PurePath(self.file_name).suffix.lower())
        declared = self.content_type.lower()
        if declared == "image/jpg":
            declared = "image/jpeg"
        if not expected or declared not in {"", "application/octet-stream", expected}:
            raise ValueError("Choose a PDF, JPEG, PNG, TIFF, or HEIC file.")
        self.content_type = expected
        return self


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: UUID


@router.post("/start", status_code=201)
async def start(payload: MerchantApplicationStart, request: Request, response: Response, db: Db):
    response.headers["Cache-Control"] = "no-store"
    return await service.start(db, payload, request)


@router.patch("/{reference}")
async def save(reference: UUID, payload: MerchantApplicationFields, response: Response, db: Db,
               application_token: Capability = None):
    response.headers["Cache-Control"] = "no-store"
    intake, link = await service.authorize(db, reference, application_token)
    return await service.save(db, intake, link, payload)


@router.post("/{reference}/documents/upload-init")
async def upload_init(reference: UUID, payload: MerchantUploadRequest, request: Request, response: Response, db: Db,
                      application_token: Capability = None):
    response.headers["Cache-Control"] = "no-store"
    intake, link = await service.authorize(db, reference, application_token)
    return await service.start_upload(db, intake, link, payload, request)


@router.post("/{reference}/documents/complete")
async def complete(reference: UUID, payload: CompleteRequest, request: Request, response: Response, db: Db,
                   application_token: Capability = None):
    response.headers["Cache-Control"] = "no-store"
    intake, link = await service.authorize(db, reference, application_token)
    return await service.complete_upload(db, intake, link, payload.file_id, request)


@router.post("/{reference}/submit")
async def submit(reference: UUID, payload: MerchantApplicationSubmit, request: Request, response: Response, db: Db,
                 application_token: Capability = None):
    response.headers["Cache-Control"] = "no-store"
    intake, link = await service.authorize(db, reference, application_token)
    return await service.submit(db, intake, link, payload, request)
