"""Mocked Graph reads only. Synthetic account, dates and amounts."""

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from app.services import meta_delivery_reader as meta

_ACCOUNT = "90071992547409931234"
_TOKEN = "mock_only_DoNotPrint_123"
_START, _END = date(2024, 3, 9), date(2024, 3, 11)
_ARGS = dict(account_id=_ACCOUNT, token=_TOKEN, version="v25.0", start=_START, end=_END)
_INFO = {"account_id": _ACCOUNT, "currency": "USD", "timezone_name": "America/New_York"}
_BASE = {
    "account_id": _ACCOUNT,
    "account_currency": "USD",
    "date_start": "2024-03-10",
    "date_stop": "2024-03-10",
    "spend": "2.04",
    "clicks": "5",
    "impressions": "60",
}
_AD = _BASE | {"campaign_id": "11", "adset_id": "17", "ad_id": "90071992547409931113"}
_CAMPAIGN = _BASE | {"campaign_id": "11"}
_TOTAL = _BASE | {"date_start": _START.isoformat(), "date_stop": _END.isoformat()}
_NEXT = {
    "next": "https://untrusted.invalid/?access_token=" + _TOKEN,
    "cursors": {"after": "forward+/="},
}


def _page(*rows):
    return {"data": list(rows)}


def _responses():
    return [
        dict(_INFO),
        _page(dict(_AD)),
        _page(dict(_CAMPAIGN)),
        _page(dict(_BASE)),
        _page(dict(_TOTAL)),
    ]


@pytest.fixture
def mock(monkeypatch):
    requests = []

    async def run(*items, **config):
        requests.clear()
        pending = iter(items)

        async def handler(request):
            requests.append(request)
            assert request.method == "GET" and request.url.host == "graph.facebook.com"
            assert (
                request.url.scheme == "https"
                and request.headers["authorization"] == "Bearer " + _TOKEN
            )
            assert "access_token" not in str(request.url) and _TOKEN not in str(request.url)
            assert request.content == b"" and "cookie" not in request.headers
            assert request.headers["accept-encoding"] == "identity"
            assert request.extensions["timeout"]["read"] <= 15
            item = next(pending, None)
            assert item is not None, "Unexpected extra Graph call"
            if isinstance(item, Exception):
                raise item
            if callable(item):
                return await item(request)
            return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)

        def transport(*, trust_env):
            assert trust_env is False
            return httpx.MockTransport(handler)

        monkeypatch.setattr(meta.httpx, "AsyncHTTPTransport", transport)
        result = await meta.fetch_delivery(**(_ARGS | config))
        assert not list(pending)
        return result

    async def fail(*items, code="invalid_response", **config):
        with pytest.raises(meta.MetaAdsError) as err:
            await run(*items, **config)
        exc = err.value
        assert exc.code == str(exc) == code
        assert exc.__cause__ is exc.__context__ is None
        assert _TOKEN not in repr(exc)

    run.requests = requests
    run.fail = fail
    return run


async def test_only_get_fixed_fields_opaque_cursor_no_redirect_no_token_logs(mock, caplog):
    caplog.set_level(logging.DEBUG)
    rows = await mock(
        _INFO | {"id": f"act_{_ACCOUNT}"},
        _page() | {"paging": _NEXT},
        _page(_AD) | {"paging": {"cursors": {"after": "last"}}},
        _page(_CAMPAIGN),
        _page(_BASE),
        _page(_TOTAL),
    )
    assert rows == [
        {
            "day": date(2024, 3, 10),
            "campaign_id": "11",
            "adset_id": "17",
            "ad_id": "90071992547409931113",
            "spend_cents": 204,
            "clicks": 5,
            "impressions": 60,
        }
    ]
    info, *calls = mock.requests
    base = f"/v25.0/act_{_ACCOUNT}"
    assert info.url.path == base
    assert dict(info.url.params) == {"fields": "account_id,currency,timezone_name"}
    types = [
        ("ad", _AD),
        ("ad", _AD),
        ("campaign", _CAMPAIGN),
        ("account", _BASE),
        ("account", _TOTAL),
    ]
    for index, (req, (level, expected_fields)) in enumerate(zip(calls, types, strict=True)):
        assert req.url.path == base + "/insights"
        params = dict(req.url.params)
        assert params.pop("level") == level
        assert params.pop("time_increment") == ("all_days" if index == 4 else "1")
        assert json.loads(params.pop("time_range")) == {
            "since": "2024-03-09",
            "until": "2024-03-11",
        }
        assert params.pop("limit") == "250"
        assert params.pop("after", None) == ("forward+/=" if index == 1 else None)
        assert set(params.pop("fields").split(",")) == expected_fields.keys()
        assert not params
    assert _TOKEN not in caplog.text and "forward" not in caplog.text


