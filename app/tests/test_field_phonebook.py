"""In-process Field Desk integration. Never contact a provider."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import func, select

from app.dealer_os.services import client_room
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketRequestedDocument, BucketUploadLink
from app.models.notification import Notification
from app.services import field_room, field_updates
from app.services.intake_source import source_for_intake
from app.tests.test_field_desk_handoff import (
    ROOT,
    DealerRepContact,
    PublicUnderwritingIntake,
    database,  # noqa: F401
    payload,
    routes,
    setup,  # noqa: F401
)

BOOK = "/dealer-os/field-desk/contacts"
PERSON = {
    "name": "Avery Reed",
    "company": "Fixture Workshop",
    "phone": "2025550147",
    "city": "Newark",
    "permission_to_record": True,
}


async def test_directory_duplicate_scope_and_app_from_contact(setup):  # noqa: F811
    client, db, actor, rep, other, _ = setup
    assert (
        await client.post(BOOK, json={**PERSON, "permission_to_record": False})
    ).status_code == 422
    first = await client.post(BOOK, json=PERSON)
    assert first.status_code == 200, first.text
    person = first.json()
    assert person["created_at"] and person["city"] == "Newark"
    assert (await client.post(BOOK, json=PERSON)).json()["id"] == person["id"]
    assert (await client.get(BOOK + "?q=Newark")).json()["items"] == [person]
    assert (await client.get(BOOK + "/" + person["id"])).json()["files"] == []
    form = payload(contact_id=person["id"])
    visit = (await client.post(ROOT, json=form)).json()
    assert visit["contact_id"] == person["id"] and visit["city"] == "Newark"
    assert (await client.post(ROOT, json=form)).json()["id"] == visit["id"]
    assert (await client.get(ROOT, params={"contact_id": person["id"]})).json()["items"] == [visit]
    assert await db.scalar(select(func.count()).select_from(DealerRepContact)) == 1
    assert (await db.scalar(select(DealerRepContact))).sms_transactional_consented_at is None
    actor[0] = other
    assert not (await client.get(BOOK)).json()["items"]
    assert (await client.get(BOOK + "/" + person["id"])).status_code == 404
    await db.refresh(other)
    assert (await client.post(ROOT, json=payload(contact_id=person["id"]))).status_code == 404


async def test_ez_room_submission_delivery_and_notifications(setup, monkeypatch):  # noqa: F811
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers import small_business_loans as loans
    from app.services import ez_term_drafts as drafts
    from app.services import ultraflex_sessions
    from app.tests.test_ez_term_drafts import CONTACT, STEPS, URL, browser, confirm, issue, version
    from app.tests.test_ez_term_drafts import ROOT as PUBLIC
    from app.tests.test_small_business_loan_requests import migrate

    client, db, actor, rep, other, settings = setup
    await db.run_sync(migrate)
    loans._STARTS.clear()
    app = client._transport.app
    app.include_router(loans.router, prefix="/api/v1")
    monkeypatch.setattr(ultraflex_sessions, "get_settings", lambda: settings)
    monkeypatch.setattr(drafts, "get_settings", lambda: settings)
    monkeypatch.setattr(drafts, "_secret", lambda: b"synthetic-draft-secret")
    monkeypatch.setattr(drafts.verification, "_secret", lambda: b"synthetic-code-secret")
    monkeypatch.setattr(drafts.verification, "reserve_rate", AsyncMock())
    monkeypatch.setattr(
        drafts, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False)
    )
    outbox = AsyncMock(return_value=SimpleNamespace(ok=True))
    monkeypatch.setattr(drafts.outbox, "deliver_email", outbox)
    monkeypatch.setattr(client_room, "_encrypt_fernet", lambda _pin: "test-only")
    monkeypatch.setattr(
        client_room,
        "room_url",
        lambda token: "https://app.qualifiedcommercial.com/buckets/request/" + token,
    )
    sms = AsyncMock(return_value=SimpleNamespace(ok=True))
    monkeypatch.setattr(field_room, "send_sms_checked", sms)
    visit = (
        await client.post(
            ROOT,
            json=payload(
                program_key=routes.EZ_TERM,
                phone=CONTACT["phone"],
                contact_name=CONTACT["full_name"],
                business_name=CONTACT["business_name"],
                city="Trenton",
            ),
        )
    ).json()
    assert visit["city"] == "Trenton" and visit["submitted_at"] is None
    async with browser(app) as applicant:
        issued = await confirm(applicant, await issue(applicant, outbox))
        saved = await applicant.post(URL + "/save", json={**version(issued), "answers": STEPS})
        assert saved.status_code == 200
        body = {
            "program_key": routes.EZ_TERM,
            "requested_amount": 75000,
            **CONTACT,
            "locale": "en",
            "idempotency_key": issued["key"],
            "ez_draft": {"scope": issued["scope"], "revision": 1},
            "industry_description": "Dental",
            "email_consent": True,
            "field_handoff_id": visit["id"],
            "field_share_progress": True,
            "field_room_pin": "492618",
        }
        endpoint = PUBLIC + "/reviews"
        assert (await applicant.post(endpoint, json=body)).status_code == 422
        body["sms_consent"] = True
        receipt = await applicant.post(endpoint, json=body)
        assert receipt.status_code == 201, receipt.text
        assert (await applicant.post(endpoint, json=body)).json() == receipt.json()
    intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
    profile = (await db.scalars(select(ApplicationProfile))).one()
    link = (await db.scalars(select(BucketUploadLink))).one()
    assert intake.id == profile.intake_id and intake.bucket_id == link.bucket_id
    assert intake.bucket_upload_link_id == link.id and client_room.verify_passcode(
        "492618", link.passcode_hash
    )
    from datetime import UTC

    from starlette.requests import Request

    from app.models.user import Role
    from app.routers import operator_files
    from app.routers.application_profiles import _public_application_room
    from app.routers.buckets import _request_room_kind

    assert await _request_room_kind(db, link.bucket_id, profile) == "application"
    files = await operator_files._intake_rows(SimpleNamespace(role=Role.SUPER_ADMIN), db)
    assert (
        len(files) == 1
        and files[0].intake_id == intake.id
        and files[0].field_assist["rep_name"] == rep.name
    )
    assert profile.primary_bucket_id == link.bucket_id
    link.expires_at = link.expires_at.replace(tzinfo=UTC)
    assert await _public_application_room(
        db,
        link.token,
        "492618",
        Request({"type": "http", "headers": [], "client": ("127.0.0.1", 8000)}),
    ) == (link, profile)
    assert "492618" not in str(intake.intake_state) + receipt.text
    assert (
        len(
            (
                await db.scalars(
                    select(BucketRequestedDocument).where(
                        BucketRequestedDocument.requirement_key.in_(
                            ("field_bank", "field_identity")
                        )
                    )
                )
            ).all()
        )
        == 2
    )
    assert (
        source_for_intake(intake, include_paid_campaign=True)["field_assist"]["rep_name"]
        == rep.name
    )
    assert "field_assist" not in source_for_intake(intake)
    await field_updates.sync_batch(db)
    await field_updates.sync_batch(db)
    notes = (
        await db.scalars(select(Notification).where(Notification.event_type == "field.application"))
    ).all()
    assert len(notes) == 2 and all(
        note.recipient_user_id == rep.id and note.channels == ["in_app"] for note in notes
    )
    assert {n.body for n in notes} == {"Submitted for review", "Document room text requested"}
    assert notes[0].deep_link == "/applications/field/" + visit["id"]
    from datetime import timedelta

    start = intake.created_at.replace(tzinfo=UTC, hour=0, minute=0, second=0, microsecond=0)
    today = (
        await client.get(
            ROOT,
            params={"start": start.isoformat(), "end": (start + timedelta(days=1)).isoformat()},
        )
    ).json()
    assert len(today["items"]) == 1 and today["items"][0]["room_text"] == "requested"
    assert (
        await client.get(
            ROOT,
            params={"start": (start - timedelta(days=1)).isoformat(), "end": start.isoformat()},
        )
    ).json()["items"] == []
    assert link.token not in str(today)
    sms.assert_not_called()
    url = ROOT + "/" + visit["id"] + "/room-text"
    await db.refresh(other)
    actor[0] = other
    assert (await client.post(url)).status_code == 404
    await db.refresh(rep)
    actor[0] = rep
    person = await db.scalar(select(DealerRepContact))
    person.sms_opted_out_at = start
    await db.commit()
    assert (await client.post(url)).status_code == 409
    await db.refresh(rep)
    await db.refresh(person)
    await db.refresh(link)
    link.expires_at = link.expires_at.replace(tzinfo=UTC)
    person.sms_opted_out_at = None
    await db.commit()
    result = await client.post(url)
    assert result.json() == {"status": "sent"}, result.text
    assert (await client.post(url)).status_code == 409
    sms.assert_awaited_once()
    assert "492618" not in sms.await_args.kwargs["body"]
    assert (
        "tab=documents" in sms.await_args.kwargs["body"]
        and "https:" not in sms.await_args.kwargs["ledger_body"]
    )


def test_quidity_acknowledgment_required():
    intake = SimpleNamespace(archived_at=None, delete_requested_at=None, intake_state={})
    delivery = SimpleNamespace(environment="live", status="sending", reference_id=None)
    assert field_updates.milestone(intake, delivery)[0] == "Submitting to Quidity"
    delivery.status = "submitted"
    assert field_updates.milestone(intake, delivery)[0] != "Received by Quidity"
    delivery.reference_id = str(uuid4())
    assert field_updates.milestone(intake, delivery)[0] == "Received by Quidity"
    delivery.environment = "sandbox"
    assert field_updates.milestone(intake, delivery)[0] != "Received by Quidity"


async def test_application_links_are_independent_scoped_and_once(setup, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime

    from app.services import field_links

    client, db, actor, rep, other, _ = setup
    sms = AsyncMock(return_value=SimpleNamespace(ok=True))
    mail = AsyncMock(return_value=SimpleNamespace(ok=True))
    monkeypatch.setattr(field_links, "send_sms_checked", sms)
    monkeypatch.setattr(field_links.outbox, "deliver_email", mail)
    suppressed = AsyncMock(return_value=None)
    monkeypatch.setattr(field_links, "is_suppressed", suppressed)
    row = (await client.post(ROOT, json=payload())).json()
    route = ROOT + "/" + row["id"] + "/delivery"
    data = (await client.get(route)).json()
    assert [c["status"] for c in data["channels"]] == ["available", "available"], data
    assert "avery@" not in str(data)
    body = {"channel": "sms", "applicant_opt_in": True, "disclosure_version": data["version"]}
    for invalid in ({"applicant_opt_in": False}, {"to": "123"}, {"disclosure_version": "old"}):
        await db.refresh(rep)
        assert (await client.post(route, json={**body, **invalid})).status_code == 422
    await db.refresh(other)
    actor[0] = other
    assert (await client.post(route, json=body)).status_code == 404
    await db.refresh(rep)
    actor[0] = rep
    contact = await db.scalar(select(DealerRepContact))
    contact.sms_opted_out_at = datetime.now(UTC)
    await db.commit()
    assert (await client.post(route, json=body)).status_code == 409
    await db.refresh(rep)
    suppressed.return_value = True
    assert (await client.post(route, json={**body, "channel": "email"})).status_code == 409
    mail.assert_not_called()
    sms.assert_not_called()
    suppressed.return_value = None
    await db.refresh(rep)
    await db.refresh(contact)
    contact.sms_opted_out_at = None
    await db.commit()
    for channel in ("sms", "email"):
        for _ in range(2):
            result = await client.post(route, json={**body, "channel": channel})
            assert result.json() == {"status": "accepted"}, result.text
    sms.assert_awaited_once()
    mail.assert_awaited_once()
    assert row["application_url"] in sms.await_args.kwargs["body"]
    assert "https:" not in sms.await_args.kwargs["ledger_body"]
    assert row["application_url"] in mail.await_args.args[1].body_text
    assert mail.await_args.args[1].to == "avery@example.com"
    assert contact.sms_transactional_consented_at is None
    assert not (await client.get(ROOT + "/" + row["id"])).json()["linked"]
    assert not await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake))
