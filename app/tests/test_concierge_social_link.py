"""Synthetic portal sessions, one-time channel binding and retained suppression."""

import asyncio
import hmac
import os
import re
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
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.models.concierge import Conversation, Event, SocialPairing, SocialPrincipal, SocialReceipt
from app.routers import concierge
from app.services import ultraflex_verification
from app.services.concierge import social_link, state
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import (
    HELP,
    PIN,
    START,
    URL,
    browser,
    choices,
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)
from app.tests.test_concierge_postgres import (
    _enroll,
    _prerequisites,
    socket_dir,  # noqa: F401
)

ROOT = HELP + "/social"
ISSUE = ROOT + "/pair"
REVOKE = ROOT + "/revoke"
KEY = b"fictional-id-key-for-offline-app-test"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    cfg = get_settings()
    for key, value in {
        "concierge_enabled": True,
        "concierge_social_enabled": True,
        "concierge_social_key": SecretStr(KEY.decode()),
        "concierge_social_meta_secret": SecretStr("fictional-offline-webhook"),
        "concierge_social_page_id": "10001",
        "concierge_social_instagram_id": "10002",
        "concierge_social_meta_app_id": "10003",
        "concierge_social_messenger_scope": SecretStr("messenger:10003:10001:10001:customers"),
        "concierge_social_instagram_scope": SecretStr("instagram:10003:10001:10002:customers"),
        "concierge_social_messenger": "review",
        "concierge_social_instagram": "review",
        "concierge_social_messenger_checked_at": datetime.now(UTC) - timedelta(minutes=5),
        "concierge_social_instagram_checked_at": datetime.now(UTC) - timedelta(minutes=5),
        "concierge_social_messenger_cleared_until": datetime.now(UTC) + timedelta(hours=1),
        "concierge_social_instagram_cleared_until": datetime.now(UTC) + timedelta(hours=1),
    }.items():
        monkeypatch.setattr(cfg, key, value)
    return cfg


def payload(secure, version=0, channel="messenger", locale="en", *, grant=True):
    data = dict(
        version=version, scope=secure["verification"]["scope"], locale=locale, channel=channel
    )
    if grant:
        data.update(agree=True, disclosure_version="uf-social-v1")
    return data


async def issue(client, body):
    result = await client.post(ISSUE, json=body)
    assert result.status_code == 200, result.text
    assert "no-store" in result.headers["cache-control"]
    response = result.json()
    assert re.fullmatch("[a-f0-9]{32}", response["code"])
    assert response["command"] == "QC " + response["code"]
    return response


def proof(code, channel="messenger"):
    return hmac.new(KEY, f"pair:{channel}:{code}".encode(), "sha256").hexdigest()


async def principal(db, channel="messenger", **kwargs):
    account = SocialPrincipal(key=uuid4().hex + uuid4().hex, channel=channel, **kwargs)
    db.add(account)
    await db.flush()
    return account


async def bind(db, account, code, *, occurred=None, now=None, channel=None):
    now = now or datetime.now(UTC)
    channel = channel or account.channel
    return await social_link.pair(
        db,
        principal=account,
        channel=channel,
        pair=proof(code, channel),
        occurred=occurred or now,
        now=now,
    )


async def active(db, account):
    linked = await state.file_for(db, account.intake_id)
    return await social_link.active(db, account, *linked, datetime.now(UTC))


