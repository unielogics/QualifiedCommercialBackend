"""Synthetic identity checks at public loan boundaries. No lender or delivery calls."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select

from app.db import get_db
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import quidity_reviews, small_business_loans
from app.schemas.ultraflex_draft import SaveDraft
from app.services import ultraflex_owner_authorizations as authorization
from app.services import ultraflex_sessions as sessions
from app.services.ultraflex_progress import saved_steps
from app.tests.test_quidity_submissions import public_form
from app.tests.test_ultraflex_progress import START
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)

INVALID_PAIR = {"first_name": "UltraFlex", "last_name": "applicant"}


async def test_public_reviews_and_final_applications_reject_labels_before_any_processing(monkeypatch):
    app = FastAPI()
    app.include_router(small_business_loans.router)
    app.include_router(quidity_reviews.public)
    monkeypatch.setattr(small_business_loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=True))
    db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: db
    review = public_form("small_business_ez_term")
    review["full_name"] = "UltraFlex applicant"
    working = {**review, "annual_revenue": 120000, "monthly_revenue": 10000,
               "years_in_business": 3, "average_daily_balance": 6000}
    del working["program_key"]
    loans = "/public/small-business-loans"
    async with AsyncClient(transport=ASGITransport(app), base_url="https://test") as client:
        for url, payload in [(loans + "/reviews", review), ("/public/working-capital/reviews", working)]:
            result = await client.post(url, json=payload)
            assert result.status_code == 422 and "personal name" in result.text
            assert "no-store" in result.headers["Cache-Control"]
            assert "UltraFlex applicant" not in result.text and "input" not in result.text

        for key in ("owners", "contact"):
            payload = public_form()
            capture = payload["quidity_application"]
            person = capture["owners"][0] if key == "owners" else capture["contact"]
            person.update(INVALID_PAIR)
            final = {"application": capture, "owner_ids": [str(uuid4())], "revision": 1,
                     "quidity_environment": "sandbox", "credit_consent": True, "quidity_consent": True}
            for path, body in [("/reviews", payload), ("/draft/submit", final)]:
                result = await client.post(loans + path, json=body)
                assert result.status_code == 422 and "first and last names" in result.text
                assert "input" not in result.text and "123-45-6789" not in result.text
    assert not db.mock_calls


def test_autosave_accepts_partial_roster_and_diverse_names_but_not_provided_labels():
    saved = SaveDraft.model_validate({
        "revision": 1, "owners": [{}, {"first_name": "李"}, {"first_name": "Jo", "last_name": "O’Connor"}],
        "applicant": {"first_name": "María José", "last_name": "Del Río", "role": "owner", "confirm_contact": True},
    })
    assert saved.owners[1].first_name == "李" and saved.owners[1].last_name is None
    assert saved.applicant.first_name == "María José"
    for fields in (
        {"applicant": {**INVALID_PAIR, "role": "representative", "confirm_contact": True}},
        {"owners": [INVALID_PAIR]},
        {"owners": [{"first_name": "UltraFlex"}]},
        {"contact": {**CONTACT, "full_name": "UltraFlex applicant"}},
    ):
        with pytest.raises(ValidationError, match="name"):
            SaveDraft.model_validate({"revision": 1, **fields})


async def test_old_placeholder_draft_restores_for_correction_without_owner_permissions(staged_app, monkeypatch):  # noqa: F811
    app, db, _, deliveries = staged_app
    email = AsyncMock()
    monkeypatch.setattr(authorization.outbox, "deliver_email", email)
    async with browser(app) as client:
        bad_start = {"contact": {**CONTACT, "full_name": "UltraFlex applicant"}, "privacy_acknowledged": True}
        assert (await client.post(URL + "/start", json=bad_start)).status_code == 422
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 0

        initial = await client.post(URL + "/start", json=START)
        assert initial.status_code == 200 and initial.json()["contact"]["full_name"] is None
        await verify(client, deliveries, "sms", code_length=4)
        pin = await client.post(URL + "/pin", json={"pin": PIN})
        assert pin.status_code == 200
        draft = await db.scalar(select(UltraFlexDraft))
        intake = await db.scalar(select(PublicUnderwritingIntake))
        owner = {**INVALID_PAIR, "id": str(uuid4()), "ownership_percentage": 100,
                 "phone": "2025550147", "email": "owner@example.com"}
        draft.full_name = "UltraFlex applicant"
        draft.applicant_role = "representative"
        draft.verification = {**draft.verification, "applicant": INVALID_PAIR}
        sessions.set_banking_result(draft, "review_needed", complete=True)
        draft.owners = [deepcopy(owner)]
        await db.commit()

        state = (await client.get(URL)).json()
        assert "applicant" not in state and state["contact"]["full_name"] is None
        assert state["applicant_role"] == "representative"
        assert state["owners"] == [{k: v for k, v in owner.items() if k not in INVALID_PAIR}]
        assert draft.owners == [owner]
        milestones = saved_steps(draft, intake.intake_state)
        assert "contact" in milestones and "applicant" not in milestones and "owners" not in milestones
        invitation = f"{URL}/owners/{owner['id']}/invite"
        assert (await client.post(invitation)).status_code == 409
        correction = {"first_name": "María José", "last_name": "Del Río",
                      "role": "representative", "confirm_contact": True}
        result = await client.patch(URL, json={"revision": state["revision"], "applicant": correction})
        assert result.status_code == 200
        assert (await client.post(invitation)).status_code == 422
        email.assert_not_awaited()
        stale = SimpleNamespace(consent_version=authorization.CONSENT_VERSION,
                                owner_fingerprint=authorization._fingerprint(draft, owner))
        assert not authorization._active(draft, owner, stale)
        valid = {**owner, "first_name": "Li", "last_name": "Wu"}
        result = await client.patch(URL, json={"revision": result.json()["revision"], "owners": [valid]})
        assert result.status_code == 200 and result.json()["owners"][0]["id"] == owner["id"]
        assert {"applicant", "owners"} <= set(saved_steps(draft, intake.intake_state))
        assert intake.full_name == "María José Del Río"
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
