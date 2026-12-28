"""Synthetic EZ Term recovery and the real direct review endpoint. No external delivery."""

import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.application_profile import ApplicationOwner, ApplicationProfile
from app.models.client import Client
from app.models.ez_term_draft import EzTermDraft as Draft
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.routers import small_business_loans as loans
from app.services import application_profiles, ultraflex_sessions
from app.services import ez_term_drafts as drafts
from app.tests._sqlite_schema import sqlite_session
from app.tests.test_small_business_loan_requests import database, migrate  # noqa: F401

ROOT = drafts.COOKIE_PATH
URL = ROOT + "/ez-draft"
ORIGIN = "https://qualifiedcommercial.com"
EMAIL = "avery@example.com"
CONTACT = {"email": EMAIL, "business_name": "Fictional Market", "full_name": "Avery Díaz", "phone": "2025550104"}
STEPS = {
    "amount": "75000", "state": "FL", "step": 4, "contact": CONTACT,
    "activity": {"description": "Dental", "sic": "", "naics": ""},
    "metrics": {
        "annual_revenue": "600000", "monthly_revenue": "", "credit_score": "",
        "years_in_business": "3", "average_daily_balance": "",
    },
    "payoffs": "1", "netProceeds": "77.5",
}


def browser(app):
    return AsyncClient(
        transport=ASGITransport(app), base_url="https://api.qualifiedcommercial.com",
        headers={"Origin": ORIGIN},
    )


@pytest.fixture
async def case(database, tmp_path, monkeypatch):  # noqa: F811
    async with sqlite_session(database, tmp_path) as db:
        async def session():
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        await db.run_sync(migrate)
        loans._STARTS.clear()
        app = FastAPI()
        app.include_router(loans.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = session
        settings = SimpleNamespace(resource_marketing_url=ORIGIN)
        monkeypatch.setattr(ultraflex_sessions, "get_settings", lambda: settings)
        monkeypatch.setattr(drafts, "get_settings", lambda: settings)
        monkeypatch.setattr(drafts, "_secret", lambda: b"synthetic-draft-secret")
        monkeypatch.setattr(drafts.verification, "_secret", lambda: b"synthetic-code-secret")
        monkeypatch.setattr(drafts.verification, "reserve_rate", AsyncMock())
        monkeypatch.setattr(drafts, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False))
        send = AsyncMock(return_value=SimpleNamespace(ok=True))
        monkeypatch.setattr(drafts.outbox, "deliver_email", send)
        yield app, db, send


async def issue(client, send, email=EMAIL):
    result = await client.post(URL + "/code", json={"email": email, "send_code": True, "locale": "es"})
    assert result.json() == {"sent": True} and result.headers["cache-control"] == "private, no-store"
    message = send.await_args.args[1]
    assert message.to == email and message.artifact_locale == "es"
    link = message.body_text.splitlines()[-1]
    assert link == ORIGIN + "/es/small-business-loans/ez-term-loan#apply"
    assert email not in message.body_text and "Avery" not in message.body_text
    assert send.await_args.kwargs["durable_handoff"]
    return {"email": email, "code": message.secrets[0]}


async def confirm(client, proof):
    response = await client.post(URL + "/confirm", json=proof)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert all(item in cookie for item in ("httponly", "secure", "samesite=strict", "path=" + ROOT))
    assert (await client.post(URL + "/confirm", json=proof)).status_code == 403
    return response.json()


def version(data):
    return {key: data[key] for key in ("scope", "revision")}


