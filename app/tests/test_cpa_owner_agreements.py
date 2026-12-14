from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.db import get_db
from app.deps import get_current_user
from app.enums import ContractSubjectType, ContractType, Role
from app.models.contract_agreement import ContractAgreement
from app.models.professional_partner_application import ProfessionalPartnerApplication
from app.routers import contracts, users
from app.services import dealer_partner_access, partner_workspace, production_packages
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import firm, person
from app.tests.test_partner_workspace import template_database as template_database

OWNER_PATH = "/contracts/referral-protection/owner"
STATUS = "/contracts/referral_protection/status"
SIGNATURE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def session(db, user):
    app = FastAPI()
    app.include_router(contracts.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def approved(db, company, actor, *, owner_required=True, hours_ago=1, firm_type="cpa_firm"):
    application = ProfessionalPartnerApplication(
        company_name=company.name,
        firm_type=firm_type,
        contact_name="Taylor Accountant",
        contact_title="Managing Member",
        contact_email=actor.email,
        contact_phone="+12025550100",
        consent=True,
        status="approved",
        reviewed_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        promoted_company_id=company.id,
        promoted_user_id=actor.id,
        owner_agreement_required=owner_required,
    )
    actor.clerk_id = "user_" + actor.id.hex
    db.add(application)
    await db.flush()
    return application


def fields(company, application):
    return {
        "referral_partner_legal_name": company.name,
        "counterparty_signatory_name": application.contact_name,
        "referral_partner_entity_type": "Limited liability company",
        "referral_partner_state_of_organization": "New Jersey",
        "referral_partner_principal_place_of_business": "100 Example Street, Newark, NJ 07102",
        "referral_partner_notice_attn": "Legal",
        "referral_partner_notice_address_line1": "100 Example Street",
        "referral_partner_notice_address_line2": "Newark, NJ 07102",
        "referral_partner_notice_email": "notice@example.com",
        "counterparty_signatory_title": "Managing Member",
        "effective_date": "2026-12-12",
    }


def sign_body(application, snapshot, document_fields):
    return {
        "typed_name": application.contact_name,
        "esign_consent": True,
        "signature_data_url": SIGNATURE,
        "document_version": snapshot["document_version"],
        "document_hash": snapshot["document_hash"],
        "field_values": document_fields,
    }


def clerk_record(email, status="verified"):
    return {
        "primary_email_address_id": "primary",
        "email_addresses": [
            {"id": "primary", "email_address": email, "verification": {"status": status}},
            {"id": "secondary", "email_address": email, "verification": {"status": "verified"}},
        ],
    }


@pytest.fixture
def signing(monkeypatch):
    monkeypatch.setattr(contracts, "_next_contract_number", AsyncMock(side_effect=lambda *_: uuid4().hex))
    monkeypatch.setattr(contracts.tpl, "put_private_s3_object", Mock())
    monkeypatch.setattr(contracts.tpl, "render_contract_certificate_pdf", Mock(return_value=b"%PDF-synthetic"))
    monkeypatch.setattr(contracts.tpl, "presign_private_s3_object", lambda key, **_opts: f"https://example.com/{key}" if key else None)
    delivery = Mock(return_value=SimpleNamespace(ok=True, message_id="synthetic", detail=""))
    monkeypatch.setattr(contracts, "_send_signed_copy_email", delivery)
    verify = AsyncMock()
    monkeypatch.setattr(contracts, "_fetch_clerk_user", verify)
    return SimpleNamespace(delivery=delivery, verify=verify)


async def test_new_cpa_owner_signature_is_exact_and_idempotent(db, signing):
    company = await firm(db, "Example Accountants")
    owner = await person(db, company, admin=True, role=Role.DEALER_PARTNER)
    member = await person(db, company)
    broker_employee = await person(db, company, role=Role.BROKER)
    unrelated = await firm(db, "Example Accountants LLC")
    outsider = await person(db, unrelated, admin=True)
    application = await approved(db, company, owner)
    await db.commit()
    signing.verify.return_value = clerk_record(owner.email.upper())
    values = fields(company, application)

    async with session(db, broker_employee) as api:
        broker_status = (await api.get(STATUS)).json()
        assert broker_status["required"] and broker_status["owner_signing_required"]
        assert not broker_status["can_sign_as_owner"]
        with pytest.raises(HTTPException, match="403"):
            await partner_workspace.require_workspace(db, broker_employee)

    async with session(db, owner) as api:
        standing = (await api.get(STATUS)).json()
        assert standing["owner_signing_required"] and standing["can_sign_as_owner"]
        assert standing["required"] and standing["signed_at"] is None
        context = await api.get(f"{OWNER_PATH}/context")
        assert context.headers["cache-control"] == "private, no-store"
        assert context.json()["company_id"] == str(company.id)
        assert context.json()["signer_email"] == owner.email
        assert context.json()["contract_number"] is None
        assert await users._signed_company_ids(db, {company.id, unrelated.id}) == {unrelated.id}
        assert await production_packages._latest_rpa(db, company.id) is None
        with pytest.raises(HTTPException, match="403"):
            await dealer_partner_access.require_dealer_partner_standing(db, owner)

        preview = await api.post(f"{OWNER_PATH}/render", json={"field_values": values})
        assert preview.status_code == 200
        body = sign_body(application, preview.json(), values)
        stale = {**body, "field_values": {**values, "effective_date": "2026-12-13"}}
        assert (await api.post(f"{OWNER_PATH}/sign", json=stale)).status_code == 409
        spoof = {**body, "field_values": {**values, "referral_partner_legal_name": unrelated.name}}
        assert (await api.post(f"{OWNER_PATH}/sign", json=spoof)).status_code == 422
        assert (await api.post(f"{OWNER_PATH}/sign", json={**body, "company_id": str(unrelated.id)})).status_code == 422
        signing.verify.return_value = clerk_record(owner.email, status="unverified")
        assert (await api.post(f"{OWNER_PATH}/sign", json=body)).status_code == 403
        signing.verify.return_value = clerk_record(owner.email)
        signed = await api.post(f"{OWNER_PATH}/sign", json=body)
        assert signed.status_code == 201, signed.text
        duplicate = await api.post(f"{OWNER_PATH}/sign", json=body)
        assert duplicate.status_code == 201 and duplicate.json() == signed.json()
        assert signed.json()["subject_id"] == str(company.id)
        agreement = await db.scalar(select(ContractAgreement).where(
            ContractAgreement.subject_id == company.id,
            ContractAgreement.signed_by_user_id == owner.id,
        ))
        assert agreement.professional_partner_application_id == application.id
        assert agreement.subject_type == ContractSubjectType.COMPANY
        assert agreement.field_values["referral_partner_legal_name"] == company.name
        assert signing.delivery.call_count == 1
        assert signing.delivery.call_args.kwargs["to_email"] == owner.email
        assert await users._signed_company_ids(db, {company.id, unrelated.id}) == {company.id, unrelated.id}
        assert (await production_packages._latest_rpa(db, company.id)).id == agreement.id
        assert await partner_workspace.require_workspace(db, owner) == company
        assert await partner_workspace.require_workspace(db, broker_employee) == company

    async with session(db, member) as api:
        standing = (await api.get(STATUS)).json()
        assert not standing["can_sign_as_owner"] and not standing["required"]
        assert (await api.get(f"{OWNER_PATH}/context")).status_code == 403
    async with session(db, outsider) as api:
        assert (await api.get(f"{OWNER_PATH}/context")).status_code == 403

    await approved(db, company, owner, hours_ago=0)
    await db.commit()
    assert await users._signed_company_ids(db, {company.id, unrelated.id}) == {unrelated.id}
    with pytest.raises(HTTPException, match="403"):
        await dealer_partner_access.require_dealer_partner_standing(db, owner)
    async with session(db, owner) as api:
        assert (await api.post(f"{OWNER_PATH}/sign", json=body)).status_code == 409
    assert signing.delivery.call_count == 1


async def test_unsigned_cpa_uses_owner_route_and_legacy_auto_signing_stays_public(db, signing):
    company = await firm(db, "Legacy Accounting")
    owner = await person(db, company, admin=True, role=Role.DEALER_PARTNER)
    employee = await person(db, company, admin=True)
    await approved(db, company, owner, owner_required=False)
    await db.commit()
    async with session(db, owner) as api:
        assert (await api.get(STATUS)).json()["required"] is False
        assert (await api.get(f"{OWNER_PATH}/context")).json()["signed_at"] is not None
    agreement = await db.scalar(select(ContractAgreement).where(
        ContractAgreement.subject_id == company.id,
        ContractAgreement.contract_type == ContractType.REFERRAL_PROTECTION,
    ).limit(1))
    # Both fixture contacts initially had an existing agreement recorded for this company.
    for row in (await db.scalars(select(ContractAgreement).where(ContractAgreement.subject_id == company.id))).all():
        assert row is not None
        row.signed_at = None
    assert agreement.signed_at is None
    await db.commit()
    async with session(db, employee) as api:
        assert (await api.get(STATUS)).json()["owner_signing_required"] is True
        assert (await api.get(f"{OWNER_PATH}/context")).status_code == 403
        public = {"typed_name": "Synthetic Public Signer", "esign_consent": True, "signature_data_url": SIGNATURE}
        fixed = await api.post("/contracts/referral-protection/sign", json={**public, "company_name": company.name.upper()})
        assert fixed.status_code == 403
        auto = await api.post("/contracts/referral-protection/sign", json={**public, "company_name": "Unrelated Auto Brokerage"})
        assert auto.status_code == 201


async def test_enrolled_broker_agency_uses_signed_owner_agreement_and_individual_staff_access(db, signing):
    company = await firm(db, "Synthetic New Brokerage")
    owner = await person(db, company, admin=True)
    staff = await person(db, company, role=Role.BROKER)
    other = await person(db, await firm(db, "Different Firm"), admin=True)
    application = await approved(db, company, owner, firm_type="mortgage_brokerage")
    staff_access = await db.scalar(select(ContractAgreement).where(
        ContractAgreement.subject_id == staff.id, ContractAgreement.contract_type == ContractType.PLATFORM_ACCESS,
    ))
    await db.delete(staff_access)
    await db.commit()

    path = "/contracts/partner-onboarding/status"
    async with session(db, other) as api:
        assert (await api.get(path)).status_code == 404
    async with session(db, staff) as api:
        status = await api.get(path)
        assert status.headers["cache-control"] == "private, no-store"
        assert status.json() == {
            "firm_name": company.name, "portal_type": "broker", "member_kind": "staff",
            "platform_signed": False, "firm_signed": False, "workspace_ready": False,
        }
        assert (await api.get("/contracts/platform_access/status")).json()["required"]
        assert (await api.get(OWNER_PATH + "/context")).status_code == 403
        existing_public = {
            "typed_name": "Synthetic Public Signer", "esign_consent": True,
            "signature_data_url": SIGNATURE, "company_name": company.name,
        }
        assert (await api.post("/contracts/referral-protection/sign", json=existing_public)).status_code == 403

    signing.verify.return_value = clerk_record(owner.email)
    async with session(db, owner) as api:
        assert (await api.get(path)).json()["member_kind"] == "owner"
        context = (await api.get(OWNER_PATH + "/context")).json()
        assert context["portal_type"] == "broker" and context["platform_access_signed"] is True
        values = fields(company, application)
        preview = (await api.post(OWNER_PATH + "/render", json={"field_values": values})).json()
        signed = await api.post(OWNER_PATH + "/sign", json=sign_body(application, preview, values))
        assert signed.status_code == 201, signed.text
        assert (await api.get(path)).json()["workspace_ready"]
        assert await partner_workspace.require_workspace(db, owner) == company

    async with session(db, staff) as api:
        after_owner = (await api.get(path)).json()
        assert after_owner["firm_signed"] and not after_owner["workspace_ready"]
        assert (await api.post("/contracts/platform-access/sign", json={
            "typed_name": "Synthetic Broker Staff", "esign_consent": True, "signature_data_url": SIGNATURE,
        })).status_code == 201
        assert (await api.get(path)).json()["workspace_ready"]
        assert await partner_workspace.require_workspace(db, staff) == company


async def test_legacy_broker_agreement_and_unlinked_originator_keep_existing_access(db, signing):
    company = await firm(db, "Legacy Approved Brokerage")
    broker = await person(db, company, admin=True, role=Role.BROKER)
    await approved(db, company, broker, owner_required=False, firm_type="real_estate_brokerage")
    unlinked = await person(db, role=Role.BROKER)
    await db.commit()

    path = "/contracts/partner-onboarding/status"
    async with session(db, broker) as api:
        assert (await api.get(path)).json()["workspace_ready"]
        assert (await api.get(OWNER_PATH + "/context")).status_code == 403
        assert await partner_workspace.require_workspace(db, broker) == company
    async with session(db, unlinked) as api:
        assert (await api.get(path)).status_code == 404
        assert not (await api.get("/contracts/platform_access/status")).json()["required"]
        assert (await api.post("/contracts/platform-access/sign", json={
            "typed_name": "Synthetic Unlinked Broker", "esign_consent": True, "signature_data_url": SIGNATURE,
        })).status_code == 403
