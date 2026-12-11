"""Stale public notices cannot silently become live applications; synthetic data only."""

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuidityDeliveryEvent, QuiditySubmission
from app.routers import small_business_loans as loans
from app.services import quidity_client as client
from app.tests import test_quidity_submissions as helpers
from app.tests.test_small_business_catalog_seed import migrate

database, db = helpers.database, helpers.db
MODELS = (
    Client,
    Bucket,
    PublicUnderwritingIntake,
    ApplicationProfile,
    QuiditySubmission,
    Activity,
    QuidityDeliveryEvent,
)


def server(monkeypatch, environment):
    monkeypatch.setattr(
        client,
        "get_settings",
        lambda: SimpleNamespace(
            quidity_flex_api_key=f"qd_{'live' if environment == 'live' else 'test'}_synthetic_environment_guard",
            quidity_partner_base_url=client.LIVE_URL
            if environment == "live"
            else client.SANDBOX_URL,
        ),
    )


def form(marker, *, primary="small_business_fast_working_capital"):
    payload = helpers.public_form()
    if marker is not None:
        payload["quidity_environment"] = marker
    if primary != loans.QUIDITY_PROGRAM:
        payload["program_key"] = primary
        payload["program_keys"] = [primary, loans.QUIDITY_PROGRAM]
    return payload


@pytest.mark.parametrize(
    "environment,marker", [("live", None), ("live", "sandbox"), ("sandbox", "live")]
)
@pytest.mark.parametrize("primary", [loans.QUIDITY_PROGRAM, "small_business_ez_term"])
async def test_stale_notice_rejected_before_any_database_or_provider_side_effect(
    db, monkeypatch, environment, marker, primary
):
    server(monkeypatch, environment)
    app = helpers.public_app(db, monkeypatch)
    enqueue, send, provision = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(loans.quidity_submissions, "enqueue", enqueue)
    monkeypatch.setattr(client, "create_application", send)
    monkeypatch.setattr(loans.application_profiles, "provision_profile_for_intake", provision)
    assert not db.in_transaction()
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post(
            "/public/small-business-loans/reviews", json=form(marker, primary=primary)
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "quidity_environment_mismatch"
    assert "Reload" in response.json()["detail"]["message"]
    assert response.headers["cache-control"] == "no-store"
    assert "123456789" not in response.text and "123-45-6789" not in response.text
    assert not db.in_transaction() and not loans._STARTS
    enqueue.assert_not_awaited()
    send.assert_not_awaited()
    provision.assert_not_awaited()
    for model in MODELS:
        assert await db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize(
    "environment,marker", [("sandbox", None), ("sandbox", "sandbox"), ("live", "live")]
)
async def test_matching_notice_submits_once_to_the_saved_environment(
    db, monkeypatch, environment, marker
):
    await db.run_sync(migrate)
    await db.commit()
    server(monkeypatch, environment)
    app = helpers.public_app(db, monkeypatch)
    result = helpers.accepted("QD-SYNTHETIC" if environment == "live" else "QDS-SYNTHETIC")
    result["data"]["environment"] = environment
    send = AsyncMock(return_value=result)
    monkeypatch.setattr(client, "create_application", send)
    payload = form(marker)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
        assert response.status_code == 201, response.text
        replay = await browser.post("/public/small-business-loans/reviews", json=payload)
        assert replay.status_code == 201 and replay.json() == response.json()
    assert send.await_count == 1 and send.await_args.args[2] == environment
    assert "quidity_environment" not in send.await_args.args[0]
    saved = await db.scalar(select(QuiditySubmission))
    assert saved.environment == environment and saved.status == "submitted"
    intake = await db.scalar(select(PublicUnderwritingIntake))
    assert "quidity_environment" not in intake.intake_state["small_business_loan_facts"]


@pytest.mark.parametrize("marker", [None, "sandbox"])
async def test_existing_sandbox_receipt_does_not_bypass_live_notice_guard(db, monkeypatch, marker):
    await db.run_sync(migrate)
    await db.commit()
    server(monkeypatch, "sandbox")
    app = helpers.public_app(db, monkeypatch)
    send = AsyncMock(return_value=helpers.accepted())
    monkeypatch.setattr(client, "create_application", send)
    payload = form(marker)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
        assert response.status_code == 201
        saved = await db.scalar(select(QuiditySubmission))
        original = saved.payload_hash, saved.reference_id, saved.environment, saved.attempts
        server(monkeypatch, "live")
        stale = await browser.post("/public/small-business-loans/reviews", json=payload)
        assert stale.status_code == 409
    await db.refresh(saved)
    assert (saved.payload_hash, saved.reference_id, saved.environment, saved.attempts) == original
    assert send.await_count == 1
    assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1


@pytest.mark.parametrize("marker", [None, "sandbox", "live"])
async def test_non_flex_is_unaffected_on_a_live_server(db, monkeypatch, marker):
    await db.run_sync(migrate)
    await db.commit()
    server(monkeypatch, "live")
    app = helpers.public_app(db, monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(client, "create_application", send)
    payload = helpers.public_form("small_business_jumbo_term")
    if marker is not None:
        payload["quidity_environment"] = marker
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
    assert response.status_code == 201 and response.json()["quidity_submission"] is None
    send.assert_not_awaited()
    assert await db.scalar(select(func.count()).select_from(QuiditySubmission)) == 0


async def test_disabled_nested_form_retains_503_without_writes(db, monkeypatch):
    server(monkeypatch, "live")
    app = helpers.public_app(db, monkeypatch, enabled=False)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=form(None))
    assert response.status_code == 503 and not db.in_transaction()


async def test_invalid_marker_validation_is_redacted_and_has_no_side_effect(db, monkeypatch):
    app = helpers.public_app(db, monkeypatch)
    payload = form("123-45-6789")
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
    assert response.status_code == 422 and "123-45-6789" not in response.text
    assert '"input"' not in response.text and not db.in_transaction()


def test_transport_marker_preserves_legacy_fingerprints(monkeypatch):
    monkeypatch.setattr(loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=True))
    for payload in (helpers.public_form(), helpers.public_form("small_business_jumbo_term")):
        baseline = loans._request_values(loans.LoanReviewRequest.model_validate(payload))
        for marker in (None, "sandbox", "live"):
            changed = {**copy.deepcopy(payload), "quidity_environment": marker}
            assert (
                loans._request_values(loans.LoanReviewRequest.model_validate(changed)) == baseline
            )
