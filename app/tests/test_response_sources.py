"""Synthetic funding source receipts only. The OTP and email fixtures never send."""

# ruff: noqa: F811
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import func, select

from app.config import get_settings
from app.dealer_os.models import DealerBusiness
from app.dealer_os.services import handoff, prospects
from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketAIMessage, BucketUploadLink
from app.models.concierge import Conversation, ResponseEvent, ResponseLead
from app.models.dealer_prospect import DealerProspect, DealerProspectStageDefinition
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.user import User
from app.routers import application_profiles, buckets
from app.schemas.client_application import ClientApplicationPatch
from app.services.concierge import response, sources
from app.tests import test_client_application_start as client_app
from app.tests import test_ez_term_drafts as ez
from app.tests.test_client_application_start import template_database, workspace  # noqa: F401
from app.tests.test_ez_term_drafts import case  # noqa: F401
from app.tests.test_small_business_loan_requests import form
from app.tests.test_ultraflex_quick_start import BODY
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    start,
    verify,
)


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "lead_response_enabled", True)


async def _events(db):
    return (await db.scalars(select(ResponseEvent.kind).order_by(ResponseEvent.at))).all()


async def test_quick_start_challenge_is_not_a_lead_and_verification_is_not_consent(staged_app):
    app, db, _, otp = staged_app
    async with browser(app) as client:
        assert (await client.post(URL + "/start", json=BODY)).status_code == 200
        intake = (await db.scalars(select(Intake))).one()
        assert not await sources.eligible_origin(db, intake, "manual")
        requested = await client.post(
            URL + "/verification/send", json={"channel": "sms", "code_length": 4}
        )
        proof = {
            "channel": "sms",
            "challenge": requested.json()["challenge"],
            "code": otp.call_args.args[-1],
        }
        invalid = {**proof, "code": "0001" if proof["code"] != "0001" else "0002"}
        assert (await client.post(URL + "/verification/confirm", json=invalid)).status_code == 403
        assert not await db.scalar(select(ResponseLead))
        assert (await client.post(URL + "/verification/confirm", json=proof)).status_code == 200
        assert (await client.post(URL + "/verification/confirm", json=proof)).status_code == 403
        assert (await client.post(URL + "/pin", json={"pin": PIN})).status_code == 200
        lead = (await db.scalars(select(ResponseLead))).one()
        assert lead.intake_id == intake.id and lead.kind == "verified_start"
        assert (lead.due_at - lead.started_at).total_seconds() == 120
        assert await _events(db) == ["verified_start"]
        assert not await db.scalar(select(Conversation))
        assert BODY["guide_ad_metadata"]["ad_id"] in str(intake.intake_state)
        assert await sources.eligible_origin(db, intake, "manual")
        assert not await sources.eligible_origin(db, intake, "submission")
        intake.phone = "2025550199"
        assert not await sources.eligible_origin(db, intake, "verified_start")
        intake.phone = (await db.scalar(select(UltraFlexDraft))).phone
        intake.client_id = uuid4()
        assert not await sources.eligible_origin(db, intake, "verified_start")


async def test_email_first_and_disabled_legacy_reentry_do_not_double_page(staged_app, monkeypatch):
    app, db, _, otp = staged_app
    async with browser(app) as first, browser(app) as returning:
        assert (await start(first)).status_code == 200
        monkeypatch.setattr(get_settings(), "lead_response_enabled", False)
        await verify(first, otp, "email")
        monkeypatch.setattr(get_settings(), "lead_response_enabled", True)
        challenge = await returning.post(URL + "/resume", json={"email": CONTACT["email"]})
        resumed = await returning.post(
            URL + "/resume/confirm",
            json={
                "challenge": challenge.json()["challenge"],
                "code": otp.call_args.args[-1],
            },
        )
        assert resumed.status_code == 200
        assert not await db.scalar(select(ResponseLead))
        intake = (await db.scalars(select(Intake))).one()
        assert await sources.eligible_origin(db, intake, "verified_start")
        intake.email = "other@example.com"
        assert not await sources.eligible_origin(db, intake, "verified_start")


