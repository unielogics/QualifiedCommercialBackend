"""Read daily, aggregate delivery only. No ad edits, lead records or customer data."""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

_GRAPH = "https://graph.facebook.com"
_ID = re.compile(r"[1-9][0-9]{0,31}")
_CURSOR = re.compile(r"[a-zA-Z0-9_./+~-]{1,2048}={0,2}")
_PAGE_SIZE = 250
_MAX_PAGES = 100
_MAX_BYTES = 2_000_000
_FIELDS = (
    "account_id,account_currency,ad_id,date_start,date_stop,spend,"
    "inline_link_clicks,outbound_clicks"
)
_ErrorCode = Literal["authorization", "rate_limit", "unavailable", "invalid_response"]


class MetaAdsError(Exception):
    """Safe for scheduler status. Never retain a Graph message, URL or original exception."""

    def __init__(self, code: _ErrorCode):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AdDay:
    day: date
    ad_id: str
    spend: Decimal
    link_clicks: int | None
    outbound_clicks: int | None


@dataclass(frozen=True)
class Delivery:
    timezone: str
    currency: str
    date_from: date
    date_to: date
    rows: list[AdDay]


def _require(valid: bool) -> None:
    if not valid:
        raise MetaAdsError("invalid_response")


def _object(pairs: list[tuple[str, object]]) -> dict:
    # A duplicated JSON key could otherwise silently replace an amount or a page.
    data = dict(pairs)
    _require(len(data) == len(pairs))
    return data


def _check_error(status: int, payload: dict) -> None:
    if status == 200 and "error" not in payload:
        return
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if type(code) is int:
        if code in {4, 17, 32, 341, 613, 80000, 80004}:
            raise MetaAdsError("rate_limit")
        if code in {3, 10, 102, 190} or 200 <= code <= 299:
            raise MetaAdsError("authorization")
    if status in {401, 403}:
        raise MetaAdsError("authorization")
    if isinstance(error, dict) and error.get("is_transient") is True:
        raise MetaAdsError("unavailable")
    raise MetaAdsError("invalid_response")


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, str]) -> dict:
    async with client.stream("GET", url, params=params) as response:
        status = response.status_code
        if status == 429:
            raise MetaAdsError("rate_limit")
        if status >= 500 or status == 408:
            raise MetaAdsError("unavailable")
        # No redirects, async job responses or partial content.
        _require(status == 200 or 400 <= status < 500)
        _require("content-range" not in response.headers)
        _require(response.headers.get("content-encoding", "identity").lower() == "identity")
        length = response.headers.get("content-length")
        if length is not None:
            _require(length.isascii() and length.isdecimal() and int(length) <= _MAX_BYTES)
        body = bytearray()
        async for chunk in response.aiter_bytes():
            _require(len(body) + len(chunk) <= _MAX_BYTES)
            body.extend(chunk)
        _require(length is None or int(length) == len(body))
        try:
            data = json.loads(body, object_pairs_hook=_object)
        except ValueError:
            if status in {401, 403}:
                raise MetaAdsError("authorization") from None
            raise
        _require(isinstance(data, dict))
        _check_error(status, data)
        return data


def _count(value: object) -> int | None:
    if value is None:
        return None
    _require(type(value) in (str, int) and re.fullmatch(r"[0-9]{1,19}", str(value)) is not None)
    number = int(value)
    _require(number <= 2**63 - 1)
    return number


def _row(raw: dict, account: str, currency: str, start: date, end: date) -> AdDay:
    _require(isinstance(raw, dict))
    _require(raw.get("account_id") == account and raw.get("account_currency") == currency)
    ad_id, day, spend = raw.get("ad_id"), raw.get("date_start"), raw.get("spend")
    _require(isinstance(ad_id, str) and _ID.fullmatch(ad_id) is not None)
    _require(isinstance(day, str) and day == raw.get("date_stop"))
    parsed = date.fromisoformat(day)
    _require(day == parsed.isoformat() and start <= parsed <= end)
    _require(
        isinstance(spend, str) and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,6})?", spend) is not None
    )

    # Outbound clicks are AdsActionStats. No breakdowns requested: never sum
    # attribution windows, infer zero for an omitted metric, or count generic leads.
    outbound = raw.get("outbound_clicks")
    clicks = None
    if outbound is not None:
        _require(isinstance(outbound, list) and len(outbound) <= 1)
        if outbound:
            entry = outbound[0]
            _require(isinstance(entry, dict) and entry.get("action_type") == "outbound_click")
            _require("value" in entry)
            clicks = _count(entry["value"])
    return AdDay(parsed, ad_id, Decimal(spend), _count(raw.get("inline_link_clicks")), clicks)


