"""End-to-end retrieval with a local database, signed callbacks and GET-only synthetic Middesk."""

import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import db as database
from app.config import Settings
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.middesk_verify import MiddeskVerifyEvent, MiddeskVerifyRun
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import middesk_verify_webhook as hook
from app.services import middesk_verify as verify
from app.services import middesk_verify_client as provider
from app.services import middesk_verify_orders as orders
from app.services import middesk_verify_sync as sync
from app.tests._sqlite_schema import sqlite_session, sqlite_template

RISK = ["tax_liens", "ucc_liens", "litigations", "bankruptcies"]
SECRET = "local-only-synthetic-webhook-signature-key"


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "verify_sync")


@pytest.fixture
async def file(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        monkeypatch.setattr(database, "SessionLocal", sessions)
        intake = PublicUnderwritingIntake(
            id=uuid4(), bucket_id=uuid4(), token_hash=str(uuid4()), full_name="Fictional Contact",
            email="contact@example.test", business_name="Fixture Co",
        )
        profile = ApplicationProfile(id=uuid4(), intake_id=intake.id)
        admin = User(id=uuid4(), role=Role.SUPER_ADMIN, email="tester@example.test")
        business = uuid4()
        run = MiddeskVerifyRun(
            id=uuid4(), profile_id=profile.id, request_id=uuid4(), requested_by_user_id=admin.id,
            reviewed_digest="fixture", status="pending", provider_business_id=business,
        )
        settings = Settings(
            _env_file=None, app_env="production", middesk_verify_enabled=True,
            middesk_production_webhook_secret=SECRET, middesk_verify_profile_ids=str(profile.id),
            middesk_production_key="mk_live_noncredential_fixture", middesk_verify_api_key=None,
            middesk_sandbox_profile_ids="",
        )
        for module in (hook, provider, verify):
            monkeypatch.setattr(module, "get_settings", lambda: settings)
        data = {
            "id": str(business), "external_id": f"qc-verify-{run.id}", "object": "business", "status": "in_review",
            "orders": [{"id": str(uuid4()), "product": provider.PRODUCT, "status": "completed"}],
            "name": "Fixture Co", "updated_at": "2026-02-03T12:30:00Z",
        }
        now = datetime.now(UTC)
        fixture = SimpleNamespace(
            db=db, sessions=sessions, admin=admin, profile=profile, intake=intake, run=run, settings=settings,
            data=data, business=business, requests=[], code=200, now=now,
        )
        monkeypatch.setattr(sync, "_now", lambda: fixture.now)

        async def respond(request):
            fixture.requests.append((request.method, request.url.path))
            assert request.method == "GET" and request.url.host == "api.middesk.com"
            if request.url.path == f"/v1/businesses/{business}/connections":
                return httpx.Response(200, json={"object": "list", "data": []})
            assert request.url.path == f"/v1/businesses/{business}"
            return httpx.Response(fixture.code, json=data)

        monkeypatch.setattr(
            verify, "MiddeskVerifyClient", lambda: provider.MiddeskVerifyClient(transport=httpx.MockTransport(respond)),
        )
        sync.schedule(run)
        db.add_all([intake, profile, admin, run])
        await db.commit()
        yield fixture


async def webhook(file, event_id, business=None):
    app = FastAPI()
    app.include_router(hook.router)
    body = json.dumps({
        "object": "event", "id": event_id, "type": "order.updated",
        "data": {"object": {"object": "order", "id": str(uuid4()), "business_id": str(business or file.business),
                            "status": "rejected", "private": "must not enter report"}},
    }).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://qc.test") as client:
        response = await client.post("/webhooks/middesk/production", content=body, headers={
            "X-Middesk-Signature-256": hmac.digest(SECRET.encode(), body, "sha256").hex(),
        })
        assert response.status_code == 200


async def tick(file, seconds=0):
    file.now += timedelta(seconds=seconds)
    await sync.drain_due()
    await file.db.refresh(file.run)
    return verify.read_run(file.run)


async def pending_risk(file):
    verify.apply_result(file.run, file.data)
    orders.reserve(file.run, RISK, file.admin.id)
    for key in RISK:
        order_id = str(uuid4())
        orders.reconcile(file.run, {(key,): (order_id, "pending")})
        file.data["orders"].append({"id": order_id, "status": "completed", "product": key})
    sync.schedule(file.run)
    await file.db.commit()


async def test_signed_delivery_four_addons_authoritative_read_and_single_grouped_alert(file):
    await pending_risk(file)
    file.data.update(
        liens=[{"type": "ucc", "file_number": "UCC-FIXTURE-1", "state": "NY", "status": "active"}],
        litigations=[], bankruptcies=[],
        review={"tasks": [{"key": "name", "category": "name", "status": "failure"}]},
    )
    await webhook(file, "other-company", uuid4())
    await webhook(file, "event-a")
    await webhook(file, "event-b")
    await webhook(file, "event-a")
    assert not file.requests
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyEvent)) == 2
    report = await tick(file)
    assert report.sync.state == "complete" and report.sync.last_synced_at == file.now
    assert report.sync.next_sync_at is None and report.status == "needs_review"
    assert report.ucc.filings[0].filing_number == "UCC-FIXTURE-1"
    assert any(row.category == "name" and row.status == "no_match" for row in report.findings)
    assert {row.product: row.count for row in report.products if row.product in RISK} == dict.fromkeys(RISK, 0) | {
        "ucc_liens": 1,
    }
    assert "must not enter report" not in json.dumps(file.run.research)
    notice = (await file.db.scalars(select(Notification))).one()
    assert notice.recipient_user_id == file.admin.id and notice.channels == ["in_app"]
    assert all(label in notice.body for label in ("tax", "UCC", "Litigation", "Bankruptcy"))
    await webhook(file, "event-a")
    await tick(file, 120)
    assert len(file.requests) == 2  # One business snapshot and its connections
    await verify.refresh(file.db, file.profile.id, file.run.id)
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1
    assert all(orders.claimed(file.run, key) for key in RISK)
    assert {method for method, _ in file.requests} == {"GET"}


