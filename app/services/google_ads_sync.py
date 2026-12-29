"""One closed-day Google Ads refresh on the existing single-worker QC scheduler."""

import asyncio
import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

from app.config import get_settings
from app.db import SessionLocal
from app.models.google_spend import GoogleSpendCache
from app.services.google_ads_reader import Unavailable, fetch_reports, require
from app.services.google_spend import NY, GoogleInput, save

log = logging.getLogger(__name__)
START = date(2026, 12, 15)
SUFFIX = (
    "utm_source=google&utm_medium=cpc&utm_campaign=ultraflex_search&utm_content=core_en"
    "&campaign_id={campaignid}&ad_group_id={adgroupid}&ad_id={creative}"
)
DESTINATIONS = frozenset(
    {
        "https://www.qualifiedcommercial.com/ultraflex",
        "https://qualifiedcommercial.com/academy/how-to-apply-for-a-small-business-loan",
    }
)


def _id(s):
    require(isinstance(s, str) and re.fullmatch(r"[1-9][0-9]{0,19}", s))
    return s


def _number(s):
    # Metrics in the Ads REST JSON projection are int64 decimal strings.
    require(isinstance(s, str) and re.fullmatch(r"0|[1-9][0-9]{0,18}", s))
    return int(s)


class Metrics(NamedTuple):
    micros: int = 0
    clicks: int = 0
    impressions: int = 0

    def __add__(self, other):
        return Metrics(
            self.micros + other.micros,
            self.clicks + other.clicks,
            self.impressions + other.impressions,
        )

    def as_cents(self):
        # Round only native channel-day spend, half up. No floating-point conversions.
        return dict(
            spend_cents=(self.micros + 5_000) // 10_000,
            clicks=self.clicks,
            impressions=self.impressions,
        )


def _metrics(row):
    return Metrics(
        *(_number(row["metrics"][key]) for key in ("costMicros", "clicks", "impressions"))
    )


def _date(row):
    day = row["segments"]["date"]
    parsed = date.fromisoformat(day)
    require(day == parsed.isoformat())
    return parsed


def _clean(item):
    return not item.get("trackingUrlTemplate") and item.get("finalUrlSuffix", "") in ("", SUFFIX)


def _destination(group, ad):
    urls = ad.get("finalUrls")
    mobile = ad.get("finalMobileUrls", [])
    return (
        _clean(group)
        and _clean(ad)
        and isinstance(urls, list)
        and bool(urls)
        and isinstance(mobile, list)
        and all(url in DESTINATIONS for url in [*urls, *mobile])
    )


