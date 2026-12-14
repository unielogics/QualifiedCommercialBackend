"""Scoped, single-use verification and recovery challenges for UltraFlex."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from math import ceil

from fastapi import HTTPException
from sqlalchemy import func, select

from app import request_context
from app.config import get_settings
from app.db import SessionLocal
from app.models.activity import Activity
from app.services.resource_assessments import _secret

TTL = timedelta(minutes=10)
CONTACT_RESEND_SECONDS = 30
RESUME_RESEND_SECONDS = 60
MAX_ATTEMPTS = 5
MOBILE_CODE_LENGTH = 4
MOBILE_CODE_TTL = timedelta(minutes=5)
MOBILE_CODE_ATTEMPTS = 3


def digest(*parts):
    message = "ultraflex:" + "\x1f".join(str(part) for part in parts)
    return hmac.new(_secret(), message.encode(), hashlib.sha256).hexdigest()


def is_sms_first(draft):
    return (draft.verification or {}).get("flow") == "sms_first"


def primary_channel(draft):
    return "email" if (draft.verification or {}).get("sms_fallback") else "sms"


def resume_channel(draft):
    if is_sms_first(draft) and draft.sms_verified_at and not draft.email_verified_at:
        return "sms"
    return "email"


def destination(draft, channel):
    return draft.phone if channel == "sms" else draft.email


async def reserve_rate(db, request, action, *, destination_value=None):
    kind = f"ultraflex.{action}"
    caps = {digest(action, "source", request_context.client_ip(request) or "unknown"): 12}
    if destination_value is not None:
        caps[digest(action, "destination", destination_value)] = 3
    caps[digest(action, "global")] = 200
    cutoff = datetime.now(UTC) - timedelta(hours=1)
    for rate_key in sorted(caps):
        if db.get_bind().dialect.name == "postgresql":
            lock_key = int.from_bytes(bytes.fromhex(rate_key[:16]), "big", signed=True)
            await db.execute(select(func.pg_advisory_xact_lock(lock_key)))
        count = await db.scalar(
            select(func.count()).select_from(Activity).where(
                Activity.kind == kind,
                Activity.occurred_at >= cutoff,
                Activity.payload["rate_keys"].has_key(rate_key),  # noqa: W601
            )
        )
        if count >= caps[rate_key]:
            raise HTTPException(429, "Please wait before trying again.", headers={"Retry-After": "60"})
    db.add(Activity(kind=kind, actor_label="ultraflex_public", summary="Requested protected application access",
                    payload={"rate_keys": dict.fromkeys(caps, True)}))


def issue(draft, purpose, *, mobile_check=False):
    now = datetime.now(UTC)
    previous = (draft.verification or {}).get(purpose) or {}
    locked_until = previous.get("locked_until")
    if locked_until and datetime.fromisoformat(locked_until) > now:
        raise HTTPException(429, "Please wait before requesting another code.", headers={"Retry-After": "60"})
    resend_seconds = RESUME_RESEND_SECONDS if purpose == "resume" else CONTACT_RESEND_SECONDS
    if sent_at := previous.get("sent_at"):
        retry_at = datetime.fromisoformat(sent_at) + timedelta(seconds=resend_seconds)
        if retry_at > now:
            raise HTTPException(
                429, "A code was just requested. Wait before resending.",
                headers={"Retry-After": str(ceil((retry_at - now).total_seconds()))},
            )

    channel = resume_channel(draft) if purpose == "resume" else purpose
    challenge = secrets.token_urlsafe(24)
    code_length = MOBILE_CODE_LENGTH if mobile_check else 6
    code = f"{secrets.randbelow(10 ** code_length):0{code_length}d}"
    attempt = {
        "challenge_hash": digest("challenge", challenge),
        "code_hash": digest(draft.id, purpose, destination(draft, channel), challenge, code),
        "sent_at": now.isoformat(),
        "expires_at": (now + (MOBILE_CODE_TTL if mobile_check else TTL)).isoformat(),
        "attempts": previous.get("attempts", 0) if not locked_until else 0,
    }
    if mobile_check:
        attempt["max_attempts"] = MOBILE_CODE_ATTEMPTS
    if purpose == "resume":
        attempt["channel"] = channel
        draft.resume_ticket_hash = attempt["challenge_hash"]
    draft.verification = {**(draft.verification or {}), purpose: attempt}
    return challenge, code


def matches(draft, purpose, challenge, code):
    attempt = (draft.verification or {}).get(purpose) or {}
    if not attempt.get("code_hash") or not attempt.get("expires_at"):
        return None
    if datetime.fromisoformat(attempt["expires_at"]) <= datetime.now(UTC):
        return None
    if not hmac.compare_digest(attempt["challenge_hash"], digest("challenge", challenge)):
        return None
    channel = attempt.get("channel", "email") if purpose == "resume" else purpose
    return hmac.compare_digest(attempt["code_hash"],
                               digest(draft.id, purpose, destination(draft, channel), challenge, code))


async def failed(db, draft, purpose):
    attempt = dict(draft.verification[purpose])
    attempt["attempts"] += 1
    if attempt["attempts"] >= attempt.get("max_attempts", MAX_ATTEMPTS):
        attempt["code_hash"] = None
        attempt["locked_until"] = (datetime.now(UTC) + TTL).isoformat()
    draft.verification = {**draft.verification, purpose: attempt}
    await db.commit()


def consume(draft, purpose):
    draft.verification = {key: value for key, value in draft.verification.items() if key != purpose}
    if purpose == "resume":
        draft.resume_ticket_hash = None


async def deliver(
    purpose, value, locale, code, *, pin_required=False, resume_challenge=None, delivery_channel=None,
):
    """Send after committing the challenge. Persist only redacted message text."""
    from app.services.messaging import outbox
    from app.services.sms import send_sms_checked

    spanish = locale == "es"
    subject = "Su código de UltraFlex" if spanish else "Your UltraFlex code"
    lifetime = MOBILE_CODE_TTL if purpose == "sms" and len(code) == MOBILE_CODE_LENGTH else TTL
    minutes = int(lifetime.total_seconds() // 60)
    body = (f"Qualified Commercial: Su código de UltraFlex es {code}. Vence en {minutes} minutos."
            if spanish else f"Qualified Commercial: Your UltraFlex code is {code}. It expires in {minutes} minutes.")
    sensitive = (code,)
    if purpose == "resume" and pin_required:
        body += " También necesitará su PIN." if spanish else " You will also need your PIN."
    if resume_challenge:
        origin = get_settings().resource_marketing_url.rstrip("/")
        body += f"\n\n{origin}{'/es' if spanish else ''}/ultraflex#resume={resume_challenge}"
        sensitive += (resume_challenge,)
    async with SessionLocal() as db:
        if (delivery_channel or purpose) == "sms":
            result = await send_sms_checked(db, to_phone=value, body=body,
                                            ledger_body="UltraFlex verification code [redacted]",
                                            context="ultraflex_verification")
        else:
            result = await outbox.deliver_email(
                db, outbox.Draft(to=value, subject=subject, body_text=body, artifact_locale=locale, secrets=sensitive),
                context="ultraflex_verification", template_key="ultraflex_verification", durable_handoff=True,
            )
        await db.commit()
        return result.ok
