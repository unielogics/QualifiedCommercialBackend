"""Real database checks across website capture, ordinary Pipeline and staff review."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import func, select

from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.blueprint import BlueprintSnapshot
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.user import User
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.routers import operator_files as files
from app.routers import quidity_reviews as wc
from app.schemas.operator_file import PlaybookReview
from app.services import pipeline_intake, pipeline_leads, working_capital_alerts
from app.services.application_pages import WORKING_PAGE, form_attribution, page_fields, public_path
from app.services.intake_source import source_for_intake
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file
from app.tests.test_working_capital_review_queue import request, sample


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "pipeline_leads")


@pytest.fixture
async def desk(template, tmp_path, monkeypatch):
    async with sqlite_session(template, tmp_path) as db:
        staff = User(role=Role.SUPER_ADMIN, email="staff@example.test", clerk_id="staff")
        db.add(staff)
        await db.commit()
        wc._STARTS.clear()
        monkeypatch.setattr(
            wc.quidity_published_screen, "load_published_policy", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            wc.quidity_published_screen,
            "intake_closed_without_policy",
            AsyncMock(return_value=False),
        )
        yield db, staff
        wc._STARTS.clear()


async def _list(db, user, **kwargs):
    return await files.list_operator_files(
        user, db, vertical="all", origin="all", q=None, limit=1, **kwargs
    )


async def test_website_to_pipeline_and_staff_review(desk):
    db, staff = desk
    bg = BackgroundTasks()
    payload = sample(source_path="/es" + WORKING_PAGE, locale="es", requested_amount=42000)
    response = await wc.receive(payload, request(), db, bg)
    assert (
        await wc.receive(payload.model_copy(update={"source_path": None}), request(), db, bg)
        == response
    )
    assert len(bg.tasks) == 1
    for model in (Review, Profile, Client, Bucket, Alert, Intake):
        assert await db.scalar(select(func.count()).select_from(model)) == 1
    intake = await db.scalar(select(Intake))
    assert "credit_score" not in str(intake.intake_state)
    assert intake.requested_loan_amount == 42000
    page = await _list(db, staff)
    assert page.rollup.total == 1
    row = page.items[0]
    assert row.public_page == "/es" + WORKING_PAGE and not row.public_page_inferred
    assert row.working_capital_review.id == response["reference"]
    assert row.working_capital_review.email_status == "pending"
    assert row.working_capital_review.status == "received"
    assert row.intake_id == intake.id and row.client_id == intake.client_id
    assert (await wc.get_review(response["reference"], db, staff))["intake_id"] == intake.id
    saved = await wc.verify(
        response["reference"],
        wc.Verification(
            note="Need confirmation of activity.",
            expected_revision=0,
            facts={},
        ),
        db,
        staff,
    )
    assert saved["public_page"] == row.public_page
    assert (await _list(db, staff)).items[0].working_capital_review.status == "needs_information"
    assert not await db.scalar(working_capital_alerts._pending())


async def test_historical_link_is_idempotent_and_preserves_existing_file(desk):
    db, staff = desk
    client = Client(name="Existing owner", email="owner@example.test")
    bucket = Bucket(name="Existing file", bucket_type="business_capital_referral")
    db.add_all([client, bucket])
    await db.flush()
    old_client, old_bucket = client.id, bucket.id
    profile = Profile(
        client_id=old_client,
        primary_bucket_id=old_bucket,
        vertical="main_street",
        funding_category=wc.PROGRAM,
        is_draft=True,
    )
    db.add(profile)
    await db.flush()
    review = Review(
        id=uuid4(),
        profile_id=profile.id,
        request_hash="b" * 64,
        status="received",
        consent={"disclosure": "working-capital-contact-v1"},
        screening={},
        initial_screening={},
        applicant_data=sample().model_dump(mode="json"),
    )
    db.add(review)
    await db.flush()
    assert (await pipeline_intake.reconcile_pipeline_leads(db))["conflicts"] == 1
    assert profile.intake_id is None
    client.email = review.applicant_data["email"]
    await db.commit()
    lead, _, p = await _file(
        db,
        referral_source="capital_blueprint",
        source_kind="public_form",
        intake_state={"experience_mode": "blueprint"},
    )
    db.add(BlueprintSnapshot(intake_id=lead.id, profile_id=p.id, input_fingerprint="a" * 64))
    await _file(
        db,
        referral_source="capital_blueprint",
        source_kind="public_form",
        intake_state={"experience_mode": "blueprint"},
        archived=True,
    )
    await db.commit()
    assert await pipeline_intake.reconcile_pipeline_leads(db) == {
        "linked": 1,
        "working_capital": 1,
        "playbook_signup": 0,
        "playbook_completed": 1,
        "conflicts": 0,
    }
    await db.commit()
    assert not any((await pipeline_intake.reconcile_pipeline_leads(db)).values())
    assert await db.scalar(select(func.count()).select_from(Alert)) == 2
    linked = await db.get(Intake, profile.intake_id)
    assert linked.client_id == old_client and linked.bucket_id == old_bucket
    assert not source_for_intake(linked)["recorded"]
    assert page_fields(linked) == {"public_page": WORKING_PAGE, "public_page_inferred": True}
    page = await _list(db, staff)
    assert page.rollup.total == 2
    rows = page.items + (await _list(db, staff, offset=1)).items
    assert {r.intake_id for r in rows} == {lead.id, linked.id}
    assert next(r for r in rows if r.playbook_lead).playbook_lead.stage == "completed"
    assert next(r for r in rows if r.working_capital_review).working_capital_review.id == review.id


async def test_signup_review_then_completion_cannot_be_cleared_from_stale_tab(desk):
    db, staff = desk
    lead, _, _ = await _file(
        db,
        referral_source="capital_blueprint",
        source_kind="public_form",
        intake_state={
            "experience_mode": "blueprint",
            "signup_attribution": {"page": "/es/funding-playbook"},
        },
    )
    await db.commit()
    assert (await pipeline_intake.reconcile_pipeline_leads(db))["playbook_signup"] == 1
    await db.commit()
    row = (await _list(db, staff)).items[0]
    assert row.playbook_lead.stage == "signup" and row.public_page == "/es/funding-playbook"
    payload = PlaybookReview(alert_id=row.playbook_lead.alert_id)
    with pytest.raises(HTTPException) as denied:
        await files.acknowledge_playbook(lead.id, payload, User(role=Role.CLIENT), db)
    assert denied.value.status_code == 403
    for _ in range(2):
        assert (await files.acknowledge_playbook(lead.id, payload, staff, db)).acknowledged_at
    assert (
        await db.scalar(
            select(func.count())
            .select_from(Activity)
            .where(Activity.kind == "funding_playbook.reviewed")
        )
        == 1
    )
    completed = await working_capital_alerts.queue_playbook(db, lead.id, completed=True)
    await db.commit()
    with pytest.raises(HTTPException) as stale:
        await files.acknowledge_playbook(lead.id, payload, staff, db)
    assert stale.value.status_code == 409
    await pipeline_leads.decorate_leads(db, User(role=Role.LOAN_EXEC), [row])
    assert row.playbook_lead.alert_id == completed and not row.playbook_lead.acknowledged_at
    assert row.playbook_lead.email_status is None
    assert await db.scalar(working_capital_alerts._pending_playbooks()) == lead.id
    saved = await files.acknowledge_playbook(lead.id, PlaybookReview(alert_id=completed), staff, db)
    assert saved.acknowledged_at and saved.stage == "completed"
    assert not await db.scalar(working_capital_alerts._pending_playbooks())
    assert lead.intake_state["experience_mode"] == "blueprint"


def test_form_pages_never_project_external_private_or_query_urls():
    assert (
        public_path("https://www.qualifiedcommercial.com/es/funding-playbook?token=abc#form")
        == "/es/funding-playbook"
    )
    assert public_path("/room/secret") is None
    assert public_path("//outside.example/funding-playbook") is None
    assert public_path("https://app.qualifiedcommercial.com/funding-playbook") is None
    for invalid in (
        "/funding-playbook",
        "/room/token",
        "https://other.example",
        WORKING_PAGE + "?token=x",
    ):
        assert form_attribution("working", invalid) == {}
    assert form_attribution("business", "/es/financing/business-capital") == {
        "page": "/es/financing/business-capital"
    }
    assert page_fields(SimpleNamespace(intake_state={}))["public_page"] is None
