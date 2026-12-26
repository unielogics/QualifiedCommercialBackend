"""Synthetic staged guide starts. No network, ad events or provider delivery."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import dealer_ai_intake, operator_files
from app.schemas.ultraflex_draft import StartDraft
from app.services.file_overview import campaign_overview
from app.services.intake_source import source_for_intake
from app.services.ultraflex_progress import without_staff_metadata
from app.tests.test_ultraflex_progress import START
from app.tests.test_ultraflex_sessions import (
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
)

SEARCH = {
    "utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_search", "utm_content": "core_en",
}
HANDOFF = {**START, "guide_search_handoff": True}


@pytest.mark.parametrize("locale,path", [("en", "/ultraflex"), ("es", "/es/ultraflex")])
@pytest.mark.parametrize("guide", ["loan_basics", "application_checklist", "approval_readiness"])
async def test_one_file_with_guide_and_search(staged_app, locale, path, guide):  # noqa: F811
    app, db, _, deliveries = staged_app
    first = {**HANDOFF, "locale": locale, "source_path": path, "guide_source": guide}
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json=first)
        assert response.status_code == 200, response.text
        for private in ("guide_search_handoff", guide, "ultraflex_search", "utm_", "core_en"):
            assert private not in response.text
        retry = await client.post(f"{URL}/start", json={**START, "guide_source": "loan_basics"})
        assert retry.json() == response.json()
        patch = await client.patch(URL, json={"revision": response.json()["revision"], "guide_search_handoff": False})
        assert patch.status_code == 422
    deliveries.assert_not_called()
    intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
    draft = (await db.scalars(select(UltraFlexDraft))).one()
    profile = (await db.scalars(select(ApplicationProfile))).one()
    assert draft.intake_id == intake.id and draft.profile_id == profile.id and not draft.submitted_at
    assert intake.outcome_status == "screening"
    state = intake.intake_state
    assert state["signup_attribution"] == {"page": path, **SEARCH}
    assert state["ultraflex_guide_source"] == guide
    assert "guide_search_handoff" not in state and "guide_search_handoff" not in draft.verification
    assert dealer_ai_intake._client_safe_intake_state(state) is None
    shared = without_staff_metadata(state)
    assert shared["signup_attribution"] == {"page": path} and "ultraflex_guide_source" not in shared
    assert "paid_campaign" not in source_for_intake(intake)
    assert source_for_intake(intake, include_paid_campaign=True)["paid_campaign"] == SEARCH
    staff = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    row, = await operator_files._intake_rows(staff, db)
    assert row.intake_id == intake.id and row.ultraflex_guide_source == guide and row.public_page == path
    assert row.ultraflex_completion_pct == 10 and not row.ultraflex_email_verified and not row.ultraflex_sms_verified
    meta, pmax, search = await campaign_overview(db, [intake, intake], {intake.id: profile})
    assert not meta and not pmax
    cohort, = search
    assert cohort.tagged_files == cohort.application_starts == 1
    assert cohort.application_submissions == cohort.funding_confirmations == 0
    assert cohort.campaign == "ultraflex_search" and cohort.content == "core_en"


def test_only_an_unambiguous_boolean_on_exact_localized_start_qualifies():
    assert not StartDraft.model_validate(START).guide_search_handoff
    legacy = {**HANDOFF, "application_flow": None, "contact": {**START["contact"], "full_name": "Test Applicant"}}
    assert not StartDraft.model_validate(legacy).guide_search_handoff
    for field in ("guide_source", "guide_search_handoff", "locale", "source_path", "verification_flow"):
        omitted = {k: v for k, v in HANDOFF.items() if k != field}
        assert not StartDraft.model_validate(omitted).guide_search_handoff
    for key, values in {
        "guide_search_handoff": (False, None, 0, 1, "1", "true", [], {}),
        "source_path": (None, "/ultraflex", "/es/ultraflex/", "/es/ultraflex#apply", "/es/ultraflex/offer", "/es/ultraflex?test=1"),
        "locale": ("en",),
        "guide_source": ("unknown", "loan_basics ", None, 1, []),
        "campaign_attribution": (None, [], {}, False, "invalid", SEARCH, {"offer_visit_id": "invalid"},
                                 {"utm_source": "google"}, {**SEARCH, "UTM_SOURCE": "google"}),
    }.items():
        for value in values:
            assert not StartDraft.model_validate({**HANDOFF, key: value}).guide_search_handoff


@pytest.mark.parametrize("campaign", [
    SEARCH,
    {**SEARCH, "utm_campaign": "ultraflex_pmax", "utm_content": "asset_en"},
    {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "video_a"},
    {"offer_visit_id": str(uuid4())},
])
async def test_direct_start_or_offer_always_wins(staged_app, campaign):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json={**HANDOFF, "campaign_attribution": campaign})
        assert response.status_code == 200
        assert (await client.post(f"{URL}/start", json=HANDOFF)).json() == response.json()
    intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
    state = intake.intake_state
    assert "ultraflex_guide_source" not in state
    tags = state["signup_attribution"]
    if "offer_visit_id" in campaign:
        assert set(tags) == {"page", "offer_visit_ref"}
    else:
        assert tags == {"page": START["source_path"], **campaign}
    assert without_staff_metadata(state)["signup_attribution"] == tags
    deliveries.assert_not_called()


async def test_no_handoff_without_consent_or_retroactive_source_on_resume(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    async with browser(app) as client, browser(app) as fresh:
        rejected = await client.post(f"{URL}/start", json={**HANDOFF, "privacy_acknowledged": False})
        assert rejected.status_code == 422 and await db.scalar(select(UltraFlexDraft)) is None
        malformed = {**HANDOFF, "campaign_attribution": {"offer_visit_id": "invalid"}}
        original = await client.post(f"{URL}/start", json=malformed)
        assert original.status_code == 200
        assert (await client.post(f"{URL}/start", json=HANDOFF)).json() == original.json()
        assert (await fresh.post(f"{URL}/start", json=HANDOFF)).status_code == 409
        issued = await fresh.post(f"{URL}/resume", json={"email": START["contact"]["email"]})
        assert issued.status_code == 200
        resumed = await fresh.post(f"{URL}/resume/confirm", json={
            "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert resumed.status_code == 200
        assert (await fresh.post(f"{URL}/start", json=HANDOFF)).status_code == 200
    intake = (await db.scalars(select(PublicUnderwritingIntake))).one()
    assert intake.intake_state["signup_attribution"] == {"page": START["source_path"]}
    assert intake.intake_state["ultraflex_guide_source"] == START["guide_source"]
    assert await campaign_overview(db, [intake], {}) == ([], [], [])
