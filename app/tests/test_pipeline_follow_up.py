"""No-network integration of the public forms, staff controls, transport and stop links."""

from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import boto3
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.client import Client
from app.models.email_marketing import MarketingDelivery
from app.models.email_message import EmailMessage
from app.models.message_send import MessageSend
from app.models.pipeline_follow_up import PipelineFollowUp as Follow
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.sms_message import SmsMessage
from app.models.user import User
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.routers import pipeline_follow_up as api
from app.routers import quidity_reviews as wc
from app.services import email_marketing, email_marketing_delivery, working_capital_alerts
from app.services import pipeline_follow_up as service
from app.services.email import ses_client
from app.services.messaging import outbox
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file
from app.tests.test_working_capital_review_queue import request, sample

ADDRESS = "owner@sample-supply.example"
START = datetime(2027, 1, 6, 15, tzinfo=UTC)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "client_followup")


@pytest.fixture
async def desk(template, tmp_path, monkeypatch):
    async with sqlite_session(template, tmp_path) as db:
        event.listen(
            db.bind.sync_engine,
            "connect",
            lambda conn, _: conn.create_function("pg_advisory_xact_lock", 1, lambda key: 0),
        )
        user = User(role=Role.SUPER_ADMIN, email="review@qc.example", clerk_id="staff")
        db.add(user)
        await db.commit()
        wc._STARTS.clear()
        monkeypatch.setattr(
            wc.quidity_published_screen, "load_published_policy", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            wc.quidity_published_screen,
            "intake_closed_without_policy",
            AsyncMock(return_value=False),
        )
        cfg = Settings(
            _env_file=None,
            app_env="production",
            ses_from_address="send@qc.example",
            primary_super_admin_email=user.email,
            email_marketing_enabled=True,
            pipeline_client_followup_enabled=True,
        )
        desk = SimpleNamespace(db=db, user=user, clock=START, cfg=cfg, ses=Mock())
        desk.ses.send_raw_email.side_effect = lambda **kw: {"MessageId": uuid4().hex}
        desk.sdk = Mock(return_value=desk.ses)
        monkeypatch.setattr(boto3, "client", desk.sdk)
        monkeypatch.setattr(
            service, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False)
        )
        monkeypatch.setattr(service, "now_utc", lambda: desk.clock)
        for module in (service, email_marketing_delivery, ses_client):
            monkeypatch.setattr(module, "get_settings", lambda: cfg)
        for module in (service.resource_assessments, email_marketing):
            monkeypatch.setattr(module, "_secret", lambda: b"only-for-the-test")
        monkeypatch.setattr(outbox, "_encrypt_body", lambda body: (body, "fernet"))
        yield desk
        wc._STARTS.clear()


async def working(desk):
    payload = sample(email="owner@sample-supply.co", business_name="R&D Supply", locale="es")
    response = await wc.receive(payload, request(), desk.db)
    assert response == await wc.receive(payload, request(), desk.db)
    return await desk.db.scalar(select(Intake))


async def playbook(desk, *, consent=True, mobile=False):
    db = desk.db
    client = Client(name="Public lead", email=ADDRESS)
    db.add(client)
    await db.flush()
    intake, _, _ = await _file(
        db,
        client=client,
        email=ADDRESS,
        source_kind="public_form",
        referral_source="capital_blueprint",
        intake_state={
            "experience_mode": "blueprint",
            "blueprint": {"mobile": mobile},
            "legal_acceptance": {"email_marketing_consent": consent},
        },
    )
    await email_marketing.enroll(
        db,
        consent=consent,
        email=ADDRESS,
        client_id=client.id,
        intake_id=intake.id,
        source="capital_blueprint",
    )
    await working_capital_alerts.queue_playbook(db, intake.id)
    await db.commit()
    return intake


async def rows(model):
    async with service.SessionLocal() as db:
        return list(await db.scalars(select(model)))


