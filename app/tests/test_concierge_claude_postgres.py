"""Reversible 0351 schema and competing holds on a disposable socket-only cluster."""

import asyncio
import os
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.concierge import ClaudeAttempt, ClaudeCycle
from app.services.concierge import claude_budget as budget
from app.tests.test_concierge_postgres import socket_dir as socket_dir


def _migrate(connection):
    # Only the foreign key target is needed. Existing events must survive both
    # directions and must never be backfilled into billable work.
    events = sa.Table("concierge_events", sa.MetaData(), sa.Column("id", sa.Uuid, primary_key=True))
    events.create(connection)
    existing = uuid4()
    connection.execute(events.insert().values(id=existing))
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0351_concierge_claude.py"
    migration = runpy.run_path(str(path))
    assert migration["down_revision"] == "0350_loan_wire_reports"
    tables = {ClaudeCycle.__tablename__, ClaudeAttempt.__tablename__}
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert tables <= set(sa.inspect(connection).get_table_names())
        migration["downgrade"]()
        assert tables.isdisjoint(sa.inspect(connection).get_table_names())
        migration["upgrade"]()
    assert connection.scalar(sa.select(events.c.id)) == existing
    inspector = sa.inspect(connection)
    for model in (ClaudeCycle, ClaudeAttempt):
        table = model.__table__
        assert {c["name"] for c in inspector.get_columns(table.name)} == set(table.columns.keys())
        assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 0
    indexes = {
        idx["name"]: idx["column_names"]
        for idx in inspector.get_indexes(ClaudeAttempt.__tablename__)
    }
    assert indexes["ix_claude_recover"] == ["status", "started_at"]

    # The primary key enforces one attempt independently of the queue's row locks.
    now = datetime.now(UTC)
    attempts = ClaudeAttempt.__table__
    insert = attempts.insert().values(
        event_id=existing, ends_at=now + timedelta(days=1), started_at=now, status="reserved"
    )
    connection.execute(insert)
    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
        connection.execute(insert)
    connection.execute(events.delete().where(events.c.id == existing))
    assert connection.scalar(sa.select(sa.func.count()).select_from(attempts)) == 0


def test_reversible_migration_without_providers():
    with sa.create_engine("sqlite://").begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        _migrate(connection)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)
async def test_postgres_migration_and_competing_last_cent(socket_dir, monkeypatch):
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
    now = datetime.now(UTC)
    end = now + timedelta(days=1)
    opening = budget.CAP_MICROS - budget.RESERVE_MICROS
    monkeypatch.setattr(budget, "_grant", lambda **kwargs: (end, opening, True))
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(budget.claude_alerts, "notify", notify)

    async def compete(pid):
        async with sessions.begin() as db:
            pid.set_result(await db.scalar(sa.select(sa.func.pg_backend_pid())))
            return await budget.reserve(db, now)

    try:
        async with engine.begin() as connection:
            assert await connection.scalar(sa.text("SHOW listen_addresses")) == ""
            await connection.run_sync(_migrate)

        # Exercise both the first-cycle advisory lock and the existing row lock.
        for cost, status in ((0, "fallback"), (None, "uncertain")):
            async with asyncio.TaskGroup() as tasks:
                async with sessions.begin() as winner:
                    assert await budget.reserve(winner, now)
                    await winner.flush()
                    pid = asyncio.get_running_loop().create_future()
                    contender = tasks.create_task(compete(pid))
                    # Verify the second backend is waiting for this exact transaction.
                    async with asyncio.timeout(5):
                        waiting = await pid
                        while not await winner.scalar(
                            sa.text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                            {"pid": waiting},
                        ):
                            await asyncio.sleep(0.01)
            assert contender.result() is False
            async with sessions.begin() as db:
                snapshot = await budget.health(db, now)
                assert snapshot["state"] == "busy"
                assert snapshot["held_micros"] == budget.RESERVE_MICROS
                assert snapshot["remaining_micros"] == 0
                await budget.settle(db, now, cost, status)

        async with sessions.begin() as db:
            assert not await budget.reserve(db, now)
            row = (await db.scalars(sa.select(ClaudeCycle))).one()
            assert row.held_micros == 0
            assert row.opening_micros + row.used_micros == budget.CAP_MICROS
            assert row.stop_reason == "budget"
        assert [call.args[1] for call in notify.await_args_list] == ["90", "budget"]
    finally:
        await engine.dispose()