async def test_portal_requires_active_verified_session_and_pin(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    async with browser(app) as client, browser(app) as stranger:
        assert (await client.get(ROOT)).status_code == 401
        started = await client.post(URL + "/start", json=START)
        assert started.status_code == 200
        assert (await client.get(ROOT)).status_code in (403, 409)
        verified = await verify(client, otp, "sms", code_length=4)
        assert (await client.post(ISSUE, json=payload(verified))).status_code == 409
        secure = (await client.post(URL + "/pin", json={"pin": PIN})).json()
        for url, granted in ((ISSUE, True), (REVOKE, False)):
            body = payload(secure, grant=granted)
            assert (await stranger.post(url, json=body)).status_code == 401
            bad = await client.post(url, json=body, headers={"Origin": "https://foreign.test"})
            assert bad.status_code == 403
        assert not await db.scalar(select(SocialPairing))
        assert not await db.scalar(select(Conversation))


async def test_closed_surface_version_scope_and_no_implicit_consent(room, settings, monkeypatch):  # noqa: F811
    client, db, _, secure, _ = room
    body = payload(secure)
    current = (await client.get(ROOT)).json()
    assert current["version"] == 0 and current["disclosure_version"] == "uf-social-v1"
    assert all(c["status"] == "unlinked" for c in current["channels"].values())
    for change in (
        {"agree": False},
        {"agree": 1},
        {"agree": "yes"},
        {"disclosure_version": "uf-assist-v1"},
        {"channel": "whatsapp"},
        {"actor": "untrusted-id"},
        {"locale": "fr"},
        {"intake_id": str(uuid4())},
        {"scope": "b" * 64},
        {"version": 7},
    ):
        response = await client.post(ISSUE, json={**body, **change})
        assert response.status_code in (409, 422)
        assert "untrusted-id" not in response.text
    for field in ("agree", "disclosure_version"):
        invalid = {k: v for k, v in body.items() if k != field}
        assert (await client.post(ISSUE, json=invalid)).status_code == 422
    assert not await db.scalar(select(Conversation))
    settings.concierge_social_enabled = False
    assert (await client.get(ROOT)).status_code == 404
    assert (await client.post(ISSUE, json=body)).status_code == 404
    assert (await client.post(REVOKE, json=payload(secure, grant=False))).status_code == 404
    settings.concierge_social_enabled = True
    monkeypatch.setattr(get_settings(), "concierge_enabled", False)
    assert (await client.get(ROOT)).status_code == 404


@pytest.mark.parametrize("channel,locale", [("messenger", "en"), ("instagram", "es")])
async def test_explicit_one_use_no_ambient_grants_revoke_and_no_leak(
    room,  # noqa: F811
    channel,
    locale,
    caplog,
    settings,
):
    client, db, _, secure, _ = room
    body = payload(secure, channel=channel, locale=locale)
    first = await issue(client, body)
    code = first["code"]
    info = first["channels"][channel]
    assert first["version"] == 1 and info["status"] == "pending"
    assert channel.title() in info["disclosure"] and "STOP" in info["disclosure"]
    assert ("opcional" in info["disclosure"]) == (locale == "es")
    assert datetime.fromisoformat(info["expires_at"]) - datetime.fromisoformat(
        info["granted_at"]
    ) == timedelta(minutes=5)
    assert (await client.post(ISSUE, json=body)).status_code == 409
    assert code not in (await client.get(ROOT)).text
    link = await db.scalar(select(SocialPairing))
    assert link.code_digest == proof(code, channel) and code not in str(vars(link))
    account = await principal(db, channel)
    assert await bind(db, account, code)
    assert link.code_digest is None
    assert account.intake_id == link.intake_id and account.linked_at
    assert await active(db, account)
    assert not await bind(db, account, code)
    assert not await bind(db, await principal(db, channel), code)
    settings.concierge_social_enabled = False
    assert not await active(db, account)
    settings.concierge_social_enabled = True
    await db.commit()
    linked = await client.get(ROOT + "?locale=" + locale)
    assert linked.json()["channels"][channel]["status"] == "linked"
    assert code not in linked.text and account.key not in linked.text
    revoke = payload(secure, linked.json()["version"], channel, locale, grant=False)
    assert (await client.post(REVOKE, json={**revoke, "version": 1})).status_code == 409
    result = await client.post(REVOKE, json=revoke)
    assert result.status_code == 200
    after = result.json()["channels"][channel]
    assert after["status"] == "revoked" and after["linked_at"] and after["revoked_at"]
    account = await db.scalar(select(SocialPrincipal).where(SocialPrincipal.suppressed.is_(True)))
    assert account.paused and account.intake_id is None and not await bind(db, account, code)
    row = await db.scalar(select(Conversation))
    assert not row.sms and not row.whatsapp and not row.callback_requested
    events = (await db.scalars(select(Event).order_by(Event.at))).all()
    assert [e.kind for e in events] == ["social_grant", "social_linked", "social_revoke"]
    for event in events:
        assert event.channel == channel and event.locale == locale
        assert event.disclosure == "uf-social-v1" and event.state == "recorded"
        assert code not in str(vars(event))
    assert code not in result.text + caplog.text


async def test_expiry_replacement_wrong_file_and_held_sender(room):  # noqa: F811
    client, db, _, secure, _ = room
    first = await issue(client, payload(secure))
    second = await issue(client, payload(secure, first["version"]))
    code = second["code"]
    actor = await principal(db)
    assert not await bind(db, actor, first["code"])
    assert not await bind(db, actor, code, channel="instagram")
    assert not await bind(db, await principal(db, "instagram"), code)
    assert not await bind(db, await principal(db, paused=True), code)
    assert not await bind(db, await principal(db, suppressed=True), code)
    assert not await bind(db, await principal(db, intake_id=uuid4()), code)
    link = await db.scalar(select(SocialPairing))
    expires = state.utc(link.expires_at)
    assert not await bind(
        db, actor, code, occurred=state.utc(link.granted_at) - timedelta(seconds=1)
    )
    assert not await bind(db, actor, code, occurred=expires, now=expires)
    assert not await bind(db, actor, code, occurred=expires - timedelta(seconds=1), now=expires)
    assert not await bind(db, actor, code, occurred=expires)
    assert not actor.intake_id and not link.used_at
    revoked = await client.post(REVOKE, json=payload(secure, second["version"], grant=False))
    assert revoked.status_code == 200
    assert not await bind(db, actor, code)
    assert link.revoked_at and link.code_digest is None


async def test_asset_switch_cannot_retarget_consent_or_disable_revocation(room, settings):  # noqa: F811
    client, db, _, secure, _ = room
    issued = await issue(client, payload(secure))
    actor = await principal(db)
    settings.concierge_social_page_id = "10004"
    assert not await bind(db, actor, issued["code"])
    settings.concierge_social_page_id = "10001"
    assert await bind(db, actor, issued["code"])
    await db.commit()
    settings.concierge_social_messenger = "off"
    assert not await active(db, actor)
    current = (await client.get(ROOT)).json()
    assert not current["channels"]["messenger"]["available"]
    result = await client.post(REVOKE, json=payload(secure, current["version"], grant=False))
    assert result.json()["channels"]["messenger"]["status"] == "revoked"
    denied = await client.post(ISSUE, json=payload(secure, result.json()["version"]))
    assert denied.status_code == 409


async def test_takeover_suppression_and_revocation_preserve_other_preferences(room):  # noqa: F811
    client, db, staff, secure, _ = room
    result = await client.post(HELP + "/preferences", json=choices(secure, sms=True))
    issued = await issue(client, payload(secure, result.json()["version"]))
    actor = await principal(db)
    row = await db.scalar(select(Conversation))
    row.handoff, row.owner_id = True, staff.id
    await db.commit()
    assert not await bind(db, actor, issued["code"])
    assert row.owner_id == staff.id and row.handoff and row.sms and not row.whatsapp
    current = (await client.get(ROOT)).json()
    result = await client.post(REVOKE, json=payload(secure, current["version"], grant=False))
    assert result.status_code == 200 and row.owner_id == staff.id
    assert row.handoff and row.sms and not row.whatsapp
    await record_opt_out(db, phone_e164="+12025550104")
    await db.commit()
    current = (await client.get(ROOT)).json()
    denied = await client.post(ISSUE, json=payload(secure, current["version"]))
    assert denied.status_code == 409


async def test_link_stops_on_changed_scope_or_file_submission(room):  # noqa: F811
    client, db, _, secure, _ = room
    grant = await issue(client, payload(secure))
    actor = await principal(db)
    draft = await db.scalar(select(state.Draft))
    email = draft.email
    draft.email = "changed@example.test"
    await db.flush()
    assert not await bind(db, actor, grant["code"])
    draft.email = email
    await db.flush()
    assert await bind(db, actor, grant["code"])
    assert await active(db, actor)
    draft.submitted_at = datetime.now(UTC)
    await db.commit()
    assert not await active(db, actor)
    current = (await client.get(ROOT)).json()
    result = await client.post(REVOKE, json=payload(secure, current["version"], grant=False))
    assert result.status_code == 200


def test_migration_retains_optout_and_receipt_after_file_delete():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0359_social_inbound.py"
    migration = runpy.run_path(str(path))
    assert migration["down_revision"] == "0358_google_spend"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        db.exec_driver_sql("CREATE TABLE concierge_conversations (intake_id CHAR(32) PRIMARY KEY)")
        migration["upgrade"]()
        migration["downgrade"]()
        migration["upgrade"]()
        for model in (SocialPrincipal, SocialReceipt, SocialPairing):
            actual = sa.inspect(db).get_columns(model.__tablename__)
            assert {c["name"] for c in actual} == set(model.__table__.columns.keys())
        file_id, now = uuid4(), datetime.now(UTC)
        db.execute(sa.text("INSERT INTO concierge_conversations VALUES (:id)"), {"id": file_id.hex})
        db.execute(
            SocialPrincipal.__table__.insert().values(
                key="a" * 64, channel="messenger", intake_id=file_id, suppressed=True
            )
        )
        db.execute(
            SocialReceipt.__table__.insert().values(
                reference="b" * 64,
                principal_key="a" * 64,
                channel="messenger",
                intake_id=file_id,
                occurred=now,
                received_at=now,
                updated_at=now,
                intent="stop",
                state="suppressed",
            )
        )
        db.execute(
            SocialPairing.__table__.insert().values(
                intake_id=file_id,
                channel="messenger",
                granted_at=now,
                expires_at=now,
                binding="c" * 64,
                disclosure="uf-social-v1",
                locale="en",
            )
        )
        db.exec_driver_sql("DELETE FROM concierge_conversations")
        assert db.execute(select(SocialPrincipal.intake_id, SocialPrincipal.suppressed)).one() == (
            None,
            True,
        )
        assert db.execute(select(SocialReceipt.intake_id)).one() == (None,)
        assert not db.execute(select(SocialPairing.intake_id)).first()
        with pytest.raises(RuntimeError, match="Preserve"):
            migration["downgrade"]()


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)
async def test_two_senders_cannot_consume_one_code(socket_dir, monkeypatch):  # noqa: F811
    """Exercise real row locks. Limit mocks to the already-tested file/coverage dependencies."""
    engine = create_async_engine(
        sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={
            "host": socket_dir,
            "port": 5432,
            "command_timeout": 12,
            "server_settings": {"lock_timeout": "8s"},
        },
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: KEY)
    monkeypatch.setattr(state, "deadline", AsyncMock(return_value=None))
    monkeypatch.setattr(social_link, "_eligible", AsyncMock(return_value=True))
    now = datetime.now(UTC)

    def schema(connection):
        tables = _prerequisites(connection)
        path = Path(__file__).resolve().parents[2] / "alembic/versions/0359_social_inbound.py"
        with Operations.context(MigrationContext.configure(connection)):
            runpy.run_path(str(path))["upgrade"]()
        return tables

    try:
        async with engine.begin() as connection:
            assert await connection.scalar(sa.text("SHOW listen_addresses")) == ""
            tables = await connection.run_sync(schema)
        file_id, _ = await _enroll(sessions, tables, now, "2025550101")
        async with sessions.begin() as db:
            args = SimpleNamespace(agree=True, channel="messenger", locale="en")
            linked = await state.file_for(db, file_id, lock=True)
            result = await social_link._issue(db, *linked, None, args, now)
        barrier = asyncio.Barrier(2)

        async def consume():
            async with sessions.begin() as db:
                sender = await principal(db)
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return await bind(db, sender, result["code"])

        assert sorted(await asyncio.gather(consume(), consume())) == [False, True]
        async with sessions.begin() as db:
            linked_actor = await db.scalars(
                select(SocialPrincipal.key).where(SocialPrincipal.intake_id == file_id)
            )
            assert len(linked_actor.all()) == 1
            events = await db.scalars(select(Event).where(Event.kind == "social_linked"))
            assert len(events.all()) == 1
            assert (await db.get(SocialPairing, (file_id, "messenger"))).code_digest is None
    finally:
        await engine.dispose()
