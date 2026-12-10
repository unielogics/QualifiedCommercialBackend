"""Exercise the sandbox provider boundary, signed receiver, and durable run flow."""

import hashlib
import hmac
import json
import os
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.middesk_sandbox import MiddeskSandboxEvent, MiddeskSandboxRun
from app.models.user import User
from app.routers import middesk_sandbox as routes
from app.schemas.middesk_sandbox import MiddeskReviewedSearch, sandbox_review_options
from app.services import middesk_sandbox as research
from app.services import middesk_sandbox_client as provider
from scripts import middesk_sandbox_webhook as installer

KEY = "mk_test_fixture_only"
SECRET = "test-configuration-shared-signing-secret"
DATABASE = "postgresql+asyncpg://qc:qc@127.0.0.1:55484/qc_middesk_sandbox"
WEBHOOK = "/api/v1/webhooks/middesk/sandbox"


@pytest.fixture
def config(monkeypatch):
    value = Settings(
        _env_file=None,
        middesk_sandbox_enabled=True,
        middesk_sandbox_profile_ids=str(installer.FIXTURE_PROFILE_ID),
        middesk_sandbox_api_key=KEY,
        middesk_sandbox_webhook_secret=SECRET,
    )
    monkeypatch.setattr(provider, "get_settings", lambda: value)
    monkeypatch.setattr(routes, "get_settings", lambda: value)
    return value


def app_with_routes():
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.include_router(routes.webhook_router, prefix="/api/v1")
    return app


def signed(body: bytes) -> dict:
    return {
        "Content-Type": "application/json",
        "X-Middesk-Signature-256": hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
    }


def reviewed_search(fixture="corporation", include_ein=True, **updates):
    search = getattr(sandbox_review_options().defaults, fixture).model_dump()
    if not include_ein:
        search["ein"] = None
    return {**search, **updates}


async def test_ordinary_profiles_cannot_show_start_or_refresh_sandbox(config):
    app = app_with_routes()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(role=Role.SUPER_ADMIN)
    app.dependency_overrides[get_db] = lambda: None
    path = f"/api/v1/application-profiles/{uuid4()}/middesk"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(path)).json() == {
            "visible": False,
            "enabled": False,
            "disabled_reason": None,
            "block_reason": "pilot_file_required",
            "review_options": None,
            "runs": [],
        }
        assert (
            await client.post(
                path + "/runs", json={
                    "fixture": "corporation", "request_id": str(uuid4()),
                    "reviewed_search": reviewed_search(),
                }
            )
        ).status_code == 404
        assert (await client.post(path + f"/runs/{uuid4()}/refresh")).status_code == 404
        config.middesk_sandbox_profile_ids += ",bad-profile-id"
        assert provider.allowed_profile_ids() == frozenset()
        assert provider.configuration_error() is not None
        assert (
            await client.get(f"/api/v1/application-profiles/{installer.FIXTURE_PROFILE_ID}/middesk")
        ).json()["visible"] is False


async def test_signed_raw_body_and_ignored_event(config):
    app = app_with_routes()
    app.dependency_overrides[get_db] = lambda: None
    raw = b'{ "object":"event", "id":"probe", "type":"qc.sandbox_probe" }'
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(WEBHOOK, content=raw)).status_code == 403
        assert (
            await client.post(WEBHOOK, content=raw + b"\n", headers=signed(raw))
        ).status_code == 403
        malformed = b'{"type":[]}'
        assert (
            await client.post(WEBHOOK, content=malformed, headers=signed(malformed))
        ).status_code == 400
        reply = await client.post(WEBHOOK, content=raw, headers=signed(raw))
        assert reply.status_code == 200
        assert reply.json() == {"received": True, "ignored": True}
        config.middesk_sandbox_enabled = False
        assert (await client.post(WEBHOOK, content=raw, headers=signed(raw))).status_code == 503


