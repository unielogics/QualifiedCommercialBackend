"""Fictional UltraFlex walkthrough. No messaging service, model or live records."""

import asyncio
import os
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.dealer_os.models import (
    DealerApplicationContact,
    DealerBusiness,
    DealerRepCompany,
    DealerRepContact,
)
from app.models.client import Client
from app.models.concierge import Conversation, DraftSuggestion, Event
from app.models.dealer_prospect import DealerProspect
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.routers import concierge
from app.services import ultraflex_sessions as sessions
from app.services import ultraflex_verification
from app.services.concierge import draft_suggestion as service
from app.services.concierge import state
from app.services.concierge.channels import BUSINESS_LINE
from app.services.concierge.whatsapp_context import WhatsAppContext
from app.services.file_clients import NO_DIRECT_CONTACT
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import (
    BUSINESS,
    HELP,
    PIN,
    START,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)
from app.tests.test_concierge_postgres import socket_dir as socket_dir

PHONE = "+12025550104"
OTHER = "+12025550199"
PATH = HELP + "/draft-suggestion"


def request_data(**overrides):
    now = datetime.now(UTC)
    return {
        "phone_e164": PHONE,
        "purpose": "expansion",
        "event_key": "a" * 64,
        "now": now,
        "occurred": now - timedelta(seconds=5),
        **overrides,
    }


async def open_room(app, db, client, otp, role="owner", *, start=START):
    """Use the real protected draft flow. Only banking and OTP delivery are synthetic."""
    response = await client.post(URL + "/start", json=start)
    assert response.status_code == 200
    result = await client.patch(
        URL,
        json={
            "revision": response.json()["revision"],
            "business": BUSINESS,
            "business_confirmed": True,
        },
    )
    assert result.status_code == 200
    await verify(client, otp, "sms", code_length=4)
    assert (await client.get(HELP)).status_code == 409
    secured = await client.post(URL + "/pin", json={"pin": PIN})
    assert secured.status_code == 200
    assert "draft_suggestion" not in (await client.get(HELP)).json()
    draft = await db.scalar(sa.select(Draft).where(Draft.email == start["contact"]["email"]))
    sessions.set_banking_result(draft, "prequalified", complete=True)
    await db.commit()
    result = await client.patch(
        URL,
        json={
            "revision": secured.json()["revision"],
            "applicant": {
                "first_name": "Avery",
                "last_name": "Reed",
                "role": role,
                "confirm_contact": True,
            },
        },
    )
    assert result.status_code == 200
    return {
        "scope": result.json()["verification"]["scope"],
        "revision": result.json()["revision"],
        "disclosure_version": service.DISCLOSURE,
        "locale": "es",
        "action": "review",
    }


