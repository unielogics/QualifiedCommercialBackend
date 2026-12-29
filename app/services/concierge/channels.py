"""Transport capabilities. No Android automation or unofficial WhatsApp integration."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from app.config import get_settings
from app.dealer_os.services import sms_provider
from app.services.contact_safety import is_retired_phone
from app.services.sms import send_sms_checked

BUSINESS_LINE = "+18623841951"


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

    async def send(self, db, *, channel, draft, intake, text, key):
        if channel != "sms" or not self.sms_ready():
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
