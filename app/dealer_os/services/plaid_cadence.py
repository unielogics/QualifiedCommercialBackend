"""Audit monitoring clocks. Funding's separate 30-day policy stays unchanged."""
from __future__ import annotations

from calendar import monthrange
from datetime import UTC, datetime, timedelta
from typing import Literal

from ..models import DealerPlaidItem

RefreshCadence = Literal[
    "daily", "every_3_days", "every_5_days", "weekly", "biweekly", "monthly"
]
_DAYS = {"daily": 1, "every_3_days": 3, "every_5_days": 5, "weekly": 7, "biweekly": 14}


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def next_activity(anchor: datetime, cadence: str) -> datetime:
    anchor = utc(anchor)
    if cadence != "monthly":
        return anchor + timedelta(days=_DAYS[cadence])
    year = anchor.year + int(anchor.month == 12)
    month = anchor.month % 12 + 1
    day = min(anchor.day, monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


def update_deadline(item: DealerPlaidItem) -> None:
    """A statement callback must neither postpone nor accelerate an Assets order."""
    item.next_refresh_at = min(
        (utc(d) for d in (item.next_activity_at, item.next_statement_at) if d),
        default=None,
    )


def change_cadence(item: DealerPlaidItem, cadence: RefreshCadence, now: datetime) -> None:
    if cadence == item.refresh_cadence:
        return
    item.refresh_cadence = cadence
    if item.status != "active" or item.next_refresh_at is None:
        return
    # Retain any first pull or in-flight retry. Editing a schedule must not
    # move the last successful check forward, or order anything immediately.
    anchor = item.last_activity_at or item.last_pulled_at
    item.next_activity_at = max(next_activity(anchor, cadence), utc(now)) if anchor else utc(now)
    update_deadline(item)
