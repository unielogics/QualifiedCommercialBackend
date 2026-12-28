"""Origin-channel grouping; delivery channels do not classify an alert."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import and_, case, func, or_

from app.enums import Role
from app.models.notification import Notification
from app.models.user import User

NotificationGroup = Literal["sms", "email", "general"]
CONNECTION_ALERT_TARGET = "plaid_connection"
WORKING_CAPITAL_ALERT_TARGET = "working_capital_alert"
LEAD_ALERT_TARGET = "lead_activity"
RESPONSE_TARGET = "lead_response"


def recipient_scope(user: User):
    """Keep old privileged alerts private after a change of role or status."""
    from app.services.concierge.alerts import can_view

    own = Notification.recipient_user_id == user.id
    if not can_view(user):
        own &= Notification.target_type.is_distinct_from(RESPONSE_TARGET)
    clerk_id = getattr(user, "clerk_id", None)
    if (
        user.role == Role.SUPER_ADMIN
        and getattr(user, "account_status", None) == "active"
        and not getattr(user, "deleted_at", None)
        and clerk_id and not clerk_id.startswith("pending:")
    ):
        return own
    # Many older notifications have a NULL target_type.
    return (
        own
        & Notification.target_type.is_distinct_from(CONNECTION_ALERT_TARGET)
        & Notification.target_type.is_distinct_from(WORKING_CAPITAL_ALERT_TARGET)
        & Notification.target_type.is_distinct_from(LEAD_ALERT_TARGET)
    )


def group_for(event_type: str, category: str, meta: dict | None) -> NotificationGroup:
    channel = str((meta or {}).get("channel") or "").lower()
    event = event_type.lower()
    if event.startswith("sms_") or category == "messages" and channel == "sms":
        return "sms"
    if event.startswith("email_") or category == "messages" and channel == "email":
        return "email"
    return "general"


def group_expression():
    event = func.lower(Notification.event_type)
    channel = func.lower(Notification.meta["channel"].astext)
    return case((or_(event.like("sms\\_%", escape="\\"), and_(Notification.category == "messages", channel == "sms")), "sms"),
                (or_(event.like("email\\_%", escape="\\"), and_(Notification.category == "messages", channel == "email")), "email"), else_="general")
