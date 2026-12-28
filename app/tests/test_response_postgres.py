"""Real locks and reversible schema in CI's private, temporary UNIX-socket cluster."""

import asyncio
import os
import runpy
from datetime import UTC, datetime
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

from app.enums import Role
from app.models.concierge import ResponseAlert, ResponseEvent, ResponseLead
from app.services import ultraflex_verification
from app.services.concierge import response, state
from app.tests.test_concierge_postgres import _enroll, _prerequisites
from app.tests.test_concierge_postgres import socket_dir as socket_dir


def cycle(connection):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0346_lead_response.py"
    migration = runpy.run_path(str(path))
    tables = {ResponseLead.__tablename__, ResponseAlert.__tablename__, ResponseEvent.__tablename__}
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert tables <= set(sa.inspect(connection).get_table_names())
        migration["downgrade"]()
        assert tables.isdisjoint(sa.inspect(connection).get_table_names())
        migration["upgrade"]()
    for model in (ResponseLead, ResponseEvent, ResponseAlert):
        assert {c["name"] for c in sa.inspect(connection).get_columns(model.__tablename__)} == set(
            model.__table__.columns.keys()
        )


def test_schema_reversible():
    with sa.create_engine("sqlite://").begin() as connection:
        cycle(connection)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)
async def test_two_staff_one_winner_and_competing_first_events(socket_dir, monkeypatch):
    engine = create_async_engine(
        sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={
            "host": socket_dir,
            "port": 5432,
            "command_timeout": 15,
            "server_settings": {"lock_timeout": "8s"},
        },
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: b"synthetic")
    monkeypatch.setattr(response, "enabled", lambda: True)
    monkeypatch.setattr(response.alerts, "enqueue", AsyncMock())
    monkeypatch.setattr(
        state.agent_settings, "load_firm_communication_rules", AsyncMock(return_value={})
    )
    monkeypatch.setattr(state, "coverage", lambda *args: True)
    users = [SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN) for _ in range(2)]
    now = datetime.now(UTC)
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(sa.text("SHOW listen_addresses")) == ""
            tables = await conn.run_sync(_prerequisites)
            await conn.execute(sa.text("CREATE TABLE notifications (id uuid PRIMARY KEY)"))
            await conn.run_sync(cycle)
            await conn.execute(tables["users"].insert(), [{"id": u.id} for u in users])
        id_, _ = await _enroll(sessions, tables, now, "2025550118")

        async def arrive():
            async with sessions.begin() as db:
                intake = await db.get(state.Intake, id_)
                await response.ingest(
                    db, intake, kind="inbound", reference="synthetic-event", now=now
                )

        await asyncio.gather(arrive(), arrive())
        async with sessions.begin() as db:
            assert await db.scalar(sa.select(sa.func.count()).select_from(ResponseEvent)) == 1
            lead = await db.get(ResponseLead, id_)
            claim = SimpleNamespace(action="claim", version=lead.version)

        async def compete(user):
            try:
                async with sessions.begin() as db:
                    await response.action(db, id_, user, claim, now)
                return 200
            except HTTPException as exc:
                return exc.status_code

        assert sorted(await asyncio.gather(*(compete(user) for user in users))) == [200, 409]
        async with sessions.begin() as db:
            lead = await db.get(ResponseLead, id_)
            assert lead.owner_id in {u.id for u in users}
            assert lead.acknowledged_at == now and not lead.attempted_at
            assert (await db.get(response.Conversation, id_)).owner_id == lead.owner_id
    finally:
        await engine.dispose()