async def test_verified_ez_stays_private_until_real_submission(case):
    app, db, send = case
    async with ez.browser(app) as client:
        opened = await ez.confirm(client, await ez.issue(client, send))
        saved = await client.post(
            ez.URL + "/save", json={**ez.version(opened), "answers": ez.STEPS}
        )
        request = {
            "program_key": "small_business_ez_term",
            "requested_amount": 75000,
            "industry_description": "Dental",
            **ez.CONTACT,
            "locale": "en",
            "idempotency_key": opened["key"],
            "email_consent": True,
            "ez_draft": {**ez.version(opened), **saved.json()},
            "source_path": "/small-business-loans/ez-term-loan",
        }
        endpoint = ez.ROOT + "/reviews"
        assert (
            await client.post(endpoint, json={**request, "email": "other@example.com"})
        ).status_code == 409
        assert not await db.scalar(select(ResponseLead))
        result = await client.post(endpoint, json=request)
        assert result.status_code == 201
        assert (await client.post(endpoint, json=request)).json() == result.json()
        lead = await db.get(ResponseLead, UUID(result.json()["reference"]))
        assert lead and lead.submitted_at and lead.kind == "submission"
        assert await _events(db) == ["submission"]
        assert not await db.scalar(select(Conversation))


@pytest.mark.parametrize("program", ["small_business_ez_term", "small_business_jumbo_term"])
async def test_direct_funding_request_is_a_review_only_after_final_receipt(case, program):
    app, db, send = case
    payload = form(program_key=program, requested_amount=75000, sms_consent=False).model_dump(
        mode="json"
    )
    endpoint = ez.ROOT + "/reviews"
    async with ez.browser(app) as client:
        for invalid in ({"email_consent": False}, {"idempotency_key": None}):
            assert (await client.post(endpoint, json={**payload, **invalid})).status_code == 422
        assert not await db.scalar(select(ResponseLead))
        result = await client.post(endpoint, json=payload)
        assert result.status_code == 201
        assert (await client.post(endpoint, json=payload)).json() == result.json()
        assert (
            await client.post(endpoint, json={**payload, "email": "another@example.com"})
        ).status_code == 409
    send.assert_not_awaited()
    intake = await db.get(Intake, UUID(result.json()["reference"]))
    assert intake.intake_state["legal_acceptance"]["sms"] is False
    assert not await db.scalar(select(Conversation))
    assert await _events(db) == ["submission"]
    assert not await sources.eligible_origin(db, intake, "verified_start")
    assert await sources.eligible_origin(db, intake, "submission")
    original = intake.intake_state
    for missing in ("small_business_request_hash", "legal_acceptance"):
        intake.intake_state = {key: value for key, value in original.items() if key != missing}
        assert not await sources.eligible_origin(db, intake, "manual")
    intake.intake_state = original
    profile = await db.scalar(
        select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id)
    )
    profile.primary_bucket_id = uuid4()
    await db.flush()
    assert not await sources.eligible_origin(db, intake, "submission")
    profile.primary_bucket_id = intake.bucket_id
    receipt = await db.scalar(
        select(Activity).where(Activity.kind == "small_business_loan.requested")
    )
    receipt.payload = {**receipt.payload, "intake_id": str(uuid4())}
    await db.flush()
    assert not await sources.eligible_origin(db, intake, "submission")


async def test_signed_in_start_and_portal_bind_only_to_authenticated_file(workspace):
    api, db = workspace.api, workspace.db
    body = client_app.application()
    opened = await api.post(client_app.URL + "/start", json=body)
    assert opened.status_code == 201
    intake = await db.get(Intake, UUID(opened.json()["intake_id"]))
    assert await sources.eligible_origin(db, intake, "verified_start")
    assert (await api.post(client_app.URL + "/start", json=body)).json()["created"] is False
    assert await _events(db) == ["verified_start"]
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
    link.can_use_ai_chat = True
    message = BucketAIMessage(
        bucket_id=link.bucket_id,
        upload_link_id=link.id,
        audience="uploader",
        role="user",
        sender_kind="client",
        content="Private synthetic portal message",
    )
    db.add(message)
    await db.flush()
    message.upload_link_id = uuid4()
    await sources.portal_inbound(db, message, link=link)
    message.upload_link_id = link.id
    message.sender_kind = "operator"
    await sources.portal_inbound(db, message, link=link)
    assert await _events(db) == ["verified_start"]
    message.sender_kind = "client"
    # Lifecycle closure prevents fresh proactive leads but never silences
    # a borrower writing through the existing authenticated channel.
    intake.outcome_status = "closed"
    await db.flush()
    assert not await sources.eligible_origin(db, intake, "manual")
    assert not await sources.eligible_origin(db, intake, "verified_start")
    await sources.portal_inbound(db, message, link=link)
    await sources.portal_inbound(db, message, link=link)
    assert await _events(db) == ["verified_start", "inbound"]
    assert await db.scalar(select(func.count()).select_from(ResponseLead)) == 1
    assert all(
        message.content not in event.dedupe
        for event in (await db.scalars(select(ResponseEvent))).all()
    )


