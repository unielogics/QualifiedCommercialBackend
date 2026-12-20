"""Connection events follow actual transactions across both Plaid adapters."""

from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, delete, event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os import router as dealer_api
from app.dealer_os.models import DealerBankConsent, DealerBusiness, DealerPlaidItem
from app.dealer_os.services import bank_consent, plaid_client, plaid_sync, plaid_webhook
from app.enums import Role
from app.models.application_profile import ApplicationBankConsent, ApplicationPlaidItem
from app.models.connection_event import ConnectionEvent
from app.models.user import User
from app.services import plaid_lifecycle, plaid_policy
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "connection_event_capture")


@pytest.fixture
async def db(template_database, tmp_path, monkeypatch):
    monkeypatch.setattr(plaid_client, "environment", lambda: "production")
    monkeypatch.setattr(plaid_client, "decrypt_token", lambda value: "access-production-private" if value else None)
    monkeypatch.setattr(plaid_client, "item_remove", AsyncMock())
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


def _item(kind="application", **values):
    owner = {"dealer_id" if kind == "dealer" else "profile_id": uuid4()}
    model = DealerPlaidItem if kind == "dealer" else ApplicationPlaidItem
    return model(
        **owner, item_id=uuid4().hex, environment="production", institution_name="Example Bank",
        encrypted_access_token="encrypted-private", accounts_label="Sensitive ••1234", **values,
    )


def _consent(item, granted, offset):
    dealer = isinstance(item, DealerPlaidItem)
    model = DealerBankConsent if dealer else ApplicationBankConsent
    owner = {"dealer_id": item.dealer_id} if dealer else {"profile_id": item.profile_id}
    return model(
        **owner, granted=granted, product_scope=["assets"], method="self_web",
        disclosure_version=bank_consent.BANK_DISCLOSURE_VERSION, disclosure_hash="a" * 64,
        disclosure_text="Sensitive", consenter_name="Sensitive",
        created_at=datetime.now(UTC) + timedelta(seconds=offset),
    )


async def _events(db):
    return list(await db.scalars(select(ConnectionEvent)))


async def _one(db, expected):
    await db.commit()
    (receipt,) = await _events(db)
    assert receipt.event_type == expected
    await db.execute(delete(ConnectionEvent))
    await db.commit()
    return receipt


