"""Synthetic, local-only review of signed-in daily account totals and the legacy read path."""

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import db as database_module
from app.enums import Role
from app.models.meta_spend import MetaAdsManagerDay, MetaSpendCache
from app.services import meta_ads_manager as manager
from app.services import meta_spend as spend
from app.tests.test_meta_spend import ACCOUNT, PATH, reported, sample
from app.tests.test_ultraflex_offer import database, setup_offer, staged_app  # noqa: F401
from app.tests.test_ultraflex_sessions import browser
from scripts import record_meta_report as cli

START = date(2025, 3, 8)
DAY = date(2025, 3, 9)
NOW = datetime(2025, 3, 10, 4, tzinfo=UTC)  # First instant after the short NY day.


def payload(day=DAY):
    return dict(
        account_id=ACCOUNT,
        day=day.isoformat(),
        currency="USD",
        timezone="America/New_York",
        account_spend_cents=211,
        ad_row_count=4,
        observed_at_utc=(day + timedelta(days=1)).isoformat() + "T12:00:00Z",
        campaigns=[
            dict(
                campaign_id=sample()["campaign_id"],
                spend_cents=211,
                ad_sum_cents=211,
                ad_row_count=2,
                ad_spend_missing_count=1,
                impressions=20,
                clicks_all=4,
            ),
            dict(
                campaign_id="998877",
                spend_cents=0,
                ad_sum_cents=0,
                ad_row_count=2,
                ad_spend_missing_count=2,
                impressions=None,
                clicks_all=None,
            ),
        ],
    )


def parse(data, *, now=NOW + timedelta(hours=9)):
    return cli._validate(
        BytesIO(json.dumps(data).encode()), reported=False, ads_manager=True, now=now
    )[1]


def verified():
    return spend.aggregate(
        source="verified_csv", start=START, end=START, rows=[sample(START)], now=NOW
    )


def test_boundaries_and_strict_ingestion():
    raw = payload() | {"observed_at_utc": "2025-03-10T04:00:00Z"}
    assert parse(raw, now=NOW).day == DAY
    with pytest.raises(ValueError):
        parse(raw, now=NOW - timedelta(seconds=1))
    for update in (
        {"day": "20250309"},
        {"day": "2025-03-10"},
        {"account_id": 12},
        {"account_id": "001"},
        {"day": 1741478400},
        {"currency": "EUR"},
        {"timezone": "UTC"},
        {"timezone": "US/Eastern"},
        {"observed_at_utc": "2025-03-10T03:59:59Z"},
        {"observed_at_utc": "2025-03-10T04:00:00+00:00"},
        {"observed_at_utc": "2025-03-10T20:00:00Z"},
        {"observed_at_utc": 1741579200},
        {"campaigns": []},
        {"ad_row_count": 1},
        {"account_spend_cents": 212},
        {"campaigns": [raw["campaigns"][0]] * 2, "account_spend_cents": 422},
        {"ad_id": "77"},
        {"campaign_name": "not allowed"},
        {"source": "meta_api"},
        {"ad_row_count": True},
        {"account_spend_cents": 211.0},
        {"rows": []},
    ):
        with pytest.raises(ValueError):
            parse(raw | update)


@pytest.mark.parametrize(
    "change",
    [
        {"campaign_id": "0"},
        {"campaign_id": "0001"},
        {"campaign_id": "８"},
        {"campaign_id": "4e2"},
        {"campaign_id": "1" * 21},
        {"campaign_id": 2},
        {"ad_row_count": False},
        {"ad_row_count": "2"},
        {"ad_sum_cents": 210},
        {"ad_spend_missing_count": 2},
        {"ad_spend_missing_count": -1},
        {"ad_spend_missing_count": 3},
        {"clicks_all": -1},
        {"impressions": False},
        {"impressions": 2**53},
        {"ad_id": "456"},
        {"url": "https://example.invalid"},
        {"spend_cents": None},
        {"clicks_all": "4"},
        {"adset_id": "77"},
    ],
)
def test_invalid_campaign_controls(change):
    data = payload()
    data["campaigns"][0].update(change)
    with pytest.raises(ValueError):
        parse(data)


