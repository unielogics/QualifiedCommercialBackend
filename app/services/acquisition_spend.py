"""Ingest reviewed ad delivery only. No account credentials, writes or platform calls."""

import csv
import logging
import os
import re
import stat
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.schemas.file_overview import FileOverviewPeriod
from app.services.pilot_campaign_attribution import safe_ad_metadata, safe_pilot_tags

HEADER = (
    "as_of_utc",
    "day",
    "timezone",
    "currency",
    "scope",
    "destination",
    "source",
    "medium",
    "campaign",
    "content",
    "campaign_id",
    "adset_id",
    "ad_group_id",
    "ad_id",
    "spend_usd",
    "clicks",
    "impressions",
)
_DESTINATIONS = {
    "ultraflex": {"ultraflex_direct", "ultraflex_offer"},
    "offer": {"ultraflex_offer"},
    "playbook": {"playbook"},
}
_ID_NAMES = HEADER[10:14]
_NY = "America/New_York"
_LIMIT = 4_000_000
_ROWS = 20_000
log = logging.getLogger(__name__)

# Same seven components as acquisition._Key. IDs remain strings through matching.
type Placement = tuple[str, str, str, str, str, str, str]
type Creative = tuple[str, str, str]
type DailyKey = tuple[date, Placement]


@dataclass(frozen=True, slots=True)
class Delivery:
    spend: Decimal | None = None
    clicks: int | None = None
    impressions: int | None = None

    def plus(self, other: "Delivery") -> "Delivery":
        if (
            self.spend is None
            or other.spend is None
            or self.clicks is None
            or other.clicks is None
            or self.impressions is None
            or other.impressions is None
        ):
            return Delivery()
        return Delivery(
            self.spend + other.spend,
            self.clicks + other.clicks,
            self.impressions + other.impressions,
        )


@dataclass(frozen=True, slots=True)
class Snapshot:
    status: Literal["unconfigured", "invalid", "ready"]
    source_as_of: dict[str, datetime] = field(default_factory=dict)
    rows: dict[tuple[date, str, str, Placement], Delivery] = field(default_factory=dict)

    @property
    def as_of(self) -> datetime | None:
        return min(self.source_as_of.values(), default=None)

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(sorted(self.source_as_of))


def _placement(row: dict[str, str]) -> Placement:
    source, campaign, content = row["source"], row["campaign"], row["content"]
    family = "meta" if source in ("facebook", "instagram") else source
    # A Spanish creative is explicit first-party evidence. Neither the UI
    # language nor an aggregate Meta spend row establishes the placement.
    spanish = campaign == "ultraflex_es" or content == "core_es"
    if spanish and (row["scope"], row["destination"]) != ("ultraflex", "ultraflex_direct"):
        raise ValueError("Spanish creative requires direct UltraFlex coverage")
    if campaign == "ultraflex_es" and source not in ("facebook", "instagram"):
        raise ValueError("Spanish social spend requires a verified publisher")
    labels = {
        "utm_source": source if campaign == "ultraflex_es" else family,
        "utm_medium": row["medium"],
        "utm_campaign": campaign,
        "utm_content": content,
    }
    if not safe_pilot_tags(labels, campaign=campaign):
        raise ValueError("Unknown campaign or creative")
    if (row["scope"] == "playbook") != (campaign == "underwriting_secrets"):
        raise ValueError("Mismatched campaign and product")
    if family == "google":
        source = "google_search" if campaign == "ultraflex_search" else "google_pmax"
    ids = {name: row[name] for name in _ID_NAMES if row[name]}
    # The URL attribution filter drops unknown fields. The importer must instead
    # reject a row if any ID would be lost or assigned to the wrong platform.
    if ids and ("campaign_id" not in ids or safe_ad_metadata(ids, family) != ids):
        raise ValueError("Invalid hierarchy or ID")
    if source == "google_pmax" and ids.keys() - {"campaign_id"}:
        raise ValueError("Only campaign IDs are supported for Performance Max")
    return (source, campaign, content, *(row[name] for name in _ID_NAMES))


