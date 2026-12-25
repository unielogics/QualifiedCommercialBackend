"""A Google label identifies a cohort of created QC files only."""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.enums import Role
from app.models.payments import ActualFundingConfirmation
from app.services import file_overview
from app.services import pilot_campaign_attribution as attribution
from app.services.lead_activity_counts import daily_counts
from app.tests.test_file_overview import add_file, client_for
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

GOOGLE = dict(
    utm_source="google", utm_medium="cpc", utm_campaign="ultraflex_pmax", utm_content="asset_en"
)
SEARCH = dict(
    utm_source="google", utm_medium="cpc", utm_campaign="ultraflex_search", utm_content="core_en"
)
META = dict(
    utm_source="meta",
    utm_medium="paid_social",
    utm_campaign="ultraflex_retarget",
    utm_content="image_b",
)
START = datetime(2026, 12, 2, 5, tzinfo=UTC)
END = START + timedelta(days=1)
SCOPE = dict(date_from="2026-12-02", date_to="2026-12-02", timezone="America/New_York")


def staged(labels, **other):
    return {"experience_mode": "ultraflex_staged", "signup_attribution": labels, **other}


@pytest.mark.parametrize("labels", [GOOGLE, SEARCH])
def test_accepts_only_full_exact_tuples_and_projects_only_the_four_labels(labels):
    extra = dict(
        gclid="canary", gbraid="canary", wbraid="canary", utm_term="canary", referrer="canary"
    )
    assert attribution.ultraflex_attribution(labels | extra) == labels
    assert attribution.ultraflex_attribution(META | extra) == META
    for key, value in labels.items():
        assert (
            attribution.ultraflex_attribution({k: v for k, v in labels.items() if k != key}) == {}
        )
        for replacement in (None, [value], value.upper(), value + " ", " " + value, META[key]):
            assert attribution.ultraflex_attribution(labels | {key: replacement}) == {}
    assert attribution.intake_pilot_tags(staged(labels, blueprint={})) == {}
    assert attribution.intake_pilot_tags({"signup_attribution": labels}) == {}
    assert attribution.ultraflex_attribution(labels | {"utm_content": "asset_es"}) == {}
    assert attribution.ultraflex_attribution(labels | {"utm_content": "earnings_gap"}) == {}


def test_google_campaigns_do_not_accept_crossed_or_ambiguous_labels():
    for tags, other in ((SEARCH, GOOGLE), (GOOGLE, SEARCH)):
        for key in ("utm_content", "utm_campaign"):
            assert not attribution.ultraflex_attribution(tags | {key: other[key]})
    for key in ("utm_content ", " UTM_MEDIUM", "utm_CAMPAIGN", "UtM_sOuRcE"):
        assert not attribution.ultraflex_attribution(SEARCH | {key: "core_en"})


@pytest.mark.parametrize(
    ("labels", "field", "count_field", "other", "other_field", "other_count"),
    [
        (GOOGLE, "google_campaigns", "google_pmax_files", SEARCH, "google_search_campaigns", "google_search_files"),
        (SEARCH, "google_search_campaigns", "google_search_files", GOOGLE, "google_campaigns", "google_pmax_files"),
    ],
)
async def test_google_files_are_separate_private_dated_and_deduplicated(
    db, labels, field, count_field, other, other_field, other_count
):
    first, _, approved = await add_file(db, profile_status="approved", intake_state=staged(labels))
    first.created_at = START
    second, _, confirmed = await add_file(
        db,
        profile_status="closed_won",
        intake_state=staged(labels, ultraflex_application={"submitted_at": END.isoformat()}),
    )
    second.created_at = END - timedelta(seconds=1)
    for profile, superseded in ((approved, END), (confirmed, None)):
        db.add(
            ActualFundingConfirmation(
                application_profile_id=profile.id,
                version=1,
                actual_funding_date=date(2026, 12, 5),
                actual_funded_amount=25000,
                funding_party_name="Synthetic",
                confirmed_at=END + timedelta(days=2),
                superseded_at=superseded,
            )
        )
    legacy = dict(
        source="small_business_loans",
        small_business_request_hash="fixture",
        signup_attribution=labels,
    )
    for state in (
        legacy,
        staged(META),
        staged(other),
        staged(labels | {"utm_content": other["utm_content"]}),
        staged({}),
        staged(labels | {"utm_medium": "paid_social"}),
        staged(labels, blueprint={}),
        {"signup_attribution": labels},
        {"source": "small_business_loans", "signup_attribution": labels},
    ):
        record, _, _ = await add_file(db, intake_state=state)
        record.created_at = START
    for at in (START - timedelta(seconds=1), END):
        outside, _, _ = await add_file(db, intake_state=staged(labels))
        outside.created_at = at
    await db.commit()

    async with client_for(db) as client:
        result = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
        assert result.status_code == 200, result.text
        report = result.json()
        assert report["files"]["total"] == 11
        assert report[field] == [
            dict(
                source="google",
                medium="cpc",
                campaign=labels["utm_campaign"],
                content=labels["utm_content"],
                tagged_files=3,
                application_starts=2,
                application_submissions=2,
                funding_confirmations=1,
                playbook_signups=0,
                playbook_converted=0,
            )
        ]
        (sibling,) = report[other_field]
        assert sibling["campaign"] == other["utm_campaign"]
        assert sibling["content"] == other["utm_content"]
        assert sibling["tagged_files"] == sibling["application_starts"] == 1
        assert sibling["application_submissions"] == sibling["funding_confirmations"] == 0
        (meta,) = report["paid_campaigns"]
        assert (meta["source"], meta["medium"], meta["campaign"], meta["content"]) == tuple(
            META.values()
        )
        assert meta["application_starts"] == 1
        empty = await client.get(
            "/admin/ai-underwriter-leads/overview",
            params=SCOPE | {"date_from": "2026-11-01", "date_to": "2026-11-01"},
        )
        assert empty.json()[field] == empty.json()[other_field] == empty.json()["paid_campaigns"] == []
    # The existing Files overview serves both staff operator roles.
    async with client_for(db, role=Role.LOAN_EXEC) as client:
        staff = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
        assert staff.status_code == 200
        assert staff.json()[field] == report[field]
    for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.LENDER):
        async with client_for(db, role=role) as client:
            denied = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
            assert denied.status_code in (401, 403)
            assert field not in denied.text and labels["utm_campaign"] not in denied.text
    totals = await daily_counts(db, starts_at=START, ends_before=END)
    assert totals[count_field] == 3 and totals[other_count] == 1 and totals["new_files"] == 11
    assert totals["funding_confirmations"] == 0
    # Repeated joins must never count a second file or confirmation.
    meta_rows, pmax_rows, search_rows = await file_overview.campaign_overview(
        db, [second, second], {second.id: confirmed}
    )
    assert meta_rows == [] and len(pmax_rows) + len(search_rows) == 1
    google_rows = pmax_rows + search_rows
    assert google_rows[0].campaign == labels["utm_campaign"]
    assert google_rows[0].tagged_files == 1
    assert (
        google_rows[0].application_starts
        == google_rows[0].application_submissions
        == google_rows[0].funding_confirmations
        == 1
    )
