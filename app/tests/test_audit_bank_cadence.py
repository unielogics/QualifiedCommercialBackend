"""Exercise Audit settings, actual due queries and product isolation without live Plaid."""
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import db as database
from app.dealer_os import router as api
from app.dealer_os.models import DealerAuditLog, DealerBankConsent, DealerBusiness, DealerPlaidItem
from app.dealer_os.services import (
    bank_consent,
    plaid_cadence,
    plaid_client,
    plaid_sync,
    plaid_webhook,
)
from app.enums import Role
from app.models.application_profile import PlaidAssetReport
from app.services import connection_activity, plaid_lifecycle
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "audit_bank_cadence")


@pytest.fixture
async def db(template_database, tmp_path, monkeypatch):
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "sandbox")
    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "assets,statements")
    monkeypatch.setattr(plaid_client, "enabled", lambda: True)
    monkeypatch.setattr(plaid_client, "decrypt_token", lambda token: token)
    monkeypatch.setattr(plaid_client, "encrypt_token", lambda token: token)
    monkeypatch.setattr(plaid_client, "_post", AsyncMock(side_effect=AssertionError("No network")))
    monkeypatch.setattr(plaid_client, "asset_report_create", AsyncMock(return_value=("report", "demo")))
    monkeypatch.setattr(plaid_client, "statements_refresh", AsyncMock())
    monkeypatch.setattr(plaid_client, "statements_list", AsyncMock(return_value={"statements": []}))
    monkeypatch.setattr(plaid_client, "statements_download", AsyncMock())
    async with sqlite_session(template_database, tmp_path) as session:
        monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(session.bind, expire_on_commit=False))
        yield session
    plaid_client._post.assert_not_awaited()


def user(role):
    return SimpleNamespace(id=uuid4(), role=role, name="Tester")


def bank(owner, **kwargs):
    return DealerPlaidItem(
        dealer_id=owner.id, item_id=uuid4().hex, accounts_label="Checking", environment="sandbox",
        plaid_products=["assets", "statements"], plaid_products_checked_at=datetime.now(UTC),
        encrypted_access_token=uuid4().hex, **kwargs,
    )


async def setup(db, *, scope=None, monitored=True):
    now = datetime.now(UTC)
    owner = DealerBusiness(
        id=uuid4(), name="Example", plaid_assets_enabled=True, plaid_statements_enabled=True,
    )
    grant = DealerBankConsent(
        dealer_id=owner.id, method="self_web", product_scope=scope or ["assets", "statements"],
        disclosure_version=bank_consent.MONITORING_VERSION if monitored else bank_consent.BANK_DISCLOSURE_VERSION,
        granted=True, disclosure_text="fixture", disclosure_hash="a" * 64, created_at=now - timedelta(days=30),
    )
    item = bank(
        owner, refresh_cadence="daily" if monitored else "monthly",
        next_refresh_at=now, next_activity_at=now, next_statement_at=now + timedelta(days=20),
        last_activity_at=now - timedelta(days=2),
    )
    db.add_all([owner, grant, item])
    await db.commit()
    return owner, grant, item


@pytest.mark.parametrize("cadence,days", [
    ("daily", 1), ("every_3_days", 3), ("every_5_days", 5), ("weekly", 7),
    ("biweekly", 14), ("monthly", 29),
])
def test_intervals_and_calendar_rollover(cadence, days):
    start = datetime(2028, 1, 31, 12, tzinfo=UTC)
    assert plaid_cadence.next_activity(start, cadence) == start + timedelta(days=days)
    assert plaid_cadence.next_activity(datetime(2026, 12, 31), "monthly") == datetime(2027, 1, 31, tzinfo=UTC)
    with pytest.raises(ValidationError):
        api.PlaidItemPatch(refresh_cadence="hourly")


def test_migration_preserves_existing_deadlines():
    script = run_path(str(Path(__file__).parents[2] / "alembic/versions/0340_audit_bank_cadence.py"))
    output = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        script["upgrade"]()
        script["downgrade"]()
    sql = output.getvalue()
    assert "DEFAULT 'monthly' NOT NULL" in sql
    assert sql.count("ADD COLUMN statements_through DATE") == 2
    assert "THEN next_refresh_at END" in sql and "DROP COLUMN refresh_cadence" in sql


