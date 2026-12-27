"""Synthetic file evidence. No browser or applicant credentials and no external delivery."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.bucket import Bucket
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.routers import dealer_ai_intake
from app.schemas.ultraflex_draft import StartDraft
from app.services import financial_publication
from app.services.blueprint_sessions import _signup_attribution
from app.services.file_overview import reporting_period
from app.services.intake_source import source_for_intake
from app.services.pilot_campaign_attribution import (
    acquisition_filter,
    file_campaign,
    intake_acquisition,
    intake_pilot_tags,
)
from app.services.ultraflex_offer import read_report
from app.services.ultraflex_offer_labels import initial_campaign
from app.services.ultraflex_progress import without_staff_metadata
from app.tests.test_file_overview import add_file
from app.tests.test_google_ultraflex_attribution import GOOGLE, META, SEARCH, staged
from app.tests.test_ultraflex_offer import (
    FB,
    IG,
    VISITS,
    entry,
    setup_offer,  # noqa: F401
    start_body,
)
from app.tests.test_ultraflex_progress import START
from app.tests.test_ultraflex_sessions import (
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
)

BOOK = {**META, "utm_campaign": "underwriting_secrets", "utm_content": "tax_filing"}
AD = "98123456789012345678"
IDS = {"ad_id": AD, "campaign_id": "123456789"}
GOOGLE_IDS = {**IDS, "ad_group_id": "109876543"}
SOCIAL_IDS = {**IDS, "adset_id": "336699"}


@pytest.mark.parametrize("state", [
    {"blueprint": {}, "signup_attribution": _signup_attribution({**BOOK, **SOCIAL_IDS, "site_source": "ig"})},
    staged(file_campaign(initial_campaign(SEARCH | GOOGLE_IDS))),
    {"source": "small_business_loans", "small_business_request_hash": "existing",
     "signup_attribution": file_campaign(initial_campaign(FB | SOCIAL_IDS))},
])
async def test_ad_metadata_excluded_from_review_context_and_private_views(monkeypatch, state):
    intake = Intake(intake_state=state, variant="main_street_v1", bucket=Bucket(files=[], requested_documents=[]))
    original = intake_acquisition(intake)
    assert original["ad_id"] == AD
    monkeypatch.setattr(financial_publication, "current_version_context", AsyncMock(return_value=[]))
    monkeypatch.setattr(dealer_ai_intake, "_recent_dealer_chat", AsyncMock(return_value=[]))
    context = await dealer_ai_intake._lead_management_context(AsyncMock(), intake, files_snapshot=[])
    for view in (
        context,
        dealer_ai_intake._client_safe_intake_state(state),
        dealer_ai_intake._staff_intake_state(state),
        without_staff_metadata(state),
        source_for_intake(intake),
    ):
        assert AD not in str(view) and "ad_metadata" not in str(view)
    assert intake_acquisition(intake) == original


@pytest.mark.parametrize("value", [
    True, None, 123, [], {}, "0", "-1", "012", "123 ", " 123", "123\n",
    "9" * 21, "１２", "1.5", "2e1", "unapproved@example.invalid", "{{ad.id}}",
])
def test_reject_untrusted_fields_without_discarding_valid_campaign(value):
    fields = {"ad_id": value, "campaign_id": "453", "adset_id": "643", "site_source": "ig"}
    raw = {**SEARCH, **fields, "gclid": "canary", "wbraid": "canary", "ad_metadata": IDS}
    assert file_campaign(initial_campaign(raw)) == {**SEARCH, "ad_metadata": {"campaign_id": "453"}}
    assert _signup_attribution({**BOOK, **fields, "site_source": value, "fbclid": "drop"}) == {
        **BOOK, "ad_metadata": {"campaign_id": "453", "adset_id": "643"},
    }
    assert not initial_campaign({**raw, "utm_content": "core_en "})
    assert not initial_campaign({**raw, "UTM_CONTENT": "core_en"})
    assert not initial_campaign({"ad_id": AD})


def test_duplicate_spelling_untrusted_alias_and_mixed_placements_are_not_inferred():
    raw = {**META, "ad_id": AD, "AD_ID ": AD, "site_source": "fb", "Site_Source": "ig"}
    assert initial_campaign(raw) == META
    assert initial_campaign({**META, "site_source": "facebook", "ad_group_id": "1"}) == META
    unknown = SimpleNamespace(intake_state=staged({
        **META, "offer_source": "facebook", "ad_metadata": {"site_source": "ig"},
    }))
    assert intake_acquisition(unknown)["source"] == "meta"


async def test_filter_matches_staff_view_on_actual_intakes(staged_app):  # noqa: F811
    _, db, _, _ = staged_app
    book = _signup_attribution({**BOOK, **SOCIAL_IDS, "site_source": "ig"})
    raw = [
        ("instagram", {"blueprint": {"converted_at": "2026-12-02"}, "experience_mode": "application",
                       "signup_attribution": book}, "public_form"),
        ("facebook", staged(file_campaign(initial_campaign(FB | SOCIAL_IDS))), "public_form"),
        ("instagram", staged(file_campaign(initial_campaign(IG))), None),
        ("facebook", staged(file_campaign(initial_campaign({**META, "site_source": "fb"}))), None),
        ("meta", staged(META), None),
        ("meta", staged({**META, "offer_source": "facebook", "ad_metadata": {"site_source": "ig"}}), None),
        ("google_search", staged(file_campaign(initial_campaign(SEARCH | GOOGLE_IDS))), None),
        ("google_pmax", {"source": "small_business_loans", "small_business_request_hash": "existing",
                         "signup_attribution": file_campaign(initial_campaign(GOOGLE | IDS))}, None),
        ("unknown", staged({**META, "utm_content": "bad", "ad_metadata": IDS}), None),
        ("unknown", {"signup_attribution": book}, "public_form"),
        ("unknown", staged(SEARCH, blueprint={}), "public_form"),
        ("unknown", {"signup_attribution": {"page": "/ultraflex"}}, "public_form"),
        ("unknown", {"signup_attribution": {"source": "direct", "ad_metadata": IDS}}, "public_form"),
        ("unknown", {}, "client_application"),
        ("unknown", {"source": "small_business_loans", "requested_funding_program": []}, None),
        ("unknown", {"source": "small_business_loans", "requested_funding_program": None}, None),
        ("unknown", None, None),
        ("referral", {}, "dealer_partner"),
        ("unknown", {}, "partner"),
        ("organic", {}, "organic"),
        ("direct", {}, "direct"),
        ("google_search", staged({**SEARCH, "ad_metadata": {"ad_id": 1}}), None),
    ]
    rows = {}
    for expected, state, kind in raw:
        row, _, _ = await add_file(db, intake_state=state, source_kind=kind)
        result = intake_acquisition(row)
        assert result["source"] == expected
        assert result["acquired_at"] == datetime(2026, 12, 3, 12, tzinfo=UTC).isoformat()
        assert result["evidence"] == (
            "unknown" if expected == "unknown" else "recorded"
            if expected in ("referral", "organic", "direct") else "url_tagged"
        )
        rows[row.id] = result
    for source in {row[0] for row in raw} | {None}:
        for query in (None, AD, "1", "098", AD[:10]):
            statement = select(Intake.id).where(acquisition_filter(Intake, source=source, ad_id=query))
            # The same predicate also needs to compile for production JSONB.
            statement.compile(dialect=postgresql.dialect())
            expected = {
                key for key, item in rows.items()
                if (source is None or item["source"] == source)
                and (query is None or item.get("ad_id") == query)
            }
            assert set((await db.scalars(statement)).all()) == expected, (source, query)


@pytest.mark.parametrize("guide", [True, False])
async def test_real_search_resume_preserves_original_evidence(staged_app, guide):  # noqa: F811
    app, db, _, deliveries = staged_app
    raw = {**GOOGLE_IDS, "site_source": "fb", "adset_id": "1234", "wbraid": "drop"}
    hints = {"guide_search_handoff": True, "guide_ad_metadata": raw} if guide else {
        "campaign_attribution": {**SEARCH, **raw}
    }
    async with browser(app) as first, browser(app) as fresh:
        opened = await first.post(f"{URL}/start", json={**START, **hints})
        assert opened.status_code == 200
        initial = (await db.scalars(select(Intake))).one()
        before = intake_acquisition(initial)
        assert before == {
            "source": "google_search", "evidence": "url_tagged", "funnel": "ultraflex",
            "utm_campaign": "ultraflex_search", "utm_content": "core_en",
            "acquired_at": initial.created_at.replace(tzinfo=UTC).isoformat(), **GOOGLE_IDS,
        }
        challenge = await fresh.post(f"{URL}/resume", json={"email": START["contact"]["email"]})
        resumed = await fresh.post(f"{URL}/resume/confirm", json={
            "challenge": challenge.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert resumed.status_code == 200
        retry = await fresh.post(f"{URL}/start", json={**START, "campaign_attribution": {
            **META, "ad_id": "999", "site_source": "fb",
        }})
        assert retry.status_code == 200
        assert AD not in opened.text + resumed.text + retry.text
        assert (await fresh.patch(URL, json={"revision": retry.json()["revision"], **hints})).status_code == 422
    intake = (await db.scalars(select(Intake))).one()
    await db.refresh(intake)
    assert intake_acquisition(intake) == before
    assert intake_pilot_tags(intake.intake_state) == SEARCH
    assert intake.intake_state["signup_attribution"]["ad_metadata"] == GOOGLE_IDS
    for view in (
        dealer_ai_intake._client_safe_intake_state(intake.intake_state),
        dealer_ai_intake._staff_intake_state(intake.intake_state),
        without_staff_metadata(intake.intake_state),
        source_for_intake(intake),
    ):
        assert AD not in str(view) and "ad_metadata" not in str(view)
    assert intake_acquisition(intake) == before


def test_guide_ids_never_start_a_campaign_or_attach_to_other_paths():
    raw = {**START, "guide_ad_metadata": GOOGLE_IDS}
    assert not StartDraft.model_validate(raw).guide_ad_metadata
    for extra in ({"campaign_attribution": META}, {"guide_source": "invalid"}, {"source_path": "/ultraflex"}):
        public = StartDraft.model_validate({**raw, "guide_search_handoff": True, **extra})
        assert not public.guide_ad_metadata and not public.guide_search_handoff


@pytest.mark.parametrize("labels,source", [
    ({**META, **SOCIAL_IDS, "site_source": "fb"}, "facebook"),
    ({**META, **SOCIAL_IDS, "site_source": "ig"}, "instagram"),
    (FB | SOCIAL_IDS, "facebook"), (IG | SOCIAL_IDS, "instagram"),
    (GOOGLE | GOOGLE_IDS, "google_pmax"), (META | SOCIAL_IDS, "meta"),
])
async def test_offer_links_exact_ad_only_without_splitting_original_cohorts(setup_offer, labels, source):  # noqa: F811
    app, db, deliveries, *_ = setup_offer
    visit = entry(labels)
    async with browser(app) as client:
        assert (await client.post(VISITS, json=visit)).status_code == 204
        alternate = {**labels, "ad_id": "456"}
        changed = {**visit, "campaign_attribution": alternate}
        assert (await client.post(VISITS, json=changed)).status_code == 204
        assert (await client.post(f"{URL}/start", json=start_body(visit))).status_code == 200
    intake = (await db.scalars(select(Intake))).one()
    evidence = intake_acquisition(intake)
    assert evidence["source"] == source and evidence["ad_id"] == AD
    day = intake.created_at.date()
    period = reporting_period(day, day, "UTC")
    other = initial_campaign(start_body(changed)["campaign_attribution"])
    await add_file(db, intake_state=staged(file_campaign(other)))
    # Include a second file in the time window with the same receipt but the wrong ad.
    second = (await db.scalars(select(Intake).where(Intake.id != intake.id))).one()
    second.created_at = intake.created_at
    await db.commit()
    row, = (await read_report(db, period, {})).rows
    assert row.source == labels["utm_source"]
    assert (row.landing_visits, row.application_starts) == (1, 1)
    assert AD not in str(row)
    deliveries.assert_not_called()
