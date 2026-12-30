"""Exercise the customer and operator entry points against synthetic files only."""

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.deps import get_current_user
from app.enums import Role
from app.models.concierge import Conversation, Event
from app.models.user import User
from app.routers import concierge
from app.services.concierge import desk, state
from app.services.concierge.channels import BUSINESS_LINE
from app.services.sms.optout import record_opt_out
from app.tests.test_ultraflex_progress import BUSINESS, START
from app.tests.test_ultraflex_sessions import (
    CONTACT,  # noqa: F401
    PIN,
    URL,
    browser,
    staged_app,  # noqa: F401
    verify,
)

HELP = URL + "/concierge"
STAFF = "/api/v1/communications/concierge"
_SCHEMA = pytest.StashKey[Path]()


@pytest.fixture(scope="session")
def database(request, tmp_path_factory):
    """Share only the empty schema file. Each staged application still copies it."""
    # Building the SQLite schema clones the complete ORM metadata graph. The
    # graph survives engine disposal. Build it once in a short-lived process
    # so it cannot accumulate in the runner alongside active async sessions.
    stash = request.session.stash
    if _SCHEMA not in stash:
        path = tmp_path_factory.mktemp("concierge") / "template.db"
        subprocess.run(
            [
                sys.executable, "-B", "-c",
                "import asyncio, pathlib, sys; "
                "from app.tests._sqlite_schema import _create_schema; "
                "asyncio.run(_create_schema(pathlib.Path(sys.argv[1])))",
                str(path),
            ],
            cwd=Path(__file__).resolve().parents[2],
            check=True,
            timeout=120,
        )
        assert path.stat().st_size > 0
        stash[_SCHEMA] = path
    return stash[_SCHEMA]


@pytest.fixture
async def room(staged_app, monkeypatch):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    operator = User(id=uuid4(), name="Staff", email="staff@example.test", role=Role.LOAN_EXEC)
    operator.clerk_id = "user_eligible_staff"
    monkeypatch.setattr(get_settings(), "lead_response_duty_ids", str(operator.id))
    db.add(operator)
    await db.commit()
    actor = SimpleNamespace(id=operator.id, role=Role.LOAN_EXEC, account_status="active")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    async with browser(app) as client:
        assert (await client.get(HELP)).status_code == 401
        started = await client.post(URL + "/start", json=START)
        assert started.status_code == 200
        saved = await client.patch(
            URL,
            json={
                "revision": started.json()["revision"],
                "business": BUSINESS,
                "business_confirmed": True,
            },
        )
        assert saved.status_code == 200
        assert (await client.get(HELP)).status_code in (403, 409)
        await verify(client, otp, "sms", code_length=4)
        assert (await client.get(HELP)).status_code == 409
        secured = await client.post(URL + "/pin", json={"pin": PIN})
        assert secured.status_code == 200
        yield client, db, actor, secured.json(), otp


def choices(secured, version=0, *, sms=False, whatsapp=False):
    return {
        "version": version,
        "scope": secured["verification"]["scope"],
        "locale": "es",
        "sms": sms,
        "whatsapp": whatsapp,
        "disclosure_version": "uf-assist-v1",
    }


