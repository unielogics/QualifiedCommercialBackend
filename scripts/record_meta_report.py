"""Record one operator-reviewed aggregate from UTF-8 JSON on standard input.

python -I -B scripts/record_meta_report.py (--reported | --verified-csv | --ads-manager) [--apply]

Dry runs validate without opening a database session. Reported amounts are
historical account context only. Verified CSV input must already have passed
private native-export reconciliation. Ads Manager mode accepts one closed day's
campaign controls from the signed-in tables. This command never reads a CSV or URL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from app.services.meta_ads_manager import AdsManagerInput
    from app.services.meta_spend import SpendReport

_LIMIT = 8_000_000
_MAX_ROWS = 25_000
_BASE = {"account_id", "date_from", "date_to", "native_total_cents"}
_ROW = {
    "day",
    "account_id",
    "campaign_id",
    "adset_id",
    "ad_id",
    "spend_cents",
    "clicks_all",
    "impressions",
}
_LABELS = {
    "prior_working_capital": "Prior 2-Year Working Capital",
    "education": "Education",
    "retarget": "UltraFlex Retarget",
    "social_growth": "Social Growth",
}
_USAGE = "Usage: record_meta_report (--reported | --verified-csv | --ads-manager) [--apply] < JSON"


def _require(valid: object) -> None:
    if not valid:
        raise ValueError("Invalid aggregate")


def _object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _not_integer(_value: str) -> None:
    raise ValueError("Invalid number")


def _integer(value: str) -> int:
    _require(re.fullmatch(r"0|[1-9][0-9]{0,15}", value))
    return int(value)


def _count(value: object) -> int:
    _require(type(value) is int and 0 <= value <= 9_007_199_254_740_991)
    return value


def _id(value: object) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value))
    return value


def _day(value: object) -> date:
    _require(isinstance(value, str) and len(value) == 10)
    parsed = date.fromisoformat(value)
    _require(parsed.isoformat() == value)
    return parsed


def _verified_rows(data: dict, start: date, end: date, total: int) -> list[dict]:
    raw = data["rows"]
    _require(isinstance(raw, list) and 1 <= len(raw) <= _MAX_ROWS)
    days = set()
    rows = []
    for entry in raw:
        _require(isinstance(entry, dict) and entry.keys() == _ROW)
        _require(entry["account_id"] == data["account_id"])
        day = _day(entry["day"])
        _require(start <= day <= end)
        days.add(day)
        rows.append(
            {
                "day": day,
                "campaign_id": _id(entry["campaign_id"]),
                "adset_id": _id(entry["adset_id"]),
                "ad_id": _id(entry["ad_id"]),
                "spend_cents": _count(entry["spend_cents"]),
                "clicks": None if entry["clicks_all"] is None else _count(entry["clicks_all"]),
                "impressions": None
                if entry["impressions"] is None
                else _count(entry["impressions"]),
            }
        )
    _require(len(days) == (end - start).days + 1)
    _require(sum(row["spend_cents"] for row in rows) == total)
    return rows


def _validate(
    stream: BinaryIO, *, reported: bool, now: datetime, ads_manager: bool = False
) -> tuple[str, SpendReport | AdsManagerInput]:
    raw = stream.read(_LIMIT + 1)
    _require(isinstance(raw, bytes) and 0 < len(raw) <= _LIMIT)
    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_object,
        parse_int=_integer,
        parse_float=_not_integer,
        parse_constant=_not_integer,
    )
    if ads_manager:
        from app.services.meta_ads_manager import AdsManagerInput

        observation = AdsManagerInput.model_validate(data)
        _require(not reported and observation.observed_at_utc <= now)
        return observation.account_id, observation
    fields = _BASE | ({"amounts", "daily_total_cents"} if reported else {"rows"})
    _require(isinstance(data, dict) and data.keys() == fields)
    account = _id(data["account_id"])
    start, end = _day(data["date_from"]), _day(data["date_to"])
    _require(
        0 <= (end - start).days < 366 and end < now.astimezone(ZoneInfo("America/New_York")).date()
    )
    total = _count(data["native_total_cents"])

    if reported:
        values = data["amounts"]
        _require(isinstance(values, dict) and values.keys() == _LABELS.keys())
        _require(
            sum(_count(value) for value in values.values())
            == total
            == _count(data["daily_total_cents"])
        )
        from app.services.meta_spend import Campaign, SpendReport

        report = SpendReport(
            source="reported",
            date_from=start,
            date_to=end,
            recorded_at=now,
            spend_cents=total,
            campaigns=[
                Campaign(label=label, spend_cents=values[key]) for key, label in _LABELS.items()
            ],
        )
    else:
        rows = _verified_rows(data, start, end, total)
        from app.services.meta_spend import aggregate

        report = aggregate(source="verified_csv", start=start, end=end, rows=rows, now=now)
        _require(
            report.spend_cents == total and sum(c.spend_cents for c in report.campaigns) == total
        )
    return account, report


async def _record(account: str, report: SpendReport | AdsManagerInput) -> bool:
    from app.db import SessionLocal
    from app.services.meta_ads_manager import AdsManagerInput, save_day
    from app.services.meta_spend import save_import

    async with SessionLocal() as db:
        try:
            save = save_day if isinstance(report, AdsManagerInput) else save_import
            changed = await save(db, account_id=account, report=report)
            if changed is True:
                await db.commit()
            elif changed is not False:
                raise RuntimeError("Invalid persistence result")
        except BaseException:
            await db.rollback()
            raise
        if not changed:
            await db.rollback()
        return changed


def main(argv: list[str] | None = None, *, stream: BinaryIO | None = None) -> int:
    options = sys.argv[1:] if argv is None else argv
    if options in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    # No values or abbreviations on argv. Even a malformed argument may be private.
    flags = set(options)
    if len(flags) != len(options) or flags - {"--apply"} not in (
        {"--reported"},
        {"--verified-csv"},
        {"--ads-manager"},
    ):
        print(_USAGE, file=sys.stderr)
        return 2
    try:
        source = sys.stdin.buffer if stream is None else stream
        _require(not source.isatty())
        account, report = _validate(
            source, reported="--reported" in flags, ads_manager="--ads-manager" in flags,
            now=datetime.now(UTC),
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        print(
            "Rejected. Check JSON fields, dates, coverage, IDs and integer totals.", file=sys.stderr
        )
        return 2
    except Exception:
        print("Unable to validate input. Check the local service environment.", file=sys.stderr)
        return 1
    status = "dry_run"
    if "--apply" in flags:
        try:
            status = "saved" if asyncio.run(_record(account, report)) else "unchanged"
        except Exception:
            print(
                "Save was not confirmed. Check the import status before retrying.", file=sys.stderr
            )
            return 1
    print(json.dumps({"source": report.source, "status": status}))
    return 0


if __name__ == "__main__":
    if __package__ in (None, ""):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    # A database driver's own diagnostics may contain connection or statement values.
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
