"""Synthetic account grants, ledger recovery and private owner notifications."""

import asyncio
import os
import runpy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.concierge import ClaudeCycle
from app.models.notification import Notification
from app.models.whatsapp_credit import WhatsAppCreditAllocation as Ledger
from app.models.whatsapp_credit import WhatsAppCreditAttempt as Attempt
from app.services.concierge import whatsapp_allocation as credit
from app.services.concierge.whatsapp_budget import WorkerIdentity
from app.tests.test_concierge_claude_alerts import case as case
from app.tests.test_concierge_claude_budget import END, NOW, SECOND
from app.tests.test_concierge_claude_identity import IDS
from app.tests.test_concierge_postgres import socket_dir as socket_dir
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

DAY = timedelta(days=1)
CENT = 10_000
WORKER = WorkerIdentity(IDS["organization_id"], IDS["workspace_id"], END + DAY, "a" * 64)
P = credit.Allocation(
    allocation_id=uuid4(),
    organization_id=WORKER.organization_id,
    workspace_id=WORKER.workspace_id,
    credential_id=WORKER.credential_id,
    credential_expires_at=WORKER.expires_at,
    observed_at=NOW,
    expires_at=END,
    daily_limit_micros=CENT,
    total_limit_micros=2 * CENT,
    max_remaining_micros=20_000_000 + CENT,
    max_expires_at=END,
    prepaid_baseline_micros=5 * CENT,
    prepaid_remaining_micros=CENT + 1,
    top_up_id=uuid4(),
    provider_cutoff=True,
    exclusive_funds=False,
    max_first=True,
    auto_reload=False,
    postpaid=False,
)
A, B, C = "1" * 64, "2" * 64, "3" * 64


@pytest.fixture(autouse=True)
def restricted(case, monkeypatch):
    monkeypatch.setattr(case.cfg, "concierge_bedrock", False)
    monkeypatch.setattr(case.cfg, "concierge_claude_api_key", SecretStr(""))


async def _reserve(db, at=NOW, p=P, ref=A):
    result = await credit.reserve(db, at, p, worker=WORKER, reference=ref)
    await db.commit()
    return result


async def _dispatch(db, at=NOW, p=P, ref=A):
    result = await credit.begin_dispatch(db, at, p, worker=WORKER, reference=ref)
    await db.commit()
    return result


async def test_no_auto_install_no_account_defaults_no_credential_drift(db, case, monkeypatch):
    assert not await _reserve(db)
    for changes in (
        {"postpaid": True},
        {"postpaid": 0},
        {"auto_reload": True},
        {"exclusive_funds": None},
        {"provider_cutoff": 1},
        {"provider_cutoff": False},
        {"max_first": False},
        {"observed_at": NOW - 61 * SECOND},
        {"observed_at": NOW + SECOND},
        {"observed_at": NOW.replace(tzinfo=None)},
        {"expires_at": NOW + 15 * SECOND},
        {"max_expires_at": END - SECOND},
        {"credential_expires_at": END - SECOND},
        {"allocation_id": UUID(int=0)},
        {"top_up_id": None},
        {"daily_limit_micros": True},
        {"total_limit_micros": 1_000_000_000},
        {"max_remaining_micros": 100_000_001},
        {"prepaid_remaining_micros": -1},
        {"prepaid_baseline_micros": CENT},
    ):
        assert not await credit.install(db, NOW, replace(P, **changes), worker=WORKER)
    assert not await db.scalar(sa.select(Ledger))
    assert await credit.install(db, NOW, P, worker=WORKER)
    await db.commit()
    for worker in (
        None,
        replace(WORKER, workspace_id="other"),
        replace(WORKER, organization_id="other"),
        replace(WORKER, credential_id="b" * 64),
        replace(WORKER, credential_id=""),
        replace(WORKER, expires_at=END),
    ):
        assert not await credit.reserve(db, NOW, P, worker=worker, reference=A)
    for name, value in {
        "concierge_enabled": False,
        "lead_response_enabled": False,
        "concierge_bedrock": True,
        "concierge_claude_api_key": SecretStr("unused"),
    }.items():
        with monkeypatch.context() as patch:
            patch.setattr(case.cfg, name, value)
            assert not await _reserve(db)
    assert not await _reserve(db, ref="synthetic message")
    assert not await _reserve(db, p=replace(P, total_limit_micros=3 * CENT))
    assert not await _reserve(db, p=replace(P, exclusive_funds=True))
    assert not await _reserve(db, at=END - 15 * SECOND)
    assert await credit.maintain(db, NOW + DAY, P, worker=WORKER)
    assert not await db.scalar(sa.select(Attempt))
    assert not await db.scalar(sa.select(ClaudeCycle))
    assert P.organization_id not in repr(P)
    assert P.credential_id not in repr(vars(await db.get(Ledger, P.allocation_id)))


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_exact_twenty_percent_owner_only_bells_without_stopping(db, case, locale):
    case.owner.ui_locale = locale
    await db.commit()
    assert await credit.install(db, NOW, P, worker=WORKER)
    assert await _reserve(db)
    assert await _dispatch(db)
    assert not await db.scalar(sa.select(Notification))
    assert await credit.settle(db, NOW, CENT, "ok", reference=A)
    await db.commit()
    assert len((await db.scalars(sa.select(Notification))).all()) == 1
    assert await credit.reconcile(
        db,
        NOW + SECOND,
        P,
        worker=WORKER,
        observed_at=NOW + SECOND,
        max_remaining_micros=19_000_000,
        prepaid_remaining_micros=CENT,
    )
    await db.commit()
    assert not await _reserve(db, ref=B)
    for _ in range(2):
        assert await credit.maintain(db, NOW + DAY, P, worker=WORKER)
        await db.commit()
    assert await _reserve(db, NOW + DAY, ref=B)
    rows = list(await db.scalars(sa.select(Notification)))
    assert len(rows) == case.signal.call_count == 2
    assert any("Max" in r.title for r in rows)
    assert any(("prepagados" if locale == "es" else "prepaid") in r.title for r in rows)
    for row in rows:
        assert row.recipient_user_id == case.owner.id
        assert row.priority == "high" and "20%" in row.body
        assert ("saldo compartido" if locale == "es" else "shared balance") in row.body
        assert row.channels == ["in_app"] and not row.pushed_at and not row.emailed_at
        assert not row.target_id and not row.meta
        assert WORKER.credential_id not in row.body