@pytest.fixture
async def prepared(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    assert await service.stage(db, **request_data())
    await db.commit()
    async with browser(app) as client:
        body = await open_room(app, db, client, otp)
        yield SimpleNamespace(client=client, db=db, body=body, app=app, otp=otp)


async def review(x):
    response = await x.client.post(PATH, json=x.body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data == {
        "scope": x.body["scope"],
        "revision": x.body["revision"],
        "purpose": "expansion",
        "review_id": data["review_id"],
        "applied": False,
    }
    assert response.headers["cache-control"] == "private, no-store"
    return {**x.body, "action": "accept", "review_id": data["review_id"]}


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_actual_portal_offer_review_and_confirm_only_blank_pair(prepared, locale):
    x = prepared
    x.body["locale"] = locale
    offered = await x.client.get(HELP, params={"locale": locale})
    assert offered.json()["draft_suggestion"] is True
    for secret in ("expansion", "review_id", PHONE, "a" * 64):
        assert secret not in offered.text
    before = (await x.client.get(URL)).json()
    decision = await review(x)
    assert (await x.client.get(URL)).json()["loan"] == before["loan"]
    response = await x.client.post(PATH, json=decision)
    assert response.status_code == 200
    assert response.json() == {
        "scope": x.body["scope"],
        "revision": x.body["revision"] + 1,
        "purpose": "expansion",
        "applied": True,
    }
    after = (await x.client.get(URL)).json()
    assert after["loan"] == {
        **before["loan"],
        "purpose": "expansion",
        "use_of_funds": ["expansion"],
    }
    for name in ("business", "contact", "owners", "applicant_role"):
        assert before[name] == after[name]
    assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await x.client.post(PATH, json=decision)).status_code == 409
    assert not await x.db.scalar(sa.select(Conversation.intake_id))
    assert not await x.db.scalar(sa.select(Event.id))
    assert x.otp.await_count == 1


async def test_two_authenticated_applicants_cannot_exchange_reviews(prepared):
    x = prepared
    first = await review(x)
    assert await service.stage(
        x.db, **request_data(phone_e164=OTHER, purpose="purchase_inventory", event_key="b" * 64)
    )
    await x.db.commit()
    async with browser(x.app) as other:
        start = {**START, "contact": {"email": "other@example.com", "phone": OTHER}}
        body = await open_room(x.app, x.db, other, x.otp, start=start)
        assert body["scope"] != first["scope"]
        other_review = (await other.post(PATH, json=body)).json()
        assert other_review["purpose"] == "purchase_inventory"
        second = {**body, "action": "accept", "review_id": other_review["review_id"]}
        for client, own, foreign in ((x.client, first, second), (other, second, first)):
            assert (await client.post(PATH, json=foreign)).status_code == 409
            swapped = own | {"review_id": foreign["review_id"]}
            assert (await client.post(PATH, json=swapped)).status_code == 409
            assert not (await client.get(URL)).json()["loan"].get("purpose")
        for client, own, purpose in (
            (x.client, first, "expansion"),
            (other, second, "purchase_inventory"),
        ):
            assert (await client.post(PATH, json=own)).json()["applied"] is True
            assert (await client.get(URL)).json()["loan"]["purpose"] == purpose


async def test_dismiss_review_rotation_and_early_access(prepared):
    x = prepared
    first = await review(x)
    second = await review(x)
    assert first["review_id"] != second["review_id"]
    assert (await x.client.post(PATH, json=first)).status_code == 409
    async with browser(x.app) as outsider:
        assert (await outsider.post(PATH, json=second)).status_code == 401
    assert (
        await x.client.post(PATH, headers={"Origin": "https://example.test"}, json=second)
    ).status_code == 403
    for overrides in (
        {"scope": "f" * 64},
        {"locale": "en"},
        {"revision": 555},
        {"review_id": str(uuid4())},
    ):
        assert (await x.client.post(PATH, json=second | overrides)).status_code == 409
    response = await x.client.post(PATH, json=second | {"action": "dismiss"})
    assert response.json() == {
        "scope": x.body["scope"],
        "revision": x.body["revision"],
        "applied": False,
    }
    assert (await x.client.post(PATH, json=second)).status_code == 409
    assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await x.client.get(URL)).json()["revision"] == x.body["revision"]


async def test_strict_contract_no_public_stage_or_contact_input(prepared):
    x = prepared
    for invalid in (
        {"review_id": None},
        {"action": "accept"},
        {"action": "dismiss"},
        {"action": "stage"},
        {"disclosure_version": "other"},
        {"purpose": "expansion"},
        {"phone_e164": PHONE},
        {"sms": True},
        {"scope": "invalid"},
        {"revision": True},
        {"locale": "fr"},
        {"action": "accept", "review_id": "invalid"},
    ):
        response = await x.client.post(PATH, json=x.body | invalid)
        assert response.status_code == 422 and PHONE not in response.text
    assert (await x.client.get(PATH)).status_code == 405
    assert (await x.client.post(PATH + "/stage", json={})).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        "purpose",
        "uses",
        "revision",
        "suppression",
        "client",
        "broker",
        "rep",
        "opt_out",
        "opt_out_cleared",
        "session",
        "room",
        "submitted",
        "duplicate",
        "expired",
        "handoff",
        "withdraw",
    ],
)
async def test_binding_and_recipient_rechecked_before_accept(prepared, change):
    x = prepared
    accept = await review(x)
    db = x.db
    draft = await db.scalar(sa.select(Draft))
    intake = await db.scalar(sa.select(state.Intake))
    if change == "purpose":
        draft.loan = {**draft.loan, "purpose": "marketing_campaign"}
    elif change == "uses":
        draft.loan = {**draft.loan, "use_of_funds": ["purchase_inventory"]}
    elif change == "revision":
        draft.revision += 1
    elif change == "suppression":
        intake.client_contact_suppressed = True
    elif change == "client":
        (await db.get(Client, intake.client_id)).contact_permission = NO_DIRECT_CONTACT
    elif change == "broker":
        intake.broker_id = uuid4()
    elif change == "rep":
        draft.applicant_role = "representative"
    elif change in ("opt_out", "opt_out_cleared"):
        opt_out = await record_opt_out(db, phone_e164=PHONE)
        if change == "opt_out_cleared":
            opt_out.cleared_at = datetime.now(UTC)
    elif change == "session":
        token = "a" * 64
        draft.session_hash = sessions._session_hash(token)
        x.client.cookies.clear()
        x.client.cookies.set(sessions.COOKIE, token)
    elif change == "room":
        draft.room_link_id = None
    elif change == "submitted":
        draft.submitted_at = datetime.now(UTC)
    elif change == "duplicate":
        db.add(Client(phone=PHONE, name="Synthetic duplicate"))
    elif change == "expired":
        (await db.scalar(sa.select(DraftSuggestion))).expires_at = datetime.now(UTC)
    elif change == "handoff":
        db.add(
            Conversation(
                intake_id=draft.id,
                recipient_key=state.key(PHONE),
                program=state.PROGRAM,
                locale="en",
                handoff=True,
                last_action="handoff",
                last_action_at=datetime.now(UTC),
            )
        )
    else:
        assert await service.revoke(db, phone_e164=PHONE, now=datetime.now(UTC))
    await db.commit()
    assert (await x.client.post(PATH, json=accept)).status_code in (401, 403, 404, 409)
    if change in ("session", "revision"):
        # A fresh review is a new authorization step. Old decisions never transfer.
        x.body["revision"] = (await x.client.get(URL)).json()["revision"]
        assert (await review(x))["review_id"] != accept["review_id"]
    elif change != "room":
        assert "draft_suggestion" not in (await x.client.get(HELP)).json()
    assert (await db.scalar(sa.select(Draft))).loan.get("purpose") != "expansion"


