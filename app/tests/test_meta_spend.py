"""Synthetic-only authorization, migration, aggregate and refresh tests."""

import importlib.util
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.enums import Role
from app.models.meta_spend import MetaSpendCache
from app.services import meta_delivery_reader as reader
from app.services import meta_spend as service
from app.tests.test_ultraflex_offer import database, setup_offer, staged_app  # noqa: F401
from app.tests.test_ultraflex_sessions import browser

PATH = "/api/v1/admin/ai-underwriter-leads/meta-spend"
ACCOUNT = "90071992547409917"
NOW = datetime(2025, 3, 10, 3, 30, tzinfo=UTC)
END = date(2025, 3, 8)


def settings(enabled=True):
    return SimpleNamespace(meta_ads_enabled=enabled, meta_ads_account_id=ACCOUNT,
                           meta_ads_api_version="v99.0", meta_ads_access_token=SecretStr("synthetic"))


def reported():
    return service.SpendReport(
        date_from=END, date_to=END, recorded_at=NOW, source="reported", spend_cents=123,
        campaigns=[service.Campaign(label="Synthetic", spend_cents=123)],
    )


def sample(day=END):
    return dict(day=day, campaign_id="91234567890123456", adset_id="22", ad_id="33",
                spend_cents=123, clicks=2, impressions=12)


