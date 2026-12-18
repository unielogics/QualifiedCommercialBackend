from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import db as database
from app.dealer_os import schemas
from app.dealer_os.services import bank_consent, plaid_assets, plaid_client, plaid_webhook
from app.models.application_profile import ApplicationPlaidItem, PlaidAssetReport
from app.schemas import application_profile
from app.services import application_plaid_sync as sync
from app.services import bucket_ai, plaid_lifecycle, plaid_policy


@pytest.fixture(autouse=True)
def sandbox(monkeypatch):
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "sandbox")
    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "assets,statements")
    monkeypatch.setattr(plaid_client, "enabled", lambda: True)
    monkeypatch.setattr(plaid_client, "_post", AsyncMock(side_effect=AssertionError("network")))


def source(**kwargs):
    return ApplicationPlaidItem(
        id=uuid4(), profile_id=uuid4(), item_id="example", environment="sandbox",
        encrypted_access_token="cipher", plaid_products=["assets"],
        plaid_products_checked_at=datetime.now(UTC), auto_refresh=True, status="active",
        **kwargs,
    )


def asset(item):
    return PlaidAssetReport(
        id=uuid4(), profile_id=item.profile_id, source_item_ids=[str(item.id)],
        asset_report_id="report", status="ready", environment="sandbox", days_requested=210,
        created_at=datetime.now(UTC) - timedelta(minutes=45),
        encrypted_asset_report_token=plaid_client.encrypt_token("report-token"),
    )


def result(row):
    return SimpleNamespace(scalar_one_or_none=lambda: row, scalars=lambda: SimpleNamespace(all=lambda: row))


def session(monkeypatch, *rows):
    db = SimpleNamespace(
        add=Mock(), execute=AsyncMock(side_effect=[result(row) for row in rows]),
        get=AsyncMock(), flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock(),
        begin_nested=lambda: nullcontext(),
    )
    monkeypatch.setattr(database, "SessionLocal", lambda: nullcontext(db))
    return db


@pytest.mark.parametrize("schema", [schemas.PlaidAssetReportCreate, application_profile.PlaidAssetReportCreate])
def test_report_history_cannot_exceed_disclosure(schema):
    assert schema().days_requested == 210
    with pytest.raises(ValidationError):
        schema(days_requested=211)


async def test_unconfigured_public_oauth_never_falls_back_to_team(monkeypatch):
    monkeypatch.setenv("DEALER_OS_PLAID_REDIRECT_URI", "https://example.test/team")
    post = AsyncMock(return_value=SimpleNamespace(json=lambda: {"link_token": "link"}))
    monkeypatch.setattr(plaid_client, "_post", post)
    await plaid_client.create_link_token(dealer_id="file", dealer_name="client", redirect_override="")
    await plaid_client.create_update_link_token(access_token="access", client_user_id="file", redirect_override="")
    await plaid_client.create_link_token(dealer_id="file", dealer_name="client")
    assert ["redirect_uri" in call.args[1] for call in post.await_args_list] == [False, False, True]
    with pytest.raises(plaid_client.PlaidUnavailable):
        await plaid_client.create_link_token(dealer_id="file", dealer_name="client", requested_products=[])


@pytest.mark.parametrize("granted, revoked", [(False, None), (True, datetime.now(UTC))])
async def test_latest_decision_blocks_report_retrieval_and_repair(monkeypatch, granted, revoked):
    item = source()
    report = asset(item)
    decision = SimpleNamespace(granted=granted, revoked_at=revoked)
    db = session(monkeypatch, [item], decision, decision)
    assert await plaid_lifecycle.authorized_report_items(db, report) == []
    sql = str(db.execute.await_args_list[1].args[0]).split("WHERE")[1]
    assert ".granted" not in sql and ".revoked_at" not in sql
    monkeypatch.setattr(plaid_lifecycle, "decrypted_access_token", lambda _: "test")
    monkeypatch.setattr(plaid_policy, "for_item", AsyncMock(return_value=(plaid_policy.PlaidProductPolicy(True, False), object())))
    with pytest.raises(plaid_client.PlaidUnavailable, match="disclosure"):
        await plaid_lifecycle.complete_update(db, item)
    plaid_client._post.assert_not_awaited()


