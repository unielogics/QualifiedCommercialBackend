"""Fictional WhatsApp senders and the real protected UltraFlex application, SQLite only."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import event, select

from app.config import get_settings
from app.dealer_os.models import DealerRepContact
from app.models.bucket import BucketUploadLink
from app.models.client import Client
from app.models.concierge import Conversation, Event, ResponseLead, SocialPrincipal
from app.services.concierge import automatic_consent, followup, state
from app.services.concierge.channels import BUSINESS_LINE
from app.services.concierge.social_inbound import Route
from app.services.concierge.whatsapp_context import WhatsAppContext, resolve_context
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.sms.optout import record_opt_out
from app.services.ultraflex_progress import PROGRESS_KEY
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_api import database as database
from app.tests.test_concierge_api import room as room
from app.tests.test_lead_response import duty as duty
from app.tests.test_ultraflex_sessions import staged_app as staged_app

PHONE = "+12025550104"
OTHER = "+12025550199"
SEC = timedelta(seconds=1)


async def _enable(x, monkeypatch, locale="es"):
    # Use the real disclosure and availability check with all sends disabled.
    monkeypatch.setattr(x.cfg, "concierge_automation", False)
    monkeypatch.setattr(x.cfg, "concierge_reminders_approved", False)
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_inbound_consent", True)
    payload = {**choices(x.verified, whatsapp=True), "locale": locale}
    assert (await x.client.post(HELP + "/preferences", json=payload)).status_code == 200
    assert (await resolve_context(x.db, PHONE, now=datetime.now(UTC) + SEC)) == WhatsAppContext(
        match="unverified", whatsapp=True
    )
    control = (await x.client.get(HELP)).json()
    assert control["automation"] == {"channels": [], "available": ["whatsapp"]}
    grant = {
        "scope": control["scope"], "version": control["version"],
        "channels": ["whatsapp"], "locale": locale,
        "disclosure_version": automatic_consent.DISCLOSURE,
    }
    result = await x.client.post(HELP + "/automation", json=grant)
    assert result.status_code == 200
    x.row = await x.db.scalar(select(Conversation))
    x.draft = await x.db.scalar(select(state.Draft))
    x.now = datetime.now(UTC) + SEC
    return x


@pytest.fixture
async def linked(duty, monkeypatch):
    return await _enable(duty, monkeypatch)


async def test_inbound_consent_switch_never_enables_reminders_or_other_channels(duty, monkeypatch):
    x = duty
    assert type(x.cfg).model_fields["concierge_whatsapp_inbound_consent"].default is False
    monkeypatch.setattr(x.cfg, "concierge_automation", False)
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_inbound_consent", False)
    current = (await x.client.get(HELP)).json()
    assert "automation" not in current
    choice = {
        "scope": current["scope"], "version": current["version"],
        "channels": ["whatsapp"], "locale": "es",
        "disclosure_version": automatic_consent.DISCLOSURE,
    }
    path = HELP + "/automation"
    assert (await x.client.post(path, json=choice)).status_code == 409
    await _enable(x, monkeypatch)
    assert not followup.assistance_enabled() and not followup.enabled()
    assert followup.available(x.draft) == {"whatsapp"}
    for key in ("concierge_enabled", "lead_response_enabled"):
        with monkeypatch.context() as scoped:
            scoped.setattr(x.cfg, key, False)
            assert not followup.available(x.draft)
    for field, invalid in (
        ("pin_configured_at", None), ("sms_verified_at", None),
        ("sms_verified_at", x.now + timedelta(days=1)), ("submitted_at", x.now),
        ("expires_at", x.now - timedelta(days=1)),
    ):
        original = getattr(x.draft, field)
        setattr(x.draft, field, invalid)
        assert not followup.available(x.draft)
        setattr(x.draft, field, original)
    await x.db.flush()
    assert "whatsapp" not in followup.PRIORITY
    assert await followup.inactive(x.db, x.row, x.draft, x.intake, x.now + state.INACTIVITY)
    await x.db.commit()
    assert not await x.db.scalar(select(Event.id).where(Event.kind == followup.KIND))
    current = (await x.client.get(HELP)).json()
    choice["version"] = current["version"]
    for other in ("sms", "email"):
        assert (await x.client.post(path, json={**choice, "channels": [other]})).status_code == 409
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_inbound_consent", False)
    assert not followup.available(x.draft)
    # Revocation remains available if the offer is withdrawn.
    revoked = await x.client.post(path, json={**choice, "channels": []})
    assert revoked.status_code == 200 and not revoked.json()["automation"]["channels"]


@pytest.mark.parametrize("locale", ["es", "en"])
async def test_real_portal_to_read_only_projection(duty, monkeypatch, locale):
    assert await resolve_context(duty.db, PHONE, now=datetime.now(UTC)) == WhatsAppContext(
        match="unverified"
    )
    x = await _enable(duty, monkeypatch, locale)
    operations = set()

    @event.listens_for(x.db.bind.sync_engine, "before_cursor_execute")
    def capture(_, __, statement, *args):
        operations.add(statement.split()[0])

    result = await resolve_context(x.db, PHONE, now=x.now, occurred=x.now - SEC / 2)
    assert result.match == "verified" and not result.blocked
    assert result.verified and result.whatsapp and result.automation and not result.reminder
    assert result.stage == result.next_step == "banking" and result.locale == locale
    assert result.first_name is None and result.binding and result.binding not in repr(result)
    assert PHONE[2:] not in repr(result) and "87000" not in repr(result)
    assert not x.db.dirty and operations == {"SELECT"}
    assert await resolve_context(x.db, PHONE, now=x.now) == result


async def test_new_is_public_only_and_stop_even_without_a_file(duty):
    db = duty.db
    now = datetime.now(UTC)
    assert await resolve_context(db, OTHER, now=now) == WhatsAppContext(match="new", blocked=False)
    await record_opt_out(db, phone_e164=OTHER, source="whatsapp_reply")
    await db.commit()
    assert await resolve_context(db, OTHER, now=now) == WhatsAppContext()


async def test_reject_noncanonical_input_and_expired_event_without_queries():
    fake = SimpleNamespace(execute=AsyncMock())
    now = datetime.now(UTC)
    for value in (BUSINESS_LINE, PHONE[2:], " " + PHONE, PHONE + "\n", "+442025550104", None):
        assert await resolve_context(fake, value, now=now) == WhatsAppContext()
    for stamp in (now.replace(tzinfo=None), now + SEC, now - state.SLA):
        assert await resolve_context(fake, PHONE, now=now, occurred=stamp) == WhatsAppContext()
    fake.execute.assert_not_awaited()


async def test_changed_file_stale_session_inactivity_and_secure_return(linked):
    x = linked
    old = await resolve_context(x.db, PHONE, now=x.now)
    assert old.verified
    x.draft.revision += 1
    x.draft.business = {}
    await x.db.commit()
    current = await resolve_context(x.db, PHONE, now=x.now)
    assert current.binding != old.binding and current.next_step == "business"
    assert not current.inactive
    saved = datetime.fromisoformat(x.intake.intake_state[PROGRESS_KEY]["last_saved_at"])
    due = saved + state.INACTIVITY
    assert not (await resolve_context(x.db, PHONE, now=due - SEC)).inactive
    held = await resolve_context(x.db, PHONE, now=due)
    assert held == WhatsAppContext(match="unverified", whatsapp=True, inactive=True)
    # A fresh protected session always accompanies a new progress receipt.
    x.draft.session_expires_at = due + timedelta(hours=10)
    x.intake.intake_state = {
        **x.intake.intake_state, PROGRESS_KEY: {"last_saved_at": due.isoformat()}
    }
    await x.db.commit()
    resumed = await resolve_context(x.db, PHONE, now=due + SEC)
    assert resumed.verified and not resumed.inactive and not resumed.reminder
    assert resumed.binding != current.binding


async def test_personalize_only_confirmed_owner_and_never_from_injected_text(linked):
    x = linked
    x.draft.applicant_role = "owner"
    for first in ("María", "John@fake", "STOP\nJane", "Jane*_", "UltraFlex", "A" * 32):
        x.draft.full_name = x.intake.full_name = f"{first} Torres"
        x.draft.verification = {
            **x.draft.verification, "applicant": {"first_name": first, "last_name": "Torres"}
        }
        await x.db.commit()
        result = await resolve_context(x.db, PHONE, now=x.now)
        assert result.verified
        assert result.first_name == ("María" if first == "María" else None)
        assert first not in repr(result) and "Torres" not in repr(result)
    x.draft.applicant_role = "representative"
    await x.db.commit()
    assert await resolve_context(x.db, PHONE, now=x.now) == WhatsAppContext()


async def test_changed_consent_cannot_revive_a_queued_turn(linked):
    x = linked
    args = x.db, x.row, x.draft, x.intake
    turn = x.now
    assert (await resolve_context(x.db, PHONE, now=turn)).verified
    assert await automatic_consent.save(*args, {"sms"}, "es", turn + SEC)
    await x.db.commit()
    assert not (await resolve_context(x.db, PHONE, now=turn + 2 * SEC)).automation
    assert await automatic_consent.save(*args, {"whatsapp"}, "es", turn + 3 * SEC)
    await x.db.commit()
    check = turn + 4 * SEC
    assert (await resolve_context(x.db, PHONE, now=check, occurred=turn)).blocked
    assert (await resolve_context(x.db, PHONE, now=check)).verified
    pref = await x.db.scalar(select(Event).where(Event.kind == "preferences"))
    pref.disclosure = "obsolete"
    await x.db.commit()
    assert (await resolve_context(x.db, PHONE, now=check)).blocked


async def test_stop_takeover_and_pending_commit_do_not_disclose_a_file(linked):
    x = linked
    lead = await x.db.get(ResponseLead, x.intake.id)
    for obj, key, value in (
        (lead, "owner_id", x.actor.id), (lead, "attempted_at", x.now),
        (x.row, "handoff", True), (x.row, "callback_requested", True),
    ):
        previous = getattr(obj, key)
        setattr(obj, key, value)
        # A read must never autoflush or overwrite the in-flight change.
        assert (await resolve_context(x.db, PHONE, now=x.now)).blocked
        assert getattr(obj, key) == value and obj in x.db.dirty
        await x.db.commit()
        assert await resolve_context(x.db, PHONE, now=x.now) == WhatsAppContext(human_hold=True)
        setattr(obj, key, previous)
        await x.db.commit()
    assert (await resolve_context(x.db, PHONE, now=x.now)).verified
    await record_opt_out(x.db, phone_e164=PHONE, source="whatsapp_reply")
    await x.db.commit()
    assert await resolve_context(x.db, PHONE, now=x.now) == WhatsAppContext()


async def test_other_tenant_unsupported_program_and_lifecycle_holds(linked):
    x = linked
    person = await x.db.get(Client, x.intake.client_id)
    room_link = await x.db.get(BucketUploadLink, x.draft.room_link_id)
    for obj, key, value in (
        (x.intake, "broker_id", x.actor.id), (x.intake, "client_contact_suppressed", True),
        (x.intake, "archived_at", x.now), (x.intake, "delete_requested_at", x.now),
        (x.intake, "completed_at", x.now), (x.intake, "outcome_status", "closed"),
        (x.intake, "phone", OTHER), (x.intake, "email", "different@example.test"),
        (person, "contact_permission", NO_DIRECT_CONTACT), (person, "phone", OTHER),
        (x.draft, "sms_verified_at", None), (x.draft, "pin_configured_at", None),
        (x.draft, "submitted_at", x.now), (x.draft, "expires_at", x.now),
        (room_link, "status", "revoked"), (x.row, "recipient_key", state.key(OTHER)),
        (x.row, "program", "unrelated"), (x.row, "whatsapp", False),
    ):
        previous = getattr(obj, key)
        setattr(obj, key, value)
        await x.db.commit()
        result = await resolve_context(x.db, PHONE, now=x.now)
        assert result.blocked and not result.verified, key
        assert result.binding is result.first_name is result.next_step is None, key
        setattr(obj, key, previous)
        await x.db.commit()
    assert (await resolve_context(x.db, PHONE, now=x.now)).verified


async def test_phone_collisions_are_not_resolved_by_recency(linked):
    x = linked
    for conflict in (
        Client(name="Other Contact", phone="(202) 555-0104"),
        DealerRepContact(full_name="Other Representative", phone_e164=PHONE),
        state.Intake(
            bucket_id=x.intake.bucket_id, client_id=x.intake.client_id, token_hash="different",
            phone="202 555 0104", full_name="Second File", email="other@example.test",
            archived_at=x.now,
        ),
    ):
        x.db.add(conflict)
        await x.db.flush()
        assert await resolve_context(x.db, PHONE, now=x.now) == WhatsAppContext(match="ambiguous")
        await x.db.rollback()
        await x.db.refresh(x.intake)
    assert (await resolve_context(x.db, PHONE, now=x.now)).verified


async def test_handset_pause_and_missing_social_binding_block_even_new_sender(duty, monkeypatch):
    cfg = get_settings()
    key = b"fictional" * 4
    asset = "900000000000000"
    monkeypatch.setattr(cfg, "concierge_social_key", SecretStr(key.decode()))
    monkeypatch.setattr(cfg, "concierge_social_waba_id", asset)
    identity = Route("whatsapp", asset, key, b"", "", "", "", "review").identity(OTHER)
    person = SocialPrincipal(key=identity, channel="whatsapp", paused=True)
    duty.db.add(person)
    await duty.db.commit()
    now = datetime.now(UTC)
    assert await resolve_context(duty.db, OTHER, now=now) == WhatsAppContext(human_hold=True)
    person.paused, person.suppressed = False, True
    await duty.db.commit()
    assert await resolve_context(duty.db, OTHER, now=now) == WhatsAppContext()
    monkeypatch.setattr(cfg, "concierge_social_waba_id", "")
    assert await resolve_context(duty.db, OTHER, now=now) == WhatsAppContext()
