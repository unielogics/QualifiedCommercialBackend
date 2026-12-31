"""Fictional UltraFlex walkthrough. No messaging service, model or live records."""

import asyncio
import os
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.client import Client
from app.models.concierge import Conversation, DraftSuggestion, Event
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.routers import concierge
from app.services import ultraflex_sessions as sessions
from app.services import ultraflex_verification
from app.services.concierge import draft_suggestion as service
from app.services.concierge import state
from app.services.concierge.channels import BUSINESS_LINE
from app.services.concierge.whatsapp_context import WhatsAppContext
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import (
    BUSINESS,
    HELP,
    PIN,
    START,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)
from app.tests.test_concierge_postgres import socket_dir as socket_dir

PHONE = "+12025550104"
OTHER = "+12025550199"
PATH = HELP + "/draft-suggestion"


def request_data(**overrides):
    now = datetime.now(UTC)
    return {
        "phone_e164": PHONE,
        "purpose": "expansion",
        "event_key": "a" * 64,
        "now": now,
        "occurred": now - timedelta(seconds=5),
        **overrides,
    }


async def open_room(app, db, client, otp, role="owner", *, start=START):
    """Use the real protected draft flow. Only banking and OTP delivery are synthetic."""
    response = await client.post(URL + "/start", json=start)
    assert response.status_code == 200
    result = await client.patch(
        URL,
        json={
            "revision": response.json()["revision"],
            "business": BUSINESS,
            "business_confirmed": True,
        },
    )
    assert result.status_code == 200
    await verify(client, otp, "sms", code_length=4)
    assert (await client.get(HELP)).status_code == 409
    secured = await client.post(URL + "/pin", json={"pin": PIN})
    assert secured.status_code == 200
    assert "draft_suggestion" not in (await client.get(HELP)).json()
    draft = await db.scalar(sa.select(Draft).where(Draft.email == start["contact"]["email"]))
    sessions.set_banking_result(draft, "prequalified", complete=True)
    await db.commit()
    result = await client.patch(
        URL,
        json={
            "revision": secured.json()["revision"],
            "applicant": {
                "first_name": "Avery",
                "last_name": "Reed",
                "role": role,
                "confirm_contact": True,
            },
        },
    )
    assert result.status_code == 200
    return {
        "scope": result.json()["verification"]["scope"],
        "revision": result.json()["revision"],
        "disclosure_version": service.DISCLOSURE,
        "locale": "es",
        "action": "review",
    }


