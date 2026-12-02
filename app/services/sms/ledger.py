"""Writing the SMS ledger.

`record` never raises to its caller: a ledger write must not break a send that
already happened, and a send must not be reported failed because bookkeeping
hiccuped. Failures log loudly instead — a quiet ledger is a lying ledger.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sms_message import SmsMessage

log = logging.getLogger(__name__)

__all__ = ["record", "mark_delivery", "client_for_phone"]


async def record(
    db: AsyncSession,
    *,
    direction: str,
    phone_e164: str,
    status: str,
    body: str | None = None,
    provider: str = "",
    provider_message_id: str = "",
    detail: str = "",
    context: str = "",
    client_id=None,
    profile_id=None,
    intake_id=None,
    portal_message_id=None,
    dispatch_id=None,
    occurred_at: datetime | None = None,
) -> SmsMessage | None:
    """`occurred_at` is when the message actually happened on the wire.

    Defaults to now. The inbox poller can surface a reply minutes after it
    reached the handset, and dating the row by ingest time would misorder the
    conversation for whoever reads it later.
    """
    try:
        row = SmsMessage(
            direction=direction,
            phone_e164=phone_e164,
            body=body,
            provider=provider,
            provider_message_id=provider_message_id[:64],
            status=status,
            detail=detail[:300],
            context=context[:32],
            client_id=client_id,
            profile_id=profile_id,
            intake_id=intake_id,
            portal_message_id=portal_message_id,
            dispatch_id=dispatch_id,
        )
        if occurred_at is not None:
            row.created_at = occurred_at
        db.add(row)
        await db.flush()
        return row
    except Exception:  # noqa: BLE001
        log.exception(
            "sms ledger write failed dir=%s phone=%s status=%s — send outcome unaffected",
            direction, phone_e164, status,
        )
        return None


async def mark_delivery(
    db: AsyncSession, *, provider_message_id: str, status: str, detail: str = ""
) -> bool:
    """Advance an outbound row on a carrier state event (sent/delivered).

    Matched on the provider's id because that is the only name both sides
    share. Delivery events can arrive out of order; "delivered" never regresses
    to "sent".
    """
    if not provider_message_id:
        return False
    row = (
        await db.execute(
            select(SmsMessage).where(
                SmsMessage.provider_message_id == provider_message_id,
                SmsMessage.direction == "outbound",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        log.info("sms ledger: delivery event for unknown id %s", provider_message_id)
        return False
    if status == "delivered":
        row.status = "delivered"
        row.delivered_at = datetime.now(UTC)
    elif status == "failed":
        # A carrier rejection is the one state that must overwrite "delivered":
        # it can only arrive after the fact, and it is the truer answer.
        row.status = "failed"
        if detail:
            row.detail = detail[:300]
    elif status == "sent" and row.status not in ("delivered", "failed"):
        row.status = "sent"
    await db.flush()
    return True


async def client_candidates_for_phone(db: AsyncSession, phone_e164: str):
    """At most two exact identities: two means the sender is ambiguous."""
    from app.models.client import Client
    from app.services.communication_scope import canonical_phone, phone_identity_sql

    phone = canonical_phone(phone_e164)
    if not phone:
        return []
    try:
        return list((await db.execute(select(Client).where(phone_identity_sql(Client.phone) == phone).limit(2))).scalars().all())
    except Exception:  # noqa: BLE001
        log.exception("sms ledger: client lookup failed for %s", phone_e164)
        return []


async def client_for_phone(db: AsyncSession, phone_e164: str):
    """Bind a text only when exactly one client has this canonical number."""
    candidates = await client_candidates_for_phone(db, phone_e164)
    return candidates[0] if len(candidates) == 1 else None