async def test_sixty_second_fallback_independent_of_webhook_and_browser(file):
    file.data["status"] = "pending"
    assert (await tick(file, 59)).sync.state == "pending"
    assert not file.requests
    first = await tick(file, 1)
    assert first.sync.next_sync_at == file.now + sync.POLL and first.sync.last_synced_at == file.now
    assert len(file.requests) == 1
    file.data["status"] = "in_review"
    assert (await tick(file, 60)).sync.state == "complete"
    assert len(file.requests) == 3
    notice = (await file.db.scalars(select(Notification))).one()
    assert "Business verification" in notice.body
    await tick(file, 3600)
    assert len(file.requests) == 3


@pytest.mark.parametrize("failure", ["timeout", "wrong_company", "stale"])
async def test_bad_snapshot_retains_evidence_and_retries_without_reordering(file, failure):
    await pending_risk(file)
    file.run.last_synced_at = file.now
    before = file.run.research
    await file.db.commit()
    if failure == "timeout":
        file.code = 504
    elif failure == "wrong_company":
        file.data["external_id"] = f"qc-verify-{uuid4()}"
    else:
        file.data["updated_at"] = "2025-01-01T00:00:00Z"
    last = file.now
    report = await tick(file, 60)
    assert report.sync.state == "retrying" and report.sync.last_synced_at == last
    assert report.sync.next_sync_at == file.now + sync.POLL and file.run.research == before
    assert (await tick(file, 60)).sync.next_sync_at == file.now + 2 * sync.POLL
    assert await file.db.scalar(select(Notification)) is None
    assert {method for method, _ in file.requests} == {"GET"}


async def test_completed_without_records_is_unknown_until_evidence_arrives(file):
    await pending_risk(file)
    for _ in range(sync.MAX_INCOMPLETE_READS):
        report = await tick(file, 60)
    assert report.sync.state == "attention" and report.sync.next_sync_at is None
    assert report.ucc.filing_count is None and await file.db.scalar(select(Notification)) is None
    file.data.update(liens=[], bankruptcies=[], litigations=[])
    await webhook(file, "results-late")
    report = await tick(file)
    assert report.sync.state == "complete" and report.ucc.filing_count == 0
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1


