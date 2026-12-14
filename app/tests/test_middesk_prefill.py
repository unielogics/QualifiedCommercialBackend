import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import get_db
from app.models.middesk_prefill_cache import MiddeskPrefillCacheEntry
from app.routers import small_business_loans
from app.services import middesk_prefill, middesk_prefill_cache

PATH = "/public/small-business-loans/fast-working-capital-loan/business-prefill"
KEY = "mk_live_synthetic_test_fixture"
EIN = "295010382"
PROVIDER_LOOKUP = middesk_prefill.lookup


def settings(**overrides):
    return Settings(
        _env_file=None,
        **{
            "quidity_public_enabled": True,
            "middesk_prefill_enabled": True,
            "middesk_production_key": KEY,
            **overrides,
        },
    )


@pytest.fixture
def route(monkeypatch, tmp_path):
    monkeypatch.setattr(small_business_loans, "get_settings", settings)
    monkeypatch.setattr(small_business_loans, "_PREFILL_MINUTE", type(small_business_loans._PREFILL_MINUTE)())
    monkeypatch.setattr(small_business_loans, "_PREFILL_DAY", type(small_business_loans._PREFILL_DAY)())
    lookup = AsyncMock(
        return_value=middesk_prefill.PrefillResult(
            status="matched", suggestions=middesk_prefill.BusinessSuggestions(legal_name="Synthetic LLC")
        )
    )
    monkeypatch.setattr(middesk_prefill, "lookup", lookup)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'prefill.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(_app):
        async with engine.begin() as connection:
            await connection.run_sync(MiddeskPrefillCacheEntry.__table__.create)
        try:
            yield
        finally:
            await engine.dispose()

    async def fixture_db():
        async with sessions() as db:
            yield db
            await db.commit()

    app = FastAPI(lifespan=lifespan)
    app.dependency_overrides[get_db] = fixture_db
    app.include_router(small_business_loans.router)
    with TestClient(app) as client:
        yield client, lookup


@pytest.mark.parametrize(
    "overrides",
    [
        {"quidity_public_enabled": False},
        {"middesk_prefill_enabled": False},
        {"middesk_production_key": None},
        {"middesk_production_key": "", "middesk_prefill_api_key": KEY},
        {"middesk_production_key": "mk_test_synthetic_fixture", "middesk_prefill_api_key": KEY},
    ],
)
def test_public_prefill_requires_opt_in_and_a_production_key(route, monkeypatch, overrides):
    client, lookup = route
    monkeypatch.setattr(small_business_loans, "get_settings", lambda: settings(**overrides))

    available = client.get(PATH)
    assert available.json() == {"enabled": False}
    assert available.headers["cache-control"] == "no-store"

    result = client.post(PATH, json={"ein": EIN})
    assert result.json() == {"status": "unavailable", "suggestions": None}
    assert result.headers["cache-control"] == "no-store"
    lookup.assert_not_awaited()


def test_staged_ultraflex_can_prefill_without_legacy_quidity_public_submission(route, monkeypatch):
    client, lookup = route
    monkeypatch.setattr(
        small_business_loans, "get_settings",
        lambda: settings(quidity_public_enabled=False, ultraflex_staged_enabled=True),
    )

    assert client.get(PATH).json() == {"enabled": True}
    lookup.assert_not_awaited()
    assert client.post(PATH, json={"ein": EIN}).json()["status"] == "matched"
    lookup.assert_awaited_once_with(EIN, KEY)


@pytest.mark.parametrize(
    ("production_key", "expected"),
    [
        (KEY, KEY),
        (f" \t{KEY}\r\n", KEY),
        (" \t\r\n", None),
        (None, "mk_live_legacy_test_fixture"),
    ],
)
def test_prefill_uses_legacy_key_only_when_canonical_key_is_absent(production_key, expected):
    config = settings(
        middesk_production_key=production_key,
        middesk_prefill_api_key="mk_live_legacy_test_fixture",
    )
    assert middesk_prefill.configured_key(config) == expected


