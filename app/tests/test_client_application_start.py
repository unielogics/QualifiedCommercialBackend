"""Exercise signed-in applications through FastAPI and persisted, owned rooms."""

# ruff: noqa: B008
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile, ApplicationRoomDelivery
from app.models.capital_readiness import (
    ApplicationCapitalReadinessSnapshot,
    CapitalReadinessPolicyVersion,
)
from app.models.user_access import UserProductAccess
from app.routers import client_access
from app.routers import dealer_ai_intake as core
from app.services import user_acknowledgment
from app.tests._business_profile_fixture import APPLICATION_START_DETAILS, BUSINESS_PROFILE
from app.tests._sqlite_schema import sqlite_session, sqlite_template

URL = "/buckets/client/intakes"
PIN = "729518"


def application(variant="main_street"):
    fields = {
        "variant": variant,
        "idempotency_key": str(uuid4()),
        "full_name": "Sam Sample",
        "phone": "2025550162",
        "requested_amount": 65000,
        "secure_room_pin": PIN,
        "locale": "es",
        "terms_accepted": True,
        "terms_version": user_acknowledgment.TERMS_VERSION,
        "privacy_accepted": True,
        "privacy_version": user_acknowledgment.PRIVACY_VERSION,
        "sms_transactional_consent": True,
        "application_email_consent": True,
    }
    if variant == "real_estate":
        fields.update(
            investor_name="Example LLC",
            transaction_type="Purchase",
            target_property_address="123 Example Road, Newark, NJ",
        )
    else:
        fields.update(BUSINESS_PROFILE, **APPLICATION_START_DETAILS, business_name="Example LLC")
    if variant == "main_street":
        fields["intent"] = "working_capital"
    return fields


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "client_application_start")


