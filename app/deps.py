"""Auth dependencies — Clerk JWT verification + role gates.

When CLERK_SECRET_KEY is unset (local dev without Clerk wired yet), every
request is treated as a dev super_admin so screens can be built end-to-end.
The runtime warns once at startup if dev mode is active.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

import httpx
import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import request_context
from app.config import get_settings
from app.db import get_db
from app.enums import ProductAccountType, Role
from app.models.user import User
from app.services.signup_marketing import enroll_verified_signup
from app.services.user_access import ensure_legacy_product_access, has_product_access

log = logging.getLogger(__name__)
_jwks_cache: dict[str, object] | None = None


async def _get_jwks() -> dict[str, object]:
    global _jwks_cache
    if _jwks_cache is not None:
        return _jwks_cache
    settings = get_settings()
    if not settings.clerk_jwks_url:
        return {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(settings.clerk_jwks_url)
        resp.raise_for_status()
        _jwks_cache = resp.json()
        return _jwks_cache


# Clerk marks a session that still owes a required task — setting up two-step
# verification, for instance — with session status "pending". The task lives in
# the session, not the user, so a token minted for a pending session verifies
# against JWKS perfectly well and would otherwise sail through every guard
# below. Rejecting it here is the only place that catches a client which skips
# the setup step, whether by an old app build or a crafted request.
#
# Claim shapes differ by Clerk token version, so read all of them rather than
# betting on one:
#   v2 tokens carry "sts" ("pending" | "active").
#   Some carry "act"/"tasks" describing the outstanding task.
#   "fva" (factor verification age) is [first_factor_age, second_factor_age]
#   with -1 in the second slot when no second factor has ever been verified.
_PENDING_STATUSES = {"pending"}


def _session_is_pending(payload: dict) -> bool:
    sts = payload.get("sts")
    if isinstance(sts, str) and sts.lower() in _PENDING_STATUSES:
        return True
    tasks = payload.get("tasks") or payload.get("act")
    if isinstance(tasks, list) and tasks:
        return True
    if isinstance(tasks, dict) and tasks.get("key"):
        return True
    return False


def _second_factor_missing(payload: dict) -> bool:
    """True only when the token positively says no second factor was verified.

    Deliberately conservative: an absent `fva` means an older token format, not
    a missing factor, and treating absence as failure would lock out everyone
    the moment this flag is switched on.
    """
    fva = payload.get("fva")
    if isinstance(fva, (list, tuple)) and len(fva) >= 2:
        try:
            return int(fva[1]) < 0
        except (TypeError, ValueError):
            return False
    return False


def _enforce_mfa(payload: dict) -> None:
    # get_settings() per call, matching every other function in this module.
    # A module-level binding would also freeze the flag at import time, which
    # defeats the point of being able to flip it without a rebuild.
    if not get_settings().require_mfa:
        return
    if _session_is_pending(payload) or _second_factor_missing(payload):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Two-step verification is required. Set it up at /account/security, "
            "then sign in again.",
        )


async def _verify_clerk_jwt(token: str) -> dict:
    """Verify a Clerk-issued JWT against the project's JWKS endpoint."""
    settings = get_settings()
    jwks = await _get_jwks()
    if not jwks:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Clerk JWKS not configured")
    try:
        headers = jwt.get_unverified_header(token)
    except Exception as exc:
        # A non-JWT string (corrupted storage, truncation, plain garbage)
        # raises ValueError/DecodeError BEFORE the guarded decode below —
        # that must be a 401 so clients re-authenticate, never a 500.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed bearer token") from exc
    # The OAuth issuer shares signing keys with Clerk's session issuer.
    # A connector's narrowly scoped access token must never become a QC session.
    if str(headers.get("typ", "")).lower() in ("at+jwt", "application/at+jwt"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A QC session is required")
    kid = headers.get("kid")
    keys = jwks.get("keys", [])
    key_data = next((k for k in keys if k.get("kid") == kid), None)
    if key_data is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown signing key")
    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(key_data)
    try:
        payload = jwt.decode(
            token,
            public_key,
            algorithms=["RS256"],
            issuer=settings.clerk_issuer or None,
            options={"verify_aud": False},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, f"JWT invalid: {exc}") from exc
    # Defense in depth for the dedicated remote connector if a token ever
    # arrives without an OAuth media type. Dashboard sessions stay separate.
    from app.services.concierge.owner_auth import CLIENT, resource

    audience = payload.get("aud")
    if (
        payload.get("client_id") == CLIENT
        or audience == resource()
        or (isinstance(audience, list) and resource() in audience)
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A QC session is required")
    return payload


async def _fetch_clerk_user(clerk_id: str) -> dict | None:
    """Fetch the full user record from Clerk's REST API.

    Default Clerk JWTs only include the `sub` claim (user ID). To get the
    user's email + first/last name we have to call the backend API with the
    secret key. Returns None if the call fails — callers fall back to
    safe defaults so a Clerk outage never blocks sign-in.
    """
    settings = get_settings()
    if not settings.clerk_secret_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://api.clerk.com/v1/users/{clerk_id}",
                headers={"Authorization": f"Bearer {settings.clerk_secret_key}"},
            )
            resp.raise_for_status()
            return resp.json()
    except Exception as exc:  # noqa: BLE001 — Clerk hiccups shouldn't block auth
        log.warning("Clerk user fetch failed for %s: %s", clerk_id, exc)
        return None


def _profile_from_clerk(payload: dict, clerk_user: dict | None, clerk_id: str) -> tuple[str, str]:
    """Resolve (email, display_name) from JWT claims + Clerk API user object."""
    email: str | None = None
    name: str | None = None

    if clerk_user:
        # Pick the primary email address out of the email_addresses array.
        primary_id = clerk_user.get("primary_email_address_id")
        for addr in clerk_user.get("email_addresses", []) or []:
            if addr.get("id") == primary_id or email is None:
                email = addr.get("email_address") or email
                if addr.get("id") == primary_id:
                    break
        first = (clerk_user.get("first_name") or "").strip()
        last = (clerk_user.get("last_name") or "").strip()
        if first or last:
            name = (first + " " + last).strip()
        elif clerk_user.get("username"):
            name = clerk_user.get("username")

    # Fall back to JWT claims if Clerk fetch was unavailable.
    if not email:
        email = payload.get("email") or payload.get("primary_email_address")
    if not name:
        n = (payload.get("name") or payload.get("first_name") or "").strip()
        if n:
            name = n

    # Last-resort fallbacks — never leave the row empty.
    if not email:
        email = f"{clerk_id}@unknown"
    if not name:
        name = email.split("@")[0]
    return email, name


# A self-service sign-up may ask for exactly one thing: to be provisioned into
# an external console that sees nothing until an operator approves it. Clerk's
# unsafe_metadata is client-settable, which is why this can never choose an
# operator role — only the capital-partner portal, where a new member is a
# pending row behind an accreditation review and a waiting period.
_SIGNUP_CONSOLES = frozenset({"capital"})


def _signup_console_from_clerk(clerk_user: dict | None) -> str | None:
    if not clerk_user:
        return None
    meta = clerk_user.get("unsafe_metadata") or {}
    value = meta.get("console") if isinstance(meta, dict) else None
    return value if value in _SIGNUP_CONSOLES else None


def _configured_primary_super_admin_emails() -> set[str]:
    settings = get_settings()
    raw = ",".join(
        value
        for value in (
            settings.primary_super_admin_email,
            settings.primary_super_admin_emails,
        )
        if value
    )
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _is_primary_super_admin_email(email: str | None) -> bool:
    return bool(email and email.strip().lower() in _configured_primary_super_admin_emails())


async def _recover_primary_super_admin_user(
    db: AsyncSession,
    *,
    clerk_id: str,
    email: str | None,
    name: str | None,
    with_client,
    with_broker,
    with_product_access,
) -> User | None:
    """Bind or restore the configured owner account without widening access.

    JIT auth still defaults unknown sign-ins to CLIENT. This recovery path only
    applies to exact emails configured as primary super admins, so a normal user
    cannot obtain broader access through Clerk re-creation or a stale role row.
    """
    normalized = (email or "").strip().lower()
    if normalized not in _configured_primary_super_admin_emails():
        return None

    user = (
        await db.execute(
            select(User)
            .options(with_client, with_broker, with_product_access)
            .where(func.lower(User.email) == normalized)
            .limit(1)
        )
    ).scalar_one_or_none()

    if user is None:
        user = User(
            clerk_id=clerk_id,
            email=normalized,
            name=name or normalized.split("@")[0],
            role=Role.SUPER_ADMIN,
        )
        db.add(user)
        await db.flush()
        log.warning(
            "Provisioned configured primary super admin email=%s clerk_id=%s",
            normalized,
            clerk_id,
        )
    else:
        changed = False
        if user.clerk_id != clerk_id:
            user.clerk_id = clerk_id
            changed = True
        if user.role != Role.SUPER_ADMIN:
            user.role = Role.SUPER_ADMIN
            changed = True
        if user.deleted_at is not None:
            user.deleted_at = None
            changed = True
        if name and (not user.name or _looks_like_email_fallback_name(user.name, user.email)):
            user.name = name
            changed = True
        if changed:
            await db.flush()
            log.warning(
                "Recovered configured primary super admin email=%s clerk_id=%s",
                normalized,
                clerk_id,
            )

    return (
        await db.execute(
            select(User)
            .options(with_client, with_broker, with_product_access)
            .where(User.id == user.id)
        )
    ).scalar_one()


async def _resolve_current_user(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_dev_user: Annotated[str | None, Header()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User:
    """Returns the User row matching the Clerk JWT subject.

    In dev mode (no Clerk config), the optional `X-Dev-User` header selects a
    seeded user by email; default to the first super_admin so the desktop
    Dashboard works without Clerk being wired.
    """
    settings = get_settings()
    # Eager-load BOTH User.client and User.broker on every load path.
    # Multiple downstream routes touch `user.client.id` (CLIENT scoping)
    # or `user.broker.id` (BROKER scoping in /loans, /clients, /reports,
    # /ai-tasks, /agents/me/*). Bare relationship access in async session
    # context raises MissingGreenlet because lazy-loading needs greenlet
    # support. Loading them once here makes both relationships safe to
    # touch anywhere downstream.
    _with_client = selectinload(User.client)
    _with_broker = selectinload(User.broker)
    _with_product_access = selectinload(User.product_accesses)

    if not settings.clerk_secret_key:
        # Dev mode: short-circuit auth
        stmt = (
            select(User)
            .options(_with_client, _with_broker, _with_product_access)
            .where(User.email == x_dev_user)
            if x_dev_user
            else select(User)
            .options(_with_client, _with_broker, _with_product_access)
            .where(User.role == Role.SUPER_ADMIN)
            .limit(1)
        )
        user = (await db.execute(stmt)).scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "No dev user found. Run `python -m app.seed` first.",
            )
        await ensure_legacy_product_access(db, user)
        _enforce_account_active(user, request)
        _enforce_external_product_boundary(user, request)
        return user

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    token = authorization.split(" ", 1)[1]
    payload = await _verify_clerk_jwt(token)
    _enforce_mfa(payload)
    clerk_id = payload.get("sub")
    if not clerk_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token missing subject")
    user = (
        await db.execute(
            select(User)
            .options(_with_client, _with_broker, _with_product_access)
            .where(User.clerk_id == clerk_id)
        )
    ).scalar_one_or_none()
    if user is not None and _is_primary_super_admin_email(user.email) and (
        user.role != Role.SUPER_ADMIN or user.deleted_at is not None
    ):
        user = await _recover_primary_super_admin_user(
            db,
            clerk_id=clerk_id,
            email=user.email,
            name=user.name,
            with_client=_with_client,
            with_broker=_with_broker,
            with_product_access=_with_product_access,
        )
    if user is None:
        # Auto-provision on first sign-in. Default Clerk JWTs only carry the
        # `sub` claim, so we hit Clerk's REST API to pull the real email +
        # name; otherwise we'd end up with rows like `user_xxx@unknown` that
        # the dashboard can't personalize.
        clerk_user = await _fetch_clerk_user(clerk_id)
        email, name = _profile_from_clerk(payload, clerk_user, clerk_id)
        recovered_user = await _recover_primary_super_admin_user(
            db,
            clerk_id=clerk_id,
            email=email,
            name=name,
            with_client=_with_client,
            with_broker=_with_broker,
            with_product_access=_with_product_access,
        )
        if recovered_user is not None:
            from datetime import timedelta as _td

            now_dt = datetime.now(UTC)
            if recovered_user.last_seen_at is None or (now_dt - recovered_user.last_seen_at) >= _td(seconds=60):
                recovered_user.last_seen_at = now_dt
                await db.flush()
            await ensure_legacy_product_access(db, recovered_user)
            _enforce_account_active(recovered_user, request)
            _enforce_external_product_boundary(recovered_user, request)
            return recovered_user
        # If a row was pre-created by a team invite (has email + role but no
        # clerk_id yet), bind it instead of creating a duplicate.
        # Case-insensitive match: invited rows (e.g. vendor bucket access) are
        # stored lower-cased, but Clerk may return the email in a different
        # case. A case-sensitive compare would miss the invite and mint a
        # duplicate CLIENT row, silently stripping the user's granted access.
        invited = (
            await db.execute(
                select(User).options(_with_client, _with_broker, _with_product_access).where(
                    func.lower(User.email) == (email or "").lower(), User.clerk_id.is_(None)
                ).with_for_update(of=User)
            )
        ).scalar_one_or_none()
        if invited is not None:
            if invited.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
                from app.services.clerk import verified_primary_email

                if verified_primary_email(clerk_user) != invited.email.strip().casefold():
                    raise HTTPException(403, "Verify the primary email address listed on your firm invitation")
            invited.clerk_id = clerk_id
            if name and not invited.name:
                invited.name = name
            user = invited
            await db.flush()
            log.info("Bound invited row to clerk_id=%s for %s (role=%s)", clerk_id, email, user.role)
        elif _signup_console_from_clerk(clerk_user) == "capital":
            # Capital Partners portal sign-up (capital.qualifiedcommercial.com).
            # The person becomes a pending member of the loan-participation
            # program, never a borrower: no Client row, no funding book, and the
            # API admits the login to /api/v1/capital only (see
            # _enforce_external_product_boundary). Offerings stay hidden until a
            # super admin approves the accreditation questionnaire and the
            # waiting period has run.
            from app.capital_partners.services.members import ensure_member_for_user

            user = User(clerk_id=clerk_id, email=email, name=name, role=Role.CAPITAL_PARTNER)
            db.add(user)
            await db.flush()
            await ensure_member_for_user(db, user, display_name=name)
            user = (
                await db.execute(
                    select(User)
                    .options(_with_client, _with_broker, _with_product_access)
                    .where(User.id == user.id)
                )
            ).scalar_one()
            log.info("Auto-provisioned capital partner clerk_id=%s email=%s", clerk_id, email)
        else:
            user = User(clerk_id=clerk_id, email=email, name=name, role=Role.CLIENT)
            db.add(user)
            await db.flush()
            # Adoption guard — when an agent pre-creates a Client by
            # email (operator-side intake, agent invite, dashboard "+ New
            # lead"), that row sits with `user_id IS NULL` until the
            # borrower actually signs in via Clerk and a User row gets
            # auto-provisioned. Without this lookup the new User has no
            # linked Client → /clients/me 404s → mobile silently falls
            # back to self_directed AND the borrower can't see the
            # credit pull / docs / loan history the agent attached.
            # Match by email + null user_id so we never adopt a Client
            # that already belongs to someone else.
            #
            # We also stamp client_experience_mode=guided here when the
            # adopted row had a broker (the same default the operator
            # intake flow uses) so the deriveExperienceMode fallback on
            # the client side does the right thing immediately.
            from app.models.client import Client as _Client

            adoptable = (
                await db.execute(
                    select(_Client)
                    # Case-insensitive for the same reason the invite bind
                    # above is: Clerk returns whatever case the person typed,
                    # and an agent-created Client row is stored lower-cased.
                    # A case-sensitive compare here silently fails to adopt,
                    # which costs the borrower their documents, credit pull and
                    # loan history without any error being raised.
                    .where(
                        func.lower(_Client.email) == (email or "").lower(),
                        _Client.user_id.is_(None),
                    )
                    .order_by(_Client.created_at.desc())
                )
            ).scalars().all()
            if adoptable:
                target = adoptable[0]
                target.user_id = user.id
                if target.client_experience_mode is None and target.broker_id is not None:
                    target.client_experience_mode = "guided"
                    if target.client_experience_mode_reason is None:
                        target.client_experience_mode_reason = "agent_invited"
                    if target.client_experience_mode_locked_by is None:
                        target.client_experience_mode_locked_by = "agent"
                await db.flush()
                log.info(
                    "Adopted pre-existing Client id=%s email=%s onto auto-provisioned user clerk_id=%s",
                    target.id, email, clerk_id,
                )
                if len(adoptable) > 1:
                    # Surface duplicates so we don't silently leave
                    # historical credit pulls / docs stranded on a
                    # different row. Operators will see this in logs
                    # and can merge via the support runbook.
                    log.warning(
                        "Multiple orphan Client rows for email=%s (%d found). Adopted the newest; "
                        "older rows still hold credit pulls / docs / loans and need manual merge.",
                        email, len(adoptable),
                    )
            else:
                from app.services.payment_authorization import primary_super_admin

                owner = await primary_super_admin(db)
                client = _Client(
                    user_id=user.id,
                    name=name or email.split("@")[0],
                    email=email,
                    originating_agent_id=owner.id if owner else None,
                    current_agent_id=owner.id if owner else None,
                    source_channel="self_signup",
                    client_experience_mode="self_directed",
                    client_experience_mode_reason="self_signup_super_admin_assigned",
                    client_experience_mode_locked_by="firm",
                )
                db.add(client)
                await db.flush()
                log.info(
                    "Auto-created Client id=%s for self-signup email=%s assigned_owner=%s",
                    client.id,
                    email,
                    owner.email if owner else None,
                )
            # Re-fetch with the relationship eagerly loaded so downstream
            # `user.client` accesses don't trigger a lazy-load. A freshly
            # added User without a Client row would still need the eager
            # load; one that just adopted a Client needs the relationship
            # to reflect the link.
            user = (
                await db.execute(
                    select(User)
                    .options(_with_client, _with_broker, _with_product_access)
                    .where(User.id == user.id)
                )
            ).scalar_one()
            log.info("Auto-provisioned user clerk_id=%s email=%s name=%s", clerk_id, email, name)
        await enroll_verified_signup(db, user, clerk_user)
    elif (
        user.email.endswith("@unknown")
        or user.name.startswith("user_")
        or _looks_like_email_fallback_name(user.name, user.email)
    ):
        # Backfill: an existing row that never got a real email/name
        # (because the Clerk fetch wasn't wired up at sign-in time, or
        # because the user's Clerk profile was empty at first sign-in
        # and we wrote the email local-part as a placeholder name) gets
        # repaired on the next /auth/me. Idempotent.
        #
        # We also propagate any name change down to user.client.name
        # when it's safe to do so (Client.name matched the old
        # user.name, or it also looks like an email-fallback). This
        # keeps the borrower's display identity consistent across
        # User-driven UI (auth header) and Client-driven UI (PDF
        # letter, credit pulls, calendar invitees) without clobbering
        # a Client.name that an operator manually customized.
        clerk_user = await _fetch_clerk_user(clerk_id)
        email, name = _profile_from_clerk(payload, clerk_user, clerk_id)
        if email != user.email or name != user.name:
            first_known_email = user.email.endswith("@unknown")
            old_name = user.name
            user.email = email
            user.name = name
            client = getattr(user, "client", None)
            if client is not None and client.name and (
                client.name == old_name
                or _looks_like_email_fallback_name(client.name, user.email)
            ):
                client.name = name
            await db.flush()
            if first_known_email:
                await enroll_verified_signup(db, user, clerk_user)
            log.info(
                "Backfilled identity for clerk_id=%s email=%s name=%r (was %r)",
                clerk_id, email, name, old_name,
            )

    # Ensure every BROKER-role user has a Broker row. Without one, the
    # `user.broker.id` scope filter in /loans, /clients, /reports,
    # /ai-tasks, /agents/me/* silently no-ops — meaning the broker
    # would see firm-wide data instead of their own book. Auto-create
    # on first authed request (idempotent — only fires when missing).
    if user.role == Role.BROKER and user.broker is None:
        from app.models.broker import Broker as _Broker
        broker = _Broker(
            user_id=user.id,
            display_name=user.name or user.email or "Broker",
        )
        db.add(broker)
        await db.flush()
        # Re-fetch with relationships loaded so downstream
        # `user.broker.id` resolves without a lazy round-trip.
        user = (
            await db.execute(
                select(User)
                .options(_with_client, _with_broker, _with_product_access)
                .where(User.id == user.id)
            )
        ).scalar_one()
        log.info(
            "Auto-provisioned Broker row for user=%s email=%s",
            user.id, user.email,
        )
    # Presence (alembic 0046) — bump on every authed request. The
    # column is indexed (partial, WHERE NOT NULL) so future "who's
    # online" queries stay cheap. We update at most once per minute to
    # avoid hammering Postgres on the chatty endpoints (workspace,
    # secretary, recalc) that fire 5-10x per page load.
    from datetime import timedelta as _td
    now_dt = datetime.now(UTC)
    if user.last_seen_at is None or (now_dt - user.last_seen_at) >= _td(seconds=60):
        user.last_seen_at = now_dt
        await db.flush()
    await ensure_legacy_product_access(db, user)
    _enforce_account_active(user, request)
    _enforce_external_product_boundary(user, request)
    return user


async def get_current_user(
    user: Annotated[User, Depends(_resolve_current_user)],  # noqa: B008
) -> User:
    """The resolved user, with the request context told who it is.

    A thin wrapper over the resolution itself, which has four return paths.
    Naming the actor here rather than at each of them means a new path cannot
    forget, and it is the only place in the request lifecycle where the identity
    is actually known — the middleware binds the request id long before anyone
    has read the token.
    """
    request_context.set_actor(user.id, actor_label=str(getattr(user, "role", "") or "user"))
    return user


async def resolve_user_from_headers(
    request: Request,
    *,
    authorization: str | None,
    x_dev_user: str | None,
    db: AsyncSession,
) -> User:
    """Resolve the caller outside the dependency graph.

    A streaming route owns its own session: the request-scoped one from
    `get_db` would otherwise stay open for the life of the stream, so the route
    opens a short-lived session, authenticates, commits and closes it before a
    single frame is sent. That is why it cannot declare `CurrentUser` and why
    this seam exists rather than each such route reaching into the private
    resolver: `get_current_user` was reduced to a one-parameter wrapper over
    `_resolve_current_user` and the only direct caller — the communication
    event stream — kept passing four keyword arguments. Nothing failed at
    import; every connection failed at runtime with a `TypeError` swallowed
    into a bare 500. A caller that goes through this function breaks at import
    time on the next rename, and gets the same actor naming `get_current_user`
    applies, which the stream had lost.

    Same contract as `CurrentUser` — the four return paths of the resolver,
    the account/boundary gates, the request context told who the actor is —
    only the session is the caller's.
    """
    user = await _resolve_current_user(request, authorization, x_dev_user, db)
    request_context.set_actor(user.id, actor_label=str(getattr(user, "role", "") or "user"))
    return user


def _enforce_account_active(user: User, request: Request) -> None:
    """Deny removed/suspended accounts at the common authentication boundary."""

    if getattr(user, "deleted_at", None) is not None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": "account_removed",
                "message": "This login has been removed. Contact your administrator.",
            },
        )

    if getattr(user, "account_status", "active") != "suspended":
        return
    if request.url.path.rstrip("/").endswith("/auth/me"):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail={
            "code": "account_suspended",
            "message": "This login is suspended. Contact your administrator.",
        },
    )