async def test_prepaid_only_bell_retries_no_fallback_and_no_debit_while_idle(db, case):
    case.pref.new_leads = False
    await db.commit()
    p = replace(
        P,
        max_remaining_micros=0,
        max_expires_at=None,
        prepaid_baseline_micros=10 * CENT,
        prepaid_remaining_micros=2 * CENT,
    )
    assert await credit.install(db, NOW, p, worker=WORKER)
    await db.commit()
    case.pref.new_leads = True
    await db.commit()
    assert await credit.maintain(db, NOW + 59 * SECOND, p, worker=WORKER)
    assert not await db.scalar(sa.select(Notification))
    assert await credit.maintain(db, NOW + 60 * SECOND, p, worker=WORKER)
    await db.commit()
    assert await credit.maintain(db, NOW + DAY, p, worker=WORKER)
    rows = list(await db.scalars(sa.select(Notification)))
    assert len(rows) == 1 and rows[0].recipient_user_id == case.owner.id
    assert not await db.scalar(sa.select(Attempt))
    assert await _reserve(db, NOW + DAY, p)
    assert await _dispatch(db, NOW + DAY, p)
    assert await credit.settle(db, NOW + DAY, CENT, "ok", reference=A)
    assert (await db.get(Ledger, p.allocation_id)).prepaid_remaining_micros == CENT


async def test_max_only_no_duplicate_legacy_alert(db):
    p = replace(
        P,
        max_remaining_micros=2 * CENT,
        prepaid_remaining_micros=0,
        prepaid_baseline_micros=0,
        top_up_id=None,
    )
    db.add(ClaudeCycle(ends_at=END, opening_micros=1, notices="50,80"))
    await db.commit()
    assert await credit.install(db, NOW, p, worker=WORKER)
    assert await credit.maintain(db, NOW + DAY, p, worker=WORKER)
    assert not await db.scalar(sa.select(Notification))
    assert (await db.get(Ledger, p.allocation_id)).max_warned


async def test_new_observation_cuts_off_pending_dispatch_without_replenishing(db):
    assert await credit.install(db, NOW, P, worker=WORKER)
    assert await _reserve(db)
    for age in (-1, 0, 1, 2, 3):
        now = NOW + 5 * SECOND
        assert await credit.reconcile(
            db,
            now,
            P,
            worker=WORKER,
            observed_at=NOW + age * SECOND,
            max_remaining_micros=0 if age == 1 else P.max_remaining_micros,
            prepaid_remaining_micros=CENT - 1 if age == 1 else P.prepaid_remaining_micros,
        ) is (age > 0)
    for stamp in (NOW + 10 * SECOND, NOW + 101 * SECOND, NOW.replace(tzinfo=None)):
        assert not await credit.reconcile(
            db,
            NOW + 100 * SECOND,
            P,
            worker=WORKER,
            observed_at=stamp,
            max_remaining_micros=0,
            prepaid_remaining_micros=0,
        )
    assert not await _dispatch(db, NOW + 10 * SECOND)
    assert not await credit.settle(db, NOW + 10 * SECOND, None, "uncertain", reference=A)
    assert await credit.settle(db, NOW + 10 * SECOND, 0, "fallback", reference=A)
    assert not await _reserve(db, NOW + DAY, ref=B)
    assert (await db.get(Attempt, A)).status == "cancelled"