async def test_public_scope_no_default_no_telemetry_and_kill_switch(room, monkeypatch):
    client, db, _, secured, otp = room
    for lang in ("en", "es"):
        response = await client.get(HELP + "?locale=" + lang)
        assert response.status_code == 200, response.text
        assert "no-store" in response.headers["cache-control"]
        data = response.json()
        assert data["scope"] == secured["verification"]["scope"]
        assert not data["sms"] and not data["whatsapp"] and data["version"] == 0
        assert data["next_step"] == "banking"
        steps = [item["step"] for item in data["checklist"]]
        assert steps[0] == "banking" and "statements" not in steps
        assert data["checklist"][0]["instruction"] == data["guidance"]
        assert "verification" not in steps and "email" in steps
        assert ("three original" in data["guidance"]) == (lang == "en")
        for private in [
            CONTACT["email"],
            "2025550104",
            BUSINESS["legal_name"],
            "87000",
            "application_checklist",
        ]:
            assert private not in response.text
    assert (await client.get(HELP, headers={"Origin": "https://example.test"})).status_code == 403
    url = HELP + "/preferences"
    for patch in (
        {"sms": "true"},
        {"disclosure_version": "old"},
        {"input": "BANK_PROMPT_SECRET"},
        {"intake_id": str(uuid4())},
        {"locale": "fr"},
    ):
        response = await client.post(url, json={**choices(secured), **patch})
        assert response.status_code == 422 and "BANK_PROMPT_SECRET" not in response.text
    assert (
        await client.post(url, json={**choices(secured, sms=True), "scope": "b" * 64})
    ).status_code == 409
    assert (await client.post(url, json=choices(secured))).status_code == 200
    assert not await db.scalar(select(Conversation))
    assert (await client.get(STAFF)).json()["items"] == []
    assert otp.await_count == 1
    monkeypatch.setattr(get_settings(), "concierge_enabled", False)
    assert (await client.get(HELP)).status_code == (await client.get(STAFF)).status_code == 404
    assert (await client.get(URL)).status_code == 200


async def test_quick_start_only_enrolls_after_pin_and_opt_in_updates_private_checklist(staged_app):  # noqa: F811
    from app.tests.test_ultraflex_quick_start import BODY

    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid4(), role=Role.LOAN_EXEC, account_status="active"
    )
    async with browser(app) as client, browser(app) as stranger:
        start = await client.post(URL + "/start", json=BODY)
        assert start.status_code == 200
        verified = await verify(client, otp, "sms", code_length=4)
        denied = await client.post(HELP + "/preferences", json=choices(verified, sms=True))
        assert denied.status_code == 409
        assert not await db.scalar(select(Conversation))
        secure = (await client.post(URL + "/pin", json={"pin": PIN})).json()
        assert (await client.get(HELP)).json()["next_step"] == "business"
        assert (await stranger.get(HELP)).status_code == 401
        assert not await db.scalar(select(Conversation))
        consent = choices(secure, sms=True)
        first = await client.post(HELP + "/preferences", json=consent)
        assert first.status_code == 200 and first.json()["checklist"][0]["step"] == "business"
        assert "negocio" in first.json()["checklist"][0]["instruction"]
        assert (await client.post(HELP + "/preferences", json=consent)).status_code == 409
        welcome = (await client.get(STAFF)).json()["items"][0]
        assert welcome["status"] == "draft" and "/es/ultraflex?resume=1#apply" in welcome["draft"]
        assert welcome["due_at"] and not welcome["accepted_at"] and not welcome["delivered_at"]
        assert not any(term in welcome["draft"] for term in ("Ana", "Taller", "negocio", "87000", "banco"))
        saved = await client.patch(URL, json={
            "revision": secure["revision"], "business": BUSINESS, "business_confirmed": True,
        })
        assert saved.status_code == 200
        current = (await client.get(HELP + "?locale=en")).json()
        assert current["checklist"][0]["step"] == "banking"
        assert "three original" in current["checklist"][0]["instruction"]
        assert all(step["step"] != "business" for step in current["checklist"])
        assert await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "welcome")) == 1
        assert (await client.post(HELP + "/preferences", json=choices(secure, current["version"]))).status_code == 200
        assert not (await client.get(STAFF)).json()["items"][0]["draft"]
        assert (await client.get(STAFF + "/alerts")).json()["waiting"] == 0
        assert otp.await_count == 1