async def test_only_sandbox_key_and_fixture_values_reach_provider(config):
    payloads = []

    def respond(request):
        assert str(request.url) == "https://api-sandbox.middesk.com/v1/businesses"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        payloads.append(json.loads(request.content))
        return httpx.Response(201, json={"object": "business", "id": "fixture-id"})

    client = provider.MiddeskSandboxClient(transport=httpx.MockTransport(respond))
    external_id = f"qc-sandbox-{uuid4()}"
    await client.create(
        "corporation", False, external_id,
        MiddeskReviewedSearch.model_validate(reviewed_search(include_ein=False)),
    )
    await client.create(
        "ein_mismatch", True, external_id,
        MiddeskReviewedSearch.model_validate(reviewed_search("ein_mismatch")),
    )
    assert payloads[0] == {
        "name": "Corporation",
        "addresses": [
            {
                "address_line1": "223 Grand St.",
                "city": "New York",
                "state": "NY",
                "postal_code": "10013",
            }
        ],
        "external_id": external_id,
        "unique_external_id": external_id,
        "orders": [{"product": "business_verification_verify"}],
    }
    assert payloads[1]["tin"] == {"tin": "110000099"}
    config.middesk_sandbox_api_key = Settings(
        _env_file=None, middesk_sandbox_api_key="mk_live_fixture"
    ).middesk_sandbox_api_key
    with pytest.raises(provider.MiddeskError, match="test API key"):
        provider.MiddeskSandboxClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        (None, None, None),
        ("middesk_sandbox_enabled", False, "sandbox_disabled"),
        ("middesk_sandbox_profile_ids", "", "pilot_file_required"),
        ("middesk_sandbox_api_key", "mk_live_fixture", "test_key_required"),
        ("middesk_sandbox_webhook_secret", "", "webhook_signing_required"),
    ],
)
async def test_read_returns_review_options_only_when_enabled(config, monkeypatch, field, value, code):
    if field:
        if field.endswith(("api_key", "webhook_secret")):
            value = getattr(Settings(_env_file=None, **{field: value}), field)
        setattr(config, field, value)

    class EmptyDb:
        async def scalars(self, _query):
            return SimpleNamespace(all=lambda: [])

    async def load_profile(*_args):
        return SimpleNamespace(id=installer.FIXTURE_PROFILE_ID)

    app = app_with_routes()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(role=Role.SUPER_ADMIN)
    app.dependency_overrides[get_db] = lambda: EmptyDb()
    monkeypatch.setattr(routes.profiles, "load_profile", load_profile)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/application-profiles/{installer.FIXTURE_PROFILE_ID}/middesk")
    assert response.status_code == 200
    data = response.json()
    assert data["block_reason"] == code
    assert data["enabled"] is (code is None)
    assert (data["review_options"] is not None) is (code is None)
    if code is None:
        assert data["review_options"] == sandbox_review_options().model_dump()
    if code == "pilot_file_required":
        assert data["visible"] is False


@pytest.mark.parametrize(
    "change",
    [
        "missing", "null", "name", "address", "address_extra", "ein", "ein_off", "ein_missing",
        "extra", "number",
    ],
)
async def test_unreviewed_or_non_catalogue_payload_never_reaches_provider(config, monkeypatch, change):
    def unexpected_provider():
        pytest.fail("Invalid input reached the provider boundary")

    async def unexpected_profile(*_args):
        pytest.fail("Invalid input reached the profile lookup")

    monkeypatch.setattr(research, "MiddeskSandboxClient", unexpected_provider)
    monkeypatch.setattr(routes.profiles, "load_profile", unexpected_profile)
    app = app_with_routes()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(role=Role.SUPER_ADMIN)
    app.dependency_overrides[get_db] = lambda: None
    payload = {
        "fixture": "corporation", "include_ein": True, "request_id": str(uuid4()),
        "reviewed_search": reviewed_search(),
    }
    if change == "missing":
        del payload["reviewed_search"]
    elif change == "null":
        payload["reviewed_search"] = None
    elif change == "name":
        payload["reviewed_search"]["business_name"] = "Unreviewed client company"
    elif change == "address":
        payload["reviewed_search"]["address"]["city"] = "Miami"
    elif change == "address_extra":
        payload["reviewed_search"]["address"]["address_line2"] = "private input"
    elif change == "ein":
        payload["reviewed_search"]["ein"] = "999999999"
    elif change == "ein_off":
        payload["include_ein"] = False
    elif change == "ein_missing":
        payload["reviewed_search"]["ein"] = None
    elif change == "extra":
        payload["reviewed_search"]["owners"] = []
    elif change == "number":
        payload["reviewed_search"]["ein"] = 111111111
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/application-profiles/{installer.FIXTURE_PROFILE_ID}/middesk/runs", json=payload,
        )
    assert response.status_code == 422, response.text