def test_migrate_and_remove_only_new_table():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0351_meta_spend.py"
    spec = importlib.util.spec_from_file_location("meta_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as db:
        db.execute(sa.text("create table preexisting (x int)"))
        db.execute(sa.text("insert into preexisting values (9)"))
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        db.execute(MetaSpendCache.__table__.insert().values(id=1, account_id=ACCOUNT))
        assert db.scalar(sa.select(MetaSpendCache.account_id)) == ACCOUNT
        migration.downgrade()
        assert not sa.inspect(db).has_table("meta_spend_cache")
        assert db.scalar(sa.text("select x from preexisting")) == 9


async def test_auth_and_report_upgrade(setup_offer, monkeypatch):  # noqa: F811
    app, db, _, config, actor = setup_offer
    monkeypatch.setattr(service, "get_settings", lambda: settings(False))
    fetch = AsyncMock()
    monkeypatch.setattr(reader, "fetch_delivery", fetch)
    async with browser(app) as client:
        assert (await client.get(PATH)).json() == dict(
            automation="unconfigured", last_attempt_at=None, error=None, report=None)
        actor.role = Role.BROKER
        assert (await client.get(PATH)).status_code == 403
        actor.role = Role.SUPER_ADMIN
        actor.account_status = "suspended"
        assert (await client.get(PATH)).status_code == 403
        actor.account_status = "active"
        assert await service.save_import(db, ACCOUNT, reported())
        await db.commit()
        assert not await service.save_import(db, ACCOUNT, reported())
        await db.commit()
        actor.role = Role.LOAN_EXEC
        response = await client.get(PATH)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert ACCOUNT not in response.text
        report = response.json()["report"]
        assert report["source"] == "reported" and report["days"] == []
        assert report["spend_cents"] == 123 and report["clicks"] is None
        verified = service.aggregate(source="verified_csv", start=END, end=END, now=NOW,
                                     rows=[sample() | {"clicks": None}])
        assert await service.save_import(db, ACCOUNT, verified)
        await db.commit()
        assert not await service.save_import(db, ACCOUNT, verified)
        await db.commit()
        result = (await client.get(PATH)).json()["report"]
        assert result["source"] == "verified_csv"
        assert result["campaigns"][0]["campaign_id"] == sample()["campaign_id"]
        assert result["clicks"] is None and result["impressions"] == 12
        assert "ad_id" not in result and "adset_id" not in result
        with pytest.raises(ValueError):
            await service.save_import(db, ACCOUNT, reported())
        await db.rollback()
        config.meta_ads_account_id = "765"
        result = (await client.get(PATH)).json()
        assert result["error"] == "invalid_response" and result["report"] is None
    fetch.assert_not_awaited()


@pytest.mark.parametrize("extra", [
    {}, {"day": END + timedelta(days=1)}, {"ad_id": "0001"}, {"spend_cents": -5},
    {"day": END - timedelta(days=1), "adset_id": "55"},
    {"ad_id": "66", "campaign_id": "111"}, {"ad_id": "66", "clicks": None},
    {"ad_id": "66", "impressions": True}, {"ad_id": "66", "spend_cents": 1.0},
])
def test_inconsistent_delivery(extra):
    with pytest.raises(ValueError):
        service.aggregate(source="meta_api", start=END - timedelta(days=2), end=END,
                          now=NOW, rows=[sample(), sample() | extra])


async def test_refresh_once_retention_and_recovery(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(service, "SessionLocal", factory)
    config = settings(False)
    monkeypatch.setattr(service, "get_settings", lambda: config)
    fetch = AsyncMock(return_value=[sample()])
    monkeypatch.setattr(reader, "fetch_delivery", fetch)
    try:
        async with engine.begin() as tx:
            await tx.run_sync(MetaSpendCache.__table__.create)
        await service.refresh_meta()
        fetch.assert_not_called()
        config.meta_ads_enabled = True
        config.meta_ads_access_token = SecretStr("")
        await service.refresh_meta()
        fetch.assert_not_called()
        config.meta_ads_access_token = SecretStr("synthetic")
        await service._sync(config, NOW)
        await service._sync(config, NOW + timedelta(minutes=5))
        fetch.assert_awaited_once()
        assert fetch.await_args.kwargs["end"] == END
        assert fetch.await_args.kwargs["start"] == END - timedelta(days=89)
        async with factory() as db:
            stored = await db.get(MetaSpendCache, 1)
            assert stored.synced["spend_cents"] == 123
            assert len(stored.synced["days"]) == 1
            assert "synthetic" not in str(stored.synced)
            assert "ad_id" not in str(stored.synced)
        fetch.side_effect = reader.MetaAdsError("authorization")
        later = NOW + timedelta(days=1)
        await service._sync(config, later)
        await service._sync(config, later + timedelta(hours=2))
        assert fetch.await_count == 2
        async with factory() as db:
            result = await service.read_meta(db, config)
            assert result.error == "authorization" and result.automation == "attention"
            assert result.report.date_to == END
        fetch.side_effect = None
        fetch.return_value = [sample() | {"spend_cents": 777}]
        await service._sync(config, later + timedelta(hours=5))
        async with factory() as db:
            stored = await db.get(MetaSpendCache, 1)
            assert stored.error is None and stored.synced["spend_cents"] == 777
        fetch.side_effect = RuntimeError("synthetic private diagnostic")
        await service._sync(config, later + timedelta(days=2))
        async with factory() as db:
            stored = await db.get(MetaSpendCache, 1)
            assert stored.error == "unavailable" and stored.synced["spend_cents"] == 777
    finally:
        await engine.dispose()


async def test_cleared_account_stale_claim_and_repair(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(service, "SessionLocal", factory)
    config = settings()
    fetch = AsyncMock(return_value=[sample()])
    monkeypatch.setattr(reader, "fetch_delivery", fetch)
    try:
        async with engine.begin() as tx:
            await tx.run_sync(MetaSpendCache.__table__.create)
        await service._sync(config, NOW)
        async with factory.begin() as db:
            row = await db.get(MetaSpendCache, 1)
            row.attempted_at = datetime.now(UTC)
            row.attempt_id = "retry"
            assert (await service.read_meta(db, config)).error == "unavailable"
            row.imported = reported().model_dump(mode="json")
            config.meta_ads_account_id = ""
            config.meta_ads_enabled = False
            report = await service.read_meta(db, config)
            assert report.report.source == "reported" and report.last_attempt_at is None
            assert report.automation == "unconfigured"
            config = settings()
            row.synced = None
            row.attempted_at = datetime.now(UTC) - timedelta(minutes=11)
            assert (await service.read_meta(db, config)).error == "unavailable"
            row.synced = {"date_to": END.isoformat()}
            row.attempted_at = NOW - timedelta(hours=5)
            assert (await service.read_meta(db, config)).error == "invalid_response"
        await service._sync(config, NOW)
        assert fetch.await_count == 2
        async with factory() as db:
            assert (await service.read_meta(db, config)).report.source == "meta_api"
    finally:
        await engine.dispose()
