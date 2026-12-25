"""MockTransport only. No Meta account, real credentials or database required."""

import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from app.services import meta_ads_client as meta

_ACCOUNT = "12345678901234567890"
_TOKEN = "syntheticMetaToken_for_mock_transport"
_ARGS = {
    "account_id": _ACCOUNT,
    "version": "v27.0",
    "token": _TOKEN,
    "days": 2,
    # Just before midnight in New York on the US spring DST transition.
    "now": datetime(2026, 3, 9, 3, 59, tzinfo=UTC),
}
_INFO = {"account_id": _ACCOUNT, "currency": "USD", "timezone_name": "America/New_York"}
_ROW = {
    "ad_id": "88888888888888888888",
    "date_start": "2026-03-08",
    "date_stop": "2026-03-08",
    "account_id": _ACCOUNT,
    "account_currency": "USD",
    "spend": "19.830001",
    "inline_link_clicks": "7",
    "outbound_clicks": [{"action_type": "outbound_click", "value": "2"}],
}
_NEXT = {
    "next": "https://example.invalid/not-graph?access_token=" + _TOKEN,
    "cursors": {"after": "first+/="},
}


async def _fetch(*responses, **overrides):
    queue = iter(responses)
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == "graph.facebook.com"
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        assert _TOKEN not in str(request.url)
        assert "access_token" not in request.url.params
        assert not request.content
        item = next(queue, None)
        assert item is not None, "unexpected extra request"
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)

    result = await meta.fetch_delivery(**(_ARGS | overrides), transport=httpx.MockTransport(handle))
    assert not list(queue), "skipped expected request"
    return result, requests


async def _fails(*responses, code="invalid_response", **overrides):
    with pytest.raises(meta.MetaAdsError) as err:
        await _fetch(*responses, **overrides)
    assert err.value.code == str(err.value) == code
    assert _TOKEN not in repr(err.value)
    assert err.value.__cause__ is err.value.__context__ is None


async def test_fixed_host_fields_account_days_and_cursor_only(caplog):
    caplog.set_level(logging.DEBUG)
    yesterday = _ROW | {
        "date_start": "2026-03-07",
        "date_stop": "2026-03-07",
        "spend": "0",
        "inline_link_clicks": "0",
        "outbound_clicks": [{"action_type": "outbound_click", "value": 0}],
    }
    delivery, requests = await _fetch(
        _INFO | {"id": "act_" + _ACCOUNT},
        {"data": [yesterday], "paging": _NEXT},
        {"data": [], "paging": _NEXT | {"cursors": {"after": "second"}}},
        {"data": [_ROW], "paging": {"cursors": {"after": "final"}}},
    )
    assert delivery == meta.Delivery(
        "America/New_York",
        "USD",
        date(2026, 3, 7),
        date(2026, 3, 8),
        [
            meta.AdDay(date(2026, 3, 7), _ROW["ad_id"], Decimal("0"), 0, 0),
            meta.AdDay(date(2026, 3, 8), _ROW["ad_id"], Decimal("19.830001"), 7, 2),
        ],
    )
    path = f"/v27.0/act_{_ACCOUNT}"
    first, *pages = requests
    assert first.url.path == path
    assert dict(first.url.params) == {"fields": "account_id,currency,timezone_name"}
    assert len(pages) == 3
    for req, after in zip(pages, [None, "first+/=", "second"], strict=True):
        assert req.url.path == path + "/insights"
        params = dict(req.url.params)
        assert params.pop("after", None) == after
        assert params.pop("level") == "ad"
        assert params.pop("time_increment") == "1"
        assert params.pop("limit") == "250"
        assert json.loads(params.pop("time_range")) == {
            "since": "2026-03-07",
            "until": "2026-03-08",
        }
        assert set(params.pop("fields").split(",")) == set(_ROW)
        assert not params
    assert _TOKEN not in caplog.text


