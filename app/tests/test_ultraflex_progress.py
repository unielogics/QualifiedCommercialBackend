"""Synthetic UltraFlex leads only. Nothing is sent to customers or providers."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.enums import Role
from app.models.bucket import BucketFile, BucketUploadLink
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import dealer_ai_intake, operator_files
from app.routers.dealer_ai_intake_routes.admin import list_dealer_ai_leads
from app.services import ultraflex_sessions as service
from app.services.ultraflex_progress import PROGRESS_KEY, STEPS, saved_steps, staff_progress
from app.tests.test_ultraflex_application import _set_uploads
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)

START = {
    "application_flow": "banking_first", "verification_flow": "sms_first",
    "contact": {"email": CONTACT["email"], "phone": CONTACT["phone"]},
    "privacy_acknowledged": True, "source_path": "/es/ultraflex", "locale": "es",
    "guide_source": "application_checklist", "amount_requested": 87000,
}
BUSINESS = {
    "legal_name": "Synthetic Company", "entity_type": "llc",
    "address": {"line1": "1 Test Street", "city": "Orlando", "state": "FL", "zip": "32801"},
}


async def test_start_requires_permission_and_valid_initial_amount(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        for invalid in ({"privacy_acknowledged": False}, {"contact": {"email": CONTACT["email"]}},
                        *({"amount_requested": n} for n in (0, 49000, 50001, 251000, True, "50000"))):
            assert (await client.post(f"{URL}/start", json={**START, **invalid})).status_code == 422
    for model in (Client, UltraFlexDraft, PublicUnderwritingIntake):
        assert await db.scalar(select(func.count()).select_from(model)) == 0
    deliveries.assert_not_called()


@pytest.mark.parametrize("guide", ["loan_basics", "application_checklist", "approval_readiness"])
async def test_unverified_start_is_one_incomplete_staff_file(staged_app, guide):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json={**START, "guide_source": guide})
        assert response.status_code == 200, response.text
        assert guide not in response.text and "saved_steps" not in response.text
        assert response.json()["loan"]["amount_requested"] == "87000"
        repeat = await client.post(f"{URL}/start", json={**START, "guide_source": "loan_basics", "amount_requested": 50000})
        assert repeat.json() == response.json()
        revision = response.json()["revision"]
        assert (await client.patch(URL, json={"revision": revision, "guide_source": "approval_readiness"})).status_code == 422
        intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
        assert intake.intake_state["signup_attribution"] == {"page": "/es/ultraflex"}
        assert intake.intake_state["ultraflex_guide_source"] == guide
        assert intake.outcome_status == "screening" and intake.requested_loan_amount == 87000
        assert dealer_ai_intake._client_safe_intake_state(intake.intake_state) is None
        staff = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
        row, = await operator_files._intake_rows(staff, db)
        assert row.ultraflex_guide_source == guide and row.public_page == START["source_path"]
        assert row.ultraflex_progress_stage == "started" and row.ultraflex_last_saved_at
        assert row.ultraflex_email_verified is False and row.ultraflex_sms_verified is False
        assert row.ultraflex_completion_pct == 10 and row.ultraflex_completed_steps == ["contact"]
        assert row.amount == 87000
        lead, = (await list_dealer_ai_leads(user=staff, db=db)).items
        assert lead.id == intake.id and lead.ultraflex_guide_source == guide
        assert lead.ultraflex_completion_pct == 10 and lead.ultraflex_progress_stage == "started"
        external, = await operator_files._intake_rows(SimpleNamespace(role=Role.CLIENT, client=SimpleNamespace(id=intake.client_id)), db)
        assert external.ultraflex_guide_source is external.ultraflex_completion_pct is external.ultraflex_sms_verified is None
        patch = {"revision": revision, "business": BUSINESS, "business_confirmed": True,
                 "loan": {"annual_revenue": 400000, "purpose": "expansion", "use_of_funds": ["expansion"]}}
        updated = await client.patch(URL, json=patch)
        assert updated.status_code == 200, updated.text
        assert updated.json()["loan"]["amount_requested"] == "87000"
        assert "completion_pct" not in updated.text and guide not in updated.text
        assert (await client.patch(URL, json=patch)).status_code == 409
        row, = await operator_files._intake_rows(staff, db)
        assert row.title == BUSINESS["legal_name"] and row.amount == 87000
        assert row.ultraflex_progress_stage == "verification"
        assert row.ultraflex_completed_steps == ["contact", "business", "loan"]
        assert row.ultraflex_completion_pct == 30 and row.ultraflex_guide_source == guide
        cleared = await client.patch(URL, json={"revision": updated.json()["revision"],
            "loan": {"amount_requested": 250000, "purpose": None}})
        assert "purpose" not in cleared.json()["loan"]
        assert cleared.json()["loan"]["annual_revenue"] == "400000"
        row, = await operator_files._intake_rows(staff, db)
        assert row.ultraflex_completion_pct == 20 and row.amount == 250000
        assert await db.scalar(select(func.count()).select_from(Client)) == 1
        for model in (BucketUploadLink, QuiditySubmission):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
        intake = await db.scalar(select(PublicUnderwritingIntake))
        intake.archived_at = datetime.now(UTC)
        await db.commit()
        archived, = await operator_files._intake_rows(staff, db)
        assert archived.ultraflex_progress_stage is None
    deliveries.assert_not_called()


@pytest.mark.parametrize("extra", [
    {"guide_source": "applicant@example.com"}, {"guide_source": ["loan_basics"]},
    {"campaign_attribution": {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_search", "utm_content": "core_en"}},
    {"campaign_attribution": {"offer_visit_id": str(uuid4())}},
])
async def test_no_unknown_guide_or_double_attribution(staged_app, extra):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json={**START, **extra})
        assert response.status_code == 200, response.text
        intake = await db.scalar(select(PublicUnderwritingIntake))
        assert "ultraflex_guide_source" not in intake.intake_state
        tags = intake.intake_state["signup_attribution"]
        assert tags["page"] == START["source_path"]
        assert ("utm_campaign" in tags or "offer_visit_ref" in tags) == ("campaign_attribution" in extra)
        assert "guide_source" not in (await staff_progress(db, [intake]))[intake.id]
    deliveries.assert_not_called()


async def test_statement_progress_and_unsaved_history_are_read_only(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        started = await client.post(f"{URL}/start", json=START)
        await client.patch(URL, json={"revision": started.json()["revision"], "business": BUSINESS, "business_confirmed": True})
        await verify(client, deliveries, "sms", code_length=4)
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 200
        intake = await db.scalar(select(PublicUnderwritingIntake))
        draft = await db.scalar(select(UltraFlexDraft))
        await _set_uploads(db, intake, str(uuid4()), statements=2)
        async def steps():
            return (await staff_progress(db, [intake]))[intake.id]["completed_steps"]

        assert await steps() == ["contact", "business", "verification", "pin"]
        plaid = BucketFile(bucket_id=intake.bucket_id, source_kind="plaid", plaid_statement_id="synthetic",
            file_name="statement.pdf", s3_key="synthetic/test.pdf", content_type="application/pdf",
            content_hash=f"{1:064x}", size_bytes=128, status="uploaded")
        db.add(plaid)
        await db.commit()
        assert "statements" not in await steps()  # duplicate content
        plaid.content_hash = f"{9:064x}"
        await db.commit()
        assert (await steps())[-1] == "statements"
        service.set_banking_result(draft, "review_needed", complete=True)
        await service.sync_progress(db, draft)
        await db.commit()
        assert (await steps())[-2:] == ["statements", "banking"]
        old = deepcopy(intake.intake_state)
        del old[PROGRESS_KEY]["saved_steps"]
        intake.intake_state = old
        await db.commit()
        assert (await steps())[-2:] == ["statements", "banking"]
        assert "saved_steps" not in intake.intake_state[PROGRESS_KEY] and not db.dirty
        plaid.deleted_at = datetime.now(UTC)
        await db.commit()
        assert await steps() == ["contact", "business", "verification", "pin", "banking"]


async def test_final_bank_recheck_and_submission_receipt_override_stale_milestones():
    state = {
        "experience_mode": "ultraflex_staged",
        PROGRESS_KEY: {"stage": "application", "saved_steps": ["contact", "business", "banking"]},
        "ultraflex_application": {"bank_outcome": "not_matched"},
    }
    intake = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), intake_state=state)
    unmatched = (await staff_progress(None, [intake]))[intake.id]
    assert unmatched["completed_steps"] == ["contact", "business"]
    state[PROGRESS_KEY]["stage"] = "enhanced"
    state["ultraflex_application"]["enhanced_program"] = "small_business_ez_term"
    enhanced = (await staff_progress(None, [intake]))[intake.id]
    assert enhanced["progress_stage"] == "enhanced" and enhanced["completion_pct"] == 20
    state["ultraflex_application"] = {"submitted_at": datetime.now(UTC).isoformat()}
    submitted = (await staff_progress(None, [intake]))[intake.id]
    assert submitted["progress_stage"] == "submitted" and submitted["completion_pct"] == 100


def test_no_duplicate_email_credit_or_false_submission():
    draft = SimpleNamespace(
        email=CONTACT["email"], phone=CONTACT["phone"], email_verified_at=datetime.now(UTC),
        sms_verified_at=None, pin_configured_at=datetime.now(UTC), room_link_id=uuid4(),
        submitted_at=None, business={"confirmed": True}, applicant_role="representative",
        verification={"flow": "sms_first", "sms_fallback": True, "application_flow": "banking_first",
                      "applicant": {"first_name": "Avery", "last_name": "Reed"}, "bank_outcome": "not_matched", "banking_complete": True},
        owners=[{**START["contact"], "first_name": "Morgan", "last_name": "Lane", "ownership_percentage": 99}],
        loan={"amount_requested": 50000, "annual_revenue": 120000, "use_of_funds": ["expansion"], "purpose": "expansion"},
    )
    assert saved_steps(draft, {}) == ["contact", "business", "verification", "pin", "applicant", "loan"]
    draft.owners[0]["ownership_percentage"] = 100
    assert "owners" in saved_steps(draft, {})
    assert "submitted" not in saved_steps(draft, {})
    draft.applicant_role = "owner"
    draft.submitted_at = datetime.now(UTC)
    assert saved_steps(draft, {}) == list(STEPS)