def test_private_stdin_default_and_transaction(monkeypatch, capsys):
    db = MagicMock()
    db.__aenter__.return_value = db
    db.commit, db.rollback = AsyncMock(), AsyncMock()
    factory = MagicMock(return_value=db)
    monkeypatch.setattr(database_module, "SessionLocal", factory)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "save_day", save)
    raw = json.dumps(payload()).encode()
    assert cli.main(["--ads-manager"], stream=BytesIO(raw)) == 0
    assert json.loads(capsys.readouterr().out) == {"source": "ads_manager", "status": "dry_run"}
    for flags in (["--reported", "--ads-manager"], ["--verified-csv", "--ads-manager"]):
        assert cli.main(flags, stream=BytesIO(raw)) == 2
    duplicate = raw.replace(b'"day":', b'"day":"2025-03-09","day":')
    assert cli.main(["--ads-manager", "--apply"], stream=BytesIO(duplicate)) == 2
    factory.assert_not_called()
    for value, status in ((True, "saved"), (False, "unchanged")):
        save.return_value = value
        assert cli.main(["--ads-manager", "--apply"], stream=BytesIO(raw)) == 0
        assert json.loads(capsys.readouterr().out) == {"source": "ads_manager", "status": status}
    save.side_effect = RuntimeError("private evidence")
    assert cli.main(["--ads-manager", "--apply"], stream=BytesIO(raw)) == 1
    out, err = capsys.readouterr()
    assert not out and "private evidence" not in err and ACCOUNT not in err
    assert db.commit.await_count == 1 and db.rollback.await_count == 2


