"""Anonymous Search entry cohorts. No intake, contact or provider joins."""

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models.ultraflex_search import SearchDay, SearchWindow
from app.schemas.file_overview import FileOverviewPeriod
from app.services.application_funnel import MIN_GROUP, _hide
from app.services.pilot_campaign_attribution import safe_ad_metadata, safe_pilot_tags
from app.services.ultraflex_offer_labels import visit_key

NY = ZoneInfo("America/New_York")
BUCKET = UUID("bc6642a0-b663-47c0-babf-c351669a22fa")
VISIT = "visit"
STAGES = {"apply": 1, "init": 2, "amount": 4, "contact": 8}
PAGES = ("direct", "loan_basics", "application_checklist", "approval_readiness")
DEVICES = ("compact", "wide")
WINDOW = timedelta(minutes=30)
RACE = timedelta(seconds=60)


def _labels(data):
    if not isinstance(data, dict) or set(data) != {
        "page",
        "locale",
        "device",
        "campaign_attribution",
    }:
        return False
    tags = data["campaign_attribution"]
    approved = safe_pilot_tags(tags, campaign="ultraflex_search")
    return (
        data["page"] in PAGES
        and data["locale"] in ("en", "es")
        and data["device"] in DEVICES
        and bool(approved)
        and tags == {**approved, **safe_ad_metadata(tags, "google")}
    )


def receipt(body):
    """Untrusted source hints. Only the first landing can set a cohort."""
    if not isinstance(body, dict) or body.get("consent") is not True:
        raise ValueError
    nonce = visit_key(body.get("visit_id"))
    stage = body.get("stage")
    if not nonce or stage not in ("visit", *STAGES):
        raise ValueError
    data = {k: v for k, v in body.items() if k not in ("visit_id", "stage", "consent")}
    # Namespace the primary key independently of offer receipts, even on replay.
    key = uuid5(nonce, "ultraflex.search_visit")
    if stage == "visit" and _labels(data):
        return key, VISIT, data
    if stage in STAGES and not data:
        return key, stage, None
    raise ValueError


def oldest_day(now):
    return now.astimezone(NY).date() - timedelta(days=365)


def utc(t):
    return t.replace(tzinfo=t.tzinfo or UTC)


async def record(db, key, kind, data, *, now=None):
    # Serialize visits and their stages independently of file and audit tables.
    # The stage bit mask expires with the anonymous key, even for orphaned stages.
    now = now or datetime.now(UTC)
    await db.execute(
        insert(SearchWindow)
        .values(id=key, first_seen=now, stages=0)
        .on_conflict_do_nothing(index_elements=[SearchWindow.id])
    )
    slot = await db.scalar(
        select(SearchWindow)
        .where(SearchWindow.id == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if slot is None or now - utc(slot.first_seen) >= timedelta(hours=1):
        return
    if kind == VISIT:
        if slot.started is not None:
            return
        day = now.astimezone(NY).date()
        slot.started = now
        slot.bucket = uuid5(BUCKET, day.isoformat() + json.dumps(data, sort_keys=True))
        if now - utc(slot.first_seen) > RACE:
            slot.stages = 0
        counts = {name: int(bool(slot.stages & bit)) for name, bit in STAGES.items()}
        counts["visits"] = 1
        await db.execute(
            insert(SearchDay)
            .values(id=slot.bucket, day=day, labels=data, **counts)
            .on_conflict_do_update(
                index_elements=[SearchDay.id],
                set_={name: getattr(SearchDay, name) + value for name, value in counts.items()},
            )
        )
    else:
        bit = STAGES[kind]
        if slot.stages & bit:
            return
        if slot.started is None:
            if now - utc(slot.first_seen) <= RACE:
                slot.stages |= bit
            return
        if -RACE <= now - utc(slot.started) < WINDOW:
            slot.stages |= bit
            await db.execute(
                update(SearchDay)
                .where(SearchDay.id == slot.bucket)
                .values({kind: getattr(SearchDay, kind) + 1})
            )


async def expire(db, now):
    await db.execute(
        delete(SearchWindow)
        .where(SearchWindow.first_seen <= now - timedelta(hours=1))
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(SearchDay)
        .where(SearchDay.day < oldest_day(now))
        .execution_options(synchronize_session=False)
    )


async def purge_search_windows():
    async with SessionLocal() as db:
        await expire(db, datetime.now(UTC))
        await db.commit()


class SearchRow(BaseModel):
    content: Literal["core_en", "core_es"]
    page: Literal["direct", "loan_basics", "application_checklist", "approval_readiness"] | None
    locale: Literal["en", "es"] | None
    device: Literal["compact", "wide"] | None
    campaign_id: str | None
    ad_group_id: str | None
    ad_id: str | None
    visits: int
    apply: int | None
    init: int | None
    amount: int | None
    contact: int | None


class SearchReport(BaseModel):
    period: FileOverviewPeriod
    minimum: int = MIN_GROUP
    groups_hidden: bool
    rows: list[SearchRow]


def _summarize(counts, period):
    rows, hidden = [], False
    for content, buckets in sorted(counts.items()):
        # Return exactly one partition. Collapse the breakdown for this
        # language when small cells could be inferred by subtraction.
        if any(c["visit"] < MIN_GROUP for c in buckets.values()):
            hidden = True
            buckets = {("",) * 6: sum(buckets.values(), Counter())}
        for dimensions, counter in sorted(buckets.items()):
            if counter["visit"] < MIN_GROUP:
                continue
            page, locale, device, campaign, group, ad = dimensions
            stages = {}
            for stage in STAGES:
                count = counter[stage]
                stages[stage] = None if _hide(count, counter["visit"]) else count
            # Suppress small differences between potential nested steps too.
            # Transport failures and independent entry points can reorder them.
            visible = []
            for stage in ("apply", "amount", "init", "contact"):
                if stages[stage] is not None:
                    if any(0 < abs(stages[stage] - other) < MIN_GROUP for other in visible):
                        stages[stage] = None
                    else:
                        visible.append(stages[stage])
            rows.append(
                SearchRow(
                    content=content,
                    page=page or None,
                    locale=locale or None,
                    device=device or None,
                    campaign_id=campaign or None,
                    ad_group_id=group or None,
                    ad_id=ad or None,
                    visits=counter["visit"],
                    **stages,
                )
            )
    return SearchReport(period=period, groups_hidden=hidden, rows=rows)


async def read_search(db, period):
    # Never consult the per-visit table for staff reporting.
    counts = defaultdict(lambda: defaultdict(Counter))
    query = (
        select(SearchDay)
        .where(
            SearchDay.day >= max(period.date_from, oldest_day(datetime.now(UTC))),
            SearchDay.day <= period.date_to,
        )
        .execution_options(yield_per=250, populate_existing=True)
    )
    async for item in await db.stream_scalars(query):
        data = item.labels
        if not _labels(data):
            continue
        tags = data["campaign_attribution"]
        dims = (
            data["page"],
            data["locale"],
            data["device"],
            tags.get("campaign_id", ""),
            tags.get("ad_group_id", ""),
            tags.get("ad_id", ""),
        )
        row = counts[tags["utm_content"]][dims]
        row["visit"] += item.visits
        for stage in STAGES:
            row[stage] += getattr(item, stage)
    return _summarize(counts, period)