async def tick(desk, *, minutes=16, days=0):
    desk.clock += timedelta(minutes=minutes, days=days)
    await service.drain()
    await service.drain()


async def test_authenticated_drawer_and_stop_routes(desk):
    from app.routers.operator_files import router

    intake = await working(desk)
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: desk.db
    app.dependency_overrides[get_current_user] = lambda: desk.user
    path = f"/api/v1/operator-files/{intake.id}/client-follow-up"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://qc.example"
    ) as client:
        response = await client.get(path)
        assert response.status_code == 200 and response.json()["status"] == "scheduled"
        assert "no-store" in response.headers["cache-control"]
        assert len(response.json()["emails"]) == 3
        assert (await client.post(path + "/stop")).json()["status"] == "stopped"
        app.dependency_overrides[get_current_user] = lambda: User(role=Role.CLIENT)
        assert (await client.get(path)).status_code == 403
        assert (await client.post(path + "/stop")).status_code == 403
    await tick(desk)
    desk.ses.send_raw_email.assert_not_called()


async def test_contact_and_mime_end_to_end(desk):
    i = await working(desk)
    (seq,) = await rows(Follow)
    assert not await rows(MarketingDelivery)
    preview = await api.preview(i.id, desk.db, desk.user)
    assert preview["status"] == "scheduled" and len(preview["emails"]) == 3
    assert preview["reference"] == "QC-I-" + i.id.hex[:8].upper()
    assert service.stop_token(seq.id) not in str(preview)
    with pytest.raises(HTTPException) as denied:
        await api.stop(i.id, desk.db, User(role=Role.CLIENT))
    assert denied.value.status_code == 403
    await service.drain()
    desk.ses.send_raw_email.assert_not_called()
    await tick(desk)
    desk.ses.send_raw_email.assert_called_once()
    assert desk.sdk.call_args.kwargs["config"].retries["max_attempts"] == 0
    info = desk.ses.send_raw_email.call_args.kwargs
    assert info["Destinations"] == [i.email]
    assert b"List-Unsubscribe: <https://" in info["RawMessage"]["Data"]
    assert max(map(len, info["RawMessage"]["Data"].splitlines())) <= 998
    message = BytesParser(policy=policy.default).parsebytes(info["RawMessage"]["Data"])
    assert message["Reply-To"] == desk.user.email and not message["Cc"] and not message["Bcc"]
    assert message.get_content_type() == "multipart/alternative"
    assert message["Subject"].endswith(preview["reference"])
    for body in ("plain", "html"):
        value = message.get_body(preferencelist=(body,)).get_content()
        assert "https://wa.me/18623841951" in value
        assert "1951?" not in value and "?text=" not in value and "?subject=" not in value
        assert "R&D Supply" in unescape(value) and preview["reference"] in value
        assert str(i.id) not in value and "instagram.com" not in value
    assert service.stop_token(seq.id) in str(message["List-Unsubscribe"])
    assert message["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    (ledger,) = await rows(MessageSend)
    assert ledger.intake_id == i.id and ledger.status == "sent" and ledger.secrets_masked
    assert service.stop_token(seq.id) not in ledger.body_html_enc
    await tick(desk, days=1)
    assert len(await rows(MessageSend)) == 1
    await tick(desk, days=1)
    await tick(desk, days=3)
    await tick(desk, days=3)
    assert len(await rows(MessageSend)) == 3
    (seq,) = await rows(Follow)
    assert seq.status == "completed" and seq.sent_count == 3 and seq.next_at is None


@pytest.mark.parametrize(
    ("saved", "expected"),
    [("+1 (862) 384-1951", "18623841951"), ("8623841951", "18623841951"), (None, None), ("", None),
     ("+1 (202) 555-1951", "12025551951")],
)
async def test_saved_branding_keeps_only_valid_nonretired_chat_numbers(saved, expected):
    db = SimpleNamespace(scalar=AsyncMock(return_value={"blueprint_branding": {"support_phone": saved}}))
    assert await service.phone(db) == expected


async def test_sign_up_completion_uses_new_copy_not_new_sequence(desk):
    i = await playbook(desk)
    assert not await rows(MarketingDelivery)
    await tick(desk)
    assert [entry.template_key for entry in await rows(MessageSend)] == ["playbook_signup:1"]
    await working_capital_alerts.queue_playbook(desk.db, i.id, completed=True)
    await email_marketing.enroll(
        desk.db,
        consent=True,
        email=ADDRESS,
        client_id=i.client_id,
        intake_id=i.id,
        source="capital_blueprint",
    )
    await desk.db.commit()
    await tick(desk, days=2)
    assert {entry.template_key for entry in await rows(MessageSend)} == {
        "playbook_signup:1",
        "playbook_completed:2",
    }
    async with service.SessionLocal() as db:
        status = await api.stop(i.id, db, desk.user)
        assert status["status"] == "stopped" and status["sent_count"] == 2
    await tick(desk, days=4)
    assert desk.ses.send_raw_email.call_count == 2


async def test_scanners_cannot_unsubscribe_and_post_is_idempotent(desk):
    await working(desk)
    (seq,) = await rows(Follow)
    token = service.stop_token(seq.id)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_db] = lambda: desk.db
    url = api.STOP + "?token=" + token
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://qc.example"
    ) as client:
        assert (await client.get(url)).status_code == 200
        assert (await client.post(url + "x")).status_code == 404
        assert (await rows(Follow))[0].status == "scheduled"
        for _ in range(2):
            result = await client.post(url, data={"List-Unsubscribe": "One-Click"})
            assert result.status_code == 200 and result.headers["referrer-policy"] == "no-referrer"
    await tick(desk)
    assert (await rows(Follow))[0].opted_out_at
    desk.ses.send_raw_email.assert_not_called()


