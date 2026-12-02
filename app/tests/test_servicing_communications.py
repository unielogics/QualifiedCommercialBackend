from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import Column, MetaData, String, Table
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.sms_message import SmsMessage
from app.routers import servicing_communications as routes
from app.services import servicing_communications as service


def profile(**extra):
    return SimpleNamespace(id=uuid4(), intake_id=None, client_id=uuid4(), **extra)


def context(file, loan_id, *, can_send=True, reason=None):
    return routes.LoanCommunicationContext(
        loan_id=loan_id,
        profile_id=file.id,
        intake_id=file.intake_id,
        client_id=file.client_id,
        direct_client_contact_suppressed=False,
        recipient={"phone": "+12125550101", "client_id": file.client_id},
        sms_state={
            "phone": "+12125550101",
            "can_send": can_send,
            "transactional_consented": can_send,
            "provider_available": can_send,
            "blocked_reason": reason,
        },
    )


def setup_send(monkeypatch, *, allowed=True, reason=None):
    file = profile()
    loan_id = uuid4()
    state = context(file, loan_id, can_send=allowed, reason=reason)
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    load = AsyncMock(return_value=(SimpleNamespace(id=loan_id), file))
    transport = AsyncMock(return_value=routes.sms.SmsResult(True, "mock", "mock-message"))
    monkeypatch.setattr(routes.servicing_portfolio, "load_servicing_file", load)
    monkeypatch.setattr(routes.application, "_enforce_direct_client_contact", AsyncMock())
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=state))
    monkeypatch.setattr(routes, "file_sms_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(routes.sms, "send_sms_checked", transport)
    monkeypatch.setattr(routes.ledger, "record", AsyncMock())
    monkeypatch.setattr(routes.application_profiles, "log_profile_action", AsyncMock())
    return file, loan_id, db, load, transport


def test_manual_sms_accepts_only_trimmed_text_and_never_an_arbitrary_recipient():
    assert routes.LoanSmsSend(body="  Loan update  ").body == "Loan update"
    for payload in (
        {"body": "  "},
        {"body": "x" * 1601},
        {"body": "hello", "phone": "+12125550199"},
    ):
        with pytest.raises(ValidationError):
            routes.LoanSmsSend.model_validate(payload)


@pytest.mark.asyncio
async def test_context_authorizes_the_funded_file_before_reading_contacts(monkeypatch):
    load = AsyncMock(side_effect=HTTPException(404, "Serviced loan not found"))
    resolve = AsyncMock()
    monkeypatch.setattr(routes.servicing_portfolio, "load_servicing_file", load)
    monkeypatch.setattr(routes, "resolve_collection_recipient", resolve)
    with pytest.raises(HTTPException) as error:
        await routes.get_loan_communications_context(
            uuid4(), SimpleNamespace(), SimpleNamespace(), Response()
        )
    assert error.value.status_code == 404
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_dealer_only_recipient_uses_existing_primary_owner(monkeypatch):
    client_recipient = SimpleNamespace(name="Primary owner", email="owner@example.test")
    dealer = SimpleNamespace(id=uuid4(), phone="2125550199")
    sources = SimpleNamespace(intake=None, client=None, dealer=dealer)
    monkeypatch.setattr(service.file_contacts, "load_sources", AsyncMock(return_value=sources))
    monkeypatch.setattr(
        service.file_contacts, "client_recipient", AsyncMock(return_value=client_recipient)
    )
    monkeypatch.setattr(
        service.file_contacts,
        "_primary_owner",
        AsyncMock(return_value=SimpleNamespace(phone="(212) 555-0101")),
    )
    recipient = await service.resolve_collection_recipient(SimpleNamespace(), profile())
    assert recipient == {
        "name": "Primary owner",
        "email": "owner@example.test",
        "phone": "+12125550101",
        "client_id": None,
    }


@pytest.mark.asyncio
async def test_dealer_only_email_contact_uses_canonical_file_recipient(monkeypatch):
    file = SimpleNamespace(id=uuid4(), intake_id=None, client_id=None, dealer_id=uuid4())
    sources = SimpleNamespace(dealer=SimpleNamespace(phone="2125550101"))
    monkeypatch.setattr(routes.application.profiles, "owner_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        routes.application.file_contacts, "load_sources", AsyncMock(return_value=sources)
    )
    monkeypatch.setattr(
        routes.application.file_contacts,
        "client_recipient",
        AsyncMock(return_value=SimpleNamespace(name="Legacy owner", email="OWNER@example.test")),
    )
    contacts, _ = await routes.application._contacts(SimpleNamespace(), file)
    assert contacts[0].id == "client"
    assert contacts[0].email == "owner@example.test"
    assert contacts[0].name == "Legacy owner"


@pytest.mark.asyncio
async def test_dealer_email_fallback_does_not_replace_existing_client(monkeypatch):
    file = SimpleNamespace(id=uuid4(), intake_id=None, client_id=uuid4(), dealer_id=uuid4())
    db = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                name="Actual client", email="client@example.test", phone="2125550101"
            )
        )
    )
    monkeypatch.setattr(routes.application.profiles, "owner_rows", AsyncMock(return_value=[]))
    lookup = AsyncMock()
    monkeypatch.setattr(routes.application.file_contacts, "load_sources", lookup)
    contacts, _ = await routes.application._contacts(db, file)
    assert contacts[0].email == "client@example.test"
    lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "opted_out,consented,ready,expected",
    [
        (True, True, True, "opted out"),
        (False, False, True, "consent"),
        (False, True, False, "provider unavailable"),
        (False, True, True, None),
    ],
)
async def test_dealer_only_state_rechecks_consent_optout_and_provider(
    monkeypatch, opted_out, consented, ready, expected
):
    file = profile()
    recipient = {
        "name": "Owner",
        "email": None,
        "phone": "+12125550101",
        "client_id": file.client_id,
    }
    monkeypatch.setattr(routes, "resolve_collection_recipient", AsyncMock(return_value=recipient))
    monkeypatch.setattr(
        routes.application,
        "_sms_state",
        AsyncMock(return_value=routes.application.ApplicationSmsState(phone=None)),
    )
    monkeypatch.setattr(
        routes.application, "_direct_client_contact_suppressed", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(routes.sms, "is_opted_out", AsyncMock(return_value=opted_out))
    monkeypatch.setattr(
        routes.sms_consent, "consent_for", AsyncMock(return_value=object() if consented else None)
    )
    monkeypatch.setattr(routes.sms, "sms_available", lambda: ready)
    monkeypatch.setattr(routes.sms, "unavailable_reason", lambda: "provider unavailable")
    result = await routes._context(SimpleNamespace(), uuid4(), file)
    assert result.sms_state.can_send is (expected is None)
    if expected:
        assert expected in result.sms_state.blocked_reason


@pytest.mark.asyncio
async def test_direct_contact_hold_overrides_otherwise_eligible_state(monkeypatch):
    file = profile()
    monkeypatch.setattr(
        routes,
        "resolve_collection_recipient",
        AsyncMock(
            return_value={
                "name": None,
                "email": None,
                "phone": "+12125550101",
                "client_id": file.client_id,
            }
        ),
    )
    monkeypatch.setattr(
        routes.application,
        "_sms_state",
        AsyncMock(
            return_value=routes.application.ApplicationSmsState(phone="+12125550101", can_send=True)
        ),
    )
    monkeypatch.setattr(
        routes.application, "_direct_client_contact_suppressed", AsyncMock(return_value=True)
    )
    result = await routes._context(SimpleNamespace(), uuid4(), file)
    assert result.direct_client_contact_suppressed
    assert not result.sms_state.can_send
    assert "suppressed" in result.suppression_reason


@pytest.mark.asyncio
async def test_manual_send_reuses_checked_transport_and_audits_exact_loan(monkeypatch):
    file, loan_id, db, load, transport = setup_send(monkeypatch)
    user = SimpleNamespace(id=uuid4())
    result = await routes.send_loan_sms(
        loan_id, routes.LoanSmsSend(body="Your payment receipt is available."), user, db, Response()
    )
    load.assert_awaited_once_with(db, loan_id, user, for_update=True)
    transport.assert_awaited_once_with(
        db,
        to_phone="+12125550101",
        body="Your payment receipt is available.",
        require_consent_kind="transactional",
        client_id=file.client_id,
        profile_id=file.id,
        intake_id=None,
        context="servicing_loan_sms",
    )
    assert result.delivery_result.ok
    assert result.delivery_result.message_id == "mock-message"
    audit = routes.application_profiles.log_profile_action.await_args
    assert audit.kwargs["target_id"] == loan_id
    assert audit.kwargs["metadata"]["loan_id"] == str(loan_id)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_suppressed_file_cannot_reach_sms_transport(monkeypatch):
    _, loan_id, db, _, transport = setup_send(monkeypatch)
    monkeypatch.setattr(
        routes.application,
        "_enforce_direct_client_contact",
        AsyncMock(side_effect=HTTPException(409, "Direct contact suppressed")),
    )
    with pytest.raises(HTTPException):
        await routes.send_loan_sms(
            loan_id, routes.LoanSmsSend(body="Update"), SimpleNamespace(), db, Response()
        )
    transport.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "Transactional SMS consent is required.",
        "This number opted out of text messages.",
        "SMS delivery is not configured.",
    ],
)
async def test_blocked_send_is_recorded_without_calling_transport(monkeypatch, reason):
    file, loan_id, db, _, transport = setup_send(monkeypatch, allowed=False, reason=reason)
    result = await routes.send_loan_sms(
        loan_id, routes.LoanSmsSend(body="Update"), SimpleNamespace(), db, Response()
    )
    transport.assert_not_awaited()
    assert not result.delivery_result.ok
    assert result.delivery_result.detail == reason
    assert routes.ledger.record.await_args.kwargs["profile_id"] == file.id
    assert routes.ledger.record.await_args.kwargs["status"] == "blocked"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_failure_stays_failed_and_is_not_retried(monkeypatch):
    _, loan_id, db, _, transport = setup_send(monkeypatch)
    transport.return_value = routes.sms.SmsResult(
        False, "mock", detail="Synthetic provider rejection"
    )
    result = await routes.send_loan_sms(
        loan_id, routes.LoanSmsSend(body="Update"), SimpleNamespace(), db, Response()
    )
    assert not result.delivery_result.ok
    assert result.delivery_result.detail == "Synthetic provider rejection"
    assert transport.await_count == 1


