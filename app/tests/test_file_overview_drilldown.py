"""A clicked overview count lists the exact same cohort, across every page."""
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.dealer_os.models import DealerBusiness
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketAIReview, BucketFile
from app.routers import dealer_ai_intake as core
from app.services.file_overview import reporting_period
from app.tests.test_file_overview import (
    PARAMS,
    add_file,
    client_for,
    intake,
)
from app.tests.test_file_overview import (
    db as db,
)
from app.tests.test_file_overview import (
    template_database as template_database,
)


@pytest.fixture(autouse=True)
def activity_badges(monkeypatch):
    # Activity decoration is separate from cohort classification and pagination.
    monkeypatch.setattr(core, "_channel_unread_by_intake", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.admin_activity.unseen_counts_by_bucket", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.funding_opportunity_projection.summaries_for_intakes", AsyncMock(return_value={}))


async def test_each_clicked_count_matches_exact_total_and_ids_across_pages(db, monkeypatch):
    room = Bucket(id=uuid4(), name="Large active cohort")
    db.add(room)
    active = [intake(room) for _ in range(105)]
    db.add_all(active)
    approved, _, _ = await add_file(db, profile_status="approved", status="collecting")
    stale_approved, _, _ = await add_file(db, profile_status="collecting_docs", status="approved")
    denied, _, _ = await add_file(db, profile_status="denied", status="reviewing")
    archived_funded, _, _ = await add_file(db, profile_status="closed_won", archived=True)
    archived, _, _ = await add_file(db, archived=True)
    await add_file(db, profile_status="closed_won")
    await add_file(db, profile_status="closed_lost")
    outside, _, _ = await add_file(db)
    outside.created_at = datetime(2025, 12, 3, tzinfo=UTC)
    await db.commit()
    expected = {"active": {row.id for row in active} | {stale_approved.id}, "approved": {approved.id},
        "denied": {denied.id}, "archived": {archived_funded.id, archived.id}}
    original = core._lead_row
    calls = []
    def row_read(row, **kwargs):
        calls.append(row.id)
        return original(row, **kwargs)
    monkeypatch.setattr(core, "_lead_row", row_read)
    async with client_for(db) as client:
        cards = (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).json()
        for status, ids in expected.items():
            seen = set()
            for offset in range(0, len(ids), 25):
                calls.clear()
                result = await client.get("/admin/ai-underwriter-leads", params={**PARAMS,
                    "overview_status": status, "status_filter": "denied", "archived_filter": "funded", "limit": 25, "offset": offset})
                assert result.status_code == 200, result.text
                payload = result.json()
                assert payload["total"] == cards["files"][status] == len(ids)
                assert len(calls) == len(payload["items"]) <= 25
                page_ids = {row["id"] for row in payload["items"]}
                assert not seen & page_ids
                seen |= page_ids
                for row in payload["items"]:
                    if row["id"] == str(approved.id):
                        assert row["underwriting_status"] == "approved"
                    if row["id"] == str(stale_approved.id):
                        assert row["underwriting_status"] == "collecting_docs"
                    if row["id"] == str(archived_funded.id):
                        assert row["workspace_state"] == "archived"
            assert seen == {str(value) for value in ids}
        empty = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "active", "offset": 1000})
        assert empty.status_code == 200 and empty.json()["items"] == [] and empty.json()["total"] == 106


async def test_scope_and_applied_ny_period_match_cards_before_classification(db, monkeypatch):
    partner = uuid4()
    wanted, _, _ = await add_file(db, profile_status="approved", status="reviewed", business_name="Needle business", broker_id=partner)
    wanted.result_snapshot = {"probability_status": "Eligible"}
    denied, _, _ = await add_file(db, profile_status="denied", business_name="Needle business", broker_id=partner)
    denied.result_snapshot = {"probability_status": "Eligible"}
    for changes in ({"business_name": "Other business", "broker_id": partner},
            {"business_name": "Needle business", "broker_id": uuid4()},
            {"business_name": "Needle business", "broker_id": partner, "variant": "main_street_v1"}):
        row, _, _ = await add_file(db, profile_status="approved", **changes)
        row.result_snapshot = {"probability_status": "Eligible"}
    wrong_probability, _, _ = await add_file(db, profile_status="approved", business_name="Needle business", broker_id=partner)
    wrong_probability.result_snapshot = {"probability_status": "Not eligible"}
    await db.commit()
    summaries = AsyncMock(return_value={wanted.id: {"state": "opportunity"}, denied.id: {"state": "opportunity"}})
    monkeypatch.setattr("app.services.funding_opportunity_projection.summaries_for_intakes", summaries)
    params = {**PARAMS, "q": "Needle", "variant_filter": "dealer", "partner_user_id": str(partner),
        "probability_status": "Eligible", "opportunity_filter": "opportunity"}
    async with client_for(db) as client:
        cards = (await client.get("/admin/ai-underwriter-leads/overview", params=params)).json()
        result = await client.get("/admin/ai-underwriter-leads", params={**params, "overview_status": "approved"})
    assert result.status_code == 200, result.text
    assert result.json()["total"] == cards["files"]["approved"] == 1
    assert [row["id"] for row in result.json()["items"]] == [str(wanted.id)]


