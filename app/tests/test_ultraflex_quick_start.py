"""The first step reuses the protected draft and its only staff file."""

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select

from app.enums import Role
from app.models.application_profile import ApplicationOwner
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import operator_files, ultraflex_application
from app.tests.test_ultraflex_progress import BUSINESS, START
from app.tests.test_ultraflex_sessions import (
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    verify,
)

PERSON = {"first_name": "Ana María", "last_name": "O’Neill"}
QUICK = {**PERSON, "business_name": "Taller de prueba LLC"}
BODY = {
    **START, "quick_start": QUICK, "guide_search_handoff": True,
    "guide_ad_metadata": {"campaign_id": "9876543211234567", "ad_group_id": "112233", "ad_id": "9007199254740993"},
}


async def test_quick_start_requires_a_person_and_permission_not_a_role(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        for changes in [
            {"privacy_acknowledged": False}, {"amount_requested": None}, {"verification_flow": None},
            {"applicant_role": "owner"}, {"quick_start": {**QUICK, "business_name": " "}},
            {"quick_start": {**QUICK, "first_name": "UltraFlex", "last_name": "applicant"}},
            {"quick_start": {**QUICK, "last_name": "Solicitante"}},
            {"quick_start": {**QUICK, "first_name": "First", "last_name": "Last"}},
            {"quick_start": {**QUICK, "role": "owner"}},
            {"quick_start": {**QUICK, "business_name": " . "}},
            {"contact": {**START["contact"], "full_name": "Different Name"}},
        ]:
            response = await client.post(f"{URL}/start", json={**BODY, **changes})
            assert response.status_code == 422 and "Ana" not in response.text
    assert not await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake))
    deliveries.assert_not_called()


async def test_verified_contact_visible_before_ein_and_protected_resume(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    app.include_router(ultraflex_application.router, prefix="/api/v1/public/small-business-loans")
    staff = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
    async with browser(app) as client, browser(app) as other:
        start = await client.post(f"{URL}/start", json=BODY)
        assert start.status_code == 200, start.text
        initial = start.json()
        assert initial["initial_contact"] == PERSON and not initial.get("applicant")
        assert initial["business"] == {"legal_name": QUICK["business_name"]}
        assert not initial["business_confirmed"] and not initial["banking_ready"]
        assert initial["contact"]["full_name"] == "Ana María O’Neill"
        assert (await client.post(f"{URL}/start", json={**BODY, "amount_requested": 100000})).json() == initial
        assert (await other.post(f"{URL}/start", json=BODY)).status_code == 409
        assert (await other.get(URL)).status_code == 401
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 403
        deliveries.assert_not_called()
        verified = await verify(client, deliveries, "sms", code_length=4)
        assert verified["stage"] == "pin"
        draft = (await db.scalars(select(UltraFlexDraft))).one()
        intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
        assert draft.intake_id == intake.id and intake.full_name == "Ana María O’Neill"
        assert intake.outcome_status == "screening" and not draft.submitted_at and not draft.applicant_role
        assert intake.intake_state["signup_attribution"]["ad_metadata"]["ad_id"] == "9007199254740993"
        assert intake.intake_state["signup_attribution"]["utm_campaign"] == "ultraflex_search"
        (row,) = await operator_files._intake_rows(staff, db)
        assert row.title == QUICK["business_name"] and row.amount == BODY["amount_requested"]
        assert row.ultraflex_completed_steps == ["contact", "verification"] and row.ultraflex_sms_verified
        assert not row.ultraflex_email_verified and row.ultraflex_guide_source == BODY["guide_source"]
        assert row.ultraflex_completion_pct == 20
        protected = (await client.post(f"{URL}/pin", json={"pin": PIN})).json()
        assert protected["stage"] == "business" and not protected["banking_ready"]
        (row,) = await operator_files._intake_rows(staff, db)
        assert row.ultraflex_progress_stage == "business" and row.ultraflex_completion_pct == 30
        assert (await client.post(f"{URL}/plaid")).status_code == 409
        ticket = await other.post(f"{URL}/resume", json={"email": START["contact"]["email"]})
        payload = {"challenge": ticket.json()["challenge"], "code": deliveries.call_args.args[-1]}
        assert (await other.post(f"{URL}/resume/confirm", json=payload)).status_code == 409
        resumed = (await other.post(f"{URL}/resume/confirm", json={**payload, "pin": PIN})).json()
        assert resumed["initial_contact"] == PERSON and not resumed["applicant_role"]
        assert (await client.get(URL)).status_code == 401
        saved = await other.patch(URL, json={
            "revision": resumed["revision"], "business": BUSINESS, "business_confirmed": True
        })
        assert saved.json()["banking_ready"] and not saved.json().get("applicant")
        assert saved.json()["loan"]["amount_requested"] == "87000"
        assert (await other.patch(URL, json={"revision": saved.json()["revision"], "owners": []})).status_code == 409
        assert (await other.patch(URL, json={"revision": saved.json()["revision"], "applicant": {
            **PERSON, "role": "representative", "confirm_contact": True,
        }})).status_code == 409
    for model in (ApplicationOwner, QuiditySubmission):
        assert not await db.scalar(select(func.count()).select_from(model))
