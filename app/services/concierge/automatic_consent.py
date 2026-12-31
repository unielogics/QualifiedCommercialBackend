"""Optional UltraFlex AI replies and one incomplete-file reminder after inactivity.

Caller authenticates the portal session, checks disclosure, scope and revision,
and holds file, recipient and conversation locks in the existing order. Recheck
at dispatch. Permission alone never schedules a reminder or authorizes a send.
"""

from datetime import UTC

from fastapi import HTTPException
from sqlalchemy import func, select

from app.dealer_os.models import DealerRepContact
from app.models.client import Client
from app.models.concierge import Event
from app.models.prospect_outreach import EmailSuppression
from app.services.application_programs import email_is_suppressed
from app.services.concierge import state
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.ultraflex_verification import digest

DISCLOSURE = "uf-assist-auto-v2"
CHANNELS = frozenset(("sms", "whatsapp", "email"))
_GRANT, _REVOKE = "auto_grant", "auto_revoke"


def _evidence(row, draft, intake, event, version):
    # At most 78 characters in Event.dedupe. A version breaks same-clock ties.
    proof = digest(
        DISCLOSURE,
        row.program,
        intake.id,
        intake.client_id,
        draft.profile_id,
        draft.bucket_id,
        draft.room_link_id,
        state.scope(draft),
        row.recipient_key,
        event.channel,
        event.kind,
        event.locale,
        state.utc(event.at).astimezone(UTC).isoformat(),
        version,
    )
    return f"a2:{version:010d}:{proof}"


async def _latest(db, row):
    # Read only consent evidence. Never fall back to an earlier grant when
    # the most recent record is invalid, even if the timestamps are identical.
    # Use a fresh, read-only projection on every portal read. Provider receipts,
    # queued work and session-cached Event instances are not consent evidence.
    events = await db.execute(
        select(
            Event.channel, Event.kind, Event.locale, Event.at, Event.dedupe,
            Event.disclosure, Event.actor_id,
        ).where(
            Event.intake_id == row.intake_id,
            Event.kind.in_((_GRANT, _REVOKE)),
        )
    )
    winners = {}
    invalid = set()
    versions = {}
    for event in events:
        if event.channel not in CHANNELS:
            invalid.update(CHANNELS)
            continue
        parts = event.dedupe.split(":")
        if (
            len(parts) != 3
            or parts[0] != "a2"
            or len(parts[1]) != 10
            or not parts[1].isascii()
            or not parts[1].isdigit()
        ):
            invalid.add(event.channel)
            continue
        version = int(parts[1])
        if not 0 < version <= row.version:
            invalid.add(event.channel)
            continue
        if version in versions:
            invalid.update((versions[version], event.channel))
        versions[version] = event.channel
        previous = winners.get(event.channel)
        if not previous or version > previous[0]:
            winners[event.channel] = (version, event)
    return {ch: pair for ch, pair in winners.items() if ch not in invalid}


def _verified(draft, stamp, now):
    # Resume can refresh a verification timestamp. An unchanged valid file
    # does not require another OTP merely because the original check is old.
    return bool(stamp and state.utc(draft.created_at) <= state.utc(stamp) <= now)


async def _email_allowed(db, draft, intake, now):
    email = (draft.email or "").strip().lower()
    if (
        not _verified(draft, draft.email_verified_at, now)
        or not email
        or email != (intake.email or "").strip().lower()
        or await email_is_suppressed(db, intake.client_id)
        or await db.scalar(
            select(EmailSuppression.id)
            .where(EmailSuppression.email_normalized == email, EmailSuppression.active.is_(True))
            .limit(1)
        )
    ):
        return False
    matches = (
        await db.scalars(
            select(Client.id).where(func.lower(func.trim(Client.email)) == email).limit(2)
        )
    ).all()
    if matches != [intake.client_id]:
        return False
    if await db.scalar(
        select(DealerRepContact.id)
        .where(func.lower(func.trim(DealerRepContact.email)) == email)
        .limit(1)
    ):
        return False
    return not await db.scalar(
        select(state.Draft.id)
        .join(state.Intake, state.Intake.id == state.Draft.intake_id)
        .where(
            state.Draft.id != draft.id,
            func.lower(func.trim(state.Draft.email)) == email,
            state.Draft.email_verified_at.is_not(None),
            state.Intake.archived_at.is_(None),
        )
        .limit(1)
    )


