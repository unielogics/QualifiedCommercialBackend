"""Explicit form requests reach the online form instead of a PDF upload."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import (
    ApplicationCollectionTask,
    ApplicationProfile,
    ApplicationRequirementState,
)
from app.models.bucket import Bucket, BucketRequestedDocument
from app.models.file_event import FileEvent
from app.models.financial_form_link import FinancialFormLink
from app.models.financial_form_version import FinancialFormDraft, FinancialFormFamily
from app.models.user import User
from app.routers import application_collection, application_profiles
from app.routers import file_requests as routes
from app.schemas.file_request import FileRequestItem
from app.services import business_statements, collection_tasks, file_requests, financial_workspace
from app.tests._sqlite_schema import sqlite_session, sqlite_template

FORM_CASES = [("profit_and_loss", "p_and_l"), ("p_and_l", "p_and_l"), ("balance_sheet", "balance_sheet"),
    ("debt_schedule", "debt_schedule"), ("real_estate_schedule", "real_estate_schedule"), ("operating_plan", "operating_plan")]


@pytest.mark.parametrize("document_type,kind", FORM_CASES)
def test_explicit_form_maps_to_online_collection_while_document_stays_upload(document_type, kind):
    item = FileRequestItem(document_type=document_type, name="Requested financial information", collection_mode="form")
    config = file_requests.item_config(item, uuid4())
    assert item.online_form_kind == kind and config["form_kind"] == kind
    assert config["collection_mode"] == "form"
    document = item.model_copy(update={"collection_mode": "document"})
    assert document.online_form_kind is None and "form_kind" not in file_requests.item_config(document, uuid4())


@pytest.mark.parametrize("extra", [
    {"document_type": "bank_statement"}, {"quantity": 2}, {"unit": "months"},
    {"document_type": "pfs"}, {"document_type": "personal_financial_statement"},
])
def test_unsupported_form_or_unsafe_owner_scope_is_rejected_instead_of_silent_upload(extra):
    with pytest.raises(ValidationError):
        FileRequestItem(**{"document_type": "debt_schedule", "name": "Requested form", "collection_mode": "form", **extra})


def test_old_document_fingerprint_and_alias_identity_are_backward_compatible():
    payload = {"document_type": "profit_and_loss", "name": "Current profit and loss", "quantity": 1,
        "unit": "files", "subject": "business", "period": "current", "instructions": ""}
    item = FileRequestItem(**payload)
    expected = hashlib.sha256(json.dumps([payload], sort_keys=True).encode()).hexdigest()
    assert file_requests.batch_fingerprint([item]) == expected
    assert item.online_form_kind is None
    form = item.model_copy(update={"collection_mode": "form"})
    alias = form.model_copy(update={"document_type": "p_and_l"})
    assert file_requests.request_identity(form) == file_requests.request_identity(alias)
    assert file_requests.request_identity(form) != file_requests.request_identity(item)
    assert "online form" in file_requests.request_label(form)


@pytest.mark.asyncio
async def test_legacy_implicit_form_membership_keeps_its_existing_config_shape():
    request_id = uuid4()
    item = FileRequestItem(document_type="real_estate_schedule", name="Property schedule")
    state = SimpleNamespace(profile_id=uuid4(), requested_document_id=None, label="Property schedule",
        provenance={"file_request_id": str(request_id), "external_definition": {"requirement_kind": "form"}})
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    await file_requests.apply_memberships(db, state, {str(request_id): {"item": item.model_dump(exclude_none=True)}})
    assert state.provenance["collection_config"]["form_kind"] == "real_estate_schedule"
    assert "collection_mode" not in state.provenance["collection_config"]
    assert "collection_mode" not in state.provenance["request_item"]


@pytest.mark.asyncio
async def test_business_form_filing_uses_active_registry_identity_over_closed_or_misleading_name(monkeypatch):
    closed = SimpleNamespace(status="closed", name="Profit and loss", category="Financials", requirement_source={"form_kind": "p_and_l"})
    other = SimpleNamespace(status="requested", name="Profit and loss", category="Financials", requirement_source={"collection_config": {"form_kind": "balance_sheet"}})
    active = SimpleNamespace(status="requested", name="Custom financial response", category="Other", requirement_source={"collection_config": {"form_kind": "p_and_l"}})
    monkeypatch.setattr(business_statements, "_bucket_slots", AsyncMock(return_value=[closed, other, active]))
    assert await business_statements.slot_for_kind(SimpleNamespace(), SimpleNamespace(primary_bucket_id=uuid4()), "p_and_l") is active


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "financial_form_requests")


@pytest.fixture
async def env(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        bucket = Bucket(name="Example client room")
        actor = User(id=uuid4(), role=Role.SUPER_ADMIN, name="Example operator", email=f"{uuid4().hex}@example.com")
        db.add_all([bucket, actor])
        await db.flush()
        owner = ApplicationProfile(id=uuid4(), primary_bucket_id=bucket.id)
        db.add(owner)
        db.add(FileEvent(profile_id=owner.id, kind="operating_plan.goal_set", visibility="desk", title="Synthetic goal",
            notice_status="none", notice_recipients=[], meta={"amount": "18000", "currency": "USD", "revision": 1}))
        await db.flush()
        monkeypatch.setattr(routes.profiles, "load_profile", AsyncMock(return_value=owner))
        monkeypatch.setattr(routes, "_require_training_live_action", AsyncMock())
        monkeypatch.setattr("app.services.arf_channel.profile_uses_arf", AsyncMock(return_value=False))
        deliver = AsyncMock()
        monkeypatch.setattr(file_requests, "deliver_batch", deliver)
        monkeypatch.setattr(application_collection, "_public_application_room", AsyncMock(return_value=(SimpleNamespace(), owner)))

        async def workspace(*_args, **_kwargs):
            kind = _kwargs.pop("kind", None)
            if kind is None:
                return None
            family = FinancialFormFamily(id=uuid4(), profile_id=owner.id, kind=kind, identity_key="default",
                identity={}, label=kind, created_at=datetime.now(UTC))
            db.add(family)
            db.add(FinancialFormDraft(family_id=family.id, body=financial_workspace.empty_body(kind), revision=0,
                updated_at=datetime.now(UTC)))
            await db.flush()
            return {"family_id": str(family.id)}

        async def managed(_db, profile, kind, **_kwargs):
            family = (await db.execute(select(FinancialFormFamily).where(FinancialFormFamily.profile_id == profile.id,
                FinancialFormFamily.kind == kind))).scalars().first()
            return {"family_id": str(family.id)} if family else None

        monkeypatch.setattr("app.services.real_estate_forms.ensure_workspace", lambda *args, **kwargs: workspace(*args, kind="real_estate_schedule", **kwargs))
        monkeypatch.setattr("app.services.operating_plan_forms.ensure_workspace", lambda *args, **kwargs: workspace(*args, kind="operating_plan", **kwargs))
        monkeypatch.setattr("app.services.financial_workspace_legacy.managed_snapshot", managed)
        app = FastAPI()
        app.include_router(routes.router)
        app.include_router(application_collection.router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: actor
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield db, owner, client, deliver


@pytest.mark.asyncio
@pytest.mark.parametrize("document_type,kind", FORM_CASES)
async def test_actual_request_creates_form_task_and_public_link_targets_the_exact_kind(env, document_type, kind):
    db, owner, client, deliver = env
    request_id = str(uuid4())
    payload = {"request_id": request_id, "notify": False,
        "items": [{"document_type": document_type, "name": "Current financial information", "collection_mode": "form"}]}
    created = await client.post(f"/application-profiles/{owner.id}/file-requests", json=payload)
    assert created.status_code == 200, created.text
    state = (await db.execute(select(ApplicationRequirementState).where(ApplicationRequirementState.profile_id == owner.id))).scalar_one()
    task = (await db.execute(select(ApplicationCollectionTask).where(ApplicationCollectionTask.profile_id == owner.id))).scalar_one()
    assert state.provenance["requirement_kind"] == "form" and task.action_type == "complete_form"
    # Native publication must file into this exact task's destination, even
    # with a custom label that contains no document-type keywords.
    filed_slot = await application_profiles._requested_slot(db, owner, kind)
    assert filed_slot is not None and filed_slot.id == state.requested_document_id
    assert filed_slot.requirement_source["form_kind"] == kind
    # Readiness stores the same registry identity inside collection_config.
    # Losing the convenience top-level key must not create a second slot.
    filed_slot.requirement_source = {key: value for key, value in filed_slot.requirement_source.items() if key != "form_kind"}
    await db.flush()
    assert (await application_profiles._requested_slot(db, owner, kind)).id == state.requested_document_id
    assert collection_tasks.task_read(task, public=True)["config"]["form_kind"] == kind
    assert task.automation_approved and task.assignee == "borrower"
    link_response = await client.post(f"/application-rooms/synthetic-room/collection-tasks/{task.id}/form-link", json={"passcode": "123456"})
    assert link_response.status_code == 200, link_response.text
    assert f"/forms/{kind}/" in link_response.json()["url"]
    links = (await db.execute(select(FinancialFormLink))).scalars().all()
    assert len(links) == 1 and links[0].profile_id == owner.id and links[0].kind == kind
    if kind in {"operating_plan", "real_estate_schedule"}:
        family = await db.get(FinancialFormFamily, links[0].financial_family_id)
        assert family.profile_id == owner.id and family.kind == kind
    assert (await client.post(f"/application-profiles/{owner.id}/file-requests", json=payload)).status_code == 200
    assert (await db.execute(select(func.count()).select_from(BucketRequestedDocument))).scalar_one() == 1
    changed = {**payload, "items": [{**payload["items"][0], "collection_mode": "document"}]}
    assert (await client.post(f"/application-profiles/{owner.id}/file-requests", json=changed)).status_code == 409
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_pdf_request_cannot_open_a_form_and_form_route_rechecks_profile_and_permission(env):
    db, owner, client, deliver = env
    response = await client.post(f"/application-profiles/{owner.id}/file-requests", json={"request_id": str(uuid4()), "notify": False,
        "items": [{"document_type": "profit_and_loss", "name": "Client P&L PDF"}]})
    assert response.status_code == 200
    task = (await db.execute(select(ApplicationCollectionTask))).scalar_one()
    assert task.action_type == "upload_documents" and "form_kind" not in task.config
    route = f"/application-rooms/synthetic-room/collection-tasks/{task.id}/form-link"
    assert (await client.post(route, json={"passcode": "123456"})).status_code == 404
    task.action_type, task.config = "complete_form", {**task.config, "form_kind": "p_and_l"}
    task.automation_approved = False
    await db.flush()
    assert (await client.post(route, json={"passcode": "123456"})).status_code == 404
    task.automation_approved, task.profile_id = True, uuid4()
    await db.flush()
    assert (await client.post(route, json={"passcode": "123456"})).status_code == 404
    assert (await db.execute(select(func.count()).select_from(FinancialFormLink))).scalar_one() == 0
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("document_type", ["real_estate_schedule", "operating_plan"])
async def test_legacy_implicit_form_can_strengthen_to_multiple_uploads(env, document_type):
    db, owner, client, deliver = env
    for quantity in (1, 2):
        response = await client.post(f"/application-profiles/{owner.id}/file-requests", json={"request_id": str(uuid4()), "notify": False,
            "items": [{"document_type": document_type, "name": "Current financial information", "quantity": quantity}]})
        assert response.status_code == 200, response.text
    state = (await db.execute(select(ApplicationRequirementState))).scalar_one()
    tasks = (await db.execute(select(ApplicationCollectionTask).where(ApplicationCollectionTask.status != "cancelled"))).scalars().all()
    assert state.provenance["requirement_kind"] == "document"
    assert "form_kind" not in state.provenance["collection_config"]
    assert "collection_mode" not in state.provenance["collection_config"]
    assert len(tasks) == 1 and tasks[0].action_type == "upload_documents"
    assert tasks[0].config["minimum_count"] == 2
    assert "form_kind" not in tasks[0].config
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_overlapping_debt_upload_membership_does_not_erase_explicit_online_form(env):
    db, owner, client, _deliver = env
    for mode in ("form", "document"):
        response = await client.post(f"/application-profiles/{owner.id}/file-requests", json={"request_id": str(uuid4()), "notify": False,
            "items": [{"document_type": "debt_schedule", "name": "Business debt schedule", "collection_mode": mode}]})
        assert response.status_code == 200, response.text
    state = (await db.execute(select(ApplicationRequirementState))).scalar_one()
    task = (await db.execute(select(ApplicationCollectionTask))).scalar_one()
    assert state.provenance["requirement_kind"] == "form" and task.action_type == "complete_form"
    assert task.config["form_kind"] == "debt_schedule"


@pytest.mark.asyncio
async def test_explicit_owner_pfs_form_rejected_before_mutation_or_notification(env):
    db, owner, client, deliver = env
    response = await client.post(f"/application-profiles/{owner.id}/file-requests", json={"request_id": str(uuid4()), "notify": False,
        "items": [{"document_type": "pfs", "name": "Primary owner PFS", "subject": "Example Owner", "collection_mode": "form"}]})
    assert response.status_code == 422 and "owner-specific" in response.text
    assert (await db.execute(select(func.count()).select_from(ApplicationRequirementState))).scalar_one() == 0
    deliver.assert_not_awaited()