async def test_missing_clicks_remain_unknown_and_empty_delivery_is_valid():
    row = {k: v for k, v in _ROW.items() if "clicks" not in k}
    delivery, _ = await _fetch(_INFO, {"data": [row, row | {"ad_id": "2", "outbound_clicks": []}]})
    assert len(delivery.rows) == 2
    assert all(r.link_clicks is None and r.outbound_clicks is None for r in delivery.rows)
    empty, _ = await _fetch(_INFO, {"data": []}, days=1, now=datetime(2026, 3, 9, 4, tzinfo=UTC))
    assert empty.rows == []
    assert empty.date_to == empty.date_from == date(2026, 3, 9)


async def test_maximum_storage_values_round_trip():
    row = _ROW | {
        "ad_id": "1" * 32,
        "spend": "9999999999999999.999999",
        "inline_link_clicks": str(2**63 - 1),
    }
    delivery, _ = await _fetch(_INFO, {"data": [row]}, days=366)
    assert (delivery.date_to - delivery.date_from).days == 365
    assert delivery.rows[0].spend == Decimal(row["spend"])
    assert delivery.rows[0].link_clicks == 2**63 - 1


@pytest.mark.parametrize(
    "params",
    [
        {"account_id": "act_123"},
        {"account_id": "1/../../me"},
        {"account_id": "0"},
        {"account_id": "1" * 33},
        {"version": "v27.0?fields=people"},
        {"version": "v270.0"},
        {"version": "https://example.invalid"},
        {"days": 0},
        {"days": 367},
        {"days": True},
        {"now": datetime(2026, 3, 9)},
    ],
)
async def test_invalid_arguments_never_make_a_request(params):
    await _fails(**params)


@pytest.mark.parametrize("token", ["", "bad token", "x\r\nHost: example.invalid"])
async def test_invalid_credentials_never_make_a_request(token):
    await _fails(token=token, code="authorization")


@pytest.mark.parametrize(
    "changes",
    [
        {"account_id": 123},
        {"account_id": "1"},
        {"id": "act_3"},
        {"currency": None},
        {"currency": "usd"},
        {"currency": "EURO"},
        {"timezone_name": "No/SuchZone"},
        {"timezone_name": "../UTC"},
        {"timezone_name": "localtime"},
        {"timezone_name": "right/UTC"},
        {"timezone_name": ""},
    ],
)
async def test_wrong_account_or_metadata(changes):
    await _fails(_INFO | changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"account_id": "5"},
        {"account_currency": "EUR"},
        {"account_currency": None},
        {"ad_id": 12},
        {"ad_id": "01"},
        {"ad_id": "1" * 33},
        {"ad_id": "8567\n"},
        {"date_start": "2026-03-07"},
        {"date_start": "20260308", "date_stop": "20260308"},
        {"date_start": "2026-03-09", "date_stop": "2026-03-09"},
        {"date_start": "2026-03-06", "date_stop": "2026-03-06"},
        {"date_start": "2026-02-30", "date_stop": "2026-02-30"},
        {"spend": None},
        {"spend": 1.1},
        {"spend": "-1"},
        {"spend": "1e3"},
        {"spend": "NaN"},
        {"spend": "10000000000000000"},
        {"spend": "1.0000001"},
        {"inline_link_clicks": True},
        {"inline_link_clicks": "1.5"},
        {"inline_link_clicks": "-1"},
        {"inline_link_clicks": str(2**63)},
        {"outbound_clicks": {}},
        {"outbound_clicks": [{"action_type": "lead", "value": "1"}]},
        {"outbound_clicks": [{"action_type": "outbound_click"}]},
        {"outbound_clicks": [{"action_type": "outbound_click", "value": []}]},
        {"outbound_clicks": _ROW["outbound_clicks"] * 2},
    ],
)
async def test_bad_rows_abort_entire_snapshot(changes):
    await _fails(
        _INFO, {"data": [_ROW], "paging": _NEXT}, {"data": [_ROW | {"ad_id": "9"} | changes]}
    )


