"""Independent EZ Term email recovery. No contact projection, lender or owner side effects."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models.ez_term_draft import EzTermDraft as Draft
from app.schemas.ez_term_draft import Answers
from app.services import ultraflex_verification as verification
from app.services.messaging import outbox
from app.services.resource_assessments import _secret
from app.services.ultraflex_sessions import require_origin

COOKIE = "__Secure-qc-ez-term"
COOKIE_PATH = "/api/v1/public/small-business-loans"
SESSION_TTL = timedelta(hours=1)
DRAFT_TTL = timedelta(days=14)


def guard(request):
    require_origin(request)
    if not request.headers.get("origin") or request.query_params:
        raise HTTPException(403, "Open the application directly on Qualified Commercial.")


def _mailbox(email):
    # Domain normalization comes from EmailStr. Preserve case of the local part
    # so two distinct mailboxes can never be merged by our own normalization.
    return verification.digest("ez-term-mailbox-v1", email)


def _scope(row):
    return verification.digest("ez-term-tab-v1", row.session_hash)


def _cipher(row):
    key = hmac.digest(_secret(), b"qc-ez-term-draft-v1", "sha256")
    return AESGCM(key), f"ez-term:{row.id}:{row.email_key}:{row.revision}".encode()


def _expired(date):
    return not date or date.replace(tzinfo=date.tzinfo or UTC) <= datetime.now(UTC)


def _clear(row):
    row.encrypted_answers = row.session_hash = row.session_expires_at = row.email_key = None
    row.verification = {}


async def _remove_private(db, row):
    if row.saved_at:
        _clear(row)
    else:
        await db.delete(row)
    await db.flush()


async def purge_expired():
    async with SessionLocal() as db:
        rows = await db.scalars(
            select(Draft)
            .where(Draft.email_key.is_not(None), Draft.expires_at <= datetime.now(UTC))
            .order_by(Draft.expires_at)
            .limit(500)
            .with_for_update(skip_locked=True)
        )
        for row in rows:
            await _remove_private(db, row)
        await db.commit()


async def deliver(email, locale, code):
    es = locale == "es"
    link = get_settings().resource_marketing_url.rstrip("/") + (
        "/es" if es else ""
    ) + "/small-business-loans/ez-term-loan#apply"
    body = (
        f"Su código de un solo uso para EZ Term es {code}. Vence en 10 minutos. "
        "Vuelva a la solicitud o abra el enlace en otro dispositivo. Seleccione «Guardar o continuar» "
        "e ingrese su correo y el código. No comparta este código. Si no lo solicitó, ignore el mensaje."
        if es else
        f"Your one-time EZ Term code is {code}. It expires in 10 minutes. "
        "Return to the application or open the link on another device. Select “Save or resume” "
        "and enter your email and code. Never share the code. If you did not request this, ignore this message."
    )
    async with SessionLocal() as db:
        result = await outbox.deliver_email(
            db, outbox.Draft(
                to=email, subject="Su código de EZ Term" if es else "Your EZ Term code",
                body_text=f"{body}\n\n{link}", artifact_locale=locale, secrets=(code,),
            ),
            context="ez_term_verification", template_key="ez_term_verification", durable_handoff=True,
        )
        await db.commit()
        return result.ok


async def request_code(db, request, payload):
    email = payload.email
    # Same rate limits and answer whether the mailbox is new or returning.
    # The existing reservation also takes a PostgreSQL lock on this destination.
    await verification.reserve_rate(db, request, "ez_term_access", destination_value=email.casefold())
    key = _mailbox(email)
    row = await db.scalar(select(Draft).where(Draft.email_key == key).with_for_update())
    if row and _expired(row.expires_at):
        await _remove_private(db, row)
        row = None
    if row is None:
        row = Draft(id=uuid4(), email_key=key, expires_at=datetime.now(UTC) + verification.TTL)
        db.add(row)
    # The challenge nonce stays server-side. The mailbox and the one-time code
    # are both entered explicitly, so a link can be opened on a second device.
    challenge, code = verification.issue(row, "email")
    row.verification = {**row.verification, "nonce": challenge}
    if not row.email_verified_at:
        row.expires_at = datetime.now(UTC) + verification.TTL
    await db.commit()
    if not await deliver(email, payload.locale, code):
        raise HTTPException(503, "Delivery could not be confirmed.")
    return {"sent": True}


def read(row):
    data = row.encrypted_answers
    answers = None
    if data:
        cipher, context = _cipher(row)
        try:
            answers = Answers.model_validate_json(cipher.decrypt(data[:12], data[12:], context))
        except (InvalidTag, ValueError):
            raise HTTPException(503, "Could not open saved answers.") from None
    return {
        "scope": _scope(row), "revision": row.revision, "key": row.id,
        "answers": answers.model_dump(exclude_none=True) if answers else None,
    }


async def confirm_code(db, payload, response):
    row = await db.scalar(
        select(Draft).where(Draft.email_key == _mailbox(payload.email)).with_for_update()
    )
    denied = HTTPException(403, "Check your latest code and email address.")
    if not row or _expired(row.expires_at):
        raise denied
    ok = verification.matches(row, "email", row.verification.get("nonce", ""), payload.code)
    if ok is False:
        await verification.failed(db, row, "email")
    if not ok:
        raise denied
    now = datetime.now(UTC)
    row.verification = {}
    row.email_verified_at = row.email_verified_at or now
    token = secrets.token_hex(32)
    row.session_hash = hashlib.sha256(token.encode()).hexdigest()
    row.session_expires_at = now + SESSION_TTL
    if not row.saved_at:
        row.expires_at = row.session_expires_at
    result = read(row)
    await db.commit()
    response.set_cookie(
        COOKIE, token, max_age=int(SESSION_TTL.total_seconds()), path=COOKIE_PATH,
        secure=True, httponly=True, samesite="strict",
    )
    return result


async def authenticated(db, request, version):
    guard(request)
    token = request.cookies.get(COOKIE, "")
    denied = HTTPException(401, "Verify your email to open the saved application.")
    if len(token) != 64:
        raise denied
    row = await db.scalar(
        select(Draft).where(Draft.session_hash == hashlib.sha256(token.encode()).hexdigest())
        .with_for_update()
    )
    if (not row or not row.email_verified_at or row.submitted_at
            or _expired(row.expires_at) or _expired(row.session_expires_at)
            or not hmac.compare_digest(version.scope, _scope(row))):
        raise denied
    revision = getattr(version, "revision", None)
    if revision is not None and row.revision != revision:
        raise HTTPException(409, "Open the current version before continuing.")
    return row


async def save(db, request, payload):
    row = await authenticated(db, request, payload)
    if row.email_key != _mailbox(payload.answers.contact.email):
        raise HTTPException(403, "Verify the email for this application.")
    now = datetime.now(UTC)
    if row.saved_at is None:
        row.saved_at = now
        row.expires_at = now + DRAFT_TTL
    row.revision += 1
    cipher, context = _cipher(row)
    nonce = secrets.token_bytes(12)
    row.encrypted_answers = nonce + cipher.encrypt(
        nonce, payload.answers.model_dump_json().encode(), context
    )
    result = {"revision": row.revision}
    await db.commit()
    return result


def sign_out(row, response):
    row.session_hash = row.session_expires_at = None
    response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="strict")


async def close(db, request, response, payload, *, discard):
    row = await authenticated(db, request, payload)
    sign_out(row, response)
    if discard:
        await _remove_private(db, row)
    await db.commit()
    return {"closed": True}


async def for_submission(db, request, payload):
    row = await authenticated(db, request, payload.ez_draft)
    if not row.saved_at or row.id != payload.idempotency_key or row.email_key != _mailbox(payload.email):
        raise HTTPException(409, "Check the saved application before submitting.")
    return row


def submitted(row, response, intake_id):
    # Part of the same transaction as the existing idempotent review.
    row.submitted_at, row.intake_id = datetime.now(UTC), intake_id
    sign_out(row, response)
    _clear(row)
