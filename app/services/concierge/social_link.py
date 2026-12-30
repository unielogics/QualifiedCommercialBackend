"""Optional, inbound-only AI assistance on a verified UltraFlex file.

Never accept a recipient, file ID or social handle from the portal. The webhook
establishes the asset and sender. Only the protected application issues a code.
Lock order for mutations is principal (if linked), draft, recipient, conversation,
then pairing. Never lock a principal after the draft.
"""

import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import get_settings
from app.models.concierge import Conversation, Event, ResponseLead, SocialPairing, SocialPrincipal
from app.services import ultraflex_sessions as sessions
from app.services.ai import concierge_progress as program
from app.services.concierge import social_scope, state
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.ultraflex_verification import digest

CHANNELS = ("messenger", "instagram")
DISCLOSURE = "uf-social-v1"
TTL = timedelta(minutes=5)
_HEX = re.compile("[a-f0-9]{64}")
_COPY = {
    "en": (
        "I agree to link my {name} account to this application so Qualified Commercial’s "
        "AI can reply to my requests for application help there. Optional. No marketing "
        "or reminders. I can revoke access here or reply STOP. I will send the one-time "
        "code only to Qualified Commercial from my own account."
    ),
    "es": (
        "Acepto vincular mi cuenta de {name} a esta solicitud para que la IA de Qualified "
        "Commercial responda allí a mis consultas sobre la solicitud. Es opcional. Sin "
        "publicidad ni recordatorios. Puedo revocar el acceso aquí o responder STOP. "
        "Enviaré el código de un solo uso únicamente a Qualified Commercial desde mi cuenta."
    ),
}


def enabled():
    cfg = get_settings()
    return cfg.concierge_enabled and cfg.concierge_social_enabled


def _key():
    return get_settings().concierge_social_key.get_secret_value().encode()


def _configured(channel):
    from app.services.concierge.social_inbound import route

    return enabled() and channel in CHANNELS and route(channel) is not None


def _in_scope(channel, file_id, principal=None):
    from app.services.concierge.social_inbound import route

    dest = route(channel)
    audience = social_scope.audience(dest)
    return bool(
        audience
        and audience.permits_file(dest, file_id)
        and (principal is None or audience.permits_sender(principal.key))
    )


async def _available(db, channel, file_id, principal=None):
    # A provider hold blocks new codes and replies, not verification of an
    # existing binding for an inbound request for staff to call.
    from app.services.concierge import social_hold
    from app.services.concierge.social_inbound import cleared

    return (
        _configured(channel)
        and _in_scope(channel, file_id, principal)
        and cleared(channel, datetime.now(UTC))
        and not await social_hold.blocked(db, channel)
    )


def _binding(row, draft, intake, link, actor=""):
    cfg = get_settings()
    return digest(
        DISCLOSURE,
        link.channel,
        link.locale,
        state.utc(link.granted_at).isoformat(),
        cfg.concierge_social_meta_app_id,
        cfg.concierge_social_page_id,
        cfg.concierge_social_instagram_id if link.channel == "instagram" else "",
        state.scope(draft),
        row.recipient_key,
        intake.id,
        intake.client_id,
        draft.profile_id,
        draft.bucket_id,
        draft.room_link_id,
        actor,
    )


async def _eligible(db, row, draft, intake, now):
    if (
        not enabled()
        or len(_key()) < 32
        or row.program != state.PROGRAM
        or row.intake_id != draft.intake_id
        or intake.id != row.intake_id
        or row.handoff
        or row.callback_requested
        or row.owner_id
        or row.status in ("suppressed", "closed", "review", "paused", "dead_letter")
        or intake.delete_requested_at
        or intake.completed_at
        or draft.submitted_at
        or not draft.sms_verified_at
        or not draft.pin_configured_at
        or state.utc(draft.expires_at) <= now
        or await state.blocked(db, row, draft, intake)
        or await db.scalar(
            select(state.Client.contact_permission).where(state.Client.id == intake.client_id)
        )
        == NO_DIRECT_CONTACT
    ):
        return False
    lead = await db.get(ResponseLead, intake.id, populate_existing=True)
    if lead and (lead.owner_id or lead.status != "open" or lead.mode == "callback"):
        return False
    try:
        await sessions.application_room(db, draft)
        progress = await program.project(db, draft, intake)
    except (ValueError, HTTPException):
        return False
    return not progress.submitted and not progress.review


