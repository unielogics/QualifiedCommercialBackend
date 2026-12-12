"""Business-time deadlines for a submitted UltraFlex case."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
OPEN = time(9)
CLOSE = time(18)
DECISION_TIME = timedelta(hours=2)


def next_open(moment: datetime) -> datetime:
    local = moment.astimezone(EASTERN)
    while True:
        if local.weekday() < 5 and local.time() < CLOSE:
            return max(local, datetime.combine(local.date(), OPEN, EASTERN))
        local = datetime.combine(local.date() + timedelta(days=1), OPEN, EASTERN)


def decision_deadline(submitted_at: datetime) -> datetime:
    position = next_open(submitted_at)
    remaining = DECISION_TIME
    while True:
        close = datetime.combine(position.date(), CLOSE, EASTERN)
        available = close - position
        if remaining <= available:
            return (position + remaining).astimezone(UTC)
        remaining -= available
        position = next_open(close)


def remaining_business_seconds(now: datetime, deadline: datetime) -> int:
    position = next_open(now)
    end = deadline.astimezone(EASTERN)
    elapsed = timedelta()
    while position < end:
        close = datetime.combine(position.date(), CLOSE, EASTERN)
        elapsed += min(close, end) - position
        position = next_open(close)
    return int(elapsed.total_seconds())