def _validate(text: str, now: datetime) -> Snapshot:
    if len(text.encode("utf-8")) > _LIMIT:
        raise ValueError("Oversized report")
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    local = ZoneInfo(_NY)
    if tuple(next(reader, ())) != HEADER:
        raise ValueError("Unrecognized headers")
    totals, exports, families = {}, {}, {}
    precision, placement_mode, identities, groups, levels = {}, {}, {}, {}, {}
    for index, data in enumerate(reader, 1):
        if index > _ROWS or len(data) != len(HEADER) or any(len(v) > 40 for v in data):
            raise ValueError("Row exceeds report limits")
        row = dict(zip(HEADER, data, strict=True))
        if row["timezone"] != _NY or row["currency"] != "USD":
            raise ValueError("Only New York dates and USD are supported")
        scope, destination = row["scope"], row["destination"]
        if destination not in _DESTINATIONS.get(scope, ()):
            raise ValueError("Mismatched scope and destination")
        stamp = datetime.fromisoformat(row["as_of_utc"])
        day = date.fromisoformat(row["day"])
        if (
            not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", row["as_of_utc"]
            )
            or day.isoformat() != row["day"]
            or stamp > now
            or day >= stamp.astimezone(local).date()
        ):
            raise ValueError("Invalid date or export time")
        key = _placement(row)
        source, campaign, content, campaign_id, adset_id, group_id, ad_id = key
        family = "google" if source.startswith("google_") else "meta"
        if families.setdefault(family, stamp) != stamp:
            raise ValueError("Use one export time per publisher")
        exports[source] = stamp
        if placement_mode.setdefault((campaign, content), source == "meta") != (source == "meta"):
            raise ValueError("Pooled and platform-specific rows overlap")
        # One level per creative across the entire file. A campaign aggregate
        # must not be added to the same campaign's ad-level rows.
        grain = (scope, tuple(map(bool, key[3:])))
        if precision.setdefault(key[:3], grain) != grain:
            raise ValueError("Conflicting coverage or overlapping breakdowns")
        if campaign_id:
            group = adset_id or group_id
            if group and groups.setdefault((family, group), campaign_id) != campaign_id:
                raise ValueError("Inconsistent campaign for group")
            # The same Meta ad may have separate Facebook and Instagram rows.
            # A single ID cannot silently charge two destinations or creatives.
            level = "ad" if ad_id else "group" if group else "campaign"
            hierarchy = (campaign, level, source == "meta")
            if levels.setdefault((family, campaign_id), hierarchy) != hierarchy:
                raise ValueError("Campaign or placement totals overlap")
            identity = (family, level, ad_id or group or campaign_id)
            mapping = (destination, campaign, content, campaign_id, group)
            if identities.setdefault(identity, mapping) != mapping:
                raise ValueError("Overlapping totals or conflicting ID mapping")
        amount, clicks, impressions = row["spend_usd"], row["clicks"], row["impressions"]
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?", amount) or not all(
            re.fullmatch(r"0|[1-9][0-9]{0,9}", v) for v in (clicks, impressions)
        ):
            raise ValueError("Invalid spend or delivery count")
        identity = (day, scope, destination, key)
        if identity in totals:
            raise ValueError("Duplicate daily row")
        totals[identity] = Delivery(Decimal(amount), int(clicks), int(impressions))
    if not totals:
        raise ValueError("Empty snapshot")
    return Snapshot("ready", exports, totals)


def parse_snapshot(text: str) -> Snapshot:
    """Validate the whole private export. Never return partial rows or echo input."""
    try:
        return _validate(text.removeprefix("\ufeff"), datetime.now(UTC))
    except (ValueError, OverflowError, csv.Error, ZoneInfoNotFoundError):
        raise ValueError("Invalid acquisition snapshot") from None


