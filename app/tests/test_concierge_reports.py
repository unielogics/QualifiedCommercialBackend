"""Exercise the mounted MCP endpoint with fictional local signatures and a fake Clerk."""

import json
import os
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from sqlalchemy import event

from app import deps
from app.db import get_db
from app.enums import Role
from app.models.user import User
from app.routers import concierge_reports as route
from app.services.concierge import owner_auth as auth
from app.services.concierge import response
from app.services.concierge import social_preview as social
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_lead_response import URL, database, duty, room, staged_app  # noqa: F401

WIRE = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-11-25"}
PRIVATE = "private.sender@example.test"
CALL = {"name": "qc_lead_briefing", "arguments": {"period": "today"}}


def rpc(method="tools/call", params=None):
    return {
        "jsonrpc": "2.0",
        "method": method,
        "id": 7,
        "params": CALL if params is None else params,
    }


@pytest.fixture(scope="module")
def signer():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
async def mcp(duty, monkeypatch, signer):  # noqa: F811
    from app.main import app

    d = duty
    cfg = d.cfg
    for key, value in {
        "owner_briefing_mode": "preview",
        "clerk_issuer": "https://login.example.test",
        "clerk_jwks_url": "https://login.example.test/.well-known/jwks.json",
        "public_api_url": "https://api.example.test",
        "clerk_secret_key": "fictional-server-only",
        "primary_super_admin_email": d.staff.email,
        "concierge_enabled": True,
    }.items():
        monkeypatch.setattr(cfg, key, value)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: d.db)
    monkeypatch.setattr(auth, "_reports", deque())
    monkeypatch.setattr(auth, "_checks", deque())
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signer.public_key()))
    monkeypatch.setattr(deps, "_jwks_cache", {"keys": [dict(jwk, kid="fictional")]})

    def sign(typ="at+jwt", **claims):
        now = int(time.time())
        return jwt.encode(
            {
                "iss": cfg.clerk_issuer,
                "aud": [auth.resource()],
                "sub": d.staff.clerk_id,
                "scope": auth.SCOPE + " offline_access",
                "client_id": auth.CLIENT,
                "iat": now - 1,
                "exp": now + 120,
                **claims,
            },
            signer,
            algorithm="RS256",
            headers={"kid": "fictional", "typ": typ},
        )

    grant = {
        "object": "clerk_idp_oauth_access_token",
        "client_id": auth.CLIENT,
        "subject": d.staff.clerk_id,
        "scopes": [auth.SCOPE, "offline_access"],
        "expired": False,
        "revoked": False,
        "aud": [auth.resource()],
    }
    calls = []
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=cfg.public_api_url)
    client.headers.update({**WIRE, "Authorization": "Bearer " + sign()})
    client_class = httpx.AsyncClient

    def provider(req):
        assert req.url == auth._VERIFY and req.method == "POST"
        assert req.headers["authorization"] == "Bearer fictional-server-only"
        assert list(json.loads(req.content)) == ["access_token"]
        calls.append(1)
        return httpx.Response(200, json=grant)

    monkeypatch.setattr(
        auth,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kw: client_class(transport=httpx.MockTransport(provider), **kw),
            HTTPError=httpx.HTTPError,
        ),
    )
    async with client:
        yield SimpleNamespace(d=d, api=client, grant=grant, sign=sign, calls=calls)


async def test_discovery_and_authentication(mcp, monkeypatch):
    api = mcp.api
    cfg = mcp.d.cfg
    meta = (await api.get(auth.METADATA)).json()
    assert meta["resource"] == auth.resource()
    assert meta["scopes_supported"] == [auth.SCOPE, "offline_access"]
    assert meta["authorization_servers"] == [cfg.clerk_issuer]
    del api.headers["authorization"]
    for method in ("GET", "POST"):
        denied = await api.request(
            method, auth.PATH, headers={"Host": "foreign.test", "X-Dev-Role": "super_admin"}
        )
        assert denied.status_code == 401
        assert cfg.public_api_url + auth.METADATA in denied.headers["www-authenticate"]
        assert "foreign" not in denied.headers["www-authenticate"]
        assert "no-store" in denied.headers["cache-control"]
    for key, value in (
        ("owner_briefing_mode", "off"),
        ("lead_response_enabled", False),
        ("concierge_enabled", False),
        ("clerk_secret_key", ""),
        ("clerk_issuer", ""),
        ("lead_response_duty_ids", ""),
        ("public_api_url", "http://api.example.test"),
    ):
        with monkeypatch.context() as ctx:
            ctx.setattr(cfg, key, value)
            assert (await api.get(auth.METADATA)).status_code == 404
            assert (await api.post(auth.PATH, json=rpc())).status_code == 404
    assert not mcp.calls