@pytest.mark.parametrize("kind", ["application", "dealer"])
async def test_provider_transitions_and_repeated_webhooks(db, kind):
    item = _item(kind)
    db.add(item)
    await db.flush()
    item.update_mode_reason = "add_statements"
    connected = await _one(db, "connected")
    owner_id = item.dealer_id if kind == "dealer" else item.profile_id
    assert (connected.owner_kind, connected.owner_id, connected.item_id) == (kind, owner_id, item.id)
    assert connected.environment == "production" and connected.institution_name == item.institution_name
    assert connected.email_state == "pending" and connected.email_attempts == 0
    assert not connected.notified_at and not connected.email_error

    async def deliver(code, **data):
        await plaid_webhook.handle(db, {
            "webhook_type": "ITEM", "webhook_code": code, "item_id": item.item_id,
            "environment": "production", **data,
        })

    await deliver("ERROR", error={"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "private"})
    assert (await _one(db, "reconnect_required")).reason == "item_login_required"
    await deliver("ERROR", error={"error_code": "ITEM_LOGIN_REQUIRED"})
    await db.commit()
    assert not await _events(db)
    await deliver("LOGIN_REPAIRED")
    await _one(db, "reconnected")
    await deliver("LOGIN_REPAIRED")
    await deliver("NEW_ACCOUNTS_AVAILABLE")
    await db.commit()
    assert not await _events(db)
    await deliver("PENDING_EXPIRATION")
    assert (await _one(db, "reconnect_required")).reason == "pending_expiration"
    await deliver("PENDING_DISCONNECT")
    await db.commit()
    assert not await _events(db)
    await deliver("ERROR", error={"error_code": "ITEM_LOGIN_REQUIRED"})
    assert (await _one(db, "reconnect_required")).reason == "item_login_required"
    await deliver("ERROR", error={"error_code": "ITEM_LOCKED"})
    await db.commit()
    assert not await _events(db)
    await deliver("USER_PERMISSION_REVOKED")
    await _one(db, "revoked")
    await deliver("USER_PERMISSION_REVOKED")
    await plaid_lifecycle.disconnect_item(db, item)
    await db.commit()
    assert not await _events(db)
    item.status, item.auto_refresh, item.encrypted_access_token = "active", True, "replacement"
    await _one(db, "reconnected")
    item.auto_refresh = False
    await _one(db, "paused")
    item.auto_refresh = True
    await _one(db, "resumed")
    await plaid_lifecycle.disconnect_item(db, item)
    await _one(db, "disconnected")


async def test_transaction_coalescing_savepoints_and_rollbacks(db):
    item = _item()
    db.add(item)
    await db.flush()
    await db.rollback()
    await db.commit()
    assert not await _events(db)
    db.add(item)
    await _one(db, "connected")
    item.auto_refresh = False
    await db.flush()
    item.auto_refresh = True
    await db.commit()
    assert not await _events(db)
    async with db.begin_nested() as savepoint:
        item.auto_refresh = False
        await db.flush()
        await savepoint.rollback()
    await db.commit()
    assert not await _events(db)
    await db.refresh(item)
    async with db.begin_nested():
        item.auto_refresh = False
    assert not await _events(db)
    await _one(db, "paused")
    item.auto_refresh = True
    await db.flush()
    await db.rollback()
    await db.commit()
    assert not await _events(db)


async def test_no_replay_or_refresh_noise_and_only_safe_repair_codes(db):
    item = _item()
    db.add(item)
    await _one(db, "connected")
    sql = []
    event.listen(db.bind.sync_engine, "before_cursor_execute", lambda c, cur, stmt, *args: sql.append(stmt))
    item.status = "active"
    item.auto_refresh = True
    item.last_pulled_at = datetime.now(UTC)
    item.is_primary_operating = True
    await db.commit()
    assert not any(statement.startswith("SELECT") for statement in sql)
    item.status, item.error = "error", "provider retry"
    await db.commit()
    item.status, item.error = "active", None
    await db.commit()
    assert not await _events(db)
    item.status, item.update_mode_reason = "error", "access-production-private"
    receipt = await _one(db, "reconnect_required")
    assert receipt.reason == "item_error"
    for secret in (item.item_id, "private", "Sensitive", "••1234"):
        assert secret not in str({key: value for key, value in vars(receipt).items() if not key.startswith("_")})
    item.status, item.update_mode_reason = "active", None
    await db.flush()
    plaid_policy.request_account_selection(item)
    await db.commit()
    assert not await _events(db)


@pytest.mark.parametrize("kind", ["application", "dealer"])
async def test_consent_revoked_then_restored_without_churn(db, kind):
    item = _item(kind)
    db.add_all([item, _consent(item, True, -60)])
    await _one(db, "connected")
    if kind == "dealer":
        await bank_consent.revoke(db, dealer_id=item.dealer_id)
    else:
        db.add(_consent(item, False, -30))
    assert (await _one(db, "revoked")).reason == "consent_withdrawn"
    db.add(_consent(item, False, -15))
    await db.commit()
    assert not await _events(db)
    db.add(_consent(item, True, -10))
    assert (await _one(db, "reconnected")).reason == "consent_restored"
    await plaid_lifecycle.disconnect_item(db, item)
    await db.flush()
    db.add(_consent(item, False, -5))
    await _one(db, "disconnected")


async def test_stale_session_does_not_replay_existing_change(db):
    item = _item()
    db.add(item)
    await _one(db, "connected")
    async with AsyncSession(db.bind) as second:
        stale = await second.get(ApplicationPlaidItem, item.id)
        item.auto_refresh = False
        await db.commit()
        stale.auto_refresh = False
        await second.commit()
    assert [row.event_type for row in await _events(db)] == ["paused"]


async def test_route_and_background_commits_share_one_capture_path(db, monkeypatch):
    item = _item("dealer")
    staff = User(id=uuid4(), name="Administrator", role=Role.SUPER_ADMIN, email="desk@example.test")
    db.add_all([staff, DealerBusiness(id=item.dealer_id, name="Example"), item])
    await _one(db, "connected")
    pause = dealer_api.PlaidItemPatch(auto_refresh=False)
    await dealer_api.plaid_patch(item.dealer_id, item.id, pause, staff, db)
    await dealer_api.plaid_patch(item.dealer_id, item.id, pause, staff, db)
    await _one(db, "paused")
    await plaid_sync._bookkeep(db, item.id, error="transient service failure", retry_days=1)
    await plaid_sync._bookkeep(db, item.id, error=None, retry_days=30, pulled=True)
    assert not await _events(db)
    monkeypatch.setattr(plaid_client, "item_get", AsyncMock(return_value={
        "item": {"error": {"error_code": "ITEM_LOGIN_REQUIRED"}},
    }))
    await plaid_policy.reconcile_item(db, item)
    await _one(db, "reconnect_required")


@pytest.mark.parametrize("kind", ["application", "dealer"])
async def test_consent_ties_match_banking_and_monitoring_and_ignore_old_grants(db, kind):
    item = _item(kind)
    granted = _consent(item, True, -3)
    granted.id = UUID(int=1)
    db.add_all([item, granted])
    await _one(db, "connected")
    withdrawal = _consent(item, False, -3)
    withdrawal.id, withdrawal.created_at = UUID(int=2), granted.created_at
    db.add(withdrawal)
    assert (await _one(db, "revoked")).reason == "consent_withdrawn"
    db.add(_consent(item, True, -60))
    await db.commit()
    assert not await _events(db)
    if kind == "dealer":
        assert not (await bank_consent.state(db, item.dealer_id)).granted
    else:
        assert await plaid_policy.application_consent(db, item.profile_id) is None


async def test_distinct_link_replacement_and_initial_reconciliation(db):
    original = _item()
    db.add(original)
    await _one(db, "connected")
    replacement = _item()
    replacement.profile_id = original.profile_id
    replacement.institution_name = "access-production-misplaced"
    await plaid_lifecycle.disconnect_item(db, original)
    db.add(replacement)
    await db.flush()
    plaid_policy.request_account_selection(replacement)
    await db.commit()
    rows = await _events(db)
    assert len(rows) == 2
    assert {(r.event_type, r.item_id) for r in rows} == {
        ("disconnected", original.id), ("reconnect_required", replacement.id),
    }
    assert all("misplaced" not in (row.institution_name or "") for row in rows)


async def test_moving_same_item_between_adapters_is_not_a_new_link(db):
    item = _item()
    db.add(item)
    await _one(db, "connected")
    destination = _item("dealer")
    destination.item_id = item.item_id
    db.add(destination)
    item.status = "removed"
    await db.commit()
    assert not await _events(db)


def test_migration_round_trip_and_postgres_sql():
    migration = run_path(str(Path(__file__).parents[2] / "alembic/versions/0339_connection_events.py"))
    sql = StringIO()
    with Operations.context(MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})):
        migration["upgrade"]()
    assert "CREATE TABLE connection_events" in sql.getvalue()
    assert "INSERT INTO" not in sql.getvalue()
    with create_engine("sqlite://").begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration["upgrade"]()
        assert set(ConnectionEvent.__table__.columns.keys()) == {c["name"] for c in inspect(conn).get_columns("connection_events")}
        migration["downgrade"]()
        assert not inspect(conn).has_table("connection_events")