_CAPITAL_API_PREFIXES = ("/api/v1/capital",)
_AUDIT_EXTERNAL_API_PREFIXES = (
    "/api/v1/dealer-os",
    "/api/v1/application-profiles",
    "/api/v1/communications",
    "/api/v1/property-intelligence/address",
)


def _enforce_external_product_boundary(user: User, request: Request) -> None:
    """Keep Audit-only identities out of Funding/operator APIs.

    Legacy Audit clients retain ``Role.DEALER`` during the compatibility
    window. Older Funding routes do not all know that role, so an explicit
    default-deny boundary is required before endpoint-specific scoping runs.
    Dual-access identities retain Funding access and are then confined by the
    existing Client/DealerBusiness ownership scopes.
    """

    if user.role == Role.CAPITAL_PARTNER:
        # The member portal's API and nothing else. Default-deny, like the
        # audit boundary below: a route that does not know this role would
        # otherwise fall through to whatever its scoping helper returns.
        path = request.url.path.rstrip("/") or "/"
        if path.endswith("/auth/me") or any(
            path == prefix or path.startswith(f"{prefix}/") for prefix in _CAPITAL_API_PREFIXES
        ):
            return
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": "product_access_required",
                "message": "This login opens the Capital Partners portal only.",
            },
        )
    if user.role not in {Role.CLIENT, Role.DEALER}:
        return
    path = request.url.path.rstrip("/") or "/"
    if path.endswith("/auth/me"):
        return
    if path == "/api/v1/loan-portal" or path.startswith("/api/v1/loan-portal/"):
        if get_settings().loan_portal_enabled and has_product_access(user, ProductAccountType.LOANS):
            return
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Loans access is not enabled")
    if has_product_access(user, ProductAccountType.FUNDING):
        return
    if has_product_access(user, ProductAccountType.AUDIT) and any(
        path == prefix or path.startswith(f"{prefix}/")
        for prefix in _AUDIT_EXTERNAL_API_PREFIXES
    ):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail={
            "code": "product_access_required",
            "message": "This login is not enabled for the Funding platform.",
        },
    )


