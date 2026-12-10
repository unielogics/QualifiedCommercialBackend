"""Playbook bot protection and one-time possession checks."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select, text

from app import request_context
from app.config import Settings, get_settings
from app.models.activity import Activity
from app.services.resource_assessments import _secret

TTL = timedelta(minutes=10)
RESEND = timedelta(minutes=1)
ATTEMPTS = 5


def configuration(settings: Settings | None = None):
    from app.dealer_os.services import plaid_client

    settings = settings if settings is not None else get_settings()
    try:
        enabled = bool(settings.blueprint_mobile_enabled and settings.blueprint_turnstile_site_key
                       and settings.blueprint_turnstile_secret_key and settings.blueprint_plaid_redirect_uri
                       and plaid_client.enabled() and plaid_client.assets_enabled())
    except plaid_client.PlaidUnavailable:
        enabled = False
    return {"enabled": enabled, "site_key": settings.blueprint_turnstile_site_key if enabled else None}


async def require_bot_check(token, action, request, key=None):
    settings = get_settings()
    if not settings.blueprint_turnstile_site_key or not settings.blueprint_turnstile_secret_key:
        raise HTTPException(503, "Playbook verification is temporarily unavailable.")
    if not token:
        raise HTTPException(422, {"code": "bot_check_required", "message": "Complete the security check to continue."})
    parameters = {"secret": settings.blueprint_turnstile_secret_key, "response": token,
                  "idempotency_key": str(key or uuid4())}
    ip = request_context.client_ip(request)
    if ip:
        parameters["remoteip"] = ip
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            response = await client.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", data=parameters)
            response.raise_for_status()
            checked = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "The security check is temporarily unavailable. Try again.") from exc
    hostname = urlparse(settings.resource_marketing_url).hostname
    allowed = {hostname}
    if hostname and not hostname.startswith("www."):
        allowed.add("www." + hostname)
    if (not isinstance(checked, dict) or not checked.get("success")
            or checked.get("hostname") not in allowed or checked.get("action") != action):
        raise HTTPException(422, {"code": "bot_check_required", "message": "Refresh the security check and try again."})


def mobile(intake):
    state = getattr(intake, "intake_state", None) or {}
    return state.get("experience_mode") == "blueprint" and (state.get("blueprint") or {}).get("mobile") is True


def get_data(intake):
    return dict((intake.intake_state or {}).get("blueprint") or {})


def _state(intake):
    return dict(get_data(intake).get("verification") or {})


def _write(intake, state):
    data = {**get_data(intake), "verification": state}
    intake.intake_state = {**(intake.intake_state or {}), "blueprint": data}


def _digest(*values):
    payload = "\x1f".join(str(value) for value in values)
    return hmac.new(_secret(), ("playbook-verification:" + payload).encode(), hashlib.sha256).hexdigest()


def destination(intake, channel):
    return str((intake.email if channel == "email" else intake.phone) or "").strip().lower()


def confirmed(intake, channel):
    value = destination(intake, channel)
    return bool(value and hmac.compare_digest(str(_state(intake).get(f"{channel}_verified") or ""),
                                             _digest(intake.id, channel, value)))


def require_sms(intake):
    if mobile(intake) and not confirmed(intake, "sms"):
        raise HTTPException(403, {"code": "blueprint_sms_required", "message": "Verify your mobile number first."})


def public_state(intake):
    return {"sms_verified": confirmed(intake, "sms"), "email_verified": confirmed(intake, "email"),
            "email_delivery_requested": bool(((intake.intake_state or {}).get("legal_acceptance") or {})
                                             .get("blueprint_delivery_requested"))}


async def _reserve(db, intake, channel, request, moment):
    ip = str(request_context.client_ip(request) or "unknown")
    keys = {_digest("destination", channel, destination(intake, channel)): 3,
            _digest("ip", ip): 20}
    for key in sorted(keys):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "blueprint-code:" + key})
        total = (await db.execute(select(func.count()).select_from(Activity).where(
            Activity.kind == "blueprint.verification_requested",
            Activity.occurred_at >= moment - timedelta(hours=1),
            Activity.payload["rate_keys"].has_key(key),  # noqa: W601
        ))).scalar_one()
        if total >= keys[key]:
            raise HTTPException(429, "Too many code requests. Please try again later.")
    db.add(Activity(kind="blueprint.verification_requested", client_id=intake.client_id,
                    actor_label="public_blueprint", summary="Requested a playbook security code",
                    payload={"intake_id": str(intake.id), "channel": channel,
                             "rate_keys": dict.fromkeys(keys, True)}))


async def issue(db, intake, profile, purpose, request):
    channel = "email" if purpose == "email" else "sms"
    if channel == "email":
        require_sms(intake)
    value = destination(intake, channel)
    if not value:
        raise HTTPException(422, "Add a delivery address or mobile number first.")
    moment = datetime.now(UTC)
    state = _state(intake)
    previous = state.get(purpose) or {}
    if previous.get("locked_until") and datetime.fromisoformat(previous["locked_until"]) > moment:
        raise HTTPException(429, "Too many attempts. Wait a few minutes and request a fresh code.")
    if previous.get("sent_at") and datetime.fromisoformat(previous["sent_at"]) + RESEND > moment:
        raise HTTPException(429, "A code was just requested. Wait a minute before resending.")
    await _reserve(db, intake, channel, request, moment)
    code = f"{secrets.randbelow(1_000_000):06d}"
    handle = secrets.token_urlsafe(24)
    state[purpose] = {"handle": handle, "digest": _digest(intake.id, purpose, value, handle, code),
                      "sent_at": moment.isoformat(), "expires_at": (moment + TTL).isoformat(),
                      "attempts": previous.get("attempts", 0) if not previous.get("locked_until") else 0}
    _write(intake, state)
    await db.commit()
    es = intake.preferred_language == "es"
    body = (f"Qualified Commercial: Su código para el plan es {code}. Vence en 10 minutos."
            if es else f"Qualified Commercial: Your playbook code is {code}. It expires in 10 minutes.")
    if channel == "sms":
        from app.services.sms import send_sms_checked

        result = await send_sms_checked(db, to_phone=value, body=body, ledger_body="Playbook code [redacted]",
                                        client_id=intake.client_id, profile_id=profile.id if profile else None,
                                        intake_id=intake.id, context="blueprint_verification_code")
    else:
        from app.services.messaging import outbox

        result = await outbox.deliver_email(
            db, outbox.Draft(to=value, subject="Su código del plan" if es else "Your playbook code",
                             body_text=body, artifact_locale="es" if es else "en", secrets=(code,)),
            context="blueprint_verification_code", template_key="blueprint_verification_code",
            subject=outbox.Subject(client_id=intake.client_id, intake_id=intake.id,
                                  profile_id=profile.id if profile else None),
            durable_handoff=True,
        )
    await db.commit()
    if not result.ok:
        raise HTTPException(503, "We could not deliver a code. Check the destination and try again.")
    return handle


async def verify(db, intake, purpose, code, handle=None):
    channel = "email" if purpose == "email" else "sms"
    moment = datetime.now(UTC)
    state = _state(intake)
    attempt = dict(state.get(purpose) or {})
    recorded_handle = str(attempt.get("handle") or "")
    if handle and not hmac.compare_digest(recorded_handle, handle):
        raise HTTPException(403, "The code could not be verified.")
    if not attempt.get("digest") or not attempt.get("expires_at") or datetime.fromisoformat(attempt["expires_at"]) <= moment:
        raise HTTPException(410, "That code expired or was already used. Request a fresh code.")
    value = destination(intake, channel)
    expected = _digest(intake.id, purpose, value, recorded_handle, code)
    if not hmac.compare_digest(attempt["digest"], expected):
        attempt["attempts"] += 1
        if attempt["attempts"] >= ATTEMPTS:
            attempt["digest"] = None
            attempt["locked_until"] = (moment + TTL).isoformat()
        state[purpose] = attempt
        _write(intake, state)
        await db.commit()
        raise HTTPException(403, "That code is incorrect. Check the latest message.")
    state.pop(purpose, None)
    state[f"{channel}_verified"] = _digest(intake.id, channel, value)
    _write(intake, state)