async def test_provider_payload_exactly_matches_edited_catalogue_search(config):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(201, json={"object": "business", "id": "fixture-id"})

    client = provider.MiddeskSandboxClient(transport=httpx.MockTransport(respond))
    search = MiddeskReviewedSearch.model_validate(reviewed_search(
        business_name="LLC", address={
            "address_line1": "423 Grand St.", "city": "New York", "state": "NY", "postal_code": "10013",
        }, ein="111222333",
    ))
    external_id = f"qc-sandbox-{uuid4()}"
    await client.create("corporation", True, external_id, search)
    assert requests == [{
        "name": "LLC", "addresses": [search.address.model_dump()],
        "external_id": external_id, "unique_external_id": external_id,
        "orders": [{"product": "business_verification_verify"}], "tin": {"tin": "111222333"},
    }]
    forged = search.model_copy(update={"business_name": "Not in catalogue"})
    with pytest.raises(ValidationError):
        await client.create("corporation", True, external_id, forged)
    with pytest.raises(ValueError, match="reviewed EIN"):
        await client.create("corporation", False, external_id, search)
    assert len(requests) == 1


PDF = b"%PDF-1.7\\nsynthetic report fixture\\n%%EOF"


async def test_middesk_pdf_provider_fetches_a_bounded_attachment(config, monkeypatch):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert str(request.url) == "https://api-sandbox.middesk.com/v1/businesses/fixture-id/pdf"
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert request.headers["accept"] == "application/pdf"
        return response

    client = provider.MiddeskSandboxClient(transport=httpx.MockTransport(respond))
    response = httpx.Response(200, content=PDF, headers={"Content-Type": "application/pdf"})
    assert await client.retrieve_pdf("fixture-id") == PDF

    response = httpx.Response(204)
    with pytest.raises(provider.MiddeskReportUnavailable):
        await client.retrieve_pdf("fixture-id")

    response = httpx.Response(302, headers={"Location": "https://example.test/report.pdf"})
    with pytest.raises(provider.MiddeskError, match="could not provide"):
        await client.retrieve_pdf("fixture-id")
    assert len(calls) == 3

    response = httpx.Response(200, content=PDF, headers={"Content-Type": "text/html"})
    with pytest.raises(provider.MiddeskError, match="invalid PDF"):
        await client.retrieve_pdf("fixture-id")

    response = httpx.Response(200, content=b"not a PDF", headers={"Content-Type": "application/pdf"})
    with pytest.raises(provider.MiddeskError, match="invalid PDF"):
        await client.retrieve_pdf("fixture-id")

    monkeypatch.setattr(provider, "MAX_PDF_BYTES", len(PDF))
    response = httpx.Response(
        200, content=PDF, headers={"Content-Type": "application/pdf", "Content-Length": "999"}
    )
    with pytest.raises(provider.MiddeskError, match="size limit"):
        await client.retrieve_pdf("fixture-id")

    response = httpx.Response(
        200, content=PDF + b"extra", headers={"Content-Type": "application/pdf", "Content-Length": "1"}
    )
    with pytest.raises(provider.MiddeskError, match="size limit"):
        await client.retrieve_pdf("fixture-id")