@pytest.mark.parametrize("source", ["env", "dotenv"])
@pytest.mark.parametrize("value", [KEY, ""])
def test_production_key_loaded_from_settings_source(monkeypatch, tmp_path, source, value):
    monkeypatch.delenv("MIDDESK_PRODUCTION_KEY", raising=False)
    monkeypatch.setenv("MIDDESK_PREFILL_API_KEY", "mk_live_legacy_test_fixture")
    env_file = None
    if source == "env":
        monkeypatch.setenv("MIDDESK_PRODUCTION_KEY", value)
    else:
        env_file = tmp_path / ".env"
        env_file.write_text(f"MIDDESK_PRODUCTION_KEY={value}\n", encoding="utf-8")
    config = Settings(_env_file=env_file, middesk_prefill_enabled=True, quidity_public_enabled=True)
    assert middesk_prefill.configured_key(config) == (value or None)


def test_public_prefill_reuses_normalized_ein_across_requests_and_keeps_other_paths_unavailable(
    route,
):
    client, lookup = route
    assert client.get(PATH).json() == {"enabled": True}
    lookup.assert_not_awaited()

    application = client.post(PATH, json={"ein": "29-5010382"})
    assert application.status_code == 200
    assert application.headers["cache-control"] == "no-store"
    assert application.json() == {
        "status": "matched",
        "suggestions": {
            "legal_name": "Synthetic LLC",
            "dba_name": None,
            "entity_type": None,
            "address": None,
            "formation_date": None,
            "industry": None,
        },
    }
    repeat = client.post(PATH, json={"ein": EIN})
    assert repeat.json() == application.json()
    assert repeat.headers["cache-control"] == "no-store"
    lookup.assert_awaited_once_with(EIN, KEY)
    wrong_path = PATH.replace("fast-working-capital-loan", "jumbo-term-loan")
    assert client.post(wrong_path, json={"ein": EIN}).status_code == 404
    assert lookup.await_count == 1


def test_public_prefill_pulls_different_eins_independently(route):
    client, lookup = route
    second = "295010383"
    for ein in (EIN, second, EIN, second):
        assert client.post(PATH, json={"ein": ein}).status_code == 200
    assert [call.args for call in lookup.await_args_list] == [(EIN, KEY), (second, KEY)]


def test_concurrent_requests_for_the_same_ein_share_one_pull(route, monkeypatch):
    client, lookup = route
    provider_started = Event()
    both_admitted = Event()
    allow = small_business_loans._allow_prefill
    admitted = 0

    def tracked_allow(*args):
        nonlocal admitted
        allow(*args)
        admitted += 1
        if admitted == 2:
            both_admitted.set()

    async def delayed_provider(*args):
        provider_started.set()
        assert await asyncio.to_thread(both_admitted.wait, 5)
        await asyncio.sleep(0.05)
        return lookup.return_value

    lookup.side_effect = delayed_provider
    monkeypatch.setattr(small_business_loans, "_allow_prefill", tracked_allow)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(client.post, PATH, json={"ein": EIN})
        assert provider_started.wait(5)
        second = workers.submit(client.post, PATH, json={"ein": "29-5010382"})
        initial, repeat = first.result(timeout=5), second.result(timeout=5)

    assert initial.json() == repeat.json() == lookup.return_value.model_dump(mode="json")
    lookup.assert_awaited_once_with(EIN, KEY)


@pytest.mark.parametrize(
    ("status", "ttl"),
    [
        ("matched", timedelta(days=30)),
        ("no_match", timedelta(hours=1)),
        ("unavailable", timedelta(seconds=30)),
    ],
)
def test_public_prefill_only_refreshes_after_result_expiry(route, monkeypatch, status, ttl):
    client, lookup = route
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(middesk_prefill_cache, "_now", lambda: now)
    initial = middesk_prefill.PrefillResult(
        status=status, suggestions=lookup.return_value.suggestions if status == "matched" else None,
    )
    refreshed = middesk_prefill.PrefillResult(
        status="matched", suggestions=middesk_prefill.BusinessSuggestions(legal_name="Refreshed LLC")
    )
    lookup.side_effect = [initial, refreshed]

    assert client.post(PATH, json={"ein": EIN}).json() == initial.model_dump(mode="json")
    now += ttl - timedelta(seconds=1)
    assert client.post(PATH, json={"ein": EIN}).json() == initial.model_dump(mode="json")
    lookup.assert_awaited_once_with(EIN, KEY)

    now += timedelta(seconds=1)
    assert client.post(PATH, json={"ein": EIN}).json() == refreshed.model_dump(mode="json")
    assert lookup.await_count == 2