@pytest.fixture
async def prepared(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    assert await service.stage(db, **request_data())
    await db.commit()
    async with browser(app) as client:
        body = await open_room(app, db, client, otp)
        yield SimpleNamespace(client=client, db=db, body=body, app=app, otp=otp)


async def review(x):
    response = await x.client.post(PATH, json=x.body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data == {
        "scope": x.body["scope"],
        "revision": x.body["revision"],
        "purpose": "expansion",
        "review_id": data["review_id"],
        "applied": False,
    }
    assert response.headers["cache-control"] == "private, no-store"
    return {**x.body, "action": "accept", "review_id": data["review_id"]}


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_actual_portal_offer_review_and_confirm_only_blank_pair(prepared, locale):
    x = prepared
    x.body["locale"] = locale
    offered = await x.client.get(HELP, params={"locale": locale})
    assert offered.json()["draft_suggestion"] is True
    for secret in ("expansion", "review_id", PHONE, "a" * 64):
        assert secret not in offered.text
    before = (await x.client.get(URL)).json()
    decision = await review(x)
    assert (await x.client.get(URL)).json()["loan"] == before["loan"]
    response = await x.client.post(PATH, json=decision)
    assert response.status_code == 200
    assert response.json() == {
        "scope": x.body["scope"],
        "revision": x.body["revision"] + 1,
        "purpose": "expansion",
        "applied": True,
    }
    after = (await x.client.get(URL)).json()
    assert after["loan"] == {
        **before["loan"],
        "purpose": "expansion",
        "use_of_funds": ["expansion"],
    }
    for name in ("business", "contact", "owners", "applicant_role"):
        assert before[name] == after[name]
    assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await x.client.post(PATH, json=decision)).status_code == 409
    assert not await x.db.scalar(sa.select(Conversation.intake_id))
    assert not await x.db.scalar(sa.select(Event.id))
    assert x.otp.await_count == 1


async def test_two_authenticated_applicants_cannot_exchange_reviews(prepared):
    x = prepared
    first = await review(x)
    assert await service.stage(
        x.db, **request_data(phone_e164=OTHER, purpose="purchase_inventory", event_key="b" * 64)
    )
    await x.db.commit()
    async with browser(x.app) as other:
        start = {**START, "contact": {"email": "other@example.com", "phone": OTHER}}
        body = await open_room(x.app, x.db, other, x.otp, start=start)
        assert body["scope"] != first["scope"]
        other_review = (await other.post(PATH, json=body)).json()
        assert other_review["purpose"] == "purchase_inventory"
        second = {**body, "action": "accept", "review_id": other_review["review_id"]}
        for client, own, foreign in ((x.client, first, second), (other, second, first)):
            assert (await client.post(PATH, json=foreign)).status_code == 409
            swapped = own | {"review_id": foreign["review_id"]}
            assert (await client.post(PATH, json=swapped)).status_code == 409
            assert not (await client.get(URL)).json()["loan"].get("purpose")
        for client, own, purpose in (
            (x.client, first, "expansion"),
            (other, second, "purchase_inventory"),
        ):
            assert (await client.post(PATH, json=own)).json()["applied"] is True
            assert (await client.get(URL)).json()["loan"]["purpose"] == purpose


async def test_dismiss_review_rotation_and_early_access(prepared):
    x = prepared
    first = await review(x)
    second = await review(x)
    assert first["review_id"] != second["review_id"]
    assert (await x.client.post(PATH, json=first)).status_code == 409
    async with browser(x.app) as outsider:
        assert (await outsider.post(PATH, json=second)).status_code == 401
    assert (
        await x.client.post(PATH, headers={"Origin": "https://example.test"}, json=second)
    ).status_code == 403
    for overrides in (
        {"scope": "f" * 64},
        {"locale": "en"},
        {"revision": 555},
        {"review_id": str(uuid4())},
    ):
        assert (await x.client.post(PATH, json=second | overrides)).status_code == 409
    response = await x.client.post(PATH, json=second | {"action": "dismiss"})
    assert response.json() == {
        "scope": x.body["scope"],
        "revision": x.body["revision"],
        "applied": False,
    }
    assert (await x.client.post(PATH, json=second)).status_code == 409
    assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await x.client.get(URL)).json()["revision"] == x.body["revision"]


async def test_strict_contract_no_public_stage_or_contact_input(prepared):
    x = prepared
    for invalid in (
        {"review_id": None},
        {"action": "accept"},
        {"action": "dismiss"},
        {"action": "stage"},
        {"disclosure_version": "other"},
        {"purpose": "expansion"},
        {"phone_e164": PHONE},
        {"sms": True},
        {"scope": "invalid"},
        {"revision": True},
        {"locale": "fr"},
        {"action": "accept", "review_id": "invalid"},
    ):
        response = await x.client.post(PATH, json=x.body | invalid)
        assert response.status_code == 422 and PHONE not in response.text
    assert (await x.client.get(PATH)).status_code == 405
    assert (await x.client.post(PATH + "/stage", json={})).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        "purpose",
        "uses",
        "revision",
        "suppression",
        "client",
        "broker",
        "rep",
        "opt_out",
        "opt_out_cleared",
        "session",
        "room",
        "submitted",
        "duplicate",
        "expired",
        "handoff",
        "withdraw",
    ],
)
async def test_binding_and_recipient_rechecked_before_accept(prepared, change):
    x = prepared
    accept = await review(x)
    db = x.db
    draft = await db.scalar(sa.select(Draft))
    intake = await db.scalar(sa.select(state.Intake))
    if change == "purpose":
        draft.loan = {**draft.loan, "purpose": "marketing_campaign"}
    elif change == "uses":
        draft.loan = {**draft.loan, "use_of_funds": ["purchase_inventory"]}
    elif change == "revision":
        draft.revision += 1
    elif change == "suppression":
        intake.client_contact_suppressed = True
    elif change == "client":
        (await db.get(Client, intake.client_id)).contact_permission = NO_DIRECT_CONTACT
    elif change == "broker":
        intake.broker_id = uuid4()
    elif change == "rep":
        draft.applicant_role = "representative"
    elif change in ("opt_out", "opt_out_cleared"):
        opt_out = await record_opt_out(db, phone_e164=PHONE)
        if change == "opt_out_cleared":
            opt_out.cleared_at = datetime.now(UTC)
    elif change == "session":
        token = "a" * 64
        draft.session_hash = sessions._session_hash(token)
        x.client.cookies.clear()
        x.client.cookies.set(sessions.COOKIE, token)
    elif change == "room":
        draft.room_link_id = None
    elif change == "submitted":
        draft.submitted_at = datetime.now(UTC)
    elif change == "duplicate":
        db.add(Client(phone=PHONE, name="Synthetic duplicate"))
    elif change == "expired":
        (await db.scalar(sa.select(DraftSuggestion))).expires_at = datetime.now(UTC)
    elif change == "handoff":
        db.add(
            Conversation(
                intake_id=draft.id,
                recipient_key=state.key(PHONE),
                program=state.PROGRAM,
                locale="en",
                handoff=True,
                last_action="handoff",
                last_action_at=datetime.now(UTC),
            )
        )
    else:
        assert await service.revoke(db, phone_e164=PHONE, now=datetime.now(UTC))
    await db.commit()
    assert (await x.client.post(PATH, json=accept)).status_code in (401, 403, 404, 409)
    if change in ("session", "revision"):
        # A fresh review is a new authorization step. Old decisions never transfer.
        x.body["revision"] = (await x.client.get(URL)).json()["revision"]
        assert (await review(x))["review_id"] != accept["review_id"]
    elif change != "room":
        assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await db.scalar(sa.select(Draft))).loan.get("purpose") != "expansion"