async def test_consent_versions_suppression_and_replay(room, caplog):
    client, db, _, secured, otp = room
    url = HELP + "/preferences"
    both = choices(secured, sms=True, whatsapp=True)
    first = await client.post(url, json=both)
    assert first.status_code == 200, first.text
    assert first.json()["sms"] and first.json()["whatsapp"]
    assert (await client.post(url, json=both)).status_code == 409
    listing = await client.get(STAFF)
    assert listing.status_code == 200, listing.text
    lead = listing.json()["items"][0]
    assert lead["channel"] == "whatsapp" and lead["status"] == "draft"
    assert lead["verified"] and "IA de Qualified Commercial" in lead["draft"]
    assert "2025550104" not in listing.text and CONTACT["email"] not in listing.text
    assert set(listing.json()["transport"].values()) == {"blocked"}
    assert listing.json()["metrics"]["eligible"] == 1 and not listing.json()["metrics"]["contacted"]
    change = choices(secured, first.json()["version"], sms=True)
    result = await client.post(url, json=change)
    assert result.status_code == 200
    assert not result.json()["whatsapp"] and result.json()["sms"]
    assert (
        await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "welcome")) == 1
    )
    await record_opt_out(db, phone_e164="+12025550104")
    await db.commit()
    data = (await client.get(HELP)).json()
    assert data["suppressed"] and not data["sms"] and not data["whatsapp"]
    assert (await client.post(url, json={**both, "version": data["version"]})).status_code == 409
    assert not (await client.get(STAFF)).json()["items"][0]["draft"]
    assert all(
        e.disclosure == "uf-assist-v1"
        for e in (
            await db.scalars(select(Event).where(Event.kind.in_(("preferences", "suppressed"))))
        ).all()
    )
    assert "2025550104" not in caplog.text and otp.await_count == 1


async def test_manual_first_sms_attested_once_without_delivery_claim_or_provider(room):
    client, db, actor, secured, otp = room
    alerts = STAFF + "/alerts"
    assert (await client.get(alerts)).json() == {"waiting": 0, "overdue": 0}
    actor.role = Role.CLIENT
    assert (await client.get(alerts)).status_code == 403
    actor.role = Role.LOAN_EXEC
    assert (await client.post(HELP + "/preferences", json=choices(secured, sms=True))).status_code == 200
    assert (await client.get(alerts)).json() == {"waiting": 1, "overdue": 0}
    row = await db.scalar(select(Conversation))
    assert await desk.alerts(db, state.utc(row.due_at)) == {"waiting": 1, "overdue": 1}
    item = (await client.get(STAFF)).json()["items"][0]
    assert item["draft"] and not item["can_record_sms"]
    url = STAFF + "/" + item["intake_id"]
    record = {"action": "sms_recorded", "version": item["version"]}
    assert (await client.post(url, json=record)).status_code == 409
    assert (await client.post(url, json={**record, "action": "claim"})).status_code == 200
    claimed = (await client.get(STAFF)).json()["items"][0]
    assert claimed["can_record_sms"]
    record["version"] = claimed["version"]
    assert (await client.post(url, json=record)).status_code == 200
    assert (await client.post(url, json=record)).status_code == 409
    after = (await client.get(STAFF)).json()
    row = after["items"][0]
    assert not row["can_record_sms"] and not row["draft"] and not row["due_at"]
    assert not row["accepted_at"] and not row["delivered_at"] and not row["callback_at"]
    assert after["metrics"]["staff_sms_recorded"] == after["metrics"]["contacted"] == 1
    assert after["metrics"]["within_120_pct"] == 100
    assert (await client.post(url, json={**record, "version": row["version"]})).status_code == 409
    assert (await client.get(alerts)).json() == {"waiting": 0, "overdue": 0}
    assert otp.await_count == 1


