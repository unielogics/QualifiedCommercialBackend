"""Read-only Meta ad delivery. No QC file or applicant information enters the request."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

_GRAPH = "https://graph.facebook.com"
_ZONE = "America/New_York"
_ID = re.compile(r"[1-9][0-9]{0,19}")
_CURSOR = re.compile(r"[a-zA-Z0-9_./+~-]{1,2048}={0,2}")
_PAGE_SIZE = 250
_MAX_PAGES = 100
_MAX_BYTES = 1_000_000
_TIMEOUT = 120
_BASE_FIELDS = "account_id,account_currency,date_start,date_stop,spend,clicks,impressions"
_FIELDS = {
    "ad": _BASE_FIELDS + ",campaign_id,adset_id,ad_id",
    "campaign": _BASE_FIELDS + ",campaign_id",
    "account": _BASE_FIELDS,
}
_Code = Literal["authorization", "rate_limit", "unavailable", "invalid_response"]
_Measures = tuple[int, int, int]
_ZERO = (0, 0, 0)


class MetaAdsError(Exception):
    """A bounded category suitable for sync status. Never propagate a raw Graph error."""

    def __init__(self, code: _Code):
        self.code = code
        super().__init__(code)


def _require(condition: object) -> None:
    if not condition:
        raise MetaAdsError("invalid_response")


def _object(items: list[tuple[str, object]]) -> dict:
    obj = dict(items)
    _require(len(obj) == len(items))
    return obj


def _error(status: int, data: dict) -> _Code:
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if type(code) is int:
        if code in {4, 17, 32, 341, 613, 80000, 80004}:
            return "rate_limit"
        if code in {3, 10, 102, 190} or 200 <= code <= 299:
            return "authorization"
    if status in {401, 403}:
        return "authorization"
    if isinstance(error, dict) and error.get("is_transient") is True:
        return "unavailable"
    return "invalid_response"


async def _get(
    transport: httpx.AsyncBaseTransport, url: str, token: str, params: dict[str, str]
) -> dict:
    # A single transport request bypasses the client's URL logging, cookie jar and
    # redirect handling. Never follow a Graph paging URL or put the token in a URL.
    request = httpx.Request(
        "GET",
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
        extensions={"timeout": httpx.Timeout(15).as_dict()},
    )
    response = await transport.handle_async_request(request)
    try:
        status = response.status_code
        if status == 429:
            raise MetaAdsError("rate_limit")
        if status >= 500 or status == 408:
            raise MetaAdsError("unavailable")
        _require(status == 200 or 400 <= status < 500)
        _require("content-range" not in response.headers)
        _require(response.headers.get("content-encoding", "identity").lower() == "identity")
        length = response.headers.get("content-length")
        if length is not None:
            _require(length.isascii() and length.isdecimal() and int(length) <= _MAX_BYTES)
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            _require(len(raw) + len(chunk) <= _MAX_BYTES)
            raw.extend(chunk)
        _require(length is None or len(raw) == int(length))
        try:
            payload = json.loads(raw, object_pairs_hook=_object)
        except ValueError:
            raise MetaAdsError(_error(status, {})) from None
        _require(isinstance(payload, dict))
        if status != 200 or "error" in payload:
            raise MetaAdsError(_error(status, payload))
        return payload
    finally:
        await response.aclose()


def _id(value: object) -> str:
    _require(isinstance(value, str) and _ID.fullmatch(value))
    return value


def _count(value: object) -> int:
    _require(type(value) in {str, int} and re.fullmatch(r"(?:0|[1-9][0-9]{0,14})", str(value)))
    return int(value)


def _measures(row: dict) -> _Measures:
    # USD only. Never round a fractional cent to force a reconciliation.
    amount = row["spend"]
    _require(
        isinstance(amount, str)
        and re.fullmatch(r"(0|[1-9][0-9]{0,11})(\.[0-9]{1,2}0{0,4})?", amount)
    )
    dollars, _, fraction = amount.partition(".")
    cents = int(dollars) * 100 + int(fraction[:2].ljust(2, "0"))
    return cents, _count(row["clicks"]), _count(row["impressions"])


def _plus(left: _Measures, right: _Measures) -> _Measures:
    return left[0] + right[0], left[1] + right[1], left[2] + right[2]


async def _read(
    transport: httpx.AsyncBaseTransport,
    base: str,
    account: str,
    token: str,
    start: date,
    end: date,
    level: str,
    *,
    period: bool = False,
) -> AsyncIterator[tuple[date, dict, _Measures]]:
    # No breakdown requests. Clicks are Meta Clicks (all), not link clicks.
    params = {
        "fields": _FIELDS[level],
        "level": level,
        "time_increment": "all_days" if period else "1",
        "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        "limit": str(_PAGE_SIZE),
    }
    columns = set(_FIELDS[level].split(","))
    seen = set()
    for _ in range(_MAX_PAGES):
        page = await _get(transport, base + "/insights", token, params)
        rows = page.get("data")
        _require(isinstance(rows, list) and len(rows) <= _PAGE_SIZE)
        for row in rows:
            _require(isinstance(row, dict) and row.keys() == columns)
            _require(row["account_id"] == account and row["account_currency"] == "USD")
            day = date.fromisoformat(row["date_start"])
            _require(row["date_start"] == day.isoformat())
            if period:
                _require(day == start and row["date_stop"] == end.isoformat())
            else:
                _require(start <= day <= end and row["date_start"] == row["date_stop"])
            yield day, row, _measures(row)
        paging = page.get("paging", {})
        _require(isinstance(paging, dict))
        if "next" not in paging:
            return
        cursors = paging.get("cursors")
        _require(isinstance(paging["next"], str) and paging["next"] and isinstance(cursors, dict))
        after = cursors.get("after")
        _require(isinstance(after, str) and _CURSOR.fullmatch(after) and token not in after)
        _require(after not in seen)
        seen.add(after)
        params["after"] = after
    raise MetaAdsError("invalid_response")


async def _delivery(
    transport: httpx.AsyncBaseTransport,
    base: str,
    account: str,
    token: str,
    start: date,
    end: date,
) -> list[dict]:
    info = await _get(transport, base, token, {"fields": "account_id,currency,timezone_name"})
    _require(info.get("account_id") == account and info.get("currency") == "USD")
    _require(info.get("timezone_name") == _ZONE)
    _require("id" not in info or info["id"] == "act_" + account)

    result = []
    ads, groups = {}, {}
    seen = set()
    campaigns, days = {}, {}
    total = _ZERO
    source = (transport, base, account, token, start, end)
    async for day, row, measures in _read(*source, "ad"):
        campaign, group, ad = (_id(row[key]) for key in ("campaign_id", "adset_id", "ad_id"))
        _require((day, ad) not in seen)
        seen.add((day, ad))
        _require(groups.setdefault(group, campaign) == campaign)
        _require(ads.setdefault(ad, group) == group)
        key = (day, campaign)
        campaigns[key] = _plus(campaigns.get(key, _ZERO), measures)
        days[day] = _plus(days.get(day, _ZERO), measures)
        total = _plus(total, measures)
        result.append(
            {
                "day": day,
                "campaign_id": campaign,
                "adset_id": group,
                "ad_id": ad,
                "spend_cents": measures[0],
                "clicks": measures[1],
                "impressions": measures[2],
            }
        )

    # Three independent control queries. A sparse day with no delivery is only
    # accepted if all three levels reconcile. No fabricated ad/date rows.
    for level, expected in (("campaign", campaigns), ("account", days)):
        checked = set()
        async for day, row, measures in _read(*source, level):
            key = (day, _id(row["campaign_id"])) if level == "campaign" else day
            _require(key not in checked and expected.get(key, _ZERO) == measures)
            checked.add(key)
        _require(expected.keys() <= checked)
    period = [values async for _, _, values in _read(*source, "account", period=True)]
    _require(period == [total])
    return result


async def fetch_delivery(
    *, account_id: str, token: str, version: str, start: date, end: date
) -> list[dict]:
    """Validate 1–366 closed New York days atomically before exposing pooled delivery."""
    _id(account_id)
    _require(isinstance(version, str) and re.fullmatch(r"v[1-9][0-9]\.0", version))
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_./+~-]{1,8192}={0,2}", token):
        raise MetaAdsError("authorization")
    _require(type(start) is date and type(end) is date and 0 <= (end - start).days < 366)
    _require(end < datetime.now(ZoneInfo(_ZONE)).date())
    base = f"{_GRAPH}/{version}/act_{account_id}"
    try:
        async with (
            asyncio.timeout(_TIMEOUT),
            httpx.AsyncHTTPTransport(trust_env=False) as transport,
        ):
            return await _delivery(transport, base, account_id, token, start, end)
    except MetaAdsError as exc:
        reason = exc.code
    except (httpx.HTTPError, OSError, TimeoutError):
        reason = "unavailable"
    except (ValueError, TypeError, RecursionError, OverflowError, httpx.InvalidURL):
        reason = "invalid_response"
    # Do not preserve a provider response, request, URL, token or transport traceback.
    raise MetaAdsError(reason)