async def test_transactional_rollback_does_not_consume_decision(prepared, monkeypatch):
    x = prepared
    accept = await review(x)
    with monkeypatch.context() as scoped:
        scoped.setattr(sessions, "save", AsyncMock(side_effect=HTTPException(409, "conflict")))
        assert (await x.client.post(PATH, json=accept)).status_code == 409
    assert (await x.client.post(PATH, json=accept)).json()["applied"] is True


async def test_internal_only_fresh_exact_typed_sender(staged_app):  # noqa: F811
    _, db, _, _ = staged_app
    data = request_data()
    now = data["now"]
    for invalid in (
        {"phone_e164": BUSINESS_LINE},
        {"phone_e164": PHONE[2:]},
        {"phone_e164": PHONE + "\n"},
        {"purpose": "payroll"},
        {"purpose": "cash_crunch"},
        {"purpose": "working_capital"},
        {"purpose": "I have been in business 9 years"},
        {"purpose": ["expansion"]},
        {"event_key": "F" * 64},
        {"event_key": "a" * 63},
        {"event_key": "a" * 64 + "\n"},
        {"occurred": now.replace(tzinfo=None)},
        {"now": now.replace(tzinfo=None)},
        {"occurred": now - state.SLA},
        {"occurred": now + timedelta(seconds=1)},
    ):
        assert not await service.stage(db, **(data | invalid))
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))
    assert await service.stage(db, **data)
    await db.rollback()
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))
    assert await service.stage(db, **data)
    assert not await service.stage(db, **data)
    assert not await service.stage(db, **(data | {"phone_e164": OTHER}))
    assert not await service.stage(
        db, **(data | {"purpose": "purchase_inventory", "event_key": "b" * 64})
    )
    item = await db.scalar(sa.select(DraftSuggestion))
    assert item.recipient_key == state.key(PHONE) and item.purpose == "expansion"
    assert item.status == "pending" and not item.review_id and not item.review_binding
    assert not {"email", "phone", "body", "token", "cookie", "message"} & set(
        item.__table__.columns.keys()
    )
    expires = data["occurred"] + timedelta(minutes=45)
    assert state.utc(item.expires_at) == expires
    await service.prune(db, expires - timedelta(microseconds=1))
    assert await db.scalar(sa.select(DraftSuggestion.recipient_key))
    await service.prune(db, expires)
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))


async def test_pre_file_suppression_revoke_and_delayed_event(staged_app):  # noqa: F811
    _, db, _, _ = staged_app
    now = datetime.now(UTC)
    assert await service.revoke(db, phone_e164=PHONE, now=now)
    assert await service.revoke(db, phone_e164=PHONE, now=now)
    assert not await service.stage(db, **request_data())
    await record_opt_out(db, phone_e164=OTHER)
    await db.commit()
    assert not await service.stage(db, **request_data(phone_e164=OTHER))
    assert (await db.scalar(sa.select(DraftSuggestion))).status == "revoked"