@pytest.mark.parametrize(
    "why",
    [
        "address",
        "reply",
        "staff",
        "consent",
        "hold",
        "internal",
        "bounce",
        "optoff",
        "mobile",
        "closed",
    ],
)
async def test_stops_before_handoff(desk, why):
    if why == "mobile":
        await playbook(desk, mobile=True)
    elif why == "optoff":
        await playbook(desk, consent=False)
    else:
        i = await working(desk)
        review = await desk.db.scalar(select(Review))
        if why == "address":
            i.email = "another@other.example"
        elif why == "internal":
            i.email = "internal@qualifiedcommercial.com"
            client = await desk.db.get(Client, i.client_id)
            client.email = i.email
            assert (
                await service.reason(desk.db, await service.load_case(desk.db, i.id))
            ).startswith("Internal and test")
        elif why == "reply":
            desk.db.add(
                EmailMessage(
                    owner_user_id=desk.user.id,
                    mailbox=desk.user.email,
                    gmail_message_id="test",
                    direction="inbound",
                    from_email=i.email,
                    received_at=START,
                )
            )
        elif why == "staff":
            review.status = "needs_information"
        elif why == "consent":
            review.consent = {**review.consent, "email": False}
        elif why == "hold":
            i.client_contact_suppressed = True
        elif why == "closed":
            i.status = "disqualified"
        elif why == "bounce":
            desk.db.add(
                MessageSend(
                    channel="email", context=service.CONTEXT, intake_id=i.id, status="bounced"
                )
            )
        await desk.db.commit()
    await tick(desk)
    desk.ses.send_raw_email.assert_not_called()


async def test_uncertain_does_not_repeat(desk):
    await working(desk)
    desk.ses.send_raw_email.side_effect = TimeoutError()
    await tick(desk)
    await tick(desk, days=4)
    assert desk.ses.send_raw_email.call_count == 1
    assert (await rows(Follow))[0].status == "attention"
    assert (await rows(MessageSend))[0].status == "uncertain"