@pytest.mark.asyncio
async def test_accepted_send_with_failed_history_never_prompts_automatic_resend(monkeypatch):
    _, loan_id, db, _, transport = setup_send(monkeypatch)
    monkeypatch.setattr(
        routes, "_conversation", AsyncMock(side_effect=RuntimeError("Synthetic reload failure"))
    )
    result = await routes.send_loan_sms(
        loan_id, routes.LoanSmsSend(body="Update"), SimpleNamespace(), db, Response()
    )
    assert result.delivery_result.ok
    assert "Do not resend automatically" in result.delivery_warning
    assert transport.await_count == 1
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_excludes_same_phone_on_other_files_and_contradictory_bindings():
    engine = create_async_engine("sqlite+aiosqlite://")
    metadata = MetaData()
    Table(
        "sms_messages",
        metadata,
        *(
            Column(
                column.name,
                String(36) if isinstance(column.type, PG_UUID) else column.type,
                primary_key=column.primary_key,
                nullable=True,
            )
            for column in SmsMessage.__table__.columns
        ),
    )
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    file = profile()
    file.intake_id = uuid4()
    now = datetime.now(UTC)

    def row(offset, **bindings):
        return SmsMessage(
            id=uuid4(),
            direction="outbound",
            phone_e164="+12125550101",
            body=str(offset),
            provider="mock",
            provider_message_id="",
            status="sent",
            detail="",
            context="manual",
            created_at=now + timedelta(seconds=offset),
            updated_at=now,
            **bindings,
        )

    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            exact = row(1, profile_id=file.id, client_id=file.client_id, intake_id=file.intake_id)
            intake_only = row(
                2, profile_id=None, client_id=file.client_id, intake_id=file.intake_id
            )
            db.add_all(
                [
                    exact,
                    intake_only,
                    row(3, profile_id=uuid4(), client_id=file.client_id),
                    row(4, profile_id=file.id, client_id=uuid4()),
                    row(5, profile_id=file.id, intake_id=uuid4()),
                    row(6, client_id=file.client_id),
                ]
            )
            await db.commit()
            found = await service.file_sms_rows(db, file, file.client_id)
            assert [message.id for message in found] == [exact.id, intake_only.id]
            # A legacy file with no intake still sees only its explicit rows.
            file.intake_id = None
            assert await service.file_sms_rows(db, file, file.client_id) == []
    finally:
        await engine.dispose()