async def test_existing_report_recovers_to_verified_analysis_and_recalculates(monkeypatch):
    item = source()
    report = asset(item)
    report.status = "pending"
    consent = SimpleNamespace(granted=True, revoked_at=None, product_scope=["assets"],
                              disclosure_version=bank_consent.BANK_DISCLOSURE_VERSION)
    db = session(monkeypatch, ["report"], report, report, [item], consent)
    profile = SimpleNamespace(id=item.profile_id, primary_bucket_id=uuid4(), dealer_id=None,
                              plaid_assets_enabled=True, plaid_statements_enabled=False, intake_id=None)
    db.get.return_value = profile
    payload = {"report": {"date_generated": "2026-12-10", "days_requested": 210, "items": [{
        "institution_name": "Bank", "item_id": item.item_id, "accounts": [{
            "mask": "1234", "type": "depository", "days_available": 210,
            "balances": {"iso_currency_code": "USD"},
            "transactions": [
                {"date": "2026-11-01", "amount": -300, "name": "Stripe payout"},
                {"date": "2026-11-02", "amount": -500, "name": "Owner contribution"},
                {"date": "2026-11-03", "amount": -100, "pending": True},
                {"date": "2026-11-04", "amount": 20, "name": "Returned payment"},
            ],
        }, {"type": "credit", "transactions": [{"date": "2026-11-05", "amount": -900}]}],
    }]}}
    monkeypatch.setattr(plaid_client, "asset_report_get", AsyncMock(return_value=payload))
    monkeypatch.setattr(plaid_client, "asset_report_pdf", AsyncMock(return_value=b"%PDF-1.7"))
    monkeypatch.setattr(sync, "_put_pdf", AsyncMock())
    monkeypatch.setattr(sync, "bank_statement_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(sync, "log_profile_action", AsyncMock())
    project = AsyncMock()
    monkeypatch.setattr(bucket_ai, "_reconcile_analysis_consumers", project)
    assert await sync.recover_asset_reports() == 1
    plaid_client._post.assert_not_awaited()
    assert report.status == "ingested" and report.bucket_file_id and report.ingested_at
    assert report.ingested_at == item.last_pulled_at and item.next_refresh_at == item.last_pulled_at + timedelta(days=30)
    project.assert_awaited_once()
    analysis = project.await_args.kwargs["analysis"]
    assert analysis.provider == "plaid" and analysis.bucket_file_id == report.bucket_file_id
    assert len(analysis.analysis["accounts"]) == 1
    month = analysis.analysis["key_facts"]["months"][-1]
    assert month["currency"] == "USD" and month["number_of_deposits"] == 2
    assert month["total_deposits_and_credits"] == 800 and month["returned_payment_count"] == 1
    assert month["qualifying_deposit_count"] == 1


async def test_empty_report_requests_account_selection_and_stops_new_orders(monkeypatch):
    item = source()
    report = asset(item)
    db = session(monkeypatch, report, report)
    db.get.return_value = SimpleNamespace(id=item.profile_id, primary_bucket_id=uuid4(), dealer_id=None,
                                         plaid_assets_enabled=True, plaid_statements_enabled=False)
    monkeypatch.setattr(plaid_lifecycle, "authorized_report_items", AsyncMock(return_value=[item]))
    monkeypatch.setattr(plaid_client, "asset_report_get", AsyncMock(return_value={
        "report": {"items": [{"item_id": item.item_id, "accounts": []}]},
        "warnings": [{"warning_code": "OWNERS_UNAVAILABLE"}],
    }))
    assert not await sync.ingest_asset_report_background("report")
    assert report.status == "error" and "business checking" in report.error
    assert item.update_mode_reason == "no_bank_accounts" and item.update_mode_account_selection
    assert item.last_pulled_at is None and item.next_refresh_at is None
    policy = plaid_policy.PlaidProductPolicy(True, False)
    assert plaid_policy.authorization_state(item, policy) == "attention_required"
    assert not plaid_policy.refresh_policy(item, policy, ["assets"]).assets_enabled
    with pytest.raises(plaid_client.PlaidUnavailable):
        await plaid_lifecycle.create_asset_report(db, profile_id=item.profile_id, items=[item])
    plaid_client._post.assert_not_awaited()
    assert await plaid_webhook.handle(session(monkeypatch, report), {
        "webhook_type": "ASSETS", "webhook_code": "PRODUCT_READY", "asset_report_id": "report",
    }) == "ignored: asset report failed"


async def test_recovery_records_safe_retry_and_does_not_place_another_order(monkeypatch):
    report = asset(source())
    db = session(monkeypatch, report, report)
    monkeypatch.setattr(sync, "ingest_asset_report", AsyncMock(side_effect=RuntimeError("sensitive")))
    assert not await sync.ingest_asset_report_background("report")
    db.rollback.assert_awaited_once()
    assert report.status == "ingest_error" and "sensitive" not in report.error
    plaid_client._post.assert_not_awaited()


async def test_repeated_manual_order_uses_outstanding_report(monkeypatch):
    item = source()
    report = asset(item)
    db = session(monkeypatch, [report])
    assert await plaid_lifecycle.create_asset_report(db, profile_id=item.profile_id, items=[item]) is report
    plaid_client._post.assert_not_awaited()


async def test_late_webhooks_cannot_resurrect_disconnected_bank(monkeypatch):
    item = source()
    item.status = "removed"
    assert await plaid_webhook.handle(session(monkeypatch, item), {
        "webhook_type": "ITEM", "webhook_code": "LOGIN_REPAIRED", "item_id": item.item_id,
    }) == "ignored: item removed"
    assert item.status == "removed" and item.next_refresh_at is None


def test_report_never_overwrites_pending_statements_or_turns_missing_history_into_zero():
    due = datetime.now(UTC)
    item = source(statements_refresh_state="ready", next_refresh_at=due)
    payload = {"report": {"date_generated": "2026-12-10", "days_requested": 210, "items": [{
        "item_id": item.item_id, "accounts": [{"type": "depository", "days_available": 210,
            "historical_balances": [{"date": "2026-11-12", "current": 100}], "transactions": []}],
    }]}, "warnings": [{"warning_code": "TRANSACTIONS_UNAVAILABLE", "cause": {"item_id": item.item_id}}]}
    month = plaid_assets.normalize_asset_report(payload)[0]["months"][0]
    assert not month["transaction_period_complete"] and month["number_of_deposits"] is None
    assert month["total_deposits"] is None and month["nsf_count"] is None
    report = asset(item)
    plaid_lifecycle.record_asset_delivery(report, [item], payload)
    assert report.error and item.last_pulled_at is None
    assert item.next_refresh_at == due and item.statements_refresh_state == "ready"
