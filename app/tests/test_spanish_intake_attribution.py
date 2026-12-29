"""Synthetic UltraFlex starts. Source is frozen at creation, independent of language."""

import pytest
from sqlalchemy import select

from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.ultraflex_draft import StartDraft
from app.services.intake_source import source_for_intake
from app.services.pilot_campaign_attribution import (
    acquisition_filter,
    file_campaign,
    google_search_file,
    intake_milestones,
    intake_pilot_tags,
)
from app.services.ultraflex_offer_labels import initial_campaign, offer_labels
from app.services.ultraflex_progress import without_staff_metadata
from app.tests.test_campaign_acquisition import GOOGLE_IDS, SOCIAL_IDS
from app.tests.test_small_business_loan_requests import form
from app.tests.test_ultraflex_guide_search import HANDOFF, SEARCH
from app.tests.test_ultraflex_progress import BUSINESS, START
from app.tests.test_ultraflex_quick_start import QUICK
from app.tests.test_ultraflex_sessions import (
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
)

SEARCH_ES = {**SEARCH, "utm_content": "core_es"}
FB_ES = {
    "utm_source": "facebook", "utm_medium": "paid_social", "utm_campaign": "ultraflex_es", "utm_content": "image_a",
}
IG_ES = {**FB_ES, "utm_source": "instagram"}


@pytest.mark.parametrize("labels,metadata", [(SEARCH_ES, GOOGLE_IDS), (FB_ES, SOCIAL_IDS), (IG_ES, SOCIAL_IDS)])
def test_direct_is_an_exact_tuple_and_never_an_offer_or_playbook(labels, metadata):
    extra = {"gclid": "drop", "fbclid": "drop", "email": "drop", "ad_metadata": {"ad_id": "1"}}
    tags = labels | metadata
    assert not offer_labels(tags)
    assert file_campaign(initial_campaign(tags | extra)) == {**labels, "ad_metadata": metadata}
    assert not intake_pilot_tags({"signup_attribution": labels, "blueprint": {}})
    assert not intake_pilot_tags({"signup_attribution": labels})
    for key, value in labels.items():
        assert not initial_campaign({k: v for k, v in tags.items() if k != key})
        for invalid in (None, [value], value.upper(), value + " ", " " + value):
            assert not initial_campaign({**tags, key: invalid})
        assert not initial_campaign({**tags, key.upper(): value})
    for key in ("offer_visit_id", "offer_visit_ref", "offer_source"):
        assert not initial_campaign({**tags, key: "invalid"})
    for invalid in (None, 123, "012", "1.2", "1e2", "９", "9" * 21, [], "drop"):
        saved = file_campaign(initial_campaign({**tags, "ad_id": invalid}))
        assert saved == {**labels, "ad_metadata": {k: v for k, v in metadata.items() if k != "ad_id"}}
    assert "ad_id" not in initial_campaign({**tags, "AD_ID": "1"})


def test_no_ambiguous_or_crossed_placement_or_creative():
    for tags in (
        FB_ES | {"utm_source": "meta"}, FB_ES | {"site_source": "ig"}, IG_ES | {"site_source": "fb"},
        FB_ES | {" SITE_SOURCE ": "fb"}, IG_ES | {"site_source": "ig", " Site_source ": "fb"},
        FB_ES | {"utm_content": "image_b"}, IG_ES | {"utm_campaign": "ultraflex_retarget"},
        SEARCH_ES | {"utm_campaign": "ultraflex_pmax"}, SEARCH_ES | {"utm_source": "facebook"},
        SEARCH_ES | {"utm_medium": "paid_social"}, IG_ES | {"utm_content": "core_es"},
    ):
        assert not initial_campaign(tags)


@pytest.mark.parametrize("tags", [FB_ES | SOCIAL_IDS, IG_ES | SOCIAL_IDS, SEARCH_ES | GOOGLE_IDS])
def test_new_direct_labels_require_the_ultraflex_page_and_program(tags):
    for path in ("/ultraflex", "/es/ultraflex"):
        fields = {"source_path": path, "campaign_attribution": tags}
        assert StartDraft.model_validate(START | fields).campaign_attribution == tags
        assert form(**fields).campaign_attribution == tags
        assert not form(**fields, program_key="small_business_ez_term").campaign_attribution
        assert not form(**fields, program_keys=[
            "small_business_fast_working_capital", "small_business_ez_term",
        ]).campaign_attribution
    for path in (None, "/ultraflex ", "/es/ultraflex/offer", "/ultraflex?email=drop", "/small-business-loans/compare"):
        fields = {"source_path": path, "campaign_attribution": tags}
        assert not StartDraft.model_validate(START | fields).campaign_attribution
        assert not form(**fields).campaign_attribution