def _after(page: dict, token: str) -> str | None:
    # Only the presence of "next" signals another page. Graph can return
    # an empty intermediate page or a final "after" cursor without a next link.
    # Never use the server's paging URL: it can contain credentials.
    paging = page.get("paging", {})
    _require(isinstance(paging, dict))
    cursors = paging.get("cursors", {})
    _require(isinstance(cursors, dict))
    if "next" not in paging:
        return None
    _require(isinstance(paging["next"], str) and bool(paging["next"].strip()))
    cursor = cursors.get("after")
    _require(isinstance(cursor, str) and _CURSOR.fullmatch(cursor) is not None)
    _require(token not in cursor)
    return cursor


async def _delivery(
    client: httpx.AsyncClient, base: str, account_id: str, token: str, now: datetime, days: int
) -> Delivery:
    info = await _get(client, base, {"fields": "account_id,currency,timezone_name"})
    _require(info.get("account_id") == account_id)
    _require("id" not in info or info["id"] == "act_" + account_id)
    currency, timezone = info.get("currency"), info.get("timezone_name")
    _require(isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) is not None)
    _require(isinstance(timezone, str) and 0 < len(timezone) <= 128)
    _require(re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", timezone) is not None)
    _require(timezone != "localtime" and not timezone.startswith(("posix/", "right/")))
    end = now.astimezone(ZoneInfo(timezone)).date()
    start = end - timedelta(days=days - 1)
    params = {
        "fields": _FIELDS,
        "level": "ad",
        "time_increment": "1",
        "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        "limit": str(_PAGE_SIZE),
    }
    rows: list[AdDay] = []
    seen: set[tuple[date, str]] = set()
    cursors: set[str] = set()
    for _ in range(_MAX_PAGES):
        page = await _get(client, base + "/insights", params)
        data = page.get("data")
        _require(isinstance(data, list) and len(data) <= _PAGE_SIZE)
        for item in data:
            row = _row(item, account_id, currency, start, end)
            key = (row.day, row.ad_id)
            _require(key not in seen)
            seen.add(key)
            rows.append(row)
        after = _after(page, token)
        if after is None:
            return Delivery(timezone, currency, start, end, rows)
        _require(after not in cursors)
        cursors.add(after)
        params["after"] = after
    raise MetaAdsError("invalid_response")


async def fetch_delivery(
    *,
    account_id: str,
    token: str,
    version: str,
    days: int,
    now: datetime,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Delivery:
    """Return all pages or fail. The last account-local day includes today and is provisional."""
    _require(isinstance(account_id, str) and _ID.fullmatch(account_id) is not None)
    _require(isinstance(version, str) and re.fullmatch(r"v[1-9][0-9]\.0", version) is not None)
    _require(type(days) is int and 1 <= days <= 366)
    _require(isinstance(now, datetime) and now.utcoffset() is not None)
    if (
        not isinstance(token, str)
        or len(token) > 8192
        or not re.fullmatch(r"[a-zA-Z0-9_./+~-]+=*", token)
    ):
        raise MetaAdsError("authorization")
    base = f"{_GRAPH}/{version}/act_{account_id}"
    try:
        async with (
            asyncio.timeout(120),
            httpx.AsyncClient(
                headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                follow_redirects=False,
                trust_env=False,
                timeout=15,
                transport=transport,
            ) as client,
        ):
            return await _delivery(client, base, account_id, token, now, days)
    except MetaAdsError as exc:
        reason = exc.code
    except (httpx.HTTPError, TimeoutError, OSError):
        reason = "unavailable"
    except (ValueError, KeyError, OverflowError, RecursionError, httpx.InvalidURL):
        reason = "invalid_response"
    # Outside the handlers so exception chains cannot expose a response or token.
    raise MetaAdsError(reason)
