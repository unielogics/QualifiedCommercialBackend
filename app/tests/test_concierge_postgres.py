"""Exercise reservation, cancellation and STOP with real competing PostgreSQL sessions.

Opt in on Linux with QC_TEST_PRIVATE_POSTGRES=1. Always initialize a disposable
cluster behind a private UNIX socket. Never consume a repository database URL.
"""

import asyncio
import os
import runpy
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.dealer_os.models import DealerSmsConsent
from app.models.concierge import Conversation, Event
from app.models.sms_opt_out import SmsOptOut
from app.services import ultraflex_verification
from app.services.ai.concierge_progress import Progress
from app.services.concierge import channels, desk, state, worker
from app.services.sms.optout import record_opt_out

pytestmark = pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)


@pytest.fixture
def socket_dir():
    # GitHub's Ubuntu runners include server binaries outside PATH.
    binaries = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    assert binaries, "Install PostgreSQL server binaries to run the private lock test"
    binaries_dir = binaries[-1].parent
    with tempfile.TemporaryDirectory(prefix="qc-pg-", dir="/tmp") as socket:
        data = Path(socket) / "data"
        subprocess.run(
            [
                binaries_dir / "initdb",
                "-D",
                data,
                "-U",
                "qc_test",
                "--no-locale",
                "--encoding=UTF8",
                "--auth-local=trust",
                "--auth-host=reject",
            ],
            check=True,
            timeout=30,
        )
        with (data / "postgresql.conf").open("a") as config:
            config.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{socket}'\n")
        ctl = [binaries_dir / "pg_ctl", "-D", data, "-w", "-t", "20"]
        subprocess.run([*ctl, "-l", Path(socket) / "server.log", "start"], check=True, timeout=30)
        try:
            yield socket
        finally:
            subprocess.run([*ctl, "-m", "fast", "stop"], check=True, timeout=30)


def _prerequisites(connection):
    # Only the two local tables under test get the real migration. Supply empty
    # stand-ins for unrelated models so the production ORM joins still execute.
    metadata = sa.MetaData()
    sa.Table("users", metadata, sa.Column("id", sa.Uuid, primary_key=True))
    for model, fields in (
        (state.Draft, None),
        (state.Intake, None),
        (DealerSmsConsent, None),
        (state.Client, {"id", "phone", "contact_permission"}),
        (state.Bucket, {"id", "archived_at"}),
        (state.DealerRepContact, {"id", "phone_e164"}),
        (
            state.ApplicationProfile,
            {"id", "intake_id", "primary_bucket_id", "client_id", "dealer_id"},
        ),
    ):
        sa.Table(
            model.__tablename__,
            metadata,
            *(
                sa.Column(c.name, c.type, primary_key=c.primary_key)
                for c in model.__table__.columns
                if not fields or c.name in fields
            ),
        )
    metadata.create_all(connection)
    SmsOptOut.__table__.create(connection)
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0344_uf_concierge.py"
    migration = runpy.run_path(str(path))
    tables = {Conversation.__tablename__, Event.__tablename__}
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert tables <= set(sa.inspect(connection).get_table_names())
        migration["downgrade"]()
        assert tables.isdisjoint(sa.inspect(connection).get_table_names())
        migration["upgrade"]()
    for model in (Conversation, Event):
        actual = sa.inspect(connection).get_columns(model.__tablename__)
        assert {c["name"] for c in actual} == set(model.__table__.columns.keys())
    return metadata.tables


async def _enroll(sessions, tables, now, phone):
    intake, client, profile, bucket, room = (uuid4() for _ in range(5))
    async with sessions.begin() as db:
        for model, values in (
            (state.Client, dict(id=client, phone=phone)),
            (state.Bucket, dict(id=bucket)),
            (
                state.Intake,
                dict(
                    id=intake,
                    client_id=client,
                    bucket_id=bucket,
                    bucket_upload_link_id=room,
                    phone=phone,
                ),
            ),
            (
                state.ApplicationProfile,
                dict(id=profile, intake_id=intake, client_id=client, primary_bucket_id=bucket),
            ),
            (
                state.Draft,
                dict(
                    id=uuid4(),
                    intake_id=intake,
                    profile_id=profile,
                    bucket_id=bucket,
                    phone=phone,
                    room_link_id=room,
                    pin_configured_at=now,
                    sms_verified_at=now,
                    expires_at=now + timedelta(days=1),
                ),
            ),
        ):
            await db.execute(tables[model.__tablename__].insert().values(**values))
        row = Conversation(
            intake_id=intake,
            recipient_key=state.key(phone),
            program=state.PROGRAM,
            locale="en",
            last_action="preferences",
            last_action_at=now,
        )
        db.add(row)
        await db.flush()
        await state.preferences(
            db, row, SimpleNamespace(sms=True, whatsapp=False, locale="en"), now
        )
        return intake, row.version


