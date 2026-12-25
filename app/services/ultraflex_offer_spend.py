"""Read only reviewed, fully allocated daily spend for the two offer pages.

A pooled ad total cannot reveal how much was spent sending people to the
offer instead of direct intake. Never apportion a pooled total by visit share.
"""

import csv
import logging
import re
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.schemas.file_overview import FileOverviewPeriod
from app.services.ultraflex_offer_labels import FIELDS, PLACEMENTS, offer_labels

type Cohort = tuple[str, str, str, str]
type DailySpend = dict[tuple[date, Cohort], Decimal]
HEADER = [
    "day",
    "timezone",
    "currency",
    "destination",
    "source",
    "medium",
    "campaign",
    "content",
    "spend_usd",
]
_LIMIT = 2_000_000
log = logging.getLogger(__name__)


def parse_spend(text: str, period: FileOverviewPeriod) -> DailySpend:
    rows = csv.reader(StringIO(text), strict=True)
    if next(rows, []) != HEADER:
        raise ValueError("Invalid headers")
    result: DailySpend = {}
    zones = {}
    seen = set()
    scope = {}
    for row in rows:
        if len(row) != len(HEADER):
            raise ValueError("Invalid column count")
        day, zone, currency, destination, source, medium, campaign, content, amount = row
        key = (source, medium, campaign, content)
        if not offer_labels(dict(zip(FIELDS, key, strict=True))):
            raise ValueError("Unknown creative")
        if destination != "ultraflex_offer" or currency != "USD":
            raise ValueError("Wrong destination or currency")
        when = date.fromisoformat(day)
        if day != when.isoformat() or not re.fullmatch(
            r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?", amount
        ):
            raise ValueError("Invalid day or amount")
        if (when, key) in seen:
            raise ValueError("Multiple totals for the same cohort and day")
        seen.add((when, key))
        # One reporting clock per publisher family, even when placements differ.
        if campaign not in zones:
            ZoneInfo(zone)
            zones[campaign] = zone
        if zones[campaign] != zone:
            raise ValueError("Conflicting account time zones")
        if scope.setdefault((when, campaign, content), source in PLACEMENTS) != (
            source in PLACEMENTS
        ):
            raise ValueError("Overlapping platform and pooled spend")
        if zone == period.timezone and period.date_from <= when <= period.date_to:
            result[when, key] = Decimal(amount)
    return result


def read_spend(filename: str, period: FileOverviewPeriod) -> DailySpend:
    """A missing or malformed snapshot must never manufacture zero-dollar leads."""
    if not filename:
        return {}
    try:
        path = Path(filename)
        if not path.is_absolute() or filename.startswith(("//", "\\\\")) or path.suffix != ".csv":
            raise ValueError("Expected a local CSV path")
        if not path.is_file():
            raise ValueError("Missing CSV")
        with path.open("rb") as source:
            data = source.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise ValueError("Oversized CSV")
        return parse_spend(data.decode("utf-8-sig"), period)
    except (ValueError, OSError, csv.Error, ZoneInfoNotFoundError):
        log.warning("UltraFlex offer spend snapshot unavailable or invalid. Withholding costs.")
        return {}


def complete_totals(
    spend: DailySpend, period: FileOverviewPeriod, visited: set[tuple[date, Cohort]]
) -> dict[Cohort, Decimal]:
    """Require complete dates, including no-visit days, at the same precision."""
    days = (period.date_to - period.date_from).days + 1
    observed = {(day, key[2:], key[0] in PLACEMENTS) for day, key in visited}
    totals = {}
    coverage = {}
    for (day, key), amount in spend.items():
        if (day, key[2:], key[0] not in PLACEMENTS) in observed:
            # A placement subtotal cannot cover unspecified visits and vice versa.
            continue
        totals[key] = totals.get(key, Decimal(0)) + amount
        coverage[key] = coverage.get(key, 0) + 1
    return {key: total for key, total in totals.items() if coverage[key] == days}
