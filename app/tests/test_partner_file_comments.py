"""Real database and API tests for publishing a comment to an exact firm."""
from uuid import uuid4

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.bucket import Bucket
from app.models.partner_file_comment import PartnerFileComment
from app.routers.partner_file_comments import router
from app.services import partner_file_comments, partner_workspace
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import firm, lead, person
from app.tests.test_partner_workspace import template_database as template_database


def api_for(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def setup(db, staff_role=Role.LOAN_EXEC):
    company = await firm(db, "Accounting firm")
    member = await person(db, company)
    staff = await person(db, role=staff_role)
    intake = await lead(db, member)
    link = await partner_workspace.register_created_file(db, intake, member)
    await db.commit()
    return company, member, staff, intake, link


def path_for(intake_id):
    return f"/partner-workspace/files/{intake_id}/qc-comments"


async def test_staff_posts_one_explicit_comment_and_reads_exact_firm_history(db):
    company, member, staff, intake, _ = await setup(db)
    other_firm = await firm(db, "Other accounting firm")
    request = {"expected_company_id": str(company.id), "idempotency_key": str(uuid4()), "body": "  Please send the current balance sheet.  "}
    async with api_for(db, staff) as api:
        first = await api.get(path_for(intake.id))
        assert first.json() == {"company_id": str(company.id), "company_name": company.name, "items": []}
        assert first.headers["cache-control"] == "private, no-store"
        reply = await api.post(path_for(intake.id), json=request)
        assert reply.status_code == 201
        comment = reply.json()
        assert set(comment) == {"id", "author_kind", "author_name", "body", "created_at"}
        assert comment["author_kind"] == "qc"
        assert comment["body"] == request["body"].strip()
        assert comment["author_name"] == staff.name
        assert (await api.post(path_for(intake.id), json=request)).json() == comment
        assert (await api.post(path_for(intake.id), json={**request, "body": "Changed text"})).status_code == 409
        assert (await api.get(path_for(intake.id))).json()["items"] == [comment]
        assert (await api.post(path_for(intake.id), json={**request, "body": "   "})).status_code == 422

    assert await db.scalar(select(func.count()).select_from(PartnerFileComment)) == 1
    assert await partner_file_comments.read_for_company(db, intake.id, other_firm.id) == []
    assert await partner_file_comments.read_for_company(db, uuid4(), company.id) == []
    async with api_for(db, member) as api:
        assert (await api.get(path_for(intake.id))).status_code == 403
        assert (await api.post(path_for(intake.id), json=request)).status_code == 403


async def test_previous_company_comments_are_never_transferred_or_written_after_reassignment(db):
    company, _, staff, intake, link = await setup(db, Role.SUPER_ADMIN)
    other_firm = await firm(db, "Other accounting firm")
    request = {"expected_company_id": str(company.id), "idempotency_key": str(uuid4()), "body": "For original firm only."}
    async with api_for(db, staff) as api:
        assert (await api.post(path_for(intake.id), json=request)).status_code == 201
        link.company_id = other_firm.id
        await db.commit()
        assert (await api.post(path_for(intake.id), json=request)).status_code == 409
        assert (await api.get(path_for(intake.id))).json() == {
            "company_id": str(other_firm.id), "company_name": other_firm.name, "items": [],
        }
        assert (await api.post(path_for(intake.id), json={
            **request, "expected_company_id": str(other_firm.id), "idempotency_key": str(uuid4()),
        })).status_code == 201
        bucket = await db.get(Bucket, intake.bucket_id)
        bucket.archived_at = partner_workspace.now()
        await db.commit()
        assert (await api.get(path_for(intake.id))).status_code == 404
        assert (await api.post(path_for(intake.id), json=request)).status_code == 404


async def test_unassigned_intake_has_no_partner_audience(db):
    staff = await person(db, role=Role.LOAN_EXEC)
    intake = await lead(db, staff)
    async with api_for(db, staff) as api:
        assert (await api.get(path_for(intake.id))).status_code == 404
        response = await api.post(path_for(intake.id), json={
            "expected_company_id": str(uuid4()), "idempotency_key": str(uuid4()), "body": "No audience.",
        })
        assert response.status_code == 404
    assert await db.scalar(select(func.count()).select_from(PartnerFileComment)) == 0


async def test_partner_note_appears_in_same_staff_channel_and_stays_in_its_firm(db):
    company, member, staff, intake, link = await setup(db)
    same_firm_unassigned = await person(db, company)
    other_firm = await firm(db, "Another CPA firm")
    outsider = await person(db, other_firm, admin=True)
    await db.commit()
    notes = f"/partner-workspace/files/{intake.id}/notes"
    payload = {"body": "The updated bank statement is attached.", "idempotency_key": str(uuid4())}
    async with api_for(db, member) as api:
        reply = await api.post(notes, json=payload)
        assert reply.status_code == 201, reply.text
        note = reply.json()
        assert note["author_kind"] == "partner"
        assert note["author_name"] == member.name
        assert (await api.post(notes, json=payload)).json() == note
        assert (await api.post(notes, json={**payload, "body": "Changed"})).status_code == 409
        assert (await api.post(notes, json={**payload, "author_kind": "qc"})).status_code == 422
        assert (await api.get(notes)).json() == {"items": [note]}
    async with api_for(db, staff) as api:
        assert (await api.get(path_for(intake.id))).json()["items"] == [note]
        assert (await api.post(notes, json=payload)).status_code == 403
    for denied in (same_firm_unassigned, outsider):
        async with api_for(db, denied) as api:
            assert (await api.get(notes)).status_code == 404
            assert (await api.post(notes, json=payload)).status_code == 404
    link.company_id = other_firm.id
    await db.commit()
    async with api_for(db, outsider) as api:
        assert (await api.get(notes)).json() == {"items": []}
    assert await db.scalar(select(func.count()).select_from(PartnerFileComment)) == 1