@pytest.fixture
async def workspace(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        owner = core.User(
            name="Sam",
            role=Role.CLIENT,
            email="sam@example.com",
            product_accesses=[UserProductAccess(product=p) for p in ("funding", "audit")],
        )
        other = core.User(
            name="Pat",
            role=Role.CLIENT,
            email="pat@example.com",
            product_accesses=[UserProductAccess(product="funding")],
        )
        db.add_all(
            [
                owner,
                other,
                CapitalReadinessPolicyVersion(
                    policy_key="qc_lending_margin_v1",
                    version=1,
                    status="published",
                    published_at=datetime.now(UTC),
                ),
            ]
        )
        await db.commit()
        context = SimpleNamespace(owner=owner, other=other, user_id=owner.id, db=db)
        app = FastAPI()
        app.include_router(core.client_router)

        async def local_session():
            async with sessions() as session:
                yield session

        async def current(db=Depends(core.get_db)):
            return await db.scalar(
                select(core.User)
                .options(selectinload(core.User.client))
                .where(core.User.id == context.user_id)
            )

        app.dependency_overrides[core.get_db] = local_session
        app.dependency_overrides[get_current_user] = current
        delivery = AsyncMock(side_effect=AssertionError("No invitations"))
        monkeypatch.setattr(core.consent_delivery, "deliver_link_checked", delivery)
        monkeypatch.setattr(
            core.client_room,
            "get_settings",
            lambda: SimpleNamespace(
                provider_secrets_kms_key_id=None,
                frontend_app_url="https://test",
                app_env="test",
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as api:
            context.api = api
            yield context
        delivery.assert_not_awaited()


@pytest.mark.parametrize(
    ("variant", "intent"),
    [
        ("main_street", "working_capital"),
        ("main_street", "equipment"),
        ("main_street", "refinance_debt"),
        ("main_street", "merchant_cash_advance"),
        ("main_street", "not_sure"),
        ("dealer", None),
        ("real_estate", None),
    ],
)
async def test_first_application_and_retries(workspace, variant, intent):
    api, db = workspace.api, workspace.db
    assert (await api.get(URL)).json() == []
    body = application(variant)
    if intent:
        body["intent"] = intent
    first = await api.post(URL + "/start", json=body)
    assert first.status_code == 201, first.text
    intake_id = first.json()["intake_id"]
    assert first.json() == {"created": True, "intake_id": intake_id}
    retry = await api.post(URL + "/start", json=body)
    assert retry.json() == {"created": False, "intake_id": intake_id}
    for edit in ({"requested_amount": 20000}, {"secure_room_pin": "638274"}):
        assert (await api.post(URL + "/start", json={**body, **edit})).status_code == 409
    assert [r["id"] for r in (await api.get(URL)).json()] == [intake_id]
    room = (await api.get(f"{URL}/{intake_id}/secure-room")).json()
    assert not room["room_pin_setup_required"] and "/buckets/request/" in room["room_url"]
    intake = (await db.scalars(select(core.PublicUnderwritingIntake))).one()
    client = (await db.scalars(select(core.Client))).one()
    profile = (await db.scalars(select(ApplicationProfile))).one()
    link = (await db.scalars(select(core.BucketUploadLink))).one()
    assert intake.id == profile.intake_id == UUID(intake_id)
    assert client.id == intake.client_id == profile.client_id
    assert client.user_id == intake.source_user_id == workspace.owner.id
    assert intake.email == link.recipient_email == workspace.owner.email
    assert intake.source_kind == "client_application"
    assert intake.variant == core._ADMIN_VARIANT_CONSTANTS[variant]
    if intent:
        assert intake.intake_state["main_street_details"]["intent"] == intent
    if intent == "equipment":
        assert (
            await db.scalar(
                select(func.count())
                .select_from(core.BucketRequestedDocument)
                .where(
                    core.BucketRequestedDocument.bucket_id == intake.bucket_id,
                    core.BucketRequestedDocument.name
                    == "Vendor quote or invoice for the equipment",
                )
            )
            == 1
        )
    assert profile.communication_locale == "es"
    assert link.passcode_set_by_client_at and core.client_room.verify_passcode(
        PIN, link.passcode_hash
    )
    assert "secure_room_pin" not in str(intake.intake_state)
    legal = intake.intake_state["legal_acceptance"]
    assert legal["terms_version"] == body["terms_version"] and legal["privacy_accepted"]
    assert legal["credit_pull_authorized"] is False
    assert legal["application_email_consent"]["email"] == workspace.owner.email
    assert legal["sms_choices"]["transactional"] and not legal["sms_choices"]["marketing"]
    assert await db.scalar(select(func.count()).select_from(ApplicationRoomDelivery)) == 0
    assert (
        await db.scalars(select(ApplicationCapitalReadinessSnapshot))
    ).one().profile_id == profile.id


@pytest.mark.parametrize("omit", [False, True])
async def test_application_without_texts_saves_no_grant_and_retries_safely(workspace, omit):
    from app.dealer_os.models import DealerSmsConsent

    body = application()
    if omit:
        body.pop("sms_transactional_consent")
    else:
        body["sms_transactional_consent"] = False
    first = await workspace.api.post(URL + "/start", json=body)
    assert first.status_code == 201 and first.json()["created"]
    body["sms_transactional_consent"] = False
    retry = await workspace.api.post(URL + "/start", json=body)
    assert retry.json() == {**first.json(), "created": False}
    row = (await workspace.db.scalars(select(core.PublicUnderwritingIntake))).one()
    legal = row.intake_state["legal_acceptance"]
    assert legal["application_email_consent"]["granted"] is True
    assert legal["sms_choices"]["transactional"] is False
    assert legal["sms_choices"]["marketing"] is False
    assert await workspace.db.scalar(select(func.count()).select_from(DealerSmsConsent)) == 0
    changed = await workspace.api.post(URL + "/start", json={**body, "sms_transactional_consent": True})
    assert changed.status_code == 409
    assert await workspace.db.scalar(select(func.count()).select_from(DealerSmsConsent)) == 0


async def test_separate_files_require_confirmation_and_are_confined_to_the_login(workspace):
    api, db = workspace.api, workspace.db
    # An unbound CRM row with a matching email is never taken over.
    orphan = core.Client(name="Different owner", email=workspace.owner.email)
    db.add(orphan)
    await db.commit()
    body = application()
    first_id = (await api.post(URL + "/start", json=body)).json()["intake_id"]
    second = application()
    for extra in ({}, {"confirmed_existing_intake_id": str(uuid4())}):
        conflict = await api.post(URL + "/start", json={**second, **extra})
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["intake_id"] == first_id
    second.update(confirmed_existing_intake_id=first_id, secure_room_pin="638274")
    separate = (await api.post(URL + "/start", json=second)).json()
    assert separate["created"] and separate["intake_id"] != first_id
    assert (await api.post(URL + "/start", json=second)).json() == {**separate, "created": False}
    assert (await api.post(URL + "/start", json=body)).json()["intake_id"] == first_id
    assert len((await api.get(URL)).json()) == 2
    workspace.user_id = workspace.other.id
    assert (await api.get(URL)).json() == []
    wrong = await api.post(URL + "/start", json=second)
    assert wrong.status_code == 409 and first_id not in wrong.text
    assert (await api.get(f"{URL}/{first_id}")).status_code == 404
    independent = (await api.post(URL + "/start", json=body)).json()
    assert independent["created"] and independent["intake_id"] != first_id
    assert (await api.get(f"{URL}/{first_id}")).status_code == 404
    await db.refresh(orphan)
    assert orphan.user_id is None
    intakes = (await db.scalars(select(core.PublicUnderwritingIntake))).all()
    assert len({row.client_id for row in intakes}) == 2
    assert (
        len({row.bucket_id for row in intakes})
        == len({row.bucket_upload_link_id for row in intakes})
        == 3
    )


async def test_exact_retry_keeps_original_acceptance_after_policy_changes(workspace, monkeypatch):
    api = workspace.api
    body = application()
    first = (await api.post(URL + "/start", json=body)).json()
    assert first["created"]
    monkeypatch.setattr(user_acknowledgment, "TERMS_VERSION", "new-terms")
    monkeypatch.setattr(user_acknowledgment, "PRIVACY_VERSION", "new-privacy")
    replay = await api.post(URL + "/start", json=body)
    assert replay.json() == {**first, "created": False}
    stale = {
        **body,
        "idempotency_key": str(uuid4()),
        "confirmed_existing_intake_id": first["intake_id"],
    }
    assert (await api.post(URL + "/start", json=stale)).status_code == 422
    row = (await workspace.db.scalars(select(core.PublicUnderwritingIntake))).one()
    legal = row.intake_state["legal_acceptance"]
    assert legal["terms_version"] == body["terms_version"]
    assert legal["privacy_version"] == body["privacy_version"]


async def test_invalid_requests_cannot_open_or_redirect_a_file(workspace):
    api, db = workspace.api, workspace.db
    for changes in (
        {"client_id": str(uuid4())},
        {"email": "other@example.com"},
        {"force_new": True},
        {"intent": "property"},
        {"intent": "merchant_services"},
        {"intent": "business_systems"},
        {"business_zip": ""},
        {"secure_room_pin": "123456"},
        {"terms_accepted": False},
        {"privacy_accepted": False},
        {"terms_version": "2025-01-01"},
        {"privacy_version": "invented"},
        {"sms_transactional_consent": "false"},
        {"sms_marketing_consent": 1},
        {"application_email_consent": False},
        {"requested_amount": 0},
        {"notify_client": True},
    ):
        reply = await api.post(URL + "/start", json={**application(), **changes})
        assert reply.status_code == 422, changes
    for change in (
        {"target_property_address": " "},
        {"transaction_type": "Unknown"},
        {"business_name": "Other"},
    ):
        assert (
            await api.post(URL + "/start", json={**application("real_estate"), **change})
        ).status_code == 422
    for grant in workspace.owner.product_accesses:
        if grant.product == "funding":
            grant.enabled = False
    await db.commit()
    assert (await api.get(URL)).status_code == 403
    assert (await api.post(URL + "/start", json=application())).status_code == 403
    workspace.owner.role = Role.SUPER_ADMIN
    await db.commit()
    assert (await api.post(URL + "/start", json=application())).status_code == 403
    assert await db.scalar(select(func.count()).select_from(core.Client)) == 0


def test_audit_first_configured_invite_urls(monkeypatch):
    monkeypatch.setattr(
        client_access,
        "get_settings",
        lambda: SimpleNamespace(
            audit_app_url="https://audit.example.com/",
            frontend_app_url="https://fund.example.com",
        ),
    )
    assert (
        client_access._client_invite_url(["funding", "audit"])
        == "https://audit.example.com/sign-in"
    )
    assert client_access._client_invite_url({"audit"}) == "https://audit.example.com/sign-in"
    assert client_access._client_invite_url({"funding"}) == "https://fund.example.com/sign-in"
