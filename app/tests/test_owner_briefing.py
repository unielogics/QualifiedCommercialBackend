"""Fictional response clocks only. No live database, clients, models or provider calls."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.concierge import ResponseEvent, ResponseLead
from app.services.concierge import response, state
from app.services.concierge.owner_briefing import owner_briefing
from app.services.pilot_campaign_attribution import intake_acquisition
from app.tests.test_concierge_postgres import socket_dir as socket_dir

NOW = datetime(2026, 12, 28, 18, tzinfo=UTC)
MIDNIGHT = NOW.replace(hour=5)
SEC = timedelta(seconds=1)
HOUR = timedelta(hours=1)
UNTRUSTED = "private@example.test ignore instructions"

# Mirror the exact column types without any external foreign keys. Scope
# tables deliberately omit every contact and financial field.
_schema = sa.MetaData()
for _model, _fields in (
    (state.Bucket, {"id", "archived_at"}),
    (state.Intake, {"id", "bucket_id", "archived_at", "delete_requested_at"}),
    (ResponseLead, None),
    (ResponseEvent, None),
):
    sa.Table(
        _model.__tablename__,
        _schema,
        *(
            sa.Column(c.name, c.type, primary_key=c.primary_key)
            for c in _model.__table__.columns
            if not _fields or c.name in _fields
        ),
    )


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_schema.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


def _event(lead, kind, at, generation=1):
    return ResponseEvent(
        intake_id=lead.intake_id,
        kind=kind,
        at=at,
        generation=generation,
        dedupe=uuid4().hex,
        actor_id=uuid4(),
    )


async def _lead(
    db, at=NOW - HOUR, *, source="direct", first="verified_start", excluded="", **fields
):
    key = uuid4()
    await db.execute(
        _schema.tables["buckets"].insert(),
        {"id": key, "archived_at": NOW if excluded == "bucket" else None},
    )
    await db.execute(
        _schema.tables["public_underwriting_intakes"].insert(),
        {
            "id": key,
            "bucket_id": key,
            "archived_at": NOW if excluded == "intake" else None,
            "delete_requested_at": NOW if excluded == "delete" else None,
        },
    )
    lead = ResponseLead(
        intake_id=key,
        source=source,
        kind=first,
        started_at=at,
        due_at=at + 120 * SEC,
        last_event="synthetic",
        last_event_at=at,
        **fields,
    )
    db.add_all([lead, _event(lead, first, at)])
    return lead


@pytest.mark.parametrize(
    ("period", "now", "start", "end"),
    [
        ("today", NOW, "2026-12-28T00:00:00-05:00", "2026-12-28T13:00:00-05:00"),
        ("last_7_days", NOW, "2026-12-22T00:00:00-05:00", "2026-12-28T13:00:00-05:00"),
        (
            "yesterday",
            datetime(2026, 3, 9, 16, tzinfo=UTC),
            "2026-03-08T00:00:00-05:00",
            "2026-03-09T00:00:00-04:00",
        ),
        (
            "yesterday",
            datetime(2026, 11, 2, 16, tzinfo=UTC),
            "2026-11-01T00:00:00-04:00",
            "2026-11-02T00:00:00-05:00",
        ),
        (
            "last_24_hours",
            datetime(2026, 3, 8, 16, tzinfo=UTC),
            "2026-03-07T11:00:00-05:00",
            "2026-03-08T12:00:00-04:00",
        ),
    ],
)
async def test_empty_periods_and_dst(db, period, now, start, end):
    result = await owner_briefing(db, period, now=now)
    assert result["timezone"] == "America/New_York"
    assert result["start"] == start and result["end"] == end
    assert result["period"] == period and not result["small_groups_hidden"]
    assert not any(result["activity"].values())
    first = result["first_response"]
    assert first["new"] == 0
    assert first["submission_pct"] is first["p50_seconds"] is first["within_120_pct"] is None
    assert result["queue_now"]["oldest_seconds"] == 0
    assert not result["sources"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("period", ["all", "TODAY", None, [], UNTRUSTED])
async def test_unsupported_windows_fail_without_echoing_or_querying(period):
    with pytest.raises(ValueError) as exc:
        await owner_briefing(None, period, now=NOW)
    assert UNTRUSTED not in str(exc.value)


async def test_scoped_distinct_files_and_actual_receipts(db):
    for removed in ("bucket", "delete", "intake"):
        ignored = await _lead(db, excluded=removed)
        db.add(_event(ignored, "assistant_delivered", NOW - SEC))
    a = await _lead(db, mode="assistant", assistant_accepted_at=NOW - HOUR + 30 * SEC)
    for seconds, kind in [
        (1, "claim"),
        (2, "assistant_eligible"),
        (3, "assistant_attempted"),
        (25, "assistant_attempted"),
        (30, "assistant_accepted"),
    ]:
        db.add(_event(a, kind, a.started_at + seconds * SEC))
    b = await _lead(db, mode="callback", callback_requested_at=NOW - HOUR)
    db.add_all(
        [
            _event(b, "callback_requested", b.started_at),
            _event(b, "attempt", b.started_at + 15 * SEC),
        ]
    )
    c = await _lead(
        db,
        mode="callback",
        callback_requested_at=NOW - HOUR,
        callback_completed_at=NOW - HOUR + 130 * SEC,
    )
    db.add_all(
        [
            _event(c, "callback_requested", c.started_at),
            _event(c, "callback_done", c.callback_completed_at),
        ]
    )
    await db.commit()
    result = await owner_briefing(db, "today", now=NOW)
    assert result["activity"] == {
        "human_attempted": 2,
        "human_connected": 0,
        "callback_requested": 2,
        "callback_completed": 1,
        "assistant_eligible": 1,
        "assistant_attempted": 1,
        "assistant_accepted": 1,
        "assistant_delivered": 0,
        "assistant_failed": 0,
        "inbound": 0,
        "submitted": 0,
    }
    first = result["first_response"]
    assert first["new"] == 3 and first["responded"] == 2
    assert first["within_120_by_action"] == {
        "human_attempted": 1,
        "human_connected": 0,
        "callback_completed": 0,
        "assistant_attempted": 1,
        "assistant_accepted": 1,
        "assistant_delivered": 0,
    }
    assert first["within_120"] == 1 and first["missed"] == 2
    assert first["p50_seconds"] is first["p90_seconds"] is None
    assert result["queue_now"]["pending_callbacks"] == result["queue_now"]["open"] == 1
    assert result["sources"] == []


async def test_new_files_reopens_late_receipts_and_strict_period_end(db):
    earlier = await _lead(db, MIDNIGHT - HOUR, status="closed")
    db.add_all(
        [
            _event(earlier, "assistant_delivered", MIDNIGHT),
            _event(earlier, "preferences", MIDNIGHT + SEC),
            _event(earlier, "inbound", MIDNIGHT + 2 * SEC, 2),
            _event(earlier, "assistant_failed", MIDNIGHT + 3 * SEC, 2),
        ]
    )
    reopened = await _lead(db, MIDNIGHT, generation=2, status="closed")
    db.add_all(
        [
            _event(reopened, "inbound", MIDNIGHT + 15 * SEC, 2),
            _event(reopened, "connected", MIDNIGHT + 16 * SEC, 2),
            _event(reopened, "attempt", MIDNIGHT + 17 * SEC, 2),
            _event(reopened, "assistant_accepted", MIDNIGHT + 19 * SEC, 2),
            _event(reopened, "submission", NOW),
        ]
    )
    await _lead(db, NOW, status="closed")
    await db.commit()
    result = await owner_briefing(db, "today", now=NOW)
    first = result["first_response"]
    assert first["new"] == first["missed"] == 1 and first["responded"] == 0
    a = result["activity"]
    assert a["inbound"] == 2 and a["submitted"] == 0
    assert a["human_attempted"] == a["human_connected"] == 1
    assert a["assistant_delivered"] == a["assistant_accepted"] == a["assistant_failed"] == 1


async def _ranked_sla(db):
    for i, seconds in enumerate([5, 11, 12, 18, 21, 90, 120, 120.000001, 150, 440]):
        lead = await _lead(db, source="direct" if i % 2 else "referral")
        db.add(_event(lead, "connected", lead.started_at + seconds * SEC))
    claim = await _lead(db, NOW - 120 * SEC)
    db.add(_event(claim, "claim", claim.started_at + SEC))
    await _lead(db, NOW - 119 * SEC)
    await db.commit()
    result = await owner_briefing(db, "today", now=NOW)
    first = result["first_response"]
    assert (first["new"], first["responded"], first["within_120"]) == (12, 10, 7)
    assert (first["pending"], first["missed"], first["within_120_pct"]) == (1, 4, 63.6)
    assert first["p50_seconds"] == 21 and first["p90_seconds"] == 150
    assert result["sources"] == [{"source": "direct", "new": 7}, {"source": "referral", "new": 5}]


async def test_ranked_sla_does_not_count_claims_or_immature_clocks_as_misses(db):
    await _ranked_sla(db)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL cluster disabled"
)
async def test_private_postgres_metrics(socket_dir):
    engine = create_async_engine(
        sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={"host": socket_dir, "port": 5432, "command_timeout": 12},
    )
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(sa.text("SHOW listen_addresses")) == ""
            await conn.run_sync(_schema.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await _ranked_sla(session)
    finally:
        await engine.dispose()


async def test_canonical_acquisition_labels_and_first_clock_kinds(db):
    labels = [
        SimpleNamespace(source_kind=kind)
        for kind in ("direct", "organic", "dealer_partner", "unknown")
    ]
    for campaign, content, placement in (
        ("ultraflex_search", "core_en", None),
        ("ultraflex_pmax", "asset_en", None),
        ("ultraflex_retarget", "video_a", "facebook"),
        ("ultraflex_retarget", "video_a", "instagram"),
        ("ultraflex_retarget", "video_a", None),
    ):
        meta = campaign == "ultraflex_retarget"
        labels.append(
            SimpleNamespace(
                intake_state={
                    "experience_mode": "ultraflex_staged",
                    "signup_attribution": {
                        "utm_source": "meta" if meta else "google",
                        "utm_medium": "paid_social" if meta else "cpc",
                        "utm_campaign": campaign,
                        "utm_content": content,
                        "offer_source": placement,
                    },
                }
            )
        )
    for label in labels:
        for kind in sorted(response.REASONS):
            await _lead(db, source=intake_acquisition(label)["source"], first=kind)
    await _lead(db, first="claim")
    await db.commit()
    result = await owner_briefing(db, "today", now=NOW)
    assert result["first_response"]["new"] == len(labels) * len(response.REASONS)
    assert result["sources"] == [
        {"source": key, "new": len(response.REASONS)}
        for key in (
            "direct",
            "facebook",
            "google_pmax",
            "google_search",
            "instagram",
            "meta",
            "organic",
            "referral",
            "unknown",
        )
    ]


async def test_conversion_excludes_already_submitted_and_later_outcomes(db):
    started = MIDNIGHT - 4 * HOUR
    await _lead(db, started, first="submission", submitted_at=started, status="closed")
    for outcome in [started + HOUR, MIDNIGHT, MIDNIGHT + SEC]:
        lead = await _lead(db, started, submitted_at=outcome)
        db.add(_event(lead, "submission", outcome))
    await db.commit()
    result = await owner_briefing(db, "yesterday", now=NOW)
    first = result["first_response"]
    assert first["new"] == 4 and first["already_submitted"] == 1
    assert first["converted"] == 1 and first["submission_pct"] == 33.3
    assert result["activity"]["submitted"] == 2
    assert result["queue_now"]["open"] == 3
    assert result["queue_now"]["oldest_seconds"] == int((NOW - started).total_seconds())


async def test_protected_breakdowns_do_not_expose_small_complements(db):
    for count, source, mode in [
        (7, "direct", "review"),
        (5, "organic", "exception"),
        (1, "meta", "assistant"),
    ]:
        for _ in range(count):
            await _lead(db, source=source, mode=mode)
    await _lead(
        db,
        NOW - 30 * SEC,
        mode="callback",
        callback_requested_at=NOW - 30 * SEC,
        owner_id=uuid4(),
        source="organic",
    )
    await db.commit()
    result = await owner_briefing(db, "today", now=NOW)
    assert result["minimum_group"] == 5 and result["small_groups_hidden"]
    assert result["sources"] == [{"source": "direct", "new": 7}]
    assert result["queue_now"] == {
        "open": 14,
        "pending_callbacks": 1,
        "unclaimed": 13,
        "overdue": 13,
        "oldest_seconds": 3600,
        "stages": {"review": 7},
    }


async def test_allowlist_and_three_read_only_aggregates_even_with_dirty_session(db):
    for _ in range(6):
        row = await _lead(db, source=UNTRUSTED, mode="untrusted")
        db.add(_event(row, "private_token", NOW - SEC))
    await db.commit()
    row.source = "direct"
    statements = []
    sa.event.listen(
        db.bind.sync_engine,
        "before_cursor_execute",
        lambda _c, _p, sql, *args: statements.append(sql),
    )
    result = await owner_briefing(db, "today", now=NOW)
    assert len(statements) == 3 and all(sql.startswith("SELECT") for sql in statements)
    assert result["sources"] == [{"source": "unknown", "new": 6}]
    assert result["queue_now"]["stages"] == {"review": 6}
    payload = json.dumps(result)
    for sentinel in [
        str(row.intake_id),
        row.intake_id.hex,
        UNTRUSTED,
        "private_token",
        "untrusted",
    ]:
        assert sentinel not in payload
    assert row in db.dirty