@pytest.mark.parametrize("day", [date(2026, 3, 8), date(2026, 11, 1)])
async def test_drilldown_uses_dst_aware_created_interval_with_exact_exclusive_end(db, day):
    period = reporting_period(day, day)
    room = Bucket(id=uuid4(), name="DST cohort")
    db.add(room)
    stamps = [period.starts_at - timedelta(microseconds=1), period.starts_at,
        period.ends_before - timedelta(microseconds=1), period.ends_before]
    rows = [intake(room) for _ in stamps]
    for row, stamp in zip(rows, stamps, strict=True):
        row.created_at = stamp
        db.add(row)
    await db.commit()
    params = {"date_from": day.isoformat(), "date_to": day.isoformat(), "timezone": "America/New_York"}
    async with client_for(db) as client:
        cards = (await client.get("/admin/ai-underwriter-leads/overview", params=params)).json()
        result = await client.get("/admin/ai-underwriter-leads", params={**params, "overview_status": "active"})
    assert result.status_code == 200, result.text
    assert result.json()["total"] == cards["files"]["active"] == 2
    assert {row["id"] for row in result.json()["items"]} == {str(rows[1].id), str(rows[2].id)}


async def test_exact_dealer_handoff_status_is_preserved_in_drilldown_row(db):
    row, bucket, _ = await add_file(db, status="collecting")
    dealer = DealerBusiness(id=uuid4(), name="Exact handoff", handoff_intake_id=row.id)
    owner = ApplicationProfile(dealer_id=dealer.id, primary_bucket_id=bucket.id, underwriting_status="approved")
    db.add_all([dealer, owner])
    await db.commit()
    async with client_for(db) as client:
        cards = (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).json()
        result = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "approved"})
    assert result.status_code == 200, result.text
    assert result.json()["total"] == cards["files"]["approved"] == 1
    assert result.json()["items"][0]["profile_id"] == str(owner.id)
    assert result.json()["items"][0]["underwriting_status"] == "approved"


async def test_legacy_filters_and_response_stay_unchanged_when_overview_mode_is_absent(db):
    old, _, _ = await add_file(db)
    old.created_at = datetime(2025, 1, 1, tzinfo=UTC)
    approved, _, _ = await add_file(db, profile_status="approved", status="approved")
    denied, _, _ = await add_file(db, profile_status="denied")
    archived_funded, _, _ = await add_file(db, profile_status="closed_won", archived=True)
    await db.commit()
    # Read through the real session as a request would. SQLite reloads timezone
    # columns as naive values; avoid mixing those with retained fixture objects.
    db.expire_all()
    async with client_for(db) as client:
        legacy = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "timezone": "Unused/Legacy", "archived_filter": "active"})
        assert legacy.status_code == 200, legacy.text
        assert set(legacy.json()) == {"items", "total", "limit", "offset"}
        assert {row["id"] for row in legacy.json()["items"]} == {str(old.id), str(approved.id)}
        archive = await client.get("/admin/ai-underwriter-leads", params={"archived_filter": "archived"})
        assert {row["id"] for row in archive.json()["items"]} == {str(denied.id)}
        drill = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "archived"})
        assert {row["id"] for row in drill.json()["items"]} == {str(archived_funded.id)}


async def test_explicit_mode_retains_permissions_and_rejects_invalid_filters(db):
    async with client_for(db) as client:
        for change in ({"overview_status": "funded"}, {"date_to": "2026-02-30"},
                {"date_to": "2026-01-01"}, {"timezone": "Invalid/Zone"}):
            response = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "active", **change})
            assert response.status_code == 422
    async with client_for(db, Role.LOAN_EXEC) as client:
        assert (await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "active"})).status_code == 200
    for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER):
        async with client_for(db, role) as client:
            assert (await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "active"})).status_code == 403


async def test_fresh_identity_map_reloads_complete_page_after_metadata_cohort(db):
    row, bucket, _ = await add_file(db, profile_status="approved", status="reviewed")
    review = BucketAIReview(id=uuid4(), bucket_id=bucket.id, status="completed",
        result={"probability_status": "Eligible", "one_next_step": "Review current file"})
    file = BucketFile(bucket_id=bucket.id, file_name="Synthetic evidence.pdf", content_type="application/pdf",
        size_bytes=100, s3_key="synthetic/evidence.pdf", status="uploaded")
    row.latest_review_id = review.id
    db.add_all([review, file])
    await db.commit()
    expected_id = str(row.id)
    db.expunge_all()
    async with client_for(db) as client:
        cards = await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)
        assert cards.status_code == 200 and cards.json()["files"]["approved"] == 1
        result = await client.get("/admin/ai-underwriter-leads", params={**PARAMS, "overview_status": "approved"})
    assert result.status_code == 200, result.text
    assert result.json()["total"] == 1
    item = result.json()["items"][0]
    assert item["id"] == expected_id and item["bucket_name"] == "Synthetic room"
    assert item["file_count"] == 1 and item["latest_review_status"] == "completed"
    assert item["probability_status"] == "Eligible" and item["one_next_step"] == "Review current file"
    assert item["underwriting_status"] == "approved"
    assert not db.new and not db.dirty and not db.deleted