def test_guide_language_marker_requires_valid_handoff_and_never_falls_back_on_malformed_input():
    valid = {**HANDOFF, "guide_search_content": "core_es", "guide_ad_metadata": GOOGLE_IDS}
    assert StartDraft.model_validate(valid).guide_search_content == "core_es"
    assert StartDraft.model_validate({**valid, "guide_search_content": "core_en"}).guide_search_content == "core_en"
    for bad in (
        {"guide_search_handoff": False}, {"guide_source": None}, {"verification_flow": None},
        {"source_path": "/ultraflex"}, {"source_path": "/es/ultraflex/offer"}, {"campaign_attribution": {}},
        *({"guide_search_content": value} for value in ("core_fr", "CORE_ES", "image_a", "", None, [], {}, 1)),
    ):
        draft = StartDraft.model_validate(valid | bad)
        assert not draft.guide_search_handoff and not draft.guide_ad_metadata and draft.guide_search_content is None


@pytest.mark.parametrize("labels,metadata,channel,guide", [
    (SEARCH_ES, GOOGLE_IDS, "google_search", True),
    (SEARCH_ES, GOOGLE_IDS, "google_search", False),
    (FB_ES, SOCIAL_IDS, "facebook", False),
    (IG_ES, SOCIAL_IDS, "instagram", False),
])
async def test_spanish_first_touch_persists_on_english_form_and_protected_resume(
    staged_app, labels, metadata, channel, guide,  # noqa: F811
):
    app, db, _, deliveries = staged_app
    first = {
        **HANDOFF, "source_path": "/ultraflex", "locale": "en", "quick_start": QUICK,
        "guide_search_content": "core_es", "guide_ad_metadata": GOOGLE_IDS,
    }
    if not guide:
        first["campaign_attribution"] = {**labels, **metadata, "gclid": "drop", "fbclid": "drop"}
    async with browser(app) as client, browser(app) as fresh:
        response = await client.post(f"{URL}/start", json=first)
        assert response.status_code == 200, response.text
        for private in ("utm_", "core_es", "image_a", "guide_search", "ad_metadata", *metadata.values()):
            assert private not in response.text
        revision = response.json()["revision"]
        assert (await client.patch(URL, json={"revision": revision, "guide_search_content": "core_en"})).status_code == 422
        patch = {"revision": revision, "business": BUSINESS, "business_confirmed": True}
        saved = await client.patch(URL, json=patch)
        assert saved.status_code == 200, saved.text
        assert (await client.patch(URL, json=patch)).status_code == 409
        repeat = {**HANDOFF, "guide_source": "loan_basics"}
        assert (await client.post(f"{URL}/start", json=repeat)).status_code == 200
        assert (await fresh.post(f"{URL}/start", json=repeat)).status_code == 409
        issued = await fresh.post(f"{URL}/resume", json={"email": START["contact"]["email"]})
        assert issued.status_code == 200
        resumed = await fresh.post(f"{URL}/resume/confirm", json={
            "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert resumed.status_code == 200
        assert (await fresh.post(f"{URL}/start", json=repeat)).status_code == 200
    intake = (await db.scalars(select(Intake))).one()
    state = intake.intake_state
    assert state["signup_attribution"] == {"page": "/ultraflex", **labels, "ad_metadata": metadata}
    assert state.get("ultraflex_guide_source") == (first["guide_source"] if guide else None)
    assert intake_milestones(state, labels) == {"application_starts": 1, "application_submissions": 0}
    staff = source_for_intake(intake, include_paid_campaign=True)
    assert staff["paid_campaign"] == labels
    assert staff["acquisition"]["source"] == channel
    assert metadata.items() <= staff["acquisition"].items()
    assert "ad_metadata" not in without_staff_metadata(state)["signup_attribution"]
    assert metadata["ad_id"] not in str(source_for_intake(intake))
    for source in ("facebook", "instagram", "google_search", "google_pmax", "meta", "unknown"):
        match = acquisition_filter(Intake, source=source, ad_id=metadata["ad_id"])
        assert bool(await db.scalar(select(Intake.id).where(match))) == (source == channel)
    assert not await db.scalar(select(Intake.id).where(acquisition_filter(Intake, ad_id="1")))
    for content in (None, "core_es", "core_en"):
        match = google_search_file(Intake.intake_state, content)
        expected = channel == "google_search" and content != "core_en"
        assert bool(await db.scalar(select(Intake.id).where(match))) == expected
