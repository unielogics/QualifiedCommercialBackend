from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.enums import Role
from app.models.professional_partner_application import ACCOUNTING_FIRM_TYPES
from app.models.user import User
from app.routers import foreclosure_rescue as routes


def application(**changes):
    return routes.ProfessionalPartnerApplicationCreate.model_validate({
        "company_name": "Example Accounting", "firm_type": "cpa_firm",
        "specialties": ["business tax"], "geographic_states": ["FL"],
        "contact_name": "Practice Administrator", "contact_email": "practice@example.com",
        "contact_phone": "3055550100", "consent": True, **changes,
    })


@pytest.mark.parametrize("firm_type", sorted(ACCOUNTING_FIRM_TYPES))
def test_accounting_practices_can_apply_without_selecting_an_unrelated_profession(firm_type):
    assert application(firm_type=firm_type).firm_type == firm_type


def test_firm_contact_consent_does_not_implicitly_opt_in_to_marketing():
    assert application().email_marketing_consent is False
    with pytest.raises(ValidationError):
        application(consent=False)


def test_general_and_legacy_application_routes_share_the_same_workflow():
    general = next(r for r in routes.professional_public_router.routes if "POST" in r.methods)
    legacy = next(r for r in routes.public_router.routes if r.path.endswith("/partner-applications"))
    assert general.path == "/public/partner-applications"
    assert general.endpoint is legacy.endpoint
    assert any(r.path == "/partner-applications/{application_id}/decision" for r in routes.professional_operator_router.routes)


def decision_db(firm_type="cpa_firm", existing_user=None):
    row = SimpleNamespace(id=uuid4(), status="pending", company_name="Example Accounting",
        firm_type=firm_type, contact_email="practice@example.com", contact_name="Practice Administrator",
        contact_phone="3055550100")
    company = SimpleNamespace(id=uuid4())
    added = []
    def add(value):
        if getattr(value, "id", None) is None:
            value.id = uuid4()
        added.append(value)
    db = SimpleNamespace(get=AsyncMock(return_value=row), add=add, flush=AsyncMock(),
        commit=AsyncMock(), refresh=AsyncMock(), execute=AsyncMock(side_effect=[
            SimpleNamespace(scalar_one_or_none=lambda: existing_user),
            SimpleNamespace(scalar_one_or_none=lambda: company), Mock(),
        ]))
    return db, row, company, added


@pytest.mark.parametrize("firm_type,expected_role", [("cpa_firm", Role.DEALER_PARTNER),
    ("tax_preparer", Role.DEALER_PARTNER), ("law_firm", Role.PROFESSIONAL_REFERRAL_PARTNER)])
async def test_approved_accounting_firm_uses_referral_access_and_retains_rescue_compatibility(monkeypatch, firm_type, expected_role):
    db, row, company, added = decision_db(firm_type)
    invite = AsyncMock()
    monkeypatch.setattr(routes.clerk_service, "invite_user", invite)
    await routes.decide_professional_partner_application(row.id,
        routes.ProfessionalPartnerDecision(decision="approved"), SimpleNamespace(),
        SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN), db)
    member = next(item for item in added if isinstance(item, User))
    assert member.role == expected_role
    assert member.referral_partner_company_id == company.id
    assert member.referral_partner_company_admin is True
    assert row.owner_agreement_required is (firm_type in ACCOUNTING_FIRM_TYPES)
    assert invite.await_args.kwargs["role"] == expected_role
    db.commit.assert_awaited_once()


async def test_partner_approval_cannot_replace_an_existing_client_account(monkeypatch):
    client = SimpleNamespace(id=uuid4(), role=Role.CLIENT, referral_partner_company_id=None)
    db, row, _, _ = decision_db(existing_user=client)
    invite = AsyncMock()
    monkeypatch.setattr(routes.clerk_service, "invite_user", invite)
    with pytest.raises(HTTPException) as error:
        await routes.decide_professional_partner_application(row.id,
            routes.ProfessionalPartnerDecision(decision="approved"), SimpleNamespace(),
            SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN), db)
    assert error.value.status_code == 409
    assert client.role == Role.CLIENT
    db.commit.assert_not_awaited()
    invite.assert_not_awaited()

