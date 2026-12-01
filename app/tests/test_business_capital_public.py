import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select

from app.db import get_db
from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.arf_channel import ARFReferral
from app.models.bucket import Bucket
from app.models.client import Client
from app.routers import business_capital
from app.routers.operator_files import _bucket_rows
from app.services import funding_programs
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.mark.asyncio
async def test_public_catalog_is_source_free_and_needs_no_source_approval():
    app = FastAPI()
    app.include_router(business_capital.public_router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/public/business-capital/catalog")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["products"]) == 4
    assert len(payload["industries"]) == 3
    assert all(set(item) == {"slug", "title", "description", "features"} for item in payload["products"])
    text = json.dumps(payload).lower()
    for private_term in ("arf", "bankroll", "equifax", "beacon", "source_version", "program_key", "lender_id"):
        assert private_term not in text
    assert not any(character.isdigit() for character in text)


@pytest.mark.asyncio
async def test_contact_request_maps_slugs_only_on_server_and_returns_no_source():
    app = FastAPI()
    app.include_router(business_capital.public_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: object()
    with patch.object(business_capital, "save_contact_referral", new_callable=AsyncMock) as save:
        save.return_value = {"status": "received", "message": "Your financing review request is with our team."}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/public/business-capital/referrals", json={
                "idempotency_key": str(uuid4()), "full_name": "Test Business", "email": "test@example.com",
                "consent": True, "product_slug": "interest-only-business-loan", "industry_slug": "hvac-business",
            })
        assert response.status_code == 201
        assert "arf" not in response.text.lower()
        saved = save.await_args.args[0]
        assert saved.program_key == "arf_io_flex_pay"
        assert saved.industry_key == "hvac"


def test_contact_intake_cannot_accept_financial_fields_or_private_keys():
    values = {"idempotency_key": uuid4(), "full_name": "Test Business", "email": "test@example.com", "consent": True}
    for additional in ({"annual_revenue": 100000}, {"program_key": "arf_bankroll"}, {"product_slug": "arf_bankroll"}, {"consent": False}):
        with pytest.raises(ValidationError):
            business_capital.ContactRequest(**(values | additional))


@pytest.mark.asyncio
async def test_source_products_never_leak_through_general_public_catalog():
    db = AsyncMock()
    with patch.object(funding_programs, "catalog_rows", AsyncMock(return_value=[SimpleNamespace(program_key="arf_bankroll")])), \
         patch.object(funding_programs, "scopes_by_program", AsyncMock(return_value={})), \
         patch.object(funding_programs, "commercial_terms_by_program", AsyncMock(return_value={})):
        assert await funding_programs.public_catalog(db) == []


@pytest.mark.asyncio
async def test_merchant_processing_accepts_all_public_activities_before_financing_activation(monkeypatch):
    from fastapi import HTTPException

    from app.routers import quidity_reviews
    from app.services.merchant_activities import PUBLIC_ACTIVITIES

    mock_policy = AsyncMock(return_value=None)
    save = AsyncMock(return_value={"status": "received"})
    monkeypatch.setattr(quidity_reviews.quidity_published_screen, "load_published_policy", mock_policy)
    monkeypatch.setattr(business_capital, "save_contact_referral", save)
    base = {"idempotency_key": uuid4(), "full_name": "Example Owner", "email": "owner@example.com", "consent": True}
    assert len(PUBLIC_ACTIVITIES) == 14
    for activity_id, activity in PUBLIC_ACTIVITIES.items():
        for naics in activity.naics:
            payload = business_capital.ContactRequest(**base, merchant_industry_id=activity_id, merchant_naics_code=naics)
            await business_capital.referral(payload, object())
            assert save.await_args.kwargs["merchant_context"] == {
                "id": activity_id, "label": activity.label, "sic": activity.sic, "naics": naics,
            }
    for activity_id, naics in (("dental-practices", "721110"), ("not-a-published-id", "621210")):
        with pytest.raises(HTTPException) as exc:
            await business_capital.referral(business_capital.ContactRequest(
                **base, merchant_industry_id=activity_id, merchant_naics_code=naics
            ), object())
        assert exc.value.status_code == 422


@pytest.fixture(scope="module")
def readiness_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "tax_funding_readiness_contacts")


@pytest.mark.asyncio
async def test_readiness_contact_is_visible_to_staff_and_idempotent(readiness_database, tmp_path):
    async with sqlite_session(readiness_database, tmp_path) as db:
        app = FastAPI()
        app.include_router(business_capital.public_router)
        app.dependency_overrides[get_db] = lambda: db
        payload = {"idempotency_key": str(uuid4()), "full_name": "Sample Owner", "email": "owner@example.com",
                   "business_name": "Example Market", "consent": True, "readiness_focus": "tax_records",
                   "locale": "es", "campaign": "tax-and-funding-readiness", "source": "readiness-page"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            submit = "/public/business-capital/referrals"
            first = await client.post(submit, json=payload)
            assert first.status_code == 201 and first.json()["status"] == "received"
            assert (await client.post(submit, json=payload)).json() == first.json()
            for changes in ({"readiness_focus": "both"}, {"readiness_focus": None}, {"email": "another@example.com"}):
                assert (await client.post(submit, json=payload | changes)).status_code == 409
            for changes in ({"consent": False}, {"readiness_focus": "other"}, {"industry_slug": "hvac-business"},
                            {"merchant_industry_id": "other"}, {"product_slug": "business-line-of-credit"}):
                assert (await client.post(submit, json=payload | changes)).status_code == 422

        for model in (Client, Bucket, ARFReferral, Activity, ApplicationProfile):
            assert await db.scalar(select(func.count()).select_from(model)) == 1
        referral = await db.scalar(select(ARFReferral))
        assert referral.attribution["campaign"] == payload["campaign"]
        assert referral.attribution["readiness_focus"] == payload["readiness_focus"]
        assert referral.consent_version == "tax-funding-readiness-contact-v1" and referral.consented_at
        profile = await db.get(ApplicationProfile, referral.profile_id)
        activity = await db.scalar(select(Activity))
        assert profile.communication_locale == "es" and profile.funding_category == "tax_funding_readiness"
        assert activity.kind == "tax_funding_readiness.requested" and activity.client_id == profile.client_id
        rows = await _bucket_rows(SimpleNamespace(role=Role.SUPER_ADMIN), db)
        assert len(rows) == 1 and rows[0].bucket_id == profile.primary_bucket_id
        assert rows[0].title == "Example Market" and rows[0].vertical == "main_street"
        assert rows[0].subtitle == "Tax and funding readiness review — tax records"