def test_public_cache_stores_reviewable_fields_and_excludes_provider_identifiers(route, tmp_path):
    client, lookup = route
    raw = {
        "names": [{"type": "legal", "name": "Synthetic LLC"}],
        "tin": {"tin_type": "EIN", "tin": EIN},
        "people": [{"name": "Never disclose", "email": "private@example.invalid"}],
        "annual_revenue": 1000000,
    }
    async def projected_response(ein, key):
        return await PROVIDER_LOOKUP(
            ein, key, transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=raw)),
        )

    lookup.side_effect = projected_response

    assert client.post(PATH, json={"ein": EIN}).json()["suggestions"]["legal_name"] == "Synthetic LLC"
    with sqlite3.connect(tmp_path / "prefill.db") as db:
        fingerprint, result = db.execute(
            "SELECT fingerprint, result FROM middesk_prefill_cache"
        ).fetchone()
    assert len(fingerprint) == 64
    assert json.loads(result)["suggestions"]["legal_name"] == "Synthetic LLC"
    for private in (EIN, KEY, "private@example.invalid", "Never disclose", "annual_revenue"):
        assert private not in fingerprint + result


@pytest.mark.parametrize(("code", "expected"), [("541330", "541330"), ("999999", None)])
def test_public_prefill_exposes_only_naics_codes_accepted_on_submission(route, code, expected):
    client, lookup = route
    lookup.return_value.suggestions.industry = middesk_prefill.IndustrySuggestion(
        description="Engineering Services", naics=code
    )
    response = client.post(PATH, json={"ein": EIN})
    assert response.status_code == 200
    assert response.json()["suggestions"]["industry"] == {
        "description": "Engineering Services", "naics": expected
    }


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", 422),
        (b'{"ein": "295010382"', 422),
        (b'{"ein": 295010382}', 422),
        (b'{"ein":"000-00-0000"}', 422),
        (b'{"ein":"000000000"}', 422),
        (b'{"295010382":"sensitive"}', 422),
        (b'{"ein":"295010382","owner_ssn":"000-12-3456"}', 422),
        (b"x" * 513, 413),
    ],
    ids=["empty", "malformed", "number", "ssn-pattern", "zero", "unexpected-key", "owner-data", "oversized"],
)
def test_public_prefill_rejects_invalid_payloads_without_reflecting_them(route, content, code):
    client, lookup = route
    result = client.post(PATH, content=content, headers={"Content-Type": "application/json"})
    assert result.status_code == code
    assert result.headers["cache-control"] == "no-store"
    assert EIN not in result.text
    assert "000-12-3456" not in result.text
    lookup.assert_not_awaited()


def test_public_prefill_requires_json(route):
    client, lookup = route
    result = client.post(PATH, content=b'{"ein":"295010382"}', headers={"Content-Type": "text/plain"})
    assert result.status_code == 415
    assert result.headers["cache-control"] == "no-store"
    lookup.assert_not_awaited()


def test_public_prefill_limits_trusted_source_and_reopens_after_a_minute(route, monkeypatch):
    client, lookup = route
    now = [100.0]
    monkeypatch.setattr(small_business_loans, "monotonic", lambda: now[0])
    for index in range(6):
        response = client.post(
            PATH,
            json={"ein": EIN},
            headers={"X-Forwarded-For": f"198.51.100.{index}, 2001:db8:0:1::{index + 1}"},
        )
        assert response.status_code == 200
    response = client.post(PATH, json={"ein": EIN}, headers={"X-Forwarded-For": "2001:db8:0:1::99"})
    assert response.status_code == 429
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == "60"
    assert lookup.await_count == 1

    now[0] += 60
    response = client.post(PATH, json={"ein": EIN}, headers={"X-Forwarded-For": "2001:db8:0:1::99"})
    assert response.status_code == 200
    assert lookup.await_count == 1