async def test_draft_is_scoped_encrypted_resumable_and_consumed_once(case):
    app, db, send = case
    async with browser(app) as a, browser(app) as b:
        response = await a.post(URL + "/code", json={"email": EMAIL, "locale": "en"})
        assert response.status_code == 422 and EMAIL not in response.text
        send.assert_not_awaited()
        proof = await issue(a, send)
        issued = await confirm(b, proof)
        assert issued["answers"] is None and issued["revision"] == 0
        body = {**version(issued), "answers": STEPS}
        assert (await a.post(URL + "/save", json=body)).status_code == 401
        for invalid in (
            {**STEPS, "sms_consent": True},
            {**STEPS, "contact": {**CONTACT, "ssn": "redacted"}},
            {**STEPS, "contact": {**CONTACT, "full_name": "UltraFlex applicant"}},
        ):
            rejected = await b.post(URL + "/save", json={**body, "answers": invalid})
            assert rejected.status_code == 422 and "Avery" not in rejected.text
        other = {**STEPS, "contact": {**CONTACT, "email": "other@example.com"}}
        assert (await b.post(URL + "/save", json={**body, "answers": other})).status_code == 403
        assert (await b.post(URL + "/save", json=body)).json() == {"revision": 1}
        assert (await b.post(URL + "/save", json=body)).status_code == 409
        row = await db.get(Draft, UUID(issued["key"]))
        assert row.encrypted_answers and b"Avery" not in row.encrypted_answers and row.email_key != EMAIL
        assert row.saved_at and row.email_verified_at
        for model in (Intake, ApplicationOwner, Client):
            assert not await db.scalar(select(func.count()).select_from(model))
        scope = {"scope": issued["scope"]}
        assert (await b.post(URL + "/restore", json=scope)).json()["answers"] == STEPS
        resumed = await confirm(a, await issue(a, send))
        assert resumed["answers"] == STEPS and resumed["key"] == issued["key"] and resumed["revision"] == 1
        assert (await b.post(URL + "/restore", json=scope)).status_code == 401
        assert (await a.post(URL + "/restore", json=scope)).status_code == 401
        request = {
            "program_key": "small_business_ez_term", "requested_amount": 75000,
            "industry_description": "Dental", **CONTACT, "locale": "en",
            "idempotency_key": issued["key"], "ez_draft": version(resumed),
            "source_path": "/small-business-loans/ez-term-loan",
        }
        endpoint = ROOT + "/reviews"
        assert (await a.post(endpoint, json=request)).status_code == 422
        request["email_consent"] = True
        assert (await b.post(endpoint, json=request)).status_code == 401
        for changes, status in (
            ({"idempotency_key": str(uuid4())}, 409),
            ({"email": "other@example.com"}, 409),
            ({"ez_draft": {**version(resumed), "revision": 0}}, 409),
            ({"program_key": "small_business_jumbo_term"}, 422),
            ({"program_keys": ["small_business_ez_term"]}, 422),
        ):
            assert (await a.post(endpoint, json={**request, **changes})).status_code == status
        receipt = await a.post(endpoint, json=request)
        assert receipt.status_code == 201, receipt.text
        retry = await a.post(endpoint, json=request)
        assert retry.json() == receipt.json()
        assert (await a.post(URL + "/restore", json={"scope": resumed["scope"]})).status_code == 401
        await db.refresh(row)
        assert row.intake_id == UUID(receipt.json()["reference"]) and row.submitted_at
        assert row.email_key is row.session_hash is row.encrypted_answers is None
        intake = (await db.scalars(select(Intake))).one()
        assert "ez_draft" not in str(intake.intake_state)
        assert intake.intake_state["legal_acceptance"]["sms"] is False
        profile = (await db.scalars(select(ApplicationProfile))).one()
        await application_profiles._seed_primary_owner(db, profile)
        assert not await application_profiles.owner_rows(db, profile)
        fresh = await confirm(b, await issue(b, send))
        assert fresh["answers"] is None and fresh["key"] != resumed["key"]


async def test_origin_limits_lockout_expiry_and_explicit_discard(case):
    app, db, send = case
    async with browser(app) as client:
        for origin in ("null", "https://other.example"):
            blocked = await client.post(URL + "/code", headers={"Origin": origin}, json={})
            assert blocked.status_code == 403
        assert (await client.post(URL + "/code?test=1", json={})).status_code == 403
        assert (await client.post(URL + "/code", json={"email": "x" * 9000})).status_code == 413
        send.assert_not_awaited()
        proof = await issue(client, send)
        again = await client.post(URL + "/code", json={"email": EMAIL, "send_code": True, "locale": "es"})
        assert again.status_code == 429 and send.await_count == 1
        wrong = {**proof, "code": "000001" if proof["code"] != "000001" else "000002"}
        for _ in range(5):
            assert (await client.post(URL + "/confirm", json=wrong)).status_code == 403
        assert (await client.post(URL + "/confirm", json=proof)).status_code == 403
        email = "next@example.com"
        record = await confirm(client, await issue(client, send, email))
        data = {**STEPS, "contact": {**CONTACT, "email": email}}
        assert (await client.post(URL + "/save", json={**version(record), "answers": data})).is_success
        record["revision"] = 1
        assert (await client.post(URL + "/lock", json=version(record))).is_success
        assert (await client.post(URL + "/restore", json={"scope": record["scope"]})).status_code == 401
        record = await confirm(client, await issue(client, send, email))
        assert record["answers"] == data
        assert (await client.post(URL + "/discard", json=version(record))).is_success
        next_record = await confirm(client, await issue(client, send, email))
        assert next_record["answers"] is None
        assert (await client.post(URL + "/save", json={**version(next_record), "answers": data})).is_success
        row = await db.get(Draft, UUID(next_record["key"]))
        row.expires_at = datetime.now(UTC) - timedelta(hours=1)
        await db.commit()
        assert (await client.post(URL + "/restore", json={"scope": next_record["scope"]})).status_code == 401
        await drafts.purge_expired()
        await db.refresh(row)
        assert row.encrypted_answers is row.email_key is row.session_hash is None


def test_additive_migration_matches_orm():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0345_ez_term_drafts.py"
    migration = runpy.run_path(str(path))
    with sa.create_engine("sqlite://").begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration["upgrade"]()
            columns = sa.inspect(connection).get_columns(Draft.__tablename__)
            assert {c["name"] for c in columns} == set(Draft.__table__.columns.keys())
            migration["downgrade"]()
            assert Draft.__tablename__ not in sa.inspect(connection).get_table_names()