def _principal_ok(principal, channel):
    return bool(
        principal
        and channel in CHANNELS
        and principal.channel == channel
        and isinstance(principal.key, str)
        and _HEX.fullmatch(principal.key)
        and not principal.suppressed
        and not principal.paused
    )


async def active(db, principal, row, draft, intake, now) -> bool:
    """Revalidate immediately before a reply, under the sender and file locks."""
    return bool(
        principal
        and await _available(db, principal.channel, principal.intake_id, principal)
        and await verified_request(db, principal, row, draft, intake, now)
    )


async def verified_request(db, principal, row, draft, intake, now) -> bool:
    """Verify an existing grant for staff routing only. Never authorizes a reply."""
    if not (
        principal
        and row
        and draft
        and intake
        and _configured(principal.channel)
        and _in_scope(principal.channel, principal.intake_id, principal)
        and _principal_ok(principal, principal.channel)
        and principal.intake_id == row.intake_id
        and principal.linked_at
    ):
        return False
    link = await db.get(SocialPairing, (row.intake_id, principal.channel), populate_existing=True)
    return bool(
        link
        and link.disclosure == DISCLOSURE
        and link.used_at
        and not link.revoked_at
        and link.code_digest is None
        and state.utc(link.granted_at) <= state.utc(link.used_at) < state.utc(link.expires_at)
        and state.utc(link.used_at) == state.utc(principal.linked_at) <= now
        and link.binding == _binding(row, draft, intake, link, principal.key)
        and await _eligible(db, row, draft, intake, now)
    )


def _record(db, row, link, kind, now):
    event = state.record(db, row, kind, now, disclosure=DISCLOSURE)
    event.channel, event.locale = link.channel, link.locale


async def pair(db, *, principal, channel, pair: str, occurred, now) -> bool:
    """Consume a pre-hashed QC command from one authenticated, locked sender."""
    if (
        not _configured(channel)
        or not _principal_ok(principal, channel)
        or principal.intake_id
        or principal.linked_at
        or not isinstance(pair, str)
        or not _HEX.fullmatch(pair)
        or not isinstance(occurred, datetime)
        or not occurred.tzinfo
        or not timedelta(0) <= now - occurred < TTL
    ):
        return False
    file_id = await db.scalar(
        select(SocialPairing.intake_id).where(
            SocialPairing.channel == channel, SocialPairing.code_digest == pair
        )
    )
    if not file_id or not await _available(db, channel, file_id, principal):
        return False
    phone = await db.scalar(
        select(state.Draft.phone).where(state.Draft.intake_id == file_id).with_for_update()
    )
    if not phone:
        return False
    await state.lock_recipient(db, phone)
    linked = await state.file_for(db, file_id, lock=True)
    if not linked:
        return False
    row, draft, intake = linked
    link = await db.get(
        SocialPairing, (file_id, channel), with_for_update=True, populate_existing=True
    )
    if (
        not link
        or link.code_digest != pair
        or link.used_at
        or link.revoked_at
        or link.disclosure != DISCLOSURE
        or link.locale not in ("en", "es")
        or not state.utc(link.granted_at) <= occurred <= now < state.utc(link.expires_at)
        or link.binding != _binding(row, draft, intake, link)
        or await db.scalar(
            select(SocialPrincipal.key).where(
                SocialPrincipal.intake_id == file_id, SocialPrincipal.channel == channel
            )
        )
        or not await _eligible(db, row, draft, intake, now)
    ):
        return False
    link.used_at, link.code_digest = now, None
    link.binding = _binding(row, draft, intake, link, principal.key)
    principal.intake_id, principal.linked_at = file_id, now
    _record(db, row, link, "social_linked", now)
    await db.flush()
    return True


