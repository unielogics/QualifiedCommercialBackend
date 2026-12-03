"""Resale source provenance and PPMs cannot drift to the next borrower proposal."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.capital_partners.models import CpListing
from app.capital_partners.services import offering_source, ppm, prefill, refresh, sync
from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing


def resale():
    profile = SimpleNamespace(id=uuid4(), industry="A later proposal", naics_label="A later industry")
    terms = {"amount": 125000, "rate_pct": 10, "term_months": 12, "currency": "USD",
        "deal_budget_snapshot": {"revision": 2, "currency": "USD", "costs_confirmed": True, "rows": []},
        "deal_budget_calculation": {"status": "ready"}}
    facility = SimpleNamespace(id=uuid4(), profile_id=profile.id, status="closed", term_kind="application_term_sheet",
        term_sheet_id=uuid4(), term_sheet_version=2, terms=deepcopy(terms))
    listing = CpListing(id=uuid4(), ref="QC-BZ-1234", name="Recorded resale", vertical="business",
        profile_id=profile.id, source_kind="profile", status="draft", loan_amount=125000, note_rate_pct=10,
        term_months=12, offered_amount=50000, minimum_investment=10000, payment_frequency="monthly", documents=[],
        source_snapshot={"servicing_facility_id": str(facility.id),
            "servicing_terms_ref": {"kind": facility.term_kind, "id": str(facility.term_sheet_id), "version": 2},
            "funded_terms": terms, "financials": {"proposed_terms": {"amount": 999999, "rate_pct": 99},
                "deal_budget": {"current": {"currency": "EUR"}}}})
    return listing, profile, facility


class SavedDb:
    def __init__(self, profile, facility):
        self.profile, self.facility = profile, facility

    async def get(self, model, identity, **kwargs):
        if model is CoverageClosing and identity == self.facility.id:
            return self.facility
        if model is ApplicationProfile and identity == self.profile.id:
            return self.profile
        return None

    async def execute(self, query):
        return SimpleNamespace(scalar_one_or_none=lambda: None)


def test_frozen_source_reconstructs_financials_and_does_not_mutate_snapshot():
    listing, _, _ = resale()
    before = deepcopy(listing.source_snapshot)
    frozen = offering_source.frozen_source(listing)
    assert frozen["financials"]["proposed_terms"]["amount"] == 125000
    assert frozen["financials"]["deal_budget"]["current"]["currency"] == "USD"
    assert listing.source_snapshot == before
    assert frozen["file_fingerprints"] == offering_source.frozen_source(listing)["file_fingerprints"]


@pytest.mark.parametrize("change", [
    lambda snapshot: snapshot.update(servicing_facility_id="not-a-facility"),
    lambda snapshot: snapshot.update(servicing_terms_ref={}),
    lambda snapshot: snapshot["servicing_terms_ref"].update(version=0),
    lambda snapshot: snapshot["servicing_terms_ref"].update(version=True),
    lambda snapshot: snapshot.update(funded_terms={"amount": 0}),
])
def test_invalid_resale_provenance_is_blocked(change):
    listing, _, _ = resale()
    change(listing.source_snapshot)
    with pytest.raises(HTTPException) as error:
        offering_source.frozen_source(listing)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_source_verifies_exact_facility_and_terms_without_live_profile_reads(monkeypatch):
    listing, profile, facility = resale()
    live = AsyncMock(side_effect=AssertionError("A resale must not read the current proposal"))
    monkeypatch.setattr(prefill, "readiness_snapshot", live)
    db = SavedDb(profile, facility)
    assert (await offering_source.source_snapshot_for_listing(db, listing, None))["financials"]["proposed_terms"]["amount"] == 125000
    facility.term_sheet_version += 1
    with pytest.raises(HTTPException):
        await offering_source.source_snapshot_for_listing(db, listing, profile)
    facility.term_sheet_version -= 1
    facility.terms["amount"] = 999999
    with pytest.raises(HTTPException):
        await offering_source.source_snapshot_for_listing(db, listing, profile)
    live.assert_not_awaited()


@pytest.mark.asyncio
async def test_initial_funding_keeps_existing_saved_source_behavior(monkeypatch):
    initial, profile, facility = resale()
    initial.source_snapshot = {}
    live = AsyncMock(return_value={"financials": {"proposed_terms": {"amount": 456}}})
    monkeypatch.setattr(prefill, "readiness_snapshot", live)
    result = await offering_source.source_snapshot_for_listing(SavedDb(profile, facility), initial, profile)
    assert result["financials"]["proposed_terms"]["amount"] == 456
    live.assert_awaited_once()


@pytest.mark.asyncio
async def test_resale_ppm_is_stable_across_later_proposals_but_binds_sale_price(monkeypatch):
    listing, profile, facility = resale()
    live = AsyncMock(side_effect=AssertionError("No newer profile financing may enter this PPM"))
    monkeypatch.setattr(prefill, "readiness_snapshot", live)
    db = SavedDb(profile, facility)
    before = await ppm.saved_context(db, listing)
    assert before["financials"]["proposed_terms"]["amount"] == 125000
    assert before["budget"]["currency"] == "USD"
    assert not any(row["key"] in {"listing_snapshot", "financing_outdated"} for row in before["missing"])
    profile.financial_plan = {"new_loan_amount": 900000, "new_loan_rate_pct": 50}
    profile.industry = "Changed industry"
    assert (await ppm.saved_context(db, listing))["fingerprint"] == before["fingerprint"]
    listing.offered_amount = 51000
    assert (await ppm.saved_context(db, listing))["fingerprint"] != before["fingerprint"]
    live.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_file_refresh_and_canonical_replacement_are_blocked_for_resale():
    listing, _, _ = resale()
    with pytest.raises(HTTPException) as error:
        await refresh.request(None, listing)
    assert error.value.detail["code"] == "resale_source_frozen"
    with pytest.raises(HTTPException):
        sync.apply_canonical_financing(listing, {"financials": {"proposed_terms": {"amount": 999999}}})
    with pytest.raises(HTTPException):
        refresh._enqueue(listing)
    assert listing.loan_amount == 125000


@pytest.mark.asyncio
async def test_resale_sync_uses_frozen_source_and_never_claims_an_unpublished_draft_is_current(monkeypatch):
    listing, profile, facility = resale()
    live = AsyncMock(side_effect=AssertionError("Resale sync cannot follow the next profile proposal"))
    monkeypatch.setattr(sync, "current_fingerprints", live)
    db = SavedDb(profile, facility)
    draft = await sync.sync_for_listing(db, listing)
    assert draft["source_basis"] == "funded_loan" and not draft["profile_refresh_allowed"]
    assert not draft["published"] and not draft["up_to_date"] and draft["changed"] == []
    assert draft["source"]["facility_id"] == str(facility.id)
    listing.published_at = datetime.now(UTC)
    listing.source_snapshot = {**listing.source_snapshot, **sync.publication_view(listing)}
    published = await sync.sync_for_listing(db, listing)
    assert published["published"] and published["up_to_date"] and published["changed"] == []
    profile.financial_plan = {"new_loan_amount": 999999}
    assert (await sync.sync_for_listing(db, listing))["changed"] == []
    listing.offered_amount = 52000
    pending = await sync.sync_for_listing(db, listing)
    assert not pending["up_to_date"] and pending["changed"] == [{"key": "offering", "label": "Resale offering review"}]
    live.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,metadata", [
    ("funded", None), ("repaid", None), ("workout", None),
    ("open", {"state": "review_required"}), ("draft", {"state": "funded"}), ("open", {}),
])
async def test_historical_and_funding_review_offers_cannot_refresh_or_replace_financing(status, metadata):
    listing, _, _ = resale()
    listing.status = status
    listing.source_snapshot = {"financials": {"proposed_terms": {"amount": 125000}}}
    if metadata is not None:
        listing.source_snapshot["funding_lifecycle"] = metadata
    with pytest.raises(HTTPException) as error:
        await refresh.request(None, listing)
    assert error.value.detail["code"] == "funded_source_frozen"
    with pytest.raises(HTTPException):
        refresh._enqueue(listing)
    with pytest.raises(HTTPException):
        sync.apply_canonical_financing(listing, {"financials": {"proposed_terms": {"amount": 999999}}})
    assert listing.loan_amount == 125000


@pytest.mark.asyncio
async def test_worker_claim_rechecks_funding_review_after_lock_and_blocks_prior_job(monkeypatch):
    listing, _, _ = resale()
    listing.source_snapshot = {"funding_lifecycle": {"state": "review_required"},
        refresh.KEY: {"status": "queued", "job_id": str(uuid4())}}
    locked = AsyncMock(return_value=listing)
    monkeypatch.setattr(refresh, "_load", locked)
    db = SimpleNamespace(commit=AsyncMock())
    assert await refresh._claim(db, listing.id) is None
    locked.assert_awaited_once_with(db, listing.id, lock=True)
    assert listing.source_snapshot[refresh.KEY]["status"] == "blocked"
    assert listing.source_snapshot[refresh.KEY]["error_code"] == "funded_source_frozen"
    db.commit.assert_awaited_once()
