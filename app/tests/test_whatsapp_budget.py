"""Private WhatsApp Max checks against an isolated SQLite database."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.concierge import ClaudeCycle
from app.models.notification import Notification
from app.services.concierge import claude_budget
from app.services.concierge import whatsapp_budget as budget
from app.tests.test_concierge_claude_alerts import case as case
from app.tests.test_concierge_claude_budget import END, NOW, SECOND
from app.tests.test_concierge_claude_identity import IDS
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

CENT = budget.RESERVE_MICROS
FLOOR = budget.FLOOR_MICROS
WORKER = budget.WorkerIdentity(IDS["organization_id"], IDS["workspace_id"], END - SECOND)
READING = budget.MaxBalance(
    organization_id=WORKER.organization_id,
    workspace_id=WORKER.workspace_id,
    observed_at=NOW,
    expires_at=END,
    grant_micros=100_000_000,
    remaining_micros=90_000_000,
    purchased_micros=0,
    auto_reload=False,
    paid_fallback=False,
)


@pytest.fixture(autouse=True)
def grant(case, monkeypatch):
    for name, value in {
        "concierge_claude_start_at": NOW - timedelta(hours=1),
        "concierge_claude_expires_at": END,
        "concierge_claude_max_only_until": END,
        "concierge_claude_max_organization_id": WORKER.organization_id,
        "concierge_claude_opening_cents": 1000,
        "concierge_claude_wif_enabled": False,
        "concierge_bedrock": False,
    }.items():
        monkeypatch.setattr(case.cfg, name, value)


async def test_idle_maintenance_has_no_debit_and_does_not_enable_other_channels(db):
    assert not await budget.can_dispatch(db, NOW, READING, worker=WORKER)
    assert not await db.scalar(select(ClaudeCycle))
    for _ in range(3):
        assert await budget.maintain(db, NOW, READING, worker=WORKER)
        await db.commit()
    row = await db.scalar(select(ClaudeCycle))
    assert row.used_micros == row.held_micros == 0
    assert not await db.scalar(select(Notification))
    assert not await claude_budget.reserve(db, NOW)
    assert WORKER.organization_id not in repr(READING) + repr(WORKER)


async def test_missing_or_untrusted_input_cannot_reserve(db, case, monkeypatch):
    for invalid in (
        None,
        {},
        replace(READING, observed_at=NOW - 61 * SECOND),
        replace(READING, observed_at=NOW + SECOND),
        replace(READING, observed_at=NOW.replace(tzinfo=None)),
        replace(READING, expires_at=END + SECOND),
        replace(READING, organization_id="wrong"),
        replace(READING, workspace_id="wrong"),
        replace(READING, auto_reload=True),
        replace(READING, auto_reload=0),
        replace(READING, paid_fallback=True),
        replace(READING, purchased_micros=1),
        replace(READING, purchased_micros=False),
        replace(READING, grant_micros=101_000_000),
        replace(READING, remaining_micros=-1),
        replace(READING, remaining_micros=110_000_000),
        replace(READING, remaining_micros=90_000_000.0),
        replace(READING, covered_usage_micros=-1),
    ):
        assert not await budget.reserve(db, NOW, invalid, worker=WORKER)
    for invalid in (
        None,
        replace(WORKER, expires_at=NOW + 15 * SECOND),
        replace(WORKER, workspace_id="wrong"),
        replace(WORKER, organization_id="wrong"),
    ):
        assert not await budget.reserve(db, NOW, READING, worker=invalid)
    for name, value in {
        "concierge_claude_max_only_until": None,
        "concierge_claude_max_organization_id": "other",
        "concierge_claude_start_at": NOW + SECOND,
        "concierge_enabled": False,
        "lead_response_enabled": False,
        "concierge_bedrock": True,
        "concierge_claude_api_key": "fictional-unrelated-key",
    }.items():
        with monkeypatch.context() as patch:
            patch.setattr(case.cfg, name, value)
            assert not await budget.reserve(db, NOW, READING, worker=WORKER)
    assert not await db.scalar(select(ClaudeCycle))
    assert not await db.scalar(select(Notification))


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_shared_balance_drop_pauses_whatsapp_and_retries_owner_bell_only(db, case, locale):
    case.owner.ui_locale = locale
    case.pref.new_leads = False
    await db.commit()
    low = replace(READING, remaining_micros=FLOOR)
    assert not await budget.reserve(db, NOW, low, worker=WORKER)
    await db.commit()
    row = await db.scalar(select(ClaudeCycle))
    assert row.pending == "80"
    assert row.held_micros == row.used_micros == 0
    assert not await db.scalar(select(Notification))
    case.pref.new_leads = True
    await db.commit()
    assert not await budget.maintain(db, NOW + 59 * SECOND, low, worker=WORKER)
    assert not await db.scalar(select(Notification))
    for seconds in (60, 61, 120):
        now = NOW + seconds * SECOND
        reading = replace(READING, observed_at=now)
        assert not await budget.maintain(db, now, reading, worker=WORKER)
        assert not await budget.reserve(db, now, reading, worker=WORKER)
        await db.commit()
    assert row.pending == "" and row.notices == "80"
    (bell,) = list(await db.scalars(select(Notification)))
    assert bell.recipient_user_id == case.owner.id
    assert "20%" in bell.body and ("QC estima" if locale == "es" else "QC estimates") in bell.body
    assert bell.channels == ["in_app"] and bell.priority == "high"
    assert not bell.emailed_at and not bell.pushed_at
    assert WORKER.workspace_id not in bell.body


async def test_final_cent_competing_transactions_only_one_wins_and_unknown_cost_stays_spent(db):
    snapshot = replace(READING, remaining_micros=FLOOR + CENT)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    async def compete():
        async with sessions.begin() as session:
            return await budget.reserve(session, NOW, snapshot, worker=WORKER)

    assert sum(await asyncio.gather(compete(), compete(), compete())) == 1
    row = await db.scalar(select(ClaudeCycle))
    assert row.held_micros == CENT == 10_000
    assert await budget.can_dispatch(db, NOW, snapshot, worker=WORKER)
    assert not await budget.can_dispatch(db, NOW + 61 * SECOND, snapshot, worker=WORKER)
    assert not await budget.can_dispatch(db, NOW, snapshot, worker=None)
    assert row.held_micros == CENT
    assert not await db.scalar(select(Notification))
    await budget.settle(db, NOW, None, "uncertain", snapshot, worker=WORKER)
    await db.commit()
    assert row.used_micros == CENT and row.held_micros == 0
    assert row.notices == "80"
    assert not await budget.reserve(db, NOW, snapshot, worker=WORKER)
    assert "20%" in (await db.scalar(select(Notification))).body


async def test_feed_expiry_during_request_keeps_low_bell_pending_without_new_spend(db, case):
    snapshot = replace(READING, remaining_micros=FLOOR + CENT)
    assert await budget.reserve(db, NOW + 59 * SECOND, snapshot, worker=WORKER)
    await db.commit()
    case.pref.new_leads = False
    await db.commit()
    await budget.settle(db, NOW + 61 * SECOND, CENT, "ok", snapshot, worker=WORKER)
    await db.commit()
    row = await db.scalar(select(ClaudeCycle))
    assert row.pending == "80" and not await db.scalar(select(Notification))
    case.pref.new_leads = True
    await db.commit()
    assert not await budget.maintain(db, NOW + 121 * SECOND, None, worker=None)
    await db.commit()
    assert row.notices == "80" and row.pending == ""
    assert row.held_micros == 0 and row.used_micros == CENT
    assert "20%" in (await db.scalar(select(Notification))).body


async def test_same_reading_cannot_reclaim_a_settled_cost_or_overshoot_floor(db):
    snapshot = replace(READING, remaining_micros=FLOOR + CENT)
    assert await budget.reserve(db, NOW, snapshot, worker=WORKER)
    await db.commit()
    await budget.settle(db, NOW, 1, "ok", snapshot, worker=WORKER)
    await db.commit()
    assert not await budget.reserve(db, NOW, snapshot, worker=WORKER)
    assert not await budget.reserve(
        db, NOW, replace(snapshot, covered_usage_micros=2), worker=WORKER
    )
    assert not await db.scalar(select(Notification))
    assert await budget.reserve(db, NOW, replace(READING, covered_usage_micros=1), worker=WORKER)
    await db.rollback()
    row = await db.scalar(select(ClaudeCycle))
    assert row.used_micros == 1 and row.held_micros == 0


async def test_local_spend_floors_even_when_provider_reports_more(db, case, monkeypatch):
    monkeypatch.setattr(case.cfg, "concierge_claude_opening_cents", 7999)
    assert await budget.reserve(db, NOW, READING, worker=WORKER)
    await db.commit()
    await budget.settle(db, NOW, CENT, "ok", READING, worker=WORKER)
    await db.commit()
    assert not await budget.reserve(db, NOW, READING, worker=WORKER)
    assert (await db.scalar(select(ClaudeCycle))).notices == "80,75"
    assert len([r for r in await db.scalars(select(Notification)) if "20%" in r.body]) == 1


async def test_ledger_preserves_hold_until_measured_even_after_revocation(db, case, monkeypatch):
    assert await budget.reserve(db, NOW, READING, worker=WORKER)
    await db.commit()
    monkeypatch.setattr(case.cfg, "concierge_claude_max_only_until", None)
    await budget.settle(db, NOW, 163, "ok", replace(READING, expires_at=END + SECOND), worker=None)
    row = await db.scalar(select(ClaudeCycle))
    assert row.held_micros == CENT
    await budget.settle(db, NOW, 163, "ok", READING, worker=None)
    await db.commit()
    assert row.used_micros == 163 and row.held_micros == 0
    assert not await budget.reserve(db, NOW, READING, worker=WORKER)


@pytest.mark.parametrize("status", ["exhausted", "invalid_auth"])
async def test_hard_stop_persists_without_an_alternate_provider(db, status):
    assert await budget.reserve(db, NOW, READING, worker=WORKER)
    await db.commit()
    await budget.settle(db, NOW, 0, status, READING, worker=WORKER)
    await db.commit()
    assert not await budget.reserve(db, NOW, READING, worker=WORKER)
    row = await db.scalar(select(ClaudeCycle))
    assert row.stop_reason == status
    assert row.used_micros == row.held_micros == 0