@pytest.mark.parametrize(
    "response",
    [
        [],
        {},
        {"data": {}},
        {"data": [None]},
        {"data": [_ROW, _ROW]},
        {"data": [], "paging": None},
        {"data": [], "paging": {"next": True}},
        {"data": [], "paging": {"next": "https://example.invalid"}},
        {"data": [], "paging": {"cursors": "bad"}},
        httpx.Response(200, content=b'{"data": [], "data": []}'),
        httpx.Response(200, content=b'{"data": ['),
        httpx.Response(206, json={"data": []}),
        httpx.Response(200, json={"data": []}, headers={"Content-Length": "984"}),
        httpx.Response(200, json={"data": []}, headers={"Content-Range": "bytes 0-10/984"}),
        httpx.Response(302, headers={"Location": "https://example.invalid?access_token=" + _TOKEN}),
    ],
)
async def test_bad_pages_and_redirects(response):
    await _fails(_INFO, response)


@pytest.mark.parametrize(
    "after", [None, 3, "", _TOKEN, "x" + _TOKEN, "a&access_token=z", "a%2Fb", "bad\n", "x" * 2050]
)
async def test_untrusted_cursors_never_enter_request_or_logs(after, caplog):
    caplog.set_level(logging.DEBUG)
    await _fails(_INFO, {"data": [_ROW], "paging": _NEXT | {"cursors": {"after": after}}})
    assert _TOKEN not in caplog.text


async def test_repeat_cursor_duplicate_across_pages_and_truncation(monkeypatch):
    await _fails(_INFO, {"data": [], "paging": _NEXT}, {"data": [], "paging": _NEXT})
    await _fails(_INFO, {"data": [_ROW], "paging": _NEXT}, {"data": [_ROW]})
    monkeypatch.setattr(meta, "_MAX_PAGES", 1)
    await _fails(_INFO, {"data": [_ROW], "paging": _NEXT})
    monkeypatch.setattr(meta, "_PAGE_SIZE", 1)
    await _fails(_INFO, {"data": [_ROW, _ROW | {"ad_id": "9"}]})
    monkeypatch.setattr(meta, "_MAX_BYTES", 500)
    await _fails(_INFO, httpx.Response(200, content=b'{"data": []}' + b" " * 501))


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (400, 190, "authorization"),
        (400, 200, "authorization"),
        (403, 10, "authorization"),
        (429, 0, "rate_limit"),
        (400, 4, "rate_limit"),
        (400, 80000, "rate_limit"),
        (403, 613, "rate_limit"),
        (503, 0, "unavailable"),
        (200, 190, "authorization"),
        (400, 100, "invalid_response"),
        (200, None, "invalid_response"),
    ],
)
async def test_sanitized_graph_failure(status, code, reason, caplog):
    caplog.set_level(logging.DEBUG)
    error = {"error": {"code": code, "message": "rejecting " + _TOKEN}}
    await _fails(_INFO, httpx.Response(status, json=error), code=reason)
    assert _TOKEN not in caplog.text


async def test_sanitized_transport_errors(caplog):
    caplog.set_level(logging.DEBUG)
    await _fails(httpx.Response(401, text=_TOKEN), code="authorization")
    await _fails(httpx.ReadTimeout(_TOKEN), code="unavailable")
    await _fails(httpx.ConnectError(_TOKEN), code="unavailable")
    await _fails(httpx.Response(400, json={"error": {"is_transient": True}}), code="unavailable")
    assert _TOKEN not in caplog.text


async def test_oversized_chunked_transfer_fails_before_final_chunk(monkeypatch):
    class Oversized(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"data": []}'
            yield b" " * 500
            pytest.fail("client kept reading after response exceeded byte limit")

    monkeypatch.setattr(meta, "_MAX_BYTES", 500)
    await _fails(_INFO, httpx.Response(200, stream=Oversized()))