def test_isolated_migration_preserves_historical_and_appended_rows():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0354_meta_ads_manager_days.py"
    spec = importlib.util.spec_from_file_location("manager_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as db:
        MetaSpendCache.__table__.create(db)
        db.execute(MetaSpendCache.__table__.insert().values(id=1, account_id=ACCOUNT))
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        migration.downgrade()
        assert not sa.inspect(db).has_table("meta_ads_manager_days")
        assert db.scalar(sa.select(MetaSpendCache.account_id)) == ACCOUNT
        migration.upgrade()
        insert = MetaAdsManagerDay.__table__.insert().values(
            account_id=ACCOUNT, day=DAY, recorded_at=NOW, evidence=payload()
        )
        db.execute(insert)
        with pytest.raises(sa.exc.IntegrityError):
            db.execute(insert)
        with pytest.raises(RuntimeError):
            migration.downgrade()
        assert db.scalar(sa.select(MetaAdsManagerDay.evidence)) == payload()


async def test_dashboard_history_continuity_authorization_and_api_takeover(
    setup_offer, monkeypatch  # noqa: F811
):
    app, db, _, config, actor = setup_offer
    config.meta_ads_enabled = False
    config.meta_ads_account_id = ACCOUNT
    monkeypatch.setattr(manager, "get_settings", lambda: config)
    monkeypatch.setattr(spend, "get_settings", lambda: config)
    observation = parse(payload())

    async def append(data):
        return await manager.save_day(db, account_id=ACCOUNT, report=data)

    with pytest.raises(ValueError):
        await append(observation)  # No existing verified dataset.
    assert await spend.save_import(db, ACCOUNT, reported())
    await db.commit()
    with pytest.raises(ValueError):
        await append(observation)
    assert await spend.save_import(db, ACCOUNT, verified())
    await db.commit()
    async with browser(app) as client:
        initial = (await client.get(PATH)).json()["report"]
        assert initial["source"] == "verified_csv" and "ads_manager_from" not in initial
        row = await db.get(MetaSpendCache, 1)
        original = row.imported.copy()
        for day in (START, DAY + timedelta(days=1)):
            with pytest.raises(ValueError):
                await append(parse(payload(day), now=NOW + timedelta(days=3)))
        config.meta_ads_enabled = True
        with pytest.raises(ValueError):
            await append(observation)
        config.meta_ads_enabled = False
        config.meta_ads_account_id = "123"
        with pytest.raises(ValueError):
            await append(observation)
        config.meta_ads_account_id = ACCOUNT
        assert await append(observation)
        await db.commit()
        replay = payload()
        replay["campaigns"].reverse()
        replay["observed_at_utc"] = "2025-03-10T12:15:00Z"
        assert not await append(parse(replay))
        replay["campaigns"][1]["clicks_all"] = 8
        with pytest.raises(ValueError):
            await append(parse(replay))
        actor.role = Role.BROKER
        assert (await client.get(PATH)).status_code == 403
        actor.role = Role.LOAN_EXEC
        response = await client.get(PATH)
        assert "no-store" in response.headers["cache-control"]
        assert ACCOUNT not in response.text and "ad_row_count" not in response.text
        body = response.json()
        assert body["automation"] == "unconfigured" and body["error"] is None
        report = body["report"]
        assert report["source"] == "ads_manager" and report["ads_manager_from"] == DAY.isoformat()
        assert report["date_from"] == START.isoformat() and report["date_to"] == DAY.isoformat()
        assert report["clicks"] is None and report["impressions"] is None
        assert report["spend_cents"] == 334
        assert [r["spend_cents"] for r in report["days"]] == [123, 211]
        assert sorted(r["spend_cents"] for r in report["campaigns"]) == [0, 334]
        second = payload(DAY + timedelta(days=1))
        second["campaigns"][0].update(spend_cents=0, ad_sum_cents=0)
        second["account_spend_cents"] = 0
        assert await append(parse(second, now=NOW + timedelta(days=2)))
        await db.commit()
        assert (await client.get(PATH)).json()["report"]["days"][-1]["spend_cents"] == 0
        row = await db.get(MetaSpendCache, 1)
        assert row.imported == original and row.synced is None
        row.synced = spend.aggregate(
            source="meta_api",
            start=DAY - timedelta(days=88),
            end=DAY + timedelta(days=1),
            now=NOW + timedelta(days=3),
            rows=[sample(START)],
        ).model_dump(mode="json")
        await db.commit()
        body = (await client.get(PATH)).json()
        assert body["report"]["source"] == "meta_api" and body["report"]["spend_cents"] == 123
        assert "ads_manager_from" not in body["report"]
        with pytest.raises(ValueError):
            await append(parse(payload(DAY + timedelta(days=2)), now=NOW + timedelta(days=3)))
        assert row.imported == original
        row.synced = None
        item = await db.get(MetaAdsManagerDay, (ACCOUNT, DAY))
        item.evidence = {"invalid": "ignored"}
        await db.commit()
        body = (await client.get(PATH)).json()
        assert body["error"] == "invalid_response" and body["report"] == initial


def test_rolling_days_keep_complete_campaign_periods_only():
    rows = []
    now = NOW + timedelta(days=400)
    for i in range(367):
        day = DAY + timedelta(days=i)
        evidence = payload(day)
        evidence["campaigns"][1].update(clicks_all=0, impressions=0)
        rows.append(
            MetaAdsManagerDay(account_id=ACCOUNT, day=day, recorded_at=now, evidence=evidence)
        )
    full = manager._compose(verified(), rows[:365], now)
    assert len(full.days) == 366 and full.date_from == START
    assert full.spend_cents == 123 + 365 * 211 and full.clicks == 2 + 365 * 4
    rolling = manager._compose(verified(), rows[1:], now)
    assert rolling.date_from == rolling.ads_manager_from == DAY + timedelta(days=1)
    assert rolling.spend_cents == 366 * 211 and rolling.impressions == 366 * 20
    with pytest.raises(ValueError):
        manager._compose(verified(), [rows[0], rows[2]], now)
    with pytest.raises(ValueError):
        manager._compose(verified(), rows[1:3], now)
