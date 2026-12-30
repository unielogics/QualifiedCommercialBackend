"""Offline fixture reports only. No advertising or provider access."""

import json
import runpy
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.enums import Role
from app.models.google_spend import GoogleSpendCache
from app.models.meta_spend import MetaAdsManagerDay, MetaSpendCache
from app.services import google_spend as service
from app.services.pilot_campaign_attribution import file_campaign
from app.tests.test_application_funnel import draft
from app.tests.test_ultraflex_offer import (
    SEARCH,
    database,  # noqa: F401
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import browser
from scripts import record_google_report as cli

BASE = "/api/v1/admin/ai-underwriter-leads"
GOOGLE = BASE + "/google-spend"
ACQ = BASE + "/acquisition"
DATES = dict(
    date_from="2025-03-08",
    date_to="2025-03-09",
    product="ultraflex",
    source="google_search",
    financials=True,
    compare=False,
)
STAMP = datetime(2025, 3, 9, 20, tzinfo=UTC)
CAMPAIGN = "90071992547409931234"


def measures(n):
    return dict(spend_cents=121 * n, clicks=n, impressions=5 * n)


def day(d, n=1):
    return dict(
        day=d,
        **measures(n + 2),
        search=measures(n),
        pmax=measures(2),
        mapped=[dict(content="core_en", campaign_id=CAMPAIGN, **measures(n))],
    )


def example():
    return dict(
        account_id="1234567890",
        timezone="America/New_York",
        currency="USD",
        observed_at_utc="2025-03-10T04:00:00Z",
        campaign_sha256="a" * 64,
        ad_sha256="b" * 64,
        days=[day("2025-03-08"), day("2025-03-09", 2), day("2025-03-10", 8)],
        **measures(17),
    )


def parse(data):
    return cli._validate(BytesIO(json.dumps(data).encode()))


def test_accept_closed_or_observed_day():
    data = example()
    assert len(parse(data).closed) == 2
    data["days"].pop()
    assert len(parse(data | measures(7)).closed) == 2
    for update in (
        {"account_id": 1234567890},
        {"account_id": "９" * 10},
        {"account_id": "0" * 10},
        {"timezone": "UTC"},
        {"currency": "CAD"},
        {"privacy": "private"},
        {"spend_cents": 1},
        {"clicks": "17"},
        {"clicks": 17.0},
        {"impressions": True},
        {"ad_sha256": "a" * 64},
        {"ad_sha256": "B" * 64},
        {"campaign_sha256": "b"},
        {"observed_at_utc": "2099-03-10T04:00:00Z"},
        {"observed_at_utc": "2025-03-11T04:00:00Z"},
        {"observed_at_utc": "2025-03-09T03:59:59Z"},
        {"observed_at_utc": "2025-03-10T04:00:00+00:00"},
        {"days": []},
        {"days": [day("2025-03-10", 5)]},
        {"days": [day("2025-03-08"), day("2025-03-08", 2)]},
        {"days": [day("2025-03-07"), day("2025-03-09", 2)]},
        {"days": list(reversed(data["days"]))},
    ):
        with pytest.raises(ValueError):
            parse(data | measures(7) | update)


@pytest.mark.parametrize(
    "bad",
    [
        {"spend_cents": 0},
        {"clicks": None},
        {"impressions": True},
        {"campaign_id": "01"},
        {"campaign_id": CAMPAIGN + "1"},
        {"campaign_id": "12"},
        {"campaign_id": 42},
        {"content": "core_es"},
        {"content": "asset_en"},
        {"ad_id": "787"},
        {"gclid": "private"},
    ],
)
def test_mapping_cannot_disagree_or_carry_unapproved_fields(bad):
    raw = example()
    raw["days"][0]["mapped"][0].update(bad)
    with pytest.raises(ValueError):
        parse(raw)


def test_invalid_or_uncertain_delivery():
    raw = example()
    raw["days"][0]["pmax"].update(clicks=0)
    with pytest.raises(ValueError):
        parse(raw)
    raw = example()
    raw["days"][1]["mapped"] = [raw["days"][0]["mapped"][0]] * 2
    with pytest.raises(ValueError):
        parse(raw)
    raw = example()
    raw["days"][2]["day"] = "2025-03-11"
    with pytest.raises(ValueError):
        parse(raw)
    raw = example()
    raw["days"][0]["mapped"][0]["clicks"] = 2**53
    with pytest.raises(ValueError):
        parse(raw)


def test_english_and_spanish_separate_and_no_provisional_or_pmax_rows():
    data = example()
    for item in data["days"]:
        item["mapped"] = [
            dict(content="core_en", campaign_id=CAMPAIGN, **measures(1)),
            dict(content="core_es", campaign_id="82", **measures(item["search"]["clicks"] - 1)),
        ]
    snapshot = parse(data).snapshot()
    assert snapshot.status == "ready" and snapshot.sources == ("google_search",)
    assert len(snapshot.rows) == 4
    assert {(key[2], key[3]) for _, _, _, key in snapshot.rows} == {
        ("core_en", CAMPAIGN),
        ("core_es", "82"),
    }
    assert sum(row.clicks for row in snapshot.rows.values()) == 3
    assert all(d.isoformat() <= DATES["date_to"] for d, _, _, _ in snapshot.rows)
    for item in data["days"]:
        item["mapped"][1]["campaign_id"] = CAMPAIGN
    with pytest.raises(ValueError):
        parse(data)


def test_account_only_never_implies_mapping_or_borrows_an_open_day():
    data = example()
    for item in data["days"][:-1]:
        item["mapped"] = []
    assert parse(data).snapshot().status == "unconfigured"
    data["days"][-1]["mapped"] = []
    assert parse(data).snapshot().status == "unconfigured"


def test_cli_input_private_and_dry_run_default(capsys, monkeypatch):
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(cli, "_record", write)
    data = json.dumps(example()).encode()
    assert cli.main([], BytesIO(data)) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "dry_run"}
    for payload in (
        b"",
        b'{"x":"private"}',
        b"{" + b'"account_id":"private",' + data[1:],
        data.replace(b'"core_en"', b"NaN"),
        b"x" * 4_000_001,
        b"\xff",
    ):
        assert cli.main(["--apply"], BytesIO(payload)) == 2
        result = capsys.readouterr()
        assert not result.out and "private" not in result.err
    assert cli.main(["--apply", "private"], BytesIO(data)) == 2
    assert "private" not in capsys.readouterr().err
    write.assert_not_called()
    assert cli.main(["--apply"], BytesIO(data)) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "saved"}
    write.return_value = False
    assert cli.main(["--apply"], BytesIO(data)) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "unchanged"}
    write.side_effect = ValueError("private")
    assert cli.main(["--apply"], BytesIO(data)) == 1
    assert "private" not in capsys.readouterr().err


