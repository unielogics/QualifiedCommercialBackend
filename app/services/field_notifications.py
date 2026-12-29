"""Personal Field Desk bell. An addressed alert is not proof of current file access."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import String, and_, cast, false, func, or_, select

from app.dealer_os.models import (
    DealerBusiness,
    DealerRepAppointment,
    DealerRepContact,
    DealerRepInboxMessage,
    DealerRepInboxThread,
)
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.dealer_prospect import DealerProspect
from app.models.email_message import EmailMessage
from app.models.event import CalendarEvent
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.file_event import FileEvent
from app.models.file_team_member import FileTeamMember
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.services.notification_groups import recipient_scope
from app.services.notification_navigation import notification_read
from app.services.user_access import enterable_console_keys, granted_console_keys

NotificationScope = Literal["field_desk"]


def personal_bell(user: User, scope: NotificationScope | None) -> bool:
    # Older rep-only clients must not bypass the personal feed by omitting scope.
    return scope == "field_desk" or (
        user.role == Role.FIELD_REP and "funding" not in granted_console_keys(user)
    )


def _key(column):
    # UUIDs are hyphenated in PostgreSQL and compact in SQLite. Never cast an
    # untrusted legacy notification target (which can be a thread name) to UUID.
    return func.replace(cast(column, String), "-", "")


def _personal_dealers(user: User):
    related = DealerBusiness.owner_user_id == user.id
    if user.role in (Role.SUPER_ADMIN, Role.LOAN_EXEC):
        # An explicit seat is relevant for desk staff with existing file
        # access. A seat alone never grants a rep access to someone else's file.
        assigned = (
            select(ApplicationProfile.dealer_id)
            .join(FileTeamMember, FileTeamMember.profile_id == ApplicationProfile.id)
            .where(FileTeamMember.user_id == user.id, FileTeamMember.derived_from.is_(None))
        )
        related = or_(related, DealerBusiness.id.in_(assigned))
    return select(DealerBusiness.id).where(
        related,
        DealerBusiness.archived_at.is_(None),
        DealerBusiness.is_training.is_(False),
    )


def _inbox(user_id, dealers):
    thread = DealerRepInboxThread
    message = DealerRepInboxMessage
    target = Notification.target_id
    message_id = _key(Notification.meta["message_id"].astext)
    personal = select(thread.id).where(
        thread.owner_user_id == user_id,
        or_(thread.dealer_id.is_(None), thread.dealer_id.in_(dealers)),
    )
    # Some inbound SMS notifications were keyed by phone. Only the exact
    # inbound message in this person's inbox establishes ownership.
    inbound_sms = select(_key(message.id)).where(
        message.thread_id.in_(personal),
        message.direction == "inbound",
        message.channel == "sms",
        message.owner_user_id == user_id,
    )
    mailbox = select(EmailMessage.id).where(
        EmailMessage.owner_user_id == user_id,
        EmailMessage.direction == "inbound",
        _key(EmailMessage.id) == message_id,
        or_(
            target == "email:" + EmailMessage.gmail_thread_id,
            and_(
                EmailMessage.gmail_thread_id.is_(None),
                _key(target) == "email:" + _key(EmailMessage.id),
            ),
        ),
    )
    return and_(
        Notification.target_type == "communication_thread",
        Notification.event_type.in_(("sms_received", "email_received")),
        or_(
            _key(target).in_(personal.with_only_columns("rep:" + _key(thread.id))),
            and_(
                target.startswith("sms:phone:"),
                Notification.event_type == "sms_received",
                message_id.in_(inbound_sms),
            ),
            and_(Notification.event_type == "email_received", mailbox.exists()),
        ),
    )


def bell_filter(user: User, scope: NotificationScope | None):
    """Used before pagination, counts, sync and both mark-read operations."""
    addressed = recipient_scope(user)
    if not personal_bell(user, scope):
        return addressed
    if "field_desk" not in enterable_console_keys(user):
        return false()

    from app.dealer_os.services import prospects
    from app.services import file_events

    target = _key(Notification.target_id)
    kind = Notification.target_type
    dealers = _personal_dealers(user)
    # Team members can browse the entire desk. Their bell, like the rep's,
    # follows only their own book and explicit contact assignments.
    contacts = (
        select(DealerProspect.id)
        .join(DealerRepContact, DealerRepContact.id == DealerProspect.primary_contact_id)
        .where(
            prospects.personal_prospect_filter(user),
            DealerProspect.archived_at.is_(None),
            DealerRepContact.archived_at.is_(None),
        )
    )
    appt = DealerRepAppointment
    appointments = select(_key(appt.id)).where(
        or_(
            and_(appt.prospect_id.is_(None), appt.booked_by_user_id == user.id),
            appt.prospect_id.in_(contacts),
        ),
        or_(appt.dealer_id.is_(None), appt.dealer_id.in_(dealers)),
    )
    calendar = select(_key(CalendarEvent.id)).where(CalendarEvent.owner_user_id == user.id)
    events = (
        select(FileEvent.id)
        .join(ApplicationProfile, ApplicationProfile.id == FileEvent.profile_id)
        .where(
            ApplicationProfile.dealer_id.in_(dealers),
            _key(FileEvent.profile_id) == target,
            _key(FileEvent.id) == _key(Notification.meta["event_id"].astext),
            FileEvent.visibility.in_(file_events.visible_at(file_events.tier_for_role(user.role))),
        )
    )
    allowed = [
        and_(kind.in_(("account", "user")), Notification.target_id == str(user.id)),
        and_(kind == "calendar_event", target.in_(calendar)),
        and_(kind == "dealer_rep_appointment", target.in_(appointments)),
        and_(kind == "dealer", target.in_(dealers.with_only_columns(_key(DealerBusiness.id)))),
        and_(kind == "file_event", events.exists()),
        _inbox(user.id, dealers),
    ]
    if prospects.pipeline_effective_enabled(user):
        visits = (
            select(_key(FieldDeskHandoff.id))
            .join(
                PublicUnderwritingIntake, PublicUnderwritingIntake.id == FieldDeskHandoff.intake_id
            )
            .where(
                FieldDeskHandoff.prospect_id.in_(contacts),
                PublicUnderwritingIntake.archived_at.is_(None),
                PublicUnderwritingIntake.delete_requested_at.is_(None),
            )
        )
        allowed.extend(
            [
                and_(kind == "field_handoff", target.in_(visits)),
                and_(
                    kind == "dealer_prospect",
                    Notification.event_type.in_(
                        ("dealer_prospect_email_reply", "marketing_prospect_appointment_booked")
                    ),
                    target.in_(contacts.with_only_columns(_key(DealerProspect.id))),
                ),
            ]
        )
    return and_(addressed, or_(*allowed))


def _field_link(row: Notification, profiles: dict):
    kind, target = row.target_type, row.target_id
    if kind == "communication_thread":
        # Legacy phone-based alerts use the personal inbox, never an
        # unverified number or the Funding admin route saved in deep_link.
        if target.startswith("sms:phone:"):
            return "/inbox"
        return "/inbox?thread=" + quote(target, safe="")
    if kind == "dealer_rep_appointment" and row.event_type == "appointment_cancelled":
        return "/calendar?include_cancelled=1"
    if kind == "file_event":
        dealer_id = profiles.get(UUID(target))
        return f"/applications/{dealer_id}" if dealer_id else None
    return {
        "account": "/account",
        "user": "/account",
        "dealer": f"/applications/{target}",
        "calendar_event": "/calendar",
        "dealer_rep_appointment": f"/calendar?appointment={target}",
        "field_handoff": f"/applications/field/{target}",
        "dealer_prospect": f"/marketing/prospects/{target}",
    }.get(kind)


async def bell_items(db, rows, user: User, scope: NotificationScope | None):
    if not personal_bell(user, scope):
        return [notification_read(row, user=user) for row in rows]

    # A file_event targets a profile, but the Field Desk URL uses a dealer.
    ids = [UUID(row.target_id) for row in rows if row.target_type == "file_event"]
    profiles = {}
    if ids:
        profiles = dict(
            (
                await db.execute(
                    select(ApplicationProfile.id, ApplicationProfile.dealer_id).where(
                        ApplicationProfile.id.in_(ids),
                        ApplicationProfile.dealer_id.in_(_personal_dealers(user)),
                    )
                )
            ).all()
        )
    items = []
    for row in rows:
        item = notification_read(row, user=user)
        item.deep_link = _field_link(row, profiles)
        # Delivery diagnostics, provider IDs and raw admin links are not
        # needed by this menu. Only the channel contributes to grouping.
        item.meta = {key: item.meta[key] for key in ("channel",) if key in item.meta}
        items.append(item)
    return items