async def test_middesk_report_route_requires_staff_and_scoped_profile(config, monkeypatch):
    app = app_with_routes()
    allowed_profile = installer.FIXTURE_PROFILE_ID
    run_id = uuid4()
    user = SimpleNamespace(role=Role.SUPER_ADMIN)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: None
    scope_checks = []

    async def load_profile(db, profile_id, actor):
        assert profile_id == allowed_profile
        assert actor is user
        scope_checks.append("profile")

    async def read_report(db, profile_id, selected_run):
        assert profile_id == allowed_profile and selected_run == run_id
        scope_checks.append("report")
        return PDF

    monkeypatch.setattr(routes.profiles, "load_profile", load_profile)
    monkeypatch.setattr(research, "read_report", read_report)
    report_path = f"/api/v1/application-profiles/{allowed_profile}/middesk/runs/{run_id}/report.pdf"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        denied = await client.get(
            f"/api/v1/application-profiles/{uuid4()}/middesk/runs/{run_id}/report.pdf"
        )
        assert denied.status_code == 404
        user.role = None
        assert (await client.get(report_path)).status_code == 403
        assert not scope_checks
        user.role = Role.SUPER_ADMIN
        pdf = await client.get(report_path)
        assert pdf.status_code == 200 and pdf.content == PDF
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.headers["content-disposition"] == (
            f'attachment; filename="middesk-sandbox-{run_id}.pdf"'
        )
        assert pdf.headers["cache-control"] == "private, no-store"
        assert pdf.headers["x-content-type-options"] == "nosniff"
        assert scope_checks == ["profile", "report"]


def test_stale_status_cannot_undo_completed_report():
    stamp = research.now()
    record = MiddeskSandboxRun(
        status="completed",
        external_id="fixture",
        provider_business_id="id",
        provider_updated_at=stamp,
        refreshed_at=stamp,
        include_ein=False,
        findings=[],
    )
    research.apply_snapshot(
        record,
        {"id": "id", "status": "open", "external_id": "fixture", "updated_at": stamp.isoformat()},
    )
    assert record.status == "completed"


def test_registration_probes_and_reuses_existing_sandbox_hook(monkeypatch):
    import dotenv

    callback = "https://fixture.example.test" + WEBHOOK
    calls = []
    created = []
    monkeypatch.setattr(dotenv, "dotenv_values", lambda _: {})
    monkeypatch.setenv("MIDDESK_SANDBOX_API_KEY", KEY)
    monkeypatch.setenv("MIDDESK_SANDBOX_WEBHOOK_SECRET", SECRET)

    def respond(request):
        calls.append((request.method, request.url.host))
        if request.url.host == "fixture.example.test":
            assert "authorization" not in request.headers
            signature = request.headers.get("x-middesk-signature-256")
            if not signature:
                return httpx.Response(403)
            assert signature == signed(request.content)["X-Middesk-Signature-256"]
            return httpx.Response(200, json={"received": True, "ignored": True})
        assert request.url.host == "api-sandbox.middesk.com"
        assert request.url.path == "/v1/webhooks"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        if request.method == "GET":
            return httpx.Response(200, json={"data": created})
        data = json.loads(request.content)
        assert data["secret"] == SECRET
        assert data["include"] == "identifiers"
        assert data["enabled_events"] == list(installer.EVENTS)
        created.append({"id": "hook", "url": data["url"], "enabled_events": data["enabled_events"]})
        return httpx.Response(201, json={"id": "hook"})

    client_type = httpx.Client
    monkeypatch.setattr(
        installer.httpx,
        "Client",
        lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw),
    )
    installer.register(callback)
    installer.register(callback)
    assert sum(call == ("POST", "api-sandbox.middesk.com") for call in calls) == 1
    assert created[0]["url"] == callback


