"""Offline server reporting. Every transport and database here uses synthetic fixtures."""

import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.google_spend import GoogleSpendCache
from app.services import google_ads_reader as reader
from app.services import google_ads_sync as sync
from app.services.google_spend import read_google

ACCOUNT = "1112223334"
CAMPAIGN = "900719925474099311"
EMAIL = "report@fixture.iam.gserviceaccount.com"
FIRST = date(2025, 3, 8)
SECOND = FIRST + timedelta(days=1)
NOW = datetime(2025, 3, 10, 4, tzinfo=UTC)
DIRECT = "https://www.qualifiedcommercial.com/ultraflex"
CUSTOMER = {"id": ACCOUNT, "timeZone": "America/New_York", "currencyCode": "USD"}


@pytest.fixture(autouse=True)
def synthetic_period(monkeypatch):
    monkeypatch.setattr(sync, "START", FIRST)


@pytest.fixture(scope="module")
def sample_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def config(key="", **change):
    service = {
        "type": "service_account",
        "private_key": key,
        "private_key_id": "synthetic",
        "client_email": EMAIL,
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    return SimpleNamespace(
        **(
            dict(
                google_ads_enabled=True,
                google_ads_customer_id=ACCOUNT,
                google_ads_search_campaign_id=CAMPAIGN,
                google_ads_service_account_email=EMAIL,
                google_ads_service_account_json=SecretStr(json.dumps(service)),
            )
            | change
        )
    )


def metrics(cost, clicks, impressions):
    return {"costMicros": str(cost), "clicks": str(clicks), "impressions": str(impressions)}


def reports():
    s = metrics(1235000, 4, 73)
    p = metrics(950000, 0, 70)
    total = metrics(2185000, 4, 143)
    first = {"segments": {"date": FIRST.isoformat()}, "customer": {"id": ACCOUNT}}
    campaign = {"id": CAMPAIGN, "advertisingChannelType": "SEARCH", "finalUrlSuffix": sync.SUFFIX}
    return deepcopy(
        (
            {"customer": CUSTOMER, "metrics": total},
            [
                {"customer": CUSTOMER, "segments": {"date": FIRST.isoformat()}, "metrics": total},
                {
                    "customer": CUSTOMER,
                    "segments": {"date": SECOND.isoformat()},
                    "metrics": metrics(0, 0, 0),
                },
            ],
            [
                first | {"campaign": campaign, "metrics": s},
                first
                | {
                    "campaign": {"id": "91", "advertisingChannelType": "PERFORMANCE_MAX"},
                    "metrics": p,
                },
            ],
            [
                first
                | {
                    "campaign": {"id": CAMPAIGN},
                    "metrics": s,
                    "adGroup": {"id": "55"},
                    "adGroupAd": {"ad": {"id": "33", "finalUrls": [DIRECT]}},
                }
            ],
        )
    )


def test_closed_controls_and_projection():
    r = reports()
    data = sync.reconcile(config(), NOW, r)
    assert data.spend_cents == 219 and data.clicks == 4 and data.impressions == 143
    assert data.days[0].search.spend_cents == 124 and data.days[0].pmax.spend_cents == 95
    assert data.days[1].spend_cents == 0 and len(data.closed) == 2
    assert data.days[1].mapped[0].campaign_id == CAMPAIGN
    assert data.snapshot().sources == ("google_search",)
    assert sum(d.clicks for d in data.snapshot().rows.values()) == 4
    assert DIRECT not in data.model_dump_json() and "trackingUrl" not in data.model_dump_json()
    r[1].reverse()
    r[2].reverse()
    assert sync.reconcile(config(), NOW, r) == data
    with pytest.raises(reader.Unavailable):
        sync.reconcile(config(), NOW - timedelta(seconds=1), r)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r[0].update(customer=CUSTOMER | {"id": "0000001"}),
        lambda r: r[1][0].update(customer=CUSTOMER | {"timeZone": "UTC"}),
        lambda r: r[0].update(customer=CUSTOMER | {"currencyCode": "EUR"}),
        lambda r: r[0].update(metrics=metrics(2184999, 4, 143)),
        lambda r: r[1].pop(),
        lambda r: r[1].append(r[1][0]),
        lambda r: r[2].append(r[2][0]),
        lambda r: r[2].pop(),
        lambda r: r[2][1]["campaign"].update(advertisingChannelType="OTHER"),
        lambda r: r[2][1].update(metrics=metrics(950001, 0, 70)),
        lambda r: r[3][0].update(metrics=metrics(1234999, 4, 73)),
        lambda r: r[3][0].update(metrics=metrics(1235000, 5, 73)),
        lambda r: r[3].append(r[3][0]),
        lambda r: r[3].pop(),
        lambda r: r[3][0]["adGroupAd"]["ad"].update(id="03"),
        lambda r: r[3][0]["adGroup"].update(id=30),
        lambda r: r[3][0]["adGroupAd"]["ad"].update(id="2e6"),
        lambda r: r[3][0].update(metrics=metrics(1235000, False, 73)),
    ],
)
def test_incomplete_or_conflicting_controls(change):
    r = reports()
    change(r)
    with pytest.raises(reader.Unavailable):
        sync.reconcile(config(), NOW, r)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r[0].update(customer=CUSTOMER | {"trackingUrlTemplate": "other"}),
        lambda r: r[2][0]["campaign"].update(finalUrlSuffix=""),
        lambda r: r[2][0]["campaign"].update(
            finalUrlSuffix=sync.SUFFIX.replace("core_en", "core_es")
        ),
        lambda r: r[3][0]["adGroup"].update(finalUrlSuffix="extra=1"),
        lambda r: r[3][0]["adGroupAd"]["ad"].update(finalUrls=[DIRECT + "?id=123"]),
        lambda r: r[3][0]["adGroupAd"]["ad"].update(finalMobileUrls=["https://example.invalid/"]),
        lambda r: r[3][0]["adGroupAd"]["ad"].update(trackingUrlTemplate="https://example.invalid/"),
    ],
)
def test_unknown_landing_stays_unassigned(change):
    r = reports()
    change(r)
    data = sync.reconcile(config(), NOW, r)
    assert data.spend_cents == 219
    assert not any(d.mapped for d in data.days)
    assert data.snapshot().status == "unconfigured"


