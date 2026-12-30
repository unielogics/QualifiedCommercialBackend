"""Integration of the private worker and public aggregate connector in an isolated harness."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.concierge import (
    claude_api,
    claude_identity,
    claude_worker,
    lead_guidance,
    owner_auth,
    worker,
)
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_reports import (  # noqa: F401
    database,
    duty,
    mcp,
    room,
    rpc,
    signer,
    staged_app,
)
from app.tests.test_lead_response import URL


async def test_combined(mcp, monkeypatch):  # noqa: F811
    x = mcp.d
    now = datetime.now(UTC)
    org = str(uuid4())
    for name, value in {
        "owner_briefing_mode": "live",
        "concierge_claude_enabled": True,
        "concierge_automation": False,
        "concierge_bedrock": False,
        "concierge_claude_start_at": now - timedelta(seconds=5),
        "concierge_claude_expires_at": now + timedelta(days=1),
        "concierge_claude_opening_cents": 100,
        "concierge_claude_api_key": SecretStr(""),
        "concierge_claude_wif_enabled": True,
        "concierge_claude_wif_federation_rule_id": "fdrl_test",
        "concierge_claude_wif_organization_id": org,
        "concierge_claude_max_organization_id": org,
        "concierge_claude_max_only_until": now + timedelta(days=1),
        "concierge_claude_wif_service_account_id": "svac_test",
        "concierge_claude_wif_workspace_id": "wrkspc_test",
    }.items():
        monkeypatch.setattr(x.cfg, name, value)
    monkeypatch.setattr(
        claude_worker, "SessionLocal", async_sessionmaker(x.db.bind, expire_on_commit=False)
    )
    exchange = AsyncMock(return_value=SecretStr("simulated-service-token"))
    monkeypatch.setattr(claude_identity, "acquire", exchange)
    suggestion = lead_guidance.render("es", "help")
    rank = AsyncMock(return_value=claude_api.Decision(suggestion, 240, "ok"))
    monkeypatch.setattr(claude_api, "choose", rank)
    result = await x.client.post(HELP + "/preferences", json=choices(x.verified, sms=True))
    assert result.status_code == 200
    await x.db.commit()
    await claude_worker.run()
    await claude_worker.run()
    exchange.assert_awaited_once()
    rank.assert_awaited_once()
    assert rank.await_args.kwargs == {"bearer": exchange.return_value}
    x.db.expire_all()
    queue = await x.client.get(URL)
    assert queue.json()["items"][0]["draft"] == suggestion
    assert await worker.reserve(x.db, datetime.now(UTC)) is None
    briefing = await mcp.api.post(owner_auth.PATH, json=rpc())
    assert briefing.status_code == 200
    report = json.loads(briefing.json()["result"]["content"][0]["text"])
    assert report["first_response"]["new"] == 1
    assert report["first_response"]["responded"] == 0
    assert (
        report["activity"]["assistant_accepted"] == report["activity"]["assistant_delivered"] == 0
    )
    assert report["activity"]["human_attempted"] == report["activity"]["human_connected"] == 0
    assert report["automated_contact"]["sms"] == "blocked"
    assert "simulated-service-token" not in briefing.text + queue.text
    assert suggestion not in str(report)