async def test_transactional_rollback_does_not_consume_decision(prepared, monkeypatch):
    x = prepared
    accept = await review(x)
    with monkeypatch.context() as scoped:
        scoped.setattr(sessions, "save", AsyncMock(side_effect=HTTPException(409, "conflict")))
        assert (await x.client.post(PATH, json=accept)).status_code == 409
    assert (await x.client.post(PATH, json=accept)).json()["applied"] is True


async def test_internal_only_fresh_exact_typed_sender(staged_app):  # noqa: F811
    _, db, _, _ = staged_app
    data = request_data()
    now = data["now"]
    for invalid in (
        {"phone_e164": BUSINESS_LINE},
        {"phone_e164": PHONE[2:]},
        {"phone_e164": PHONE + "\n"},
        {"purpose": "payroll"},
        {"purpose": "cash_crunch"},
        {"purpose": "working_capital"},
        {"purpose": "I have been in business 9 years"},
        {"purpose": ["expansion"]},
        {"event_key": "F" * 64},
        {"event_key": "a" * 63},
        {"event_key": "a" * 64 + "\n"},
        {"occurred": now.replace(tzinfo=None)},
        {"now": now.replace(tzinfo=None)},
        {"occurred": now - state.SLA},
        {"occurred": now + timedelta(seconds=1)},
    ):
        assert not await service.stage(db, **(data | invalid))
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))
    assert await service.stage(db, **data)
    await db.rollback()
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))
    assert await service.stage(db, **data)
    assert not await service.stage(db, **data)
    assert not await service.stage(db, **(data | {"phone_e164": OTHER}))
    assert not await service.stage(
        db, **(data | {"purpose": "purchase_inventory", "event_key": "b" * 64})
    )
    item = await db.scalar(sa.select(DraftSuggestion))
    assert item.recipient_key == state.key(PHONE) and item.purpose == "expansion"
    assert item.status == "pending" and not item.review_id and not item.review_binding
    assert not {"email", "phone", "body", "token", "cookie", "message"} & set(
        item.__table__.columns.keys()
    )
    expires = data["occurred"] + timedelta(minutes=45)
    assert state.utc(item.expires_at) == expires
    await service.prune(db, expires - timedelta(microseconds=1))
    assert await db.scalar(sa.select(DraftSuggestion.recipient_key))
    await service.prune(db, expires)
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))


async def test_pre_file_suppression_revoke_and_delayed_event(staged_app):  # noqa: F811
    _, db, _, _ = staged_app
    now = datetime.now(UTC)
    assert await service.revoke(db, phone_e164=PHONE, now=now)
    assert await service.revoke(db, phone_e164=PHONE, now=now)
    assert not await service.stage(db, **request_data())
    await record_opt_out(db, phone_e164=OTHER)
    await db.commit()
    assert not await service.stage(db, **request_data(phone_e164=OTHER))
    assert (await db.scalar(sa.select(DraftSuggestion))).status == "revoked"