async def test_multiple_ads_and_campaigns_roll_up_once(mock):
    second = _AD | {"ad_id": "201", "spend": "0.01"}
    third = _AD | {"ad_id": "301", "campaign_id": "12", "adset_id": "18", "spend": "7.1000"}
    extra = _AD | {"date_start": "2024-03-11", "date_stop": "2024-03-11"}
    campaign = _CAMPAIGN | {"spend": "2.05", "clicks": 10, "impressions": "120"}
    other_campaign = _CAMPAIGN | {"campaign_id": "12", "spend": "7.10"}
    later = _BASE | {"date_start": "2024-03-11", "date_stop": "2024-03-11"}
    day = _BASE | {"spend": "9.15", "clicks": "15", "impressions": 180}
    total = _TOTAL | {"spend": "11.19", "clicks": 20, "impressions": "240"}
    result = await mock(
        _INFO,
        _page(_AD, second, third, extra),
        _page(campaign, other_campaign) | {"paging": _NEXT},
        _page(later | {"campaign_id": "11"}),
        _page(day, later),
        _page(total),
    )
    assert len(result) == 4 and sum(x["spend_cents"] for x in result) == 1119
    assert [(x["ad_id"], x["spend_cents"]) for x in result[1:3]] == [("201", 1), ("301", 710)]


async def test_same_aggregate_but_swapped_campaign_costs_rejected(mock):
    ad = _AD | {"campaign_id": "22", "adset_id": "32", "ad_id": "42", "spend": "9.99"}
    await mock.fail(
        _INFO,
        _page(_AD, ad),
        _page(_CAMPAIGN | {"spend": "9.99"}, _CAMPAIGN | {"campaign_id": "22"}),
        _page(_BASE | {"spend": "12.03", "clicks": "10", "impressions": "120"}),
        _page(_TOTAL | {"spend": "12.03", "clicks": "10", "impressions": "120"}),
    )


async def test_zero_and_missing_are_distinct(mock):
    zero = dict(spend="0", clicks="0", impressions="0")
    assert await mock(_INFO, _page(), _page(), _page(), _page(_TOTAL | zero)) == []
    assert (
        await mock(
            _INFO, _page(), _page(_CAMPAIGN | zero), _page(_BASE | zero), _page(_TOTAL | zero)
        )
        == []
    )
    await mock.fail(_INFO, _page(), _page(), _page(), _page())
    await mock.fail(_INFO, _page(), _page(), _page(), _page(_TOTAL))
    await mock.fail(_INFO, _page(), _page(_CAMPAIGN), _page(_BASE), _page(_TOTAL))


async def test_exact_period_bounds_required_even_with_balanced_sparse_days(mock):
    for change in ({"date_start": "2024-03-10"}, {"date_stop": "2024-03-10"}):
        await mock.fail(*_responses()[:-1], _page(_TOTAL | change))
    # The sparse window can represent a single genuine ad date only if every
    # ad date and control agrees. A second nonempty control day is not allowed.
    extra = _BASE | {"date_start": "2024-03-09", "date_stop": "2024-03-09"}
    await mock.fail(_INFO, _page(_AD), _page(_CAMPAIGN), _page(_BASE, extra), _page(_TOTAL))
    await mock.fail(
        _INFO, _page(_AD), _page(_CAMPAIGN), _page(_BASE), _page(_TOTAL | {"clicks": "9"})
    )
    result = await mock(*_responses())
    assert [entry["day"] for entry in result] == [date(2024, 3, 10)]


@pytest.mark.parametrize("level", [1, 2, 3, 4])
@pytest.mark.parametrize(
    "change", ["repeat", "missing", "currency", "account", "date", "clicks", "impressions", "spend"]
)
async def test_incomplete_duplicate_or_contradictory_levels_are_rejected(mock, level, change):
    source = _responses()
    row = source[level]["data"][0]
    if change == "repeat":
        source[level]["data"].append(row)
    elif change == "missing":
        source[level]["data"].clear()
    elif change == "currency":
        row["account_currency"] = "CAD"
    elif change == "account":
        row["account_id"] = "123"
    elif change == "date":
        row["date_stop"] = "2024-03-09"
    else:
        row[change] = "1"
    await mock.fail(*source)


@pytest.mark.parametrize(
    "delta",
    [
        {"id": "act_12"},
        {"currency": "EUR"},
        {"account_id": 901},
        {"timezone_name": "UTC"},
    ],
)
async def test_account_guard(mock, delta):
    await mock.fail(_INFO | delta)
    assert len(mock.requests) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"adset_id": "1e5"},
        {"campaign_id": ""},
        {"ad_id": 203},
        {"ad_id": "0013"},
        {"ad_id": "1" * 21},
        {"ad_id": "١"},
        {"spend": "1.2345"},
        {"spend": "-1.23"},
        {"spend": 2.04},
        {"spend": "2e2"},
        {"clicks": True},
        {"impressions": None},
        {"publisher_platform": "instagram"},
        {"date_start": "2024-03-01", "date_stop": "2024-03-01"},
        {"date_start": None},
    ],
)
async def test_unusable_values_fail_closed(mock, change):
    await mock.fail(_INFO, _page(_AD | change))


