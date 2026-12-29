"""Exercise the durable worker against SQLite with an in-memory synthetic channel.

The clock is advanced explicitly. A provider acceptance in these tests is never
evidence of real-world delivery, and no transport or model is contacted.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.client import Client
from app.models.concierge import Conversation, Event
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.sms_opt_out import SmsOptOut
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import ultraflex_application
from app.services.communication_scope import canonical_phone
from app.services.concierge import channels, desk, state, worker
from app.tests.test_ultraflex_progress import BUSINESS, START
from app.tests.test_ultraflex_sessions import (
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)

SECOND = timedelta(seconds=1)
HOURS = {"working_hours": {
    "timezone": "UTC", "start_time": "09:00", "end_time": "18:00",
    "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
}}


def preferences(*, sms=True, whatsapp=False):
    return SimpleNamespace(sms=sms, whatsapp=whatsapp, locale="es", disclosure_version=state.DISCLOSURE)


class Synthetic:
    def __init__(self):
        self.send = AsyncMock(return_value=channels.Outcome("accepted", "synthetic", "fixture-1"))

    async def route(self, db, row, event, now):
        return "whatsapp" if row.whatsapp else "sms" if row.sms else None


@pytest.fixture
async def case(staged_app, monkeypatch):  # noqa: F811
    app, db, _, otp = staged_app
    config = SimpleNamespace(
        concierge_enabled=True, concierge_automation=True, concierge_reminders_approved=False,
        concierge_sms_1951_approved=False, concierge_bedrock=False,
    )
    for module in (state, channels, worker, desk):
        monkeypatch.setattr(module, "get_settings", lambda: config)
    fake = Synthetic()
    monkeypatch.setattr(state, "Channels", lambda: fake)
    monkeypatch.setattr(state.agent_settings, "load_firm_communication_rules", AsyncMock(return_value=HOURS))
    monkeypatch.setattr(ultraflex_application, "_plaid_stage", AsyncMock(return_value="not_connected"))
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json=START)
        assert response.status_code == 200
        saved = await client.patch(URL, json={
            "revision": response.json()["revision"], "business": BUSINESS, "business_confirmed": True,
        })
        assert saved.status_code == 200
        await verify(client, otp, "sms", code_length=4)
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 200
    # Next Monday, inside staffed hours and before the real draft expires.
    wall = datetime.now(UTC)
    start = (wall + timedelta(days=7 - wall.weekday())).replace(hour=10, minute=0, second=0, microsecond=0)
    draft = await db.scalar(select(UltraFlexDraft))
    intake = await db.scalar(select(PublicUnderwritingIntake))
    assert await state.unique_identity(db, draft, intake)
    assert not await db.scalar(select(Conversation.intake_id))  # OTP is not SMS consent
    row = Conversation(
        intake_id=intake.id, recipient_key=state.key(draft.phone), locale="es", program=state.PROGRAM,
        last_action="preferences", last_action_at=start,
    )
    db.add(row)
    await db.flush()
    return SimpleNamespace(
        db=db, draft=draft, intake=intake, row=row, start=start, fake=fake, config=config,
        user=SimpleNamespace(id=uuid4()),
    )


async def reserve(case, *, sms=True, whatsapp=False):
    await state.preferences(case.db, case.row, preferences(sms=sms, whatsapp=whatsapp), case.start)
    await case.db.commit()
    reservation = await worker.reserve(case.db, case.start + SECOND)
    assert reservation and reservation[1] == case.intake.id
    await case.db.commit()
    return reservation


async def dispatch(case, reservation, seconds):
    await worker.dispatch(case.db, reservation, case.start + seconds * SECOND, channels=case.fake)
    await case.db.commit()


async def test_acceptance_reply_receipt_and_rate_limit_are_distinct_and_idempotent(case):
    db, row, now = case.db, case.row, case.start
    await state.preferences(db, row, preferences(sms=False), now)
    await db.commit()
    assert not await worker.reserve(db, now)
    reservation = await reserve(case)
    await state.preferences(db, row, preferences(), now + SECOND)
    assert not await worker.reserve(db, now + 2 * SECOND)
    assert state.utc(row.due_at) == now + 120 * SECOND
    await dispatch(case, reservation, 30)
    await dispatch(case, reservation, 32)
    case.fake.send.assert_awaited_once()
    request = case.fake.send.await_args.kwargs
    assert request["channel"] == "sms" and request["key"] == reservation[0]
    assert "PERSONA" in request["text"] and "/es/ultraflex?resume=1#apply" in request["text"]
    assert case.draft.phone not in request["text"] and case.draft.email not in request["text"]
    assert state.utc(row.accepted_at) == now + 30 * SECOND
    assert not row.due_at and not row.delivered_at and not row.reply_at and not row.callback_at
    for provider, reference, result in (
        ("other", "fixture-1", "delivered"), ("synthetic", "unknown", "failed"),
        ("synthetic", "", "delivered"), ("synthetic", "fixture-1", "accepted"),
    ):
        await worker.receipt(db, provider, reference, result, now + 34 * SECOND)
    assert not row.delivered_at
    for delta in (35, 36):
        await worker.receipt(db, "synthetic", "fixture-1", "delivered", now + delta * SECOND)
        await db.commit()
    assert state.utc(row.delivered_at) == now + 35 * SECOND
    assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "delivered")) == 1
    incoming = dict(
        phone=canonical_phone(case.draft.phone), to=channels.BUSINESS_LINE, client_id=case.intake.client_id,
        provider="synthetic", reference="in-1", intent="status", now=now + 40 * SECOND,
    )
    await state.inbound(db, **{**incoming, "to": "+12025550121"})
    await state.inbound(db, **{**incoming, "client_id": uuid4()})
    assert row.reply_at is None
    await state.inbound(db, **incoming)
    await db.commit()
    await state.inbound(db, **incoming)
    await db.commit()
    assert state.utc(row.reply_at) == now + 40 * SECOND
    assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "inbound")) == 1
    reply = await worker.reserve(db, now + 41 * SECOND)
    await db.commit()
    await dispatch(case, reply, 42)
    case.fake.send.assert_awaited_once()
    assert not await worker.reserve(db, now + 59 * SECOND)
    retry = await worker.reserve(db, now + 60 * SECOND)
    assert retry == reply
    await db.commit()
    case.fake.send.return_value = channels.Outcome("accepted", "synthetic", "fixture-2")
    await dispatch(case, retry, 60)
    assert case.fake.send.await_count == 2
    stats, health = await desk.metrics(db, state.files(), now + 61 * SECOND)
    assert stats["eligible"] == stats["contacted"] == stats["replies"] == 1
    assert stats["within_120_pct"] == stats["reply_within_120_pct"] == 100
    assert stats["p50_seconds"] == stats["p90_seconds"] == 30
    assert stats["reply_p50_seconds"] == stats["reply_p90_seconds"] == 20
    assert not stats["submitted"] and health["duplicates"] == 1
    await worker.receipt(db, "synthetic", "fixture-2", "failed", now + 62 * SECOND)
    await db.commit()
    assert row.handoff and row.status == "review" and row.escalated
    assert not await worker.reserve(db, now + 100 * SECOND)


@pytest.mark.parametrize("block", [
    "revoked", "global_stop", "suppressed", "handoff", "submitted", "review", "ambiguous",
    "wrong_phone", "wrong_file", "expired", "disabled", "changed_channel", "unverified", "closed",
])
async def test_recheck_after_reservation_blocks_stale_sends(case, block):
    db, row, now = case.db, case.row, case.start
    reservation = await reserve(case)
    if block == "revoked":
        await state.preferences(db, row, preferences(sms=False), now + 2 * SECOND)
    elif block == "global_stop":
        db.add(SmsOptOut(phone_e164=canonical_phone(case.draft.phone)))
    elif block == "suppressed":
        await state.suppress_phone(db, canonical_phone(case.draft.phone))
    elif block == "handoff":
        action = SimpleNamespace(action="claim", version=row.version)
        await desk.action(db, case.intake.id, case.user, action, now + 2 * SECOND)
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await desk.action(db, case.intake.id, SimpleNamespace(id=uuid4()), action, now + 3 * SECOND)
        assert error.value.status_code == 409
        assert row.owner_id == case.user.id and row.handoff
    elif block == "submitted":
        case.draft.submitted_at = now + 2 * SECOND
    elif block == "review":
        ultraflex_application.set_case(case.intake, enhanced_program="small_business_ez_term")
    elif block == "closed":
        case.intake.outcome_status = "closed"
    elif block == "ambiguous":
        db.add(Client(name="Other fixture", phone=canonical_phone(case.draft.phone)))
    elif block == "wrong_phone":
        case.intake.phone = "+12025550113"
    elif block == "wrong_file":
        case.draft.bucket_id = uuid4()
    elif block == "expired":
        case.draft.expires_at = now
    elif block == "disabled":
        case.config.concierge_enabled = False
    elif block == "changed_channel":
        await state.preferences(db, row, preferences(sms=False, whatsapp=True), now + 2 * SECOND)
    elif block == "unverified":
        case.draft.sms_verified_at = None
    await db.commit()
    await dispatch(case, reservation, 30)
    case.fake.send.assert_not_called()
    assert not row.accepted_at and not await worker.reserve(db, now + 90 * SECOND)
    event = await db.get(Event, reservation[0])
    assert event.state in {"draft", "cancelled"}


async def test_one_welcome_and_no_implicit_channel_fallback(case):
    db, row, now = case.db, case.row, case.start
    reservation = await reserve(case, whatsapp=True)
    assert (await db.get(Event, reservation[0])).channel == "whatsapp"
    await state.preferences(db, row, preferences(sms=False), now + 3 * SECOND)
    await db.commit()
    await state.preferences(db, row, preferences(), now + 4 * SECOND)
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "welcome")) == 1
    assert not await worker.reserve(db, now + 10 * SECOND)
    await dispatch(case, reservation, 20)
    case.fake.send.assert_not_called()


async def test_only_definite_refusals_can_retry_then_staff_recovery_is_draft_only(case):
    db, row, now = case.db, case.row, case.start
    reservation = await reserve(case)
    case.fake.send.return_value = channels.Outcome("refused")
    await dispatch(case, reservation, 3)
    for delay in (13, 33):
        assert not await worker.reserve(db, now + (delay - 1) * SECOND)
        assert await worker.reserve(db, now + delay * SECOND) == reservation
        await db.commit()
        await dispatch(case, reservation, delay)
    assert case.fake.send.await_count == worker.MAX_ATTEMPTS == 3
    assert {call.kwargs["key"] for call in case.fake.send.await_args_list} == {reservation[0]}
    assert row.status == "dead_letter" and not row.accepted_at
    assert not await worker.reserve(db, now + 90 * SECOND)
    for action in ("claim", "retry"):
        await desk.action(db, row.intake_id, case.user, SimpleNamespace(action=action, version=row.version), now + 91 * SECOND)
        await db.commit()
    assert row.handoff and (await db.get(Event, reservation[0])).state == "draft"
    assert not await worker.reserve(db, now + 100 * SECOND)


@pytest.mark.parametrize("failure", ["timeout", "lost_lease", "unknown", "missing_receipt"])
async def test_uncertain_provider_result_never_retries(case, failure, caplog):
    db, row, now = case.db, case.row, case.start
    reservation = await reserve(case)
    if failure == "lost_lease":
        assert not await worker.reserve(db, now + SECOND + worker.LEASE)
        await db.commit()
    else:
        if failure == "timeout":
            case.fake.send.side_effect = TimeoutError("synthetic-secret")
        elif failure == "missing_receipt":
            case.fake.send.return_value = channels.Outcome("accepted", "synthetic", "")
        else:
            case.fake.send.return_value = channels.Outcome("unknown")
        await dispatch(case, reservation, 8)
    assert (await db.get(Event, reservation[0])).state == "uncertain"
    assert row.status == "review" and row.handoff
    assert not await worker.reserve(db, now + 180 * SECOND)
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize("approved", [False, True])
async def test_inactivity_once_only_and_resume_cancels_reservation(case, approved):
    case.config.concierge_reminders_approved = approved
    db, row, now = case.db, case.row, case.start
    welcome = await reserve(case)
    await dispatch(case, welcome, 25)
    idle = now + state.INACTIVITY
    await worker.maintain(db, idle - SECOND)
    assert not row.inactive
    await worker.maintain(db, idle)
    await db.commit()
    assert row.inactive and row.intent == "resume"
    reminder = await worker.reserve(db, idle + SECOND)
    assert bool(reminder) == approved
    await db.commit()
    await state.saved(db, case.draft, case.intake, idle + 2 * SECOND)
    await db.commit()
    assert not row.inactive and row.intent == "next"
    if reminder:
        await worker.dispatch(db, reminder, idle + 3 * SECOND, channels=case.fake)
    await worker.maintain(db, idle + state.INACTIVITY + 5 * SECOND)
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "inactive")) == 1
    assert not await worker.reserve(db, idle + 2 * state.INACTIVITY)
    case.fake.send.assert_awaited_once()


async def test_staffed_deadline_escalates_once_and_handoff_blocks_inactivity(case):
    db, row, now = case.db, case.row, case.start
    friday = (now + timedelta(days=4)).replace(hour=17, minute=59, second=30)
    monday = (now + timedelta(days=7)).replace(hour=9, minute=0)
    assert await state.deadline(db, friday) == monday + 90 * SECOND
    assert await state.deadline(db, friday + timedelta(hours=2)) == monday + state.SLA
    await state.preferences(db, row, preferences(), now)
    await db.commit()
    await worker.maintain(db, now + 119 * SECOND)
    assert not row.escalated
    await worker.maintain(db, now + 120 * SECOND)
    await db.commit()
    assert row.escalated and row.handoff and not row.owner_id
    await worker.maintain(db, now + state.INACTIVITY)
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "escalate")) == 1
    assert not row.inactive and not await worker.reserve(db, now + state.INACTIVITY)


async def test_off_hours_and_callback_never_initiate_outreach(case):
    case.start = case.start.replace(hour=21)
    reservation = await reserve(case)
    await dispatch(case, reservation, 20)
    assert case.row.status == "draft"
    await state.request_callback(case.db, case.row, case.start + 30 * SECOND)
    await case.db.commit()
    assert case.row.callback_requested and case.row.handoff and not case.row.callback_at
    assert not await worker.reserve(case.db, case.start + timedelta(hours=12))
    case.fake.send.assert_not_called()


async def test_transport_requires_exact_verified_sender_and_explicit_channel(monkeypatch):
    cfg = SimpleNamespace(
        concierge_enabled=True, concierge_automation=True, concierge_sms_1951_approved=True,
        sms_provider="twilio", twilio_from_number=channels.BUSINESS_LINE,
        twilio_messaging_service_sid="", twilio_validate_signatures=True, public_api_url="https://example.test",
        sms_production=True,
    )
    monkeypatch.setattr(channels, "get_settings", lambda: cfg)
    monkeypatch.setattr(channels.sms_provider, "sms_available", lambda settings: True)
    guarded = AsyncMock()
    monkeypatch.setattr(channels, "send_sms_checked", guarded)
    transport = channels.Channels()
    now = datetime.now(UTC)
    assert not transport.whatsapp_ready(now=now, last_customer_whatsapp=now - timedelta(hours=24))
    assert not transport.whatsapp_ready(now=now, last_customer_whatsapp=now - SECOND)
    assert not transport.choose(preferences(sms=False, whatsapp=True), now)
    # A current support line alone is never approval to automate a message.
    cfg.concierge_sms_1951_approved = False
    assert not transport.choose(preferences(whatsapp=True), now)
    assert (await transport.send(None, channel="sms", draft=None, intake=None, text="", key=uuid4())).status == "blocked"
    cfg.concierge_sms_1951_approved = True
    assert transport.choose(preferences(whatsapp=True), now) == "sms"
    # Exercise retirement independently with a fictional number.
    from app.services import contact_safety

    monkeypatch.setattr(channels, "BUSINESS_LINE", "+12025550101")
    cfg.twilio_from_number = channels.BUSINESS_LINE
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550101"}))
    assert not transport.choose(preferences(whatsapp=True), now)
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset())
    assert transport.choose(preferences(whatsapp=True), now) == "sms"
    assert transport.availability()["call"] == "blocked"
    for key, value in (
        ("concierge_enabled", False), ("concierge_automation", False), ("concierge_sms_1951_approved", False),
        ("sms_provider", "android"), ("sms_provider", "aws"), ("twilio_messaging_service_sid", "synthetic"),
        ("twilio_validate_signatures", False), ("public_api_url", ""), ("sms_production", False),
        ("twilio_from_number", "+12025550123"),
    ):
        original = getattr(cfg, key)
        setattr(cfg, key, value)
        assert not transport.choose(preferences(whatsapp=True), now)
        blocked = await transport.send(None, channel="sms", draft=None, intake=None, text="", key=uuid4())
        assert blocked.status == "blocked"
        setattr(cfg, key, original)
    guarded.assert_not_called()
