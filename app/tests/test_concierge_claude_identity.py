"""Fictional IMDSv2, AWS STS and token exchange. No sockets or real credential files."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import botocore.utils
import httpx
import pytest
from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session
from pydantic import SecretStr

from app.config import Settings
from app.services.concierge import claude_identity as identity
from app.services.concierge.claude_api import Decision

IDS = {
    "federation_rule_id": "fdrl_fictional",
    "organization_id": "00000000-0000-4000-8000-000000000001",
    "service_account_id": "svac_fictional",
    "workspace_id": "wrkspc_fictional",
}
JWT = "fictional.aws.assertion"
TOKEN = "fictional-provider-bearer"
REPLY = {"access_token": TOKEN, "token_type": "Bearer", "expires_in": 600}
IMDS = "http://169.254.169.254/latest/"
ROLE = IMDS + "meta-data/iam/security-credentials/"


@pytest.fixture
def cfg():
    return SimpleNamespace(
        concierge_claude_api_key=SecretStr(""),
        concierge_claude_wif_enabled=True,
        **{"concierge_claude_wif_" + k: v for k, v in IDS.items()},
    )


@pytest.fixture
def wire(monkeypatch):
    x = SimpleNamespace(
        aws=[], oauth=[], imds=200, sts=200, expires=900, reply=httpx.Response(200, json=REPLY)
    )

    def send(_, request):
        x.aws.append(request)
        if request.url == IMDS + "api/token":
            status, body = x.imds, "mock-imds-token"
        elif request.url == ROLE:
            status, body = 200, "synthetic-role"
        elif request.url == ROLE + "synthetic-role":
            status, body = (
                200,
                json.dumps(
                    {
                        "AccessKeyId": "mock-instance",
                        "SecretAccessKey": "mock-secret",
                        "Token": "mock-session",
                        "Expiration": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                    }
                ),
            )
        elif request.url == "https://sts.us-east-1.amazonaws.com/":
            expires = datetime.now(UTC) + timedelta(seconds=x.expires)
            status = x.sts
            body = (
                "<GetWebIdentityTokenResponse><GetWebIdentityTokenResult>"
                f"<WebIdentityToken>{JWT}</WebIdentityToken>"
                f"<Expiration>{expires.isoformat()}</Expiration>"
                "</GetWebIdentityTokenResult></GetWebIdentityTokenResponse>"
                if status == 200
                else f"<ErrorResponse><Error><Message>{JWT}</Message></Error></ErrorResponse>"
            )
        else:
            pytest.fail("Unexpected SDK endpoint")
        return AWSResponse(request.url, status, {}, SimpleNamespace(stream=lambda: [body.encode()]))

    async def handle(request):
        x.oauth.append(request)
        if isinstance(x.reply, BaseException):
            raise x.reply
        return x.reply

    client = httpx.AsyncClient

    def intercept(**opts):
        assert not opts["trust_env"] and not opts["follow_redirects"]
        return client(**opts, transport=httpx.MockTransport(handle))

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setattr(httpx, "AsyncClient", intercept)
    monkeypatch.setattr(identity, "get_environ_proxies", lambda url: {})
    monkeypatch.setattr(botocore.utils, "get_environ_proxies", lambda url: {})
    monkeypatch.delenv("AWS_EC2_METADATA_DISABLED", raising=False)
    return x


async def test_pinned_instance_identity_and_exchange(cfg, wire, monkeypatch, caplog):
    for key in (
        "AWS_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_DATA_PATH",
        "AWS_DEFAULT_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_EC2_METADATA_SERVICE_ENDPOINT",
        "AWS_ENDPOINT_URL",
        "AWS_ENDPOINT_URL_STS",
        "AWS_CA_BUNDLE",
        "HTTPS_PROXY",
    ):
        monkeypatch.setenv(key, "https://override.invalid")
    assert identity.configured(cfg)
    assert not wire.aws and not wire.oauth
    bearer = await identity.acquire(cfg)
    assert bearer == SecretStr(TOKEN)
    put, role, creds, sts = wire.aws
    assert put.method == "PUT"
    assert all(r.headers["x-aws-ec2-metadata-token"] == "mock-imds-token" for r in (role, creds))
    assert b"Credential=mock-instance/" in sts.headers["Authorization"]
    assert b"/us-east-1/sts/aws4_request" in sts.headers["Authorization"]
    assert sts.headers["X-Amz-Security-Token"] == b"mock-session"
    assert parse_qs(sts.body if isinstance(sts.body, str) else sts.body.decode()) == {
        "Action": ["GetWebIdentityToken"],
        "Version": ["2011-06-15"],
        "Audience.member.1": ["https://api.anthropic.com"],
        "SigningAlgorithm": ["RS256"],
        "DurationSeconds": ["900"],
    }
    (req,) = wire.oauth
    assert req.method == "POST" and str(req.url) == "https://api.anthropic.com/v1/oauth/token"
    assert "authorization" not in req.headers and "x-api-key" not in req.headers
    assert json.loads(req.content) == {
        "assertion": JWT,
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        **IDS,
    }
    assert all(v not in caplog.text + repr(bearer) for v in (JWT, TOKEN, "mock-session"))


async def test_default_off_partial_invalid_or_mixed_setup_never_probes(cfg, wire):
    assert Settings.model_fields["concierge_claude_wif_enabled"].default is False
    for field, value in (
        ("enabled", False),
        ("workspace_id", ""),
        ("service_account_id", "user_synthetic"),
        ("federation_rule_id", "fdrl_synthetic\r\n"),
        ("organization_id", "https://example.invalid"),
    ):
        bad = SimpleNamespace(**{**vars(cfg), "concierge_claude_wif_" + field: value})
        assert not identity.configured(bad)
        assert await identity.acquire(bad) == Decision("", 0, "invalid_auth")
    cfg.concierge_claude_api_key = SecretStr("old-key")
    assert not identity.configured(cfg)
    assert await identity.acquire(cfg) == Decision("", 0, "invalid_auth")
    cfg.concierge_claude_wif_enabled = False
    assert not identity.configured(cfg)
    assert not wire.aws and not wire.oauth


@pytest.mark.parametrize("failure", ["imds", "proxy", "debug", "denied", "expired", "busy"])
async def test_no_fallback_or_retry(cfg, wire, failure, monkeypatch, caplog):
    if failure == "imds":
        wire.imds = 403
    elif failure == "proxy":
        monkeypatch.setattr(identity, "get_environ_proxies", lambda url: {"http": "mock-proxy"})
    elif failure == "debug":
        caplog.set_level(logging.DEBUG, logger="botocore.parsers")
    elif failure == "expired":
        wire.expires = -1
    else:
        wire.sts = 403 if failure == "denied" else 503
    assert await identity.acquire(cfg) == Decision(
        "", 0, "invalid_auth" if failure == "denied" else "unavailable"
    )
    assert len(wire.aws) == {"imds": 1, "proxy": 0, "debug": 0}.get(failure, 4)
    assert not wire.oauth and JWT not in caplog.text


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (httpx.Response(401, text=JWT), "invalid_auth"),
        (httpx.Response(429, text=JWT), "limited"),
        (httpx.Response(307, headers={"location": "https://untrusted.invalid"}), "unavailable"),
        (httpx.Response(500, text=TOKEN), "unavailable"),
        (httpx.Response(200, text="x" * 16385), "unavailable"),
        (httpx.Response(200, json={**REPLY, "token_type": "Basic"}), "unavailable"),
        (httpx.Response(200, json={**REPLY, "access_token": JWT}), "unavailable"),
        (httpx.Response(200, json={**REPLY, "expires_in": 0}), "unavailable"),
        (httpx.ReadTimeout(JWT), "unavailable"),
    ],
)
async def test_failed_exchange_zero_cost_redacted(cfg, wire, reply, status, caplog, monkeypatch):
    monkeypatch.setattr(identity, "_assertion", lambda: JWT)
    wire.reply = reply
    result = await identity.acquire(cfg)
    assert result == Decision("", 0, status)
    assert len(wire.oauth) == 1
    assert all(v not in caplog.text + repr(result) for v in (JWT, TOKEN))
    wire.reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await identity.acquire(cfg)