async def test_authenticated_opt_in_admin_setting_and_newer_monthly_grant(db):
    owner, grant, item = await setup(db, scope=["assets"], monitored=False)
    client, admin = user(Role.DEALER), user(Role.SUPER_ADMIN)
    owner.dealer_user_id = client.id
    await db.commit()
    daily = api.PlaidItemPatch(refresh_cadence="daily")
    for role in (Role.LOAN_EXEC, Role.DEALER, Role.FIELD_REP):
        with pytest.raises(HTTPException) as denied:
            await api.plaid_patch(owner.id, item.id, daily, user(role), db)
        assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as needs_consent:
        await api.plaid_patch(owner.id, item.id, daily, admin, db)
    assert needs_consent.value.status_code == 409
    state = await api.plaid_state(owner.id, client, db)
    assert state.items[0].refresh_cadence == "monthly"
    offer = state.consent
    assert "up to once a day" in offer.monitoring_disclosure_text
    assert "Plaid Statements:" not in offer.monitoring_upgrade_text
    assert not offer.monitoring_authorized
    background = BackgroundTasks()

    async def sign(key=None):
        return await api.grant_bank_consent(
            owner.id, api.BankConsentGrant(consenter_name="Owner", monitoring_disclosure_hash=key),
            SimpleNamespace(headers={}, client=None), background, client, db,
        )

    with pytest.raises(HTTPException) as mismatch:
        await sign("f" * 64)
    assert mismatch.value.status_code == 400
    accepted = await sign(offer.monitoring_upgrade_hash)
    assert accepted.monitoring_authorized and accepted.product_scope == ["assets"] and not accepted.granted
    assert not background.tasks
    stored = await db.scalar(select(DealerBankConsent).where(DealerBankConsent.id != grant.id))
    assert stored.disclosure_text == offer.monitoring_upgrade_text
    assert stored.disclosure_hash == offer.monitoring_upgrade_hash and stored.captured_by_user_id == client.id
    before = plaid_cadence.utc(item.next_statement_at)
    await api.plaid_patch(owner.id, item.id, daily, admin, db)
    assert item.refresh_cadence == "daily" and plaid_cadence.utc(item.next_activity_at) <= datetime.now(UTC)
    assert plaid_cadence.utc(item.next_statement_at) == before
    assert await db.scalar(select(DealerAuditLog).where(DealerAuditLog.action == "plaid.refresh_cadence"))
    assert (await api.plaid_state(owner.id, admin, db)).items[0].refresh_cadence == "daily"
    assert not (await sign()).monitoring_authorized
    await db.refresh(item)
    assert item.refresh_cadence == "monthly" and item.next_refresh_at == item.next_statement_at
    plaid_client.asset_report_create.assert_not_awaited()


async def test_sweep_groups_only_due_activity_and_reuses_pending_coverage(db):
    owner, _, item = await setup(db)
    now = datetime.now(UTC)
    due = bank(owner, refresh_cadence="daily", next_activity_at=now, next_refresh_at=now,
               next_statement_at=item.next_statement_at)
    other = bank(owner, next_refresh_at=now + timedelta(days=1), next_activity_at=now + timedelta(days=1))
    paused = bank(owner, auto_refresh=False, refresh_cadence="daily", next_refresh_at=now, next_activity_at=now)
    db.add_all([due, other, paused])
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 2}
    plaid_client.asset_report_create.assert_awaited_once()
    assert set(plaid_client.asset_report_create.await_args.args[0]) == {
        due.encrypted_access_token, item.encrypted_access_token,
    }
    assert await plaid_sync.refresh_due() == {"items": 0}
    await db.refresh(item)
    assert item.sync_claim_until is None
    assert item.next_refresh_at == item.next_activity_at < item.next_statement_at
    report = await db.scalar(select(PlaidAssetReport))
    plaid_lifecycle.record_asset_delivery(report, [item, due], {"items": [
        {"item_id": bank.item_id, "accounts": [{"type": "depository"}]} for bank in (item, due)
    ]})
    assert item.last_activity_at == report.ingested_at
    assert item.next_refresh_at == report.ingested_at + timedelta(days=1)
    await db.commit()
    activity = await connection_activity.read_activity(db)
    row = next(c for c in activity.connections if c.item_id == item.id)
    assert row.refresh_cadence == "daily" and row.next_activity_at == item.next_refresh_at
    plaid_client.statements_refresh.assert_not_awaited()
    plaid_client.statements_list.assert_not_awaited()
    plaid_client.statements_download.assert_not_awaited()


