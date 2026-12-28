"""Synthetic, local ORM/API tests. No messaging, banking or verification providers."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.db import get_db
from app.dealer_os import field_desk_router as routes
from app.dealer_os.models import DealerRepCompany, DealerRepContact
from app.dealer_os.services import prospects
from app.deps import get_current_user
from app.enums import Role
from app.models.dealer_prospect import DealerProspect, DealerProspectStageDefinition
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.tests._sqlite_schema import sqlite_session, sqlite_template

ROOT = "/dealer-os/field-desk/applications"


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "field_handoff")


@pytest.fixture
async def setup(database, tmp_path, monkeypatch):
    settings = SimpleNamespace(ultraflex_staged_enabled=True, dealer_prospect_pipeline_enabled=True,
                               resource_marketing_url="https://qualifiedcommercial.com")
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(prospects, "get_settings", lambda: settings)
    monkeypatch.setattr(prospects, "acquire_identity_locks", AsyncMock())
    async with sqlite_session(database, tmp_path) as db:
        rep = User(id=uuid4(), clerk_id="field-fixture", email="rep@example.com", name="Taylor Reed",
                   role=Role.FIELD_REP, dealer_prospect_pipeline_enabled=True, account_status="active")
        other = User(id=uuid4(), clerk_id="other-fixture", email="other@example.com", name="Morgan Lane",
                     role=Role.FIELD_REP, dealer_prospect_pipeline_enabled=True, account_status="active")
        db.add_all([rep, other])
        await db.commit()
        actor = [rep]
        async def session():
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        app = FastAPI()
        app.dependency_overrides[get_db] = session
        app.dependency_overrides[get_current_user] = lambda: actor[0]
        app.include_router(routes.router)
        async with AsyncClient(transport=ASGITransport(app), base_url="https://test.local") as client:
            yield client, db, actor, rep, other, settings


def payload(**changes):
    return {"request_id": str(uuid4()), "business_name": "Fixture Workshop", "contact_name": "Avery Reed",
            "email": "avery@example.com", "phone": "+12025550147", "amount": 100000,
            "permission_to_record": True, **changes}


async def test_default_idempotency_and_no_outreach(setup):
    client, db, _, _, _, _ = setup
    body = payload()
    first = await client.post(ROOT, json=body)
    assert first.status_code == 200, first.text
    row = first.json()
    assert row["program_key"] == ULTRAFLEX_PROGRAM_KEY
    assert row["status"] == "awaiting_applicant"
    assert row["application_url"] == f"https://qualifiedcommercial.com/ultraflex?field={row['id']}#apply"
    assert "avery@" not in row["application_url"] and "202555" not in row["application_url"]
    again = await client.post(ROOT, json=body)
    assert again.status_code == 200 and again.json()["id"] == row["id"]
    assert await db.scalar(select(func.count()).select_from(FieldDeskHandoff)) == 1
    assert await db.scalar(select(func.count()).select_from(DealerProspect)) == 1
    assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 0
    changed = await client.post(ROOT, json={**body, "amount": 150000})
    assert changed.status_code == 409
    await db.refresh(setup[3])
    duplicate = await client.post(ROOT, json={**body, "request_id": str(uuid4())})
    assert duplicate.status_code == 409


async def test_new_intake_choices_are_strict_and_secondary_is_explicit(setup):
    client, *_ = setup
    for changes in ({"program_key": "dealer"}, {"lead_type": "real_estate"}, {"permission_to_record": False}, {"amount": 300000}):
        result = await client.post(ROOT, json=payload(**changes))
        assert result.status_code == 422, result.text
    result = await client.post(ROOT, json=payload(program_key=routes.EZ_TERM, locale="es", amount=300000))
    assert result.status_code == 200, result.text
    assert "/es/small-business-loans/ez-term-loan?field=" in result.json()["application_url"]


async def test_other_rep_cannot_discover_or_open_visit(setup):
    client, db, actor, rep, other, _ = setup
    created = (await client.post(ROOT, json=payload())).json()
    actor[0] = other
    assert (await client.get(ROOT)).json() == {"items": []}
    assert (await client.get(f"{ROOT}/{created['id']}")).status_code == 404
    await db.refresh(rep)
    actor[0] = rep
    assert (await client.get(f"{ROOT}/{created['id']}")).status_code == 200


async def test_disabled_pipeline_and_client_role_fail_closed(setup):
    client, _, actor, _, other, settings = setup
    settings.dealer_prospect_pipeline_enabled = False
    assert (await client.get(ROOT)).status_code == 404
    settings.dealer_prospect_pipeline_enabled = True
    other.role = Role.CLIENT
    actor[0] = other
    assert (await client.post(ROOT, json=payload())).status_code == 403


async def test_verified_link_preserves_source_and_single_canonical_intake(setup):
    client, db, _, rep, _, _ = setup
    response = await client.post(ROOT, json=payload(campaign="field-north", referral="partner-42"))
    assert response.status_code == 200, response.text
    row = await db.get(FieldDeskHandoff, UUID(response.json()["id"]))
    state = {"signup_attribution": {"source": "google", "ad_metadata": {"campaign_id": "12345678901234567890"}},
             "ultraflex_draft_progress": {"stage": "banking", "saved_steps": ["contact"], "annual_revenue": 900000}}
    intake = PublicUnderwritingIntake(id=uuid4(), bucket_id=uuid4(), token_hash="synthetic", variant="main_street_v1",
        source_kind="public_form", source_detail="Original ad", full_name="Avery Reed", email="avery@example.com",
        phone="+12025550147", intake_state=deepcopy(state))
    db.add(intake)
    await db.flush()
    args = dict(email="avery@example.com", phone="+12025550147", program_key=ULTRAFLEX_PROGRAM_KEY)
    assert not await routes.link_verified_visit(db, row.id, intake, **{**args, "email": "different@example.com"})
    assert row.intake_id is None
    rep.dealer_prospect_pipeline_enabled = False
    assert not await routes.link_verified_visit(db, row.id, intake, **args)
    rep.dealer_prospect_pipeline_enabled = True
    prospect = await db.get(DealerProspect, row.prospect_id)
    prospect.owner_user_id = setup[4].id
    assert not await routes.link_verified_visit(db, row.id, intake, **args)
    prospect.owner_user_id = rep.id
    assert await routes.link_verified_visit(db, row.id, intake, **args)
    assert await routes.link_verified_visit(db, row.id, intake, **args)
    assert intake.source_detail == "Original ad"
    assert intake.intake_state["signup_attribution"] == state["signup_attribution"]
    assert intake.intake_state["field_desk_handoff"]["rep_user_id"] == str(rep.id)
    prospect = await db.get(DealerProspect, row.prospect_id)
    assert prospect.converted_intake_id == intake.id
    result = await routes.read_visit(db, row, prospect)
    assert "annual_revenue" not in result["progress"]
    assert result["progress"]["stage"] == "banking"
    assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1


async def test_existing_prospect_remains_same_contact_company_and_owner(setup):
    client, db, _, rep, _, _ = setup
    first = await client.post(ROOT, json=payload())
    first_row = first.json()
    counts = [await db.scalar(select(func.count()).select_from(model)) for model in (DealerRepContact, DealerRepCompany)]
    second = await client.post(ROOT, json=payload(prospect_id=first_row["prospect_id"]))
    assert second.status_code == 200 and second.json()["id"] == first_row["id"]
    assert counts == [await db.scalar(select(func.count()).select_from(model)) for model in (DealerRepContact, DealerRepCompany)]
    prospect = await db.get(DealerProspect, UUID(first_row["prospect_id"]))
    assert prospect.owner_user_id == rep.id
    assert (await db.get(DealerProspectStageDefinition, prospect.stage_definition_id)).key == "new"




def test_field_provenance_is_not_exported_to_ai_or_lenders():
    from app.services.ultraflex_progress import without_staff_metadata
    original = {"business": {"legal_name": "Fixture"}, "field_desk_handoff": {"rep_user_id": "staff", "campaign": "private-field"}}
    assert without_staff_metadata(original) == {"business": {"legal_name": "Fixture"}}
    assert "field_desk_handoff" in original
