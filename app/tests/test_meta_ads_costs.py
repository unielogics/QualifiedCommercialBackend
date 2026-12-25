"""Synthetic account-day delivery joined to the real QC intake and funding models."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.meta_ads import CampaignCostReport
from app.services import file_economics_projection, meta_ads_costs
from app.services.file_overview import reporting_period
from app.services.meta_ads_costs import calculate
from app.tests._sqlite_schema import sqlite_session, sqlite_template

DAY = date(2026, 3, 8)
NEXT = DAY + timedelta(days=1)
DAY_THREE = NEXT + timedelta(days=1)
NY = reporting_period(DAY, DAY, "America/New_York")
PLAYBOOK = "underwriting_secrets"
ULTRA = "ultraflex_retarget"
AD = "990000000000000001"
OTHER = "990000000000000002"


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "meta_ads_costs")


@pytest.fixture
async def db(template, tmp_path):
    async with sqlite_session(template, tmp_path) as session:
        yield session


def delivery(ad=AD, day=DAY, spend="10.00", link=5, outbound=3):
    return SimpleNamespace(
        ad_id=ad, day=day, spend=Decimal(spend), link_clicks=link, outbound_clicks=outbound
    )


def mapping(ad=AD, campaign=PLAYBOOK, content="earnings_gap", start=DAY, end=None):
    return SimpleNamespace(
        ad_id=ad, date_from=start, date_to=end, campaign=campaign, content=content
    )


def intake(db, *, at=NY.starts_at, content="earnings_gap", campaign=PLAYBOOK, **state):
    bucket = Bucket(id=uuid4(), name="Synthetic")
    row = PublicUnderwritingIntake(
        id=uuid4(),
        bucket_id=bucket.id,
        token_hash=uuid4().hex,
        full_name="Synthetic",
        email="same@example.com",
        created_at=at,
        intake_state={
            "signup_attribution": {
                "utm_source": "meta",
                "utm_medium": "paid_social",
                "utm_campaign": campaign,
                "utm_content": content,
            },
            **state,
        },
    )
    db.add_all([bucket, row])
    return row


def profile(db, row, status):
    item = ApplicationProfile(
        id=uuid4(), intake_id=row.id, primary_bucket_id=row.bucket_id, underwriting_status=status
    )
    db.add(item)
    return item


def confirm(db, owner, *, version=1, superseded=False):
    later = datetime(2026, 4, 1, tzinfo=UTC)
    db.add(
        ActualFundingConfirmation(
            application_profile_id=owner.id,
            version=version,
            actual_funding_date=later.date(),
            actual_funded_amount=50000,
            funding_party_name="Synthetic lender",
            confirmed_at=later,
            superseded_at=later if superseded else None,
        )
    )


async def test_shared_creative_uses_two_files_once_each_and_current_funding_only(db):
    converted = intake(db, blueprint={"converted_at": "later"}, experience_mode="application")
    submitted = intake(
        db, blueprint={"converted_at": "later"}, client_application_submitted_at="later"
    )
    confirm(db, profile(db, converted, "approved"), superseded=True)
    funded = profile(db, submitted, "closed_won")
    confirm(db, funded, superseded=True)
    confirm(db, funded, version=2)
    await db.commit()
    statements = []

    def capture(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql.lower())

    event.listen(db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        rows, spend, count = await calculate(
            db,
            period=NY,
            deliveries=iter([delivery(OTHER, spend="10.01", link=3, outbound=1), delivery()]),
            mappings=[mapping(OTHER), mapping()],
        )
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", capture)

    assert (spend, count) == (0, 0)
    assert len(rows) == 1
    assert rows[0].model_dump() == {
        "campaign": PLAYBOOK,
        "content": "earnings_gap",
        "ad_ids": [AD, OTHER],
        "spend": 20.01,
        "link_clicks": 8,
        "outbound_clicks": 4,
        "cost_per_click": 2.50,
        "website_leads": 2,
        "cost_per_lead": 10.01,
        "playbook_signups": 2,
        "application_starts": 0,
        "application_submissions": 1,
        "funding_confirmations": 1,
        "cost_per_submission": 20.01,
        "cost_per_funded": 20.01,
        "cohort_matched": True,
    }
    assert len(statements) == 3
    assert "created_at >=" in statements[0] and "created_at <" in statements[0]
    assert "public_underwriting_intakes.email" not in statements[0]
    assert all(sql.startswith("select") for sql in statements)
    assert not any("term_sheets" in sql or "bucket_ai_reviews" in sql for sql in statements)


async def test_distinct_website_leads_include_staged_and_legacy_without_adding_milestones(db):
    base = {"campaign": ULTRA, "content": "video_a"}
    intake(db, **base, experience_mode="ultraflex_staged")
    intake(
        db,
        **base,
        experience_mode="ultraflex_staged",
        ultraflex_application={"submitted_at": "later"},
    )
    legacy = intake(db, **base, source="small_business_loans", small_business_request_hash="test")
    profile(db, legacy, "closed_won")
    # Wrong channel, organic and invalid creative do not count.
    intake(db, **base, blueprint={})
    intake(db, content="unknown", blueprint={})
    intake(db, blueprint={}).intake_state = {"blueprint": {}}
    await db.commit()
    rows, _, _ = await calculate(
        db, period=NY, deliveries=[delivery(spend="90")], mappings=[mapping(**base)]
    )
    (row,) = rows
    assert (row.website_leads, row.application_starts, row.application_submissions) == (3, 2, 2)
    assert (row.playbook_signups, row.cost_per_lead, row.cost_per_submission) == (0, 30, 45)
    assert (row.funding_confirmations, row.cost_per_funded) == (0, None)


async def test_local_dst_midnight_and_effective_remap_same_ad(db):
    # New York's spring-forward day spans 05:00 UTC to 04:00 UTC the next day.
    def utc(day, hour):
        return datetime(2026, 3, day, hour, tzinfo=UTC)

    delta = timedelta(microseconds=1)
    intake(db, at=utc(8, 5) - delta, blueprint={})
    intake(db, at=utc(8, 5), blueprint={})
    intake(db, at=utc(9, 4) - delta, blueprint={})
    intake(db, at=utc(9, 4), content="tax_filing", blueprint={})
    intake(db, at=utc(10, 4), content="tax_filing", blueprint={})
    await db.commit()
    db.expire_all()
    rows, spend, count = await calculate(
        db,
        period=reporting_period(DAY, NEXT, "America/New_York"),
        deliveries=[delivery(), delivery(day=NEXT, spend="21"), delivery(day=DAY_THREE)],
        mappings=[mapping(content="tax_filing", start=NEXT), mapping(end=DAY)],
    )
    assert (spend, count) == (0, 0)
    assert [(r.content, r.website_leads, r.cost_per_lead) for r in rows] == [
        ("earnings_gap", 2, 5),
        ("tax_filing", 1, 21),
    ]
    assert all(r.ad_ids == [AD] and r.cohort_matched for r in rows)


async def test_partial_coverage_preserves_delivery_but_suppresses_all_cohort_ratios(db):
    intake(db, blueprint={})
    later = intake(
        db,
        at=NY.ends_before,
        blueprint={"converted_at": "later"},
        client_application_submitted_at="later",
    )
    confirm(db, profile(db, later, "closed_won"))
    await db.commit()
    rows, unmapped_spend, unmapped_ads = await calculate(
        db,
        period=reporting_period(DAY, DAY_THREE),
        deliveries=[
            delivery(),
            delivery(day=NEXT, spend="14.10"),
            delivery(day=DAY_THREE, spend="3.20"),
            delivery(OTHER),
        ],
        mappings=[mapping(end=DAY)],
    )
    assert (unmapped_spend, unmapped_ads) == (27.30, 2)
    (row,) = rows
    assert not row.cohort_matched and row.ad_ids == [AD]
    assert (row.website_leads, row.application_submissions, row.funding_confirmations) == (2, 1, 1)
    assert (row.spend, row.link_clicks, row.outbound_clicks, row.cost_per_click) == (10, 5, 3, 2)
    assert (row.cost_per_lead, row.cost_per_submission, row.cost_per_funded) == (None, None, None)


@pytest.mark.parametrize("windows", [[], [mapping()], [mapping(start=NEXT)]])
async def test_tagged_file_without_matched_delivery_is_a_lead_with_unknown_spend(db, windows):
    intake(db, blueprint={})
    await db.commit()
    rows, _, _ = await calculate(db, period=NY, deliveries=[], mappings=windows)
    (row,) = rows
    assert row.website_leads == 1 and not row.cohort_matched and row.ad_ids == []
    assert (row.spend, row.link_clicks, row.outbound_clicks, row.cost_per_lead) == (None,) * 4


async def test_explicit_zero_spend_zero_denominators_and_missing_clicks(db):
    intake(db, blueprint={})
    await db.commit()
    rows, _, _ = await calculate(
        db,
        period=NY,
        deliveries=[delivery(spend="0", link=0), delivery(OTHER, link=None, outbound=None)],
        mappings=[mapping(), mapping(OTHER, content="tax_filing")],
    )
    first, second = rows
    assert first.cohort_matched and first.cost_per_lead == first.spend == 0
    assert first.link_clicks == 0 and first.cost_per_click is None
    assert second.spend == 10 and second.website_leads == 0 and second.cohort_matched
    assert (
        second.cost_per_lead,
        second.link_clicks,
        second.outbound_clicks,
        second.cost_per_click,
    ) == (None,) * 4


async def test_missing_click_in_one_of_multiple_deliveries_never_uses_partial_count(db):
    rows, _, _ = await calculate(
        db,
        period=NY,
        deliveries=[delivery(), delivery(OTHER, link=None)],
        mappings=[mapping(), mapping(OTHER)],
    )
    (row,) = rows
    assert (row.spend, row.link_clicks, row.outbound_clicks, row.cost_per_click) == (
        20,
        None,
        6,
        None,
    )


def test_unconnected_account_has_no_invented_totals():
    report = CampaignCostReport(status="not_connected", date_from=DAY, date_to=NEXT)
    assert report.rows == [] and report.unmapped_spend is None and report.unmapped_ads is None
    assert (
        report.account_spend,
        report.account_link_clicks,
        report.account_outbound_clicks,
        report.account_cost_per_click,
    ) == (None,) * 4


async def test_bounded_owner_queries_preserve_shared_creative_totals_and_subcent_costs(
    db, monkeypatch
):
    for _ in range(3):
        playbook = intake(
            db, blueprint={"converted_at": "later"}, client_application_submitted_at="later"
        )
        confirm(db, profile(db, playbook, "closed_won"))
        staged = intake(
            db,
            campaign=ULTRA,
            content="video_a",
            experience_mode="ultraflex_staged",
            ultraflex_application={"submitted_at": "later"},
        )
        profile(db, staged, "approved")
    await db.commit()

    kwargs = dict(
        period=NY,
        deliveries=[delivery(spend="0.01", link=3), delivery(OTHER, spend="30")],
        mappings=[mapping(), mapping(OTHER, ULTRA, "video_a")],
    )
    baseline = await calculate(db, **kwargs)
    owners = AsyncMock(wraps=file_economics_projection.intake_owners)
    monkeypatch.setattr(file_economics_projection, "intake_owners", owners)
    monkeypatch.setattr(meta_ads_costs, "_BATCH_SIZE", 2)
    batched = await calculate(db, **kwargs)
    assert batched == baseline
    assert [len(call.args[1]) for call in owners.await_args_list] == [2, 2, 2]
    rows = {row.content: row for row in batched[0]}
    play = rows["earnings_gap"]
    assert play.website_leads == play.playbook_signups == 3
    assert play.application_submissions == play.funding_confirmations == 3
    exact = Decimal("0.01") / 3
    assert meta_ads_costs.cost(Decimal("0.01"), 3) == exact
    assert play.cost_per_click == play.cost_per_lead == float(exact)
    assert play.cost_per_submission == play.cost_per_funded == float(exact)
    video = rows["video_a"]
    assert video.website_leads == video.application_starts == video.application_submissions == 3
    assert video.cost_per_lead == video.cost_per_submission == 10
    assert video.funding_confirmations == 0 and video.cost_per_funded is None
