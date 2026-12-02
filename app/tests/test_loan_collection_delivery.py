"""Real collection dispatch ledgers with mocked SMS/email provider boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.enums import Role
from app.models.communication_dispatch import CommunicationDispatch
from app.models.loan_collection import LoanCollectionNotification, LoanLateFee
from app.models.message_send import MessageSend
from app.models.payments import PaymentInstallment, PaymentTransfer, ServicingManualPayment
from app.models.sms_message import SmsMessage
from app.models.user import User
from app.routers import application_communications as communications
from app.routers import servicing_communications
from app.schemas.loan_collection import CollectionNotificationRetry
from app.services import communication_delivery, sms
from app.services import loan_collection as svc
from app.services.messaging import outbox
from app.tests import test_loan_collection as collection_tests

NOW, TODAY = collection_tests.NOW, collection_tests.TODAY
db, template = collection_tests.db, collection_tests.template
seed = collection_tests.seed


@pytest.fixture
def delivery_boundary(monkeypatch):
    boundary = SimpleNamespace(
        phone="+12125550101", email="client@example.test", suppressed=False,
        consented=True, opted_out=False, provider_available=True,
        ok=False, detail="Provider rejected request", exception=None,
    )

    async def sms_state(_db, _profile):
        blocked = (
            "Direct client contact suppressed" if boundary.suppressed else
            "This number has opted out" if boundary.opted_out else
            "Add a valid mobile number" if not boundary.phone else
            "Transactional SMS consent is required." if not boundary.consented else
            "The SMS provider is unavailable" if not boundary.provider_available else None
        )
        return communications.ApplicationSmsState(
            phone=boundary.phone, can_send=not blocked, transactional_consented=boundary.consented,
            opted_out=boundary.opted_out, provider_available=boundary.provider_available,
            direct_client_contact_suppressed=boundary.suppressed, blocked_reason=blocked,
        )

    async def enforce_contact(_db, _profile):
        if boundary.suppressed:
            raise HTTPException(409, "Direct client contact suppressed")

    async def recipient(_db, _profile):
        return {"phone": boundary.phone, "email": boundary.email}

    async def record_email(database, *, draft, subject, status, detail="", **kwargs):
        row = MessageSend(
            id=uuid4(), channel="email", status=status, detail=detail,
            to_email=draft.to, subject=draft.subject, profile_id=subject.profile_id,
            loan_id=subject.loan_id, owner_user_id=subject.owner_user_id,
            context=kwargs.get("context", ""),
        )
        database.add(row)
        await database.flush()
        return row

    async def send_email(database, draft, *, recorded_row, **kwargs):
        if boundary.exception:
            raise boundary.exception
        recorded_row.status = "sent" if boundary.ok else "failed"
        recorded_row.detail = boundary.detail
        return outbox.SendOutcome(boundary.ok, boundary.detail, row=recorded_row)

    async def send_sms(database, *, to_phone, body, **kwargs):
        if boundary.exception:
            raise boundary.exception
        await sms.ledger.record(
            database, direction="outbound", phone_e164=to_phone, body=body,
            status="sent" if boundary.ok else "failed", detail=boundary.detail,
            provider="test", provider_message_id="mock-accepted" if boundary.ok else "",
            profile_id=kwargs["profile_id"], client_id=kwargs.get("client_id"),
            intake_id=kwargs.get("intake_id"), dispatch_id=kwargs["dispatch_id"],
            context=kwargs["context"],
        )
        return sms.SmsResult(boundary.ok, "test", "mock-accepted" if boundary.ok else "", boundary.detail)

    boundary.email_provider = AsyncMock(side_effect=send_email)
    boundary.sms_provider = AsyncMock(side_effect=send_sms)
    monkeypatch.setattr(communications, "_sms_state", AsyncMock(side_effect=sms_state))
    monkeypatch.setattr(communications, "_enforce_direct_client_contact", AsyncMock(side_effect=enforce_contact))
    monkeypatch.setattr(servicing_communications, "resolve_collection_recipient", AsyncMock(side_effect=recipient))
    monkeypatch.setattr(outbox, "record", AsyncMock(side_effect=record_email))
    monkeypatch.setattr(outbox, "deliver_email", boundary.email_provider)
    monkeypatch.setattr(sms, "send_sms_checked", boundary.sms_provider)
    monkeypatch.setattr(svc.application_profiles, "log_profile_action", AsyncMock())
    return boundary


async def deliver_claim(db, channel="sms", **settings):
    loan, profile, user, installment, policy = await seed(
        db, reminders_enabled=True, email_enabled=channel == "email", sms_enabled=channel == "sms", **settings,
    )
    notice_id = (await svc._reserve(db, loan.id, NOW))[0]
    await svc._deliver(db, notice_id, NOW)
    # A provider exception rolls back the handoff transaction; its preloaded
    # ORM objects expire even though the durable dispatch remains recorded.
    for entity in (loan, profile, user, installment, policy):
        await db.refresh(entity)
    notice = await db.get(LoanCollectionNotification, notice_id)
    current = await svc.delivery_status(db, loan.id, notice.dispatch_key, user, now=NOW)
    return SimpleNamespace(loan=loan, profile=profile, user=user, installment=installment,
                           policy=policy, notice=notice, current=current)


def retry_payload(current, **changes):
    return CollectionNotificationRetry(**{
        "idempotency_key": uuid4(), "expected_dispatch_id": current["dispatch_id"], **changes,
    })


async def retry(db, case, payload=None):
    return await svc.retry_notification(
        db, case.loan.id, case.notice.id, payload or retry_payload(case.current), case.user, None, now=NOW,
    )


@pytest.mark.asyncio
async def test_sms_missing_consent_refreshes_to_explicit_retry_without_mirroring(db, delivery_boundary):
    boundary = delivery_boundary
    boundary.consented = False
    case = await deliver_claim(db)
    initial = case.current["notification"]
    assert initial["status"] == "blocked"
    assert initial["delivery"]["action"] == "resolve_consent"
    assert not initial["delivery"]["can_retry"]
    assert case.profile.client_sms_delivery_enabled is False
    boundary.sms_provider.assert_not_awaited()
    with pytest.raises(HTTPException) as error:
        await retry(db, case)
    assert error.value.status_code == 409

    # Consent is refreshed from the canonical file state, never inferred from
    # a previous failed notification or enabled as a side effect of a retry.
    boundary.consented = True
    ready = await svc.delivery_status(db, case.loan.id, case.notice.dispatch_key, case.user, now=NOW)
    assert ready["delivery"]["action"] == "retry" and ready["delivery"]["can_retry"]
    boundary.ok, boundary.detail = True, "Accepted"
    result = await retry(db, case)
    assert result["delivery"]["status"] == "sent"
    assert result["notification"]["body"] == initial["body"]
    assert result["notification"]["recipient"] == boundary.phone
    assert len(result["notification"]["attempts"]) == 2
    attempts = result["notification"]["attempts"]
    original = next(item for item in attempts if item["id"] == case.current["dispatch_id"])
    assert original["status"] == "blocked"
    assert attempts[0]["id"] == original["id"]
    boundary.sms_provider.assert_awaited_once()
    assert boundary.sms_provider.await_args.kwargs["require_consent_kind"] == "transactional"
    assert boundary.sms_provider.await_args.kwargs["profile_id"] == case.profile.id
    assert case.profile.client_sms_delivery_enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
@pytest.mark.parametrize("detail,expected,action,can_retry", [
    ("Provider rejected request", "failed", "retry", True),
    ("Provider timeout after handoff", "uncertain", "refresh", False),
])
async def test_both_channels_share_rejected_vs_unconfirmed_outcomes(
    db, delivery_boundary, channel, detail, expected, action, can_retry,
):
    boundary = delivery_boundary
    boundary.detail = detail
    case = await deliver_claim(db, channel)
    assert case.current["delivery"]["status"] == expected
    assert case.current["delivery"]["action"] == action
    assert case.current["delivery"]["can_retry"] is can_retry
    provider = getattr(boundary, f"{channel}_provider")
    provider.assert_awaited_once()
    await svc._deliver(db, case.notice.id, NOW)
    assert await svc._reserve(db, case.loan.id, NOW) == []
    provider.assert_awaited_once()  # scheduler ticks cannot retry either result
    if not can_retry:
        with pytest.raises(HTTPException) as error:
            await retry(db, case)
        assert error.value.status_code == 409
        provider.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_provider_exception_is_uncertain_and_cannot_be_explicitly_resent(db, delivery_boundary, channel):
    boundary = delivery_boundary
    boundary.exception = TimeoutError("Lost provider response")
    case = await deliver_claim(db, channel)
    assert case.current["delivery"]["status"] == "uncertain"
    assert case.current["delivery"]["action"] == "refresh"
    assert not case.current["delivery"]["can_retry"]
    with pytest.raises(HTTPException) as error:
        await retry(db, case)
    assert error.value.status_code == 409
    getattr(boundary, f"{channel}_provider").assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_retry_provider_exception_returns_durable_uncertain_status_without_resending(db, delivery_boundary, channel):
    boundary = delivery_boundary
    case = await deliver_claim(db, channel)
    payload = retry_payload(case.current)
    boundary.exception = TimeoutError("Lost retry response")
    result = await retry(db, case, payload)
    assert result["delivery"]["status"] == "uncertain"
    assert result["delivery"]["action"] == "refresh" and not result["delivery"]["can_retry"]
    recovered = await svc.delivery_status(db, case.loan.id, payload.idempotency_key, case.user, now=NOW)
    replayed = await retry(db, case, payload)
    assert recovered["dispatch_id"] == replayed["dispatch_id"] == result["dispatch_id"]
    assert len(recovered["notification"]["attempts"]) == 2
    assert getattr(boundary, f"{channel}_provider").await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_same_key_replay_and_stale_expected_attempt_never_duplicate(db, delivery_boundary, channel):
    boundary = delivery_boundary
    case = await deliver_claim(db, channel)
    provider = getattr(boundary, f"{channel}_provider")
    original_body = case.notice.delivery_snapshot["body"]
    original_recipient = case.notice.delivery_snapshot["recipient"]
    payload = retry_payload(case.current)
    first = await retry(db, case, payload)
    replay = await retry(db, case, payload)
    assert first["dispatch_id"] == replay["dispatch_id"]
    assert provider.await_count == 2
    # Even when the retry itself failed, the original attempt has exactly one
    # child. A second operator/tab cannot reuse that original with a new key.
    with pytest.raises(HTTPException) as error:
        await retry(db, case, retry_payload(case.current))
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        await retry(db, case, payload.model_copy(update={"expected_dispatch_id": uuid4()}))
    assert error.value.status_code == 409
    assert provider.await_count == 2
    second_payload = retry_payload(first)
    boundary.ok, boundary.detail = True, "Accepted"
    success = await retry(db, case, second_payload)
    success_replay = await retry(db, case, second_payload)
    assert success_replay["dispatch_id"] == success["dispatch_id"]
    assert success["delivery"]["status"] == "sent" and provider.await_count == 3
    assert len(success["notification"]["attempts"]) == 3
    assert all(not item["delivery"]["can_retry"] for item in success["notification"]["attempts"])
    assert case.notice.delivery_snapshot["body"] == original_body
    assert case.notice.delivery_snapshot["recipient"] == original_recipient
    if channel == "sms":
        assert provider.await_args.kwargs["to_phone"] == original_recipient
        assert provider.await_args.kwargs["body"] == original_body
    else:
        assert provider.await_args.args[1].to == original_recipient
        assert original_body in provider.await_args.args[1].body_text


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
@pytest.mark.parametrize("change", ["recipient", "amount", "policy"])
async def test_retry_rejects_changed_original_recipient_or_payment_instructions(db, delivery_boundary, channel, change):
    boundary = delivery_boundary
    case = await deliver_claim(db, channel)
    original = dict(case.notice.delivery_snapshot)
    if change == "recipient":
        if channel == "sms":
            boundary.phone = "+12125550199"
        else:
            boundary.email = "different@example.test"
    elif change == "amount":
        db.add(ServicingManualPayment(
            installment_id=case.installment.id, idempotency_key=uuid4(), amount_cents=1,
            received_on=TODAY, reference="Partial receipt", pdf_bucket_file_id=uuid4(),
            pdf_sha256="a" * 64, recorded_by_user_id=case.user.id,
        ))
        await db.commit()
    else:
        case.policy.settings = {**case.policy.settings, "late_after_days": 2}
        await db.commit()
    refreshed = await svc.delivery_status(db, case.loan.id, case.notice.dispatch_key, case.user, now=NOW)
    assert not refreshed["delivery"]["can_retry"]
    if change == "recipient":
        assert refreshed["delivery"]["action"] == "review_contact"
    with pytest.raises(HTTPException) as error:
        await retry(db, case)
    assert error.value.status_code == 409
    assert case.notice.delivery_snapshot == original
    getattr(boundary, f"{channel}_provider").assert_awaited_once()
    assert len((await db.scalars(select(CommunicationDispatch))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
@pytest.mark.parametrize("payment_state", ["paid", "processing"])
async def test_payment_after_retry_claim_prevents_provider_handoff(db, monkeypatch, delivery_boundary, channel, payment_state):
    boundary = delivery_boundary
    case = await deliver_claim(db, channel)
    provider = getattr(boundary, f"{channel}_provider")
    claim = communication_delivery.claim

    async def settle_after_claim(database, **kwargs):
        dispatch, created = await claim(database, **kwargs)
        if created:
            if payment_state == "paid":
                database.add(ServicingManualPayment(
                    installment_id=case.installment.id, idempotency_key=uuid4(), amount_cents=10001,
                    received_on=TODAY, reference="Receipt during retry", pdf_bucket_file_id=uuid4(),
                    pdf_sha256="b" * 64, recorded_by_user_id=case.user.id,
                ))
            else:
                ach = PaymentInstallment(
                    id=uuid4(), plan_id=uuid4(), servicing_installment_id=case.installment.id,
                    sequence=1, due_date=case.installment.due_date, amount_cents=10001,
                )
                database.add(ach)
                database.add(PaymentTransfer(
                    application_profile_id=case.profile.id, funding_source_id=uuid4(), mandate_id=uuid4(),
                    installment_id=ach.id, idempotency_key=str(uuid4()), amount_cents=10001,
                    ach_class="ppd", status="pending",
                ))
            await database.commit()
        return dispatch, created

    monkeypatch.setattr(communication_delivery, "claim", settle_after_claim)
    result = await retry(db, case)
    assert result["delivery"]["status"] == "blocked"
    assert not result["delivery"]["can_retry"]
    assert "eligibility changed" in result["notification"]["detail"]
    provider.assert_awaited_once()  # the original failed attempt only
    assert len(result["notification"]["attempts"]) == 2
    assert not (await db.scalars(select(LoanLateFee))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_delivery_recovery_requires_original_actor_file_and_loan(db, delivery_boundary, channel):
    boundary = delivery_boundary
    case = await deliver_claim(db, channel)
    key = case.notice.dispatch_key
    other, _, _, _, _ = await seed(db)
    colleague = User(id=uuid4(), email=f"{uuid4()}@example.test", name="Other operator", role=Role.SUPER_ADMIN)
    db.add(colleague)
    await db.commit()
    for loan_id, actor in ((case.loan.id, colleague), (other.id, case.user)):
        with pytest.raises(HTTPException) as error:
            await svc.delivery_status(db, loan_id, key, actor, now=NOW)
        assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await svc.retry_notification(db, other.id, case.notice.id, retry_payload(case.current), case.user, None, now=NOW)
    assert error.value.status_code == 404

    payload = retry_payload(case.current)
    retried = await retry(db, case, payload)
    with pytest.raises(HTTPException) as error:
        await svc.retry_notification(db, case.loan.id, case.notice.id, payload, colleague, None, now=NOW)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        await svc.delivery_status(db, case.loan.id, payload.idempotency_key, colleague, now=NOW)
    assert error.value.status_code == 404
    dispatch = await db.get(CommunicationDispatch, retried["dispatch_id"])
    dispatch.profile_id = uuid4()  # a dispatch from another file never recovers here
    await db.commit()
    with pytest.raises(HTTPException) as error:
        await svc.delivery_status(db, case.loan.id, payload.idempotency_key, case.user, now=NOW)
    assert error.value.status_code == 404
    assert getattr(boundary, f"{channel}_provider").await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_explicit_delivery_retry_never_assesses_another_fee(db, monkeypatch, delivery_boundary, channel):
    from datetime import timedelta

    boundary = delivery_boundary
    case = await deliver_claim(
        db, channel, due=TODAY - timedelta(days=10), overdue_reminder_days=[10],
        late_fee_enabled=True, late_fee_flat_cents=500,
    )
    fee = (await db.scalars(select(LoanLateFee))).one()
    before = (fee.id, fee.amount_cents, fee.basis_cents, fee.status, fee.policy_revision)

    def no_assessment(*args, **kwargs):
        pytest.fail("Retry delivery must not assess late fees")

    monkeypatch.setattr(svc, "fee_amount", no_assessment)
    boundary.ok, boundary.detail = True, "Accepted"
    result = await retry(db, case)
    assert result["delivery"]["status"] == "sent"
    after = (await db.scalars(select(LoanLateFee))).one()
    assert (after.id, after.amount_cents, after.basis_cents, after.status, after.policy_revision) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("prerequisite,action", [
    ("opted_out", "review_contact"), ("suppressed", "contact_support"),
    ("provider_unavailable", "refresh"), ("missing_phone", "review_contact"),
])
async def test_sms_retry_rechecks_optout_suppression_provider_and_phone(db, delivery_boundary, prerequisite, action):
    boundary = delivery_boundary
    case = await deliver_claim(db)
    if prerequisite == "provider_unavailable":
        boundary.provider_available = False
    elif prerequisite == "missing_phone":
        boundary.phone = None
    else:
        setattr(boundary, prerequisite, True)
    current = await svc.delivery_status(db, case.loan.id, case.notice.dispatch_key, case.user, now=NOW)
    assert current["delivery"]["action"] == action
    assert not current["delivery"]["can_retry"]
    with pytest.raises(HTTPException) as error:
        await retry(db, case)
    assert error.value.status_code == 409
    boundary.sms_provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_initial_dispatch_status_tracks_its_real_sms_ledger(db, delivery_boundary):
    case = await deliver_claim(db)
    original = (await db.scalars(select(SmsMessage))).one()
    original.status, original.detail = "delivered", ""
    await db.commit()
    current = await svc.delivery_status(db, case.loan.id, case.notice.dispatch_key, case.user, now=NOW)
    assert current["delivery"]["status"] == "delivered"
    assert not current["delivery"]["can_retry"]
    with pytest.raises(HTTPException) as error:
        await retry(db, case)
    assert error.value.status_code == 409
    delivery_boundary.sms_provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_collection_sms_cannot_bypass_payment_checks_via_manual_loan_retry(db, monkeypatch, delivery_boundary):
    case = await deliver_claim(db)
    original = (await db.scalars(select(SmsMessage))).one()
    dispatch = await db.get(CommunicationDispatch, original.dispatch_id)
    assert dispatch.subject_kind == "loan_collection" and dispatch.facility_id == case.loan.id
    context = servicing_communications.LoanCommunicationContext(
        loan_id=case.loan.id, profile_id=case.profile.id,
        direct_client_contact_suppressed=False,
        recipient={"phone": delivery_boundary.phone},
        sms_state=await communications._sms_state(db, case.profile),
    )
    monkeypatch.setattr(servicing_communications, "_context", AsyncMock(return_value=context))
    with pytest.raises(HTTPException) as error:
        await servicing_communications.retry_loan_sms(
            case.loan.id, original.id,
            servicing_communications.LoanSmsRetry(idempotency_key=uuid4()),
            None, case.user, db, Response(),
        )
    assert error.value.status_code == 409
    assert "Reminders & late fees" in error.value.detail
    conversation = await servicing_communications._conversation(db, case.profile, context)
    message = next(item for item in conversation.messages if item.id == original.id)
    assert not message.delivery["can_retry"] and message.delivery["action"] == "none"
    assert "Reminders & late fees" in message.delivery["reason"]
    delivery_boundary.sms_provider.assert_awaited_once()
    assert len((await db.scalars(select(CommunicationDispatch))).all()) == 1


@pytest.mark.asyncio
async def test_database_arbitrates_two_workers_claiming_the_same_retry_parent(db, delivery_boundary):
    case = await deliver_claim(db)
    retried = await retry(db, case)
    child = await db.get(CommunicationDispatch, retried["dispatch_id"])
    parent_id = case.current["dispatch_id"]
    assert child.retry_of_kind == "collection_attempt" and child.retry_of_id == parent_id
    # Both workers could have passed an earlier "no child" read. Bypass the
    # service's helpful stale-read guard to exercise the final DB arbiter.
    duplicate = CommunicationDispatch(
        id=uuid4(), idempotency_key=uuid4(), channel=child.channel,
        profile_id=child.profile_id, facility_id=child.facility_id, actor_user_id=child.actor_user_id,
        subject_kind=child.subject_kind, subject_id=child.subject_id,
        request_hash=child.request_hash, status="sending", detail="Competing worker",
        retry_of_kind="collection_attempt", retry_of_id=parent_id,
    )
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(duplicate)
            await db.flush()
    children = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.retry_of_kind == "collection_attempt",
        CommunicationDispatch.retry_of_id == parent_id,
    ))).all()
    assert [row.id for row in children] == [child.id]
    assert len((await db.scalars(select(CommunicationDispatch))).all()) == 2
    assert delivery_boundary.sms_provider.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_attempt_history_follows_retry_lineage_when_timestamps_and_uuid_order_disagree(
    db, monkeypatch, delivery_boundary, channel,
):
    # UUID sorting would put the first retry before the last retry and original.
    original_id, first_id, last_id = UUID(int=300), UUID(int=100), UUID(int=200)
    identities = iter([original_id, first_id, last_id])
    monkeypatch.setattr(communication_delivery, "uuid4", lambda: next(identities))
    boundary = delivery_boundary
    if channel == "sms":
        boundary.consented = False
    else:
        boundary.suppressed = True
    case = await deliver_claim(db, channel)
    assert case.current["dispatch_id"] == original_id
    boundary.consented, boundary.suppressed = True, False
    failed_retry = await retry(db, case)
    boundary.ok, boundary.detail = True, "Accepted"
    await retry(db, case, retry_payload(failed_retry))
    attempts = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.subject_id == case.notice.id,
    ))).all()
    for attempt in attempts:
        attempt.created_at = NOW
    await db.commit()
    # Exercise the same real SQL + serialization path as activity/recovery.
    current = await svc.delivery_status(db, case.loan.id, case.notice.dispatch_key, case.user, now=NOW)
    history = current["notification"]["attempts"]
    assert [attempt["id"] for attempt in history] == [original_id, first_id, last_id]
    assert [attempt["retry_of_dispatch_id"] for attempt in history] == [None, original_id, first_id]
    by_id = {attempt["id"]: attempt for attempt in history}
    assert [by_id[identity]["status"] for identity in (original_id, first_id, last_id)] == ["blocked", "failed", "sent"]
    assert (await db.get(CommunicationDispatch, original_id)).status == "blocked"
    assert not by_id[original_id]["delivery"]["can_retry"]
    assert getattr(boundary, f"{channel}_provider").await_count == 2


def test_attempt_history_keeps_orphans_and_cycles_in_a_deterministic_fallback():
    notice = SimpleNamespace(id=uuid4())
    original = SimpleNamespace(id=UUID(int=3), idempotency_key=notice.id, created_at=NOW,
        retry_of_kind=None, retry_of_id=None)
    child = SimpleNamespace(id=UUID(int=1), idempotency_key=uuid4(), created_at=NOW,
        retry_of_kind="collection_attempt", retry_of_id=original.id)
    orphan = SimpleNamespace(id=UUID(int=2), idempotency_key=uuid4(), created_at=NOW,
        retry_of_kind="collection_attempt", retry_of_id=UUID(int=999))
    cycle_a = SimpleNamespace(id=UUID(int=4), idempotency_key=uuid4(), created_at=NOW,
        retry_of_kind="collection_attempt", retry_of_id=UUID(int=5))
    cycle_b = SimpleNamespace(id=UUID(int=5), idempotency_key=uuid4(), created_at=NOW,
        retry_of_kind="collection_attempt", retry_of_id=cycle_a.id)
    rows = [orphan, cycle_b, child, cycle_a, original]
    for shuffled in (rows, list(reversed(rows)), rows[2:] + rows[:2]):
        ordered = svc._ordered_attempts(notice, shuffled)
        assert [attempt.id for attempt in ordered] == [original.id, child.id, orphan.id, cycle_a.id, cycle_b.id]
