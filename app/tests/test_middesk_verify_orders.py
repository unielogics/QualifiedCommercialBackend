"""Production order routes with synthetic businesses and intercepted Middesk HTTP."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.middesk_sandbox import MiddeskSandboxRun
from app.models.middesk_verify import MiddeskVerifyAccess, MiddeskVerifyRun
from app.routers import middesk_verify as routes
from app.schemas.middesk_verify_research import PRODUCTS
from app.services import middesk_verify as service
from app.services import middesk_verify_client as provider
from app.tests import _sqlite_schema  # noqa: F401


def results(response):
    assert response.status_code == 200, response.text
    return {item["product"]: item for item in response.json()["products"]}


@pytest.fixture
async def pilot(monkeypatch, tmp_path):
    profile, run, business = uuid4(), uuid4(), uuid4()
    user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    settings = Settings(
        _env_file=None, middesk_verify_enabled=True, middesk_verify_profile_ids=str(profile),
        middesk_production_key="mk_live_test_fixture_only",
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    # This fixture omits the staff and alert tables covered by test_middesk_verify_alerts.
    monkeypatch.setattr("app.services.middesk_verify_alerts.notify_completion", AsyncMock())
    data = {
        "object": "business", "id": str(business), "external_id": f"qc-verify-{run}",
        "status": "in_review", "name": "Example Co",
        "orders": [{"id": str(uuid4()), "product": provider.PRODUCT, "status": "completed"}],
    }
    pilot = SimpleNamespace(
        path=f"/application-profiles/{profile}/middesk/production/runs/{run}",
        user=user, data=data, business=str(business), posted=[], history=[], failures={},
        seen=asyncio.Event(), release=asyncio.Event(),
    )
    pilot.release.set()

    async def respond(request):
        assert request.url.host == "api.middesk.com"
        path = f"/v1/businesses/{business}"
        if request.method == "GET":
            if request.url.path == path:
                return httpx.Response(200, json=data)
            if request.url.path == path + "/connections":
                return httpx.Response(200, json={"object": "list", "data": []})
            if request.url.path == path + "/website":
                return httpx.Response(200, json={"object": "website", "business_id": str(business), "url": "https://example.test"})
            assert request.url.path == path + "/orders"
            if pilot.failures.get("history"):
                return httpx.Response(403)
            return httpx.Response(200, json={"object": "list", "data": pilot.history, "has_more": False})
        if request.method == "PATCH":
            assert request.url.path == path
            assert json.loads(request.content) == {"website": {"url": "https://www.example.com"}}
            assert "submitted" not in data
            data["submitted"] = json.loads(request.content)
            return httpx.Response(200, json=data)
        assert request.method == "POST" and request.url.path == path + "/orders"
        payload = json.loads(request.content)
        pilot.posted.append(payload)
        pilot.seen.set()
        await pilot.release.wait()
        failure = pilot.failures.get(payload["product"])
        if failure == "timeout":
            raise httpx.ReadTimeout("provider timeout")
        if failure == "rejected":
            return httpx.Response(403)
        row = {"id": str(uuid4()), "object": "order", "business_id": str(business), **payload, "status": "created"}
        if failure == "wrong":
            return httpx.Response(201, json={**row, "business_id": str(uuid4())})
        data["orders"].append(row)
        pilot.history.append(row)
        return httpx.Response(201, json=row)

    async def load_profile(db, profile_id, operator):
        assert profile_id == profile and operator is user
        return SimpleNamespace(id=profile, intake_id=None, dealer_id=None)

    monkeypatch.setattr(routes.profiles, "load_profile", load_profile)
    monkeypatch.setattr(service, "MiddeskVerifyClient", lambda: provider.MiddeskVerifyClient(transport=httpx.MockTransport(respond)))
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'orders.db').as_posix()}")
    session = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with session() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = database
    try:
        async with engine.begin() as connection:
            await connection.run_sync(MiddeskVerifyAccess.__table__.create)
            await connection.run_sync(MiddeskSandboxRun.__table__.create)
            await connection.run_sync(MiddeskVerifyRun.__table__.create)
        async with session.begin() as db:
            db.add(MiddeskVerifyRun(
                id=run, profile_id=profile, requested_by_user_id=user.id, request_id=uuid4(),
                reviewed_digest="0" * 64, status="complete", findings=[], provider_business_id=business,
            ))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://qc.test") as client:
            pilot.client = client
            yield pilot
    finally:
        await engine.dispose()


async def test_six_selections_five_orders_then_refresh_and_replay(pilot):
    submit = pilot.path + "/orders"
    payload = {"confirmed": True, "products": list(PRODUCTS)}
    assert (await pilot.client.post(submit, json=payload)).status_code == 422
    assert not pilot.posted
    for invalid in ("localhost", "host.local", "https://example.com/path", "https://foo@example.com", "http://example.com", "example.com:99"):
        assert (await pilot.client.post(submit, json={**payload, "website": invalid})).status_code == 422
    payload["website"] = "www.example.com"
    pilot.release.clear()
    task = asyncio.create_task(pilot.client.post(submit, json=payload))
    try:
        await asyncio.wait_for(pilot.seen.wait(), timeout=5)
        replay = results(await pilot.client.post(submit, json=payload))
        assert all(item["status"] == "submitting" for item in replay.values())
        legacy = await pilot.client.post(pilot.path + "/ucc", json={"confirmed": True})
        assert legacy.json()["ucc"]["status"] == "submitting"
    finally:
        pilot.release.set()
    response = await task
    assert response.headers["cache-control"] == "private, no-store"
    assert all(row["status"] == "pending" for row in results(response).values())
    assert response.json()["sync"]["state"] == "pending" and response.json()["sync"]["next_sync_at"]
    assert len(pilot.posted) == 5
    assert {"product": "website", "subproducts": ["web_analysis", "industry_classification"]} in pilot.posted
    for key in ("tax_liens", "ucc_liens", "litigations", "bankruptcies"):
        assert {"product": key} in pilot.posted
    for row in pilot.history:
        row["status"] = "completed"
    pilot.data.update(
        liens=[{"type": "ucc", "state": "NY", "file_number": "UCC1"}, {"type": "federal", "liability_cents": 2500}],
        litigations=[], industry_classification={"categories": [{"name": "Fixture industry"}]},
    )
    report = results(await pilot.client.post(pilot.path + "/refresh"))
    assert report["litigations"]["count"] == 0
    assert report["bankruptcies"]["count"] is None
    assert report["tax_liens"]["count"] == report["ucc_liens"]["count"] == 1
    assert "UCC1" not in str(report["tax_liens"])
    assert "example.test" in str(report["web_analysis"])
    assert "Fixture industry" in str(report["industry_classification"])
    assert all(row["status"] == "complete" and not row["can_request"] for row in report.values())
    assert results(await pilot.client.post(submit, json=payload)) == report
    assert len(pilot.posted) == 5


async def test_reuses_combined_liens_and_previously_hidden_website_order(pilot):
    pilot.data["orders"].append({"id": str(uuid4()), "product": "liens", "status": "completed"})
    pilot.history.append({"id": str(uuid4()), "business_id": pilot.business, "product": "website",
                          "subproducts": ["web_analysis"], "status": "pending"})
    response = await pilot.client.post(pilot.path + "/orders", json={
        "confirmed": True, "products": ["web_analysis", "industry_classification", "tax_liens", "ucc_liens"],
    })
    report = results(response)
    assert pilot.posted == [{"product": "website", "subproducts": ["industry_classification"]}]
    assert report["web_analysis"]["status"] == "pending"
    assert report["tax_liens"]["status"] == report["ucc_liens"]["status"] == "complete"
    assert response.json()["ucc"]["status"] == "complete"


async def test_independent_failures_do_not_retry_or_claim_zero(pilot):
    pilot.failures = {"ucc_liens": "wrong", "litigations": "rejected", "bankruptcies": "timeout", "history": True}
    payload = {"confirmed": True, "products": list(PRODUCTS)}
    for _ in range(2):
        report = results(await pilot.client.post(pilot.path + "/orders", json=payload))
        assert report["litigations"]["status"] == "failed"
        assert report["tax_liens"]["status"] == "pending"
        assert report["bankruptcies"]["status"] == report["ucc_liens"]["status"] == "submission_unconfirmed"
        assert report["industry_classification"]["status"] == report["web_analysis"]["status"] == "unavailable"
        assert all(row["count"] is None for row in report.values())
    assert len(pilot.posted) == 4


async def test_scope_confirmation_and_binding_required(pilot):
    submit = pilot.path + "/orders"
    payload = {"confirmed": True, "products": ["litigations"]}
    for invalid in ({"confirmed": False}, {"confirmed": 1}, {"products": []}, {"products": ["people_litigations"]},
                    {"products": ["tax_liens", "tax_liens"]}, {"business_id": str(uuid4())}):
        assert (await pilot.client.post(submit, json={**payload, **invalid})).status_code == 422
    pilot.user.role = Role.DEALER_PARTNER
    assert (await pilot.client.post(submit, json=payload)).status_code == 403
    pilot.user.role = Role.LOAN_EXEC
    pilot.data["status"] = "pending"
    assert (await pilot.client.post(submit, json=payload)).status_code == 409
    pilot.data["status"] = "rejected"
    assert not results(await pilot.client.post(submit, json=payload))["litigations"]["can_request"]
    pilot.data.update(status="approved", external_id="another-file")
    assert (await pilot.client.post(submit, json=payload)).status_code == 502
    assert not pilot.posted


async def test_wrong_business_lien_never_rendered_in_either_projection(pilot):
    pilot.data["orders"].append({"id": str(uuid4()), "product": "ucc_liens", "status": "completed"})
    pilot.data["liens"] = [{"type": "ucc", "business_id": str(uuid4()), "file_number": "OTHER-FILE"}]
    response = await pilot.client.post(pilot.path + "/refresh")
    assert results(response)["ucc_liens"]["count"] is None
    assert response.json()["ucc"]["filing_count"] is None
    assert "OTHER-FILE" not in response.text


async def test_history_ambiguity_and_current_order_precedence(pilot):
    pilot.history.append({"business_id": pilot.business, "id": str(uuid4())})
    response = await pilot.client.post(pilot.path + "/orders", json={"confirmed": True, "products": ["industry_classification"]})
    assert results(response)["industry_classification"]["status"] == "unavailable"
    assert not pilot.posted
    pilot.history[0].update(product="website", subproducts=["industry_classification"], status="completed")
    pilot.data["orders"].append({**pilot.history[0], "id": str(uuid4()), "status": "pending"})
    response = await pilot.client.post(pilot.path + "/refresh")
    assert results(response)["industry_classification"]["status"] == "pending"


async def test_different_website_is_never_overwritten(pilot):
    pilot.data["submitted"] = {"website": {"url": "https://www.example.org"}}
    await pilot.client.post(pilot.path + "/refresh")
    payload = {"confirmed": True, "products": ["web_analysis"], "website": "www.example.com"}
    assert (await pilot.client.post(pilot.path + "/orders", json=payload)).status_code == 409
    assert not pilot.posted
    del payload["website"]
    response = await pilot.client.post(pilot.path + "/orders", json=payload)
    assert results(response)["web_analysis"]["status"] == "pending"
    assert pilot.posted == [{"product": "website", "subproducts": ["web_analysis"]}]