async def test_migration_and_competing_dispatches(socket_dir, monkeypatch):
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
    operator = SimpleNamespace(id=uuid4())
    fake = SimpleNamespace(
        route=AsyncMock(side_effect=lambda db, row, event, at: "sms" if row.sms else None),
        send=AsyncMock(return_value=channels.Outcome("accepted", "synthetic", "fixture-1")),
    )
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: b"synthetic")
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(concierge_enabled=True))
    monkeypatch.setattr(state, "Channels", lambda: fake)
    monkeypatch.setattr(state, "coverage", lambda rules, stamp: True)
    monkeypatch.setattr(
        state.agent_settings, "load_firm_communication_rules", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        worker.program,
        "project",
        AsyncMock(
            return_value=Progress(
                stage="banking",
                next_step="banking",
                completed=["pin"],
                missing=["banking"],
                status={"banking": "missing"},
                submitted=False,
                review=False,
                inactive=False,
            )
        ),
    )

    async def dispatch(ticket, pid=None):
        async with sessions.begin() as db:
            if pid:
                pid.set_result(await db.scalar(sa.select(sa.func.pg_backend_pid())))
            await worker.dispatch(db, ticket, now + timedelta(seconds=15), channels=fake)

    try:
        async with engine.begin() as connection:
            assert await connection.scalar(sa.text("SHOW listen_addresses")) == ""
            tables = await connection.run_sync(_prerequisites)
            await connection.execute(tables["users"].insert().values(id=operator.id))
        intake, _ = await _enroll(sessions, tables, now, "2025550101")
        async with sessions() as first:
            ticket = await worker.reserve(first, now)
            assert ticket and ticket[1] == intake
            # SKIP LOCKED must return immediately while another claim is open.
            async with sessions.begin() as second:
                assert not await worker.reserve(second, now)
            await first.rollback()
        async with sessions.begin() as db:
            assert await worker.reserve(db, now) == ticket
        # Two consumers handed the very same committed reservation.
        await asyncio.gather(dispatch(ticket), dispatch(ticket))
        fake.send.assert_awaited_once()
        async with sessions.begin() as db:
            assert (await db.get(Event, ticket[0])).state == "accepted"

        for intervention, phone in (("handoff", "2025550102"), ("stop", "2025550103")):
            intake, version = await _enroll(sessions, tables, now, phone)
            async with sessions.begin() as db:
                ticket = await worker.reserve(db, now)
                assert ticket and ticket[1] == intake
            async with asyncio.TaskGroup() as tasks:
                async with sessions.begin() as moderator:
                    if intervention == "handoff":
                        change = SimpleNamespace(action="handoff", version=version)
                        await desk.action(moderator, intake, operator, change, now)
                    else:
                        await record_opt_out(moderator, phone_e164="+1" + phone)
                    await moderator.flush()
                    pid = asyncio.get_running_loop().create_future()
                    tasks.create_task(dispatch(ticket, pid))
                    # Prove the worker is actually blocked before allowing the
                    # handoff or STOP to commit. No race based on elapsed sleeps.
                    async with asyncio.timeout(5):
                        waiting = await pid
                        while not await moderator.scalar(
                            sa.text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                            {"pid": waiting},
                        ):
                            await asyncio.sleep(0.01)
            async with sessions.begin() as db:
                assert (await db.get(Event, ticket[0])).state == "cancelled"
                row = await db.get(Conversation, intake)
                assert row.handoff and not row.accepted_at
                if intervention == "stop":
                    assert not row.sms and row.status == "suppressed"
            fake.send.assert_awaited_once()
    finally:
        await engine.dispose()