def test_migration_is_additive_and_preserves_populated_evidence():
    migration = runpy.run_path("alembic/versions/0358_google_spend.py")
    with (
        sa.create_engine("sqlite://").begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        conn.execute(sa.text("create table legacy (n int)"))
        conn.execute(sa.text("insert into legacy values (1)"))
        migration["upgrade"]()
        migration["downgrade"]()
        migration["upgrade"]()
        conn.execute(
            sa.insert(GoogleSpendCache).values(
                id=1,
                account_id="0123456789",
                observed_at=STAMP,
                closed_through=STAMP.date(),
                evidence={},
            )
        )
        with pytest.raises(RuntimeError):
            migration["downgrade"]()
        assert conn.scalar(sa.text("select n from legacy")) == 1


async def store(db, raw):
    result = await service.save(db, parse(raw))
    await db.commit()
    return result


async def test_latest_report_only_idempotent_and_guarded(setup_offer):  # noqa: F811
    app, db, _, _, _ = setup_offer
    data = example()
    assert await store(db, data)
    assert not await store(db, data)
    later = data | dict(observed_at_utc="2025-03-10T19:30:00Z", ad_sha256="c" * 64)
    for invalid in (
        later | {"account_id": "3334445555"},
        later | {"days": later["days"][1:]} | measures(14),
        later | {"days": later["days"][:-1]} | measures(7),
        later | {"observed_at_utc": data["observed_at_utc"]},
        later | {"ad_sha256": data["ad_sha256"]},
    ):
        with pytest.raises(ValueError):
            await store(db, invalid)
        await db.rollback()
        assert (await db.get(GoogleSpendCache, 1)).evidence == data
    newer = later | {"days": [day("2025-03-08", 0), *later["days"][1:]]} | measures(16)
    assert await store(db, newer)
    with pytest.raises(ValueError):
        await store(db, data)
    await db.rollback()
    assert (await db.get(GoogleSpendCache, 1)).evidence == newer
    assert await db.get(MetaSpendCache, 1) is None
    assert not (await db.scalars(sa.select(MetaAdsManagerDay))).all()
    row = await db.get(GoogleSpendCache, 1)
    row.evidence = {"private": "invalid"}
    await db.commit()
    async with browser(app) as client:
        assert (await client.get(GOOGLE)).json() == {"status": "invalid", "report": None}
        assert (await client.get(ACQ, params=DATES)).json()["delivery"]["origin"] == "invalid"


async def seed(db, n=5, campaign=CAMPAIGN, verified=5):
    for i in range(n):
        tags = file_campaign(SEARCH | {"campaign_id": campaign, "ad_group_id": "5", "ad_id": "8"})
        row, _, intake = await draft(db, tags=tags)
        intake.created_at = STAMP
        row.sms_verified_at = STAMP if i < verified else None
        row.email_verified_at = STAMP + timedelta(days=1) if i < verified else None
    await db.commit()


async def test_roles_drillthrough_closed_only_and_scope(setup_offer):  # noqa: F811
    app, db, calls, settings, user = setup_offer
    async with browser(app) as client:
        for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.LENDER):
            user.role = role
            assert (await client.get(GOOGLE)).status_code == 403
        user.role = Role.SUPER_ADMIN
        assert (await client.get(GOOGLE)).json() == {"status": "unconfigured", "report": None}
        await store(db, example())
        await seed(db)
        user.role = Role.LOAN_EXEC
        r = await client.get(GOOGLE)
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        assert "Authorization" in r.headers["vary"]
        assert not any(
            s in r.text for s in ["private", "synthetic@", "account_id", "sha256", CAMPAIGN]
        )
        report = r.json()["report"]
        assert report["source"] == "google_ads"
        assert report["date_from"] == DATES["date_from"] and report["date_to"] == DATES["date_to"]
        assert report["days"] == [
            dict(day="2025-03-08", **measures(3)),
            dict(day="2025-03-09", **measures(4)),
        ]
        assert report["provisional"] == dict(day="2025-03-10", **measures(10))
        assert report["search_delivery"] == measures(3) and report["pmax_delivery"] == measures(4)
        assert all(report[field] == value for field, value in measures(7).items())
        assert report["search"] == dict(spend_cents=363, verified=5, cost_per_verified_usd=0.73)
        matched = (await client.get(ACQ, params=DATES)).json()
        assert matched["delivery"]["origin"] == "reviewed_snapshot"
        totals = matched["current"]["totals"]
        assert totals["spend_usd"] == 3.63 and totals["verified"] == 5 and totals["ad_clicks"] == 3
        assert all(
            a["metrics"]["spend_usd"] is None for a in matched["current"]["ads"] if a["ad_id"]
        )
        for query in (
            {"source": "all"},
            {"source": "facebook"},
            {"source": "google_pmax"},
            {"product": "offer"},
            {"product": "playbook"},
            {"date_to": "2025-03-10"},
        ):
            result = (await client.get(ACQ, params=DATES | query)).json()
            assert result["current"]["totals"]["spend_usd"] is None
        settings.acquisition_spend_csv = "invalid"
        assert (await client.get(GOOGLE)).json()["report"]["search"] is None
        assert (await client.get(ACQ, params=DATES)).json()["delivery"]["origin"] == "invalid"
    calls.assert_not_called()


