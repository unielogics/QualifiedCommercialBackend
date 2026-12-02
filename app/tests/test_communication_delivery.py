"""Durable client communication claims, frozen recipients, and safe retry outcomes."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import MetaData, String, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.dealer_os.services import sms_provider
from app.models.communication_dispatch import CommunicationDispatch
from app.models.sms_message import SmsMessage
from app.routers import application_communications as email
from app.routers import servicing_communications as loan
from app.services import communication_delivery as delivery
from app.services.sms import SmsResult


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    metadata = MetaData()
    for model in (CommunicationDispatch, SmsMessage):
        table = model.__table__.to_metadata(metadata)
        for constraint in list(table.foreign_key_constraints):
            table.constraints.discard(constraint)
        table.foreign_keys.clear()
        for column in table.columns:
            column.foreign_keys.clear()
            if isinstance(column.type, PG_UUID):
                column.type = String(36)
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


def claim_args(**changes):
    args = dict(channel="sms", profile_id=uuid4(), actor_user_id=uuid4(),
        facility_id=uuid4(), subject_kind="loan_sms", subject_id=uuid4(),
        payload={"body": "Payment update"}, idempotency_key=uuid4(),
        to_phone="+12125550101", body_text="Payment update")
    return {**args, **changes}


@pytest.mark.parametrize("status,detail,action,can_retry", [
    ("sent", "", "none", False), ("delivered", "", "none", False),
    ("queued", "", "refresh", False), ("sending", "", "refresh", False),
    ("uncertain", "", "refresh", False),
    ("failed", "send_failed: provider timeout", "refresh", False),
    ("sent", "sent_not_recorded", "refresh", False),
    ("failed", "Provider rejected request", "retry", True),
    ("blocked", "No transactional SMS consent", "retry", True),
    ("bounced", "Invalid address", "review_contact", False),
])
def test_email_and_sms_use_the_same_safe_delivery_actions(status, detail, action, can_retry):
    result = delivery.delivery_state(status, detail)
    assert (result["action"], result["can_retry"]) == (action, can_retry)


@pytest.mark.parametrize("prerequisite,action", [
    ({"consented": False}, "resolve_consent"),
    ({"opted_out": True}, "review_contact"),
    ({"suppressed": True}, "contact_support"),
    ({"has_phone": False}, "review_contact"),
    ({"provider_available": False}, "refresh"),
    ({"recipient_matches": False}, "review_contact"),
    ({"consumed": True}, "none"),
])
def test_no_retry_bypasses_current_prerequisites(prerequisite, action):
    result = delivery.delivery_state("failed", "Rejected", **prerequisite)
    assert not result["can_retry"] and result["action"] == action


@pytest.mark.asyncio
async def test_claim_survives_rollback_replays_once_and_rejects_mismatched_request(db):
    args = claim_args()
    first, created = await delivery.claim(db, **args)
    assert created and first.status == "sending"
    await db.rollback()  # An unknown HTTP response cannot erase the durable claim.
    again, created = await delivery.claim(db, **args)
    assert not created and again.id == first.id
    for changes in ({"payload": {"body": "Changed"}}, {"profile_id": uuid4()},
                    {"facility_id": uuid4()}, {"actor_user_id": uuid4()}):
        with pytest.raises(HTTPException) as error:
            await delivery.claim(db, **{**args, **changes})
        assert error.value.status_code == 409
    assert len((await db.scalars(select(CommunicationDispatch))).all()) == 1


@pytest.mark.asyncio
async def test_retry_lineage_consumes_original_even_after_new_key_or_success(db):
    original = uuid4()
    args = claim_args(retry_of_kind="sms_message", retry_of_id=original)
    attempt, _ = await delivery.claim(db, **args)
    await delivery.finish(db, attempt, ok=True, provider_message_id="accepted")
    children = await delivery.retry_children(db, "sms_message", [original])
    assert children[original].id == attempt.id
    assert not delivery.delivery_state("failed", consumed=original in children)["can_retry"]
    with pytest.raises(HTTPException) as error:
        await delivery.claim(db, **{**args, "idempotency_key": uuid4()})
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_handoff_stays_nonretryable_and_known_failure_is_preserved(db):
    attempt, _ = await delivery.claim(db, **claim_args())
    current = await delivery.uncertain(db, attempt.id)
    assert current.status == "uncertain"
    assert not delivery.delivery_state(current.status, current.detail)["can_retry"]
    await delivery.finish(db, current, ok=False, detail="Provider rejected request")
    current = await delivery.uncertain(db, current.id)
    assert current.status == "failed"


def loan_setup(monkeypatch):
    profile = SimpleNamespace(id=uuid4(), intake_id=None, client_id=uuid4())
    loan_id = uuid4()
    user = SimpleNamespace(id=uuid4())
    state = loan.LoanCommunicationContext(loan_id=loan_id, profile_id=profile.id,
        direct_client_contact_suppressed=False,
        client_id=profile.client_id, recipient={"phone": "+12125550101", "client_id": profile.client_id},
        sms_state={"phone": "+12125550101", "can_send": True,
                   "transactional_consented": True, "provider_available": True})
    monkeypatch.setattr(loan.servicing_portfolio, "load_servicing_file", AsyncMock(return_value=(SimpleNamespace(id=loan_id), profile)))
    monkeypatch.setattr(loan.application, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(loan, "_context", AsyncMock(return_value=state))
    monkeypatch.setattr(loan.application_profiles, "log_profile_action", AsyncMock())
    monkeypatch.setattr(loan, "_training_gate", AsyncMock())
    return profile, loan_id, user, state


@pytest.mark.asyncio
async def test_keyed_loan_send_never_resends_provider_after_same_key_or_unknown_history(db, monkeypatch):
    _, loan_id, user, _ = loan_setup(monkeypatch)
    transport = AsyncMock(return_value=SmsResult(True, "mock", "accepted", "sent_not_recorded"))
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    payload = loan.LoanSmsSend(body="Payment update", idempotency_key=uuid4())
    first = await loan.send_loan_sms(loan_id, payload, user, db, Response())
    second = await loan.send_loan_sms(loan_id, payload, user, db, Response())
    assert first.delivery_result.ok and second.dispatch_id == first.dispatch_id
    assert second.delivery["action"] == "refresh" and not second.delivery["can_retry"]
    transport.assert_awaited_once()


def sms_row(profile, **changes):
    now = datetime.now(UTC)
    return SmsMessage(id=uuid4(), profile_id=profile.id, client_id=profile.client_id,
        direction="outbound", phone_e164="+12125550101", body="Payment update",
        provider="mock", provider_message_id="", status="failed", detail="Provider rejected request",
        context="servicing_loan_manual", created_at=now, updated_at=now, **changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["sent", "delivered", "queued", "sending", "uncertain"])
async def test_loan_sms_cannot_retry_accepted_or_uncertain_attempt(db, monkeypatch, status):
    profile, loan_id, user, _ = loan_setup(monkeypatch)
    row = sms_row(profile)
    origin, _ = await delivery.claim(db, **claim_args(profile_id=profile.id, facility_id=loan_id))
    row.dispatch_id = origin.id
    row.status = status
    db.add(row)
    await db.commit()
    transport = AsyncMock()
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    with pytest.raises(HTTPException) as error:
        await loan.retry_loan_sms(loan_id, row.id, loan.LoanSmsRetry(idempotency_key=uuid4()), None, user, db, Response())
    assert error.value.status_code == 409
    transport.assert_not_awaited()


@pytest.mark.asyncio
async def test_loan_retry_requires_same_file_same_loan_and_original_phone(db, monkeypatch):
    profile, loan_id, user, state = loan_setup(monkeypatch)
    foreign = sms_row(SimpleNamespace(id=uuid4(), client_id=profile.client_id))
    changed = sms_row(profile)
    changed.phone_e164 = "+12125550199"
    dispatch, _ = await delivery.claim(db, **claim_args(profile_id=profile.id, facility_id=uuid4()))
    other_loan = sms_row(profile, dispatch_id=dispatch.id)
    db.add_all([foreign, changed, other_loan])
    await db.commit()
    transport = AsyncMock()
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    for row, code in ((foreign, 404), (changed, 409), (other_loan, 404)):
        with pytest.raises(HTTPException) as error:
            await loan.retry_loan_sms(loan_id, row.id, loan.LoanSmsRetry(idempotency_key=uuid4()), None, user, db, Response())
        assert error.value.status_code == code
    transport.assert_not_awaited()
    nested = delivery.sms_delivery(changed, state.sms_state)
    assert nested["action"] == "review_contact" and not nested["can_retry"]


@pytest.mark.asyncio
async def test_explicit_loan_retry_preserves_source_and_blocks_original_after_success(db, monkeypatch):
    profile, loan_id, user, _ = loan_setup(monkeypatch)
    original = sms_row(profile)
    origin, _ = await delivery.claim(db, **claim_args(profile_id=profile.id, facility_id=loan_id))
    original.dispatch_id = origin.id
    db.add(original)
    await db.commit()
    transport = AsyncMock(return_value=SmsResult(True, "mock", "accepted"))
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    payload = loan.LoanSmsRetry(idempotency_key=uuid4())
    result = await loan.retry_loan_sms(loan_id, original.id, payload, None, user, db, Response())
    again = await loan.retry_loan_sms(loan_id, original.id, payload, None, user, db, Response())
    assert result.delivery_result.ok and again.dispatch_id == result.dispatch_id
    assert original.status == "failed"
    with pytest.raises(HTTPException) as error:
        await loan.retry_loan_sms(loan_id, original.id, loan.LoanSmsRetry(idempotency_key=uuid4()), None, user, db, Response())
    assert error.value.status_code == 409
    transport.assert_awaited_once()
    assert transport.await_args.kwargs["to_phone"] == original.phone_e164
    assert not result.messages[0].delivery["can_retry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["opted_out", "direct_client_contact_suppressed"])
async def test_staff_cannot_capture_consent_to_override_suppression(monkeypatch, blocked):
    profile = SimpleNamespace(id=uuid4())
    state = email.ApplicationSmsState(phone="+12125550101", **{blocked: True})
    monkeypatch.setattr(email, "_load_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(email, "_sms_state", AsyncMock(return_value=state))
    record = AsyncMock()
    monkeypatch.setattr(email.sms_consent_svc, "record_consent", record)
    payload = email.SmsConsentIn(phone=state.phone, transactional=True, accepted_legal=True,
        consenter_name="Client", method="rep_attested")
    with pytest.raises(HTTPException) as error:
        await email.capture_application_sms_consent(profile.id, payload, None, SimpleNamespace(id=uuid4()), SimpleNamespace())
    assert error.value.status_code == 409
    record.assert_not_awaited()


@pytest.mark.parametrize("exception", [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError])
@pytest.mark.parametrize("provider", ["android", "twilio"])
def test_transport_exception_after_handoff_is_never_a_safe_retry(monkeypatch, provider, exception):
    settings = SimpleNamespace(relay_sms_url="https://relay.example.test", relay_auth_token="token",
        twilio_account_sid="account", twilio_auth_token="token", twilio_api_key_sid="",
        twilio_api_key_secret="", twilio_messaging_service_sid="service", twilio_from_number="",
        public_api_url="https://api.example.test")
    original_client = httpx.Client
    def respond(request):
        raise exception("Interrupted provider response", request=request)
    monkeypatch.setattr(sms_provider.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs))
    result = getattr(sms_provider, f"_send_{provider}")("+12125550101", "Payment update", settings)
    state = delivery.delivery_state("failed", result.detail)
    assert not result.ok and state["status"] == "uncertain"
    assert state["action"] == "refresh" and not state["can_retry"]


@pytest.mark.parametrize("status,body", [(200, "invalid JSON"), (503, '{"ok": false}')])
def test_unreliable_android_response_is_unconfirmed(monkeypatch, status, body):
    original_client = httpx.Client
    monkeypatch.setattr(sms_provider.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text=body)), **kwargs))
    result = sms_provider._send_android("+12125550101", "Update", SimpleNamespace(
        relay_sms_url="https://relay.example.test", relay_auth_token="token"))
    assert not result.ok and not delivery.delivery_state("failed", result.detail)["can_retry"]


def test_legacy_transport_details_are_also_uncertain():
    for reason in ("The SMS relay is unreachable.", "Twilio rejected the message (RemoteProtocolError)",
                   "Aws SMS send failed (ReadTimeoutError).", "Twilio rejected the message (ReadError)"):
        assert delivery.delivery_state("failed", reason)["status"] == "uncertain"


@pytest.mark.asyncio
async def test_portal_bound_text_cannot_lose_images_through_loan_retry(db, monkeypatch):
    profile, loan_id, user, _ = loan_setup(monkeypatch)
    row = sms_row(profile, portal_message_id=uuid4())
    db.add(row)
    await db.commit()
    transport = AsyncMock()
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    with pytest.raises(HTTPException) as error:
        await loan.retry_loan_sms(loan_id, row.id, loan.LoanSmsRetry(idempotency_key=uuid4()), None, user, db, Response())
    assert error.value.status_code == 409
    conversation = await loan._conversation(db, profile, loan._context.return_value)
    assert not conversation.messages[0].delivery["can_retry"]
    transport.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_standalone_sms_cannot_drop_media_or_cross_loans_via_loan_retry(db, monkeypatch):
    profile, loan_id, user, state = loan_setup(monkeypatch)
    original = sms_row(profile)  # Existing Files/inbox or legacy SMS has no exact loan handoff.
    db.add(original)
    await db.commit()
    transport = AsyncMock()
    monkeypatch.setattr(loan.sms, "send_sms_checked", transport)
    with pytest.raises(HTTPException) as error:
        await loan.retry_loan_sms(loan_id, original.id, loan.LoanSmsRetry(idempotency_key=uuid4()), None, user, db, Response())
    assert error.value.status_code == 409
    conversation = await loan._conversation(db, profile, state)
    assert not conversation.messages[0].delivery["can_retry"]
    transport.assert_not_awaited()


@pytest.mark.asyncio
async def test_fallback_skips_malformed_phone_candidates(monkeypatch):
    from app.services import servicing_communications as recipients

    sources = SimpleNamespace(intake=SimpleNamespace(phone="invalid"),
        client=SimpleNamespace(id=uuid4(), phone="2125550101"),
        dealer=SimpleNamespace(phone="2125550199"))
    monkeypatch.setattr(recipients.file_contacts, "load_sources", AsyncMock(return_value=sources))
    monkeypatch.setattr(recipients.file_contacts, "client_recipient", AsyncMock(return_value=SimpleNamespace(name="Client", email="client@example.test")))
    monkeypatch.setattr(recipients.file_contacts, "_primary_owner", AsyncMock(return_value=SimpleNamespace(phone="malformed")))
    assert (await recipients.resolve_collection_recipient(None, None))["phone"] == "+12125550101"
    sources.client = None
    assert (await recipients.resolve_collection_recipient(None, None))["phone"] == "+12125550199"


class EmailDatabase:
    def __init__(self, database, message):
        self.database, self.message = database, message

    def __getattr__(self, name):
        return getattr(self.database, name)

    async def execute(self, statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.message)


def email_setup(monkeypatch):
    user = SimpleNamespace(id=uuid4(), name="Staff", email="staff@example.test")
    profile = SimpleNamespace(id=uuid4())
    thread = SimpleNamespace(id=uuid4(), owner_user_id=user.id, subject="Update",
        participant_emails=["client@example.test"], last_message_at=None, unread_count=0, created_at=None)
    message = SimpleNamespace(id=uuid4(), direction="outbound", delivery_status="failed",
        recipient="client@example.test", cc_emails=[], body="Payment update", subject="Update",
        provider_error="Provider rejected request", message_send_id=None)
    monkeypatch.setattr(email, "_load_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(email, "_profile_thread", AsyncMock(return_value=thread))
    monkeypatch.setattr(email, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(email, "_enforce_private_credit_recipient", AsyncMock())
    monkeypatch.setattr(email, "_contacts", AsyncMock(return_value=([SimpleNamespace(email="client@example.test")], [])))
    monkeypatch.setattr(email, "_attachment_names_for", AsyncMock(return_value=[]))
    monkeypatch.setattr(email.profile_routes, "_require_training_live_action", AsyncMock())
    sent = SimpleNamespace(id=uuid4(), delivery_status="sent", provider_error=None, provider_message_id="accepted")
    transport = AsyncMock(return_value=sent)
    monkeypatch.setattr(email, "_send_thread_email", transport)
    monkeypatch.setattr(email, "_complete_thread_send", AsyncMock(return_value=SimpleNamespace(messages=[])))
    monkeypatch.setattr(email, "_thread_detail", AsyncMock(return_value=SimpleNamespace(messages=[])))
    return user, profile, thread, message, transport


@pytest.mark.asyncio
async def test_email_successful_retry_consumes_original_and_key_replay_never_resends(db, monkeypatch):
    user, profile, thread, message, transport = email_setup(monkeypatch)
    proxy = EmailDatabase(db, message)
    key = uuid4()
    result = await email.retry_application_email_message(profile.id, thread.id, message.id, None, user, proxy, key)
    repeated = await email.retry_application_email_message(profile.id, thread.id, message.id, None, user, proxy, key)
    assert result.dispatch_id == repeated.dispatch_id and repeated.delivery["status"] == "sent"
    with pytest.raises(HTTPException) as error:
        await email.retry_application_email_message(profile.id, thread.id, message.id, None, user, proxy, uuid4())
    assert error.value.status_code == 409 and message.delivery_status == "failed"
    transport.assert_awaited_once()
    assert transport.await_args.kwargs["to_email"] == message.recipient


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["recipient", "uncertain", "owner"])
async def test_email_retry_revalidates_recipient_owner_and_provider_acceptance(db, monkeypatch, change):
    user, profile, thread, message, transport = email_setup(monkeypatch)
    if change == "recipient":
        email._contacts.return_value = ([SimpleNamespace(email="new@example.test")], [])
    elif change == "uncertain":
        message.provider_error = "gmail_send_failed: interrupted response"
    else:
        thread.owner_user_id = uuid4()
    with pytest.raises(HTTPException) as error:
        await email.retry_application_email_message(profile.id, thread.id, message.id, None, user, EmailDatabase(db, message), uuid4())
    assert error.value.status_code in {403, 409}
    transport.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create", "reply"])
async def test_initial_email_request_key_recovery_does_not_send_a_second_copy(db, monkeypatch, kind):
    user, profile, thread, _, transport = email_setup(monkeypatch)
    payload = email.ApplicationEmailCreate(to_contact_id="client", subject="Update", body="Payment update", idempotency_key=uuid4()) if kind == "create" else email.ApplicationEmailReply(body="Payment update", idempotency_key=uuid4())
    intent = payload.model_dump(mode="json", exclude={"idempotency_key"})
    dispatch, _ = await delivery.claim(db, channel="email", profile_id=profile.id,
        actor_user_id=user.id, subject_kind=f"file_email_{kind}", subject_id=profile.id if kind == "create" else thread.id,
        payload=intent, idempotency_key=payload.idempotency_key, result_thread_id=thread.id)
    await delivery.finish(db, dispatch, ok=True, provider_message_id="accepted")
    if kind == "create":
        result = await email.create_application_email_thread(profile.id, payload, None, user, db)
    else:
        result = await email.reply_application_email_thread(profile.id, thread.id, payload, None, user, db)
    assert result.dispatch_id == dispatch.id and result.delivery["status"] == "sent"
    transport.assert_not_awaited()
