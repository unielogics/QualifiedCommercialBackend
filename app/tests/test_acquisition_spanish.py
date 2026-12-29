"""Campaign language reflects the approved creative, independent of applicant locale."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.enums import Role
from app.models.payments import ActualFundingConfirmation
from app.services.acquisition_spend import match_snapshot, parse_snapshot
from app.services.file_overview import campaign_overview
from app.services.pilot_campaign_attribution import file_campaign
from app.tests.test_acquisition_financials import read
from app.tests.test_acquisition_spend import (
    DAY as SAMPLE_DAY,
)
from app.tests.test_acquisition_spend import GOOGLE, META, PERIOD, csv_text
from app.tests.test_application_funnel import at, draft
from app.tests.test_ultraflex_offer import (
    DAY,
    database,  # noqa: F401
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import browser

SEARCH_ES = {"content": "core_es", "campaign_id": "90071992547409938", "ad_group_id": "203", "ad_id": "300003"}
SOCIAL_ES = META | {"campaign": "ultraflex_es", "content": "image_a", "campaign_id": "90071992547409939"}


@pytest.mark.parametrize("invalid", [
    SEARCH_ES | {"destination": "ultraflex_offer"},
    SEARCH_ES | {"scope": "offer", "destination": "ultraflex_offer"},
    SEARCH_ES | {"scope": "playbook", "destination": "playbook"},
    SEARCH_ES | {"source": "facebook"}, SEARCH_ES | {"medium": "paid_social"},
    SEARCH_ES | {"campaign": "ultraflex_pmax"}, SEARCH_ES | {"ad_id": "009"},
    SOCIAL_ES | {"source": "meta"}, SOCIAL_ES | {"source": "ig"},
    SOCIAL_ES | {"content": "image_b"}, SOCIAL_ES | {"source": "google"},
    SOCIAL_ES | {"campaign": "ultraflex_retarget"}, SOCIAL_ES | {"destination": "ultraflex_offer"},
    SOCIAL_ES | {"source": "instagram", "ad_group_id": "200"},
])
def test_exact_spanish_delivery_only(invalid):
    with pytest.raises(ValueError, match="Invalid acquisition snapshot"):
        parse_snapshot(csv_text(invalid))


def test_no_cross_language_allocation_or_duplicate_publisher_exports():
    with pytest.raises(ValueError):
        parse_snapshot(csv_text({}, {"content": "core_es"}))  # same ad ID, conflicting language
    with pytest.raises(ValueError):
        parse_snapshot(csv_text(SOCIAL_ES, SOCIAL_ES | {"source": "instagram", "as_of_utc": "2025-11-04T05:00:01Z"}))
    observed = ("google_search", "ultraflex_search", "core_es", SEARCH_ES["campaign_id"], "", "203", "300003")
    matched = match_snapshot(parse_snapshot(csv_text({})), "ultraflex", PERIOD, [(SAMPLE_DAY, observed)])
    assert all(item.spend is None for (_, key), item in matched.items() if key[2] == "core_es")
    assert sum(item.spend or 0 for item in matched.values()) == Decimal("15.09")


async def test_reporting_entry_point_distinct_campaign_cohorts(setup_offer, tmp_path):  # noqa: F811
    app, db, deliveries, settings, actor = setup_offer
    actor.role = Role.LOAN_EXEC
    path = tmp_path / "synthetic.csv"
    settings.acquisition_spend_csv = str(path)
    placements = [
        ({}, "google_search", 100), (SEARCH_ES, "google_search", 200),
        (SOCIAL_ES, "facebook", 300), (SOCIAL_ES | {"source": "instagram"}, "instagram", 400),
    ]
    rows, originals = [], []
    for overrides, _, cost in placements:
        row = GOOGLE | overrides
        tags = {"utm_" + k: row[k] for k in ("source", "medium", "campaign", "content")}
        tags.update({k: v for k, v in row.items() if k.endswith("_id") and v})
        for n in range(10):
            item, profile, intake = await draft(db, tags=file_campaign(tags), submitted=n < 5)
            item.locale = "es" if row["content"] == "core_en" else "en"
            originals.append(intake)
            if n < 5:
                db.add(ActualFundingConfirmation(
                    application_profile_id=profile.id, actual_funding_date=DAY, actual_funded_amount=50000,
                    funding_party_name="Synthetic", version=1, confirmed_at=at(60),
                ))
        for d in (DAY - timedelta(days=1), DAY):
            rows.append(row | {"day": str(d), "as_of_utc": "2026-12-05T00:00:00Z",
                               "spend_usd": str(cost if d == DAY else 0)})
    await db.commit()
    meta, pmax, search = await campaign_overview(db, originals, {})
    assert not meta and not pmax and [c.content for c in search] == ["core_en"]
    assert search[0].tagged_files == 10
    path.write_text(csv_text(*rows))
    async with browser(app) as client:
        report = await read(client, product="ultraflex")
        window = report["current"]
        assert window["totals"]["starts"] == 40
        assert window["totals"]["spend_usd"] == 1000
        assert len(window["campaigns"]) == len(window["ads"]) == 4
        for override, source, cost in placements:
            row = GOOGLE | override
            for group in ("campaigns", "ads"):
                match, = [r for r in window[group] if r["source"] == source and r["content"] == row["content"]]
                assert match["campaign"] == row["campaign"]
                if group == "ads":
                    assert match["ad_id"] == row["ad_id"] and match["campaign_id"] == row["campaign_id"]
                values = match["metrics"]
                assert (values["starts"], values["submitted"], values["funded"]) == (10, 5, 5)
                assert values["cost_per_start_usd"] == cost / 10
                assert values["cost_per_submission_usd"] == values["cost_per_funded_usd"] == cost / 5
                assert values["collected_roas"] is None
        for product in ("offer", "playbook", "ez_term"):
            other = (await read(client, product=product))["current"]
            assert not other["campaigns"] and other["totals"]["spend_usd"] is None
        path.write_text(csv_text(*[r for r in rows if r["content"] != "core_es"]))
        incomplete = (await read(client, product="ultraflex", source="google_search"))["current"]
        assert incomplete["totals"]["spend_usd"] is None
        by_content = {c["content"]: c["metrics"] for c in incomplete["campaigns"]}
        assert by_content["core_es"]["cost_per_start_usd"] is None
        assert by_content["core_en"]["spend_usd"] == 100
    deliveries.assert_not_awaited()