def test_public_prefill_caps_bursts_across_rotating_sources(route, monkeypatch):
    client, lookup = route
    monkeypatch.setattr(small_business_loans, "monotonic", lambda: 100.0)
    for index in range(1, 32):
        response = client.post(
            PATH, json={"ein": EIN}, headers={"X-Forwarded-For": f"198.51.100.{index}"}
        )
        assert response.status_code == (200 if index <= 30 else 429)
    assert lookup.await_count == 1


def test_public_prefill_global_daily_budget_is_independent_of_source(route, monkeypatch):
    client, lookup = route
    now = [100.0]
    monkeypatch.setattr(small_business_loans, "monotonic", lambda: now[0])
    monkeypatch.setattr(small_business_loans, "get_settings", lambda: settings(middesk_prefill_daily_limit=2))

    for index in range(2):
        assert client.post(
            PATH, json={"ein": EIN}, headers={"X-Forwarded-For": f"198.51.100.{index + 1}"}
        ).status_code == 200
    now[0] += 61
    limited = client.post(PATH, json={"ein": EIN}, headers={"X-Forwarded-For": "198.51.100.44"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == str(86400 - 61)
    assert lookup.await_count == 1

    now[0] = 86500.0
    assert client.post(PATH, json={"ein": EIN}, headers={"X-Forwarded-For": "198.51.100.44"}).status_code == 200
    assert lookup.await_count == 1


def address(labels, line1="123 Sample St"):
    return {
        "labels": labels,
        "address_line1": line1,
        "address_line2": "Suite A",
        "city": "Brooklyn",
        "state": "ny",
        "postal_code": "11201",
    }


@pytest.mark.asyncio
async def test_provider_contract_and_business_only_projection():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "names": [
                    {"type": "legal", "name": "  Synthetic LLC  "},
                    {"type": "dba", "name": "Synthetic Trading"},
                ],
                "addresses": [
                    address(["mailing", "primary"], "20 Mailing Ave"),
                    address(["registered agent", "headquarters"], "21 Agent Ave"),
                    address(["operating"]),
                ],
                "formation": {"entity_type": "LLC", "formation_date": "2020-03-12"},
                "tin": {"tin_type": "EIN", "tin": EIN, "last_four": "0382"},
                "industry_classifications": [{
                    "name": " Engineering Services ",
                    "classification_system": "NAICS",
                    "naics_codes": ["541330"],
                    "sector": "Raw sector metadata",
                }],
                "people": [{"name": "Never disclose", "email": "private@example.invalid"}],
                "annual_revenue": 1000000,
            },
        )

    result = await middesk_prefill.lookup(EIN, KEY, transport=httpx.MockTransport(respond))
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.middesk.com/v1/prefill/businesses"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {"tin": EIN}
    assert result.model_dump() == {
        "status": "matched",
        "suggestions": {
            "legal_name": "Synthetic LLC",
            "dba_name": "Synthetic Trading",
            "entity_type": "llc",
            "address": {
                "line1": "123 Sample St", "line2": "Suite A", "city": "Brooklyn", "state": "NY", "zip": "11201"
            },
            "formation_date": date(2020, 3, 12),
            "industry": {"description": "Engineering Services", "naics": "541330"},
        },
    }
    encoded = result.model_dump_json()
    for private in (
        EIN, "private@example.invalid", "People", "Never disclose", "annual_revenue",
        "industry_classifications", "Raw sector metadata",
    ):
        assert private not in encoded