def _looks_like_email_fallback_name(name: str | None, email: str | None) -> bool:
    """Heuristic for "this name was auto-generated from the email
    local-part because Clerk had no first/last on file at first
    sign-in." When True we treat the name as stale and re-pull from
    Clerk on the next authed request.

    Matches: lowercase / no whitespace / equals the email local-part
    case-insensitively. Doesn't match a real one-word name like
    "Madonna" because Clerk profiles for those would typically be set
    explicitly anyway and not equal the email's local-part."""
    if not name or not email or "@" not in email:
        return False
    local = email.split("@", 1)[0].strip().lower()
    return name.strip().lower() == local


def require_role(*roles: Role):
    """Dependency factory for role-gated endpoints."""

    async def checker(user: User = Depends(get_current_user)) -> User:  # noqa: B008
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return user

    return checker


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_funding_access(
    user: User = Depends(get_current_user),  # noqa: B008
) -> User:
    if not has_product_access(user, ProductAccountType.FUNDING):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Funding access is not enabled")
    return user


async def require_audit_access(
    user: User = Depends(get_current_user),  # noqa: B008
) -> User:
    if not has_product_access(user, ProductAccountType.AUDIT):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Audit access is not enabled")
    return user


FundingUser = Annotated[User, Depends(require_funding_access)]
AuditUser = Annotated[User, Depends(require_audit_access)]