@pytest.mark.parametrize(
    ("count", "verified", "visible"),
    [(0, 0, 0), (1, 1, None), (5, 1, None), (6, 5, None), (10, 5, 5)],
)
async def test_cpl_respects_hidden_verified_and_complement(setup_offer, count, verified, visible):  # noqa: F811
    app, db, _, _, _ = setup_offer
    await store(db, example())
    await seed(db, count, verified=verified)
    async with browser(app) as client:
        search = (await client.get(GOOGLE)).json()["report"]["search"]
        assert search["verified"] == visible
        assert search["cost_per_verified_usd"] == (0.73 if visible else None)
        totals = (await client.get(ACQ, params=DATES)).json()["current"]["totals"]
        assert totals["verified"] == visible


async def test_matched_subperiod_no_cost_for_unknown_days_or_ids(setup_offer):  # noqa: F811
    app, db, _, _, _ = setup_offer
    raw = example()
    raw["days"][0]["mapped"] = []
    await store(db, raw)
    async with browser(app) as client:
        assert (await client.get(GOOGLE)).json()["report"]["search"] is None
        assert (await client.get(ACQ, params=DATES)).json()["current"]["totals"][
            "spend_usd"
        ] is None
        narrow = DATES | {"date_from": DATES["date_to"]}
        assert (await client.get(ACQ, params=narrow)).json()["current"]["totals"][
            "spend_usd"
        ] == 2.42
        await seed(db, campaign="9000")
        assert (await client.get(ACQ, params=narrow)).json()["current"]["totals"][
            "spend_usd"
        ] is None
        await store(
            db, example() | dict(observed_at_utc="2025-03-10T04:10:00Z", ad_sha256="f" * 64)
        )
        assert (await client.get(GOOGLE)).json()["report"]["search"] is None