async def test_existing_records_including_archived_files_never_start(staged_app):  # noqa: F811
    app, db, _, _ = staged_app
    db.add(Client(name="Existing test client", phone=PHONE))
    await db.commit()
    assert not await service.stage(db, **request_data())
    async with browser(app) as client:
        assert (await client.post(URL + "/start", json=START)).status_code == 200
        intake = await db.scalar(sa.select(state.Intake))
        intake.archived_at = datetime.now(UTC)
        intake.phone = OTHER
        await db.commit()
        assert not await service.stage(db, **request_data(phone_e164=OTHER))


async def test_representative_never_sees_or_claims(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    assert await service.stage(db, **request_data())
    await db.commit()
    async with browser(app) as client:
        body = await open_room(app, db, client, otp, role="representative")
        assert "draft_suggestion" not in (await client.get(HELP)).json()
        assert (await client.post(PATH, json=body)).status_code == 409


def _migration(connection):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0361_draft_suggestion.py"
    migration = runpy.run_path(str(path))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        migration["downgrade"]()
        assert not sa.inspect(connection).get_table_names()
        migration["upgrade"]()
        actual = sa.inspect(connection).get_columns(DraftSuggestion.__tablename__)
        assert {col["name"]: col["nullable"] for col in actual} == {
            col.name: col.nullable for col in DraftSuggestion.__table__.columns
        }
    return migration


def test_migration_round_trip_and_no_live_evidence_loss():
    with sa.create_engine("sqlite://").begin() as connection:
        migration = _migration(connection)
        now = datetime.now(UTC)
        connection.execute(
            DraftSuggestion.__table__.insert().values(
                recipient_key="a" * 64,
                status="revoked",
                occurred_at=now,
                expires_at=now + service.TTL,
            )
        )
        with (
            Operations.context(MigrationContext.configure(connection)),
            pytest.raises(RuntimeError),
        ):
            migration["downgrade"]()


async def _race(engine, monkeypatch):
    # Only the pre-existing customer lookup is replaced. Exercise actual
    # unique keys, transaction locks, expiry and conditional consumption.
    monkeypatch.setattr(service.get_settings(), "concierge_enabled", True)
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: b"synthetic-suggestion")
    monkeypatch.setattr(
        service.whatsapp_context,
        "resolve_context",
        AsyncMock(return_value=WhatsAppContext(match="new", blocked=False)),
    )
    pool = async_sessionmaker(engine, expire_on_commit=False)
    gate = asyncio.Barrier(2)

    async def register():
        async with pool.begin() as db:
            await asyncio.wait_for(gate.wait(), timeout=5)
            return await service.stage(db, **request_data())

    assert sum(await asyncio.gather(register(), register())) == 1
    async with pool.begin() as db:
        item = await db.scalar(sa.select(DraftSuggestion))
        item.status, item.review_id, item.review_binding = "reviewed", uuid4(), "f" * 64

    async def decide(applying):
        async with pool.begin() as db:
            await asyncio.wait_for(gate.wait(), timeout=5)
            return await service._consume(db, item, datetime.now(UTC), applying=applying)

    assert sum(await asyncio.gather(decide(False), decide(True))) == 1
    async with pool.begin() as db:
        assert (await db.scalar(sa.select(DraftSuggestion.status))) in ("accepted", "dismissed")
        await service.prune(db, datetime.now(UTC) + service.TTL)
        assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))


async def test_simultaneous_workers_and_decisions(staged_app, monkeypatch):  # noqa: F811
    await _race(staged_app[1].bind, monkeypatch)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private Linux socket only"
)
async def test_postgresql_migration_and_race(socket_dir, monkeypatch):
    engine = create_async_engine(
        sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={
            "host": socket_dir,
            "port": 5432,
            "command_timeout": 12,
            "server_settings": {"lock_timeout": "8s"},
        },
    )
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(sa.text("SHOW listen_addresses")) == ""
            await conn.run_sync(_migration)
        await _race(engine, monkeypatch)
    finally:
        await engine.dispose()