async def require_valid_credit_pull(
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User:
    """Soft-pull gate for client-facing rate views.

    CLIENT role must have a non-expired completed credit pull on file. Any
    other role (BROKER, LOAN_EXEC, SUPER_ADMIN) is exempt — they need to
    see rates to advise. Returns the original user object so callers can
    chain it as their auth dependency.

    The 403 body uses a structured `code` so the frontend fetch wrapper
    can detect it and trigger the repull modal — distinct from generic
    role 403s.
    """
    from app.enums import CreditPullStatus
    from app.models.credit_pull import CreditPull

    if user.role != Role.CLIENT:
        return user
    from app.services.payment_authorization import require_payment_authorized_for_credit

    await require_payment_authorized_for_credit(db, user)
    cid = user.client.id if user.client else None
    if cid is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": "credit_pull_required",
                "message": "Soft credit pull required to view rates.",
            },
        )
    stmt = (
        select(CreditPull)
        .where(CreditPull.client_id == cid)
        .where(CreditPull.status == CreditPullStatus.COMPLETED)
        .where(CreditPull.expires_at > datetime.now(UTC))
        # A pull the bureau answered without a score, or whose "score" is the
        # identity-check stand-in, is not a credit check for rate purposes.
        .where(CreditPull.fico.is_not(None))
        .where(or_(CreditPull.notes.is_(None), ~CreditPull.notes.like("%fico_source=intelligence-proxy%")))
        .limit(1)
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": "credit_pull_required",
                "message": "Soft credit pull required to view rates.",
            },
        )
    return user


GatedUser = Annotated[User, Depends(require_valid_credit_pull)]
