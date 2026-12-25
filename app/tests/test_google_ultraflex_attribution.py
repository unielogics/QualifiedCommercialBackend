"""A Google label identifies a cohort of created QC files only."""

from datetime import UTC, date, datetime, timedelta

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


def test_accepts_only_full_exact_tuples_and_projects_only_the_four_labels():
    extra = dict(
        gclid="canary", gbraid="canary", wbraid="canary", utm_term="canary", referrer="canary"
    )
    assert attribution.ultraflex_attribution(GOOGLE | extra) == GOOGLE
    assert attribution.ultraflex_attribution(META | extra) == META
    for key, value in GOOGLE.items():
        assert (
            attribution.ultraflex_attribution({k: v for k, v in GOOGLE.items() if k != key}) == {}
        )
        for replacement in (None, [value], value.upper(), value + " ", " " + value, META[key]):
            assert attribution.ultraflex_attribution(GOOGLE | {key: replacement}) == {}
    assert attribution.intake_pilot_tags(staged(GOOGLE, blueprint={})) == {}
    assert attribution.intake_pilot_tags({"signup_attribution": GOOGLE}) == {}
    assert attribution.ultraflex_attribution(GOOGLE | {"utm_content": "asset_es"}) == {}
    assert attribution.ultraflex_attribution(GOOGLE | {"utm_content": "earnings_gap"}) == {}


async def test_google_files_are_separate_private_dated_and_deduplicated(db):
    first, _, approved = await add_file(db, profile_status="approved", intake_state=staged(GOOGLE))
    first.created_at = START
    second, _, confirmed = await add_file(
        db,
        profile_status="closed_won",
        intake_state=staged(GOOGLE, ultraflex_application={"submitted_at": END.isoformat()}),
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
        signup_attribution=GOOGLE,
    )
    for state in (
        legacy,
        staged(META),
        staged({}),
        staged(GOOGLE | {"utm_medium": "paid_social"}),
        staged(GOOGLE, blueprint={}),
        {"signup_attribution": GOOGLE},
        {"source": "small_business_loans", "signup_attribution": GOOGLE},
    ):
        other, _, _ = await add_file(db, intake_state=state)
        other.created_at = START
    for at in (START - timedelta(seconds=1), END):
        outside, _, _ = await add_file(db, intake_state=staged(GOOGLE))
        outside.created_at = at
    await db.commit()

    async with client_for(db) as client:
        result = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
        assert result.status_code == 200, result.text
        report = result.json()
        assert report["files"]["total"] == 9
        assert report["google_campaigns"] == [
            dict(
                source="google",
                medium="cpc",
                campaign="ultraflex_pmax",
                content="asset_en",
                tagged_files=3,
                application_starts=2,
                application_submissions=2,
                funding_confirmations=1,
                playbook_signups=0,
                playbook_converted=0,
            )
        ]
        (meta,) = report["paid_campaigns"]
        assert (meta["source"], meta["medium"], meta["campaign"], meta["content"]) == tuple(
            META.values()
        )
        assert meta["application_starts"] == 1
        empty = await client.get(
            "/admin/ai-underwriter-leads/overview",
            params=SCOPE | {"date_from": "2026-11-01", "date_to": "2026-11-01"},
        )
        assert empty.json()["google_campaigns"] == empty.json()["paid_campaigns"] == []
    # The existing Files overview serves both staff operator roles.
    async with client_for(db, role=Role.LOAN_EXEC) as client:
        staff = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
        assert staff.status_code == 200
        assert staff.json()["google_campaigns"] == report["google_campaigns"]
    for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.LENDER):
        async with client_for(db, role=role) as client:
            denied = await client.get("/admin/ai-underwriter-leads/overview", params=SCOPE)
            assert denied.status_code in (401, 403)
            assert "ultraflex_pmax" not in denied.text
    totals = await daily_counts(db, starts_at=START, ends_before=END)
    assert totals["google_pmax_files"] == 3 and totals["new_files"] == 9
    assert totals["funding_confirmations"] == 0
    # Repeated joins must never count a second file or confirmation.
    meta_rows, google_rows = await file_overview.campaign_overview(
        db, [second, second], {second.id: confirmed}
    )
    assert meta_rows == [] and len(google_rows) == 1
    assert google_rows[0].tagged_files == 1
    assert (
        google_rows[0].application_starts
        == google_rows[0].application_submissions
        == google_rows[0].funding_confirmations
        == 1
    )