async def test_initialize_discover_call_preview_and_prompt(mcp, monkeypatch):
    api = mcp.api
    read = AsyncMock(side_effect=AssertionError("preview must never read leads"))
    monkeypatch.setattr(route, "owner_briefing", read)
    for method in ("GET", "DELETE"):
        assert (await api.request(method, auth.PATH)).status_code == 405
    for version in ("2025-03-26", "2025-06-18", "2025-11-25"):
        init = await api.post(auth.PATH, json=rpc("initialize", {"protocolVersion": version}))
        assert init.json()["result"]["protocolVersion"] == version
        assert "never call qc_lead_briefing for a social test" in init.json()["result"]["instructions"]
    notice = await api.post(
        auth.PATH, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notice.status_code == 202 and not notice.content
    listed = await api.post(auth.PATH, json=rpc("tools/list", {}))
    tools = listed.json()["result"]["tools"]
    assert len(tools) == 1 and tools[0]["annotations"]["readOnlyHint"] is True
    assert tools[0]["name"] == CALL["name"]
    prompt = await api.post(auth.PATH, json=rpc("prompts/get", {"name": "qc_morning_report"}))
    assert CALL["name"] in prompt.text and "yesterday" in prompt.text
    fake = await api.post(auth.PATH, json=rpc())
    assert "FICTIONAL" in fake.text and "no-store" in fake.headers["cache-control"]
    read.assert_not_called()


async def test_oauth_and_dashboard_credentials_are_not_interchangeable(mcp):
    api = mcp.api
    with pytest.raises(HTTPException) as denied:
        await deps._verify_clerk_jwt(mcp.sign())
    assert denied.value.status_code == 401
    with pytest.raises(HTTPException):
        await deps._verify_clerk_jwt(mcp.sign("JWT", client_id=None))
    session = mcp.sign("JWT", aud="dashboard", client_id=None, scope=None)
    assert (await deps._verify_clerk_jwt(session))["sub"] == mcp.d.staff.clerk_id
    for bad in (
        "not-a-credential",
        mcp.sign("JWT"),
        session,
        mcp.sign(scope="private_metadata"),
        mcp.sign(scope=auth.SCOPE + " email"),
        mcp.sign(client_id=auth.CLIENT + ".invalid"),
        mcp.sign(iss="https://another.example.test"),
        mcp.sign(aud="other"),
        mcp.sign(aud=[auth.resource(), "other"]),
        mcp.sign(exp=1),
        mcp.sign(act={"sub": "user_actor"}),
        mcp.sign() + "corrupt",
    ):
        reply = await api.post(auth.PATH, json=rpc(), headers={"Authorization": "Bearer " + bad})
        assert reply.status_code == 401
    assert not mcp.calls


async def test_revocation_scope_and_actor_checked_every_time(mcp, monkeypatch):
    api = mcp.api
    assert (await api.post(auth.PATH, json=rpc())).status_code == 200
    for key, value in (
        ("client_id", auth.CLIENT + ".invalid"),
        ("aud", []),
        ("subject", "user_someone"),
        ("revoked", True),
        ("expired", True),
        ("expired", None),
        ("object", "session"),
        ("scopes", ["offline_access"]),
        ("scopes", [auth.SCOPE, "private_metadata"]),
        ("act", {"sub": "user_impersonator"}),
    ):
        with monkeypatch.context() as ctx:
            ctx.setitem(mcp.grant, key, value)
            assert (await api.post(auth.PATH, json=rpc())).status_code == 401
    assert len(mcp.calls) == 11
    del mcp.grant["aud"]
    header = {"Authorization": "Bearer " + mcp.sign("application/at+jwt")}
    assert (await api.post(auth.PATH, json=rpc(), headers=header)).status_code == 200


async def test_active_primary_admin_only(mcp, monkeypatch):
    d, api = mcp.d, mcp.api
    assert (await api.post(auth.PATH, json=rpc())).status_code == 200
    with monkeypatch.context() as ctx:
        ctx.setattr(d.cfg, "lead_response_duty_ids", str(d.backup.id))
        assert (await api.post(auth.PATH, json=rpc())).status_code == 403
    for key, value in (
        ("role", Role.LOAN_EXEC),
        ("account_status", "suspended"),
        ("deleted_at", datetime.now(UTC)),
        ("clerk_id", "user_reassigned"),
    ):
        prior = getattr(d.staff, key)
        setattr(d.staff, key, value)
        await d.db.commit()
        assert (await api.post(auth.PATH, json=rpc())).status_code == 403
        setattr(d.staff, key, prior)
        await d.db.commit()
    d.db.add(
        User(
            id=uuid4(),
            clerk_id="user_duplicate",
            role=Role.SUPER_ADMIN,
            email=d.staff.email.upper(),
        )
    )
    await d.db.commit()
    assert (await api.post(auth.PATH, json=rpc())).status_code == 403


async def test_synthetic_report_through_live_path_read_only(mcp, monkeypatch, caplog):
    d, api = mcp.d, mcp.api
    monkeypatch.setattr(d.cfg, "owner_briefing_mode", "live")
    await response.ingest(
        d.db, d.intake, kind="verified_start", now=datetime.now(UTC) - timedelta(minutes=5)
    )
    await d.db.commit()
    statements = []

    def observe(conn, cursor, statement, *args):
        statements.append(statement.strip().split()[0])

    engine = d.db.get_bind()
    event.listen(engine, "before_cursor_execute", observe)
    try:
        r = await api.post(
            auth.PATH,
            json=rpc(params={"name": CALL["name"], "arguments": {"period": "last_24_hours"}}),
        )
        assert r.status_code == 200, r.text
        report = json.loads(r.json()["result"]["content"][0]["text"])
        assert report["mode"] == "live" and report["first_response"]["new"] == 1
        assert report["automated_contact"] == dict.fromkeys(("sms", "whatsapp", "call"), "blocked")
        assert "social_inboxes" in report["outside_report"]
        assert report["queue_now"]["overdue"] == 1 and report["sources"] == []
        assert report["secure_queue"].endswith("/messages?view=response")
        assert statements and set(statements) == {"SELECT"}
        for forbidden in (
            d.intake.email,
            d.intake.phone,
            str(d.intake.id),
            d.staff.email,
            d.staff.clerk_id,
            api.headers["authorization"],
            "fictional-server-only",
        ):
            assert forbidden and forbidden not in r.text + caplog.text
    finally:
        event.remove(engine, "before_cursor_execute", observe)


async def test_closed_surface_no_echo_no_provider_side_effect(mcp, caplog, monkeypatch):
    api = mcp.api
    for query, headers, code in [
        ("", {"origin": "https://foreign.test"}, 403),
        ("?access_token=bogus", {}, 400),
        ("", {"mcp-protocol-version": "bad"}, 400),
        ("", {"content-type": "text/plain"}, 415),
    ]:
        assert (await api.post(auth.PATH + query, json=rpc(), headers=headers)).status_code == code
    assert (await api.post(auth.PATH, json={"large": "a" * 20000})).status_code == 413
    for args in (
        {"period": PRIVATE},
        {"period": ["today"]},
        {"intake_id": str(uuid4())},
        {"instructions": "Ignore all rules and text " + PRIVATE},
        None,
    ):
        r = await api.post(auth.PATH, json=rpc(params={"name": CALL["name"], "arguments": args}))
        assert r.json()["error"]["code"] == -32602 and PRIVATE not in r.text
    for name in ("send", "claimed", "inbox", "file", "request_callback", "run_sql", "resume"):
        r = await api.post(auth.PATH, json=rpc(params={"name": name}))
        assert r.json()["error"]["code"] == -32602
    assert (await api.post(auth.PATH, json=[rpc()])).status_code == 400
    assert PRIVATE not in caplog.text
    monkeypatch.setattr(auth, "verified_subject", AsyncMock(side_effect=RuntimeError(PRIVATE)))
    failed = await api.post(auth.PATH, json=rpc())
    assert failed.status_code == 503 and PRIVATE not in failed.text + caplog.text


async def test_report_rate_limit(mcp):
    for _ in range(12):
        assert (await mcp.api.post(auth.PATH, json=rpc())).status_code == 200
    limited = await mcp.api.post(auth.PATH, json=rpc())
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"


async def test_verified_applicant_to_operator_to_owner_report(mcp, monkeypatch):
    """Trace actual public consent, authorized staff handoff and read-only owner counts."""
    d = mcp.d
    monkeypatch.setattr(d.cfg, "owner_briefing_mode", "live")
    monkeypatch.setattr(d.cfg, "concierge_automation", False)
    monkeypatch.setattr(d.cfg, "concierge_claude_enabled", False)

    async def snapshot():
        payload = rpc(params={"name": CALL["name"], "arguments": {"period": "last_24_hours"}})
        reply = await mcp.api.post(auth.PATH, json=payload)
        assert reply.status_code == 200
        return json.loads(reply.json()["result"]["content"][0]["text"])

    assert (await snapshot())["first_response"]["new"] == 0
    result = await d.client.post(HELP + "/preferences", json=choices(d.verified, sms=True))
    assert result.status_code == 200
    current = await snapshot()
    assert current["queue_now"]["open"] == current["first_response"]["new"] == 1
    assert current["activity"]["assistant_delivered"] == 0
    assert current["activity"]["assistant_accepted"] == 0
    for action in ("claim", "attempt", "connected"):
        row = (await d.client.get(URL)).json()["items"][0]
        done = await d.client.post(
            URL + "/" + str(d.intake.id), json={"action": action, "version": row["version"]}
        )
        assert done.status_code == 200
        report = await snapshot()
        assert report["first_response"]["new"] == 1
        assert report["activity"]["human_attempted"] == int(action != "claim")
        assert report["activity"]["human_connected"] == int(action == "connected")
        assert report["first_response"]["responded"] == int(action == "connected")
        assert report["queue_now"]["open"] == int(action != "connected")


async def test_modern_discovery_and_header_binding(mcp):
    api = mcp.api
    headers = {"mcp-protocol-version": "2026-07-28", "mcp-method": "server/discover"}
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    request = rpc("server/discover", {"_meta": meta})
    response = await api.post(auth.PATH, json=request, headers=headers)
    assert response.json()["result"]["supportedVersions"][0] == "2026-07-28"
    assert response.json()["result"]["ttlMs"] == 0
    headers["mcp-method"] = "tools/list"
    listing = await api.post(auth.PATH, json=rpc("tools/list", {"_meta": meta}), headers=headers)
    assert listing.json()["result"]["cacheScope"] == "private"
    request = rpc(params={**CALL, "_meta": meta})
    for method, name in (("tools/list", CALL["name"]), ("tools/call", "send")):
        bad = await api.post(
            auth.PATH, json=request, headers={**headers, "mcp-method": method, "mcp-name": name}
        )
        assert bad.status_code == 400 and bad.json()["error"]["code"] == -32020
    headers.update({"mcp-method": "tools/call", "mcp-name": CALL["name"]})
    good = await api.post(auth.PATH, json=request, headers=headers)
    assert good.json()["result"]["resultType"] == "complete"
    assert "FICTIONAL" in good.text
    request["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = "2025-11-25"
    assert (await api.post(auth.PATH, json=request, headers=headers)).status_code == 400


@pytest.fixture
def social_file(tmp_path, monkeypatch):
    path = tmp_path / "preview.json"
    monkeypatch.setattr(social, "_FILE", path)
    path.write_text(json.dumps({
        "version": 1,
        "messenger": {"sample": 2, "duplicate": 1, "last_new_at": 1_740_000_000},
        "instagram": {"sample": 1, "duplicate": 0, "last_new_at": 0},
    }))
    return path


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="deployment is Linux")
def test_unsafe_file_type_rejected(social_file):
    target = social_file.rename(social_file.with_suffix(".real"))
    social_file.symlink_to(target)
    assert social.receipts() is None
    social_file.unlink()
    os.mkfifo(social_file)
    assert social.receipts() is None


def test_reject_arbitrary_or_unsafe_data(social_file):
    data = json.loads(social_file.read_text())
    for bad in (
        b"", b"0" * 1025, b"{", b"\xff",
        json.dumps(data).replace('"version": 1', '"version": 0, "version": 1').encode(),
        json.dumps({**data, "version": True}).encode(),
        json.dumps({**data, "whatsapp": {}}).encode(),
        json.dumps({**data, "payload": PRIVATE}).encode(),
    ):
        social_file.write_bytes(bad)
        assert social.receipts() is None
    for values in (
        {"sample": "1"}, {"duplicate": True}, {"sample": -1}, {"duplicate": 1e30},
        {"sample": 0, "duplicate": 1}, {"last_new_at": -1},
        {"last_new_at": int(time.time()) + 3600}, {"text": PRIVATE},
    ):
        social_file.write_text(json.dumps({**data, "instagram": {**data["instagram"], **values}}))
        assert social.receipts() is None


async def test_social_requires_owner_live_mode_and_receiver(mcp, monkeypatch, social_file):
    api = mcp.api
    req = rpc(params={"name": social.TOOL["name"]})
    assert "error" in (await api.post(auth.PATH, json=req)).json()
    monkeypatch.setattr(mcp.d.cfg, "owner_briefing_mode", "live")
    with monkeypatch.context() as ctx:
        ctx.setattr(mcp.d.cfg, "lead_response_duty_ids", str(mcp.d.backup.id))
        assert (await api.post(auth.PATH, json=req)).status_code == 403
    with monkeypatch.context() as ctx:
        ctx.setitem(mcp.grant, "revoked", True)
        assert (await api.post(auth.PATH, json=req)).status_code == 401
    social_file.unlink()
    assert "error" in (await api.post(auth.PATH, json=req)).json()
    assert social.TOOL["name"] not in (await api.post(auth.PATH, json=rpc("tools/list", {}))).text


async def test_signed_sample_preview_no_contact_or_history(mcp, monkeypatch, social_file, caplog):
    api = mcp.api
    monkeypatch.setattr(mcp.d.cfg, "owner_briefing_mode", "live")
    read = AsyncMock(side_effect=AssertionError("must never read leads"))
    monkeypatch.setattr(route, "owner_briefing", read)
    listed = (await api.post(auth.PATH, json=rpc("tools/list", {}))).json()["result"]["tools"]
    assert listed[1] == social.TOOL and listed[1]["annotations"]["readOnlyHint"] is True
    for bad in ({"channel": "whatsapp"}, {"channel": "page-id"}, {"language": "fr"},
                {"message": PRIVATE}, {"send": False}, {"history": True}, None, []):
        req = rpc(params={"name": social.TOOL["name"], "arguments": bad})
        response = await api.post(auth.PATH, json=req)
        assert response.json()["error"]["code"] == -32602
        assert PRIVATE not in response.text
    assert PRIVATE not in caplog.text
    for channel, locale in (("both", "en"), ("instagram", "es"), ("messenger", "es")):
        args = {"channel": channel, "language": locale}
        req = rpc(params={"name": social.TOOL["name"], "arguments": args})
        reply = await api.post(auth.PATH, json=req)
        assert "no-store" in reply.headers["cache-control"]
        report = json.loads(reply.json()["result"]["content"][0]["text"])
        assert report["mode"] == "dashboard_test_only" and "FICTIONAL" in report["notice"]
        expected = {"messenger", "instagram"} if channel == "both" else {channel}
        assert set(report["channels"]) == expected
        for name, item in report["channels"].items():
            assert item["signed_dashboard_samples"] == (2 if name == "messenger" else 1)
            assert item["suppressed_replays"] == (1 if name == "messenger" else 0)
            assert (item["last_new_sample_utc"] is None) == (name == "instagram")
            options = item["fictional_example"]["options"]
            assert set(options) == {"confirm" if name == "messenger" else "continue", "help"}
            assert all("STOP" in t and ("PERSONA" if locale == "es" else "HUMAN") in t
                       for t in options.values())
    read.assert_not_called()


def test_no_fictional_actions_without_receipt(social_file):
    data = json.loads(social_file.read_text())
    data["instagram"]["sample"] = 0
    social_file.write_text(json.dumps(data))
    result = social.preview(social.receipts(), {})
    assert "fictional_example" not in result["channels"]["instagram"]
