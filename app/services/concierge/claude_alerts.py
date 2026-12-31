"""Owner-only Claude notices. The cycle ledger owns deduplication and commit."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import ProductAccountType, Role
from app.models.lead_alerts import LeadAlertPreference
from app.models.user import User
from app.services import notifications
from app.services.concierge import alerts
from app.services.notification_groups import LEAD_ALERT_TARGET
from app.services.user_access import has_product_access

THRESHOLDS = ("90", "80", "75", "50")
_FAILURES = {
    "budget": (
        "The Claude budget is too low for the next request or the cycle has ended. Review the limit and cycle dates.",
        "El presupuesto de Claude no cubre la próxima solicitud o el ciclo terminó. Revise el límite y las fechas del ciclo.",
    ),
    "provider": (
        "Claude could not complete a request. Check provider availability and review the response queue.",
        "Claude no pudo completar una solicitud. Verifique la disponibilidad del proveedor y revise la cola de solicitudes.",
    ),
    "setup": (
        "Check the Claude account configuration and credentials. Review pending requests in the response queue.",
        "Revise la configuración y las credenciales de Claude. Consulte las solicitudes pendientes en la cola.",
    ),
    "exhausted": (
        "The provider reported insufficient Claude credits. Check the account balance and review pending requests.",
        "El proveedor indica que no hay suficientes créditos de Claude. Revise el saldo y las solicitudes pendientes.",
    ),
}


async def notify(db: AsyncSession, reason: str) -> bool:
    """Create one private bell for the verified primary on duty, with no fallback."""
    if not isinstance(reason, str) or (
        reason not in THRESHOLDS and reason not in _FAILURES and reason != "prepaid"
    ):
        return False
    cfg = get_settings()
    address = cfg.primary_super_admin_email.strip().lower()
    duty = alerts._ids(cfg.lead_response_duty_ids)
    if not cfg.concierge_enabled or not cfg.lead_response_enabled or not address or not duty:
        return False

    # Resolve the configured owner first. A second case-insensitive match
    # must not disappear behind a preference, roster or role filter.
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
        or owner.role != Role.SUPER_ADMIN
        or not alerts.can_view(owner)
        or not has_product_access(owner, ProductAccountType.FUNDING)
    ):
        return False
    pref = await db.get(LeadAlertPreference, owner.id, with_for_update=True, populate_existing=True)
    if not pref or not pref.new_leads or pref.channel not in {"bell", "both"}:
        return False

    es = owner.ui_locale == "es"
    if reason == "80":
        title = "Créditos de Claude Max bajos" if es else "Claude Max credits running low"
        body = (
            "QC estima que queda un 20% o menos del presupuesto de este ciclo. "
            "Consulta el saldo compartido en la consola de Claude. No se harán recargas desde QC."
            if es
            else "QC estimates 20% or less of this cycle’s budget remains. "
            "Check the shared balance in Claude Console. QC won’t purchase credits."
        )
    elif reason == "prepaid":
        title = (
            "Créditos prepagados de Claude bajos" if es else "Claude prepaid credits running low"
        )
        body = (
            "QC estima que queda un 20% o menos del saldo prepagado inicial. "
            "Consulta el saldo compartido en la consola de Claude. QC no hará recargas."
            if es
            else "QC estimates 20% or less of the original prepaid balance remains. "
            "Check the shared balance in Claude Console. QC won’t purchase credits."
        )
    elif reason in THRESHOLDS:
        title = "Presupuesto de Claude" if es else "Claude budget"
        body = (
            f"El gasto estimado de Claude alcanzó el {reason}% del presupuesto de este ciclo, incluido el gasto inicial."
            if es
            else f"Estimated Claude spending reached {reason}% of this cycle’s budget, including the starting spend."
        )
    else:
        title = "Revise el servicio de Claude" if es else "Claude needs attention"
        body = _FAILURES[reason][int(es)]

    # The existing privileged bell scope hides historical notices on demotion.
    # No file target, provider error, account details or separate delivery job.
    rows = await notifications.notify_users(
        db,
        recipient_ids={owner.id},
        event_type="concierge_claude_alert",
        category="system",
        priority="medium" if reason in {"50", "75"} else "high",
        title=title,
        body=body,
        target_type=LEAD_ALERT_TARGET,
        deep_link="/messages?view=response",
        email=False,
        push=False,
    )
    return bool(rows and len(rows) == 1 and rows[0].recipient_user_id == owner.id)
