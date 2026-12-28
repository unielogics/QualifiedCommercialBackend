"""Synthetic staff API tests. No provider, live client or staff session."""
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.payments import ActualFundingConfirmation
from app.services.acquisition import _metrics, _protect
from app.services.acquisition_spend import HEADER
from app.services.pilot_campaign_attribution import file_campaign
from app.services.ultraflex_offer_labels import initial_campaign
from app.tests.test_acquisition import DATES, IDS, PATH, seed
from app.tests.test_application_funnel import draft
from app.tests.test_financial_reporting import obligation, receipt, signed_component
from app.tests.test_ultraflex_offer import (
    DAY,
    FB,
    META,
    NY,
    database,  # noqa: F401
    landing,
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import browser


async def campaign(db, settings, tmp_path, *, paid=5, signed=True):
    await seed(db, settings, tmp_path)
    output = tmp_path / "aggregate.csv"
    rows = []
    for day, delivery in [(DAY - timedelta(days=1), "0,0,0"), (DAY, "123.45,10,150")]:
        rows.append(
            f"2026-12-05T00:00:00Z,{day},{NY},USD,ultraflex,ultraflex_offer,{','.join(FB.values())},"
            f"{IDS['campaign_id']},{IDS['adset_id']},,{IDS['ad_id']},{delivery}\n"
        )
    output.write_text(",".join(HEADER) + "\n" + "".join(rows))
    settings.acquisition_spend_csv = str(output)
    ids = await db.scalars(select(ActualFundingConfirmation.application_profile_id)
                           .where(ActualFundingConfirmation.superseded_at.is_(None)))
    for n, pid in enumerate(ids):
        fee = obligation(bank=14500, application_profile_id=pid)
        db.add(fee)
        if n < paid:
            db.add(receipt(fee, 10000, day=DAY + timedelta(days=1)))
        if signed:
            profile = await db.get(ApplicationProfile, pid)
            signed_component(db, profile.primary_bucket_id, fee, "origination", 14500)
    await db.commit()
    return output


async def read(client, **params):
    response = await client.get(PATH, params=DATES | {"financials": "true"} | params)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert all(x not in response.text for x in ("synthetic", "@", "profile_id", "private-", "visit_ref"))
    return response.json()


async def test_original_cohort_receipts_and_delivery(setup_offer, tmp_path):  # noqa: F811
    app, db, deliveries, settings, actor = setup_offer
    actor.role = Role.LOAN_EXEC
    await campaign(db, settings, tmp_path)
    async with browser(app) as client:
        old = await read(client, financials="false")
        assert "delivery" not in old and "ad_clicks" not in old["current"]["totals"]
        assert old["current"]["totals"]["spend_usd"] is None
        for product in ["offer", "ultraflex"]:
            report = await read(client, product=product)
            assert report["delivery"] == {"origin": "reviewed_snapshot",
                                           "source_as_of": {"facebook": "2026-12-05T00:00:00Z"}}
            current = report["current"]
            expected = dict(funded=5, funded_volume_usd=250000, earned_fees_usd=725, collected_fees_usd=500,
                            collected_roas=4.05, spend_usd=123.45, ad_clicks=10, impressions=150, cpc_usd=12.35,
                            cost_per_start_usd=12.35, cost_per_submission_usd=24.69, cost_per_funded_usd=24.69)
            assert expected.items() <= current["totals"].items()
            for group in ["sources", "campaigns", "ads"]:
                row, = current[group]
                assert expected.items() <= row["metrics"].items()
            assert all(current["ads"][0][key] == value for key, value in IDS.items())
            assert current["series"][0]["metrics"]["ad_clicks"] == 0
            assert current["series"][0]["metrics"]["cpc_usd"] is None
            assert current["series"][1]["metrics"]["collected_fees_usd"] == 500
            assert report["previous"]["totals"]["spend_usd"] is None
        for product in ["ez_term", "playbook"]:
            r = await read(client, product=product)
            assert r["current"]["totals"]["funded_volume_usd"] is None
            assert r["current"]["totals"]["spend_usd"] is None
        actor.role = Role.BROKER
        assert (await client.get(PATH, params={"financials": "true"})).status_code == 403
    deliveries.assert_not_awaited()


async def test_missing_ambiguous_and_organic_are_never_ratios(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    csv = await campaign(db, settings, tmp_path, paid=0, signed=False)
    for _ in range(5):
        await draft(db, tags=None, source="organic")
    await db.commit()
    async with browser(app) as client:
        data = (await read(client))["current"]["totals"]
        assert data["spend_usd"] == 123.45 and data["cost_per_start_usd"] is None
        assert data["collected_roas"] is None and data["earned_fees_usd"] is None
        paid = (await read(client, source="facebook"))["current"]["totals"]
        assert paid["collected_fees_usd"] == paid["collected_roas"] == 0
        assert paid["cost_per_start_usd"] == 12.35
        csv.write_text("\n".join(csv.read_text().splitlines()[:2]))
        assert (await read(client, source="facebook"))["current"]["totals"]["spend_usd"] is None
        csv.write_text("invalid")
        bad = await read(client, product="offer")
        assert bad["delivery"]["origin"] == "invalid" and bad["current"]["totals"]["spend_usd"] is None
        settings.acquisition_spend_csv = ""
        fallback = await read(client, product="offer")
        assert fallback["delivery"]["origin"] == "legacy_offer"
        assert fallback["current"]["ads"][0]["metrics"]["spend_usd"] is None
        assert fallback["current"]["totals"]["ad_clicks"] is None


@pytest.mark.parametrize("paid", [1, 4])
async def test_protect_small_fee_subsets(setup_offer, tmp_path, paid):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    await campaign(db, settings, tmp_path, paid=paid)
    async with browser(app) as client:
        data = (await read(client))["current"]
        for m in [data["totals"], data["ads"][0]["metrics"], data["series"][1]["metrics"]]:
            assert m["funded"] == 5 and m["funded_volume_usd"] == 250000
            assert m["collected_fees_usd"] is m["collected_roas"] is None
            assert "collected_fees_usd" in m["hidden"]


def test_protect_sibling_amounts():
    def cell(n, paid):
        return _metrics("ultraflex", Counter(starts=n, funded=n, collected_fees_usd=paid * 100,
                                              collected_fees_usd_observed=n, collected_fees_usd_positive=paid,
                                              spend=15), True)
    for independent in [True, False]:
        parent, a, b = cell(11, 6), cell(6, 1), cell(5, 5)
        _protect("ultraflex", parent, [a, b], independent=independent)
        masked = parent if independent else b
        assert masked.collected_fees_usd is masked.collected_roas is None


async def test_same_validated_meta_placement_in_both_populations(setup_offer, tmp_path):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    await campaign(db, settings, tmp_path)
    for _ in range(5):
        labels = META | IDS | {"site_source": "fb"}
        nonce = await landing(db, labels)
        tags = file_campaign(initial_campaign(labels | {"offer_visit_id": nonce}))
        await draft(db, tags=tags)
    await db.commit()
    async with browser(app) as client:
        for product in ["offer", "ultraflex"]:
            current = (await read(client, product=product))["current"]
            channel, = current["sources"]
            assert channel["source"] == "facebook" and channel["metrics"]["starts"] == 15
            assert channel["metrics"]["spend_usd"] == 123.45
            assert channel["metrics"]["cost_per_start_usd"] == 8.23
        original = await read(client, product="offer", financials="false")
        assert {r["source"] for r in original["current"]["sources"]} == {"facebook", "meta"}


async def test_legacy_spend_excludes_open_local_days(setup_offer, tmp_path, monkeypatch):  # noqa: F811
    app, db, _, settings, _ = setup_offer
    await seed(db, settings, tmp_path)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 4, 4, 59, tzinfo=UTC)

    monkeypatch.setattr("app.services.acquisition.datetime", Clock)
    async with browser(app) as client:
        current = (await read(client, product="offer"))["current"]["totals"]
        assert current["spend_usd"] is current["cost_per_start_usd"] is None
        assert current["collected_fees_usd"] is current["earned_fees_usd"] is None
        assert current["funded_volume_usd"] == 250000
        assert (await read(client, product="offer", financials="false"))["current"]["totals"]["spend_usd"] == 123.45
