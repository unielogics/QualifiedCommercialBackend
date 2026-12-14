"""Live firm selection and staff preparation preserve real actors and tenancy."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.partner_workspace import PartnerFileLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.tax_partner_application import TaxPartnerApplicationEvent
from app.routers import buckets, dealer_ai_intake, tax_partner_applications
from app.routers.partner_workspace import router as partner_router
from app.schemas.partner_workspace import Reconcile
from app.services import middesk_prefill, middesk_prefill_cache, partner_workspace
from app.tests.test_partner_files import professional_application, submitted_file
from app.tests.test_partner_submitted_files import _file, _grant, _supplement
from app.tests.test_partner_workspace import compensated_file, firm, person
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import template_database as template_database
from app.tests.test_tax_partner_applications import authority, fields

BASE = "/partner-workspace"


def api_for(session, user):
    app = FastAPI()
    app.include_router(partner_router)
    app.include_router(tax_partner_applications.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: session
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def draft_body(company_id):
    return {
        "company_id": str(company_id), "idempotency_key": str(uuid4()), "fields": fields(),
        "client": {"full_name": "Synthetic Client", "email": f"{uuid4().hex}@example.com",
                   "phone": "+14075551212", "business_name": "Synthetic Client Business"},
        "authority": authority(),
    }


async def setup_cpa(session, name, *, ready=True):
    company = await firm(session, name)
    owner = await person(session, company, admin=ready)
    session.add(professional_application(company, "cpa_firm"))
    await session.commit()
    return company, owner


async def test_selector_and_submitted_reads_use_exact_firm_without_changing_actor(db, monkeypatch):
    first, owner = await setup_cpa(db, "Confirmed firm")
    other, other_owner = await setup_cpa(db, "Reviewing firm", ready=False)
    staff = await person(db, role=Role.SUPER_ADMIN)
    underwriter = await person(db, role=Role.LOAN_EXEC)
    allowed, _, profile = await _file(db, owner)
    foreign = await submitted_file(db, other_owner, "Other best financing deal")
    # An old source field cannot defeat the current, canonical firm link.
    foreign.referral_partner_company_id = first.id
    file = _supplement(db, allowed, first)
    await db.commit()
    sign = AsyncMock(side_effect=AssertionError("Document was signed without client authority"))
    monkeypatch.setattr(buckets, "_download_url", sign)
    scoped = {"company_id": str(first.id)}
    preview = f"{BASE}/files/{allowed.id}/documents/{file.id}/preview"
    async with api_for(db, staff) as api:
        picker = await api.get(f"{BASE}/admin/companies", params={"portal_type": "accountant"})
        assert picker.status_code == 200
        assert {item["id"]: (item["portal_type"], item["verified"], item["can_start"]) for item in picker.json()["items"]} == {
            str(first.id): ("accountant", True, True), str(other.id): ("accountant", False, False),
        }
        directory = (await api.get(f"{BASE}/files", params=scoped)).json()
        assert [item["id"] for item in directory["items"]] == [str(allowed.id)]
        assert (await api.get(f"{BASE}/files/{foreign.id}", params=scoped)).status_code == 404
        hidden = (await api.get(f"{BASE}/files/{allowed.id}", params=scoped)).json()
        assert hidden["documents"] == [] and hidden["can_upload_documents"] is False
        assert (await api.get(preview, params=scoped)).status_code == 403
        await _grant(db, profile, owner, "view_financial_documents", "upload_financial_documents")
        await db.commit()
        monkeypatch.setattr(buckets, "_download_url", lambda *_args, **_kwargs: "https://preview.example.test/file")
        assert (await api.get(preview, params=scoped)).status_code == 200
        rendered = (await api.get(f"{BASE}/files/{allowed.id}", params=scoped)).json()
        assert [doc["id"] for doc in rendered["documents"]] == [str(file.id)]
        assert rendered["can_upload_documents"] is False
    for denied in (owner, underwriter):
        async with api_for(db, denied) as api:
            assert (await api.get(f"{BASE}/admin/companies")).status_code == 403
            assert (await api.get(f"{BASE}/files", params=scoped)).status_code == 403
            assert (await api.get(preview, params=scoped)).status_code == 403


async def test_cockpit_preparation_handoff_and_real_member_submission(db, monkeypatch):
    company, owner = await setup_cpa(db, "Ready firm")
    pending, _ = await setup_cpa(db, "Unready firm", ready=False)
    staff = await person(db, role=Role.SUPER_ADMIN)
    peer = await person(db, role=Role.SUPER_ADMIN)
    teammate = await person(db, company)
    await db.commit()
    scope = {"company_id": str(company.id)}
    drafts = f"{BASE}/application-drafts"
    body = draft_body(company.id)
    async with api_for(db, staff) as api:
        assert (await api.post(drafts, params={"company_id": str(pending.id)}, json=draft_body(pending.id))).status_code == 403
        assert (await api.post(drafts, params=scope, json={**body, "authority": {}})).status_code == 422
        created = await api.post(drafts, params=scope, json=body)
        assert created.status_code == 201, created.text
        draft = created.json()
        draft_id = draft["id"]
        path = f"{drafts}/{draft_id}"
        assert draft["created_by_user_id"] == str(staff.id)
        assert draft["authority"]["source"] == "qc_staff_recorded"
        assert (await api.get(path)).status_code == 404
        assert (await api.get(path, params=scope)).status_code == 200
        assert {row["id"] for row in (await api.get(f"{BASE}/files", params=scope)).json()["items"]} == {draft_id}
        assert (await api.get(path, params={"company_id": str(pending.id)})).status_code == 403
        assert await db.scalar(select(func.count()).select_from(Intake)) == 0
        lookup = AsyncMock(return_value=middesk_prefill.PrefillResult(status="matched"))
        monkeypatch.setattr(middesk_prefill_cache, "lookup_cached", lookup)
        monkeypatch.setattr(middesk_prefill, "partner_configured_key", lambda _settings: "synthetic-key")
        monkeypatch.setattr(middesk_prefill, "allow_partner_lookup", lambda *_: True)
        request = {"ein": "29-5010382", "authorized": True, "expected_revision": draft["revision"]}
        assert (await api.post(f"{path}/business-prefill", params=scope, json=request)).json()["status"] == "matched"
        lookup.assert_awaited_once_with(db, "295010382", "synthetic-key", firm_id=company.id)
    async with api_for(db, peer) as api:
        assert (await api.get(path, params=scope)).status_code == 404
        assert (await api.post(f"{path}/business-prefill", params=scope, json=request)).status_code == 404
    async with api_for(db, owner) as api:
        assert (await api.get(path)).status_code == 404
    submit = {"expected_revision": draft["revision"], "idempotency_key": str(uuid4()), "reviewed": True, "secure_room_pin": "246810"}
    handoff = {"expected_revision": draft["revision"], "firm_handoff_authorized": True}
    async with api_for(db, staff) as api:
        assert (await api.post(f"{path}/submit", params=scope, json=submit)).status_code == 403
        assert (await api.post(f"{path}/handoff", params=scope, json={**handoff, "firm_handoff_authorized": False})).status_code == 422
        assert (await api.post(f"{path}/handoff", params=scope, json={**handoff, "expected_revision": 99})).status_code == 409
        owner.account_status = "suspended"
        await db.commit()
        assert (await api.post(f"{path}/handoff", params=scope, json=handoff)).status_code == 403
        owner.account_status = "active"
        await db.commit()
        handed = await api.post(f"{path}/handoff", params=scope, json=handoff)
        assert handed.status_code == 200, handed.text
        handoff_data = handed.json()
        assert handoff_data["handed_off_to_firm_at"]
        assert (await api.get(path, params=scope)).status_code == 404
        assert (await api.post(f"{path}/handoff", params=scope, json=handoff)).json() == handoff_data
        assert (await api.get(path)).status_code == 404
    recorded = await db.scalar(select(TaxPartnerApplicationEvent).where(TaxPartnerApplicationEvent.action == "draft.handed_off"))
    assert recorded.actor_user_id == staff.id and recorded.details["company_id"] == str(company.id)
    assert await db.scalar(select(func.count()).select_from(Intake)) == 0
    async with api_for(db, teammate) as api:
        assert (await api.get(path)).status_code == 404
    async def response(_db, row, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=row.id))
    monkeypatch.setattr(dealer_ai_intake, "_response", response)
    monkeypatch.setattr(dealer_ai_intake.consent_delivery, "deliver_link_checked", AsyncMock(side_effect=AssertionError("No invitations")))
    async with api_for(db, owner) as api:
        assert (await api.get(path)).status_code == 200
        result = await api.post(f"{path}/submit", json={**submit, "expected_revision": handoff_data["revision"]})
        assert result.status_code == 200, result.text
        assert result.json()["submission"]["prepared_by_user_id"] == str(staff.id)
        assert result.json()["submission"]["submitted_by_user_id"] == str(owner.id)
    assert await db.scalar(select(func.count()).select_from(Intake)) == 1


async def test_cockpit_payments_keep_selected_firm_and_sanitize_internal_reasons(db):
    setup = await compensated_file(db, require_collection=False)
    other, other_owner = await setup_cpa(db, "Different payment firm")
    mismatch = await submitted_file(db, other_owner, "Must not enter payment projection")
    mismatch.referral_partner_company_id = setup.company.id
    link = await db.get(PartnerFileLink, setup.row.id)
    assert link.company_id == setup.company.id
    setup.row.referral_partner_company_id = other.id
    await db.commit()
    await partner_workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(
        idempotency_key=uuid4(), reason="Internal payout underwriting note",
    ))
    async with api_for(db, setup.desk) as api:
        response = await api.get(f"{BASE}/earnings", params={"company_id": str(setup.company.id), "cockpit": True})
        assert response.status_code == 200, response.text
        data = response.json()
        assert [row["intake_id"] for row in data["items"]] == [str(setup.row.id)]
        assert all(row["company_id"] == str(setup.company.id) for row in data["agreements"])
        assert "Internal payout underwriting note" not in response.text
        assert data["items"][0]["ledger"][0]["reason"] == "Earned under the approved agreement"