async def test_pin_room_inbound_and_submission_do_not_reset_existing_clock(workspace, monkeypatch):
    api, db = workspace.api, workspace.db
    request = Request({"type": "http", "headers": [], "client": ("198.51.100.14", 1234)})
    result = await api.post(client_app.URL + "/start", json=client_app.application())
    intake = await db.get(Intake, UUID(result.json()["intake_id"]))
    lead = await db.get(ResponseLead, intake.id)
    deadline = lead.due_at
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
    link.can_use_ai_chat = True
    buckets.engagement.pause(link)
    await db.commit()
    monkeypatch.setattr(
        buckets, "create_chat_reply", AsyncMock(side_effect=AssertionError("Unexpected AI call"))
    )
    message = buckets.BucketAIChatMessageCreate(
        passcode="827359", message="Quiero hablar con una persona"
    )
    with pytest.raises(HTTPException) as denied:
        await buckets.request_ai_chat(link.token, message, request, db)
    assert denied.value.status_code == 403
    assert await _events(db) == ["verified_start"]
    message.passcode = client_app.PIN
    await buckets.request_ai_chat(link.token, message, request, db)
    assert await _events(db) == ["verified_start", "inbound"]
    details = ClientApplicationPatch(
        passcode=client_app.PIN, loan_purpose="Equipment", funding_need="working_capital"
    )
    await application_profiles.public_room_update_application(link.token, details, request, db)
    assert await _events(db) == ["verified_start", "inbound"]
    details.submit = True
    await application_profiles.public_room_update_application(link.token, details, request, db)
    await db.refresh(lead)
    assert lead.submitted_at and lead.due_at == deadline
    assert await _events(db) == ["verified_start", "inbound", "submission"]


async def test_field_desk_explicit_handoff_is_atomic_and_never_imports_the_portfolio(staged_app):
    _, db, _, _ = staged_app
    user = User(name="Test Staff", email="staff@example.com", role=Role.SUPER_ADMIN)
    dealer = DealerBusiness(name="Example Motors", email="owner@example.com", phone="2025550144")
    db.add_all([user, dealer])
    await db.commit()
    assert not await db.scalar(select(ResponseLead))
    request = Request({"type": "http", "headers": [], "client": ("198.51.100.4", 1234)})
    intake_id = await handoff.start_handoff(db, dealer, user, request)
    assert await handoff.start_handoff(db, dealer, user, request) == intake_id
    assert (await db.get(ResponseLead, intake_id)).kind == "referral"
    assert await _events(db) == ["referral"]
    await db.rollback()
    assert not await db.scalar(select(ResponseLead))
    assert not await db.scalar(select(Intake))


async def test_explicit_prospect_conversion_and_untrusted_source_tags(staged_app):
    app, db, _, _ = staged_app
    async with browser(app) as client:
        assert (await start(client)).status_code == 200
    intake = (await db.scalars(select(Intake))).one()
    intake.source_kind = "dealer_prospect"
    actor = User(name="Test Rep", email="rep@example.com", role=Role.FIELD_REP)
    current = DealerProspectStageDefinition(key="new", label="New")
    db.add_all([actor, current, DealerProspectStageDefinition(key="converted", label="Converted")])
    await db.flush()
    prospect = DealerProspect(
        company_id=uuid4(),
        primary_contact_id=uuid4(),
        stage_definition_id=current.id,
        owner_user_id=actor.id,
        email_normalized=intake.email,
        phone_normalized="+1" + intake.phone,
        dealer_name_normalized="test dealer",
    )
    db.add(prospect)
    assert not await response.ingest(db, intake, kind="referral")
    await prospects.complete_conversion(db, actor, prospect, intake, event_kind="ai_intake_linked")
    assert await _events(db) == ["referral"]
    assert await sources.eligible_origin(db, intake, "manual")
    assert (await db.get(ResponseLead, intake.id)).kind == "referral"
    profile = await db.scalar(
        select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id)
    )
    for status in ("closed_lost", "closed_won", "denied"):
        profile.underwriting_status = status
        await db.flush()
        assert not await sources.eligible_origin(db, intake, "referral")
        assert not await sources.eligible_origin(db, intake, "manual")