async def test_statement_callback_does_not_reorder_activity_or_bill_an_empty_retry(db):
    owner, _, item = await setup(db)
    now = datetime.now(UTC)
    item.next_statement_at = now
    item.next_activity_at = now + timedelta(days=4)
    item.refresh_cadence = "weekly"
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    plaid_client.statements_refresh.assert_awaited_once()
    payload = {
        "webhook_type": "STATEMENTS", "webhook_code": "STATEMENTS_REFRESH_COMPLETE",
        "item_id": item.item_id, "environment": "sandbox",
    }
    await db.refresh(item)
    assert item.statements_refresh_state == "pending" and item.next_refresh_at == item.next_statement_at
    await plaid_webhook.handle(db, {**payload, "result": "FAILED"})
    assert item.next_statement_at >= now + timedelta(days=1)
    await plaid_webhook.handle(db, {**payload, "result": "SUCCESS"})
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    await db.refresh(item)
    assert item.next_statement_at.replace(tzinfo=UTC) >= now + timedelta(days=30)
    assert item.next_refresh_at == item.next_activity_at
    assert item.last_pulled_at is None
    owner.plaid_assets_enabled = False
    await db.commit()
    await plaid_sync.sync_item(db, item)
    assert item.next_refresh_at < now + timedelta(days=2)
    assert item.statements_refresh_state == "ready"
    item.next_refresh_at = item.next_statement_at = now
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    assert plaid_client.statements_list.await_count == 3
    plaid_client.statements_refresh.assert_awaited_once()
    plaid_client.asset_report_create.assert_not_awaited()


async def test_funding_empty_initial_listing_retries_without_another_paid_refresh(db, monkeypatch):
    from app.models.application_profile import ApplicationPlaidItem, ApplicationProfile
    from app.services import application_plaid_sync, plaid_policy

    now = datetime.now(UTC)
    profile = ApplicationProfile(id=uuid4(), primary_bucket_id=uuid4(),
                                 plaid_assets_enabled=False, plaid_statements_enabled=True)
    item = ApplicationPlaidItem(
        profile_id=profile.id, item_id=uuid4().hex, plaid_products=["statements"],
        plaid_products_checked_at=now, encrypted_access_token="synthetic",
        environment="sandbox", accounts_label="Checking", created_at=now - timedelta(days=2),
    )
    monkeypatch.setattr(plaid_policy, "consented_products", AsyncMock(return_value=["statements"]))
    db.add_all([profile, item])
    await db.commit()
    await application_plaid_sync.sync_item(db, item)
    assert item.statements_through == item.created_at.date()
    assert item.statements_refresh_state == "ready"
    assert item.next_refresh_at < now + timedelta(days=2)
    await application_plaid_sync.sync_item(db, item, scheduled=True)
    assert item.statements_refresh_state is None
    assert item.next_refresh_at >= now + timedelta(days=30)
    assert item.last_pulled_at is None
    assert plaid_client.statements_list.await_count == 2
    plaid_client.statements_refresh.assert_not_awaited()


async def test_claim_pause_revocation_and_archived_or_training_files(db):
    owner, grant, item = await setup(db)
    item.sync_claim_until = datetime.now(UTC) + timedelta(hours=1)
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 0}
    item.sync_claim_until = datetime.now(UTC) - timedelta(hours=1)
    for row, key, value in (
        (owner, "archived_at", datetime.now(UTC)), (owner, "is_training", True),
        (item, "auto_refresh", False), (item, "status", "revoked"), (item, "environment", "production"),
    ):
        original = getattr(row, key)
        setattr(row, key, value)
        await db.commit()
        assert await plaid_sync.refresh_due() == {"items": 0}
        setattr(row, key, original)
    grant.revoked_at = datetime.now(UTC)
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    await db.refresh(item)
    assert item.next_refresh_at is item.next_activity_at is item.next_statement_at is None
    plaid_client.asset_report_create.assert_not_awaited()
    plaid_client.statements_refresh.assert_not_awaited()