def test_unreviewed_campaign_and_inexact_rounding():
    r = reports()
    assert not any(
        d.mapped for d in sync.reconcile(config(google_ads_search_campaign_id="12"), NOW, r).days
    )
    r[2][1].update(metrics=metrics(955000, 0, 70))
    for row in (r[0], r[1][0]):
        row.update(metrics=metrics(2190000, 4, 143))
    # 1.235 + 0.955 = 2.190. Reporting sums separately rounded channel-days.
    report = sync.reconcile(config(), NOW, r)
    assert report.spend_cents == 220
    assert report.days[0].search.spend_cents == 124
    assert report.days[0].pmax.spend_cents == 96


def test_approved_guide_and_direct_match_without_distributing_ad_cost():
    r = reports()
    alternate = deepcopy(r[3][0])
    alternate["adGroupAd"]["ad"].update(
        id="39",
        finalUrls=[
            "https://qualifiedcommercial.com/academy/how-to-apply-for-a-small-business-loan"
        ],
    )
    alternate.update(metrics=metrics(800000, 1, 13))
    r[3][0].update(metrics=metrics(435000, 3, 60))
    r[3].append(alternate)
    data = sync.reconcile(config(), NOW, r)
    assert data.days[0].mapped[0].spend_cents == 124
    assert all(not any(key[4:]) for _, _, _, key in data.snapshot().rows)


