"""Teams uses exact professional enrollment and distinct firm seats."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select

from app import deps
from app.config import Settings
from app.db import get_db
from app.enums import Role
from app.models.contract_agreement import ContractAgreement
from app.models.professional_partner_application import ProfessionalPartnerApplication
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.user import User
from app.models.user_access import UserAccessEvent
from app.routers import foreclosure_rescue, users
from app.services import clerk, partner_workspace
from app.services.dealer_partner_access import require_dealer_partner_standing
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import firm, person
from app.tests.test_partner_workspace import template_database as template_database


def api_for(session, actor):
    actor_id = actor.id
    app = FastAPI()
    app.include_router(users.router)

    async def database():
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    async def current_actor():
        return await session.get(User, actor_id)

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[deps.get_current_user] = current_actor
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def owner_payload(portal_type="accountant", firm_type="tax_preparer", **changes):
    return {
        "email": f"{uuid4().hex}@example.com", "name": "Test Firm Owner", "phone": "+13055550123",
        "role": "dealer_partner" if portal_type == "accountant" else "professional_referral_partner",
        "company_name": f"Test Firm {uuid4().hex}", "partner_onboarding": {
            "portal_type": portal_type, "firm_type": firm_type, "seat": "owner", "approve_owner": True,
        },
        **changes,
    }


def fixture_email(email, *, verified=True):
    return {
        "primary_email_address_id": "email_primary",
        "email_addresses": [{
            "id": "email_primary",
            "email_address": email,
            "verification": {"status": "verified" if verified else "unverified"},
        }],
    }


@pytest.mark.parametrize(("portal_type", "firm_type"), [
    ("accountant", "tax_preparer"), ("broker", "real_estate_brokerage"),
])
async def test_teams_provisions_exact_owner_and_team_member_without_signing_for_either(db, monkeypatch, portal_type, firm_type):
    actor = await person(db, role=Role.SUPER_ADMIN)
    await db.commit()
    sent = AsyncMock(return_value={"id": "synthetic"})
    monkeypatch.setattr(clerk, "invite_user", sent)
    monkeypatch.setattr(clerk, "get_settings", lambda: SimpleNamespace(frontend_app_url="https://example.com"))
    payload = owner_payload(portal_type, firm_type)
    async with api_for(db, actor) as api:
        response = await api.post("/users", json=payload)
        assert response.status_code == 201, response.text
        created = response.json()
        assert created["role"] == payload["role"]
        assert created["partner_portal_type"] == portal_type and created["partner_seat"] == "owner"
        assert created["referral_partner_company_admin"] is True
        assert created["last_invite_status"] == "sent" and created["company_agreement_signed"] is False
        company_id = created["referral_partner_company_id"]
        owner_id = created["id"]
        options = (await api.get("/users/referral-companies")).json()
        assert next(row for row in options if row["id"] == company_id)["portal_type"] == portal_type
        assert sent.await_args.kwargs["redirect_url"] == "https://example.com/sign-up?role=partner"
        member_request = {
            "name": "Synthetic Staff", "email": f"{uuid4().hex}@example.com", "role": "professional_referral_partner",
            "referral_partner_company_id": company_id, "partner_onboarding": {"portal_type": portal_type, "seat": "staff"},
        }
        # Generic Team invitations cannot quietly bypass classification.
        untyped = {key: value for key, value in member_request.items() if key != "partner_onboarding"}
        assert (await api.post("/users", json=untyped)).status_code == 422
        if portal_type == "accountant":
            wrong_class = {"portal_type": "broker", "seat": "staff"}
            assert (await api.post("/users", json={**member_request, "partner_onboarding": wrong_class})).status_code == 422
        invited = await api.post("/users", json=member_request)
        assert invited.status_code == 201, invited.text
        staff_data = invited.json()
        assert staff_data["partner_seat"] == "staff" and staff_data["referral_partner_company_admin"] is False
        assert staff_data["referral_partner_company_id"] == company_id
    enrollment = await db.scalar(select(ProfessionalPartnerApplication))
    assert str(enrollment.promoted_company_id) == company_id
    assert str(enrollment.promoted_user_id) == owner_id
    assert enrollment.owner_agreement_required is True
    assert enrollment.reviewed_by_id == actor.id and enrollment.status == "approved"
    assert enrollment.consent is False  # This is an admin enrollment, not a public applicant's consent.
    assert await db.scalar(select(func.count()).select_from(ContractAgreement)) == 0
    with pytest.raises(HTTPException, match="Platform Access Agreement"):
        await require_dealer_partner_standing(db, await db.get(User, UUID(staff_data["id"])))
    assert sent.await_count == 2


async def test_existing_unclaimed_firm_can_get_exact_owner_but_signed_firm_is_protected(db, monkeypatch):
    actor = await person(db, role=Role.SUPER_ADMIN)
    target = await firm(db, "Unclaimed Legal Firm")
    existing = await firm(db, "Already Signed Firm")
    await person(db, existing)
    await db.commit()
    target_id, target_name, existing_id, existing_name = str(target.id), target.name, str(existing.id), existing.name
    sent = AsyncMock(return_value=None)
    monkeypatch.setattr(clerk, "invite_user", sent)
    async with api_for(db, actor) as api:
        companies = {row["id"]: row for row in (await api.get("/users/referral-companies")).json()}
        assert companies[target_id]["can_enroll_owner"] is True
        assert companies[existing_id]["can_enroll_owner"] is False
        declined = await api.post("/users", json=owner_payload(
            referral_partner_company_id=existing_id, company_name=existing_name,
        ))
        assert declined.status_code == 409
        assert (await api.post("/users", json=owner_payload(
            referral_partner_company_id=target_id, company_name="Unrelated legal name",
        ))).status_code == 404
        assert (await api.post("/users", json=owner_payload(company_name=target_name.lower()))).status_code == 409
        allowed = await api.post("/users", json=owner_payload(
            referral_partner_company_id=target_id, company_name=target_name,
        ))
        assert allowed.status_code == 201, allowed.text
        assert allowed.json()["referral_partner_company_id"] == target_id
        assert allowed.json()["last_invite_status"] == "failed"
    assert sent.await_count == 1
    assert await db.scalar(select(func.count()).select_from(ReferralPartnerCompany)) == 2
    assert await db.scalar(select(func.count()).select_from(ProfessionalPartnerApplication)) == 1


async def test_explicit_staff_attachment_binds_verified_email_without_changing_role_or_owner(db, monkeypatch):
    actor = await person(db, role=Role.SUPER_ADMIN)
    candidate = await person(db, role=Role.DEALER_PARTNER)
    candidate.email = "matched.staff@example.com"
    candidate.clerk_id = "user_existing_verified"
    await db.commit()
    actor_id, candidate_id, candidate_email = actor.id, candidate.id, candidate.email
    monkeypatch.setattr(clerk, "invite_user", AsyncMock(return_value={"id": "synthetic"}))
    async with api_for(db, actor) as api:
        owner = (await api.post("/users", json=owner_payload())).json()
        company_id = owner["referral_partner_company_id"]
        target = f"/users/{candidate_id}"
        body = {"referral_partner_company_id": company_id, "partner_onboarding": {
            "seat": "staff", "portal_type": "accountant", "expected_email": candidate_email,
            "confirm_match": True,
        }}
        assert (await api.patch(target, json={"referral_partner_company_id": company_id})).status_code == 422
        fetch = AsyncMock(return_value=fixture_email(candidate_email, verified=False))
        monkeypatch.setattr(deps, "_fetch_clerk_user", fetch)
        assert (await api.patch(target, json=body)).status_code == 409
        fetch.return_value = fixture_email("wrong@example.com")
        assert (await api.patch(target, json=body)).status_code == 409
        fetch.return_value = fixture_email(candidate_email.upper())
        expected = {**body, "partner_onboarding": {**body["partner_onboarding"], "expected_email": "stale@example.com"}}
        assert (await api.patch(target, json=expected)).status_code == 409
        attached = await api.patch(target, json=body)
        assert attached.status_code == 200, attached.text
        assert attached.json()["role"] == "dealer_partner" and attached.json()["partner_seat"] == "staff"
        assert attached.json()["referral_partner_company_id"] == company_id
        assert (await api.patch(f"/users/{owner['id']}", json={"role": "loan_exec"})).status_code == 409
    recorded = await db.scalar(select(UserAccessEvent).where(UserAccessEvent.action == "team_access.partner_firm_attached"))
    assert recorded.user_id == candidate_id and recorded.actor_user_id == actor_id


async def test_accepted_partner_invitation_requires_verified_primary_address(db, monkeypatch):
    company = await firm(db, "Linked firm")
    target = await person(db, company)
    await db.commit()
    monkeypatch.setattr(deps, "get_settings", lambda: Settings(clerk_secret_key="fixture-key"))
    monkeypatch.setattr(deps, "_verify_clerk_jwt", AsyncMock(return_value={"sub": "user_firm_member", "email": target.email}))
    fetch = AsyncMock(return_value=fixture_email(target.email, verified=False))
    monkeypatch.setattr(deps, "_fetch_clerk_user", fetch)
    monkeypatch.setattr(deps, "ensure_legacy_product_access", AsyncMock())
    req = Request({"type": "http", "method": "GET", "path": "/auth/me", "headers": []})
    with pytest.raises(HTTPException, match="Verify the primary email"):
        await deps.resolve_user_from_headers(req, authorization="Bearer synthetic", x_dev_user=None, db=db)
    assert target.clerk_id is None
    fetch.return_value = None
    with pytest.raises(HTTPException, match="Verify the primary email"):
        await deps.resolve_user_from_headers(req, authorization="Bearer synthetic", x_dev_user=None, db=db)
    fetch.return_value = fixture_email(target.email.upper())
    bound = await deps.resolve_user_from_headers(req, authorization="Bearer synthetic", x_dev_user=None, db=db)
    assert bound.id == target.id and bound.clerk_id == "user_firm_member"
    assert bound.referral_partner_company_id == company.id


async def test_legacy_firm_invite_preserves_phone_never_reassigns_a_removed_account(db, monkeypatch):
    company = await firm(db, "Inviting firm")
    owner = await person(db, company, admin=True)
    previous_firm = await firm(db, "Other firm")
    deleted = await person(db, previous_firm)
    deleted.email = "removed-past-member@example.com"
    deleted.clerk_id = "user_previous_identity"
    deleted.deleted_at = partner_workspace.now()
    await db.commit()
    outbound = AsyncMock(return_value={"id": "synthetic"})
    monkeypatch.setattr(clerk, "invite_user", outbound)
    with pytest.raises(HTTPException, match="already exists"):
        await foreclosure_rescue.invite_professional_member(
            foreclosure_rescue.ProfessionalMemberCreate(name="Existing Member", email=deleted.email),
            owner, db,
        )
    assert deleted.deleted_at is not None and deleted.clerk_id == "user_previous_identity"
    assert deleted.referral_partner_company_id == previous_firm.id
    outbound.assert_not_awaited()
    invited = await foreclosure_rescue.invite_professional_member(
        foreclosure_rescue.ProfessionalMemberCreate(
            name="New Staff", email="new-legacy-member@example.com", phone="+13055550123",
        ),
        owner, db,
    )
    assert invited.phone == "+13055550123" and invited.invitation_status == "sent"
    assert invited.is_company_admin is False
    assert outbound.await_args.kwargs["redirect_url"].endswith("/sign-up?role=partner")