async def test_contact_hold_after_claim_prevents_send(desk):
    i = await working(desk)
    (seq,) = await rows(Follow)
    desk.clock += timedelta(minutes=20)
    async with service.SessionLocal.begin() as db:
        attempt = await service._claim(db, seq.id, desk.clock)
    i.client_contact_suppressed = True
    await desk.db.commit()
    async with service.SessionLocal.begin() as db:
        await service._handoff(db, seq.id, *attempt)
    assert (await rows(MessageSend))[0].status == "blocked"
    desk.ses.send_raw_email.assert_not_called()


async def test_nonproduction_never_starts(desk):
    desk.cfg.app_env = "development"
    await working(desk)
    await tick(desk)
    assert not await rows(Follow)
    desk.ses.send_raw_email.assert_not_called()


async def test_staff_using_external_mailbox_does_not_receive_client_sequence(desk):
    intake = await working(desk)
    desk.db.add(User(role=Role.FIELD_REP, clerk_id="field", email=intake.email))
    await desk.db.commit()
    await tick(desk)
    assert (await rows(Follow))[0].reason.startswith("Internal and test")
    desk.ses.send_raw_email.assert_not_called()


@pytest.mark.parametrize(
    "channel,success", [("other", True), ("sms", True), ("sms", False), ("verification", True)]
)
async def test_stop_requires_a_successful_client_contact(desk, channel, success):
    intake = await working(desk)
    if channel == "other":
        desk.db.add(
            MessageSend(
                channel="email",
                context="file_updates",
                intake_id=intake.id,
                actor_user_id=desk.user.id,
                to_email="someone@else.example",
                status="sent",
                created_at=START,
            )
        )
    else:
        desk.db.add(
            SmsMessage(
                intake_id=intake.id,
                phone_e164=service.normalize_phone(intake.phone),
                portal_message_id=uuid4() if channel == "sms" else None,
                created_at=START,
                direction="outbound",
                status="sent" if success else "failed",
            )
        )
    await desk.db.commit()
    await tick(desk)
    assert desk.ses.send_raw_email.call_count == int(channel != "sms" or not success)


@pytest.mark.parametrize("stage", ["verification", "submitted", "enhanced"])
async def test_playbook_superseded_only_after_actual_submission(desk, stage):
    lead = await playbook(desk)
    await _file(
        desk.db,
        email=lead.email,
        referral_source="small_business_loans",
        created_at=service.as_utc(lead.created_at) + timedelta(minutes=1),
        intake_state={
            "experience_mode": "ultraflex_staged",
            "ultraflex_draft_progress": {"stage": stage},
        },
    )
    await desk.db.commit()
    await tick(desk)
    assert desk.ses.send_raw_email.call_count == (1 if stage == "verification" else 0)


async def test_seen_suppression_blocks_another_file(desk):
    await playbook(desk)
    (seq,) = await rows(Follow)
    await service.opt_out(desk.db, service.stop_token(seq.id))
    await playbook(desk)
    await tick(desk)
    assert {row.reason for row in await rows(Follow)} == {service.OPTOUT}
    desk.ses.send_raw_email.assert_not_called()


async def test_one_conversation_per_address_and_no_generic_welcome(desk):
    await playbook(desk)
    await playbook(desk)
    await email_marketing.enroll(desk.db, consent=True, email=ADDRESS, source="another_form")
    await desk.db.commit()
    (generic,) = await rows(MarketingDelivery)
    await email_marketing_delivery.dispatch_one(desk.db, generic.id, START + timedelta(minutes=10))
    assert (await rows(MarketingDelivery))[0].status == "blocked"
    await tick(desk)
    desk.ses.send_raw_email.assert_called_once()


async def test_recovered_crash_does_not_replay(desk):
    await working(desk)
    (seq,) = await rows(Follow)
    desk.clock += timedelta(minutes=16)
    async with service.SessionLocal.begin() as db:
        assert await service._claim(db, seq.id, desk.clock)
    await tick(desk, minutes=20)
    desk.ses.send_raw_email.assert_not_called()
    assert (await rows(Follow))[0].status == "attention"