@pytest.mark.parametrize("block", ["disabled", "development", "sandbox", "revoked", "archived"])
async def test_no_background_reads_for_ineligible_files(file, block):
    if block == "disabled":
        file.settings.middesk_verify_enabled = False
    elif block == "development":
        file.settings.app_env = "development"
    elif block == "sandbox":
        file.settings.middesk_sandbox_profile_ids = str(file.profile.id)
    elif block == "archived":
        file.intake.archived_at = file.now
        await file.db.commit()
    else:
        file.settings.middesk_verify_profile_ids = ""
    await tick(file, 60)
    assert not file.requests and await file.db.scalar(select(Notification)) is None


async def test_concurrent_scheduler_skips_claim_and_recovers_after_crash(file):
    file.now += sync.POLL
    async with file.sessions.begin() as db:
        assert await sync._claim(db, file.run.id) is not None
    await tick(file, 89)
    assert not file.requests
    assert (await tick(file, 1)).sync.state == "complete"
    assert len(file.requests) == 2


async def test_webhook_during_provider_read_schedules_another_read_without_duplicate_alert(file, monkeypatch):
    fetch = sync.fetch
    first = True

    async def fetch_and_receive(run):
        nonlocal first
        snapshot = await fetch(run)
        if first:
            first = False
            await webhook(file, "newer-change")
        return snapshot

    monkeypatch.setattr(sync, "fetch", fetch_and_receive)
    assert (await tick(file, 60)).sync.next_sync_at == file.now
    assert (await tick(file, 10)).sync.state == "complete"
    assert len(file.requests) == 4
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1


async def test_manual_refresh_wins_over_slow_automatic_result(file, monkeypatch):
    fetch = sync.fetch

    async def slow_read(run):
        snapshot = await fetch(run)
        file.data["updated_at"] = "2026-02-03T12:31:00Z"
        file.data["review"] = {"tasks": [{"key": "name", "category": "name", "status": "success"}]}
        monkeypatch.setattr(sync, "fetch", fetch)
        await verify.refresh(file.db, file.profile.id, file.run.id)
        return snapshot

    monkeypatch.setattr(sync, "fetch", slow_read)
    report = await tick(file, 60)
    assert report.sync.state == "complete"
    assert next(row.status for row in report.findings if row.category == "name") == "match"
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1


async def test_immediate_receipt_needs_fetched_evidence_and_business_can_finish_later(file):
    verify.apply_result(file.run, file.data)
    orders.reserve(file.run, ["ucc_liens"], file.admin.id)
    order_id = str(uuid4())
    orders.reconcile(file.run, {("ucc_liens",): (order_id, "complete")})
    sync.schedule(file.run, immediate=True)
    await file.db.commit()
    assert file.run.research["ucc"]["status"] == "pending"
    file.data["orders"].append({"id": order_id, "status": "completed", "product": "ucc_liens"})
    file.data.update(status="pending", liens=[])
    current = await tick(file)
    assert current.ucc.filing_count == 0 and current.sync.state == "pending"
    assert current.sync.next_sync_at == file.now + sync.POLL
    file.data.update(status="in_review", review={"tasks": [{"key": "name", "category": "name", "status": "success"}]})
    report = await tick(file, 60)
    assert report.sync.state == "complete"
    assert next(row.status for row in report.findings if row.category == "name") == "match"
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1
    assert orders.claimed(file.run, "ucc_liens")


async def test_completion_alert_is_stable_across_corrected_order_status(file):
    await pending_risk(file)
    file.data.update(liens=[], litigations=[], bankruptcies=[])
    assert (await tick(file, 60)).sync.state == "complete"
    for state in ("rejected", "completed"):
        file.data["orders"][-1]["status"] = state
        await webhook(file, f"correction-{state}")
        await tick(file)
    assert await file.db.scalar(select(func.count()).select_from(Notification)) == 1


def test_scheduler_registers_background_checks(monkeypatch):
    from unittest.mock import Mock

    from app.services import scheduler

    fake = Mock(running=False)
    fake.get_jobs.return_value = []
    monkeypatch.setattr(scheduler, "scheduler", fake)
    scheduler.start_scheduler()
    checks = [call for call in fake.add_job.call_args_list if call.kwargs["id"] == "middesk_verify_sync"]
    assert len(checks) == 1
    assert checks[0].kwargs["seconds"] == 10
    assert checks[0].kwargs["max_instances"] == 1 and checks[0].kwargs["coalesce"]
