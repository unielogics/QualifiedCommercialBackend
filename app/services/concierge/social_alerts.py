"""Private, in-app review requests for social conversations without a QC file."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import ProductAccountType
from app.models.lead_alerts import LeadAlertPreference
from app.models.user import User
from app.services import lead_alerts, notifications
from app.services.concierge import alerts
from app.services.notification_groups import LEAD_ALERT_TARGET
from app.services.user_access import has_product_access

_COPY = {
    "messenger": (
        "Review a new Messenger request in Meta Business Suite.",
        "Revise una nueva solicitud de Messenger en Meta Business Suite.",
    ),
    "instagram": (
        "Review a new Instagram request in Meta Business Suite.",
        "Revise una nueva solicitud de Instagram en Meta Business Suite.",
    ),
    "whatsapp": (
        "Review a new request in WhatsApp Business.",
        "Revise una nueva solicitud en WhatsApp Business.",
    ),
}


async def notify(db: AsyncSession, channel: str, *, hold: bool = False) -> bool:
    """Join the intake transaction. The caller owns deduplication and commit."""
    if type(channel) is not str or channel not in _COPY:
        return False
    cfg = get_settings()
    address = cfg.primary_super_admin_email.strip().lower()
    duty = alerts._ids(cfg.lead_response_duty_ids)
    if not cfg.concierge_enabled or not cfg.lead_response_enabled or not address or not duty:
        return False

    # As for Claude bells, check for ambiguous identity before applying any
    # routing or permission filters. Never fall back to a second administrator.
    matches = (
        await db.scalars(
            select(User)
            .where(func.lower(func.trim(User.email)) == address)
            .limit(2)
            .with_for_update(of=User)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(matches) != 1:
        return False
    owner = matches[0]
    if (
        owner.id not in duty
        or not lead_alerts.eligible(owner)
        or not alerts.can_view(owner)
        or not has_product_access(owner, ProductAccountType.FUNDING)
    ):
        return False
    pref = await db.get(LeadAlertPreference, owner.id, with_for_update=True, populate_existing=True)
    if not pref or not pref.new_leads or pref.channel not in {"bell", "both"}:
        return False

    es = owner.ui_locale == "es"
    body = _COPY[channel][int(es)]
    if hold:
        name = {"messenger": "Messenger", "instagram": "Instagram", "whatsapp": "WhatsApp"}[channel]
        body = (
            f"Respuestas en {name} en pausa. Revise el acceso oficial. No reintente ni cambie de canal."
            if es
            else f"{name} replies on hold. Check official account access. Do not retry or switch channels."
        )
    rows = await notifications.notify_users(
        db,
        recipient_ids={owner.id},
        event_type="concierge_social_alert",
        category="messages",
        priority="high",
        title="Nueva solicitud para revisar" if es else "New request to review",
        body=body,
        target_type=LEAD_ALERT_TARGET,
        email=False,
        push=False,
    )
    return bool(rows and len(rows) == 1 and rows[0].recipient_user_id == owner.id)
