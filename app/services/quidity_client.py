"""HTTPS-only Quidity client. Provider messages and rejected inputs never reach logs/UI."""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from app.config import get_settings

SANDBOX_URL = "https://portal.quidity.fund/api/partner/sandbox/v1"
LIVE_URL = "https://portal.quidity.fund/api/partner/v1"


def configuration() -> tuple[str, str, str]:
    settings = get_settings()
    base = settings.quidity_partner_base_url.rstrip("/")
    key = settings.quidity_partner_api_key
    if base not in {SANDBOX_URL, LIVE_URL}:
        raise ValueError("Use Quidity's documented HTTPS sandbox or production URL.")
    environment = "sandbox" if base == SANDBOX_URL else "live"
    if key and not key.startswith("qd_test_" if environment == "sandbox" else "qd_live_"):
        raise ValueError("The Quidity key and environment do not match.")
    return base, key, environment


def configured() -> bool:
    try:
        return bool(configuration()[1])
    except ValueError:
        return False


def environment() -> str:
    return "live" if get_settings().quidity_partner_base_url.rstrip("/") == LIVE_URL else "sandbox"


def safe_identifier(value, maximum=120):
    return (
        value
        if isinstance(value, str)
        and len(value) <= maximum
        and re.fullmatch(r"[A-Za-z0-9_:.\-]+", value)
        else None
    )


@dataclass
class QuidityError(Exception):
    code: str
    retryable: bool = False
    request_id: str | None = None
    retry_after: int = 60

    def __str__(self):
        return self.code


ERROR_MESSAGES = {
    "not_configured": "Quidity submission is not configured for this environment.",
    "environment_changed": "The saved submission uses a different Quidity environment. Restore its configuration before retrying.",
    "duplicate_application": "Quidity already has an open application for this business. Contact Quidity with the request ID.",
    "duplicate_external_reference": "Quidity already has this file reference. Contact Quidity to reconcile the existing application.",
    "validation_error": "Quidity requires corrections to the application. Review its fields before trying again.",
    "idempotency_key_reused": "Quidity could not reconcile this retry. Contact Quidity with the request ID.",
    "invalid_api_key": "The Quidity API credential needs administrator attention.",
    "credential_revoked": "The Quidity API credential needs administrator attention.",
    "environment_mismatch": "The Quidity credential does not match the selected environment.",
    "insufficient_permissions": "The Quidity credential does not permit application submission.",
    "invalid_response": "Quidity's response could not be confirmed. The saved request will be retried safely.",
    "network_error": "Quidity could not be reached. The saved request will be retried safely.",
    "rate_limited": "Quidity is temporarily limiting requests. The saved request will be retried.",
    "request_in_progress": "Quidity is processing this request. The saved request will be retried safely.",
    "internal_error": "Quidity is temporarily unavailable. The saved request will be retried.",
    "encryption_unavailable": "The secure application snapshot could not be opened. Administrator attention is required.",
}


async def create_application(payload: dict, idempotency_key: str, saved_environment: str) -> dict:
    try:
        base, key, current = configuration()
    except ValueError:
        raise QuidityError("not_configured") from None
    if current != saved_environment:
        raise QuidityError("environment_changed")
    if not key:
        raise QuidityError("not_configured")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=8.0), follow_redirects=False
        ) as client:
            response = await client.post(
                base + "/applications",
                json=payload,
                headers={
                    "X-API-Key": key,
                    "Idempotency-Key": idempotency_key,
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError:
        raise QuidityError("network_error", retryable=True) from None
    request_id = safe_identifier(response.headers.get("X-Request-Id"))
    try:
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        raise QuidityError("invalid_response", retryable=True, request_id=request_id) from None
    request_id = safe_identifier(body.get("request_id")) or request_id
    if response.is_success and body.get("success") is True:
        data = body.get("data")
        prefix = "QDS-" if saved_environment == "sandbox" else "QD-"
        if (
            not isinstance(data, dict)
            or not safe_identifier(data.get("reference_id"), 64)
            or not data["reference_id"].startswith(prefix)
        ):
            raise QuidityError("invalid_response", retryable=True, request_id=request_id)
        if data.get("environment") != saved_environment:
            raise QuidityError("invalid_response", retryable=True, request_id=request_id)
        if data.get("external_reference_id") not in (None, payload.get("external_reference_id")):
            raise QuidityError("invalid_response", retryable=True, request_id=request_id)
        return {"request_id": request_id, "data": data}
    raw_code = (
        (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
    )
    code = raw_code if raw_code in ERROR_MESSAGES else "provider_rejected"
    retryable = (
        response.status_code in {408, 429}
        or response.status_code >= 500
        or raw_code == "request_in_progress"
    )
    try:
        retry_after = min(3600, max(5, int(response.headers.get("Retry-After", "60"))))
    except ValueError:
        retry_after = 60
    raise QuidityError(code, retryable, request_id, retry_after)
