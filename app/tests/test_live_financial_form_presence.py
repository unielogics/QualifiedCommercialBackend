"""Saved forms are present without promoting drafts into current earnings."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketRequestedDocument
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.schemas import earnings_improvement, earnings_plan_v2
from app.services import (
    financial_form_presence,
    financial_workspace,
    operating_plan_forms,
    operating_plan_service,
)
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_operating_plan_service import cockpit, proposal

AT = datetime(2026, 12, 4, 15, tzinfo=UTC)


def records(body=None, *, published=False, revision=1, status="published"):
    body = deepcopy(body if body is not None else proposal())
    family = SimpleNamespace(id=uuid4(), current_version_id=None)
    version = SimpleNamespace(id=uuid4(), family_id=family.id, body=deepcopy(body), created_at=AT,
        version_number=2, status=status, pdf_file_id=None) if published else None
    if version:
        family.current_version_id = version.id
    draft = SimpleNamespace(family_id=family.id, body=body, revision=revision, updated_at=AT)
    return family, version, draft


@pytest.mark.parametrize("body", [earnings_improvement.empty_body(), earnings_plan_v2.empty_body()])
def test_untouched_empty_form_does_not_claim_saved_work_or_completion(body):
    family, _, draft = records(body, revision=0)
    result = operating_plan_service.form_presence(family, None, draft)
    assert result["state"] == "not_started"
    assert not result["has_saved_draft"] and not result["has_published_version"]
    assert result["family_id"] == str(family.id)


@pytest.mark.parametrize("revision", [0, 3])
def test_populated_or_explicitly_saved_form_is_a_working_draft_not_missing(revision):
    family, _, draft = records(revision=revision)
    before = deepcopy(draft.body)
    result = operating_plan_service.form_presence(family, None, draft)
    assert result["state"] == "working_draft" and result["has_saved_draft"]
    assert not result["has_published_version"]
    assert result["draft_revision"] == revision and result["draft_updated_at"] == AT.isoformat()
    assert draft.body == before
    assert set(result) == {"kind", "state", "family_id", "draft_revision", "draft_updated_at",
        "published_version_id", "published_saved_at", "has_saved_draft", "has_published_version"}


def test_saved_v2_plan_presence_has_no_private_note_actor_or_review_receipts():
    body = earnings_plan_v2.empty_body()
    body["business_name"] = "Example therapy business"
    family, _, draft = records(body)
    draft.body["notes"] = "PRIVATE NOTE"
    result = operating_plan_service.form_presence(family, None, draft)
    assert result["state"] == "working_draft" and result["kind"] == "operating_plan"
    assert "PRIVATE NOTE" not in str(result)
    assert "body" not in result and "reviewed_by_user_id" not in result


@pytest.mark.parametrize("status", ["published", "client_submitted"])
def test_publication_and_newer_saved_draft_remain_distinct(status):
    family, version, draft = records(published=True, status=status)
    result = operating_plan_service.form_presence(family, version, draft)
    assert result["state"] == status and result["has_published_version"]
    assert result["published_version_id"] == str(version.id)
    draft.body["business_name"] = "Edited working disclosure"
    changed = operating_plan_service.form_presence(family, version, draft)
    assert changed["state"] == "working_draft"
    assert changed["published_version_id"] == result["published_version_id"]
    assert version.body["business_name"] != draft.body["business_name"]


@pytest.mark.asyncio
async def test_saved_draft_never_changes_published_context_evaluation_or_applies_candidate():
    family, _, draft = records()
    draft.body["adjustments"][0]["status"] = "approved"
    draft.body["adjustments"][0]["proposed_amount"] = 0
    profile = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=draft), add=AsyncMock(), flush=AsyncMock())
    with patch.object(financial_workspace, "existing_family", AsyncMock(return_value=None)):
        baseline = await operating_plan_service.published_context(db, profile, cockpit())
    with patch.object(financial_workspace, "existing_family", AsyncMock(return_value=family)):
        current = await operating_plan_service.published_context(db, profile, cockpit())
    assert current["available"] is False and current["state"] == "not_started"
    assert current["evaluation"] == baseline["evaluation"]
    assert current["form_presence"]["state"] == "working_draft"
    db.add.assert_not_called()
    db.flush.assert_not_awaited()


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "live_financial_forms")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


@pytest.mark.asyncio
async def test_actual_read_is_exact_profile_scoped_and_does_not_seed_or_mutate_a_form(db):
    profile = ApplicationProfile(id=uuid4(), primary_bucket_id=uuid4())
    family = FinancialFormFamily(id=uuid4(), profile_id=profile.id, kind="operating_plan", identity_key="default",
        identity={}, label=operating_plan_forms.LABEL, created_at=AT)
    draft = FinancialFormDraft(family_id=family.id, body=proposal(), revision=4, updated_at=AT)
    db.add_all([profile, family, draft])
    await db.flush()
    previous = deepcopy(draft.body)
    result = await operating_plan_service.published_context(db, profile, cockpit())
    assert result["form_presence"]["family_id"] == str(family.id)
    assert result["form_presence"]["state"] == "working_draft" and not result["available"]
    other = SimpleNamespace(id=uuid4())
    assert (await operating_plan_service.published_context(db, other, cockpit()))["form_presence"]["state"] == "not_started"
    assert (await db.execute(select(func.count()).select_from(FinancialFormVersion))).scalar_one() == 0
    assert (await db.execute(select(func.count()).select_from(FinancialFormFamily))).scalar_one() == 1
    assert draft.body == previous and draft.revision == 4 and not db.new and not db.dirty


def slot(bucket, name, *, key=None, status="requested", source=None, category="Financials"):
    return BucketRequestedDocument(id=uuid4(), bucket_id=bucket, name=name, category=category,
        status=status, requirement_key=key, requirement_source=source or {}, created_at=AT)


@pytest.mark.asyncio
async def test_legacy_filename_slot_is_reused_only_within_exact_bucket_and_not_other_scoped_requests(db):
    profile = SimpleNamespace(primary_bucket_id=uuid4())
    name = "Example_therapy_Operating_expenses_and_earnings_plan_2026-12-04.pdf"
    foreign = slot(uuid4(), name)
    scoped = slot(profile.primary_bucket_id, name, key="staff_request_previous_year",
        source={"collection_config": {"document_type": "operating_plan", "period": "2025"}})
    closed = slot(profile.primary_bucket_id, name, key=operating_plan_forms.REQUIREMENT_KEY, status="closed")
    legacy = slot(profile.primary_bucket_id, name)
    db.add_all([foreign, scoped, closed, legacy])
    await db.flush()
    assert await operating_plan_forms.requested_slot(db, profile) is legacy
    assert legacy.requirement_key is None and scoped.requirement_key == "staff_request_previous_year"
    canonical = slot(profile.primary_bucket_id, operating_plan_forms.LABEL, key=operating_plan_forms.REQUIREMENT_KEY)
    db.add(canonical)
    await db.flush()
    assert await operating_plan_forms.requested_slot(db, profile) is canonical
    assert not db.dirty


@pytest.mark.asyncio
async def test_generic_expenses_or_conflicting_form_kind_never_become_an_earnings_plan(db):
    profile = SimpleNamespace(primary_bucket_id=uuid4())
    db.add_all([slot(profile.primary_bucket_id, "Operating expenses.pdf"),
        slot(profile.primary_bucket_id, operating_plan_forms.LABEL, source={"form_kind": "debt_schedule"}),
        slot(profile.primary_bucket_id, operating_plan_forms.LABEL, status="not_applicable"),
        slot(profile.primary_bucket_id, operating_plan_forms.LABEL, source={"cancelled_at": AT.isoformat()})])
    await db.flush()
    assert await operating_plan_forms.requested_slot(db, profile) is None


@pytest.mark.parametrize("kind", financial_form_presence.KINDS)
def test_other_saved_forms_have_the_same_receipt_without_publishing_figures(kind):
    body = financial_workspace.empty_body(kind)
    family, version, draft = records(body, revision=2)
    result = financial_form_presence.project(family, version, draft, kind=kind)
    assert result["kind"] == kind and result["state"] == "working_draft"
    assert result["has_saved_draft"] and not result["has_published_version"]
    assert "body" not in result and "value" not in result


@pytest.mark.asyncio
async def test_all_form_receipts_are_batched_exact_profile_and_separate_owner_families(db):
    profile_id, other_profile = uuid4(), uuid4()
    for kind, owner in (("p_and_l", "business"), ("debt_schedule", "business"), ("pfs", "owner-one"), ("pfs", "owner-two")):
        family = FinancialFormFamily(id=uuid4(), profile_id=profile_id, kind=kind, identity_key=owner,
            identity={"private_owner": owner}, label=kind, created_at=AT)
        draft = FinancialFormDraft(family_id=family.id, body=financial_workspace.empty_body(kind), revision=1, updated_at=AT)
        db.add_all([family, draft])
    foreign = FinancialFormFamily(id=uuid4(), profile_id=other_profile, kind="balance_sheet", identity_key="other",
        identity={}, label="Other file", created_at=AT)
    db.add(foreign)
    await db.flush()
    with patch.object(db, "execute", AsyncMock(wraps=db.execute)) as query:
        result = await financial_form_presence.for_profile(db, profile_id)
    assert query.await_count == 1
    assert len(result["pfs"]) == 2 and len({row["family_id"] for row in result["pfs"]}) == 2
    assert len(result["p_and_l"]) == len(result["debt_schedule"]) == 1
    assert result["balance_sheet"] == result["operating_plan"] == []
    assert "private_owner" not in str(result) and str(foreign.id) not in str(result)
    assert all(row["state"] == "working_draft" for rows in result.values() for row in rows)
    assert not db.new and not db.dirty
