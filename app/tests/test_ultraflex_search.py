"""Synthetic HTTP tests only. No browser, provider or live file access."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.enums import Role
from app.models.activity import Activity
from app.models.ultraflex_search import SearchDay, SearchWindow
from app.routers import ultraflex_offer as api
from app.services.ultraflex_search import expire, oldest_day, receipt, record
from app.tests.test_ultraflex_offer import (
    GOOGLE,
    META,
    RELAY,
    SEARCH,
    VISITS,
    database,  # noqa: F401
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import browser

EVENTS = "/api/v1/public/ultraflex/search-events"
REPORT = "/api/v1/admin/ai-underwriter-leads/ultraflex-search"
TAGS = SEARCH | {"campaign_id": "90071992547409931234", "ad_group_id": "3", "ad_id": "4"}
today = datetime.now(UTC).astimezone(ZoneInfo("America/New_York")).date().isoformat()
RANGE = {"date_from": today, "date_to": today}


@pytest.fixture(autouse=True)
def reset_search_meter():
    api._search_recent.clear()


async def test_manager_only_stable_empty_period(setup_offer):  # noqa: F811
    app, _, _, _, actor = setup_offer
    async with browser(app) as client:
        for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.LENDER):
            actor.role = role
            assert (await client.get(REPORT, params=RANGE)).status_code == 403
        actor.role = Role.SUPER_ADMIN
        result = await client.get(REPORT, params=RANGE)
        assert result.status_code == 200
        assert result.json()["rows"] == [] and result.json()["groups_hidden"] is False
        assert (await client.get(REPORT, params=RANGE | {"timezone": "UTC"})).status_code == 422
        assert (
            await client.get(REPORT, params=RANGE | {"date_from": "2020-01-01"})
        ).status_code == 422


def entry():
    return dict(
        visit_id=str(uuid4()),
        stage="visit",
        consent=True,
        locale="en",
        page="direct",
        device="compact",
        campaign_attribution=TAGS,
    )


def stage(event, name):
    return dict(visit_id=event["visit_id"], stage=name, consent=True)


@pytest.mark.parametrize(
    "page", ["direct", "loan_basics", "application_checklist", "approval_readiness"]
)
async def test_entry_and_stages_are_separate_and_idempotent(setup_offer, page):  # noqa: F811
    app, db, deliveries, _, actor = setup_offer
    actor.role = Role.LOAN_EXEC
    async with browser(app) as client:
        for _ in range(5):
            first = entry() | {
                "page": page,
                "campaign_attribution": TAGS | {"utm_content": "core_es"},
            }
            for payload in (
                stage(first, "apply"),
                first,
                first | {"locale": "es", "campaign_attribution": TAGS},
                stage(first, "apply"),
                stage(first, "amount"),
                stage(first, "init"),
                stage(first, "contact"),
            ):
                response = await client.post(EVENTS, json=payload)
                assert response.status_code == 204 and not response.content
                assert "no-store" in response.headers["cache-control"] and not response.cookies
        response = await client.get(REPORT, params=RANGE)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert response.headers["vary"] == "Authorization"
        (row,) = response.json()["rows"]
        assert row == dict(
            content="core_es",
            page=page,
            locale="en",
            device="compact",
            campaign_id=TAGS["campaign_id"],
            ad_group_id="3",
            ad_id="4",
            visits=5,
            apply=5,
            amount=5,
            init=5,
            contact=5,
        )
        assert "visit_id" not in response.text and first["visit_id"] not in response.text
        assert not (await db.scalars(select(Activity))).all()
        windows = (await db.scalars(select(SearchWindow))).all()
        assert len(windows) == 5 and all(w.stages == 15 for w in windows)
        assert set(SearchWindow.__table__.columns.keys()) == {
            "id",
            "first_seen",
            "started",
            "bucket",
            "stages",
        }
        item = (await db.scalars(select(SearchDay))).one()
        assert item.visits == 5 and item.labels.keys() == {
            "locale",
            "page",
            "device",
            "campaign_attribution",
        }
        assert first["visit_id"] not in str(item.labels)
        actor.role = Role.BROKER
        assert (await client.get(REPORT, params=RANGE)).status_code == 403
    deliveries.assert_not_called()


async def test_clean_only_and_offer_isolation(setup_offer):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = True
    async with browser(app) as client:
        first = entry()
        for extra in (
            {"page": "offer"},
            {"page": "resume"},
            {"consent": 1},
            {"consent": False},
            {"stage": "submitted"},
            {"stage": "apply"},
            {"locale": "fr"},
            {"device": "phone"},
            {"synthetic": True},
            {"visit_id": "resource"},
            {"phone": "private"},
        ):
            assert (await client.post(EVENTS, json=first | extra)).status_code == 422
        for tags in (
            GOOGLE,
            META,
            {},
            TAGS | {"ad_id": 99},
            TAGS | {"ad_id": "123.4"},
            TAGS | {"gclid": "untrusted"},
            TAGS | {"offer_visit_id": str(uuid4())},
            TAGS | {"utm_content": "unknown"},
            TAGS | {"site_source": "fb"},
        ):
            assert (
                await client.post(EVENTS, json=first | {"campaign_attribution": tags})
            ).status_code == 422
        for header in (
            {"Origin": RELAY},
            {"Origin": "https://invalid.example"},
            {"DNT": "1"},
            {"Sec-GPC": "1"},
            {"Sec-Purpose": "prefetch"},
            {"Cookie": "no=1"},
            {"Referer": "https://example.com"},
            {"Authorization": "Bearer test"},
        ):
            assert (await client.post(EVENTS, json=first, headers=header)).status_code in (400, 403)
        assert (await client.post(EVENTS + "?ignore=1", json=first)).status_code == 400
        assert (await client.post(EVENTS, json={"junk": "x" * 1100})).status_code == 413
        assert (await client.post(VISITS, json=first)).status_code == 422
        assert not (await db.scalars(select(Activity))).all()


async def test_masks_and_orphans_and_stale_stages(setup_offer):  # noqa: F811
    app, db, _, _, _ = setup_offer
    async with browser(app) as client:
        first = entry()
        assert (await client.post(EVENTS, json=stage(entry(), "apply"))).status_code == 204
        await client.post(EVENTS, json=first)
        initial = (await client.get(REPORT, params=RANGE)).json()
        assert initial["groups_hidden"] and not initial["rows"]
        await client.post(EVENTS, json=stage(first, "amount"))
        await record(
            db, *receipt(stage(first, "apply")), now=datetime.now(UTC) + timedelta(minutes=31)
        )
        await db.commit()
        for _ in range(4):
            await client.post(EVENTS, json=entry() | {"locale": "es"})
        result = (await client.get(REPORT, params=RANGE)).json()
        (row,) = result["rows"]
        assert result["groups_hidden"] and row["visits"] == 5
        assert row["apply"] == 0 and row["amount"] is None
        assert row["locale"] is row["device"] is row["campaign_id"] is None


async def test_rollup_and_expiry_do_not_touch_audit_or_shift_landing_day(setup_offer):  # noqa: F811
    _, db, _, _, _ = setup_offer
    first = entry()
    now = datetime(2026, 12, 28, 4, 55, tzinfo=UTC)
    audit = Activity(id=uuid4(), kind="ultraflex.offer_visit", summary="synthetic")
    db.add(audit)
    await record(db, *receipt(first), now=now)
    await record(db, *receipt(stage(first, "apply")), now=now + timedelta(minutes=29))
    await record(db, *receipt(stage(first, "init")), now=now + timedelta(minutes=30))
    await record(db, *receipt(stage(entry(), "contact")), now=now)
    await db.commit()
    item = (await db.scalars(select(SearchDay))).one()
    assert item.day.isoformat() == "2026-12-27"
    assert (item.apply, item.init, item.visits) == (1, 0, 1)
    await expire(db, now + timedelta(minutes=59))
    assert len((await db.scalars(select(SearchWindow))).all()) == 2
    await expire(db, now + timedelta(minutes=60))
    assert not (await db.scalars(select(SearchWindow))).all()
    await expire(db, now + timedelta(days=365))
    assert (await db.scalars(select(SearchDay))).one().visits == 1
    await expire(db, now + timedelta(days=366))
    assert not (await db.scalars(select(SearchDay))).all()
    assert (await db.scalars(select(Activity))).one().id == audit.id


async def test_headers_limits_and_masked_db_failure(setup_offer, monkeypatch):  # noqa: F811
    app, db, _, _, _ = setup_offer
    async with browser(app) as client:
        for bad in (
            {"DNT": "0,1"},
            {"X-Request-ID": "synthetic"},
            {"Origin": "https://qualifiedcommercial.com.example.com"},
            {"Origin": "https://qualifiedcommercial.com/"},
        ):
            assert (await client.post(EVENTS, json=entry(), headers=bad)).status_code == 403
        for name in ("origin", "content-type"):
            value = (
                "application/json"
                if name == "content-type"
                else api.get_settings().resource_marketing_url
            )
            assert (
                await client.post(EVENTS, json=entry(), headers=[(name, value)] * 2)
            ).status_code in (403, 415)
        assert (
            await client.post(
                EVENTS,
                content=b'{"stage":"visit","stage":"apply"}',
                headers={"Content-Type": "application/json"},
            )
        ).status_code == 422
        past = (oldest_day(datetime.now(UTC)) - timedelta(days=1)).isoformat()
        assert (
            await client.get(REPORT, params=dict(date_from=past, date_to=past))
        ).status_code == 422
        api._search_recent.clear()
        for _ in range(60):
            assert (await client.post(EVENTS, json={})).status_code == 422
        assert (await client.post(EVENTS, json=entry())).status_code == 429
        assert not api._recent
        api._search_recent.clear()
        monkeypatch.setattr(api, "record_search", AsyncMock(side_effect=SQLAlchemyError("private")))
        res = await client.post(EVENTS, json=entry())
        assert (
            res.status_code == 503
            and "private" not in res.text
            and "no-store" in res.headers["cache-control"]
        )
        assert not (await db.scalars(select(SearchWindow))).all()


def test_suppress_complements_and_small_step_differences():
    from collections import Counter

    from app.services.acquisition import periods
    from app.services.ultraflex_search import _summarize

    period, *_ = periods(None, None, False)
    result = _summarize(
        {
            "core_en": {
                ("direct", "en", "compact", "", "", ""): Counter(
                    visit=20, apply=17, init=9, amount=10, contact=5
                )
            }
        },
        period,
    )
    (row,) = result.rows
    assert (row.apply, row.init, row.amount, row.contact) == (None, None, 10, 5)
