"""Exercise the protected staged application without any external delivery or lender calls."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.db import get_db
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile, BucketRequestedDocument, BucketUploadLink
from app.models.middesk_prefill_cache import MiddeskPrefillSnapshot
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import dealer_ai_intake, operator_files
from app.routers import ultraflex_application as application_routes
from app.routers import ultraflex_owners as owner_routes
from app.routers import ultraflex_sessions as routes
from app.services import ultraflex_business_source as business_source
from app.services import ultraflex_owner_authorizations as authorizations
from app.services import ultraflex_sessions as service
from app.services import ultraflex_tax_id as tax_ids
from app.services import ultraflex_verification as verification
from app.tests._sqlite_schema import sqlite_session, sqlite_template

URL = f"/api/v1{service.PREFIX}"
ORIGIN = "https://qualifiedcommercial.com"
PIN = "046297"
CONTACT = {"full_name": "Avery Reed", "email": "applicant@example.com", "phone": "+1 (202) 555-0104"}


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "ultraflex_sessions")


@pytest.fixture
async def staged_app(database, tmp_path, monkeypatch):
    settings = SimpleNamespace(ultraflex_staged_enabled=True, resource_marketing_url=ORIGIN)
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(verification, "_secret", lambda: b"synthetic-ultraflex-secret")
    monkeypatch.setattr(verification, "reserve_rate", AsyncMock())  # Postgres JSONB existence operator.
    deliveries = AsyncMock(return_value=True)
    monkeypatch.setattr(verification, "deliver", deliveries)
    monkeypatch.setattr(service.client_room, "_encrypt_fernet", lambda _pin: "encrypted-test-pin")
    async with sqlite_session(database, tmp_path) as db:
        async def session():
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        app = FastAPI()
        app.dependency_overrides[get_db] = session
        app.include_router(routes.router, prefix="/api/v1/public/small-business-loans")
        app.include_router(owner_routes.router, prefix="/api/v1/public/small-business-loans")
        yield app, db, settings, deliveries


def browser(app):
    return AsyncClient(transport=ASGITransport(app), base_url="https://api.qualifiedcommercial.com",
                       headers={"Origin": ORIGIN})


async def start(client, *, verification_flow=None):
    payload = {"contact": CONTACT, "privacy_acknowledged": True}
    if verification_flow is not None:
        payload["verification_flow"] = verification_flow
    return await client.post(f"{URL}/start", json=payload)


async def verify(client, deliveries, channel, *, code_length=None):
    payload = {"channel": channel}
    if code_length is not None:
        payload["code_length"] = code_length
    issued = await client.post(f"{URL}/verification/send", json=payload)
    assert issued.status_code == 200, issued.text
    assert issued.json()["code_length"] == (code_length or 6)
    request = {"channel": channel, "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1]}
    assert request["code"] not in issued.text
    confirmed = await client.post(f"{URL}/verification/confirm", json=request)
    assert confirmed.status_code == 200, confirmed.text
    assert (await client.post(f"{URL}/verification/confirm", json=request)).status_code == 403
    return confirmed.json()


async def test_legacy_four_digit_mobile_check_requires_email_first(staged_app):
    app, _, _, deliveries = staged_app
    async with browser(app) as client:
        assert (await start(client)).status_code == 200
        blocked = await client.post(f"{URL}/verification/send", json={"channel": "sms", "code_length": 4})
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "ultraflex_email_verification_required"
        deliveries.assert_not_called()


async def test_four_digit_mobile_check_unlocks_pin_before_email(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    monkeypatch.setattr(verification.secrets, "randbelow", lambda _upper: 918)
    async with browser(app) as client:
        started = await start(client, verification_flow="sms_first")
        assert started.status_code == 200, started.text
        assert started.json()["verification_flow"] == "sms_first"
        assert started.json()["verification"]["primary_channel"] == "sms"
        assert started.json()["verification"]["scope"]
        send = {"channel": "sms", "code_length": 4}
        assert (await client.post(f"{URL}/verification/send", json={**send, "channel": "email"})).status_code == 422
        deliveries.assert_not_called()

        issued = await client.post(f"{URL}/verification/send", json=send)
        assert issued.status_code == 200, issued.text
        assert issued.json()["channel"] == "sms"
        assert issued.json()["code_length"] == 4
        assert issued.json()["resend_after"] == 30
        assert deliveries.call_args.args == ("sms", "2025550104", "en", "0918")
        draft = await db.scalar(select(UltraFlexDraft))
        attempt = draft.verification["sms"]
        lifetime = datetime.fromisoformat(attempt["expires_at"]) - datetime.fromisoformat(attempt["sent_at"])
        assert lifetime == timedelta(minutes=5)
        early_resend = await client.post(f"{URL}/verification/send", json=send)
        assert early_resend.status_code == 429
        assert 0 < int(early_resend.headers["Retry-After"]) <= 30
        deliveries.assert_awaited_once()

        earlier_send = (datetime.now(UTC) - timedelta(seconds=31)).isoformat()
        draft.verification = {**draft.verification, "sms": {**attempt, "sent_at": earlier_send}}
        await db.commit()
        resent = await client.post(f"{URL}/verification/send", json=send)
        assert resent.status_code == 200, resent.text
        assert resent.json()["challenge"] != issued.json()["challenge"]
        first_code = {"channel": "sms", "challenge": issued.json()["challenge"], "code": "0918"}
        assert (await client.post(f"{URL}/verification/confirm", json=first_code)).status_code == 403
        confirm = {"channel": "sms", "challenge": resent.json()["challenge"]}
        assert (await client.post(f"{URL}/verification/confirm", json={**confirm, "code": "000918"})).status_code == 403
        verified = await client.post(f"{URL}/verification/confirm", json={**confirm, "code": "0918"})
        assert verified.status_code == 200, verified.text
        assert verified.json()["stage"] == "pin"
        assert verified.json()["verification"]["sms_verified"] is True
        assert verified.json()["verification"]["email_verified"] is False
        assert not verified.json()["banking_ready"]
        assert (await client.post(f"{URL}/verification/confirm", json={**confirm, "code": "0918"})).status_code == 403
        assert (await client.post(f"{URL}/pin", json={"pin": "0918"})).status_code == 422
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert protected.json()["banking_ready"]
        assert protected.json()["verification"]["email_verified"] is False
        assert [call.args[0] for call in deliveries.await_args_list] == ["sms", "sms"]


async def test_sms_delivery_rejection_automatically_sends_email_to_unlock_pin(staged_app):
    app, _, _, deliveries = staged_app
    deliveries.side_effect = [False, True]
    async with browser(app) as client:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        issued = await client.post(f"{URL}/verification/send", json={"channel": "sms", "code_length": 4})
        assert issued.status_code == 200, issued.text
        assert issued.json()["channel"] == "email"
        assert issued.json()["code_length"] == 6
        assert issued.json()["resend_after"] == 30
        assert [call.args[:2] for call in deliveries.await_args_list] == [
            ("sms", "2025550104"), ("email", CONTACT["email"]),
        ]
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        assert (await client.get(URL)).json()["verification"]["primary_channel"] == "email"

        verified = await client.post(f"{URL}/verification/confirm", json={
            "channel": "email", "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert verified.status_code == 200, verified.text
        assert verified.json()["verification"]["email_verified"] is True
        assert verified.json()["verification"]["sms_verified"] is False
        assert verified.json()["stage"] == "pin"
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert protected.status_code == 200, protected.text
        assert protected.json()["banking_ready"]
        assert protected.json()["verification"]["sms_verified"] is False
        assert deliveries.await_count == 2


async def test_sms_fallback_survives_an_email_send_rate_limit(staged_app):
    app, _, _, deliveries = staged_app
    deliveries.side_effect = [False, True]
    async with browser(app) as client:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        verification.reserve_rate.side_effect = [
            None,
            HTTPException(429, "Please wait before trying again.", headers={"Retry-After": "60"}),
            None,
        ]
        send = {"channel": "sms", "code_length": 4}
        limited = await client.post(f"{URL}/verification/send", json=send)
        assert limited.status_code == 429, limited.text
        assert (await client.get(URL)).json()["verification"]["primary_channel"] == "email"
        deliveries.assert_awaited_once()

        retried = await client.post(f"{URL}/verification/send", json=send)
        assert retried.status_code == 200, retried.text
        assert retried.json()["channel"] == "email"
        assert [call.args[0] for call in deliveries.await_args_list] == ["sms", "email"]


async def test_protected_sms_first_draft_resumes_with_mobile_code_and_pin(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as new_browser:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        await verify(client, deliveries, "sms", code_length=4)
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert protected.status_code == 200, protected.text
        assert protected.json()["verification"]["email_verified"] is False

        draft = await db.scalar(select(UltraFlexDraft))
        request = Request({"type": "http", "headers": [], "client": ("198.51.100.4", 1234)})
        with pytest.raises(HTTPException) as blocked:
            await service.request_staff_resume(db, request, draft)
        assert blocked.value.status_code == 409
        assert blocked.value.detail["code"] == "ultraflex_staff_resume_email_unverified"
        deliveries.assert_awaited_once()

        issued = await new_browser.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        assert issued.status_code == 200, issued.text
        assert deliveries.call_args.args[:2] == ("resume", "2025550104")
        assert deliveries.call_args.kwargs["delivery_channel"] == "sms"
        assert deliveries.call_args.kwargs["pin_required"] is True
        payload = {"challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1]}
        assert (await new_browser.post(f"{URL}/resume/confirm", json=payload)).status_code == 409
        resumed = await new_browser.post(f"{URL}/resume/confirm", json={**payload, "pin": PIN})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["banking_ready"]
        assert resumed.json()["verification"]["sms_verified"] is True
        assert resumed.json()["verification"]["email_verified"] is False
        assert (await client.get(URL)).status_code == 401


async def test_four_digit_mobile_code_expires_and_locks_after_three_guesses(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    monkeypatch.setattr(verification.secrets, "randbelow", lambda _upper: 918)
    async with browser(app) as client:
        assert (await start(client)).status_code == 200
        assert await verify(client, deliveries, "email")
        send = {"channel": "sms", "code_length": 4}
        issued = await client.post(f"{URL}/verification/send", json=send)
        draft = await db.scalar(select(UltraFlexDraft))
        attempt = {**draft.verification["sms"], "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                   "sent_at": (datetime.now(UTC) - timedelta(minutes=6)).isoformat()}
        draft.verification = {**draft.verification, "sms": attempt}
        await db.commit()
        stale = {"channel": "sms", "challenge": issued.json()["challenge"], "code": "0918"}
        assert (await client.post(f"{URL}/verification/confirm", json=stale)).status_code == 403
        assert draft.verification["sms"]["attempts"] == 0

        resend = await client.post(f"{URL}/verification/send", json=send)
        assert resend.status_code == 200, resend.text
        current = {**stale, "challenge": resend.json()["challenge"]}
        assert (await client.post(f"{URL}/verification/confirm", json={**current, "code": "1234"})).status_code == 403
        earlier_send = (datetime.now(UTC) - timedelta(seconds=61)).isoformat()
        draft.verification = {**draft.verification, "sms": {**draft.verification["sms"], "sent_at": earlier_send}}
        await db.commit()
        latest = await client.post(f"{URL}/verification/send", json=send)
        assert latest.status_code == 200, latest.text
        current["challenge"] = latest.json()["challenge"]
        for _ in range(2):
            assert (await client.post(f"{URL}/verification/confirm", json={**current, "code": "1234"})).status_code == 403
        assert draft.verification["sms"]["code_hash"] is None
        assert (await client.post(f"{URL}/verification/confirm", json=current)).status_code == 403
        assert (await client.post(f"{URL}/verification/send", json={"channel": "sms"})).status_code == 429


async def test_contact_verification_setup_autosave_recovery_and_revocation(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as new_browser:
        started = await start(client)
        assert started.status_code == 200, started.text
        state = started.json()
        assert state["stage"] == "verification" and not state["banking_ready"]
        cookie = started.headers["set-cookie"]
        assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=lax"))
        initial_cookie = client.cookies[service.COOKIE]
        assert initial_cookie not in started.text
        assert (await new_browser.get(URL)).status_code == 401
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        assert (await db.scalar(select(func.count()).select_from(BucketUploadLink))) == 0
        opened = await db.scalar(select(PublicUnderwritingIntake))
        assert opened.outcome_status == "screening"
        assert opened.intake_state[service.PROGRESS_KEY]["stage"] == "started"
        assert opened.intake_state[service.PROGRESS_KEY]["email_verified"] is False
        assert (await start(client)).status_code == 200
        assert (await start(new_browser)).status_code == 409
        deliveries.assert_not_called()

        details = {"revision": state["revision"], "business": {"legal_name": "Synthetic LLC", "website": "example.com"},
                   "loan": {"amount_requested": 75_000, "purpose": "expansion"}}
        response = await client.patch(URL, json=details)
        assert response.status_code == 200, response.text
        assert response.json()["business"]["website"] == "https://example.com"
        assert not response.json()["business_confirmed"]
        assert (await client.patch(URL, json=details)).status_code == 409
        staff_rows = await operator_files._intake_rows(SimpleNamespace(role=Role.SUPER_ADMIN), db)
        assert len(staff_rows) == 1
        assert staff_rows[0].source_id == opened.id
        assert staff_rows[0].title == "Synthetic LLC"
        assert staff_rows[0].subtitle == "UltraFlex application in progress"
        assert staff_rows[0].amount == 75000
        confirmed = await client.patch(URL, json={"revision": response.json()["revision"],
            "business_confirmed": True, "business": {**details["business"], "entity_type": "llc",
                "address": {"line1": "1 Test Street", "city": "Orlando", "state": "FL", "zip": "32801"}},
        })
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["business_confirmed"]
        assert opened.intake_state[service.PROGRESS_KEY]["stage"] == "verification"

        phone_only = await verify(client, deliveries, "sms")
        assert phone_only["verification"] == {"email_verified": False, "sms_verified": True}
        assert not phone_only["banking_ready"]
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        verified = await verify(client, deliveries, "email")
        assert verified["stage"] == "pin" and not verified["banking_ready"]
        weak = await client.post(f"{URL}/pin", json={"pin": "123456"})
        assert weak.status_code == 422 and "123456" not in weak.text
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert protected.status_code == 200, protected.text
        state = protected.json()
        assert state["stage"] == "banking" and state["banking_ready"]
        assert PIN not in protected.text and client.cookies[service.COOKIE] != initial_cookie
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 200
        assert (await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake))) == 1
        assert (await db.scalar(select(func.count()).select_from(ApplicationProfile))) == 1
        assert (await db.scalar(select(func.count()).select_from(QuiditySubmission))) == 0

        intake = await db.scalar(select(PublicUnderwritingIntake))
        draft = await db.scalar(select(UltraFlexDraft))
        assert intake.id == opened.id
        assert intake.intake_state[service.PROGRESS_KEY]["pin_configured"] is True
        assert intake.business_name == "Synthetic LLC"
        draft.bank_qualified_at = datetime.now(UTC)
        intake.intake_state = {**intake.intake_state, service.CASE_STATE_KEY: {"bank_outcome": "prequalified"}}
        await db.commit()
        renamed = await client.patch(URL, json={"revision": state["revision"],
                                                "business": {"legal_name": "Revised Synthetic LLC"}})
        assert renamed.status_code == 200, renamed.text
        assert intake.business_name == "Revised Synthetic LLC"
        assert draft.bank_qualified_at is None
        assert "bank_outcome" not in intake.intake_state[service.CASE_STATE_KEY]
        state = renamed.json()

        owner = {"first_name": "Avery", "last_name": "Reed", "ownership_percentage": 100}
        saved = await client.patch(URL, json={"revision": state["revision"], "owners": [owner]})
        assert saved.status_code == 200, saved.text
        saved_state = saved.json()
        saved_owner_id = saved_state["owners"][0]["id"]
        foreign = await client.patch(URL, json={"revision": saved_state["revision"],
                                                "owners": [{**owner, "id": str(uuid4())}]})
        assert foreign.status_code == 422
        updated = await client.patch(URL, json={"revision": saved_state["revision"],
                                                 "owners": [{**owner, "id": saved_owner_id, "first_name": "Updated"}]})
        assert updated.status_code == 200, updated.text
        assert updated.json()["owners"][0]["id"] == saved_owner_id

        unrelated = await new_browser.post(f"{URL}/resume", json={"email": "unrelated@example.com"})
        recovery = await new_browser.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        assert unrelated.status_code == recovery.status_code == 200
        assert set(unrelated.json()) == set(recovery.json()) == {"challenge"}
        payload = {"challenge": recovery.json()["challenge"], "code": deliveries.call_args.args[-1], "pin": PIN}
        challenge_only = await new_browser.post(f"{URL}/resume/confirm", json={key: value for key, value in payload.items() if key != "pin"})
        assert challenge_only.status_code == 409
        assert challenge_only.json()["detail"]["code"] == "ultraflex_resume_pin_required"
        forbidden = await new_browser.post(f"{URL}/resume/confirm", json={**payload, "pin": "045297"})
        assert forbidden.status_code == 403 and "045297" not in forbidden.text
        resumed = await new_browser.post(f"{URL}/resume/confirm", json=payload)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["owners"][0]["id"] == saved_owner_id
        assert resumed.json()["owners"][0]["first_name"] == "Updated"
        assert (await new_browser.post(f"{URL}/resume/confirm", json=payload)).status_code == 403
        assert (await client.get(URL)).status_code == 401

        draft = await db.scalar(select(UltraFlexDraft))
        draft.submitted_at = datetime.now(UTC)
        await db.commit()
        assert (await new_browser.get(URL)).json()["stage"] == "submitted"
        assert (await new_browser.patch(URL, json={"revision": draft.revision, "owners": []})).status_code == 409
        link = await db.get(BucketUploadLink, draft.room_link_id)
        link.status = "revoked"
        await db.commit()
        assert (await new_browser.get(URL)).status_code == 409


async def test_fail_closed_validation_and_session_expiry(staged_app):
    app, db, settings, deliveries = staged_app
    async with browser(app) as client:
        settings.ultraflex_staged_enabled = False
        assert (await start(client)).status_code == 404
        settings.ultraflex_staged_enabled = True
        assert (await client.post(f"{URL}/start", headers={"Origin": "https://untrusted.example"})).status_code == 403
        body = deepcopy(CONTACT)
        body["123-45-6789"] = "another private value"
        rejected = await client.post(f"{URL}/start", json={"contact": body, "privacy_acknowledged": True})
        assert rejected.status_code == 422
        assert rejected.headers["cache-control"] == "no-store"
        assert "123-45-6789" not in rejected.text and "another private value" not in rejected.text
        too_large = await client.post(f"{URL}/start", json={"payload": "*" * 70000})
        assert too_large.status_code == 413
        assert (await start(client)).status_code == 200
        draft = await db.scalar(select(UltraFlexDraft))
        draft.session_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        assert (await client.get(URL)).status_code == 401
        deliveries.assert_not_called()


async def test_email_recovery_before_pin_requires_a_fresh_phone_check(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as new_browser:
        assert (await start(client)).status_code == 200
        original = await db.scalar(select(PublicUnderwritingIntake))
        assert await verify(client, deliveries, "sms")
        issued = await new_browser.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        assert issued.status_code == 200
        resumed = await new_browser.post(f"{URL}/resume/confirm", json={
            "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["verification"] == {"email_verified": True, "sms_verified": False}
        assert resumed.json()["stage"] == "verification" and not resumed.json()["banking_ready"]
        assert original.intake_state[service.PROGRESS_KEY]["sms_verified"] is False
        assert (await client.get(URL)).status_code == 401
        assert (await new_browser.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        assert (await db.scalar(select(PublicUnderwritingIntake))).id == original.id


async def test_legacy_draft_can_set_its_role_once(staged_app):
    app, _, _, _ = staged_app
    async with browser(app) as client:
        original = await start(client)
        assert original.json()["applicant_role"] is None
        updated = await client.patch(URL, json={
            "revision": original.json()["revision"], "applicant_role": "owner",
        })
        assert updated.status_code == 200, updated.text
        attempted_switch = await client.patch(URL, json={
            "revision": updated.json()["revision"], "applicant_role": "representative",
        })
        assert attempted_switch.status_code == 409, attempted_switch.text
        assert (await client.get(URL)).json()["applicant_role"] == "owner"


async def test_saved_ein_is_encrypted_and_only_revealed_after_protected_access(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    monkeypatch.setattr(tax_ids.secure_ssns, "_file_cipher", lambda *_args, **_kwargs: cipher)
    ein = "181234567"
    async with browser(app) as client, browser(app) as resumed_browser:
        started = await start(client)
        revision = started.json()["revision"]
        rejected = await client.patch(URL, json={"revision": revision, "tax_id": "000000000"})
        assert rejected.status_code == 422 and "000000000" not in rejected.text
        saved = await client.patch(URL, json={
            "revision": revision, "business": {"legal_name": "Synthetic LLC", "entity_type": "llc",
                "address": {"line1": "100 Test Street", "city": "Austin", "state": "TX", "zip": "78701"}},
            "business_confirmed": True, "tax_id": "18-1234567",
        })
        assert saved.status_code == 200, saved.text
        assert "tax_id" not in saved.json() and "tax_id" not in (await client.get(URL)).json()
        assert (await resumed_browser.get(URL)).status_code == 401
        draft = await db.scalar(select(UltraFlexDraft))
        intake = await db.scalar(select(PublicUnderwritingIntake))
        encrypted = await db.scalar(select(UltraFlexDraft.encrypted_tax_id))
        assert encrypted and ein.encode() not in encrypted
        assert "tax_id" not in draft.business and ein not in str(intake.intake_state)

        for channel in ("email", "sms"):
            assert "tax_id" not in await verify(client, deliveries, channel)
        assert "tax_id" not in (await client.get(URL)).json()
        pin = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert pin.status_code == 200 and pin.headers["cache-control"] == "no-store"
        assert pin.json()["tax_id"] == ein
        assert "tax_id" not in (await client.post(f"{URL}/pin", json={"pin": PIN})).json()

        recovery = await resumed_browser.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        resumed = await resumed_browser.post(f"{URL}/resume/confirm", json={
            "challenge": recovery.json()["challenge"], "code": deliveries.call_args.args[-1], "pin": PIN,
        })
        assert resumed.status_code == 200 and "tax_id" not in resumed.json()
        protected = await resumed_browser.get(URL)
        assert protected.json()["tax_id"] == ein
        assert (await client.get(URL)).status_code == 401

        revised = await resumed_browser.patch(URL, json={"revision": protected.json()["revision"],
                                                        "loan": {"amount_requested": 75000}})
        assert revised.status_code == 200 and "tax_id" not in revised.json()
        assert (await resumed_browser.get(URL)).json()["tax_id"] == ein

        draft.encrypted_tax_id = encrypted[:-1] + bytes([encrypted[-1] ^ 1])
        await db.commit()
        unavailable = await resumed_browser.get(URL)
        assert unavailable.status_code == 200 and unavailable.json()["tax_id_unavailable"] is True
        assert "tax_id" not in unavailable.json()
        assert unavailable.json()["business"]["legal_name"] == "Synthetic LLC"
        cleared = await resumed_browser.patch(URL, json={"revision": revised.json()["revision"], "tax_id": None})
        assert cleared.status_code == 200 and await db.scalar(select(UltraFlexDraft.encrypted_tax_id)) is None
        assert "tax_id" not in (await resumed_browser.get(URL)).json()


async def test_explicit_staff_resume_is_bound_to_one_saved_case(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as different, browser(app) as resumed_browser:
        assert (await start(client)).status_code == 200
        original = await db.scalar(select(UltraFlexDraft))
        assert (await different.post(f"{URL}/start", json={
            "contact": {**CONTACT, "phone": "2025550124"}, "privacy_acknowledged": True,
        })).status_code == 200
        deliveries.assert_not_called()
        request = Request({"type": "http", "headers": [], "client": ("198.51.100.4", 1234)})
        assert await service.request_staff_resume(db, request, original)
        code = deliveries.call_args.args[-1]
        challenge = deliveries.call_args.kwargs["resume_challenge"]
        resumed = await resumed_browser.post(f"{URL}/resume/confirm", json={"challenge": challenge, "code": code})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["contact"]["phone"] == "2025550104"
        assert resumed.json()["verification"] == {"email_verified": True, "sms_verified": False}


async def test_owner_invite_is_single_use_non_readable_and_bound_to_current_owner(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    app.include_router(application_routes.router, prefix="/api/v1/public/small-business-loans")
    outbox = AsyncMock(return_value=SimpleNamespace(ok=True))
    monkeypatch.setattr(authorizations.outbox, "deliver_email", outbox)
    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    monkeypatch.setattr(authorizations.secure_ssns, "_file_cipher", lambda *_args, **_kwargs: cipher)

    async def fake_start(db, intake, payload, _request, *, upload_link, source_kind, source_detail, **_kwargs):
        file = BucketFile(id=uuid4(), bucket_id=intake.bucket_id, upload_link_id=upload_link.id,
                          requested_document_id=payload.requested_document_id, file_name=payload.file_name,
                          upload_idempotency_key=payload.idempotency_key, content_type=payload.content_type,
                          size_bytes=payload.size_bytes, s3_key="synthetic/license.png", status="uploading",
                          source_kind=source_kind, source_detail=source_detail)
        db.add(file)
        await db.flush()
        return SimpleNamespace(file_id=file.id, upload_url="https://storage.example/synthetic",
                               required_headers={}, already_uploaded=False)

    async def fake_complete(db, _intake, payload, _request, **_kwargs):
        file = await db.get(BucketFile, payload.file_id)
        file.status = "uploaded"

    monkeypatch.setattr(dealer_ai_intake, "_start_upload", fake_start)
    monkeypatch.setattr(dealer_ai_intake, "_complete_upload", fake_complete)
    async with browser(app) as client, browser(app) as owner_browser:
        assert (await start(client)).status_code == 200
        await verify(client, deliveries, "email")
        await verify(client, deliveries, "sms")
        protected = await client.post(f"{URL}/pin", json={"pin": PIN})
        details = {"first_name": "Morgan", "last_name": "Lane", "ownership_percentage": 40,
                   "email": "second.owner@example.com", "phone": "2025550147"}
        saved = await client.patch(URL, json={"revision": protected.json()["revision"], "owners": [details]})
        state = saved.json()
        owner_id = state["owners"][0]["id"]
        foreign_invite = await owner_browser.post(f"{URL}/owners/{owner_id}/invite")
        assert foreign_invite.status_code == 401
        sent = await client.post(f"{URL}/owners/{owner_id}/invite")
        assert sent.status_code == 200, sent.text
        assert sent.json() == {"status": "invited"}
        message = outbox.call_args.args[1]
        assert message.to == details["email"]
        token = message.secrets[0]
        assert token in message.body_text and token not in sent.text
        opened = await owner_browser.post(f"{URL}/owner/invitation", json={"token": token})
        assert opened.status_code == 200 and opened.json()["first_name"] == details["first_name"]
        assert opened.json()["license_uploaded"] is False
        assert details["email"] not in opened.text
        owner_payload = {"token": token, "date_of_birth": "1987-07-17", "ssn": "999-81-6789",
                         "home_address": {"line1": "100 Test Street", "city": "Austin", "state": "TX", "zip": "78701"},
                         "consent": True}
        missing_license = await owner_browser.post(f"{URL}/owner/authorization", json=owner_payload)
        assert missing_license.status_code == 422 and "license" in missing_license.text
        assert "999-81-6789" not in missing_license.text
        photo = await owner_browser.post(f"{URL}/owner/license/upload-init", json={
            "token": token, "file_name": "front.png", "size_bytes": 128, "content_type": "image/png",
            "idempotency_key": str(uuid4()),
        })
        assert photo.status_code == 200, photo.text
        file_id = photo.json()["file_id"]
        file = await db.get(BucketFile, UUID(file_id))
        slot = await db.get(BucketRequestedDocument, file.requested_document_id)
        assert slot.requirement_key == application_routes.OWNER_LICENSE + owner_id
        different_slot = BucketRequestedDocument(bucket_id=file.bucket_id, name="Different owner's license",
                                                 category="identity", requirement_key=application_routes.OWNER_LICENSE + str(uuid4()))
        db.add(different_slot)
        await db.flush()
        other_file = BucketFile(id=uuid4(), bucket_id=file.bucket_id, upload_link_id=file.upload_link_id,
                                requested_document_id=different_slot.id, file_name="foreign.png", content_type="image/png",
                                size_bytes=128, s3_key="synthetic/other-license.png", status="uploading",
                                source_kind="public_form", source_detail=application_routes.SOURCE)
        db.add(other_file)
        await db.commit()
        assert (await owner_browser.post(f"{URL}/owner/license/complete", json={
            "token": token, "file_id": str(other_file.id),
        })).status_code == 404
        assert (await owner_browser.post(f"{URL}/owner/license/complete", json={"token": token, "file_id": file_id})).status_code == 200
        ready = await owner_browser.post(f"{URL}/owner/invitation", json={"token": token})
        assert ready.json()["license_uploaded"] is True
        accepted = await owner_browser.post(f"{URL}/owner/authorization", json=owner_payload)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json() == {"authorized": True}
        assert (await owner_browser.post(f"{URL}/owner/authorization", json=owner_payload)).status_code == 404
        assert (await owner_browser.post(f"{URL}/owner/license/complete", json={"token": token, "file_id": file_id})).status_code == 404
        assert (await owner_browser.get(URL)).status_code == 401
        directory = await client.get(f"{URL}/owners/authorizations")
        assert directory.json() == {"owners": [{"id": owner_id, "status": "authorized"}]}
        borrower_state = await client.get(URL)
        assert "999816789" not in borrower_state.text and "1987-07-17" not in borrower_state.text
        draft = await db.scalar(select(UltraFlexDraft))
        identity = await authorizations.identity_for(db, draft, UUID(owner_id))
        assert identity["ssn"] == "999816789"
        assert identity["home_address"] == owner_payload["home_address"]
        saved = await client.patch(URL, json={"revision": state["revision"],
                                              "owners": [{**details, "id": owner_id, "email": "changed@example.com"}]})
        assert saved.status_code == 200
        assert (await client.get(f"{URL}/owners/authorizations")).json()["owners"][0]["status"] == "not_invited"
        assert await authorizations.identity_for(db, draft, UUID(owner_id)) is None


async def test_reviewed_middesk_source_replaces_stale_fields_and_survives_address_edits(staged_app, monkeypatch):
    app, db, _, _ = staged_app
    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    monkeypatch.setattr(tax_ids, "_cipher", AsyncMock(return_value=cipher))
    snapshot = MiddeskPrefillSnapshot(
        id=uuid4(), ein_fingerprint="f" * 64, fetched_at=datetime.now(UTC), encrypted_body=b"synthetic",
        suggestions={"legal_name": "New Company, L.L.C.", "entity_type": "llc", "formation_date": "2018-06-17"},
    )
    db.add(snapshot)
    await db.commit()
    ein = "987654324"
    bind = AsyncMock(side_effect=lambda _db, lookup, number: snapshot if (lookup, number) == (snapshot.id, ein) else None)
    monkeypatch.setattr(business_source, "bind_snapshot", bind)
    old = {
        "legal_name": "Outdated Company", "dba_name": "Old DBA", "entity_type": "corporation",
        "industry_description": "Old industry", "naics_code": "123456", "website": "https://old.example.org",
        "formation_date": "2001-01-01", "start_month": 1, "start_year": 2001,
        "address": {"line1": "70 Test Street", "city": "Seattle", "state": "WA", "zip": "98101"},
        "email": "business@example.com", "phone": "2025550123",
    }
    async with browser(app) as client:
        created = (await start(client)).json()
        old_request = {"revision": created["revision"], "tax_id": ein, "business": old, "business_confirmed": True}
        previous = await client.patch(URL, json=old_request)
        assert previous.status_code == 200, previous.text
        exact_request = {**old_request, "revision": previous.json()["revision"], "prefill_id": str(snapshot.id)}
        mismatch = await client.patch(URL, json={**exact_request, "tax_id": "987654321"})
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["code"] == "ultraflex_prefill_lookup_required"
        matched = await client.patch(URL, json=exact_request)
        assert matched.status_code == 200, matched.text
        state = matched.json()
        assert state["business_prefill"]["lookup_id"] == str(snapshot.id)
        assert state["business_prefill"]["suggestions"]["legal_name"] == "New Company, L.L.C."
        assert "synthetic" not in matched.text
        assert state["business"] == {
            "legal_name": "New Company, L.L.C.", "entity_type": "llc", "formation_date": "2018-06-17",
            "address": old["address"], "email": old["email"], "phone": old["phone"],
        }
        corrected_address = {**old["address"], "line1": "71 Corrected Street"}
        edited = await client.patch(URL, json={
            "revision": state["revision"], "business": {**old, "address": corrected_address}, "business_confirmed": True,
        })
        assert edited.status_code == 200, edited.text
        resumed = (await client.get(URL)).json()
        assert resumed["business_prefill"]["lookup_id"] == str(snapshot.id)
        assert resumed["business"]["legal_name"] == "New Company, L.L.C."
        assert resumed["business"]["address"] == corrected_address
        assert "dba_name" not in resumed["business"]
        bind.assert_awaited()
        assert bind.await_count == 2  # One mismatched receipt and one accepted receipt.
        changed = await client.patch(URL, json={
            "revision": resumed["revision"], "tax_id": "987654321", "business": resumed["business"],
        })
        assert changed.status_code == 200, changed.text
        assert "business_prefill" not in changed.json()
        assert "legal_name" not in changed.json()["business"]
        assert changed.json()["business_confirmed"] is False


def test_lender_identity_rejects_substitution_and_clears_unsupported_old_fields():
    draft = SimpleNamespace(business={"confirmed": True}, middesk_prefill=SimpleNamespace(suggestions={
        "legal_name": "Original Provider LLC", "entity_type": "llc",
    }))
    submitted = SimpleNamespace(legal_name="Prior Applicant Value", dba_name=None, entity_type="llc")
    with pytest.raises(HTTPException) as error:
        business_source.require_submittable_source(draft, submitted)
    assert error.value.status_code == 409
    submitted.legal_name = "Original Provider LLC"
    assert business_source.require_submittable_source(draft, submitted) == {
        "legal_name": "Original Provider LLC", "dba_name": None, "entity_type": "llc",
        "start_month": None, "start_year": None,
    }
    draft.middesk_prefill.suggestions["legal_name"] = "A" * 51
    with pytest.raises(HTTPException) as long_name:
        business_source.require_submittable_source(draft, submitted)
    assert long_name.value.detail["code"] == "ultraflex_prefill_review_required"


@pytest.mark.parametrize("campaign", ["meta", "pmax", "search"])
async def test_campaign_is_recorded_once_at_new_draft_start_and_never_in_public_receipt(staged_app, campaign):
    from app.services.intake_source import source_for_intake
    app, db, _, deliveries = staged_app
    meta_tags = {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "video_a"}
    google_tags = {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_pmax", "utm_content": "asset_en"}
    search_tags = {**google_tags, "utm_campaign": "ultraflex_search", "utm_content": "core_en"}
    labels = {"meta": meta_tags, "pmax": google_tags, "search": search_tags}[campaign]
    other = {"meta": google_tags, "pmax": search_tags, "search": google_tags}[campaign]
    payload = {"contact": CONTACT, "privacy_acknowledged": True, "campaign_attribution": {
        **labels, "email": "unwanted@example.com", "fbclid": "do-not-save", "gclid": "drop", "wbraid": "drop", "gbraid": "drop",
    }}
    async with browser(app) as client:
        started = await client.post(f"{URL}/start", json=payload)
        assert started.status_code == 200, started.text
        assert "utm_campaign" not in started.text
        intake = await db.scalar(select(PublicUnderwritingIntake))
        assert intake.intake_state["signup_attribution"] == {"page": "/ultraflex", **labels}
        assert source_for_intake(intake, include_paid_campaign=True)["paid_campaign"] == labels
        assert "paid_campaign" not in source_for_intake(intake)
        # A repeated request carrying a different creative is an existing draft.
        repeated = await client.post(f"{URL}/start", json={**payload, "campaign_attribution": other})
        assert repeated.status_code == 200
        await db.refresh(intake)
        assert intake.intake_state["signup_attribution"] == {"page": "/ultraflex", **labels}
        # PATCH is not a route for reattribution.
        rejected = await client.patch(URL, json={"revision": repeated.json()["revision"], "campaign_attribution": labels})
        assert rejected.status_code == 422
        assert (await client.get(URL)).status_code == 200
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        deliveries.assert_not_called()


async def test_unknown_campaign_values_are_discarded_without_blocking_new_draft(staged_app):
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json={"contact": CONTACT, "privacy_acknowledged": True,
            "campaign_attribution": {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "applicant@example.com"}})
        assert response.status_code == 200, response.text
        intake = await db.scalar(select(PublicUnderwritingIntake))
        assert "signup_attribution" not in intake.intake_state
        deliveries.assert_not_called()


async def test_field_reference_never_bypasses_applicant_verification(staged_app, monkeypatch):
    from app.dealer_os import field_desk_router

    app, _, _, deliveries = staged_app
    linker = AsyncMock(return_value=True)
    monkeypatch.setattr(field_desk_router, "link_verified_visit", linker)
    body = {"handoff_id": str(uuid4()), "share_progress": True}
    async with browser(app) as client:
        assert (await client.post(f"{URL}/field-handoff", json=body)).status_code == 401
        assert (await start(client)).status_code == 200
        assert (await client.post(f"{URL}/field-handoff", json=body)).status_code == 403
        await verify(client, deliveries, "email")
        assert (await client.post(f"{URL}/field-handoff", json=body)).status_code == 403
        await verify(client, deliveries, "sms")
        assert (await client.post(f"{URL}/field-handoff", json={**body, "share_progress": False})).status_code == 422
        linker.assert_not_called()
        response = await client.post(f"{URL}/field-handoff", json=body)
        assert response.status_code == 200 and response.json() == {"linked": True}
        assert response.headers["cache-control"] == "no-store"
        linker.assert_awaited_once()
