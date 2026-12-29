"""OAuth resource server for one Claude connector. No Clerk session or dev fallback."""

import asyncio
import time
from collections import deque
from urllib.parse import urlsplit

import httpx
import jwt
from sqlalchemy import func, select

from app import deps
from app.config import get_settings
from app.enums import ProductAccountType, Role
from app.models.user import User
from app.services.concierge import alerts
from app.services.user_access import has_product_access

CLIENT = "https://claude.ai/oauth/mcp-oauth-client-metadata"
SCOPE = "qc:leads:read"
PATH = "/api/v1/owner/briefing/mcp"
METADATA = "/.well-known/oauth-protected-resource" + PATH
_VERIFY = "https://api.clerk.com/v1/oauth_applications/access_tokens/verify"


def available() -> bool:
    cfg = get_settings()
    if (
        cfg.owner_briefing_mode not in ("preview", "live")
        or not cfg.concierge_enabled
        or not cfg.lead_response_enabled
        or not cfg.clerk_secret_key
        or not cfg.primary_super_admin_email.strip()
        or not alerts._ids(cfg.lead_response_duty_ids)
    ):
        return False
    # The resource and issuer are configured by the server, never from Host.
    for base in (cfg.public_api_url, cfg.clerk_issuer):
        url = urlsplit(base)
        if url.scheme != "https" or not url.hostname or base != "https://" + url.hostname:
            return False
    return cfg.clerk_jwks_url == cfg.clerk_issuer + "/.well-known/jwks.json"


def resource() -> str:
    return get_settings().public_api_url + PATH


class Unavailable(Exception):
    """Verification dependency failed, never return or log the upstream body."""


class Busy(Exception):
    """Bound even valid requests to avoid exhausting the shared auth service."""


# Per API process, with one worker in the current deployment. Invalid signatures
# cannot consume the owner's introspection allowance.
_checks: deque[float] = deque()
_reports: deque[float] = deque()


def reserve(bucket, limit):
    now = time.monotonic()
    while bucket and now - bucket[0] >= 60:
        bucket.popleft()
    if len(bucket) >= limit:
        raise Busy
    bucket.append(now)


async def verified_subject(token: str) -> str | None:
    """Check JWT before sending it to its issuing Clerk instance for revocation."""
    if not token.isascii() or not 1 <= len(token) <= 8192 or token.count(".") != 2:
        return None
    cfg = get_settings()
    try:
        header = jwt.get_unverified_header(token)
        if (
            str(header.get("typ")).lower() not in ("at+jwt", "application/at+jwt")
            or header.get("alg") != "RS256"
        ):
            return None
        kid = header.get("kid")
        if not kid or not isinstance(kid, str):
            return None
        keys = (await deps._get_jwks()).get("keys", [])
        key = next((k for k in keys if k.get("kid") == kid and k.get("kty") == "RSA"), None)
        if not key:
            return None
        claims = jwt.decode(
            token,
            jwt.algorithms.RSAAlgorithm.from_jwk(key),
            algorithms=["RS256"],
            issuer=cfg.clerk_issuer,
            audience=resource(),
            options={"require": ["exp", "iat", "iss", "sub", "aud"]},
        )
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        return None
    except httpx.HTTPError:
        raise Unavailable from None
    subject = claims["sub"]
    scope = claims.get("scope")
    scopes = claims.get("scp", scope.split() if isinstance(scope, str) else None)
    if (
        not isinstance(subject, str)
        or not subject.startswith("user_")
        or len(subject) > 128
        or "act" in claims
        or claims["aud"] not in (resource(), [resource()])
        or claims.get("client_id") != CLIENT
        or not isinstance(scopes, list)
        or SCOPE not in scopes
        or any(item not in (SCOPE, "offline_access") for item in scopes)
        or ("scp" in claims and "scope" in claims)
    ):
        return None
    reserve(_checks, 90)
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client,
        ):
            result = await client.post(
                _VERIFY,
                headers={"Authorization": "Bearer " + cfg.clerk_secret_key},
                json={"access_token": token},
            )
            if result.status_code in (400, 401, 403, 404, 422):
                return None
            result.raise_for_status()
            grant = result.json()
    except (TimeoutError, httpx.HTTPError, ValueError):
        raise Unavailable from None
    if not isinstance(grant, dict):
        return None
    scopes = grant.get("scopes")
    if (
        grant.get("object") != "clerk_idp_oauth_access_token"
        or grant.get("subject") != subject
        or grant.get("client_id") != CLIENT
        or ("aud" in grant and grant["aud"] != [resource()])
        or "act" in grant
        or grant.get("revoked") is not False
        or grant.get("expired") is not False
        or not isinstance(scopes, list)
        or SCOPE not in scopes
        or any(scope not in (SCOPE, "offline_access") for scope in scopes)
    ):
        return None
    return subject


async def is_owner(db, subject: str) -> bool:
    """Recheck identity, unique primary, account, permission and duty on each request."""
    cfg = get_settings()
    address = cfg.primary_super_admin_email.strip().lower()
    if not available():
        return False
    matches = (
        await db.scalars(
            select(User)
            .where(func.lower(func.trim(User.email)) == address)
            .limit(2)
            .execution_options(populate_existing=True, autoflush=False)
        )
    ).all()
    if len(matches) != 1:
        return False
    user = matches[0]
    return bool(
        user.clerk_id == subject
        and user.role == Role.SUPER_ADMIN
        and user.id in alerts._ids(cfg.lead_response_duty_ids)
        and alerts.can_view(user)
        and has_product_access(user, ProductAccountType.FUNDING)
    )
