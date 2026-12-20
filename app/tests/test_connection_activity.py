"""Read visibility, historical truth and safe links across the two bank adapters."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.db import get_db
from app.dealer_os.models import DealerBusiness
from app.deps import get_current_user
from app.enums import Role
from app.models.connection_event import ConnectionEvent
from app.models.user import User
from app.models.user_access import UserProductAccess
from app.routers.connection_activity import router
from app.services import connection_activity as monitor
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _client, _file
from app.tests.test_readiness_plaid_monitoring import _bank

NOW = datetime.now(UTC)


@pytest.mark.parametrize("label", ["access-production-private", "Bank 1234567890", "Visit https://example.test"])
def test_untrusted_label_cannot_supply_a_token_account_or_link(label):
    assert monitor._clean(label) is None


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "activity")


@pytest.fixture
async def db(template_database, tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, app_env="production", primary_super_admin_email="admin@example.test",
        ses_from_address="desk@example.test", frontend_app_url="https://funding.example.test/",
        audit_app_url="https://audit.example.test",
    )
    monkeypatch.setattr(monitor, "get_settings", lambda: settings)
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "production")
    monkeypatch.setattr(monitor.plaid_client, "enabled", lambda: True)
    async with sqlite_session(template_database, tmp_path) as session:
        session.add(User(role=Role.SUPER_ADMIN, email="admin@example.test", clerk_id="user_primary"))
        await session.commit()
        yield session


async def test_scope_and_no_store(db):
    app = FastAPI()
    app.include_router(router)
    user = User(role=Role.LOAN_EXEC, account_status="active")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    path = "/admin/connection-activity"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        for role in (Role.CLIENT, Role.DEALER, Role.BROKER, Role.LOAN_EXEC):
            user.role = role
            assert (await api.get(path)).status_code == 403
        user.role = Role.SUPER_ADMIN
        user.account_status = "suspended"
        assert (await api.get(path)).status_code == 403
        user.account_status = "active"
        user.deleted_at = NOW
        assert (await api.get(path)).status_code == 403
        user.deleted_at = None
        response = await api.get(path)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.json()["email_recipient"] == "admin@example.test" and response.json()["email_ready"]
        assert (await api.get(path, params={"before": str(uuid4())})).status_code == 400


async def test_one_login_multiple_companies_and_separate_rooms(db):
    client = User(
        id=uuid4(), role=Role.CLIENT, email="owner@example.test", clerk_id="user_external",
        product_accesses=[UserProductAccess(product=p) for p in ("audit", "funding")],
    )
    db.add(client)
    _, _, funding = await _file(db, client=await _client(db, user_id=client.id))
    first = DealerBusiness(id=uuid4(), name="First", dealer_user_id=client.id)
    second = DealerBusiness(id=uuid4(), name="Second", dealer_user_id=client.id)
    hidden = [
        DealerBusiness(id=uuid4(), name="Training", is_training=True, dealer_user_id=client.id),
        DealerBusiness(id=uuid4(), name="Archived", archived_at=NOW, dealer_user_id=client.id),
        DealerBusiness(id=uuid4(), name="Sandbox"),
    ]
    db.add_all([first, second, *hidden])
    for business in hidden:
        bank, _, _ = _bank(db, business, True)
        if business.name == "Sandbox":
            bank.environment = "sandbox"
    _bank(db, first, True)
    await db.commit()
    data = await monitor.read_activity(db)
    rows = {c.owner_id: c for c in data.connections}
    assert set(rows) == {funding.id, first.id, second.id}
    assert rows[second.id].status == rows[funding.id].status == "not_connected"
    assert rows[second.id].last_updated_at is None and rows[second.id].item_id is None
    assert rows[first.id].status == "pending"
    assert rows[first.id].banking_url == f"https://audit.example.test/dealers/{first.id}/documents#plaid"
    assert [e.owner_id for e in data.events] == [first.id]
    client.product_accesses[0].enabled = False
    await db.commit()
    assert {c.owner_id for c in (await monitor.read_activity(db)).connections} == {first.id, funding.id}


async def test_timestamps_receipts_redaction_and_disconnection(db):
    intake, _, owner = await _file(db, business="Market\r\nFoods")
    bank, _, report = _bank(db, owner)
    bank.institution_name = "Test\nBank"
    bank.last_pulled_at = NOW - timedelta(days=2)
    bank.last_webhook_at = NOW - timedelta(hours=2)
    bank.accounts_label = bank.error = "private-details"
    report.ingested_at, report.bucket_file_id, report.status = NOW - timedelta(days=1), uuid4(), "ingested"
    await db.commit()
    data = await monitor.read_activity(db)
    (connection,) = data.connections
    assert connection.business_name == "Market Foods"
    assert connection.banking_url == f"https://funding.example.test/files/{intake.id}?section=banking"
    assert connection.last_change_at == data.events[0].occurred_at
    assert connection.last_sync_at == bank.last_pulled_at and connection.last_webhook_at == bank.last_webhook_at
    assert connection.last_evidence_at == report.ingested_at and connection.status == "active"
    assert connection.last_updated_at >= connection.last_webhook_at
    assert connection.next_refresh_at == bank.next_refresh_at
    assert "private" not in data.model_dump_json() and bank.item_id not in data.model_dump_json()
    event = await db.get(ConnectionEvent, data.events[0].id)
    event.email_error = event.reason = bank.update_mode_reason = "unknown-private-error"
    bank.status = "removed"
    report.status, report.removed_at = "removed", NOW
    await db.commit()
    content = await monitor.alert_content(db, event)
    assert "Test Bank" in content.body and "Market Foods" in content.title
    assert "private" not in str(content) and "\n" not in content.title
    data = await monitor.read_activity(db)
    (connection,) = data.connections
    assert "private" not in data.model_dump_json()
    assert connection.status == "disconnected" and not connection.auto_refresh
    assert connection.last_evidence_at == report.ingested_at and connection.next_refresh_at is None
    assert connection.latest_report_status is None
    intake.archived_at = NOW
    await db.commit()
    assert await monitor.alert_content(db, event) is None
    assert not (await monitor.read_activity(db)).events


async def test_filtered_history_ties_and_environment(db):
    owner = DealerBusiness(id=uuid4(), name="Orchard")
    db.add(owner)
    bank, other = uuid4(), uuid4()
    for index in range(55):
        db.add(ConnectionEvent(
            id=uuid4(), owner_id=owner.id, owner_kind="dealer", item_id=bank if index < 52 else other,
            environment="sandbox" if index == 0 else "production", event_type="paused", created_at=NOW,
        ))
    await db.commit()
    first = await monitor.read_activity(db, item_id=bank)
    assert first.has_more_events and len(first.events) == 50
    last = await monitor.read_activity(db, item_id=bank, before=first.events[-1].id)
    assert not last.has_more_events and len(last.events) == 1
    assert len({e.id for e in first.events + last.events}) == 51
    assert all(e.item_id == bank for e in first.events + last.events)
    with pytest.raises(monitor.InvalidCursor):
        await monitor.read_activity(db, item_id=other, before=first.events[-1].id)
    monitor.get_settings().primary_super_admin_email = "absent@example.test"
    data = await monitor.read_activity(db)
    assert not data.email_ready and data.email_recipient is None