async def _eligible(db, row, draft, intake, channels, now):
    if (
        not channels
        or row.program != state.PROGRAM
        or row.handoff
        or row.callback_requested
        or row.owner_id
        or row.status in ("suppressed", "closed", "review", "paused", "dead_letter")
        or draft.submitted_at
        or state.utc(draft.expires_at) <= now
        or intake.archived_at
        or intake.delete_requested_at
        or intake.completed_at
        or (intake.intake_state or {}).get("ultraflex_application", {}).get("enhanced_program")
        or not _verified(draft, draft.pin_configured_at, now)
        or not _verified(draft, draft.sms_verified_at, now)
        or await state.blocked(db, row, draft, intake)
        or await db.scalar(select(Client.contact_permission).where(Client.id == intake.client_id))
        == NO_DIRECT_CONTACT
    ):
        return set()
    allowed = set(channels)
    if "email" in allowed and not await _email_allowed(db, draft, intake, now):
        allowed.remove("email")
    return allowed


def _matches(row, draft, intake):
    return bool(row and intake.id and row.intake_id == draft.intake_id == intake.id)


async def effective_grants(db, row, draft, intake, now):
    if not _matches(row, draft, intake):
        return {}
    latest = await _latest(db, row)
    if not latest:
        return {}
    stopped = await db.scalar(
        select(func.max(Event.at)).where(
            Event.intake_id == row.intake_id, Event.kind == "suppressed"
        )
    )
    evidence = {
        channel: event
        for channel, (version, event) in latest.items()
        if event.kind == _GRANT
        and event.disclosure == DISCLOSURE
        and event.actor_id is None
        and event.locale in ("en", "es")
        and (not stopped or state.utc(stopped) < state.utc(event.at))
        and state.utc(event.at) <= now
        and event.dedupe == _evidence(row, draft, intake, event, version)
    }
    allowed = await _eligible(db, row, draft, intake, evidence, now)
    return {channel: evidence[channel] for channel in allowed}


async def current(db, row, draft, intake, now) -> set[str]:
    return set(await effective_grants(db, row, draft, intake, now))


async def selections(db, row) -> set[str]:
    """Include held choices for the revocation UI only. Never use to send."""
    if not row:
        return set()
    latest = await _latest(db, row)
    return {ch for ch, (_, e) in latest.items() if e.kind == _GRANT}


async def granted_before(db, row, draft, intake, channel, happened_at, now) -> bool:
    """A later re-grant must never revive an older queued message."""
    grant = (await effective_grants(db, row, draft, intake, now)).get(channel)
    return bool(grant and happened_at and state.utc(grant.at) < state.utc(happened_at) <= now)


async def save(db, row, draft, intake, selected: set[str], locale, now) -> bool:
    """Replace the automatic choices only. Revocation remains available during holds."""
    if (
        not isinstance(selected, (set, frozenset))
        or not selected <= CHANNELS
        or locale not in ("en", "es")
    ):
        raise HTTPException(422, "Invalid application assistance preferences.")
    if not row and not selected:
        return False
    if not _matches(row, draft, intake):
        raise HTTPException(409, "Refresh your application before making a change.")
    prior = await selections(db, row)
    remove = prior - selected
    add = selected - prior
    # Retained boxes are not a new grant to a changed recipient. Revoke and
    # explicitly grant again to bind a new scope.
    if add and await _eligible(db, row, draft, intake, add, now) != add:
        raise HTTPException(409, "Contact is unavailable.")
    if "whatsapp" in remove:
        from app.services.concierge import whatsapp_reminder

        await whatsapp_reminder.revoke(db, row, now)
    for kind, channels in ((_REVOKE, remove), (_GRANT, add)):
        for channel in sorted(channels):
            event = state.record(db, row, kind, now, disclosure=DISCLOSURE)
            event.channel, event.locale = channel, locale
            event.dedupe = _evidence(row, draft, intake, event, row.version)
    return bool(remove or add)
