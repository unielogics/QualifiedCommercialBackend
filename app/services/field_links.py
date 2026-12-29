"""A single applicant-requested application link per channel. No marketing grant."""

from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.dealer_os.models import DealerRepContact
from app.dealer_os.services import prospects
from app.models.dealer_prospect import DealerProspectActivity
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.message_send import MessageSend
from app.models.sms_message import SmsMessage
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.services.email.field_application import application_email
from app.services.messaging import outbox
from app.services.prospect_outreach import OutreachBlocked, is_suppressed, load_agent_branding
from app.services.sms import send_sms_checked
from app.services.sms.optout import is_opted_out

VERSION = "field-application-link-v1"
COPY = {
    "en": {
        "sms": "I agree to one text from Qualified Commercial with my application link. Optional. Message and data rates may apply. Reply STOP to opt out or HELP for help.",
        "email": "I agree to one email from Qualified Commercial with my application link. Optional. This does not subscribe me to marketing.",
    },
    "es": {
        "sms": "Acepto un mensaje de texto de Qualified Commercial con el enlace de mi solicitud. Es opcional. Pueden aplicarse tarifas de mensajes y datos. Responda STOP para cancelar o HELP para ayuda.",
        "email": "Acepto un correo de Qualified Commercial con el enlace de mi solicitud. Es opcional. Esto no me suscribe a publicidad.",
    },
}


class LinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Literal["sms", "email"]
    applicant_opt_in: Literal[True]
    disclosure_version: Literal["field-application-link-v1"]


def application_url(row, origin):
    path = (
        "/ultraflex"
        if row.program_key == ULTRAFLEX_PROGRAM_KEY
        else "/small-business-loans/ez-term-loan"
    )
    prefix = "/es" if row.locale == "es" else ""
    return f"{origin.rstrip('/')}{prefix}{path}?field={row.id}#apply"


async def same_opportunity(db, prospect, actor_id):
    """A second handoff may follow the original verified conversion for this rep only."""
    if (
        prospect.converted_application_id
        or prospect.owner_user_id != actor_id
        or prospect.archived_at
    ):
        return False
    if not prospect.converted_intake_id:
        return not prospect.converted_at
    h = FieldDeskHandoff
    return bool(
        await db.scalar(
            select(h.id).where(
                h.intake_id == prospect.converted_intake_id,
                h.prospect_id == prospect.id,
                h.actor_id == actor_id,
            )
        )
    )


async def load(db, user, handoff_id: UUID, *, lock=False):
    prospects.require_prospect_actor(user)
    h = FieldDeskHandoff
    stmt = select(h).where(h.id == handoff_id, h.actor_id == user.id)
    row = await db.scalar(stmt.with_for_update() if lock else stmt)
    if not row:
        raise HTTPException(404, "Application unavailable.")
    prospect = await prospects.load_visible_prospect(db, user, row.prospect_id, for_update=lock)
    contact = await db.get(DealerRepContact, prospect.primary_contact_id, with_for_update=lock)
    if (
        not contact
        or contact.archived_at
        or prospect.owner_user_id != user.id
        or prospect.archived_at
    ):
        raise HTTPException(404, "Contact unavailable.")
    if row.intake_id or not await same_opportunity(db, prospect, user.id):
        raise HTTPException(409, "Open the linked application to continue.")
    return row, prospect, contact


async def _receipt_status(db, row, prospect, contact, data, history):
    """A provider acceptance is not proof of delivery. Never match on phone alone."""
    original = data["result"]
    key = data.get("ledger_id")
    if key:
        try:
            key = UUID(key)
        except (TypeError, ValueError, AttributeError):
            return original
    if data["channel"] == "sms":
        if not key:
            return original
        from app.services.sms.field_android import EXPIRED, WAITING

        receipt = await db.scalar(select(SmsMessage).where(
            SmsMessage.id == key,
            SmsMessage.direction == "outbound",
            SmsMessage.context == "field_application_link",
            SmsMessage.phone_e164 == prospect.phone_normalized,
        ))
        if not receipt:
            return "needs_review" if original == "waiting" else original
        if receipt.provider == "android" and (receipt.provider_message_id or "").startswith("fd"):
            from datetime import UTC, datetime, timedelta

            created = receipt.created_at
            if receipt.status in {"sent", "queued"} and datetime.now(UTC) - (
                created if created.tzinfo else created.replace(tzinfo=UTC)
            ) >= timedelta(hours=24):
                return "needs_review"
            if receipt.status == "queued" and receipt.detail == WAITING:
                return "waiting"
            if receipt.status == "queued" and original == "waiting":
                return "accepted" if receipt.detail == "Accepted by the handset gateway." else "needs_review"
            if receipt.status == "blocked" and receipt.detail == EXPIRED:
                return "expired"
            if receipt.status == "sent":
                return "sent"
        if receipt.status in {"failed", "blocked", "undelivered", "rejected"}:
            return "failed"
        return "delivered" if receipt.status == "delivered" else original
    else:
        query = select(MessageSend.status).where(
            MessageSend.context == "field_application_link",
            MessageSend.channel == "email",
            MessageSend.direction == "outbound",
            MessageSend.prospect_id == prospect.id,
            MessageSend.contact_id == contact.id,
            MessageSend.owner_user_id == row.actor_id,
            MessageSend.to_email == prospect.email_normalized,
        )
        if key:
            query = query.where(MessageSend.id == key)
        elif sum(
            e.kind == "field_link_requested" and e.metadata_json.get("channel") == "email"
            for e in history
        ) != 1:
            # Before receipt IDs were recorded, only a single unambiguous request is safe.
            return original
    states = (await db.scalars(query.limit(2))).all()
    if len(states) != 1:
        return original
    state = states[0]
    if state in {"bounced", "complained", "blocked", "failed", "undelivered", "rejected"}:
        return "failed"
    if state == "delivered":
        return "delivered"
    return original


