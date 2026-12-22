"""Only the site proxy authenticated to the API may start mobile Playbooks or verify codes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.dealer_os.services import plaid_client
from app.routers import public_blueprints
from app.services import blueprint_verification as verification

SECRET = "test-proxy-secret-" + "q" * 40
SCRIPT = "https://synthetic.us-east-1.sdk.awswaf.com/test/challenge.js"
PROXY_HEADER = {verification.WAF_ORIGIN_HEADER: SECRET}
API = "/api/v1/public/resources/blueprint"


def start_body(version=3):
    return {
        "idempotency_key": str(uuid4()),
        "contact": {"name": "Example Owner", "email": "owner@example.com", "phone": "2125550123"},
        "privacy_acknowledged": True,
        "terms_accepted": True,
        "answers": {"public_flow_version": version, "business_age_band": "2_to_4"},
    }


@pytest.fixture
def harness(monkeypatch):
    settings = SimpleNamespace(
        blueprint_mobile_enabled=True,
        blueprint_waf_proxy_secret=SecretStr(SECRET),
        blueprint_waf_script_url=SCRIPT,
        blueprint_plaid_redirect_uri="https://qualifiedcommercial.com/funding-playbook",
    )
    monkeypatch.setattr(verification, "get_settings", lambda: settings)
    monkeypatch.setattr(plaid_client, "enabled", lambda: True)
    monkeypatch.setattr(plaid_client, "assets_enabled", lambda: True)
    db = SimpleNamespace(get=AsyncMock(return_value=None), execute=AsyncMock(side_effect=HTTPException(418, "Test database reached")))
    authorize = AsyncMock(side_effect=HTTPException(418, "Test room authorization reached"))
    monkeypatch.setattr(public_blueprints.service, "authorize", authorize)
    app = FastAPI()
    app.include_router(public_blueprints.router, prefix="/api/v1")
    app.dependency_overrides[public_blueprints.get_db] = lambda: db
    with TestClient(app) as client:
        yield SimpleNamespace(settings=settings, db=db, authorize=authorize, client=client)


def test_public_config_exposes_only_the_aws_script_when_enabled(harness):
    response = harness.client.get(API + "/mobile-config")
    assert response.status_code == 200
    assert response.json() == {"enabled": True, "waf_script_url": SCRIPT}
    assert SECRET not in response.text


@pytest.mark.parametrize("script", [
    "",
    "http://synthetic.us-east-1.sdk.awswaf.com/test/challenge.js",
    "https://not-awswaf.com/test/challenge.js",
    "https://sdk.awswaf.com.example.net/test/challenge.js",
    "https://visitor@synthetic.us-east-1.sdk.awswaf.com/test/challenge.js",
    "https://synthetic.us-east-1.sdk.awswaf.com:99999/test/challenge.js",
    "https://synthetic.us-east-1.sdk.awswaf.com/test/captcha.js",
])
def test_unrecognized_challenge_script_keeps_mobile_config_disabled(harness, script):
    harness.settings.blueprint_waf_script_url = script
    assert harness.client.get(API + "/mobile-config").json() == {"enabled": False, "waf_script_url": None}


@pytest.mark.parametrize(("path", "body"), [
    ("start", start_body()),
    ("resume", {"email": "owner@example.com"}),
    ("verification/send", {"blueprint_token": "t" * 97, "channel": "sms", "requested": True}),
    ("verification/confirm", {"blueprint_token": "t" * 97, "channel": "email", "code": "123456"}),
    ("resume/confirm", {"recovery_id": "r" * 40, "code": "123456"}),
])
def test_protected_routes_require_one_authentic_origin_before_database_access(harness, path, body):
    url = f"{API}/{path}"
    fake_waf_headers = {"x-aws-waf-token": "untrusted", "x-qc-playbook-waf-verified": "1"}
    assert harness.client.post(url, json=body).status_code == 403
    assert harness.client.post(url, json=body, headers=fake_waf_headers).status_code == 403
    assert harness.client.post(url, json=body, headers={verification.WAF_ORIGIN_HEADER: "wrong"}).status_code == 403
    duplicate = [(verification.WAF_ORIGIN_HEADER, SECRET), (verification.WAF_ORIGIN_HEADER, SECRET)]
    assert harness.client.post(url, json=body, headers=duplicate).status_code == 403
    harness.db.execute.assert_not_awaited()
    harness.authorize.assert_not_awaited()
    assert harness.client.post(url, json=body, headers=PROXY_HEADER).status_code == 418


def test_legacy_intake_remains_available_before_launch_but_cannot_start_after_launch(harness):
    legacy = harness.client.post(API + "/start", json=start_body(version=2))
    assert legacy.status_code == 409
    assert legacy.json()["detail"]["code"] == "blueprint_refresh_required"
    harness.settings.blueprint_mobile_enabled = False
    assert harness.client.post(API + "/start", json=start_body(), headers=PROXY_HEADER).status_code == 503
    harness.db.execute.assert_not_awaited()
    assert harness.client.post(API + "/start", json=start_body(version=2)).status_code == 409


def test_missing_origin_secret_fails_closed(harness):
    harness.settings.blueprint_waf_proxy_secret = SecretStr("")
    assert harness.client.get(API + "/mobile-config").json() == {"enabled": False, "waf_script_url": None}
    body = {"blueprint_token": "t" * 97, "channel": "sms", "requested": True}
    assert harness.client.post(API + "/verification/send", json=body, headers=PROXY_HEADER).status_code == 503
    harness.authorize.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_uses_destination_limit_independent_of_the_amplify_ip(monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setattr(verification, "_secret", lambda: b"destination-rate-test")
    at = datetime.now(UTC)
    intake = SimpleNamespace(id=uuid4(), client_id=uuid4(), phone="+12125550123")
    result = SimpleNamespace(scalar_one=lambda: 2)
    db = SimpleNamespace(execute=AsyncMock(return_value=result), add=Mock())
    await verification.reserve_delivery(db, intake, "sms", at)
    event = db.add.call_args.args[0]
    destination_key = verification._digest("destination", "sms", intake.phone)
    assert event.payload["rate_keys"] == {destination_key: True}
    result.scalar_one = lambda: 3
    with pytest.raises(HTTPException) as error:
        await verification.reserve_delivery(db, intake, "sms", at)
    assert error.value.status_code == 429


@pytest.mark.parametrize("band", ["under_1", "1_to_2", "2_to_4", "5_plus"])
def test_authenticated_new_starts_accept_all_educational_tenure_bands(harness, band):
    body = start_body()
    body["answers"]["business_age_band"] = band
    assert harness.client.post(API + "/start", json=body, headers=PROXY_HEADER).status_code == 418


@pytest.mark.parametrize("band", [None, [], {}, "not_supported"])
def test_invalid_tenure_band_is_rejected_before_creation(harness, band):
    body = start_body()
    body["answers"]["business_age_band"] = band
    assert harness.client.post(API + "/start", json=body, headers=PROXY_HEADER).status_code == 422
    harness.db.execute.assert_not_awaited()
