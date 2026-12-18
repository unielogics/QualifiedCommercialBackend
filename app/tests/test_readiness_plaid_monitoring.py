"""Exercise the handoff from stored Plaid evidence to readiness and the operator desk."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.dealer_os.models import DealerBankConsent, DealerBusiness, DealerPlaidItem
from app.dealer_os.services import bank_consent
from app.enums import Role
from app.models.application_profile import (
    ApplicationBankConsent,
    ApplicationPlaidItem,
    PlaidAssetReport,
)
from app.routers import application_profiles, operator_files
from app.services import capital_readiness as readiness
from app.services import financial_cockpit as cockpit
from app.services import plaid_monitoring, scheduler
from app.services.application_plaid_sync import asset_report_key_facts
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file
from app.tests.test_operator_files import _row
from app.tests.test_readiness_financial_authority import _receipt_database
from app.tests.test_readiness_financial_authority import computation as authority_fixture


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "readiness_plaid")


@pytest.fixture
async def db(template_database, tmp_path, monkeypatch):
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "production")
    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "assets,statements")
    monkeypatch.setattr(plaid_monitoring.plaid_client, "enabled", lambda: True)
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


def _bank(db, profile, dealer=False):
    owner = {"dealer_id" if dealer else "profile_id": profile.id}
    item = (DealerPlaidItem if dealer else ApplicationPlaidItem)(
        **owner, id=uuid4(), environment="production", item_id=uuid4().hex, encrypted_access_token="private",
        status="active", next_refresh_at=datetime.now(UTC) + timedelta(days=30),
        plaid_products_checked_at=datetime.now(UTC), plaid_products=["assets"], plaid_unavailable_products=["statements"],
    )
    grant = (DealerBankConsent if dealer else ApplicationBankConsent)(
        **owner, method="self_web", disclosure_version=bank_consent.BANK_DISCLOSURE_VERSION,
        granted=True, disclosure_text="fixture", disclosure_hash="A" * 64, product_scope=["assets"],
        created_at=datetime.now(UTC) - timedelta(days=1),
    )
    report = PlaidAssetReport(
        **owner, environment="production", asset_report_id=uuid4().hex, source_item_ids=[str(item.id)],
        status="ready", ready_at=datetime.now(UTC),
    )
    db.add_all([item, grant, report])
    return item, grant, report


async def test_live_receipt_required_and_projection_is_internal_only(db):
    intake, _, profile = await _file(db)
    item, consent, report = _bank(db, profile)
    row = _row(vertical="main_street", origin="ai_intake", stage="Applicant intake")
    row.intake_id = intake.id
    staff = SimpleNamespace(role=Role.LOAN_EXEC)
    await db.flush()
    await operator_files._decorate_pipeline_state([row], staff, db)
    assert row.capital_readiness is None
    assert row.plaid_monitoring.status == "pending" and row.plaid_monitoring.last_evidence_at is None
    report.ingested_at = datetime.now(UTC)
    report.bucket_file_id = uuid4()
    report.status = "ingested"
    await db.flush()
    await operator_files._decorate_pipeline_state([row], staff, db)
    state = row.plaid_monitoring
    assert state.status == "active" and state.next_refresh_at == item.next_refresh_at
    assert state.connection_count == state.auto_refresh_count == 1
    assert state.last_evidence_at == report.ingested_at
    assert "private" not in state.model_dump_json() and item.item_id not in state.model_dump_json()
    await operator_files._decorate_pipeline_state([row], SimpleNamespace(role=Role.BROKER), db)
    assert row.plaid_monitoring is None

    async def check(expected):
        await db.flush()
        states = await plaid_monitoring.bulk_monitoring(db, [profile], set())
        assert states["application", profile.id].status == expected

    report.error = "Partial delivery"
    await check("error")
    report.error = None
    item.next_refresh_at = datetime.now(UTC) - timedelta(hours=1)
    await check("overdue")
    item.auto_refresh = False
    await check("paused")
    consent.revoked_at = datetime.now(UTC)
    await check("reconnect")
    item.status = "revoked"
    await check("disconnected")
    new_item, _, fresh = _bank(db, profile)
    fresh.ingested_at = datetime.now(UTC)
    fresh.bucket_file_id = uuid4()
    fresh.status = "ingested"
    consent.revoked_at = None
    await check("active")
    item.environment = "sandbox"
    new_item.environment = "sandbox"
    await db.flush()
    assert await plaid_monitoring.bulk_monitoring(db, [profile], set()) == {}


async def test_monitoring_ignores_deleted_handoff_and_keeps_a_live_one(db):
    from app.services import application_profiles as profiles

    staff = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    intake, _, _ = await _file(db)
    stale_id = uuid4()
    dealer = DealerBusiness(id=uuid4(), name="Synthetic dealer", handoff_intake_id=stale_id)
    linked = DealerBusiness(id=uuid4(), name="Handed off", handoff_intake_id=intake.id)
    db.add_all([dealer, linked])
    item, _, _ = _bank(db, dealer, dealer=True)
    item.update_mode_reason = "no_bank_accounts"
    await db.flush()
    rows = {row.dealer_id: row for row in await operator_files._dealer_rows(staff, db)}
    assert rows[linked.id].intake_id == intake.id
    assert rows[linked.id].linked_intake_ids == [intake.id]
    row = rows[dealer.id]
    assert row.intake_id is None and row.linked_intake_ids == []
    await operator_files._decorate_pipeline_state([row], staff, db)
    assert row.plaid_monitoring.status == "reconnect"
    profile = await profiles.resolve_profile(db, "dealer", dealer.id, staff)
    assert profile.dealer_id == dealer.id and profile.intake_id is None
    assert dealer.handoff_intake_id == stale_id


async def test_dealer_without_snapshot_and_no_cross_item_receipts(db):
    owner = DealerBusiness(id=uuid4(), name="Synthetic dealer")
    db.add(owner)
    item, _, report = _bank(db, owner, dealer=True)
    report.status = "ingested"
    report.ingested_at = datetime.now(UTC)
    report.document_id = uuid4()
    report.source_item_ids = [str(uuid4())]
    await db.flush()
    async def state():
        await db.flush()
        return (await plaid_monitoring.bulk_monitoring(db, [], {owner.id}))["dealer", owner.id]
    assert (await state()).status == "pending" and (await state()).last_evidence_at is None
    report.source_item_ids = [str(item.id)]
    assert (await state()).status == "active"
    item.update_mode_reason = "no_bank_accounts"
    assert (await state()).status == "reconnect"


def _ledger(mask, amount, count=4, **overrides):
    return {"account": {"institution": "Chase", "mask": mask}, "months": [{
        "month": "2026-06", "total_deposits": amount, "average_ledger_balance": amount,
        "number_of_deposits": count, "low_daily_balance": -15, "transaction_period_complete": True,
        "balance_days_observed": 30, "currency": "USD", **overrides,
    }]}


def _analysis(ledgers, day="01"):
    return {"provider": "plaid", "file_id": f"report-{day}", "document_created_at": f"2026-07-{day}",
            "classification": "bank_statement", "key_facts": asset_report_key_facts(ledgers, [])}


def test_multiple_ledgers_partial_month_counted_selection_and_refresh():
    original = _analysis([_ledger("1111", 200), _ledger("2222", 500),
                          _ledger("2222", 400, month="2026-05"),
                          _ledger("2222", 600, month="2026-07", transaction_period_complete=False)])
    refresh = _analysis([_ledger("1111", 100)], "02")
    both = cockpit.build_cockpit([refresh, original], [])
    assert [row["deposits"] for row in both["bank"]["months"]] == [400, 600]
    assert len(both["bank"]["accounts"]) == 2
    readings = readiness._plaid_observations(both)
    assert readings["values"] == {"average_daily_balance": 600, "deposit_frequency": 8}
    assert sorted(readings["file_ids"]) == ["report-01", "report-02"]
    counted = ["chase ••1111"]
    selected = cockpit.build_cockpit([original, refresh], [], counted_accounts=counted)
    assert cockpit.selected_bank_months(original, counted) == {"2026-06"}
    assert cockpit.bank_file_counted(original, counted)
    assert readiness._plaid_observations(selected)["values"] == {
        "average_daily_balance": 100, "deposit_frequency": 4, "low_balance": -15,
    }
    partial = _analysis([_ledger("1111", 200, count=0, balance_days_observed=29)])
    assert readiness._plaid_observations(cockpit.build_cockpit([partial], []))["values"] == {"deposit_frequency": 0}
    assert readiness._plaid_observations(cockpit.build_cockpit([{**original, "provider": "other"}], [])) == {}
    foreign = _analysis([_ledger("1111", 600, currency="EUR")])
    assert readiness._plaid_observations(cockpit.build_cockpit([foreign], []))["values"] == {"deposit_frequency": 4}


async def test_plaid_observations_refresh_readiness_without_rescoring(monkeypatch):
    db, profile, _, authority = authority_fixture.__wrapped__(monkeypatch)
    _receipt_database(db, profile, monkeypatch)
    before = await readiness.recompute(db, profile, idempotency_key="bank", expected_snapshot_version=None)
    authority["plaid_observations"] = readiness._plaid_observations(
        cockpit.build_cockpit([_analysis([_ledger("1111", 1200)])], []))
    after = await readiness.recompute(db, profile, idempotency_key="bank", expected_snapshot_version=None)
    assert after.snapshot_version > before.snapshot_version and after.score == before.score
    assert after.evidence_coverage_pct == before.evidence_coverage_pct
    metric = next(row for row in after.metrics if row["key"] == "average_daily_balance")
    assert metric["value"] == 1200 and metric["status"] == "observed"
    assert metric["source"]["kind"] == "plaid_assets" and metric["source"]["period"] == "2026-06"
    assert metric["source"]["currency"] == "USD"
    assert metric["source"]["informational"] and "file_ids" not in metric["source"]


@pytest.mark.parametrize("purpose", ["business_banking", "bank_connect"])
async def test_expired_room_cannot_send_or_return_bank_link(monkeypatch, purpose):
    room = SimpleNamespace(status="active", expires_at=datetime.now(UTC) - timedelta(seconds=1))
    monkeypatch.setattr(application_profiles.profiles, "load_profile", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(application_profiles, "_profile_room_link", AsyncMock(return_value=room))
    deliver = AsyncMock()
    monkeypatch.setattr(application_profiles, "_deliver_room_request", deliver)
    with pytest.raises(HTTPException) as exc:
        await application_profiles.send_application_room_reminder(
            uuid4(), SimpleNamespace(purpose=purpose), None, SimpleNamespace(role=Role.SUPER_ADMIN), None,
        )
    assert exc.value.status_code == 409
    deliver.assert_not_awaited()


async def test_scheduler_retrieves_existing_asset_reports(monkeypatch):
    recover = AsyncMock(return_value=1)
    monkeypatch.setattr("app.services.application_plaid_sync.recover_asset_reports", recover)
    await scheduler.job_plaid_report_recovery()
    recover.assert_awaited_once_with()


async def test_report_pdf_cannot_refetch_after_withdrawal(db, monkeypatch):
    from app.services import plaid_lifecycle

    _, _, profile = await _file(db)
    _, grant, report = _bank(db, profile)
    grant.revoked_at = datetime.now(UTC)
    report.encrypted_asset_report_token = "private"
    await db.flush()
    remote = AsyncMock()
    monkeypatch.setattr(plaid_lifecycle.plaid_client, "asset_report_pdf", remote)
    with pytest.raises(plaid_lifecycle.plaid_client.PlaidUnavailable, match="authorized"):
        await plaid_lifecycle.report_pdf(db, report)
    remote.assert_not_awaited()