@pytest.mark.parametrize("whatsapp", [True, False])
async def test_no_manual_sms_for_whatsapp_or_revoked_permission(room, whatsapp):
    client, db, _, secured, _ = room
    payload = choices(secured, sms=not whatsapp, whatsapp=whatsapp)
    await client.post(HELP + "/preferences", json=payload)
    item = (await client.get(STAFF)).json()["items"][0]
    url = STAFF + "/" + item["intake_id"]
    await client.post(url, json={"action": "claim", "version": item["version"]})
    if not whatsapp:
        await record_opt_out(db, phone_e164="+12025550104")
        await db.commit()
    current = (await client.get(STAFF)).json()["items"][0]
    assert not current["can_record_sms"]
    assert (await client.post(url, json={"action": "sms_recorded", "version": current["version"]})).status_code == 409
    assert not await db.scalar(select(Event).where(Event.kind == "sms_recorded"))


async def test_staff_callback_takeover_stale_owner_metrics_and_scope(room):
    client, db, actor, secured, otp = room
    request = {"scope": secured["verification"]["scope"], "version": 0, "locale": "es"}
    assert (await client.post(HELP + "/callback", json=request)).status_code == 200
    actor.role = Role.CLIENT
    assert (await client.get(STAFF)).status_code == 403
    assert (
        await client.post(STAFF + "/" + str(uuid4()), json={"action": "claim", "version": 0})
    ).status_code == 403
    actor.role = Role.LOAN_EXEC
    data = (await client.get(STAFF)).json()
    item = data["items"][0]
    assert item["callback_requested"] and item["channel"] == "callback" and not item["draft"]
    assert item["due_at"] and item["handoff"] and not item["sms"]
    assert (await client.get(STAFF + "?intake_id=" + str(uuid4()))).json()["total"] == 0
    url = STAFF + "/" + item["intake_id"]
    claim = {"action": "claim", "version": item["version"]}
    assert (await client.post(STAFF + "/" + str(uuid4()), json=claim)).status_code == 404
    assert (await client.post(url, json=claim)).status_code == 200
    original = actor.id
    actor.id = uuid4()
    assert (await client.post(url, json=claim)).status_code == 409
    claim["version"] += 1
    assert (await client.post(url, json=claim)).status_code == 409
    actor.id = original
    assert (await client.post(url, json={**claim, "action": "suggest"})).status_code == 409
    assert (await client.post(url, json={**claim, "action": "callback_done"})).status_code == 200
    data = (await client.get(STAFF)).json()
    assert data["metrics"]["contacted"] == 1 and data["metrics"]["within_120_pct"] == 100
    item = data["items"][0]
    assert item["callback_at"] and not item["due_at"] and not item["callback_requested"]
    assert not item["accepted_at"] and not item["delivered_at"]
    assert otp.await_count == 1


async def test_inbound_request_stays_on_exact_verified_file_and_uses_only_intent(room):
    client, db, actor, secured, _ = room
    await client.post(HELP + "/preferences", json=choices(secured, sms=True))
    intake = await db.scalar(select(state.Intake))
    now = datetime.now(UTC)
    args = dict(
        phone="+12025550104",
        to=BUSINESS_LINE,
        client_id=intake.client_id,
        provider="synthetic",
        reference="test-reference",
        intent="sensitive",
        now=now,
    )
    for change in (
        {"to": None},
        {"to": "+12025550105"},
        {"phone": "+12025550106"},
        {"client_id": uuid4()},
    ):
        await state.inbound(db, **{**args, **change})
    assert not await db.scalar(select(Event).where(Event.kind == "inbound"))
    await state.inbound(db, **args)
    await state.inbound(db, **args)
    await db.commit()
    data = (await client.get(STAFF)).json()
    item = data["items"][0]
    assert item["handoff"] and item["reply_at"] and item["status"] == "paused"
    assert data["metrics"]["replies"] == 1 and data["health"]["duplicates"] == 1
    url = STAFF + "/" + item["intake_id"]
    for i, action in enumerate(("claim", "suggest")):
        assert (
            await client.post(url, json={"version": item["version"] + i, "action": action})
        ).status_code == 200
    assert (
        await client.post(url, json={"version": item["version"] + 2, "action": "suggest"})
    ).status_code == 429
    result = await client.get(STAFF)
    assert "test-reference" not in result.text and "formulario seguro" in result.text
    intake = await db.scalar(select(state.Intake))
    intake.archived_at = now
    await db.commit()
    assert (await client.get(STAFF)).json()["metrics"]["eligible"] == 0
    assert (
        await client.post(url, json={"version": item["version"] + 2, "action": "release"})
    ).status_code == 404


