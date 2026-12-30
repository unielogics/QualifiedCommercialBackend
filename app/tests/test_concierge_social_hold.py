"""Synthetic QC channel holds, private bells and competing worker transactions."""

import asyncio
import hmac
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import URL, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.concierge import SocialPrincipal, SocialReceipt
from app.models.notification import Notification
from app.services.concierge import social_hold as gate
from app.services.concierge import social_inbound
from app.tests.test_concierge_claude_alerts import case as case
from app.tests.test_concierge_postgres import socket_dir as socket_dir
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

NOW = datetime(2026, 12, 30, 17, tzinfo=UTC)


@pytest.mark.parametrize(
    "channel,other,locale,reason",
    [
        ("messenger", "instagram", "en", "restricted"),
        ("instagram", "messenger", "es", "limited"),
    ],
)
async def test_hold_survives_worker_restart_rotation_and_cleanup(
    db, case, monkeypatch, channel, other, locale, reason
):
    case.owner.ui_locale = locale
    actor = hmac.digest(b"fixture", f"sender:{channel}:100:200".encode(), "sha256").hex()
    db.add(SocialPrincipal(key=actor, channel=channel, suppressed=True))
    await db.commit()
    assert not await gate.blocked(db, channel)
    assert await gate.hold(db, channel, reason, NOW)
    await db.commit()

    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    monkeypatch.setattr(case.cfg, "concierge_social_enabled", True)
    monkeypatch.setattr(case.cfg, "concierge_social_key", SecretStr("rotated-fixture" * 3))
    monkeypatch.setattr(social_inbound, "SessionLocal", sessions)
    await social_inbound.recover()
    async with sessions.begin() as fresh:
        assert await gate.blocked(fresh, channel)
        assert not await gate.blocked(fresh, other)
        assert not await gate.hold(fresh, channel, "limited", NOW + timedelta(days=30))
        rows = list(await fresh.scalars(select(SocialPrincipal)))
        assert len(rows) == 2
        sender = await fresh.get(SocialPrincipal, actor)
        assert sender.suppressed and not sender.paused
        marker = next(item for item in rows if item.key != actor)
        assert marker.channel == channel and marker.paused and not marker.suppressed
        assert marker.intake_id is marker.linked_at is None
        assert marker.last_reply_at.replace(tzinfo=UTC) == NOW
        assert not await fresh.scalar(select(SocialReceipt))
        bell = (await fresh.scalars(select(Notification))).one()
        assert bell.recipient_user_id == case.owner.id
        assert bell.channels == ["in_app"] and channel.title() in bell.body
        assert ("en pausa" if locale == "es" else "on hold") in bell.body
        assert not bell.meta and not bell.deep_link
        assert actor not in bell.body and marker.key not in bell.body


async def test_only_native_channels_and_defined_reasons(db):
    for channel in ("whatsapp", "sms", None, {}, "MESSENGER"):
        assert await gate.blocked(db, channel)
        assert not await gate.hold(db, channel, "restricted", NOW)
    for reason in ("failed", "unknown", "403", None, []):
        assert not await gate.hold(db, "messenger", reason, NOW)
    assert not await db.scalar(select(SocialPrincipal))


@pytest.mark.parametrize("raises", [True, False])
async def test_failed_bell_cannot_undo_pause_or_retry_notification(db, monkeypatch, caplog, raises):
    async def unavailable(session, channel, *, hold):
        session.add(SocialPrincipal(key="b" * 64, channel=channel))
        await session.flush()
        if raises:
            raise RuntimeError("fictional-provider-detail")
        return False

    notify = AsyncMock(side_effect=unavailable)
    monkeypatch.setattr(gate.social_alerts, "notify", notify)
    assert await gate.hold(db, "messenger", "limited", NOW)
    await db.commit()
    assert not await gate.hold(db, "messenger", "restricted", NOW)
    notify.assert_awaited_once_with(db, "messenger", hold=True)
    assert not await db.get(SocialPrincipal, "b" * 64)
    assert await gate.blocked(db, "messenger")
    assert "fictional-provider-detail" not in caplog.text


async def test_caller_owns_rollback_and_read_refreshes_stale_identity(db, monkeypatch):
    monkeypatch.setattr(gate.social_alerts, "notify", AsyncMock(return_value=True))
    assert await gate.hold(db, "instagram", "restricted", NOW)
    await db.rollback()
    assert not await gate.blocked(db, "instagram")
    record = SocialPrincipal(key=gate._key("instagram"), channel="instagram", paused=False)
    db.add(record)
    await db.commit()
    async with async_sessionmaker(db.bind).begin() as writer:
        assert await gate.hold(writer, "instagram", "limited", NOW)
    assert not record.paused
    assert await gate.blocked(db, "instagram")


async def _compete(sessions, monkeypatch):
    notify = AsyncMock(return_value=True)
    native = AsyncMock(return_value="restricted")
    monkeypatch.setattr(gate.social_alerts, "notify", notify)
    start = asyncio.Barrier(2)

    async def dispatch(actor):
        async with sessions.begin() as worker:
            assert not await gate.blocked(worker, "messenger")
            await asyncio.wait_for(start.wait(), timeout=5)
            if await gate.blocked(worker, "messenger", lock=True):
                return False
            # Both workers passed the early read. Only one can reach native I/O.
            result = await native(actor)
            assert await gate.hold(worker, "messenger", result, NOW)
            return True

    assert sorted(await asyncio.gather(dispatch("a"), dispatch("b"))) == [False, True]
    native.assert_awaited_once()
    notify.assert_awaited_once()
    async with sessions.begin() as reader:
        assert await gate.blocked(reader, "messenger")
        assert not await gate.blocked(reader, "instagram", lock=True)


async def test_two_workers_serialize_absent_control(db, monkeypatch):
    await _compete(async_sessionmaker(db.bind), monkeypatch)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)
async def test_private_postgres_channel_lock(socket_dir, monkeypatch):
    engine = create_async_engine(
        URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={"host": socket_dir, "port": 5432, "command_timeout": 12},
    )
    try:
        async with engine.begin() as connection:
            assert await connection.scalar(text("SHOW listen_addresses")) == ""
            await connection.execute(
                text("CREATE TABLE concierge_conversations (intake_id UUID PRIMARY KEY)")
            )
            await connection.run_sync(SocialPrincipal.__table__.create)
        await _compete(async_sessionmaker(engine), monkeypatch)
    finally:
        await engine.dispose()