def read_snapshot(filename: str) -> Snapshot:
    """Read only a bounded regular local file, with no links or network addresses."""
    if not filename:
        return Snapshot("unconfigured")
    try:
        path = Path(filename)
        if (
            not path.is_absolute()
            or filename.replace("\\", "/").startswith("//")
            or path.suffix != ".csv"
            or ":" in str(path)[len(path.drive) :]
            or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
            or not stat.S_ISREG(path.stat().st_mode)
        ):
            raise ValueError("Expected a private local CSV")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT:
                raise ValueError("Expected a bounded regular file")
            raw = stream.read(_LIMIT + 1)
            if len(raw) != info.st_size:
                raise ValueError("Snapshot changed during read")
        return parse_snapshot(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        log.warning("Acquisition snapshot unavailable or invalid. Withholding delivery and costs.")
        return Snapshot("invalid")


def _ambiguous(known: set[Placement], imported: set[Placement]) -> set[Placement] | None:
    """Check hierarchy agreement without allocating any less precise traffic.

    A QC row without an ad ID can still count toward a campaign. If that row
    could belong to several ads, none of those ads has a reliable denominator.
    """
    if not imported:
        return None
    first = next(iter(imported))
    shape = tuple(i for i in range(3, 7) if first[i])
    overlaps = defaultdict(set)
    for key in known - imported:
        fields = tuple(i for i in shape if key[i])
        overlaps[fields].add(tuple(key[i] for i in fields))
    ambiguous = set()
    for fields, supplied in overlaps.items():
        matches = set()
        for row in imported:
            project = tuple(row[i] for i in fields)
            if project in supplied:
                matches.add(project)
                ambiguous.add(row)
        if supplied != matches:
            return None  # An observed campaign, group or ad is missing from the export.
    return ambiguous


def match_snapshot(
    snapshot: Snapshot, product: str, period: FileOverviewPeriod, observed: Iterable[DailyKey]
) -> dict[DailyKey, Delivery]:
    """Match the whole period before any channel filter. Never apportion by visits.

    Explicit null parent cells invalidate incomplete totals throughout this window.
    Organic and unknown traffic have no platform delivery and create no spend.
    """
    if snapshot.status != "ready" or product not in _DESTINATIONS or period.timezone != _NY:
        return {}
    days = (period.date_to - period.date_from).days + 1
    if not 1 <= days <= 366:
        raise ValueError("Unsupported reporting window")
    seen, exports = defaultdict(set), defaultdict(dict)
    modes = defaultdict(set)
    for day, key in observed:
        if period.date_from <= day <= period.date_to and key[1]:
            seen[key[:3]].add(tuple(key))
            modes[key[1:3]].add(key[0] == "meta")
    for (day, scope, destination, key), value in snapshot.rows.items():
        if destination not in _DESTINATIONS[product]:
            continue
        modes[key[1:3]].add(key[0] == "meta")
        # Even a wholly absent window needs an explicit row for every
        # previously declared placement. Absence is not a verified zero.
        grouped = exports[key[:3]].setdefault((destination, key), {})
        if (scope == product or product == "offer") and period.date_from <= day <= period.date_to:
            grouped[day] = value

    result = {}
    for creative in sorted(seen.keys() | exports.keys()):
        entries = exports[creative]
        ambiguous = _ambiguous(seen[creative], {k for _, k in entries})
        parent = (*creative, "", "", "", "")
        if (
            ambiguous is None
            or len(modes[creative[1:]]) != 1
            or any(len(group) != days for group in entries.values())
        ):
            for offset in range(days):
                result[period.date_from + timedelta(days=offset), parent] = Delivery()
            continue
        for (_, key), group in entries.items():
            for day, amount in group.items():
                slot = (day, parent if key in ambiguous else key)
                result[slot] = result[slot].plus(amount) if slot in result else amount
    return result