@pytest.mark.parametrize(
    ("classifications", "expected"),
    [
        (None, None),
        ({"name": "Engineering Services"}, None),
        ([{"name": "Engineering Services", "classification_system": "SIC", "naics_codes": ["541330"]}], None),
        ([{"name": "Unsafe\x00Name", "classification_system": "NAICS", "naics_codes": ["541330"]}], None),
        ([
            {"name": "Engineering Services", "classification_system": "naics", "naics_codes": ["5413"]},
            {"name": "ENGINEERING SERVICES", "classification_system": "NAICS", "naics_codes": ["541330"]},
        ], {"description": "Engineering Services", "naics": "541330"}),
        ([{"name": "Engineering Services", "classification_system": "NAICS", "naics_codes": ["5413", 541330]}],
         {"description": "Engineering Services", "naics": None}),
        ([{"name": "Engineering Services", "classification_system": "NAICS", "naics_codes": ["541330", "541611"]}],
         {"description": "Engineering Services", "naics": None}),
        ([
            {"name": "Engineering Services", "classification_system": "NAICS", "naics_codes": ["541330"]},
            {"name": "Long" * 46, "classification_system": "NAICS", "naics_codes": ["541611"]},
        ], {"description": "Engineering Services", "naics": "541330"}),
        ([
            {"name": "Engineering Services", "classification_system": "NAICS", "naics_codes": ["541330"]},
            {"name": "Management Consulting", "classification_system": "NAICS", "naics_codes": ["541611"]},
        ], None),
    ],
)
def test_industry_suggestions_use_an_unambiguous_description_and_exact_code(classifications, expected):
    projection = middesk_prefill._project(
        {
            "names": [{"type": "legal", "name": "Synthetic LLC"}],
            "industry_classifications": classifications,
        },
        EIN,
    )
    assert projection is not None
    assert projection.model_dump()["industry"] == expected


@pytest.mark.parametrize(
    "candidates",
    [
        [address(["registered-agent", "primary"]), address(["home", "operating"]), address(["mailing"])],
        [address(["headquarters"]), address(["headquarters"], "Another location")],
        [{**address(["primary"]), "state": "Other"}],
        [{**address(["primary"]), "property_type": "RESIDENTIAL"}],
        [{**address(["primary"]), "is_registered_agent": True}],
    ],
)
def test_unusable_or_ambiguous_addresses_are_omitted(candidates):
    projection = middesk_prefill._project(
        {
            "names": [{"type": "legal", "name": "Synthetic LLC"}],
            "formation": {"entity_type": "TRUST", "formation_date": "2020-13-55"},
            "addresses": candidates,
        },
        EIN,
    )
    assert projection is not None
    assert projection.address is None
    assert projection.entity_type is None
    assert projection.formation_date is None


@pytest.mark.parametrize(
    "tin",
    [{"tin_type": "SSN"}, {"last_four": "1111"}, {"tin": "29-1000000", "last_four": "0382"}],
)
def test_conflicting_tax_identity_does_not_suggest_another_business(tin):
    payload = {"names": [{"type": "legal", "name": "Synthetic LLC"}], "tin": tin}
    assert middesk_prefill._project(payload, EIN) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "content", "expected"),
    [
        (200, b"null", "no_match"),
        (200, b'{"names":[]}', "no_match"),
        (200, b"{bad JSON", "unavailable"),
        (200, b" " * (middesk_prefill.MAX_RESPONSE_BYTES + 1), "unavailable"),
        (429, b'{"message":"private provider metadata"}', "unavailable"),
        (401, b'{"message":"private provider metadata"}', "unavailable"),
        (503, b'{"message":"private provider metadata"}', "unavailable"),
    ],
    ids=["null", "no-legal-name", "malformed", "oversized", "throttled", "unauthorized", "outage"],
)
async def test_provider_failure_and_no_match_are_safe_fallbacks(code, content, expected):
    def respond(_request):
        return httpx.Response(code, content=content)

    result = await middesk_prefill.lookup(EIN, KEY, transport=httpx.MockTransport(respond))
    assert result.model_dump() == {"status": expected, "suggestions": None}



@pytest.mark.asyncio
async def test_provider_redirect_does_not_forward_ein_or_key():
    seen = []

    def respond(request):
        seen.append(request.url)
        return httpx.Response(307, headers={"Location": "https://example.invalid/prefill"})

    result = await middesk_prefill.lookup(EIN, KEY, transport=httpx.MockTransport(respond))
    assert result.status == "unavailable"
    assert seen == [httpx.URL(middesk_prefill.URL)]
