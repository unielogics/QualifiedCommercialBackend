"""The real cycle table, isolated SQLite transactions, no provider or staff delivery."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.concierge import ClaudeCycle
from app.services.concierge import claude_budget as budget
from app.services.concierge.claude_api import RESERVE_MICROS
from app.tests.test_concierge_claude_identity import IDS

NOW = datetime(2026, 12, 28, 18, tzinfo=UTC)
END = NOW + timedelta(days=5)
SECOND = timedelta(seconds=1)
SECRET = "synthetic-credential-never-return"


@pytest.fixture
async def cycle(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'allowance.db'}")
    cfg = SimpleNamespace(
        concierge_claude_max_only_until=END,
        concierge_claude_max_organization_id=IDS["organization_id"],
        concierge_claude_wif_enabled=True,
        concierge_claude_api_key=SecretStr(""),
        concierge_claude_opening_cents=0,
        concierge_claude_expires_at=END,
        **{"concierge_claude_wif_" + k: v for k, v in IDS.items()},
    )
    monkeypatch.setattr(budget, "get_settings", lambda: cfg)
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(budget.claude_alerts, "notify", notify)
    async with engine.begin() as connection:
        await connection.run_sync(ClaudeCycle.__table__.create)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            yield SimpleNamespace(db=db, sessions=sessions, cfg=cfg, notify=notify)
    finally:
        await engine.dispose()


def reasons(x):
    return [call.args[1] for call in x.notify.await_args_list]


@pytest.mark.parametrize("threshold", [50, 75, 80, 90])
async def test_absolute_threshold_excludes_holds_and_includes_opening(cycle, threshold):
    x = cycle
    x.cfg.concierge_claude_opening_cents = threshold * 100 - 1
    before = await budget.health(x.db, NOW)
    assert before["state"] == "ready"
    assert not await x.db.scalar(select(ClaudeCycle))
    assert await budget.reserve(x.db, NOW)
    assert threshold * 1_000_000 == before["opening_micros"] + RESERVE_MICROS
    assert str(threshold) not in reasons(x)
    await budget.settle(x.db, NOW, RESERVE_MICROS, "ok")
    await budget.maintain(x.db, NOW)
    await x.db.commit()
    after = await budget.health(x.db, NOW)
    assert reasons(x).count(str(threshold)) == 1
    assert after["used_micros"] == RESERVE_MICROS and after["held_micros"] == 0
    assert after["remaining_micros"] == (100 - threshold) * 1_000_000
    assert after["expires_at"] == END and SECRET not in repr(after)


async def test_opening_mid_cycle_only_reports_highest_current_level(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 9350
    for _ in range(3):
        async with x.sessions.begin() as db:
            await budget.maintain(db, NOW)
    assert reasons(x) == ["90"]
    assert (await x.db.get(ClaudeCycle, END)).notices == "90"


@pytest.mark.parametrize(
    "attested", [None, True, "wrong", END.replace(tzinfo=None), END - SECOND, END + SECOND]
)
async def test_estimate_alone_is_never_permission_to_spend(cycle, attested):
    x = cycle
    x.cfg.concierge_claude_max_only_until = attested
    x.cfg.concierge_claude_opening_cents = 8000
    assert not await budget.reserve(x.db, NOW)
    await budget.maintain(x.db, NOW)
    assert not await x.db.scalar(select(ClaudeCycle))
    assert (await budget.health(x.db, NOW))["state"] == "unconfigured"
    x.notify.assert_not_awaited()


async def test_no_direct_key_or_unbound_organization(cycle):
    x = cycle
    x.cfg.concierge_claude_wif_enabled = False
    x.cfg.concierge_claude_api_key = SecretStr(SECRET)
    for key in IDS:
        setattr(x.cfg, "concierge_claude_wif_" + key, "")
    assert not await budget.reserve(x.db, NOW)
    x.cfg.concierge_claude_max_organization_id = ""
    assert not await budget.reserve(x.db, NOW)
    assert not await x.db.scalar(select(ClaudeCycle))


async def test_revocation_does_not_forgive_an_existing_cost(cycle):
    x = cycle
    assert await budget.reserve(x.db, NOW)
    await x.db.commit()
    x.cfg.concierge_claude_max_only_until = None
    await budget.settle(x.db, NOW, 127, "ok")
    await x.db.commit()
    assert not await budget.reserve(x.db, NOW)
    assert (await budget.health(x.db, NOW))["state"] == "unconfigured"
    row = await x.db.scalar(select(ClaudeCycle))
    assert row.used_micros == 127 and not row.held_micros


async def test_leave_time_for_model_before_expiration(cycle):
    assert not await budget.reserve(cycle.db, END - SECOND * 15)
    assert not await budget.reserve(cycle.db, END)


async def test_20_percent_warning_on_last_micro_deduplicates_concurrent_maintenance(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 7999
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, RESERVE_MICROS - 1, "ok")
    assert reasons(x) == ["75"]
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, 1, "ok")
    await x.db.commit()
    assert reasons(x) == ["75", "80"]

    async def scan():
        async with x.sessions.begin() as db:
            await budget.maintain(db, NOW + SECOND)

    await asyncio.gather(scan(), scan())
    assert reasons(x) == ["75", "80"]
    assert (await budget.health(x.db, NOW))["remaining_micros"] == 20_000_000


async def test_high_priority_warning_preempts_failed_75_percent_bell(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 7999
    x.notify.side_effect = [False, True]
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, RESERVE_MICROS, "ok")
    assert reasons(x) == ["75", "80"]
    assert (await budget.health(x.db, NOW))["pending_notice_count"] == 0


async def test_missed_low_bell_survives_restart_and_later_threshold(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 8999
    x.notify.side_effect = [False, True, True]
    async with x.sessions.begin() as db:
        assert await budget.reserve(db, NOW)
        await budget.settle(db, NOW, RESERVE_MICROS, "ok")
        assert (await db.get(ClaudeCycle, END)).pending == "80"
    async with x.sessions.begin() as db:
        await budget.maintain(db, NOW + SECOND * 60)
        assert reasons(x) == ["80", "80"]
    async with x.sessions.begin() as db:
        await budget.maintain(db, NOW + SECOND * 61)
        assert reasons(x) == ["80", "80", "90"]


async def test_future_grant_cannot_reuse_cutoff_authorization(cycle):
    x = cycle
    x.cfg.concierge_claude_expires_at = END + timedelta(days=31)
    assert not await budget.reserve(x.db, END + SECOND)
    assert not await x.db.scalar(select(ClaudeCycle))
    x.notify.assert_not_awaited()


async def test_fully_spent_opening_only_reports_budget_stop(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 10000
    await budget.maintain(x.db, NOW)
    assert not await budget.reserve(x.db, NOW)
    await x.db.commit()
    h = await budget.health(x.db, NOW)
    assert h["state"] == "stopped" and h["stop_reason"] == "budget"
    assert h["remaining_micros"] == h["used_micros"] == h["held_micros"] == 0
    assert reasons(x) == ["budget"]


async def test_new_hard_stop_supersedes_retry_for_a_threshold(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 9000
    x.notify.side_effect = [False, True]
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, 0, "exhausted")
    assert reasons(x) == ["90", "exhausted"]
    assert (await budget.health(x.db, NOW))["pending_notice_count"] == 0
    await budget.maintain(x.db, NOW + 60 * SECOND)
    assert reasons(x) == ["90", "exhausted"]


async def test_no_stale_setup_alarm_after_configuration_recovery(cycle):
    x = cycle
    x.cfg.concierge_claude_wif_workspace_id = ""
    x.notify.return_value = False
    assert not await budget.reserve(x.db, NOW)
    assert (await budget.health(x.db, NOW))["pending_notice_count"] == 1
    x.cfg.concierge_claude_wif_workspace_id = IDS["workspace_id"]
    assert await budget.reserve(x.db, NOW + 60 * SECOND)
    assert (await budget.health(x.db, NOW))["pending_notice_count"] == 0
    assert reasons(x) == ["setup"]


async def test_last_cent_competing_sessions_charge_once_and_release_unused_credit(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 9999

    async def reserve():
        async with x.sessions.begin() as db:
            return await budget.reserve(db, NOW)

    assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
    assert reasons(x) == ["90"]
    assert (await budget.health(x.db, NOW))["state"] == "busy"
    # A zero-cost local fallback releases the hold without an outage alarm.
    await budget.settle(x.db, NOW, 0, "fallback")
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, 145, "ok")
    await x.db.commit()
    assert not await reserve()
    health = await budget.health(x.db, NOW)
    assert health["state"] == "stopped" and health["stop_reason"] == "budget"
    assert health["used_micros"] == 145 and health["remaining_micros"] == 9855
    assert reasons(x) == ["90", "budget"]


async def test_holds_survive_restart_expiry_never_replenishes_or_releases_credit(cycle):
    x = cycle
    x.cfg.concierge_claude_opening_cents = 9999
    async with x.sessions.begin() as db:
        assert await budget.reserve(db, NOW)
    async with x.sessions.begin() as db:
        await budget.maintain(db, END)
        assert (await budget.health(db, END))["held_micros"] == RESERVE_MICROS
        assert not await budget.reserve(db, END)
        await budget.settle(db, END, None, "uncertain")
        await budget.settle(db, END, None, "uncertain")
    h = await budget.health(x.db, END)
    assert h["state"] == "expired"
    assert h["used_micros"] == RESERVE_MICROS and h["held_micros"] == 0
    assert h["opening_micros"] + h["used_micros"] == h["cap_micros"] == 100_000_000
    assert reasons(x).count("budget") == 1
    x.cfg.concierge_claude_expires_at += timedelta(days=30)
    assert not await budget.reserve(x.db, END)
    assert (await budget.health(x.db, END))["state"] == "unconfigured"
    assert await x.db.scalar(select(func.count()).select_from(ClaudeCycle)) == 1


@pytest.mark.parametrize("value", [None, -1, 10001, True, "500"])
async def test_unverified_or_out_of_range_opening_fails_closed(cycle, value):
    x = cycle
    x.cfg.concierge_claude_opening_cents = value
    assert not await budget.reserve(x.db, NOW)
    assert not await x.db.scalar(select(ClaudeCycle))
    x.notify.assert_not_awaited()


@pytest.mark.parametrize("end", [None, END.replace(tzinfo=None), "bad"])
async def test_no_implicit_cycle_or_fallback_credential(cycle, end):
    x = cycle
    x.cfg.concierge_claude_expires_at = end
    assert not await budget.reserve(x.db, NOW)
    await budget.maintain(x.db, NOW)
    assert not await x.db.scalar(select(ClaudeCycle))
    assert (await budget.health(x.db, NOW))["state"] == "unconfigured"
    x.notify.assert_not_awaited()


async def test_missing_configuration_and_missing_credentials(cycle, monkeypatch):
    x = cycle
    with monkeypatch.context() as patch:
        patch.setattr(budget, "get_settings", SimpleNamespace)
        assert not await budget.reserve(x.db, NOW)
        assert (await budget.health(x.db, NOW))["state"] == "unconfigured"
    x.cfg.concierge_claude_wif_workspace_id = ""
    for _ in range(2):
        assert not await budget.reserve(x.db, NOW)
    assert reasons(x) == ["setup"]
    x.cfg.concierge_claude_opening_cents = 10000
    assert not await budget.reserve(x.db, NOW)
    x.cfg.concierge_claude_wif_workspace_id = IDS["workspace_id"]
    assert not await budget.reserve(x.db, NOW)
    assert (await x.db.get(ClaudeCycle, END)).opening_micros == 0


@pytest.mark.parametrize(
    ("status", "reason"), [("exhausted", "exhausted"), ("invalid_auth", "setup")]
)
async def test_hard_failure_does_not_reopen_on_restart(cycle, status, reason):
    x = cycle
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, 0, status)
    await x.db.commit()
    async with x.sessions.begin() as db:
        assert not await budget.reserve(db, NOW + timedelta(days=1))
        h = await budget.health(db, NOW)
        assert h["stop_reason"] == status and h["state"] == "stopped"
        assert not h["held_micros"] and not h["used_micros"]
    assert reasons(x) == [reason]


@pytest.mark.parametrize(
    ("status", "cost", "charged"),
    [
        ("uncertain", None, RESERVE_MICROS),
        ("uncertain", 0, RESERVE_MICROS),
        ("limited", 0, 0),
        ("unavailable", 0, 0),
        ("fallback", 179, 179),
        ("ok", None, RESERVE_MICROS),
        ("ok", -1, RESERVE_MICROS),
        ("ok", RESERVE_MICROS + 1, RESERVE_MICROS),
        ("ok", True, RESERVE_MICROS),
        (SECRET, 0, RESERVE_MICROS),
    ],
)
async def test_cooldown_dedup_redaction_and_conservative_unknowns(
    cycle, status, cost, charged, caplog
):
    x = cycle
    for offset in [0, 60]:
        now = NOW + offset * SECOND
        assert await budget.reserve(x.db, now)
        await budget.settle(x.db, now, cost, status)
        assert not await budget.reserve(x.db, now + 59 * SECOND)
        h = await budget.health(x.db, now)
        assert h["state"] == "paused" and h["pause_until"] == now + 60 * SECOND
        assert SECRET not in repr(h) + caplog.text
    assert reasons(x) == ["provider"]
    assert h["used_micros"] == 2 * charged and not h["held_micros"]


@pytest.mark.parametrize("error", [False, True])
async def test_pending_notice_has_savepoint_and_bounded_retry(cycle, error, caplog):
    x = cycle
    await x.db.execute(text("CREATE TABLE synthetic_bells (reason TEXT)"))
    await x.db.commit()

    async def flaky(db, reason):
        await db.execute(text("INSERT INTO synthetic_bells VALUES (:reason)"), {"reason": reason})
        if x.notify.await_count == 1:
            if error:
                raise RuntimeError(SECRET)
            return False
        return True

    x.notify.side_effect = flaky
    assert await budget.reserve(x.db, NOW)
    await budget.settle(x.db, NOW, None, "uncertain")
    await x.db.commit()
    assert not await x.db.scalar(text("SELECT COUNT(*) FROM synthetic_bells"))
    h = await budget.health(x.db, NOW)
    assert h["pending_notice_count"] == 1 and h["used_micros"] == RESERVE_MICROS
    await budget.maintain(x.db, NOW + 59 * SECOND)
    assert reasons(x) == ["provider"]
    await budget.maintain(x.db, NOW + 60 * SECOND)
    await x.db.commit()
    await budget.maintain(x.db, NOW + 180 * SECOND)
    assert await x.db.scalar(text("SELECT COUNT(*) FROM synthetic_bells")) == 1
    assert reasons(x) == ["provider", "provider"]
    assert (await budget.health(x.db, NOW))["pending_notice_count"] == 0
    assert SECRET not in caplog.text


async def test_uncommitted_reservation_rolls_back_with_attempt(cycle):
    x = cycle
    assert await budget.reserve(x.db, NOW)
    await x.db.rollback()
    assert not await x.db.scalar(select(ClaudeCycle))
