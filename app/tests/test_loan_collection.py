"""Actual ledger, policy revision, prospective timing and durable handoff checks."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import Column, MetaData, Table, UniqueConstraint, Uuid, select
from sqlalchemy.dialects.postgresql import UUID

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanCollectionNotification, LoanCollectionPolicy, LoanLateFee
from app.models.payments import (
    PaymentInstallment,
    PaymentTransfer,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.models.user import User
from app.schemas.loan_collection import CollectionPolicyWrite, CollectionSettings
from app.services import loan_collection as svc
from app.tests._sqlite_schema import sqlite_session, sqlite_template

NOW = datetime(2027, 1, 15, 15, tzinfo=UTC)
TODAY = date(2027, 1, 15)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "loan_collection")


@pytest.fixture
async def db(template, tmp_path):
    async with sqlite_session(template, tmp_path) as session:
        # The shared SQLite template can omit tables whose dependency sort
        # reaches PostgreSQL-only DDL. Keep the same columns and uniqueness
        # while excluding those unrelated foreign-key dependencies.
        supplemental = MetaData()
        for model in (PaymentTransfer,):
            Table(model.__tablename__, supplemental, *(
                Column(column.name, Uuid() if isinstance(column.type, UUID) else column.type,
                       primary_key=column.primary_key, nullable=column.nullable,
                       server_default=column.server_default)
                for column in model.__table__.columns
            ), *(
                UniqueConstraint(*(column.name for column in constraint.columns), name=constraint.name)
                for constraint in model.__table__.constraints if isinstance(constraint, UniqueConstraint)
            ))
        await (await session.connection()).run_sync(supplemental.create_all)
        yield session


def settings(**changes):
    return CollectionSettings(effective_from=date(2027, 1, 1), **changes)


def view(**changes):
    row = {"id": uuid4(), "due_date": date(2027, 1, 5), "remaining_cents": 10001,
           "amount_cents": 10001, "status": "overdue", "days_past_due": 10}
    row.update(changes)
    return row


@pytest.mark.parametrize("changes", [
    {"reminders_enabled": True, "email_enabled": False, "sms_enabled": False},
    {"reminder_days_before": [True]}, {"overdue_reminder_days": [0]},
    {"reminder_days_before": [1.5]}, {"timezone": "not/a/timezone"},
    {"late_fee_enabled": True, "late_fee_flat_cents": 0},
    {"late_fee_enabled": True, "late_fee_type": "percentage", "late_fee_percent": 0},
    {"late_fee_enabled": True, "late_fee_flat_cents": 500, "late_fee_grace_days": 1, "late_after_days": 5},
    {"send_hour_local": 3}, {"late_after_days": 0},
])
def test_invalid_automations_are_rejected(changes):
    with pytest.raises(ValidationError):
        settings(**changes)


def test_defaults_stay_disabled_and_offsets_are_normalized():
    policy = settings(reminder_days_before=[3, 1, 3])
    assert not policy.reminders_enabled and not policy.late_fee_enabled
    assert policy.reminder_days_before == [1, 3]
    assert svc.fee_amount(policy, view(), TODAY) == 0
    assert svc.notification_kind(policy, view(), NOW) is None


def test_fee_boundary_partial_balance_rounding_and_processing():
    policy = settings(late_fee_enabled=True, late_fee_type="percentage", late_fee_percent=Decimal("2.5"))
    assert svc.fee_amount(policy, view(), TODAY) == 250
    assert svc.fee_amount(policy, view(remaining_cents=5001), TODAY) == 125
    assert svc.fee_amount(policy, view(due_date=date(2027, 1, 6)), TODAY) == 0
    for row in [view(status="processing"), view(remaining_cents=0), view(due_date=date(2026, 12, 1))]:
        assert svc.fee_amount(policy, row, TODAY) == 0


def test_reminders_respect_timezone_quiet_hours_eligibility_and_exact_trigger_date():
    policy = settings(reminders_enabled=True)
    row = view(due_date=TODAY + timedelta(days=3), status="upcoming")
    assert svc.notification_kind(policy, row, NOW) == "before_3"
    assert svc.notification_kind(policy, row, NOW.replace(hour=12)) is None  # 7am New York
    assert svc.notification_kind(policy, row, NOW.replace(hour=2)) is None  # prior day 9pm
    assert svc.notification_kind(policy, view(due_date=TODAY), NOW) == "due"
    assert svc.notification_kind(policy, view(due_date=TODAY - timedelta(days=2)), NOW) is None
    assert svc.notification_kind(policy, view(due_date=TODAY - timedelta(days=3)), NOW) == "overdue_3"
    assert svc.notification_kind(policy, view(due_date=TODAY, status="processing"), NOW) is None
    assert svc.notification_kind(policy, view(due_date=TODAY, remaining_cents=0), NOW) is None


def test_late_threshold_controls_actual_summary():
    policy = settings(late_after_days=5)
    row = view(due_date=TODAY - timedelta(days=4), paid_cents=0, principal_cents=10001, refinanced_cents=0)
    svc.apply_late_threshold([row], policy, TODAY)
    assert row["status"] == "grace_period" and not row["is_late"] and row["days_past_due"] == 0
    summary = svc.loan_servicing_payments._summary([row], TODAY, SimpleNamespace(terms={"amount": 100.01}))
    assert summary["past_due_cents"] == 0
    svc.apply_late_threshold([row], policy, TODAY + timedelta(days=1))
    assert row["is_late"]
    summary = svc.loan_servicing_payments._summary([row], TODAY, SimpleNamespace(terms={"amount": 100.01}))
    assert summary["past_due_cents"] == 10001


async def seed(db, *, due=TODAY, **changes):
    user = User(id=uuid4(), email=f"{uuid4()}@example.test", name="Test operator", role=Role.SUPER_ADMIN)
    profile = ApplicationProfile(id=uuid4())
    loan = CoverageClosing(id=uuid4(), profile_id=profile.id, term_kind="application_term_sheet",
                           term_sheet_id=uuid4(), term_sheet_version=1, offer_item_id=uuid4(),
                           decision_at=NOW, terms={"amount": "100.01"}, payoffs=[], status="closed")
    row = ServicingInstallment(id=uuid4(), facility_id=loan.id, sequence=1, due_date=due,
                               amount_cents=10001, principal_cents=10001)
    policy = LoanCollectionPolicy(facility_id=loan.id, revision=1, updated_by_user_id=user.id,
                                  settings=settings(**changes).model_dump(mode="json"))
    db.add_all([user, profile, loan, row, policy])
    await db.commit()
    return loan, profile, user, row, policy


@pytest.mark.asyncio
async def test_real_ledger_claims_once_per_trigger_even_after_policy_revision(db, monkeypatch):
    loan, _, _, row, policy = await seed(db, reminders_enabled=True)
    first = await svc._reserve(db, loan.id, NOW)
    assert len(first) == 1
    assert await svc._reserve(db, loan.id, NOW) == []
    policy.revision += 1
    await db.commit()
    assert await svc._reserve(db, loan.id, NOW) == []
    notices = (await db.scalars(select(LoanCollectionNotification))).all()
    assert len(notices) == 1 and notices[0].status == "claimed" and notices[0].installment_id == row.id


@pytest.mark.asyncio
async def test_actual_partial_receipt_reduces_fee_and_fee_waiver_cannot_reassess(db, monkeypatch):
    loan, _, user, row, _ = await seed(db, due=date(2027, 1, 5), late_fee_enabled=True,
                                     late_fee_type="percentage", late_fee_percent=5)
    monkeypatch.setattr(svc.application_profiles, "log_profile_action", AsyncMock())
    db.add(ServicingManualPayment(installment_id=row.id, idempotency_key=uuid4(), amount_cents=5000,
                                 received_on=TODAY, reference="Test payment", pdf_bucket_file_id=uuid4(),
                                 pdf_sha256="a" * 64, recorded_by_user_id=user.id))
    await db.commit()
    await svc._reserve(db, loan.id, NOW)
    fee = (await db.scalars(select(LoanLateFee))).one()
    assert fee.basis_cents == 5001 and fee.amount_cents == 250
    await svc.waive_fee(db, loan.id, fee.id, "Test reviewed fee", user)
    await svc._reserve(db, loan.id, NOW)
    assert len((await db.scalars(select(LoanLateFee))).all()) == 1
    assert fee.status == "waived"
    assert svc.application_profiles.log_profile_action.await_count == 2


@pytest.mark.asyncio
async def test_paid_or_refinanced_facility_never_creates_fee_or_reminder(db):
    loan, _, user, row, _ = await seed(db, due=date(2027, 1, 5), late_fee_enabled=True,
                                     late_fee_flat_cents=500, reminders_enabled=True)
    db.add(ServicingManualPayment(installment_id=row.id, idempotency_key=uuid4(), amount_cents=10001,
                                 received_on=TODAY, reference="Full payment", pdf_bucket_file_id=uuid4(),
                                 pdf_sha256="b" * 64, recorded_by_user_id=user.id))
    await db.commit()
    assert await svc._reserve(db, loan.id, NOW) == []
    assert not (await db.scalars(select(LoanLateFee))).all()
    other, _, _, _, future_policy = await seed(db, due=date(2027, 1, 5), late_fee_enabled=True,
                                               late_fee_flat_cents=500, reminders_enabled=True,
                                               overdue_reminder_days=[10])
    future_policy.settings = {**future_policy.settings, "effective_from":TODAY.isoformat()}
    await db.commit()
    assert await svc._reserve(db, other.id, NOW) == []
    assert not (await db.scalars(select(LoanLateFee))).all()
    loan.refinanced_by_id = uuid4()
    await db.commit()
    assert await svc._reserve(db, loan.id, NOW) == []


@pytest.mark.asyncio
async def test_policy_save_revision_prospective_date_and_access(db, monkeypatch):
    loan, _, user, _, policy = await seed(db)
    monkeypatch.setattr(svc, "local_now", lambda *args: NOW)
    monkeypatch.setattr(svc.application_profiles, "log_profile_action", AsyncMock())
    payload = CollectionPolicyWrite(effective_from=TODAY, expected_revision=1, late_after_days=5)
    saved = await svc.save_policy(db, loan.id, user, payload)
    assert saved["revision"] == 2 and saved["late_after_days"] == 5
    assert not saved["reminders_enabled"] and not saved["late_fee_enabled"]
    assert isinstance(saved["late_fee_percent"], float)
    with pytest.raises(HTTPException) as exc:
        await svc.save_policy(db, loan.id, user, payload)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        await svc.save_policy(db, loan.id, user, payload.model_copy(update={"expected_revision":2, "effective_from":TODAY-timedelta(days=1)}))
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        await svc.read_policy(db, loan.id, SimpleNamespace(role=Role.CLIENT))
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await svc.waive_fee(db, loan.id, uuid4(), "wrong loan", user)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_payment_after_claim_prevents_handoff_and_provider_failure_does_not_retry(db, monkeypatch):
    loan, _, user, row, _ = await seed(db, reminders_enabled=True)
    claim = (await svc._reserve(db, loan.id, NOW))[0]
    db.add(ServicingManualPayment(installment_id=row.id, idempotency_key=uuid4(), amount_cents=10001,
                                 received_on=TODAY, reference="Paid after claim", pdf_bucket_file_id=uuid4(),
                                 pdf_sha256="c"*64, recorded_by_user_id=user.id))
    await db.commit()
    from app.routers import application_communications, servicing_communications
    from app.services.messaging import outbox
    provider = AsyncMock(return_value=SimpleNamespace(ok=False, detail="provider unavailable", row=None))
    monkeypatch.setattr(outbox, "deliver_email", provider)
    monkeypatch.setattr(application_communications, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(servicing_communications, "resolve_collection_recipient", AsyncMock(return_value={"email":"client@example.test"}))
    await svc._deliver(db, claim, NOW)
    provider.assert_not_awaited()
    assert (await db.get(LoanCollectionNotification, claim)).status == "skipped"
    other, _, _, _, _ = await seed(db, reminders_enabled=True)
    claim = (await svc._reserve(db, other.id, NOW))[0]
    await svc._deliver(db, claim, NOW)
    assert provider.await_count == 1
    assert (await db.get(LoanCollectionNotification, claim)).status == "failed"
    await svc._deliver(db, claim, NOW)
    assert await svc._reserve(db, other.id, NOW) == []
    assert provider.await_count == 1


@pytest.mark.asyncio
async def test_pending_ach_and_prospective_policy_prevent_assessments(db):
    loan, profile, _, row, policy = await seed(db, due=date(2027, 1, 5), late_fee_enabled=True,
                                              late_fee_flat_cents=500, reminders_enabled=True,
                                              overdue_reminder_days=[10])
    ach = PaymentInstallment(id=uuid4(), plan_id=uuid4(), servicing_installment_id=row.id,
                             sequence=1, due_date=row.due_date, amount_cents=10001)
    db.add(ach)
    db.add(PaymentTransfer(application_profile_id=profile.id, funding_source_id=uuid4(),
                          mandate_id=uuid4(), installment_id=ach.id, idempotency_key=str(uuid4()),
                          amount_cents=10001, ach_class="ppd", status="pending"))
    await db.commit()
    assert await svc._reserve(db, loan.id, NOW) == []
    assert not (await db.scalars(select(LoanLateFee))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"account_status":"suspended"}, {"role":Role.CLIENT}])
async def test_revoked_policy_owner_cannot_assess_fees_or_send(db, changes):
    loan, _, user, _, _ = await seed(db, due=date(2027, 1, 5), late_fee_enabled=True,
                                    late_fee_flat_cents=500, reminders_enabled=True,
                                    overdue_reminder_days=[10])
    for key, value in changes.items():
        setattr(user, key, value)
    await db.commit()
    assert await svc._reserve(db, loan.id, NOW) == []
    assert not (await db.scalars(select(LoanLateFee))).all()
    assert not (await db.scalars(select(LoanCollectionNotification))).all()


@pytest.mark.asyncio
async def test_suppression_policy_disable_and_uncertain_delivery_stop_automatic_resends(db, monkeypatch):
    from app.routers import application_communications, servicing_communications
    from app.services.messaging import outbox

    loan, _, _, _, policy = await seed(db, reminders_enabled=True)
    claim = (await svc._reserve(db, loan.id, NOW))[0]
    provider = AsyncMock()
    monkeypatch.setattr(outbox, "deliver_email", provider)
    monkeypatch.setattr(application_communications, "_enforce_direct_client_contact",
                        AsyncMock(side_effect=HTTPException(409, "Direct client contact suppressed")))
    await svc._deliver(db, claim, NOW)
    provider.assert_not_awaited()
    assert (await db.get(LoanCollectionNotification, claim)).status == "blocked"
    other, _, _, _, policy = await seed(db, reminders_enabled=True)
    claim = (await svc._reserve(db, other.id, NOW))[0]
    policy.settings = {**policy.settings, "reminders_enabled":False}
    policy.revision += 1
    await db.commit()
    await svc._deliver(db, claim, NOW)
    assert (await db.get(LoanCollectionNotification, claim)).status == "skipped"
    third, _, _, _, _ = await seed(db, reminders_enabled=True)
    claim = (await svc._reserve(db, third.id, NOW))[0]
    monkeypatch.setattr(application_communications, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(servicing_communications, "resolve_collection_recipient", AsyncMock(return_value={"email":"client@example.test"}))
    provider.side_effect = RuntimeError("uncertain provider handoff")
    await svc._deliver(db, claim, NOW)
    assert (await db.get(LoanCollectionNotification, claim)).status == "uncertain"
    assert provider.await_count == 1
    await svc._deliver(db, claim, NOW)
    assert await svc._reserve(db, third.id, NOW) == []
    assert provider.await_count == 1


@pytest.mark.asyncio
async def test_activity_paginates_both_ledgers_without_changing_totals(db):
    loan, _, user, _, _ = await seed(db)
    for index in range(31):
        installment = ServicingInstallment(id=uuid4(), facility_id=loan.id, sequence=index+2,
                                          due_date=TODAY, amount_cents=10001, principal_cents=10001)
        db.add(installment)
        db.add(LoanLateFee(facility_id=loan.id, installment_id=installment.id, policy_revision=1,
                          amount_cents=100, basis_cents=10001, assessed_on=TODAY,
                          policy_snapshot={}, status="waived" if index==30 else "assessed"))
        db.add(LoanCollectionNotification(facility_id=loan.id, installment_id=installment.id,
                                         policy_revision=1, kind="due", channel="email",
                                         scheduled_on=TODAY, status="sent"))
    await db.commit()
    page = await svc.activity(db, loan.id, user, limit=25, fee_offset=25)
    assert len(page["fees"]) == 6 and len(page["notifications"]) == 25
    assert page["fee_count"] == page["notification_count"] == 31
    assert page["summary"] == {"assessed_fee_cents":3100, "waived_fee_cents":100,
                              "outstanding_fee_cents":3000}
    other = await svc.activity(db, loan.id, user, limit=25, notification_offset=25)
    assert len(other["notifications"]) == 6 and len(other["fees"]) == 25
    assert not ({row["id"] for row in page["fees"]} & {row["id"] for row in other["fees"]})


@pytest.mark.asyncio
async def test_explicit_loan_sms_channel_uses_transactional_consent_without_chat_mirroring(db, monkeypatch):
    from app.routers import application_communications, servicing_communications
    from app.services import sms

    loan, profile, _, _, _ = await seed(db, reminders_enabled=True, email_enabled=False, sms_enabled=True)
    assert profile.client_sms_delivery_enabled is False
    claim = (await svc._reserve(db, loan.id, NOW))[0]
    transport = AsyncMock(return_value=SimpleNamespace(ok=True, detail="synthetic delivered"))
    monkeypatch.setattr(sms, "send_sms_checked", transport)
    monkeypatch.setattr(application_communications, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(servicing_communications, "resolve_collection_recipient",
                        AsyncMock(return_value={"phone":"+12025550101"}))
    monkeypatch.setattr(application_communications, "_sms_state", AsyncMock(return_value=
        application_communications.ApplicationSmsState(phone="+12025550101", can_send=True,
            transactional_consented=True, provider_available=True)))
    await svc._deliver(db, claim, NOW)
    assert transport.await_count == 1
    assert transport.await_args.kwargs["require_consent_kind"] == "transactional"
    assert transport.await_args.kwargs["profile_id"] == profile.id
    assert (await db.get(LoanCollectionNotification, claim)).status == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff_state", ["sending", "uncertain"])
async def test_restart_resumes_safe_claims_but_never_retries_provider_handoffs(db, monkeypatch, handoff_state):
    from app.routers import application_communications, servicing_communications
    from app.services.messaging import outbox

    resumed_loan, _, _, _, _ = await seed(db, reminders_enabled=True)
    # Simulate a process dying after _reserve commits, before the returned
    # claim can be handed to _deliver. A later reservation returns no new ID.
    resumed_id = (await svc._reserve(db, resumed_loan.id, NOW))[0]
    assert await svc._reserve(db, resumed_loan.id, NOW) == []
    handoff_loan, _, _, _, _ = await seed(db, reminders_enabled=True)
    handoff_id = (await svc._reserve(db, handoff_loan.id, NOW))[0]
    handoff = await db.get(LoanCollectionNotification, handoff_id)
    handoff.status = handoff_state
    await db.commit()

    @asynccontextmanager
    async def sessions():
        yield db

    provider = AsyncMock(return_value=SimpleNamespace(ok=True, detail="synthetic sent", row=None))
    monkeypatch.setattr(outbox, "deliver_email", provider)
    monkeypatch.setattr(application_communications, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(servicing_communications, "resolve_collection_recipient",
                        AsyncMock(return_value={"email": "client@example.test"}))
    result = await svc.run_collection_jobs(now=NOW + timedelta(minutes=15), session_factory=sessions)
    assert result == {"loans_checked": 2, "notifications_claimed": 0}
    assert provider.await_count == 1
    assert (await db.get(LoanCollectionNotification, resumed_id)).status == "sent"
    assert (await db.get(LoanCollectionNotification, handoff_id)).status == handoff_state
    # A second scheduler tick cannot repeat the recovered send or a handoff
    # whose provider result may already have been accepted.
    await svc.run_collection_jobs(now=NOW + timedelta(minutes=20), session_factory=sessions)
    assert provider.await_count == 1
    assert (await db.get(LoanCollectionNotification, handoff_id)).status == handoff_state
