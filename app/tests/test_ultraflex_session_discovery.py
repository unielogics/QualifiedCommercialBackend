"""A new visitor can discover session state without weakening protected routes."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select

from app.models.ultraflex_draft import UltraFlexDraft
from app.services import ultraflex_sessions as service
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    ORIGIN,
    PIN,
    URL,
    browser,
    start,
    verify,
)
from app.tests.test_ultraflex_sessions import (
    database as database,
)
from app.tests.test_ultraflex_sessions import (
    staged_app as staged_app,
)


@contextmanager
def forbid_writes(db):
    def check(_connection, _cursor, statement, _parameters, _context, _many):
        operation = statement.lstrip().split(None, 1)[0].upper()
        assert operation not in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP"}

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", check)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", check)


def assert_discovery(response, expected):
    assert response.status_code == 200, response.text
    assert response.json() == {"has_session": expected}
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["pragma"] == "no-cache"
    assert {part.strip().lower() for part in response.headers["vary"].split(",")} == {"origin", "cookie"}
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("token", [None, "not-a-session", "a" * 64])
async def test_missing_invalid_and_unknown_sessions_are_normal_empty_discovery(staged_app, token):
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        if token is not None:
            client.cookies.set(service.COOKIE, token, domain="api.qualifiedcommercial.com", path=URL)
        with forbid_writes(db):
            assert_discovery(await client.get(f"{URL}/session"), False)
            assert (await client.get(URL)).status_code == 401
            assert (await client.patch(URL, json={"revision": 1, "loan": {"amount_requested": 50000}})).status_code == 401
        deliveries.assert_not_called()


async def test_expired_session_is_empty_without_altering_saved_progress(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        draft = await db.scalar(select(UltraFlexDraft))
        draft.session_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        before = dict((await db.execute(select(UltraFlexDraft.__table__))).mappings().one())
        with forbid_writes(db):
            assert_discovery(await client.get(f"{URL}/session"), False)
            assert (await client.get(URL)).status_code == 401
            assert (await client.patch(URL, json={"revision": before["revision"], "loan": {"amount_requested": 75000}})).status_code == 401
        assert dict((await db.execute(select(UltraFlexDraft.__table__))).mappings().one()) == before
        deliveries.assert_not_called()


async def test_valid_session_discovery_contains_only_boolean_and_cannot_unlock_pin(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        cookie = client.cookies[service.COOKIE]
        monkeypatch.setattr(service, "protected_state", AsyncMock(side_effect=AssertionError("No draft projection")))
        monkeypatch.setattr(service, "public_state", lambda _draft: pytest.fail("No draft projection"))
        with forbid_writes(db):
            discovered = await client.get(f"{URL}/session")
            assert_discovery(discovered, True)
            assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        assert cookie not in discovered.text
        assert all(value not in discovered.text for value in CONTACT.values())
        deliveries.assert_not_called()


async def test_discovery_keeps_feature_origin_and_non_session_errors(staged_app, monkeypatch):
    app, db, settings, deliveries = staged_app
    async with browser(app) as client:
        with forbid_writes(db):
            rejected = await client.get(f"{URL}/session", headers={"Origin": "https://untrusted.example"})
            assert rejected.status_code == 403
            assert rejected.headers["cache-control"] == "private, no-store"
            settings.ultraflex_staged_enabled = False
            assert (await client.get(f"{URL}/session")).status_code == 404
            settings.ultraflex_staged_enabled = True
            monkeypatch.setattr(service, "authorize", AsyncMock(side_effect=HTTPException(409, "Unavailable")))
            assert (await client.get(f"{URL}/session")).status_code == 409
        deliveries.assert_not_called()


async def test_discovery_uses_existing_credentialed_cors_policy(staged_app):
    from fastapi.middleware.cors import CORSMiddleware

    app, db, _, deliveries = staged_app
    app.add_middleware(CORSMiddleware, allow_origins=[ORIGIN], allow_credentials=True, allow_methods=["GET"])
    async with browser(app) as client:
        with forbid_writes(db):
            response = await client.get(f"{URL}/session")
        assert_discovery(response, False)
        assert response.headers["access-control-allow-origin"] == ORIGIN
        assert response.headers["access-control-allow-credentials"] == "true"
    deliveries.assert_not_called()


@pytest.mark.parametrize("external_change", [False, True])
async def test_sms_first_scope_and_locked_base_revision_survive_secure_resume(staged_app, external_change):
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as resumed:
        started = await start(client, verification_flow="sms_first")
        scope = started.json()["verification"]["scope"]
        await verify(client, deliveries, "sms", code_length=4)
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert protected.json()["verification"]["scope"] == scope
        old_revision = protected.json()["revision"]
        challenge = await resumed.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        code = deliveries.call_args.args[-1]
        request = {"challenge": challenge.json()["challenge"], "code": code}
        wrong_code = "000000" if code != "000000" else "999999"
        for fields, status in (({**request, "code": wrong_code}, 403), (request, 409),
                               ({**request, "pin": "582643"}, 403)):
            rejected = await resumed.post(f"{URL}/resume/confirm", json=fields)
            assert rejected.status_code == status, rejected.text
            assert "resume_base_revision" not in rejected.json()
        expected_base = old_revision
        if external_change:
            revised = await client.patch(URL, json={"revision": old_revision, "loan": {"amount_requested": 75000}})
            assert revised.status_code == 200, revised.text
            expected_base = revised.json()["revision"]
            assert expected_base != old_revision
        restored = await resumed.post(f"{URL}/resume/confirm", json={**request, "pin": PIN})
        assert restored.status_code == 200, restored.text
        assert restored.json()["verification"]["scope"] == scope
        assert restored.json()["resume_base_revision"] == expected_base
        assert restored.json()["revision"] == expected_base + 1
        with forbid_writes(db):
            assert_discovery(await client.get(f"{URL}/session"), False)
            assert_discovery(await resumed.get(f"{URL}/session"), True)
        assert (await client.get(URL)).status_code == 401
        assert "resume_base_revision" not in (await resumed.get(URL)).json()


async def test_unprotected_resume_has_no_base_revision_metadata(staged_app):
    app, _, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as resumed:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        challenge = await resumed.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        restored = await resumed.post(f"{URL}/resume/confirm", json={
            "challenge": challenge.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert restored.status_code == 200, restored.text
        assert "resume_base_revision" not in restored.json()


async def test_contact_scope_changes_when_unverified_contact_changes(staged_app):
    app, _, _, deliveries = staged_app
    async with browser(app) as client:
        started = await start(client, verification_flow="sms_first")
        initial = started.json()
        revised = await client.patch(URL, json={
            "revision": initial["revision"], "contact": {**CONTACT, "email": "corrected@example.com"},
        })
        assert revised.status_code == 200, revised.text
        assert revised.json()["verification"]["scope"] != initial["verification"]["scope"]
    deliveries.assert_not_called()
