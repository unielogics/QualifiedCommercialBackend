"""Transport capabilities. No Android automation or unofficial WhatsApp integration."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from app.config import get_settings
from app.dealer_os.services import sms_provider
from app.models.concierge import Conversation, Event
from app.services.contact_safety import is_retired_phone
from app.services.sms import send_sms_checked

BUSINESS_LINE = "+18623841951"


async def reply_granted(db, row, event, channel, now):
    """An older preference, final notice or later re-grant never authorizes a reply."""
    from app.services.concierge import automatic_consent, followup, state

    if (
        channel not in ("sms", "whatsapp")
        or row.intake_id != event.intake_id
        or event.kind != "inbound"
        or event.channel != channel
        or row.intent not in ("status", "next", "resume")
        or not (row.sms if channel == "sms" else row.whatsapp)
        or (event.sms, event.whatsapp, event.locale) != (row.sms, row.whatsapp, row.locale)
        or not timedelta(0) <= now - state.utc(event.at) < state.SLA
    ):
        return False
    linked = await state.file_for(db, row.intake_id)
    if not linked:
        return False
    _, draft, intake = linked
    if channel not in followup.available(draft):
        return False
    grants = await automatic_consent.effective_grants(db, row, draft, intake, now)
    grant = grants.get(channel)
    return bool(grant and grant.locale == row.locale and state.utc(grant.at) < state.utc(event.at))


@dataclass(frozen=True)
class Outcome:
    status: Literal["accepted", "refused", "unknown", "blocked"]
    provider: str = ""
    reference: str = ""


class Channels:
    def sms_ready(self):
        cfg = get_settings()
        return bool(
            cfg.concierge_enabled
            and cfg.concierge_automation
            and cfg.concierge_sms_1951_approved
            and cfg.sms_provider == "twilio"
            and cfg.twilio_from_number == BUSINESS_LINE
            and not is_retired_phone(cfg.twilio_from_number)
            and not cfg.twilio_messaging_service_sid
            and cfg.twilio_validate_signatures
            and cfg.public_api_url
            and cfg.sms_production
            and sms_provider.sms_available(cfg)
        )

    def availability(self):
        # A click-to-call URL cannot attest which SIM staff will dial from.
        return {
            "sms": "ready" if self.sms_ready() else "blocked",
            "whatsapp": "blocked",
            "call": "blocked",
        }

    def whatsapp_ready(self, *, now, last_customer_whatsapp=None):
        # There is no approved Cloud API/coexistence binding or template in QC.
        # An SMS or portal reply never opens the WhatsApp service window.
        if not last_customer_whatsapp or now - last_customer_whatsapp >= timedelta(hours=24):
            return False
        return False

    def choose(self, row, now):
        if row.whatsapp and self.whatsapp_ready(now=now):
            return "whatsapp"
        if row.sms and self.sms_ready():
            return "sms"
        return None

    async def route(self, db, row, event, now):
        # A transport being available alone is never permission to contact a lead.
        # An inbound adapter must bind the actual source channel before enqueue.
        channel = self.choose(row, now)
        if channel and await reply_granted(db, row, event, channel, now):
            return channel
        return None

    async def send(self, db, *, channel, draft, intake, text, key):
        if channel != "sms" or not self.sms_ready() or not db or not draft or not intake:
            return Outcome("blocked")
        if draft.intake_id != intake.id or draft.submitted_at or intake.client_contact_suppressed:
            return Outcome("blocked")
        row = await db.get(Conversation, intake.id, with_for_update=True, populate_existing=True)
        event = await db.get(Event, key, with_for_update=True, populate_existing=True)
        if (
            not row
            or not event
            or event.state != "reserved"
            or not await reply_granted(db, row, event, channel, datetime.now(UTC))
        ):
            return Outcome("blocked")
        result = await send_sms_checked(
            db,
            to_phone=draft.phone,
            body=text,
            context="concierge",
            intake_id=intake.id,
            profile_id=draft.profile_id,
            client_id=intake.client_id,
        )
        if result.ok and result.provider == "twilio" and result.message_id:
            return Outcome("accepted", "twilio", result.message_id)
        # This adapter cannot prove that a timeout was rejected before acceptance.
        return Outcome("unknown")