async def test_dual_due_writes_separate_deadlines_and_preserves_fast_callback(db, monkeypatch):
    _, _, item = await setup(db)
    item.next_statement_at = item.next_refresh_at
    await db.commit()

    async def deliver_before_response(_token, *, through):
        assert through is None
        async with database.SessionLocal() as callback:
            assert await plaid_webhook.handle(callback, {
                "webhook_type": "STATEMENTS", "webhook_code": "STATEMENTS_REFRESH_COMPLETE",
                "item_id": item.item_id, "environment": "sandbox", "result": "SUCCESS",
            }) == "sync queued"
            await callback.commit()

    monkeypatch.setattr(plaid_client, "statements_refresh", AsyncMock(side_effect=deliver_before_response))
    assert await plaid_sync.refresh_due() == {"items": 1}
    await db.refresh(item)
    assert item.statements_refresh_state == "ready"
    assert item.next_refresh_at == item.next_statement_at < item.next_activity_at
    assert item.statements_through == item.statements_refresh_requested_at.date()
    assert await plaid_sync.refresh_due() == {"items": 1}
    await db.refresh(item)
    assert item.next_refresh_at == item.next_activity_at < item.next_statement_at
    plaid_client.asset_report_create.assert_awaited_once()
    plaid_client.statements_refresh.assert_awaited_once()
    plaid_client.statements_list.assert_awaited_once()


async def test_ordinary_permission_never_accelerates_or_adds_statement_access(db):
    _, grant, item = await setup(db, scope=["assets"])
    grant.disclosure_version = bank_consent.BANK_DISCLOSURE_VERSION
    item.next_statement_at = item.next_refresh_at
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    await db.refresh(item)
    assert item.refresh_cadence == "monthly"
    assert item.next_statement_at is None
    assert item.next_refresh_at.replace(tzinfo=UTC) == plaid_cadence.next_activity(item.last_activity_at, "monthly")
    plaid_client.asset_report_create.assert_not_awaited()
    plaid_client.statements_refresh.assert_not_awaited()


async def test_feed_only_advertises_authorized_products_and_eligible_accounts(db):
    _, grant, item = await setup(db)

    async def read():
        await db.commit()
        return (await connection_activity.read_activity(db)).connections[0]

    item.update_mode_reason = "no_bank_accounts"
    row = await read()
    assert not row.refresh_cadence and row.next_activity_at is None and row.next_statement_at
    item.update_mode_reason = None
    grant.product_scope = ["assets"]
    row = await read()
    assert row.refresh_cadence == "daily" and row.next_activity_at and not row.next_statement_at
    item.auto_refresh = False
    row = await read()
    assert not row.next_activity_at and not row.next_statement_at


async def test_new_activity_after_daily_interval_reuses_neither_monthly_cache_nor_other_banks(db):
    owner, _, item = await setup(db, scope=["assets"])
    yesterday = datetime.now(UTC) - timedelta(days=1, hours=1)
    other = bank(owner, next_activity_at=yesterday, next_refresh_at=yesterday, auto_refresh=False)
    db.add(other)
    await db.flush()
    db.add(PlaidAssetReport(
        dealer_id=owner.id, environment="sandbox", status="ingested", ingested_at=yesterday,
        asset_report_id="old", days_requested=210, created_at=yesterday,
        source_item_ids=[str(item.id), str(other.id)], document_id=uuid4(),
    ))
    await db.commit()
    assert await plaid_sync.refresh_due() == {"items": 1}
    plaid_client.asset_report_create.assert_awaited_once()
    assert plaid_client.asset_report_create.await_args.args[0] == [item.encrypted_access_token]
    plaid_client.statements_refresh.assert_not_awaited()
