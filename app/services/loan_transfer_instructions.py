"""Customer-facing bank directions. This service never initiates a transfer."""

import asyncio
import json
import os
import unicodedata

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from app.models.loan_portal import LoanTransferInstructions as Instructions
from app.services import secure_ssns


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int
    reporting_enabled: bool
    verified: bool
    wire: str | None
    ach: str | None

    @field_validator("wire", "ach")
    @classmethod
    def plain_text(cls, value):
        if value is None:
            return None
        text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        # Never interpret, reformat or infer bank numbers. Reject invisible
        # direction overrides that could make copied account details misleading.
        if (
            not text
            or len(text) > 5000
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") and c not in "\n\t" for c in text)
        ):
            raise ValueError("Invalid transfer details")
        return text


async def latest(db, facility, *, content=False):
    stmt = select(Instructions).where(Instructions.facility_id == facility.id)
    if content:
        stmt = stmt.options(undefer(Instructions.encrypted_content))
    return await db.scalar(stmt.order_by(Instructions.version.desc()).limit(1))


def flags(row):
    return dict(
        instruction_version=row.version if row else 0,
        reporting_enabled=row.reporting_enabled if row else True,
        wire_available=bool(row and row.wire_available and row.reporting_enabled),
        ach_available=bool(row and row.ach_available and row.reporting_enabled),
    )


def _context(facility, version):
    return (
        b"qc:loan-transfer:v1:"
        + facility.profile_id.bytes
        + facility.id.bytes
        + version.to_bytes(8, "big")
    )


async def _key(facility, *, create):
    try:
        return await asyncio.to_thread(secure_ssns._file_cipher, facility.profile_id, create=create)
    except HTTPException:
        raise HTTPException(
            503, "Secure storage for instructions is unavailable. Try again later."
        ) from None


async def read(db, facility, *, staff=False):
    row = await latest(db, facility, content=True)
    result = dict(
        version=row.version if row else 0,
        updated_at=row.updated_at if row else None,
        reporting_enabled=row.reporting_enabled if row else True,
        wire=None,
        ach=None,
    )
    if not row or (not staff and not row.reporting_enabled):
        return result
    if row.wire_available or row.ach_available:
        cipher = await _key(facility, create=False)
        data = row.encrypted_content or b""
        try:
            fields = json.loads(
                cipher.decrypt(data[:12], data[12:], _context(facility, row.version))
            )
            for method in ("wire", "ach"):
                if getattr(row, method + "_available"):
                    result[method] = fields[method]
        except (InvalidTag, ValueError, TypeError, KeyError):
            raise HTTPException(
                503, "Transfer details cannot be verified. Contact servicing."
            ) from None
    return result


async def publish(db, facility, user, payload):
    # Parsing here avoids reflecting pasted banking data in validation responses.
    try:
        request = Publication.model_validate(payload)
    except ValidationError:
        raise HTTPException(
            422, "Use plain text of up to 5,000 characters per transfer method."
        ) from None
    if not request.verified:
        raise HTTPException(
            422, "Review and confirm the customer-facing details before publishing."
        )
    row = await latest(db, facility)
    if (row.version if row else 0) != request.version:
        raise HTTPException(
            409,
            "Another administrator updated these instructions. Reload and review the latest version.",
        )
    if facility.refinanced_by_id and request.reporting_enabled:
        raise HTTPException(409, "This loan was refinanced. Open the active loan.")
    version = request.version + 1
    content = None
    if request.wire or request.ach:
        cipher = await _key(facility, create=True)
        nonce = os.urandom(12)
        body = json.dumps({"wire": request.wire, "ach": request.ach}, ensure_ascii=False).encode()
        content = nonce + cipher.encrypt(nonce, body, _context(facility, version))
    new = Instructions(
        facility_id=facility.id,
        version=version,
        updated_by=user.id,
        wire_available=bool(request.wire),
        ach_available=bool(request.ach),
        reporting_enabled=request.reporting_enabled,
        encrypted_content=content,
    )
    db.add(new)
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(
            409, "The loan changed. Reload and review the latest instructions."
        ) from None
    return dict(
        version=version,
        updated_at=new.updated_at,
        reporting_enabled=new.reporting_enabled,
        wire=request.wire,
        ach=request.ach,
    )
