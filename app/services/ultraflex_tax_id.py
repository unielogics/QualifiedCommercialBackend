"""Encrypt a staged business EIN without making it part of the draft projection."""

import asyncio
import os

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import select

from app.models.ultraflex_draft import UltraFlexDraft
from app.services import secure_ssns


def _context(draft):
    return b"qc:ultraflex:ein:v1:" + draft.profile_id.bytes + draft.id.bytes


def _unavailable():
    return HTTPException(503, "The saved business EIN is temporarily unavailable.")


async def _cipher(draft, *, create):
    if draft.profile_id is None:
        raise _unavailable()
    try:
        return await asyncio.to_thread(secure_ssns._file_cipher, draft.profile_id, create=create)
    except HTTPException:
        raise _unavailable() from None


async def save_tax_id(draft, value):
    if value is None:
        draft.encrypted_tax_id = None
        return
    cipher = await _cipher(draft, create=True)
    nonce = os.urandom(12)
    raw = value.get_secret_value().encode("ascii")
    draft.encrypted_tax_id = nonce + cipher.encrypt(nonce, raw, _context(draft))


async def read_tax_id(db, draft):
    encrypted = await db.scalar(select(UltraFlexDraft.encrypted_tax_id).where(UltraFlexDraft.id == draft.id))
    if encrypted is None:
        return None
    cipher = await _cipher(draft, create=False)
    try:
        return cipher.decrypt(encrypted[:12], encrypted[12:], _context(draft)).decode("ascii")
    except (InvalidTag, ValueError):
        raise _unavailable() from None