def _digest(kind, start, end, rows):
    # Hash a deterministic native projection, independent of delivery order.
    payload = json.dumps(
        [
            kind,
            start.isoformat(),
            end.isoformat(),
            sorted(json.dumps(row, sort_keys=True, separators=(",", ":")) for row in rows),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def reconcile(config, now, reports):
    """Reconcile independent native controls in micros before deriving any cents."""
    control, daily, campaigns, ads = reports
    account = config.google_ads_customer_id
    approved = _id(config.google_ads_search_campaign_id)
    end = now.astimezone(NY).date() - timedelta(days=1)
    require(0 <= (end - START).days < 366)
    for row in (control, *daily, *campaigns, *ads):
        require(row["customer"]["id"] == account)
    for row in (control, *daily):
        require(
            row["customer"]["currencyCode"] == "USD"
            and row["customer"]["timeZone"] == "America/New_York"
        )

    days = [START + timedelta(days=i) for i in range((end - START).days + 1)]
    native = {_date(row): _metrics(row) for row in daily}
    total = _metrics(control)
    require(len(daily) == len(days) and set(native) == set(days))
    require(sum(native.values(), Metrics()) == total)

    channels = {}
    by_day = defaultdict(Metrics)
    search = {}
    placements = set()
    approved_only = _clean(control["customer"])
    for row in campaigns:
        d, campaign = _date(row), row["campaign"]
        cid = _id(campaign["id"])
        channel = campaign["advertisingChannelType"]
        require(d in native and channel in {"SEARCH", "PERFORMANCE_MAX"})
        require(channels.setdefault(cid, channel) == channel)
        require((d, cid) not in placements)
        placements.add((d, cid))
        amount = _metrics(row)
        by_day[d, channel] += amount
        if channel == "SEARCH":
            search[d, cid] = amount
            approved_only &= (
                cid == approved and _clean(campaign) and campaign.get("finalUrlSuffix") == SUFFIX
            )
    groups, seen = {}, set()
    ad_totals = defaultdict(Metrics)
    for row in ads:
        d, cid = _date(row), _id(row["campaign"]["id"])
        group, ad = row["adGroup"], row["adGroupAd"]["ad"]
        gid, aid = _id(group["id"]), _id(ad["id"])
        require((d, cid) in search and groups.setdefault(gid, cid) == cid)
        require((d, gid, aid) not in seen)
        seen.add((d, gid, aid))
        ad_totals[d, cid] += _metrics(row)
        approved_only &= _destination(group, ad)
    for key, value in search.items():
        require(ad_totals[key] == value)
    approved_only &= bool(ads) and channels.get(approved) == "SEARCH"

    for d in days:
        require(by_day[d, "SEARCH"] + by_day[d, "PERFORMANCE_MAX"] == native[d])
    # Only after every micro, click and impression reconciles, round each
    # channel-day once. Larger USD views sum those cents, so an independently
    # rounded period can differ. Never assign a residual penny to an ad or channel.
    evidence = []
    for d in days:
        s = by_day[d, "SEARCH"].as_cents()
        p = by_day[d, "PERFORMANCE_MAX"].as_cents()
        # Empty channel rows can contribute zero only after the full native
        # customer day reconciles in all three metrics. No publisher splits.
        mapped = [dict(content="core_en", campaign_id=approved, **s)] if approved_only else []
        evidence.append(
            dict(
                day=d.isoformat(),
                search=s,
                pmax=p,
                mapped=mapped,
                spend_cents=s["spend_cents"] + p["spend_cents"],
                clicks=native[d].clicks,
                impressions=native[d].impressions,
            )
        )

    result = GoogleInput.model_validate(
        dict(
            account_id=account,
            timezone="America/New_York",
            currency="USD",
            observed_at_utc=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            campaign_sha256=_digest("v26-campaign", START, end, [control, *daily, *campaigns]),
            ad_sha256=_digest("v26-ad", START, end, ads),
            days=evidence,
            spend_cents=sum(row["spend_cents"] for row in evidence),
            clicks=total.clicks,
            impressions=total.impressions,
        )
    )
    result.snapshot()
    return result


async def sync(config, now):
    end = now.astimezone(NY).date() - timedelta(days=1)
    require(0 <= (end - START).days < 366)
    require(
        re.fullmatch(r"[0-9]{10}", config.google_ads_customer_id)
        and int(config.google_ads_customer_id)
    )
    _id(config.google_ads_search_campaign_id)
    async with SessionLocal() as db:
        row = await db.get(GoogleSpendCache, 1)
        if row:
            require(row.account_id == config.google_ads_customer_id)
            if row.closed_through >= end:
                return "current"
    async with asyncio.timeout(720):
        reports = await asyncio.to_thread(fetch_reports, config, START, end)
    data = reconcile(config, now, reports)
    async with SessionLocal.begin() as db:
        saved = await save(db, data)
    return "saved" if saved else "unchanged"


async def refresh_google():
    """No browser dependency, credentials in logs, or fallback to fabricated totals."""
    try:
        config = get_settings()
        if not config.google_ads_enabled:
            return "disabled"
        return await sync(config, datetime.now(UTC))
    except Exception as exc:
        # Never propagate a provider error response or traceback to scheduler logs.
        code = "unavailable"
        if isinstance(exc, Unavailable) and exc.args in (("access",), ("quota",)):
            code = exc.args[0]
        log.warning("Google reporting %s. Retained prior reviewed totals.", code)
        return code