@pytest.mark.skipif(
    os.environ.get("QC_MIDDESK_LOCAL_PG_TEST") != "1",
    reason="requires the seeded local sandbox database",
)
async def test_manual_run_and_signed_callback_are_idempotent(config, monkeypatch):
    engine = create_async_engine(DATABASE)
    operator_id = uuid5(NAMESPACE_URL, "qc-middesk-sandbox/operator")
    profile_id = uuid5(NAMESPACE_URL, "qc-middesk-sandbox/profile")
    path = f"/api/v1/application-profiles/{profile_id}/middesk"
    calls = []
    status = "pending"
    external_id = None
    business_id = str(uuid4())

    def respond(request):
        nonlocal external_id
        assert request.url.host == "api-sandbox.middesk.com"
        if request.url.path.endswith("/pdf"):
            assert request.url.path == f"/v1/businesses/{business_id}/pdf"
            calls.append("PDF")
            return httpx.Response(200, content=PDF, headers={"Content-Type": "application/pdf"})
        calls.append(request.method)
        if request.method == "POST":
            external_id = json.loads(request.content)["external_id"]
        return httpx.Response(
            201 if request.method == "POST" else 200,
            json={
                "object": "business",
                "id": business_id,
                "external_id": external_id,
                "status": status,
                "updated_at": research.now().isoformat(),
                "review": {
                    "tasks": [
                        {"key": "name", "category": "name", "status": "success"},
                        {"key": "address", "category": "address", "status": "success"},
                        {"key": "sos_active", "category": "sos", "status": "success"},
                    ]
                },
            },
        )

    monkeypatch.setattr(
        research,
        "MiddeskSandboxClient",
        lambda: provider.MiddeskSandboxClient(transport=httpx.MockTransport(respond)),
    )
    try:
        async with engine.connect() as connection, connection.begin() as rollback:
            session = async_sessionmaker(
                bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
            )
            async with session() as db:
                app = app_with_routes()
                operator = await db.get(User, operator_id)
                assert operator is not None, "Run the local sandbox seed first"
                app.dependency_overrides[get_current_user] = lambda: operator
                app.dependency_overrides[get_db] = lambda: db
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    opts = {
                        "fixture": "corporation",
                        "include_ein": False,
                        "request_id": str(uuid4()),
                        "reviewed_search": reviewed_search(include_ein=False),
                    }
                    assert (
                        await client.post(
                            path + "/runs", json={**opts, "legal_name": "Must never be accepted"}
                        )
                    ).status_code == 422
                    first = await client.post(path + "/runs", json=opts)
                    assert first.status_code == 200, first.text
                    run = first.json()
                    assert run["status"] == "pending"
                    assert run["blocks_new_run"] is True
                    assert run["report_available"] is False
                    report_path = path + f"/runs/{run['id']}/report.pdf"
                    assert (await client.get(report_path)).status_code == 404
                    assert (await client.post(path + "/runs", json=opts)).json()["id"] == run["id"]
                    changed_search = reviewed_search(include_ein=False, business_name="LLC")
                    assert (await client.post(
                        path + "/runs", json={**opts, "reviewed_search": changed_search},
                    )).status_code == 409
                    assert (
                        await client.post(path + "/runs", json={**opts, "request_id": str(uuid4())})
                    ).status_code == 409
                    raw = json.dumps(
                        {
                            "id": str(uuid4()),
                            "type": "business.updated",
                            "data": {
                                "object": {
                                    "id": business_id,
                                    "external_id": external_id,
                                }
                            },
                        }
                    ).encode()
                    for _ in range(2):
                        assert (
                            await client.post(WEBHOOK, content=raw, headers=signed(raw))
                        ).status_code == 200
                    inbox = (
                        await db.scalars(
                            select(MiddeskSandboxEvent).where(
                                MiddeskSandboxEvent.provider_business_id == business_id
                            )
                        )
                    ).one()
                    assert inbox.status == "pending"
                    status = "in_review"
                    await research.process_event(db, inbox.id)
                    await research.process_event(db, inbox.id)
                    updated = await client.get(path)
                    completed = updated.json()["runs"][0]
                    assert completed["status"] == "completed"
                    assert completed["blocks_new_run"] is False
                    assert completed["report_available"] is True
                    pdf_response = await client.get(report_path)
                    assert pdf_response.status_code == 200 and pdf_response.content == PDF
                    assert calls == ["POST", "GET", "PDF"]
                    stored = await db.get(MiddeskSandboxRun, UUID(run["id"]))
                    assert stored is not None and len(stored.reviewed_search_digest) == 64
                    # Historical receipts are readable but cannot acquire invented approval.
                    stored.reviewed_search_digest = None
                    await db.commit()
                    assert (await client.get(report_path)).status_code == 200
                    assert (await client.post(path + "/runs", json=opts)).status_code == 409
                    assert (
                        await db.scalar(
                            select(func.count())
                            .select_from(MiddeskSandboxRun)
                            .where(MiddeskSandboxRun.provider_business_id == business_id)
                        )
                    ) == 1
                await db.close()
            await rollback.rollback()
    finally:
        await engine.dispose()