async def _issue(db, row, draft, intake, link, payload, now):
    if not payload.agree:
        raise HTTPException(422, "Explicit consent required.")
    if link and link.used_at and not link.revoked_at:
        raise HTTPException(409, "Revoke the current link first.")
    if not await _available(db, payload.channel, row.intake_id) or not await _eligible(
        db, row, draft, intake, now
    ):
        raise HTTPException(409, "Contact is unavailable.")
    if (
        await db.scalar(
            select(func.count())
            .select_from(Event)
            .where(
                Event.intake_id == intake.id,
                Event.kind == "social_grant",
                Event.at > now - timedelta(hours=1),
            )
        )
        >= 6
    ):
        raise HTTPException(429, "Too many changes. Please try later.")
    if link is None:
        link = SocialPairing(intake_id=intake.id, channel=payload.channel)
        db.add(link)
    code = secrets.token_hex(16)
    text = b"pair:" + payload.channel.encode() + b":" + code.encode()
    link.code_digest = hmac.new(_key(), text, "sha256").hexdigest()
    link.locale, link.disclosure = payload.locale, DISCLOSURE
    link.granted_at, link.expires_at = now, min(now + TTL, state.utc(draft.expires_at))
    link.revoked_at = link.used_at = None
    link.binding = _binding(row, draft, intake, link)
    _record(db, row, link, "social_grant", now)
    return {"code": code, "command": "QC " + code}


async def _summary(db, intake_id, locale, now):
    links = {
        link.channel: link
        for link in await db.scalars(
            select(SocialPairing).where(SocialPairing.intake_id == intake_id)
        )
    }
    accounts = {
        p.channel: p
        for p in await db.scalars(
            select(SocialPrincipal).where(
                SocialPrincipal.intake_id == intake_id, SocialPrincipal.channel.in_(CHANNELS)
            )
        )
    }
    result = {}
    for channel in CHANNELS:
        link, account = links.get(channel), accounts.get(channel)
        status = "unlinked"
        if link:
            if link.revoked_at or (account and account.suppressed):
                status = "revoked"
            elif link.used_at:
                status = "linked" if _principal_ok(account, channel) else "paused"
            else:
                status = "pending" if now < state.utc(link.expires_at) else "expired"
        result[channel] = {
            "disclosure": _COPY[locale].format(name=channel.title()),
            "available": await _available(db, channel, intake_id),
            "status": status,
            "granted_at": state.utc(link.granted_at) if link else None,
            "expires_at": state.utc(link.expires_at) if status == "pending" else None,
            "linked_at": state.utc(link.used_at) if link else None,
            "revoked_at": state.utc(link.revoked_at) if link else None,
        }
    return result


async def portal(db, request, *, locale, payload=None, revoke=False):
    draft = await sessions.authorize(db, request)
    sessions.require_banking_access(draft)
    if not draft.sms_verified_at or not draft.pin_configured_at:
        raise HTTPException(403, "Verify the mobile number first.")
    file_id = draft.intake_id
    if payload:
        # Same order as the worker. If a link is created between these reads,
        # its version increment forces the stale portal request to refresh.
        principal = await db.scalar(
            select(SocialPrincipal)
            .where(SocialPrincipal.intake_id == file_id, SocialPrincipal.channel == payload.channel)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        db.expire(draft)
        draft = await sessions.authorize(db, request, lock=True)
        sessions.require_banking_access(draft)
        if draft.intake_id != file_id or not draft.sms_verified_at or not draft.pin_configured_at:
            raise HTTPException(409, "Refresh your application before making a change.")
        await state.lock_recipient(db, draft.phone)
    intake = await sessions._active_intake(db, draft)
    row = await db.get(
        Conversation, file_id, with_for_update=payload is not None, populate_existing=True
    )
    now = datetime.now(UTC)
    scope = state.scope(draft)
    result = {}
    if payload:
        if payload.scope != scope or payload.version != (row.version if row else 0):
            raise HTTPException(409, "Refresh your application before making a change.")
        link = await db.get(
            SocialPairing, (file_id, payload.channel), with_for_update=True, populate_existing=True
        )
        if revoke:
            if link and row and not link.revoked_at:
                link.revoked_at, link.code_digest = now, None
                if principal:
                    principal.suppressed = principal.paused = True
                    principal.intake_id = None
                _record(db, row, link, "social_revoke", now)
        else:
            if principal:
                raise HTTPException(409, "Revoke the current link first.")
            if not row:
                row = Conversation(
                    intake_id=file_id,
                    program=state.PROGRAM,
                    recipient_key=state.key(draft.phone),
                    locale=locale,
                    last_action="social_grant",
                    last_action_at=now,
                )
                db.add(row)
                await db.flush()
            result = await _issue(db, row, draft, intake, link, payload, now)
        await db.flush()
    return {
        **result,
        "scope": scope,
        "version": row.version if row else 0,
        "disclosure_version": DISCLOSURE,
        "channels": await _summary(db, file_id, locale, now),
    }
