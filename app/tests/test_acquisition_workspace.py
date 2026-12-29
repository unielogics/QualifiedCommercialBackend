"""Synthetic website start to the staff Files, Pipeline, detail and Ads reads."""

from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.enums import Role
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import operator_files
from app.services import file_overview
from app.services.intake_source import source_for_intake
from app.tests.test_file_overview import (  # noqa: F401
    PARAMS,
    add_file,
    client_for,
    db,
    template_database,
)
from app.tests.test_ultraflex_progress import START
from app.tests.test_ultraflex_sessions import URL, browser, database, staged_app  # noqa: F401

DIRECTORY = "/admin/ai-underwriter-leads"
AD = "9134567890123456789"
SEARCH = dict(utm_source="google", utm_medium="cpc", utm_campaign="ultraflex_search", utm_content="core_en")


@pytest.mark.parametrize("role", [Role.LOAN_EXEC, Role.SUPER_ADMIN])
async def test_start_retry_and_read_ad_in_both_workspaces(staged_app, role):  # noqa: F811
    public, session, _, deliveries = staged_app
    initial = {**SEARCH, "campaign_id": "510", "ad_group_id": "610", "ad_id": AD}
    async with browser(public) as client:
        first = await client.post(URL + "/start", json={**START, "campaign_attribution": initial})
        assert first.status_code == 200 and AD not in first.text
        retry = await client.post(URL + "/start", json={**START, "campaign_attribution": {**initial, "ad_id": "708"}})
        assert first.json() == retry.json()
    intake = (await session.scalars(select(PublicUnderwritingIntake))).one()
    assist = {"rep_name": "Taylor Reed", "campaign": "field-north", "program_key": "small_business_fast_working_capital"}
    intake.intake_state = {
        **intake.intake_state,
        "field_desk_handoff": {**assist, "rep_user_id": str(uuid4()), "id": str(uuid4())},
    }
    await session.flush()
    row, = await operator_files._intake_rows(SimpleNamespace(id=uuid4(), role=role), session)
    assert row.field_assist == assist
    assert row.acquisition.ad_id == AD and row.acquisition.source == "google_search"
    assert "acquisition" not in source_for_intake(intake)
    day = intake.created_at.replace(tzinfo=UTC).date()
    period = {"date_from": str(day - timedelta(days=1)), "date_to": str(day + timedelta(days=1))}
    async with client_for(session, role) as client:
        scope = {"acquisition_source": "google_search", "ad_id": AD}
        listed = await client.get(DIRECTORY, params=scope)
        assert listed.status_code == 200 and listed.json()["total"] == 1
        assert listed.json()["items"][0]["field_assist"] == assist
        evidence = listed.json()["items"][0]["acquisition"]
        assert evidence["ad_id"] == AD and evidence["acquired_at"]
        assert evidence["ad_group_id"] == "610" and evidence["campaign_id"] == "510"
        assert evidence["evidence"] == "url_tagged" and evidence["funnel"] == "ultraflex"
        detail = await client.get(f"{DIRECTORY}/{intake.id}?include_derived=false")
        assert detail.status_code == 200
        assert detail.json()["application_source"]["field_assist"] == assist
        assert detail.json()["application_source"]["acquisition"]["ad_id"] == AD
        for invalid in ({"ad_id": "708"}, {"acquisition_source": "google_pmax"}):
            assert (await client.get(DIRECTORY, params=invalid)).json()["total"] == 0
        summary = await client.get(DIRECTORY + "/overview", params={**period, **scope})
        assert summary.json()["files"]["total"] == 1
        assert summary.json()["google_search_campaigns"][0]["tagged_files"] == 1
        assert AD not in summary.text
    deliveries.assert_not_called()


async def test_scoped_filter_precedes_paging_and_cards_are_independent(db, monkeypatch):  # noqa: F811
    for site in ("ig", "fb", "ig", None):
        await add_file(db, intake_state={
            "blueprint": {"revision": 1},
            "signup_attribution": {
                "utm_source": "meta", "utm_medium": "paid_social",
                "utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap",
                "ad_metadata": {"site_source": site, "ad_id": AD},
            },
        })
    await add_file(db)
    await db.commit()
    monkeypatch.setattr(file_overview, "campaign_overview", AsyncMock(side_effect=AssertionError("Unexpected report query")))
    async with client_for(db) as client:
        for source, total in (("instagram", 2), ("facebook", 1), ("meta", 1), ("unknown", 1)):
            scope = {"acquisition_source": source}
            listing = await client.get(DIRECTORY, params={**scope, "limit": 1})
            assert listing.status_code == 200
            assert listing.json()["total"] == total
            assert listing.json()["items"][0]["acquisition"]["source"] == source
            cards = await client.get(DIRECTORY + "/overview", params={**scope, **PARAMS, "include_campaigns": False})
            assert cards.json()["files"]["total"] == total and cards.json()["paid_campaigns"] == []
            drilldown = await client.get(DIRECTORY, params={**scope, **PARAMS, "overview_status": "active"})
            assert drilldown.json()["total"] == total
        for invalid in ("1.2", "x", "012", " 123", "1" * 21):
            assert (await client.get(DIRECTORY, params={"ad_id": invalid})).status_code == 422
        assert (await client.get(DIRECTORY, params={"acquisition_source": "ig"})).status_code == 422
    for role in [Role.BROKER, Role.CLIENT]:
        async with client_for(db, role) as client:
            for path in (DIRECTORY, DIRECTORY + "/overview"):
                denied = await client.get(path, params={"ad_id": AD})
                assert denied.status_code == 403 and "acquisition" not in denied.text
