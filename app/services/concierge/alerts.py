"""Private staff notifications for the Lead Response Center.

Join the lead transaction for the bell and its scoped real-time invalidation.
Reserve any optional push separately after commit. Acknowledgement cancels
the initial wave only. An attempt alone does not establish human contact.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from app.config import get_settings
from app.db import SessionLocal
from app.enums import ProductAccountType, Role
from app.models.client import Client
from app.models.concierge import Conversation, ResponseAlert, ResponseLead
from app.models.device_token import DeviceToken
from app.models.lead_alerts import LeadAlertPreference
from app.models.notification import Notification
from app.models.user import User
from app.services import notifications, push
from app.services.ai import agent_settings
from app.services.communication_scope import canonical_phone
from app.services.concierge import state
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.notification_groups import RESPONSE_TARGET
from app.services.sms import is_opted_out
from app.services.user_access import has_product_access

log = logging.getLogger(__name__)
_LEASE = timedelta(seconds=25)
_NEXT_PHASE = {0: 60, 60: 90, 90: 120, 120: 240}
_COPY = {
    0: ("A new request needs a response.", "Una nueva solicitud necesita atención."),
    60: ("A request needs backup coverage.", "Se necesita apoyo para atender una solicitud."),
    90: (
        "A request needs supervisor attention.",
        "Una solicitud requiere atención del supervisor.",
    ),
    120: (
        "A response deadline passed. Review the queue.",
        "Venció un plazo de respuesta. Revise la cola.",
    ),
}


def _ids(raw: str) -> tuple[UUID, ...]:
    try:
        return tuple(
            dict.fromkeys(UUID(value.strip()) for value in raw.split(",") if value.strip())
        )
    except ValueError:
        return ()


def _roster():
    cfg = get_settings()
    return _ids(cfg.lead_response_duty_ids), _ids(cfg.lead_response_backup_ids)


def _enabled():
    cfg = get_settings()
    return cfg.concierge_enabled and cfg.lead_response_enabled


def can_view(user) -> bool:
    """Used for historical bell reads as well as active queue access."""
    clerk = (getattr(user, "clerk_id", None) or "").strip()
    if (
        not _enabled()
        or not clerk
        or clerk.startswith("pending:")
        or getattr(user, "account_status", None) != "active"
        or getattr(user, "deleted_at", None) is not None
    ):
        return False
    if user.role == Role.SUPER_ADMIN:
        return True
    duty, backup = _roster()
    return user.role == Role.LOAN_EXEC and user.id in duty + backup


async def allowed(db, user) -> bool:
    if not _enabled() or user.role not in {
        Role.SUPER_ADMIN,
        Role.LOAN_EXEC,
    }:
        return False
    current = await db.get(User, user.id, populate_existing=True)
    return bool(
        current and can_view(current) and has_product_access(current, ProductAccountType.FUNDING)
    )


async def _recipients(db, lead):
    """Only configured staff or the assigned owner. No role-wide fallback."""
    duty, backup = _roster()
    ids = tuple(dict.fromkeys((*duty, *backup, *([lead.owner_id] if lead.owner_id else []))))
    if not ids:
        return {}, (), ()
    rows = await db.execute(
        select(User, LeadAlertPreference)
        .outerjoin(LeadAlertPreference, LeadAlertPreference.user_id == User.id)
        .where(User.id.in_(ids))
        .execution_options(populate_existing=True)
    )
    people = {}
    for user, pref in rows:
        if not can_view(user) or not has_product_access(user, ProductAccountType.FUNDING):
            continue
        # A saved opt-out or email-only choice takes precedence over routing.
        if pref and (not pref.new_leads or pref.channel not in {"both", "bell"}):
            continue
        people[user.id] = user
    return people, tuple(k for k in duty if k in people), tuple(k for k in backup if k in people)


def _open(lead):
    return bool(
        lead
        and lead.status == "open"
        and lead.phase in _NEXT_PHASE
        and not lead.connected_at
        and not (lead.mode == "assistant" and lead.assistant_accepted_at)
        and not (lead.mode == "callback" and lead.callback_completed_at)
        and (lead.phase or not (lead.acknowledged_at or lead.owner_id or lead.attempted_at))
    )


async def _contact_numbers(db, intake_id):
    """Read current holds and linked routing numbers without loading a customer file."""
    intake, draft = state.Intake, state.Draft
    row = (
        await db.execute(
            select(
                intake.client_contact_suppressed,
                Client.contact_permission,
                Conversation.status,
                intake.phone,
                draft.phone,
                Client.phone,
            )
            .select_from(intake)
            .outerjoin(Client, Client.id == intake.client_id)
            .outerjoin(Conversation, Conversation.intake_id == intake.id)
            .outerjoin(draft, draft.intake_id == intake.id)
            .where(intake.id == intake_id)
        )
    ).one_or_none()
    if not row:
        return None
    hold, permission, status, *numbers = row
    if hold or permission == NO_DIRECT_CONTACT or status == "suppressed":
        return None
    # A file without a phone can still need staff review. Do not infer outreach consent.
    return sorted({phone for value in numbers if (phone := canonical_phone(value))})


async def _suppressed(db, intake_id, *, locked=None):
    numbers = await _contact_numbers(db, intake_id)
    if numbers is None or (locked is not None and numbers != locked):
        return True
    for phone in numbers:
        if await is_opted_out(db, phone):
            return True
    return False


def _online(user, now):
    # Only a hint for earlier fallback. Presence never acknowledges a lead.
    return bool(user.last_seen_at and now - state.utc(user.last_seen_at) < timedelta(minutes=5))


def _backup(people, duty, backup, excluded, now):
    candidates = [key for key in (*backup, *duty) if key not in excluded]
    return next(
        (key for key in candidates if _online(people[key], now)),
        candidates[0] if candidates else None,
    )


async def _put(db, lead, now, user, *, covered):
    user_id = user.id if user else None
    pending = bool(user and covered and get_settings().lead_response_push_enabled)
    # PostgreSQL UNIQUE permits repeated NULL recipients. A deterministic key
    # also deduplicates the no-recipient marker, even across concurrent polls.
    key = uuid5(lead.intake_id, f"response:{lead.generation}:{lead.phase}:{user_id}")
    alert = await db.scalar(
        insert(ResponseAlert)
        .values(
            id=key,
            intake_id=lead.intake_id,
            generation=lead.generation,
            phase=lead.phase,
            recipient_id=user_id,
            created_at=now,
            attempts=0,
            state="pending" if pending else "in_app" if user else "unavailable",
            next_at=now if pending else None,
        )
        .on_conflict_do_nothing()
        .returning(ResponseAlert)
    )
    if not alert or not user:
        return
    es = user.ui_locale == "es"
    notices = await notifications.notify_users(
        db,
        recipient_ids={user.id},
        event_type="lead_response",
        title="Centro de respuesta" if es else "Lead Response Center",
        body=_COPY[lead.phase][int(es)],
        category="system",
        priority="high",
        target_type=RESPONSE_TARGET,
        target_id=str(lead.intake_id),
        deep_link=f"/messages?view=response&intake_id={lead.intake_id}",
        meta={"phase": lead.phase},
        push=False,
        email=False,
    )
    if not notices:
        alert.state, alert.next_at = "unavailable", None
        return
    alert.notification_id = notices[0].id


async def enqueue(db, lead, now, *, covered: bool):
    """Called with the lead locked. No network transport in this transaction."""
    if not _enabled() or not _open(lead) or await _suppressed(db, lead.intake_id):
        return
    people, duty, backup = await _recipients(db, lead)
    team = tuple(dict.fromkeys((*duty, *backup)))
    if lead.phase == 0:
        targets = duty or backup[:1]
        if covered and targets and not any(_online(people[k], now) for k in targets):
            alternate = _backup(people, duty, backup, targets, now)
            if alternate:
                targets = (*targets, alternate)
    elif lead.phase == 60:
        targets = tuple(k for k in backup if k != lead.owner_id)
        if not targets:
            targets = tuple(k for k in duty if k != lead.owner_id)
    elif lead.phase == 90:
        targets = tuple(k for k in team if people[k].role == Role.SUPER_ADMIN) or team
    else:
        targets = tuple(people)
    if not targets:
        await _put(db, lead, now, None, covered=False)
    for key in targets:
        await _put(db, lead, now, people[key], covered=covered)
    await db.flush()


def _device_ids(user_id):
    """Each enabled device must have exactly one configured owner."""
    pairs = {}
    try:
        for value in get_settings().lead_response_push_device_ids.split(","):
            if not value.strip():
                continue
            owner, device = value.strip().split(":")
            pairs.setdefault(UUID(device), set()).add(UUID(owner))
    except ValueError:
        return ()
    return tuple(k for k, owners in pairs.items() if owners == {user_id})


async def _device(db, user_id):
    approved = _device_ids(user_id)
    if not approved:
        return None
    other = aliased(DeviceToken)
    # A registration is unique per user only. The same token on any other
    # account is ambiguous, including a prior login on a shared phone.
    others = exists(
        select(other.id).where(
            other.id != DeviceToken.id,
            (func.trim(other.token) == DeviceToken.token)
            | (
                (DeviceToken.platform == "ios")
                & (func.lower(func.trim(other.token)) == func.lower(DeviceToken.token))
            ),
        )
    )
    rows = await db.scalars(
        select(DeviceToken)
        .where(
            DeviceToken.user_id == user_id,
            DeviceToken.id.in_(approved),
            DeviceToken.platform.in_(("device", "android", "ios")),
            # A token rotation creates a new row, requiring a fresh binding.
            # Reject an in-place platform/identity change on a verified row.
            DeviceToken.updated_at == DeviceToken.created_at,
            ~others,
        )
        .order_by(DeviceToken.updated_at.desc(), DeviceToken.id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    for device in rows:
        # Never treat an Expo token or a legacy untyped APNs value as FCM.
        if device.platform == "ios":
            if re.fullmatch(r"[0-9a-fA-F]{64}", device.token):
                return device
        elif re.fullmatch(r"[\w-]{8,}:[\w-]{20,}", device.token, re.ASCII):
            return device
    return None


async def _reserve(db, now):
    alert = await db.scalar(
        select(ResponseAlert)
        .where(
            ResponseAlert.state.in_(("pending", "retry", "sending")), ResponseAlert.next_at <= now
        )
        .order_by(ResponseAlert.next_at, ResponseAlert.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not alert:
        return None
    abandoned = alert.state == "sending"
    alert.attempts += 1
    alert.state, alert.next_at = "sending", now + _LEASE
    return alert.intake_id, alert.id, alert.attempts, abandoned


def _ttl(lead, alert, now):
    end = state.utc(alert.created_at) + timedelta(seconds=_NEXT_PHASE[lead.phase] - lead.phase)
    if lead.due_at:
        end = min(end, state.utc(lead.due_at) + timedelta(seconds=_NEXT_PHASE[lead.phase] - 120))
    return int((end - now).total_seconds())


async def _deliver(db, ticket, now):
    from app.services.concierge.response import visible

    intake_id, alert_id, attempt, abandoned = ticket
    # Use STOP's lock order (recipient before lead). Wait for any concurrent
    # suppression to commit, even if its separate lead update failed.
    locked = await _contact_numbers(db, intake_id)
    for phone in locked or ():
        await state.lock_recipient(db, phone)
    lead = await db.scalar(
        visible()
        .where(ResponseLead.intake_id == intake_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    alert = await db.get(ResponseAlert, alert_id, with_for_update=True, populate_existing=True)
    if (
        not alert
        or alert.intake_id != intake_id
        or alert.state != "sending"
        or alert.attempts != attempt
    ):
        return
    alert.state, alert.next_at = "cancelled", None
    cfg = get_settings()
    if (
        not cfg.concierge_enabled
        or not cfg.lead_response_enabled
        or not cfg.lead_response_push_enabled
        or locked is None
        or not _open(lead)
        or lead.generation != alert.generation
        or lead.phase != alert.phase
        or not alert.notification_id
        or not alert.recipient_id
    ):
        return
    ttl = _ttl(lead, alert, now)
    if ttl <= 0 or not state.coverage(await agent_settings.load_firm_communication_rules(db), now):
        return
    notice = await db.get(Notification, alert.notification_id)
    if (
        not notice
        or notice.read_at
        or notice.pushed_at
        or notice.recipient_user_id != alert.recipient_id
        or notice.target_type != RESPONSE_TARGET
        or notice.target_id != str(intake_id)
    ):
        return
    people, duty, backup = await _recipients(db, lead)
    recipient = people.get(alert.recipient_id)
    device = await _device(db, recipient.id) if recipient and not abandoned else None
    if await _suppressed(db, intake_id, locked=locked):
        return
    if abandoned:
        # May have crossed the network boundary before the worker died.
        alert.state = "uncertain"
    elif not device:
        alert.state = "unavailable" if recipient else "cancelled"
    else:
        try:
            async with asyncio.timeout(6):
                alert.state = await push.send_lead_response_alert(
                    platform=device.platform,
                    token=device.token,
                    locale=recipient.ui_locale,
                    ttl=ttl,
                )
        except Exception:
            alert.state = "uncertain"
        if alert.state == "accepted":
            notice.pushed_at = now
            notice.channels = ["in_app", "push"]
            return
        if alert.state == "retry":
            delay = 5 * 2 ** (attempt - 1)
            if attempt < 3 and delay < ttl:
                alert.next_at = now + timedelta(seconds=delay)
            else:
                alert.state = "failed"
    # The lead lock serializes fallback selection. Skip every recipient who
    # already has a bell or reservation for this wave, regardless of outcome.
    excluded = set(
        await db.scalars(
            select(ResponseAlert.recipient_id).where(
                ResponseAlert.intake_id == intake_id,
                ResponseAlert.generation == lead.generation,
                ResponseAlert.phase == lead.phase,
            )
        )
    )
    excluded.add(lead.owner_id)
    fallback = _backup(people, duty, backup, excluded, now)
    if fallback:
        await _put(db, lead, now, people[fallback], covered=True)


async def run():
    """Durable per-recipient reservation, with bounded provider calls per tick."""
    if not _enabled():
        return
    for _ in range(12):
        async with SessionLocal.begin() as db:
            ticket = await _reserve(db, datetime.now(UTC))
        if not ticket:
            return
        try:
            async with SessionLocal.begin() as db:
                await _deliver(db, ticket, datetime.now(UTC))
        except Exception:
            # Keep the lease for reconciliation. Provider errors can contain
            # device tokens and database parameters can contain account IDs.
            log.error("Lead response alert interrupted. Check its reservation.")