async def options(db, row, prospect, contact):
    history = (
        await db.scalars(
            select(DealerProspectActivity)
            .where(
                DealerProspectActivity.prospect_id == prospect.id,
                DealerProspectActivity.kind.in_(["field_link_requested", "field_link_result"]),
            )
            .order_by(DealerProspectActivity.created_at)
        )
    ).all()
    statuses = {}
    for event in history:
        data = event.metadata_json
        if data.get("handoff_id") == str(row.id):
            channel = data["channel"]
            if event.kind == "field_link_result":
                statuses[channel] = await _receipt_status(db, row, prospect, contact, data, history)
            else:
                statuses.setdefault(channel, "pending")
    snapshot = row.request_snapshot
    mobile = prospects.normalize_phone(contact.phone_e164 or "")
    email = (contact.email or "").strip().casefold()
    allow = not prospect.do_not_contact
    sms = (
        allow
        and mobile
        and mobile
        == prospect.phone_normalized
        == prospects.normalize_phone(snapshot.get("phone") or "")
        and not contact.sms_opted_out_at
        and not await is_opted_out(db, mobile)
    )
    mail = (
        allow
        and email
        and email == prospect.email_normalized == (snapshot.get("email") or "").casefold()
        and not await is_suppressed(db, email)
    )
    return {
        "version": VERSION,
        "channels": [
            {
                "channel": kind,
                "disclosure": COPY[row.locale][kind],
                "recipient": recipient,
                "status": statuses.get(kind, "available" if permitted else "blocked"),
            }
            for kind, permitted, recipient in (
                ("sms", sms, "••• " + mobile[-4:] if mobile else "Unavailable"),
                (
                    "email",
                    mail,
                    email[:1] + "•••@" + email.split("@")[-1] if "@" in email else "Unavailable",
                ),
            )
        ],
    }


def link_text(agent, url, es):
    phone = prospects.normalize_phone(agent.phone or "")
    contact_line = " | ".join(v for v in (phone, agent.display_email) if v)
    title = "Continúe su solicitud" if es else "Continue your application"
    message = f"Qualified Commercial - {agent.display_name}\n{contact_line}\n{title} {url}\n"
    return message + ("Responda STOP para cancelar." if es else "Reply STOP to opt out.")


async def deliver(db, user, handoff_id, request, origin):
    row, prospect, contact = await load(db, user, handoff_id, lock=True)
    channel = request.channel
    entry = next(
        item
        for item in (await options(db, row, prospect, contact))["channels"]
        if item["channel"] == channel
    )
    if entry["status"] == "blocked":
        raise HTTPException(409, "Contact details or permissions changed. Check with the desk.")
    if entry["status"] != "available":
        return {"status": entry["status"]}
    if origin.rstrip("/") not in {
        "https://qualifiedcommercial.com",
        "https://www.qualifiedcommercial.com",
    }:
        raise HTTPException(503, "Application delivery is unavailable.")
    url = application_url(row, origin)
    if channel == "sms":
        try:
            agent = await load_agent_branding(db, user)
        except OutreachBlocked as exc:
            raise HTTPException(409, exc.detail) from exc
    evidence = {"handoff_id": str(row.id), "channel": channel, "contact_id": str(contact.id)}
    # The immutable request snapshot fixes the recipient. Never accept an address or URL from the UI.
    await prospects.add_activity(
        db,
        prospect,
        user,
        "field_link_requested",
        metadata={
            **evidence,
            "applicant_opt_in": True,
            "method": "in_person",
            "version": VERSION,
            "disclosure": entry["disclosure"],
            "locale": row.locale,
            "scope": "one_application_link",
        },
    )
    es = row.locale == "es"
    await db.commit()
    # A lost provider response leaves a durable pending claim for staff review, never an automatic resend.
    try:
        if channel == "sms":
            result = await send_sms_checked(
                db,
                to_phone=prospect.phone_normalized,
                context="field_application_link",
                body=link_text(agent, url, es),
                ledger_body="Qualified Commercial · Requested application [link removed]",
            )
        else:
            subject, text, html = application_email(
                url, es=es, ultraflex=row.program_key == ULTRAFLEX_PROGRAM_KEY
            )
            result = await outbox.deliver_email(
                db,
                outbox.Draft(
                    to=prospect.email_normalized,
                    subject=subject,
                    body_text=text,
                    body_html=html,
                    artifact_locale=row.locale,
                    secrets=(str(row.id),),
                ),
                subject=outbox.Subject(
                    owner_user_id=user.id, prospect_id=prospect.id, contact_id=contact.id
                ),
                context="field_application_link",
                template_key="field_application_link",
                durable_handoff=True,
            )
        receipt_id = (
            getattr(result, "ledger_id", None)
            if channel == "sms"
            else getattr(getattr(result, "row", None), "id", None)
        )
        if receipt_id:
            evidence["ledger_id"] = str(receipt_id)
        status = "accepted" if result.ok else "needs_review"
        if channel == "sms" and getattr(result, "detail", "") == "waiting_for_field_gateway":
            status = "waiting"
        await prospects.add_activity(
            db, prospect, user, "field_link_result", metadata={**evidence, "result": status}
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(
            503, "Delivery unconfirmed. Check the message log before following up."
        ) from None
    return {"status": status}