async def test_existing_records_including_archived_files_never_start(staged_app):  # noqa: F811
    app, db, _, _ = staged_app
    db.add(Client(name="Existing test client", phone=PHONE))
    await db.commit()
    assert not await service.stage(db, **request_data())
    async with browser(app) as client:
        assert (await client.post(URL + "/start", json=START)).status_code == 200
        intake = await db.scalar(sa.select(state.Intake))
        intake.archived_at = datetime.now(UTC)
        intake.phone = OTHER
        await db.commit()
        assert not await service.stage(db, **request_data(phone_e164=OTHER))


async def test_representative_never_sees_or_claims(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    assert await service.stage(db, **request_data())
    await db.commit()
    async with browser(app) as client:
        body = await open_room(app, db, client, otp, role="representative")
        assert "draft_suggestion" not in (await client.get(HELP)).json()
        assert (await client.post(PATH, json=body)).status_code == 409


async def _field_contact(db):
    stamp = datetime.now(UTC) - timedelta(days=1)
    company = DealerRepCompany(
        name="Fictional CRM Company", status="active", created_at=stamp, updated_at=stamp,
        owner_user_id=uuid4(),
    )
    db.add(company)
    await db.flush()
    contact = DealerRepContact(
        full_name="Fictional Contact", email=START["contact"]["email"].upper(),
        company_id=company.id, owner_user_id=company.owner_user_id,
        phone_e164=PHONE, created_at=stamp, updated_at=stamp,
    )
    db.add(contact)
    await db.commit()
    return contact, company


async def _enroll(db):
    contact, company = await _field_contact(db)
    data = request_data()
    assert await service.enrolled_available(db, phone_e164=PHONE, now=data["now"])
    assert not await service.stage(db, **data)
    assert not await service.stage(db, **data, enrolled_owner=1)
    assert await service.stage(db, **data, enrolled_owner=True)
    await db.commit()
    assert not await service.enrolled_available(db, phone_e164=PHONE, now=data["now"])
    item = await db.scalar(sa.select(DraftSuggestion))
    assert len(item.contact_binding) == 64
    assert not await service.stage(db, **data, enrolled_owner=True)
    return contact, company


def _flags(data):
    return {key: value for key, value in data.items() if key.startswith("draft_")}


@pytest.mark.parametrize("exact", [True, False])
async def test_enrolled_owner_prompt_never_confirms_an_unverified_address(staged_app, exact):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    contact, company = await _enroll(db)
    identifiers = [str(contact.id), str(company.id), contact.full_name, company.name, contact.email]
    original = contact.updated_at
    async with browser(app) as client:
        start = START if exact else {**START, "contact": {"email": "other@example.com", "phone": PHONE}}
        body = await open_room(app, db, client, otp, start=start)
        before = await client.get(HELP)
        assert before.json()["suppressed"] is True
        assert _flags(before.json()) == {"draft_verify_email": True}
        assert not any(value in before.text for value in [*identifiers, "expansion"])
        assert (await client.post(PATH, json=body)).status_code == 409
        verified = await verify(client, otp, "email")
        body["revision"] = verified["revision"]
        after = await client.get(HELP)
        assert after.json()["suppressed"] is True
        assert not any(value in after.text for value in [*identifiers, "expansion"])
        if exact:
            assert _flags(after.json()) == {"draft_suggestion": True, "draft_email_bound": True}
            preferences = {
                "scope": body["scope"], "version": after.json()["version"], "locale": "es",
                "sms": False, "whatsapp": True, "disclosure_version": state.DISCLOSURE,
            }
            assert (await client.post(HELP + "/preferences", json=preferences)).status_code == 409
            assert (await client.post(PATH, json={**body, "enrolled_owner": True})).status_code == 422
            accept = await review(SimpleNamespace(client=client, body=body))
            assert (await client.post(PATH, json=accept)).json()["applied"] is True
            assert (await client.get(URL)).json()["loan"]["use_of_funds"] == ["expansion"]
            await db.refresh(contact)
            assert state.utc(contact.updated_at) == state.utc(original)
            assert not contact.dealer_id and str(contact.company_id) == identifiers[1]
        else:
            assert _flags(after.json()) == {}
            assert (await client.post(PATH, json=body)).status_code == 409
            assert not (await client.get(URL)).json()["loan"].get("purpose")
        assert (await client.get(HELP)).json()["suppressed"] is True
        assert not await db.scalar(sa.select(Conversation.intake_id))
        assert not await db.scalar(sa.select(Event.id))
        assert otp.await_count == 2


@pytest.mark.parametrize(
    "conflict", (
        "no_contact", "no_email", "archived", "dealer", "company", "stop", "rep_stop",
        "same_email", "same_phone", "historical_link", "client", "other_file", "handset",
    ),
)
async def test_enrollment_requires_only_one_unchanged_contact(staged_app, conflict):  # noqa: F811
    _, db, _, _ = staged_app
    contact, company = await _field_contact(db)
    data = request_data()
    if conflict == "no_contact":
        await db.delete(contact)
    elif conflict == "no_email":
        contact.email = None
    elif conflict == "archived":
        contact.archived_at = data["now"]
    elif conflict == "dealer":
        contact.dealer_id = uuid4()
    elif conflict == "company":
        company.status = "archived"
    elif conflict == "stop":
        await record_opt_out(db, phone_e164=PHONE)
    elif conflict == "rep_stop":
        contact.sms_opted_out_at = data["now"]
    elif conflict in ("same_phone", "same_email"):
        db.add(DealerRepContact(
            full_name="Fictional duplicate",
            email=contact.email.lower() if conflict == "same_email" else "other@example.com",
            phone_e164=PHONE if conflict == "same_phone" else OTHER,
        ))
    elif conflict == "historical_link":
        dealer = DealerBusiness(name="Archived application", archived_at=data["now"])
        db.add(dealer)
        await db.flush()
        db.add(DealerApplicationContact(dealer_id=dealer.id, contact_id=contact.id))
    elif conflict == "client":
        db.add(Client(name="Other client", email=contact.email.lower(), phone=OTHER))
    elif conflict == "other_file":
        db.add(DealerBusiness(name="Other file", phone=PHONE, archived_at=data["now"]))
    else:
        assert await service.revoke(db, phone_e164=PHONE, now=data["now"])
    await db.commit()
    assert not await service.enrolled_available(db, phone_e164=PHONE, now=data["now"])
    assert not await service.stage(db, **data, enrolled_owner=True)


@pytest.mark.parametrize(
    "reason", ["wrong_owner", "missing_owner", "wrong_contact", "duplicate", "converted", "hold"]
)
async def test_field_workspace_and_prospect_restrictions(staged_app, reason):  # noqa: F811
    _, db, _, _ = staged_app
    contact, company = await _field_contact(db)
    stamp = contact.created_at
    related = {
        "owner_user_id": contact.owner_user_id, "primary_contact_id": contact.id,
        "company_id": company.id, "stage_definition_id": uuid4(), "phone_normalized": PHONE,
        "email_normalized": contact.email.lower(), "created_at": stamp, "updated_at": stamp,
    }
    prospect = DealerProspect(**related, dealer_name_normalized="fictional")
    db.add(prospect)
    await db.commit()
    data = request_data()
    assert await service.enrolled_available(db, phone_e164=PHONE, now=data["now"])
    if reason == "wrong_owner":
        company.owner_user_id, company.updated_at = uuid4(), stamp + timedelta(seconds=1)
    elif reason == "missing_owner":
        company.owner_user_id, company.updated_at = None, stamp + timedelta(seconds=1)
    elif reason == "wrong_contact":
        prospect.primary_contact_id = uuid4()
    elif reason == "duplicate":
        db.add(DealerProspect(**related, dealer_name_normalized="another"))
    elif reason == "converted":
        prospect.converted_at = stamp
    else:
        prospect.do_not_contact = True
    await db.commit()
    assert not await service.enrolled_available(db, phone_e164=PHONE, now=data["now"])
    assert not await service.stage(db, **data, enrolled_owner=True)


@pytest.mark.parametrize(
    "change", (
        "contact", "email", "owner", "company", "archived", "stop", "withdrawal",
        "stale_verification", "duplicate_client", "client_email", "new_file",
    ),
)
async def test_enrolled_owner_rechecks_binding_after_review(staged_app, change):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    contact, company = await _enroll(db)
    async with browser(app) as client:
        body = await open_room(app, db, client, otp)
        body["revision"] = (await verify(client, otp, "email"))["revision"]
        accept = await review(SimpleNamespace(client=client, body=body))
        now = datetime.now(UTC)
        if change == "contact":
            contact.phone_e164 = OTHER
        elif change == "email":
            contact.email = "changed@example.com"
        elif change == "owner":
            contact.owner_user_id = uuid4()
        elif change == "company":
            company.status = "archived"
        elif change == "archived":
            contact.archived_at = now
        elif change == "stop":
            await record_opt_out(db, phone_e164=PHONE)
        elif change == "withdrawal":
            assert await service.revoke(db, phone_e164=PHONE, now=now)
        elif change == "stale_verification":
            (await db.scalar(sa.select(Draft))).email_verified_at = now - timedelta(hours=1)
        elif change == "duplicate_client":
            db.add(Client(name="Other client", email=START["contact"]["email"], phone=OTHER))
        elif change == "client_email":
            (await db.scalar(sa.select(Client))).email = "other@example.com"
        else:
            db.add(DealerBusiness(name="Other file", phone=PHONE))
        await db.commit()
        assert (await client.post(PATH, json=accept)).status_code == 409
        assert (await client.post(PATH, json=body)).status_code == 409
        assert _flags((await client.get(HELP)).json()) == {}
        assert not (await client.get(URL)).json()["loan"].get("purpose")
        assert not await db.scalar(sa.select(Conversation.intake_id))


def _migration(connection):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0361_draft_suggestion.py"
    migration = runpy.run_path(str(path))
    extension = runpy.run_path(str(path.with_name("0362_owner_draft_details.py")))
    assert extension["down_revision"] == migration["revision"]
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        migration["downgrade"]()
        assert not sa.inspect(connection).get_table_names()
        migration["upgrade"]()
        extension["upgrade"]()
        extension["downgrade"]()
        extension["upgrade"]()
        actual = sa.inspect(connection).get_columns(DraftSuggestion.__tablename__)
        assert {col["name"]: col["nullable"] for col in actual} == {
            col.name: col.nullable for col in DraftSuggestion.__table__.columns
        }
    return migration


def test_migration_round_trip_and_no_live_evidence_loss():
    with sa.create_engine("sqlite://").begin() as connection:
        migration = _migration(connection)
        now = datetime.now(UTC)
        connection.execute(
            DraftSuggestion.__table__.insert().values(
                recipient_key="a" * 64,
                status="revoked",
                occurred_at=now,
                expires_at=now + service.TTL,
            )
        )
        with (
            Operations.context(MigrationContext.configure(connection)),
            pytest.raises(RuntimeError),
        ):
            migration["downgrade"]()


async def _race(engine, monkeypatch):
    # Only the pre-existing customer lookup is replaced. Exercise actual
    # unique keys, transaction locks, expiry and conditional consumption.
    monkeypatch.setattr(service.get_settings(), "concierge_enabled", True)
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: b"synthetic-suggestion")
    monkeypatch.setattr(
        service.whatsapp_context,
        "resolve_context",
        AsyncMock(return_value=WhatsAppContext(match="new", blocked=False)),
    )
    pool = async_sessionmaker(engine, expire_on_commit=False)
    gate = asyncio.Barrier(2)

    async def register():
        async with pool.begin() as db:
            await asyncio.wait_for(gate.wait(), timeout=5)
            return await service.stage(db, **request_data())

    assert sum(await asyncio.gather(register(), register())) == 1
    async with pool.begin() as db:
        item = await db.scalar(sa.select(DraftSuggestion))
        item.status, item.review_id, item.review_binding = "reviewed", uuid4(), "f" * 64

    async def decide(applying):
        async with pool.begin() as db:
            await asyncio.wait_for(gate.wait(), timeout=5)
            return await service._consume(db, item, datetime.now(UTC), applying=applying)

    assert sum(await asyncio.gather(decide(False), decide(True))) == 1
    async with pool.begin() as db:
        assert (await db.scalar(sa.select(DraftSuggestion.status))) in ("accepted", "dismissed")
        await service.prune(db, datetime.now(UTC) + service.TTL)
        assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))


async def test_simultaneous_workers_and_decisions(staged_app, monkeypatch):  # noqa: F811
    await _race(staged_app[1].bind, monkeypatch)


@pytest.mark.skipif(
    os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private Linux socket only"
)
async def test_postgresql_migration_and_race(socket_dir, monkeypatch):
    engine = create_async_engine(
        sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={
            "host": socket_dir,
            "port": 5432,
            "command_timeout": 12,
            "server_settings": {"lock_timeout": "8s"},
        },
    )
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(sa.text("SHOW listen_addresses")) == ""
            await conn.run_sync(_migration)
        await _race(engine, monkeypatch)
    finally:
        await engine.dispose()