def test_metrics_denominator_includes_unanswered():
    now = datetime.now(UTC)
    pairs = [(now, now + timedelta(seconds=i)) for i in (20, 40, 100, 125)]
    assert desk.distribution([*pairs, (now, None)]) == {
        "p50_seconds": 40,
        "p90_seconds": 125,
        "within_120_pct": 60,
    }


async def test_mixed_line_scoped_metadata_and_legacy_privacy(room, monkeypatch, caplog):
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from app.models.client import Client
    from app.models.sms_message import SmsMessage
    from app.models.sms_opt_out import SmsOptOut
    from app.routers import webhooks

    client, db, _, secured, _ = room
    await client.post(HELP + "/preferences", json=choices(secured, sms=True))

    @asynccontextmanager
    async def transaction():
        yield db
        await db.commit()

    monkeypatch.setattr(webhooks, "SessionLocal", SimpleNamespace(begin=transaction))
    cfg = get_settings()
    monkeypatch.setattr(cfg, "sms_provider", "android")
    monkeypatch.setattr(cfg, "sms_webhook_token", "synthetic")
    app = FastAPI()
    app.include_router(webhooks.router)
    now = datetime.now(UTC)
    phone = "+12025550104"
    url = "/webhooks/sms/inbound"
    data = {
        "event": "sms:received",
        "from": phone,
        "to": BUSINESS_LINE,
        "messageId": "opaque-1",
        "intent": "next",
        "occurredAt": now.isoformat(),
    }
    headers = {"X-Relay-Secret": "synthetic"}
    async with browser(app) as hook:
        assert (await hook.post(url + "/scoped", json=data)).status_code == 403

        async def post(payload, path="/scoped"):
            response = await hook.post(url + path, json=payload, headers=headers)
            assert response.status_code == 204

        await post(data)
        assert not await db.scalar(select(Event).where(Event.kind == "inbound"))
        monkeypatch.setattr(cfg, "concierge_android_ingress_approved", True)
        poison = "PRIVATE_PERSONAL_TEXT"
        await post({"from": phone, "message": poison, "attachments": [{"data": poison}]}, path="")
        for patch in [
            {"from": "+12025550188"},
            {"to": "+12025550123"},
            {"message": poison},
            {"attachments": []},
            {"intent": "unknown"},
            {"event": "sms:batch:received"},
            {"occurredAt": (now - timedelta(days=1)).isoformat()},
            {"occurredAt": ""},
            {"messageId": ""},
        ]:
            await post({**data, **patch})
        assert not await db.scalar(select(Event).where(Event.kind == "inbound"))
        await post(data)
        await post(data)
        assert (
            await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "inbound"))
            == 1
        )
        other = Client(id=uuid4(), phone=phone, name="Other synthetic file")
        db.add(other)
        await db.commit()
        await post({**data, "messageId": "opaque-2"})
        assert (
            await db.scalar(select(func.count()).select_from(Event).where(Event.kind == "inbound"))
            == 1
        )
        monkeypatch.setattr(cfg, "concierge_android_ingress_approved", False)
        await post({**data, "messageId": "opaque-3", "intent": "stop"})
        assert await db.scalar(select(SmsOptOut).where(SmsOptOut.phone_e164 == phone))
        assert (await db.scalar(select(Conversation))).status == "suppressed"
        assert not await db.scalar(select(SmsMessage))
        assert poison not in caplog.text and phone not in caplog.text