def test_fixed_read_only_requests_pagination_and_zero_confirmation(monkeypatch, sample_key):
    client = httpx.Client
    control, days, campaigns, ads = reports()
    queries = []

    def handle(req):
        assert req.method == "POST"
        if req.url.host == "oauth2.googleapis.com":
            assert str(req.url) == "https://oauth2.googleapis.com/token"
            assert b"assertion=" in req.content and b"PRIVATE" not in req.content
            return httpx.Response(
                200, json={"access_token": "fake", "token_type": "Bearer", "expires_in": 3600}
            )
        assert (
            str(req.url)
            == f"https://googleads.googleapis.com/v26/customers/{ACCOUNT}/googleAds:search"
        )
        assert req.headers["Authorization"] == "Bearer fake"
        assert not {"login-customer-id", "developer-token", "cookie"}.intersection(req.headers)
        body = json.loads(req.content)
        assert set(body) <= {"query", "pageToken"}
        q = body["query"]
        queries.append(q)
        assert q.startswith("SELECT ") and "metrics.cost_micros" in q
        assert not any(
            token in q.lower()
            for token in (
                "click_view",
                "gclid",
                "search_term",
                "conversion",
                "keyword.text",
                "customer.descriptive_name",
            )
        )
        if " FROM campaign " in q:
            if "pageToken" not in body:
                return httpx.Response(
                    200, json={"results": [campaigns[0]], "nextPageToken": "next"}
                )
            assert body["pageToken"] == "next"
            rows = campaigns[1:]
        elif " FROM ad_group_ad " in q:
            assert "campaign.advertising_channel_type = 'SEARCH'" in q
            rows = ads
        elif q.count(SECOND.isoformat()) == 2:
            assert "segments.date" not in q.partition(" FROM ")[0]
            rows = [{"customer": CUSTOMER, "metrics": metrics(0, 0, 0)}]
        elif "segments.date" in q.partition(" FROM ")[0]:
            rows = [days[0]]
        else:
            rows = [control]
        return httpx.Response(200, json={"results": rows})

    def factory(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(reader.httpx, "Client", factory)
    cfg = config(sample_key)
    rows = reader.fetch_reports(cfg, FIRST, SECOND)
    assert len(queries) == 6
    assert sync.reconcile(cfg, NOW, rows).spend_cents == 219


def test_credentials_and_transport_reject_untrusted_config():
    def reject(req):
        raise AssertionError("Unexpected network request")

    with httpx.Client(transport=httpx.MockTransport(reject)) as client:
        for change in (
            {"token_uri": "https://example.invalid/token"},
            {"type": "authorized_user"},
            {"client_email": "other"},
            {"universe_domain": "external"},
        ):
            cfg = config()
            key = json.loads(cfg.google_ads_service_account_json.get_secret_value())
            cfg.google_ads_service_account_json = SecretStr(json.dumps(key | change))
            with pytest.raises(reader.Unavailable):
                reader._token(client, cfg)
        with pytest.raises(reader.Unavailable):
            reader._rows(client, "//bad", "test", "daily", FIRST, SECOND)
    for response in (
        httpx.Response(307, headers={"Location": "https://example.invalid/"}),
        httpx.Response(403),
        httpx.Response(429),
        httpx.Response(200, json={"results": [{"customer": {"id": "other"}}]}),
        httpx.Response(200, json={"results": [], "nextPageToken": "repeat"}),
    ):
        with httpx.Client(transport=httpx.MockTransport(lambda req, resp=response: resp)) as client:
            with pytest.raises(reader.Unavailable):
                reader._rows(client, ACCOUNT, "test", "daily", FIRST, SECOND)


async def test_off_by_default_retry_and_stale_preservation(monkeypatch, caplog):
    cfg = config(google_ads_enabled=False)
    fetch = Mock(return_value=reports())
    monkeypatch.setattr(sync, "get_settings", lambda: cfg)
    monkeypatch.setattr(sync, "fetch_reports", fetch)
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sync, "SessionLocal", sessions)
    monkeypatch.setattr(sync, "datetime", SimpleNamespace(now=lambda _: NOW))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(GoogleSpendCache.__table__.create)
        assert await sync.refresh_google() == "disabled"
        fetch.assert_not_called()
        cfg.google_ads_enabled = True
        assert await sync.refresh_google() == "saved"
        fetch.assert_called_once_with(cfg, FIRST, SECOND)
        assert await sync.refresh_google() == "current"
        assert fetch.call_count == 1
        monkeypatch.setattr(
            sync, "datetime", SimpleNamespace(now=lambda _: NOW + timedelta(days=1))
        )
        fetch.side_effect = RuntimeError("private credential")
        assert await sync.refresh_google() == "unavailable"
        assert "private credential" not in caplog.text
        async with sessions() as db:
            report = await read_google(db, configured=True)
            assert report.report.date_to == SECOND and report.report.spend_cents == 219
    finally:
        await engine.dispose()
