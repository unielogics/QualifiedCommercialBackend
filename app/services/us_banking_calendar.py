"""Federal Reserve Banks operating days, not the federal-employee calendar.

Source: https://www.frbservices.org/about/holiday-schedules/
Saturday holidays leave the preceding Friday OPEN; Sunday observes Monday.
"""
from datetime import date, timedelta


def _nth(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + (n - 1) * 7)


def holidays(year):
    fixed = [date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25)]
    observed = {day + timedelta(days=1) if day.weekday() == 6 else day for day in fixed}
    # Last Monday in May.
    memorial = date(year, 6, 1) - timedelta(days=1)
    memorial -= timedelta(days=memorial.weekday())
    return observed | {_nth(year, 1, 0, 3), _nth(year, 2, 0, 3), memorial,
        _nth(year, 9, 0, 1), _nth(year, 10, 0, 2), _nth(year, 11, 3, 4)}


def is_banking_day(day):
    return day.weekday() < 5 and day not in holidays(day.year)


def add_banking_days(day, count=3):
    if not isinstance(day, date) or count < 0 or count > 366:
        raise ValueError("A closing date and bounded nonnegative day count are required")
    result = day
    while count:
        result += timedelta(days=1)
        if is_banking_day(result):
            count -= 1
    return result
