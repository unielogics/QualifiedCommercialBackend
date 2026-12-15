"""Production callbacks schedule existing-record reads only. All requests here are local."""

import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import get_db
from app.routers import middesk_verify_webhook as route

URL = "/api/v1/webhooks/middesk/production"
SIGNATURE = "X-Middesk-Signature-256"
SECRET = "synthetic-verify-hook-secret-used-only-for-testing"
SANDBOX = "separate-synthetic-sandbox-hook-secret"
BUSINESS = uuid4()


def event(kind="order.updated", **kwargs):
    obj = {"id": str(BUSINESS)}
    if kind.startswith("order."):
        obj = {"object": "order", "id": str(uuid4()), "business_id": str(BUSINESS)}
    return {
        "object": "event",
        "type": kind,
        "id": str(uuid4()),
        "data": {"object": obj},
        **kwargs,
    }


def signature(body, secret=SECRET):
    return hmac.digest(secret.encode(), body, "sha256").hex()


async def signed_post(client, payload):
    body = payload if isinstance(payload, bytes) else json.dumps(payload, indent=2).encode()
    return await client.post(URL, content=body, headers={SIGNATURE: signature(body).upper()})


@pytest.fixture
async def hook(monkeypatch):
    settings = Settings(
        _env_file=None,
        app_env="production",
        middesk_verify_enabled=True,
        middesk_production_key="mk_live_noncredential_fixture",
        middesk_verify_api_key=None,
        middesk_production_webhook_secret=SECRET,
        middesk_sandbox_webhook_secret=SANDBOX,
    )
    queue = AsyncMock(return_value=True)
    db = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(route, "get_settings", lambda: settings)
    monkeypatch.setattr(route.middesk_verify_sync, "queue_webhook", queue)
    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://qc.test") as client:
        yield SimpleNamespace(client=client, settings=settings, db=db, queue=queue)


@pytest.mark.parametrize(
    "kind", ["business.created", "business.updated", "order.created", "order.updated"]
)
async def test_signed_delivery_only_forwards_business_and_event_ids(hook, kind):
    payload = event(kind)
    payload["data"]["object"].update({"status": "completed", "name": "Synthetic LLC"})
    result = await signed_post(hook.client, payload)
    assert result.status_code == 200 and result.json() == {"received": True}
    assert result.headers["cache-control"] == "no-store"
    hook.queue.assert_awaited_once_with(hook.db, business_id=BUSINESS, event_id=payload["id"])
    hook.db.commit.assert_awaited_once()


async def test_replay_stale_or_unknown_events_do_not_expose_local_state(hook):
    latest = event(created_at="2026-12-14T11:00:00Z")
    old = event(created_at="2026-12-13T09:00:00Z")
    hook.queue.side_effect = [True, False, False]
    deliveries = (latest, latest, old)
    for payload in deliveries:
        result = await signed_post(hook.client, payload)
        assert result.status_code == 200 and result.json() == {"received": True}
    assert hook.queue.await_args_list == [
        call(hook.db, business_id=BUSINESS, event_id=item["id"]) for item in deliveries
    ]


async def test_no_acknowledgement_before_durable_commit(hook):
    hook.db.commit.side_effect = RuntimeError("Synthetic commit failure")
    result = await signed_post(hook.client, event())
    assert result.status_code == 500
    assert "Synthetic commit failure" not in result.text


@pytest.mark.parametrize(
    "field,value",
    [
        ("app_env", "development"),
        ("middesk_verify_enabled", False),
        ("middesk_production_key", SecretStr("mk_test_noncredential_fixture")),
        ("middesk_verify_api_key", SecretStr("")),
        ("middesk_production_webhook_secret", SecretStr("")),
        ("middesk_production_webhook_secret", SecretStr("   ")),
        ("middesk_production_webhook_secret", SecretStr("mk_live_noncredential_fixture")),
        ("middesk_production_webhook_secret", SecretStr(SANDBOX)),
    ],
)
async def test_configuration_fails_closed(hook, field, value):
    setattr(hook.settings, field, value)
    result = await signed_post(hook.client, event())
    assert result.status_code == 503
    hook.queue.assert_not_awaited()


def test_explicitly_blank_hook_secret_disables_dotenv_fallback(monkeypatch, tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"MIDDESK_PRODUCTION_WEBHOOK_SECRET={SECRET}\n", encoding="utf-8")
    monkeypatch.setenv("MIDDESK_PRODUCTION_WEBHOOK_SECRET", "")
    assert not Settings(_env_file=dotenv).middesk_production_webhook_secret.get_secret_value()


async def test_signature_is_over_exact_bytes_and_checked_before_parsing(hook):
    body = json.dumps(event()).encode()
    valid = signature(body)
    for headers, raw in (
        ([], b"invalid json"),
        ([(SIGNATURE, "x" * 64)], body),
        ([(SIGNATURE, valid)] * 2, body),
        ([(SIGNATURE, signature(body, SANDBOX))], body),
        ([(SIGNATURE, valid)], body + b" "),
    ):
        result = await hook.client.post(URL, content=raw, headers=headers)
        assert result.status_code == 403
    hook.queue.assert_not_awaited()


async def test_stream_limit_enforced_without_content_length(hook, monkeypatch):
    monkeypatch.setattr(route, "MAX_WEBHOOK_BODY", 32)

    async def chunks():
        yield b"a" * 32
        yield b"b"

    result = await hook.client.post(URL, content=chunks(), headers={SIGNATURE: "0" * 64})
    assert result.status_code == 413
    hook.queue.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        b"[",
        b"\xff",
        [],
        event(object="wrong"),
        event(id=""),
        event(id="a" * 101),
        event(data=None),
        event(data={"object": {"id": str(BUSINESS)}}),
        event(data={"object": {"object": "business", "business_id": str(BUSINESS)}}),
        event("business.updated", data={"object": {"id": "invalid"}}),
    ],
)
async def test_invalid_signed_events_do_not_trigger_fetch(hook, payload):
    result = await signed_post(hook.client, payload)
    assert result.status_code == 400
    hook.queue.assert_not_awaited()


async def test_unrelated_signed_event_is_acknowledged_without_sync(hook):
    result = await signed_post(hook.client, event("subscription.created"))
    assert result.status_code == 200
    hook.queue.assert_not_awaited()
