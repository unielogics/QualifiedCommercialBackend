"""Exercise the real sync, cache and staff report without network or provider credentials."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.enums import Role
from app.models.meta_ads import MetaAdDelivery
from app.services import meta_ads_client as graph
from app.services import meta_ads_reporting as ads
from app.services.meta_ads_config import configuration
from app.tests.test_file_overview import add_file, client_for
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

NOW = datetime(2026, 12, 3, 18, 23, 16, 124, tzinfo=UTC)
DAY = NOW.date()
PATH = "/admin/ai-underwriter-leads/campaign-costs"
ARGS = {"date_from": DAY, "date_to": DAY}
FAKE = "fixture-meta-no-network"
MAP = dict(
    account_id="99999",
    ad_id="101",
    source="meta",
    medium="paid_social",
    campaign="underwriting_secrets",
    content="earnings_gap",
    date_from="2026-12-01",
)


@pytest.fixture
def settings(monkeypatch):
    config = Settings(
        _env_file=None,
        meta_ads_enabled=True,
        meta_ads_account_id=MAP["account_id"],
        meta_ads_access_token=FAKE,
        meta_ads_api_version="v27.0",
        meta_ads_mappings=json.dumps([MAP]),
    )
    monkeypatch.setattr(ads, "get_settings", lambda: config)
    return config


@pytest.mark.parametrize(
    "override",
    [
        dict(account_id="99998"),
        dict(ad_id=101),
        dict(ad_id="0001"),
        dict(date_from="12/03/2026"),
        dict(date_to="2026-11-30"),
        dict(source="facebook"),
        dict(medium="paid"),
        dict(content=" earnings_gap"),
        dict(campaign="ultraflex_retarget"),
        dict(extra_key="value"),
    ],
)
def test_invalid_mapping_fails_closed(settings, override):
    settings.meta_ads_mappings = json.dumps([MAP | override])
    with pytest.raises(ValueError):
        configuration(settings)


def test_mapping_intervals_inclusive(settings):
    settings.meta_ads_mappings = json.dumps([MAP, MAP | {"date_to": "2026-12-01"}])
    with pytest.raises(ValueError):
        configuration(settings)
    settings.meta_ads_mappings = json.dumps(
        [
            MAP | {"date_to": "2026-12-01"},
            MAP | {"content": "tax_filing", "date_from": "2026-12-02"},
        ]
    )
    assert len(configuration(settings)) == 2


@pytest.fixture
def feed(db, monkeypatch, settings):
    mock = {"spend": "44.10", "requests": [], "outcome": "success", "currency": "USD"}

    def serve(req):
        assert req.method == "GET" and req.url.host == "graph.facebook.com"
        assert FAKE not in str(req.url)
        mock["requests"].append(req.url.path)
        if req.url.path.endswith("act_99999"):
            return httpx.Response(
                200,
                json=dict(
                    account_id="99999", currency=mock["currency"], timezone_name="America/New_York"
                ),
            )
        end = json.loads(req.url.params["time_range"])
        mock["window"] = (
            date.fromisoformat(end["until"]) - date.fromisoformat(end["since"])
        ).days + 1
        if "after" in req.url.params:
            if mock["outcome"] == "auth":
                return httpx.Response(400, json={"error": {"code": 190, "message": FAKE}})
            if mock["outcome"] == "throttled":
                return httpx.Response(429)
            if mock["outcome"] == "duplicate":
                return httpx.Response(200, json={"data": [mock["first"]]})
            return httpx.Response(200, json={"data": []})
        if mock["outcome"] == "empty":
            return httpx.Response(200, json={"data": []})
        row = dict(
            account_id="99999",
            account_currency=mock["currency"],
            ad_id="101",
            date_start=end["until"],
            date_stop=end["until"],
            spend=mock["spend"],
            inline_link_clicks="5",
            outbound_clicks=[dict(action_type="outbound_click", value=3)],
        )
        mock["first"] = row
        return httpx.Response(
            200,
            json={
                "data": [row, row | {"ad_id": "102", "spend": "5.90"}],
                "paging": {"next": "https://example.invalid", "cursors": {"after": "two"}},
            },
        )

    original = graph.fetch_delivery

    async def fetch(**kwargs):
        return await original(**kwargs, transport=httpx.MockTransport(serve))

    monkeypatch.setattr(graph, "fetch_delivery", fetch)
    monkeypatch.setattr(ads, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    return mock


async def test_atomic_sync_retry_freshness_and_corrected_deliveries(db, feed, settings, caplog):
    async def read(hour=0, **changes):
        return await ads.report(db, now=NOW + timedelta(hours=hour), **(ARGS | changes))

    assert (await read()).status == "pending"
    await ads.refresh_meta_ads(now=NOW)
    assert feed["window"] == 90
    await ads.refresh_meta_ads(now=NOW + timedelta(seconds=10))
    assert len(feed["requests"]) == 3
    assert (await read()).status == "ready"
    assert (await read(2)).status == "stale"
    assert (await read(date_from=DAY - timedelta(days=90))).status == "incomplete"
    assert (await read(date_to=DAY + timedelta(days=1))).account_spend is None
    feed["spend"] = "200"
    for i, (failure, status) in enumerate(
        [("auth", "authorization"), ("duplicate", "unavailable"), ("throttled", "rate_limit")], 1
    ):
        feed["outcome"] = failure
        await ads.refresh_meta_ads(now=NOW + timedelta(hours=i))
        stale = await read(i)
        assert feed["window"] == 8
        assert stale.status == status
        assert stale.account_spend == 50 and stale.last_synced_at == NOW
        assert stale.rows[0].spend == 44.10 and stale.unmapped_spend == 5.90
    assert FAKE not in caplog.text
    feed["outcome"] = "success"
    await ads.refresh_meta_ads(now=NOW + timedelta(hours=4))
    corrected = await read(4)
    assert corrected.account_spend == 205.9 and corrected.status == "ready"
    assert corrected.account_link_clicks == 10 and corrected.account_cost_per_click == 20.59
    assert await db.scalar(select(func.count()).select_from(MetaAdDelivery)) == 2
    feed["outcome"] = "empty"
    await ads.refresh_meta_ads(now=NOW + timedelta(hours=5))
    empty = await read(5)
    assert empty.account_spend == 0 and not empty.rows and empty.account_cost_per_click is None
    assert await db.scalar(select(func.count()).select_from(MetaAdDelivery)) == 0
    settings.meta_ads_account_id = "888"
    settings.meta_ads_mappings = "[]"
    assert (await read(5)).status == "pending"


async def test_rollover_reconciles_and_currency_change_resets_coverage(db, feed):
    await ads.refresh_meta_ads(now=NOW)
    await ads.refresh_meta_ads(now=NOW + timedelta(days=1))
    assert feed["window"] == 90
    data = await ads.report(db, now=NOW + timedelta(days=1), **ARGS)
    assert data.coverage_from == DAY - timedelta(days=89) and data.account_spend == 0
    feed["currency"] = "CAD"
    await ads.refresh_meta_ads(now=NOW + timedelta(days=1, hours=1))
    data = await ads.report(db, now=NOW + timedelta(days=1, hours=1), **ARGS)
    assert data.currency == "CAD" and data.coverage_from == DAY - timedelta(days=6)


async def test_disabled_or_invalid_setup_does_not_call_meta(settings, db, monkeypatch):
    reader = AsyncMock()
    monkeypatch.setattr(graph, "fetch_delivery", reader)
    settings.meta_ads_enabled = False
    await ads.refresh_meta_ads()
    assert (await ads.report(db, **ARGS)).status == "not_connected"
    settings.meta_ads_enabled = True
    settings.meta_ads_mappings = "bad JSON"
    await ads.refresh_meta_ads()
    assert (await ads.report(db, **ARGS)).status == "configuration_error"
    reader.assert_not_awaited()


@pytest.mark.parametrize("enabled", [True, False])
def test_scheduler_opt_in_only(settings, monkeypatch, enabled):
    from app.services import scheduler

    settings.meta_ads_enabled = enabled
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    fake = Mock(running=False)
    fake.get_jobs.return_value = []
    monkeypatch.setattr(scheduler, "scheduler", fake)
    scheduler.start_scheduler()
    jobs = [
        call.kwargs
        for call in fake.add_job.call_args_list
        if call.kwargs["id"] == "meta_ads_reporting"
    ]
    assert len(jobs) == int(enabled)
    if enabled:
        assert jobs[0]["hours"] == jobs[0]["max_instances"] == 1
        assert jobs[0]["coalesce"]


async def test_staff_report_real_endpoint_account_scope_and_no_runtime_egress(db, feed):
    tags = {"utm_" + field: MAP[field] for field in ("source", "medium", "campaign", "content")}
    await add_file(db, intake_state={"blueprint": {}, "signup_attribution": tags})
    after_pull, _, _ = await add_file(
        db, intake_state={"blueprint": {}, "signup_attribution": tags}
    )
    after_pull.created_at = NOW + timedelta(minutes=1)
    await db.commit()
    await ads.refresh_meta_ads(now=NOW)
    assert len(feed["requests"]) == 3
    for role in (Role.SUPER_ADMIN, Role.LOAN_EXEC):
        async with client_for(db, role) as client:
            receipt = await client.get(
                PATH,
                params={
                    **ARGS,
                    "q": "no-match",
                    "variant_filter": "dealer",
                    "timezone": "Etc/GMT+12",
                },
            )
            assert receipt.status_code == 200, receipt.text
            assert receipt.headers["cache-control"] == "private, no-store"
            data = receipt.json()
            assert data["timezone"] == "America/New_York"
            assert data["account_spend"] == 50 and data["unmapped_ads"] == 1
            assert data["rows"][0]["cost_per_lead"] == 44.10
            assert data["rows"][0]["website_leads"] == data["rows"][0]["playbook_signups"] == 1
            assert not any(
                word in receipt.text for word in (FAKE, "@", "intake_id", "full_name", "token")
            )
            for invalid in (
                {},
                {"date_from": DAY, "date_to": DAY - timedelta(days=1)},
                {"date_from": DAY, "date_to": DAY + timedelta(days=366)},
            ):
                assert (await client.get(PATH, params=invalid)).status_code == 422
    for role in (
        Role.CLIENT,
        Role.BROKER,
        Role.FIELD_REP,
        Role.DEALER_PARTNER,
        Role.CAPITAL_PARTNER,
    ):
        async with client_for(db, role) as client:
            assert (await client.get(PATH, params=ARGS)).status_code == 403
    assert len(feed["requests"]) == 3
