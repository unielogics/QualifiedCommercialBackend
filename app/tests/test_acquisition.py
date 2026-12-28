"""Read-only cockpit contract exercised through staff HTTP requests against synthetic files."""

from datetime import date, timedelta
from uuid import uuid4

import pytest

from app.enums import Role
from app.models.activity import Activity
from app.models.ez_term_draft import EzTermDraft
from app.models.payments import ActualFundingConfirmation
from app.services import acquisition as service
from app.services.application_funnel import _Counts
from app.services.pilot_campaign_attribution import file_campaign
from app.services.ultraflex_offer import _click_key, record_apply_click
from app.services.ultraflex_offer_labels import initial_campaign, visit_key
from app.tests.test_application_funnel import SIGNUP, at, draft
from app.tests.test_file_overview import add_file
from app.tests.test_ultraflex_offer import (
    CSV,
    DAY,
    FB,
    GOOGLE,
    META,
    NY,
    STAMP,
    database,  # noqa: F401
    landing,
    line,
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import browser

PATH = "/api/v1/admin/ai-underwriter-leads/acquisition"
DATES = {"date_from": "2026-12-02", "date_to": "2026-12-03", "timezone": NY}
IDS = {"campaign_id": "9007199254740993", "adset_id": "23456789012345678901", "ad_id": "9134567890123456789"}


async def seed(db, settings, tmp_path):
    spend = tmp_path / "reviewed.csv"
    spend.write_text(CSV + line(day=DAY - timedelta(days=1), amount="0") + line(amount="123.45"))
    settings.ultraflex_offer_spend_csv = str(spend)
    for n in range(10):
        tags = FB | IDS
        nonce = await landing(db, tags)
        if n < 5:
            await record_apply_click(db, visit_key(nonce))
            await record_apply_click(db, visit_key(nonce))
            click = await db.get(Activity, _click_key(visit_key(nonce)))
            click.occurred_at = at(1)
        signup = file_campaign(initial_campaign(tags | {"offer_visit_id": nonce}))
        _, profile, _ = await draft(db, tags=signup, submitted=n < 5)
        if n < 5:
            db.add(ActualFundingConfirmation(
                application_profile_id=profile.id, actual_funding_date=DAY, actual_funded_amount=50000,
                funding_party_name="Synthetic", version=1, confirmed_at=at(60),
            ))
        elif n == 8:
            db.add(ActualFundingConfirmation(
                application_profile_id=profile.id, actual_funding_date=DAY, actual_funded_amount=50000,
                funding_party_name="Synthetic", version=1, confirmed_at=at(60), superseded_at=at(61),
            ))
        db.add(EzTermDraft(
            expires_at=at(60), saved_at=at(8), email_verified_at=at(1),
            submitted_at=at(10) if n < 5 else None, encrypted_answers=b"private-answers",
        ))
        await add_file(db, intake_state={
            "blueprint": {"converted_at": at(15).isoformat() if n < 5 else None, "secret": "private-blueprint"},
            "client_application_submitted_at": at(20).isoformat(),
            "signup_attribution": META | {"utm_campaign": "underwriting_secrets", "utm_content": "tax_filing",
                                           "ad_metadata": IDS | {"site_source": "ig"}},
        })
        _, _, old = await draft(db)
        old.created_at = STAMP - timedelta(days=2)
    await db.commit()


async def samples(app):
    results = {}
    async with browser(app) as client:
        for product in ("ultraflex", "ez_term", "playbook", "offer"):
            response = await client.get(PATH, params=DATES | {"product": product})
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            assert all(x not in response.text for x in ("synthetic@", "private-", "visit_id", "offer_visit_ref"))
            results[product] = response.json()
    return results


async def test_scopes_exact_ids_stages_comparison_and_costs(setup_offer, tmp_path):  # noqa: F811
    app, db, deliveries, settings, actor = setup_offer
    actor.role = Role.LOAN_EXEC
    await seed(db, settings, tmp_path)
    results = await samples(app)
    for product, report in results.items():
        now = report["current"]
        assert report["source"] == "all" and report["product"] == product and report["grain"] == "day"
        assert report["minimum"] == 5 and not now["groups_hidden"]
        assert [p["date_from"] for p in now["series"]] == ["2026-12-02", "2026-12-03"]
        assert now["totals"]["submitted"] == 5
        if product != "offer":
            assert now["totals"]["landing_visits"] is None and now["totals"]["spend_usd"] is None
        if product != "ez_term":
            ad, = now["ads"]
            assert {name: ad[name] for name in IDS} == IDS
            assert ad["metrics"]["spend_usd"] is None
    uf = results["ultraflex"]
    assert uf["current"]["totals"]["verified"] == uf["current"]["totals"]["starts"] == 10
    assert uf["current"]["totals"]["funded"] == 5
    assert uf["previous"]["totals"]["starts"] == 10
    assert uf["previous"]["sources"][0]["source"] == "google_search"
    ez = results["ez_term"]["current"]
    assert ez["sources"][0]["source"] == "unknown" and ez["totals"]["starts"] == 10
    assert ez["totals"]["bank"] is None and not ez["ads"]
    book = results["playbook"]["current"]
    assert book["sources"][0]["source"] == "instagram"
    assert book["totals"]["starts"] is None and book["totals"]["signups"] == 10
    assert book["totals"]["converted"] == 5
    offer = results["offer"]["current"]
    metric = offer["totals"]
    assert metric["landing_visits"] == metric["starts"] == 10 and metric["apply_clicks"] == 5
    assert metric["spend_usd"] == 123.45 and metric["cost_per_start_usd"] == 12.35
    assert metric["cost_per_submission_usd"] == metric["cost_per_funded_usd"] == 24.69
    assert offer["series"][0]["metrics"]["spend_usd"] == 0
    assert offer["series"][0]["metrics"]["cost_per_start_usd"] is None
    assert results["offer"]["previous"]["totals"]["spend_usd"] is None
    deliveries.assert_not_awaited()


async def test_unknown_source_and_surviving_ids_only(setup_offer):  # noqa: F811
    app, db, *_ = setup_offer
    for _ in range(5):
        await draft(db, tags=GOOGLE | {"ad_metadata": {
            "ad_id": 9134567890123456789, "campaign_id": "0123", "ad_group_id": "9134567890123456789",
            "adset_id": "65", "arbitrary": "untrusted",
        }})
        await draft(db, tags=GOOGLE | {"utm_content": "untrusted"})
        await draft(db, tags=None, source="organic")
        await draft(db, tags=None, source="direct")
        await draft(db, tags=None, source="dealer_partner")
        await draft(db, tags=META | {"ad_metadata": {"site_source": "ig"}, "offer_source": "facebook"})
    await db.commit()
    async with browser(app) as client:
        all_sources = await client.get(PATH, params=DATES)
        assert "untrusted" not in all_sources.text
        window = all_sources.json()["current"]
        assert {row["source"] for row in window["sources"]} == {
            "google_pmax", "unknown", "organic", "direct", "referral", "meta",
        }
        assert window["totals"]["starts"] == 30
        ad, = window["ads"]
        assert ad["source"] == "google_pmax" and ad["ad_group_id"] == "9134567890123456789"
        assert ad["adset_id"] is ad["ad_id"] is ad["campaign_id"] is None
        for source in ("unknown", "organic", "google_pmax", "google_search"):
            res = (await client.get(PATH, params=DATES | {"source": source, "compare": False})).json()
            assert res["previous"] is None and res["source"] == source
            assert all(row["source"] == source for dim in ("sources", "campaigns", "ads") for row in res["current"][dim])
            assert res["current"]["totals"]["starts"] == (0 if source == "google_search" else 5)


async def test_suppression_includes_siblings_and_cost_denominators(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    # Two ads share a creative. Showing the larger alone would reveal the single start.
    for n in range(11):
        ad = "9134567890123456789" if n == 10 else "11"
        tags = FB | {"ad_id": ad}
        nonce = await landing(db, tags)
        signup = file_campaign(initial_campaign(tags | {"offer_visit_id": nonce}))
        await draft(db, tags=signup, submitted=n == 10)
    await draft(db, tags=SIGNUP)
    await db.commit()
    csv = tmp_path / "private.csv"
    csv.write_text(CSV + line())
    settings.ultraflex_offer_spend_csv = str(csv)
    async with browser(app) as client:
        response = await client.get(PATH, params=DATES | {"product": "offer", "date_from": str(DAY)})
        data = response.json()["current"]
        assert "9134567890123456789" not in response.text
        assert data["groups_hidden"] and not data["ads"]
        assert data["totals"]["starts"] == 11
        assert data["totals"]["submitted"] is data["totals"]["cost_per_submission_usd"] is None
        assert {"submitted", "cost_per_submission_usd"} <= set(data["totals"]["hidden"])
        response = await client.get(PATH, params=DATES)
        data = response.json()["current"]
        assert data["totals"]["starts"] is None and data["series"][1]["metrics"]["starts"] is None
        assert data["groups_hidden"] and "google_search" not in response.text
        assert not data["ads"]
        response = await client.get(PATH, params=DATES | {"source": "google_search"})
        data = response.json()["current"]
        assert data["groups_hidden"] and not data["ads"] and not data["sources"] and not data["campaigns"]
        assert data["totals"]["starts"] is None and "starts" in data["totals"]["hidden"]


async def test_partial_spend_and_placement_mismatch_withhold_all_related_costs(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    for _ in range(5):
        await landing(db, FB)
    await db.commit()
    path = tmp_path / "reviewed.csv"
    settings.ultraflex_offer_spend_csv = str(path)
    async with browser(app) as client:
        for snapshot in (
            CSV + line(),  # No allocation on the first day.
            CSV + line(tags=META) + line(tags=META, day=DAY - timedelta(days=1)),
            CSV + line() + line(),  # duplicate
            CSV + line(zone="UTC") + line(zone="UTC", day=DAY - timedelta(days=1)),
        ):
            path.write_text(snapshot)
            r = await client.get(PATH, params=DATES | {"source": "facebook", "product": "offer"})
            data = r.json()["current"]
            assert data["totals"]["landing_visits"] == 5 and data["totals"]["spend_usd"] is None
            assert data["campaigns"][0]["metrics"]["spend_usd"] is None
            assert all(row["metrics"]["spend_usd"] is None for row in data["series"])


@pytest.mark.parametrize("days,grain", [(1, "day"), (31, "day"), (32, "week"), (120, "week"),
                                        (121, "four_weeks"), (366, "four_weeks")])
def test_comparison_uses_equal_calendar_dates_and_trailing_partial_buckets(days, grain):
    start = date(2026, 3, 8)
    current, previous, combined, step = service.periods(start, start + timedelta(days=days - 1), True)
    assert step == grain
    assert combined.starts_at == previous.starts_at and combined.ends_before == current.ends_before
    assert previous.ends_before == current.starts_at
    assert current.date_from - previous.date_from == timedelta(days=days)
    if days == 1:
        assert current.ends_before - current.starts_at == timedelta(hours=23)
    a, b = (service._window("ultraflex", "all", window, step, {}) for window in (current, previous))
    assert [p.date_to - p.date_from for p in a.series] == [p.date_to - p.date_from for p in b.series]
    assert a.series[0].date_from == current.date_from and b.series[-1].date_to == previous.date_to
    assert all(p.metrics.starts == 0 and p.metrics.signups is None for p in a.series)


async def test_weekly_rollup_and_invalid_ranges(setup_offer):  # noqa: F811
    app, db, deliveries, *_ = setup_offer
    for days in range(7):
        _, _, row = await draft(db)
        row.created_at = STAMP - timedelta(days=days)
    await db.commit()
    async with browser(app) as client:
        week = DATES | {"date_from": "2026-11-27"}
        daily = (await client.get(PATH, params=week)).json()["current"]
        assert daily["totals"]["starts"] == 7
        assert all(p["metrics"]["starts"] is None for p in daily["series"])
        response = await client.get(PATH, params=week | {"grain": "week"})
        point, = response.json()["current"]["series"]
        assert point["metrics"]["starts"] == 7
        for params in ({"date_from": "2025-11-30"}, {"date_to": "2026-12-01"}, {"timezone": "UTC"},
                       {"date_from": "0001-01-01", "date_to": "0001-01-02"}, {"product": "all"},
                       {"source": "google"}, {"grain": "week"}, {"grain": "four_weeks"}):
            assert (await client.get(PATH, params=DATES | params)).status_code == 422
    deliveries.assert_not_awaited()


async def test_unauthorized_roles_denied_before_projection(setup_offer, monkeypatch):  # noqa: F811
    app, _, _, _, actor = setup_offer
    from app.routers import ultraflex_offer as api

    monkeypatch.setattr(api, "read_spend", lambda *args: pytest.fail("Unexpected spend read"))
    async with browser(app) as client:
        for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.FIELD_REP, Role.LOAN_EXEC):
            actor.role = role
            actor.account_status = "suspended" if role == Role.LOAN_EXEC else "active"
            response = await client.get(PATH, params=DATES | {"product": "offer"})
            assert response.status_code == 403 and "totals" not in response.text


async def test_two_files_per_visit_and_complete_creatives_only(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    image = FB | {"utm_content": "image_b"}
    for tags in (FB, image):
        for _ in range(5):
            nonce = await landing(db, tags)
            await landing(db, GOOGLE)
            for submitted in (False, True):
                await draft(db, tags=initial_campaign(tags | {"offer_visit_id": nonce}), submitted=submitted)
    await db.commit()
    path = tmp_path / "reviewed.csv"
    settings.ultraflex_offer_spend_csv = str(path)
    params = DATES | {"product": "offer", "date_from": str(DAY)}
    async with browser(app) as client:
        path.write_text(CSV + line(amount="100"))
        r = await client.get(PATH, params=params | {"source": "facebook"})
        data = r.json()["current"]
        assert data["totals"]["starts"] == 20 and data["totals"]["landing_visits"] == 10
        assert data["totals"]["spend_usd"] is data["totals"]["cost_per_start_usd"] is None
        assert {r["content"]: r["metrics"]["spend_usd"] for r in data["campaigns"]} == {
            "video_a": 100, "image_b": None,
        }
        path.write_text(CSV + line(amount="100") + line(image, amount="150"))
        r = await client.get(PATH, params=params | {"source": "facebook"})
        totals = r.json()["current"]["totals"]
        assert totals["spend_usd"] == 250 and totals["cost_per_start_usd"] == 12.5
        assert totals["cost_per_submission_usd"] == 25
        result = (await client.get(PATH, params=params)).json()
        assert result["current"]["totals"]["spend_usd"] is None
        assert result["previous"]["totals"]["starts"] == 0
        assert result["previous"]["totals"]["spend_usd"] is None


async def test_mixed_campaign_suppression_and_missing_ids(setup_offer):  # noqa: F811
    app, db, *_ = setup_offer
    for n in range(16):
        meta = {"site_source": "fb", "campaign_id": "51"}
        if n < 10:
            meta["ad_id"] = "9007199254740993"
        creative = "video_a" if n < 15 else "image_b"
        await draft(db, tags=META | {"utm_content": creative, "ad_metadata": meta})
        await add_file(db, source_kind="organic", intake_state={"blueprint": {}})
    await db.commit()
    async with browser(app) as client:
        r = await client.get(PATH, params=DATES)
        data = r.json()["current"]
        assert data["totals"]["starts"] == 16
        assert data["groups_hidden"] and not data["campaigns"] and not data["ads"]
        assert "9007199254740993" not in r.text
        r = await client.get(PATH, params=DATES | {"product": "playbook"})
        book = r.json()["current"]
        assert book["totals"]["signups"] == 16 and book["sources"][0]["source"] == "organic"
        assert not book["ads"] and not book["campaigns"]


async def test_residual_below_minimum_after_hiding_two_sources(setup_offer):  # noqa: F811
    app, db, *_ = setup_offer
    for source in ["organic"] * 10 + ["direct", "referral"]:
        await draft(db, tags=None, source=source)
    await db.commit()
    async with browser(app) as client:
        window = (await client.get(PATH, params=DATES)).json()["current"]
        assert len(window["sources"]) == 1 and window["sources"][0]["metrics"]["starts"] == 10
        assert window["totals"]["starts"] is None
        assert window["series"][1]["metrics"]["starts"] is None


async def test_no_partial_cost_series_when_creative_is_missing_a_no_visit_day(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    for _ in range(5):
        await landing(db, FB)
        await landing(db, GOOGLE, stamp=STAMP - timedelta(days=1))
    await db.commit()
    path = tmp_path / "reviewed.csv"
    settings.ultraflex_offer_spend_csv = str(path)
    path.write_text(CSV + line() + line(GOOGLE) + line(GOOGLE, day=DAY - timedelta(days=1)))
    async with browser(app) as client:
        data = (await client.get(PATH, params=DATES | {"product": "offer"})).json()["current"]
        assert data["totals"]["spend_usd"] is None
        assert all(p["metrics"]["spend_usd"] is None for p in data["series"])
        paid, = [row for row in data["sources"] if row["source"] == "google_pmax"]
        assert paid["metrics"]["spend_usd"] == 40.30


async def test_funnel_and_acquisition_hide_reviews_one_short_of_submissions(setup_offer):  # noqa: F811
    app, db, *_ = setup_offer
    for n in range(20):
        _, uf_profile, _ = await draft(db, submitted=n < 10)
        ez = EzTermDraft(email_verified_at=at(1), expires_at=at(60), saved_at=at(5))
        if n < 10:
            intake, _, ez_profile = await add_file(db, profile_status="submitted")
            ez.submitted_at, ez.intake_id = at(20), intake.id
            if n < 9:
                for profile in (uf_profile, ez_profile):
                    profile.underwriting_updated_at = at(30)
                    profile.underwriting_updated_by_user_id = uuid4()
        db.add(ez)
    await db.commit()
    async with browser(app) as client:
        report = await client.get("/api/v1/admin/ai-underwriter-leads/application-funnel", params=DATES)
        rows = {row["product"]: row for row in report.json()["rows"]}
        for product in ("ultraflex", "ez_term"):
            row = rows[product]
            assert row["starts"] == 20 and row["milestones"]["submitted"]["reached"] == 10
            assert row["milestones"]["reviewed"] is None
            overview = await client.get(PATH, params=DATES | {"product": product})
            metrics = overview.json()["current"]["totals"]
            assert metrics["submitted"] == 10 and metrics["reviewed"] is None
            assert "reviewed" in metrics["hidden"]


def test_funnel_checks_known_subsets_and_small_combined_gap_residual():
    counts = _Counts(starts=30)
    counts.reached.update(verified=15, verification=14, bank=10, plaid=9, manual=8, statements=5,
                          submitted=10, reviewed=5)
    # Two hidden gaps alone leave an inferable total of two.
    counts.gaps.update(verified=10, business=8, bank=1, submitted=1)
    row = counts.summary("ultraflex", "unknown")
    assert all(row.milestones[k] is None for k in ("verification", "plaid", "manual"))
    assert row.milestones["statements"].reached == row.milestones["reviewed"].reached == 5
    assert row.gaps["bank"] is row.gaps["submitted"] is row.gaps["business"] is None
    assert row.gaps["verified"] == 10