async def test_crash_holds_dispatch_once_unknown_cost_daily_and_aggregate(db):
    assert await credit.install(db, NOW, P, worker=WORKER)
    assert await _reserve(db)
    assert not await _reserve(db)
    assert not await _reserve(db, ref=B)
    assert await _dispatch(db)
    db.expunge_all()
    assert not await _dispatch(db)
    assert not await _reserve(db, NOW + DAY)
    assert await credit.settle(db, NOW + DAY, None, "uncertain", reference=A)
    assert not await credit.settle(db, NOW + DAY, 0, "limited", reference=A)
    assert (await db.get(Attempt, A)).amount_micros == CENT
    assert not await _reserve(db, NOW + DAY + 59 * SECOND, ref=B)
    assert await _reserve(db, NOW + DAY + 60 * SECOND, ref=B)
    assert not await _reserve(db, NOW + 2 * DAY, ref=C)


@pytest.mark.parametrize("status,cost", [("invalid_auth", 0), ("exhausted", 0), ("ok", CENT + 1)])
async def test_auth_overrun_and_exhaustion_latch_across_restarts(db, status, cost):
    assert await credit.install(db, NOW, P, worker=WORKER)
    assert await _reserve(db)
    assert await _dispatch(db)
    assert await credit.settle(db, NOW, cost, status, reference=A)
    await db.commit()
    db.expunge_all()
    assert not await _reserve(db, NOW + DAY, ref=B)
    assert (await db.get(Ledger, P.allocation_id)).stopped


async def test_new_day_does_not_reset_old_authorization_or_reference(db):
    p = replace(P, expires_at=NOW + 120 * SECOND)
    assert await credit.install(db, NOW, p, worker=WORKER)
    assert await _reserve(db, p=p)
    assert await _dispatch(db, p=p)
    assert not await credit.install(
        db,
        NOW,
        replace(P, allocation_id=uuid4(), max_expires_at=END + DAY, top_up_id=uuid4()),
        worker=WORKER,
    )
    after = NOW + 121 * SECOND
    new = replace(
        P, allocation_id=uuid4(), observed_at=after, max_expires_at=END + DAY, top_up_id=uuid4()
    )
    for reused in (
        replace(new, allocation_id=p.allocation_id),
        replace(new, top_up_id=p.top_up_id),
        replace(new, max_expires_at=p.max_expires_at),
    ):
        assert not await credit.install(db, after, reused, worker=WORKER)
    assert await credit.install(db, after, new, worker=WORKER)
    assert not await _reserve(db, after, new, B)
    assert await credit.settle(db, after, CENT, "ok", reference=A)
    assert not await _reserve(db, NOW + DAY, new, A)
    assert await _reserve(db, NOW + DAY, new, B)
    assert not await _dispatch(db, NOW + DAY + 120 * SECOND, new, B)
    assert await credit.settle(db, NOW + DAY + 120 * SECOND, 0, "fallback", reference=B)
    assert not await _reserve(db, NOW + DAY + 121 * SECOND, new, B)


async def _race(engine):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        assert await credit.install(session, NOW, P, worker=WORKER)

    async def run(fn, ref):
        async with sessions.begin() as session:
            return await fn(session, NOW, P, worker=WORKER, reference=ref)

    a, b = await asyncio.gather(run(credit.reserve, A), run(credit.reserve, B))
    assert a != b
    ref = A if a else B
    dispatches = await asyncio.gather(
        run(credit.begin_dispatch, ref), run(credit.begin_dispatch, ref)
    )
    assert sum(dispatches) == 1

    async def finish():
        async with sessions.begin() as session:
            return await credit.settle(session, NOW, 500, "ok", reference=ref)

    assert sum(await asyncio.gather(finish(), finish())) == 1
    async with sessions.begin() as session:
        assert (
            await session.get(Ledger, P.allocation_id)
        ).max_remaining_micros == P.max_remaining_micros - 500


async def test_competing_workers_share_one_authorization(db):
    await _race(db.bind)


def _migration(connection):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0360_wa_credit.py"
    migration = runpy.run_path(str(path))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        migration["downgrade"]()
        assert not sa.inspect(connection).get_table_names()
        migration["upgrade"]()
        for model in (Ledger, Attempt):
            columns = sa.inspect(connection).get_columns(model.__tablename__)
            assert {c["name"]: c["nullable"] for c in columns} == {
                c.name: c.nullable for c in model.__table__.columns
            }


def test_migration_does_not_erase_holds():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _migration(conn)
        conn.execute(
            Ledger.__table__.insert().values(
                id=uuid4(),
                policy_hash="b" * 64,
                observed_at=NOW,
                expires_at=END,
                daily_limit_micros=CENT,
                total_limit_micros=CENT,
                max_remaining_micros=CENT,
                prepaid_remaining_micros=0,
                prepaid_baseline_micros=0,
            )
        )
        path = Path(__file__).resolve().parents[2] / "alembic/versions/0360_wa_credit.py"
        with (
            Operations.context(MigrationContext.configure(conn)),
            pytest.raises(RuntimeError, match="Retain"),
        ):
            runpy.run_path(str(path))["downgrade"]()


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private Linux socket only"
)
async def test_postgresql_migration_and_competing_workers(socket_dir):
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
            await conn.run_sync(_migration)
        await _race(engine)
    finally:
        await engine.dispose()