async def test_missing_clicks_and_midstream_id_changes_fail_closed(mock):
    await mock.fail(_INFO, _page({k: v for k, v in _AD.items() if k != "clicks"}))
    tomorrow = _AD | {"date_start": "2024-03-11", "date_stop": "2024-03-11"}
    await mock.fail(_INFO, _page(_AD, tomorrow | {"campaign_id": "31"}))
    await mock.fail(_INFO, _page(_AD, tomorrow | {"adset_id": "51"}))


@pytest.mark.parametrize(
    "options",
    [
        {"start": _END, "end": _START},
        {"end": _START + timedelta(days=366)},
        {"version": ""},
        {"version": "v27.0/ads"},
        {"version": " v22.0"},
        {"account_id": "act_123"},
        {"account_id": "/path"},
        {"start": datetime(2024, 1, 1)},
    ],
)
async def test_bad_shape_before_http(mock, options):
    await mock.fail(**options)
    assert not mock.requests


async def test_bad_credentials_before_http(mock):
    for token in ("", None, "broken\r\nvalue", _TOKEN + " "):
        await mock.fail(token=token, code="authorization")
        assert not mock.requests


@pytest.mark.parametrize(
    "instant,closed_day",
    [
        (datetime(2024, 3, 11, 3, 59, tzinfo=UTC), date(2024, 3, 9)),
        (datetime(2024, 3, 11, 4, 0, tzinfo=UTC), date(2024, 3, 10)),
        (datetime(2024, 11, 4, 4, 59, tzinfo=UTC), date(2024, 11, 2)),
        (datetime(2024, 11, 4, 5, 0, tzinfo=UTC), date(2024, 11, 3)),
    ],
)
async def test_closed_day_boundary_new_york_dst(mock, monkeypatch, instant, closed_day):
    class Clock:
        @classmethod
        def now(cls, zone):
            return instant.astimezone(zone)

    monkeypatch.setattr(meta, "datetime", Clock)
    today = closed_day + timedelta(days=1)
    await mock.fail(start=today, end=today)
    assert not mock.requests
    for length in (1, 366):
        first = closed_day - timedelta(days=length - 1)
        empty = _TOTAL | {
            "date_start": first.isoformat(),
            "date_stop": closed_day.isoformat(),
            "spend": "0",
            "clicks": "0",
            "impressions": "0",
        }
        assert (
            await mock(_INFO, _page(), _page(), _page(), _page(empty), start=first, end=closed_day)
            == []
        )


@pytest.mark.parametrize(
    "response,code",
    [
        (httpx.Response(400, json={"error": {"code": 190, "message": _TOKEN}}), "authorization"),
        (httpx.Response(401, text=_TOKEN), "authorization"),
        (httpx.Response(403, json={"error": {"code": 4}}), "rate_limit"),
        (httpx.Response(429), "rate_limit"),
        (httpx.Response(500), "unavailable"),
        (httpx.Response(200, json={"error": {"is_transient": True}}), "unavailable"),
        (httpx.ConnectTimeout(_TOKEN), "unavailable"),
        (httpx.Response(302, headers={"location": _NEXT["next"]}), "invalid_response"),
        (httpx.Response(206, json=_INFO), "invalid_response"),
        (httpx.Response(200, content=b'{"a":"1","a":"2"}'), "invalid_response"),
        (httpx.Response(200, content=b"not JSON"), "invalid_response"),
        (httpx.Response(200, json=_INFO, headers={"content-range": "partial"}), "invalid_response"),
        (httpx.Response(200, json=_INFO, headers={"content-length": "10"}), "invalid_response"),
    ],
)
async def test_sanitized_errors(mock, response, code, caplog):
    caplog.set_level(logging.DEBUG)
    await mock.fail(response, code=code)
    assert len(mock.requests) == 1 and _TOKEN not in caplog.text


async def test_bounds_and_paging(mock, monkeypatch):
    await mock.fail(_INFO, _page() | {"paging": _NEXT}, _page() | {"paging": _NEXT})
    for after in ("", "contains space", _TOKEN, "a" * 2049, "/?access_token=1"):
        await mock.fail(_INFO, _page() | {"paging": _NEXT | {"cursors": {"after": after}}})
    await mock.fail(_INFO, _page(*([_AD] * 251)))
    monkeypatch.setattr(meta, "_MAX_PAGES", 1)
    await mock.fail(_INFO, _page() | {"paging": _NEXT})
    monkeypatch.setattr(meta, "_MAX_BYTES", 5)
    await mock.fail(_INFO)
    monkeypatch.setattr(meta, "_TIMEOUT", 0.01)

    async def slow(_):
        await asyncio.sleep(1)

    await mock.fail(slow, code="unavailable")
