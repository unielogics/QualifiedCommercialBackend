"""Offering history and resale pricing cannot replace the funded contract."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.capital_partners import router_admin, schemas
from app.capital_partners.models import CpListing


def listing(**values):
    return CpListing(id=uuid4(), ref="QC-BZ-TEST", name="Historical offering", vertical="business",
                     status="draft", source_snapshot={}, products=[], **values)


def test_clients_cannot_forge_or_remove_funding_provenance():
    original = listing()
    router_admin._apply(original, schemas.ListingIn(source_snapshot={
        "servicing_facility_id": str(uuid4()), "funded_terms": {"amount": 1},
        "funding_lifecycle": {"state": "funded"}, "ordinary": "working copy",
    }))
    assert original.source_snapshot == {"ordinary": "working copy", "loan_dates": original.source_snapshot["loan_dates"]}
    original.source_snapshot = {"funding_lifecycle": {"state": "funded", "facility_id": str(uuid4())},
                                "financials": {"proposed_terms": {"amount": 100000}}}
    frozen = deepcopy(original.source_snapshot)
    router_admin._apply(original, schemas.ListingIn(source_snapshot={"financials": {"proposed_terms": {"amount": 1}}}))
    assert original.source_snapshot["funding_lifecycle"] == frozen["funding_lifecycle"]
    assert original.source_snapshot["financials"] == frozen["financials"]


@pytest.mark.asyncio
async def test_resale_contract_fixed_while_sale_allocation_is_reviewable():
    row = listing(loan_amount=100000, note_rate_pct=10, term_months=24, offered_amount=50000)
    row.source_snapshot = {"servicing_facility_id": str(uuid4())}
    db = SimpleNamespace()
    with pytest.raises(HTTPException, match="contractual"):
        await router_admin._guard_committed_listing_edit(db, row, schemas.ListingIn(note_rate_pct=20))
    # No committed capital: staff can price a participation without rewriting the contract.
    original = router_admin.L.committed_amounts
    router_admin.L.committed_amounts = AsyncMock(return_value={})
    try:
        await router_admin._guard_committed_listing_edit(db, row, schemas.ListingIn(offered_amount=40000))
        await router_admin._guard_committed_listing_edit(db, row, schemas.ListingIn(collateral_type="Recorded business assets"))
        row.published_at = datetime.now(UTC)
        with pytest.raises(HTTPException, match="contractual"):
            await router_admin._guard_committed_listing_edit(db, row, schemas.ListingIn(collateral_type="Different collateral"))
    finally:
        router_admin.L.committed_amounts = original


def test_resale_rejects_current_application_refresh():
    row = listing()
    row.source_snapshot = {"servicing_facility_id": str(uuid4())}
    with pytest.raises(HTTPException, match="recorded terms") as error:
        router_admin._require_profile_refresh_allowed(row)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_funded_initial_title_save_does_not_reload_new_proposal():
    row = listing(profile_id=uuid4())
    row.source_snapshot = {"funding_lifecycle": {"state": "funded"}, "financials": {"proposed_terms": {"amount": 100000}}}
    before = deepcopy(row.source_snapshot)
    await router_admin._apply_file_financing(SimpleNamespace(), row)
    assert row.source_snapshot == before


@pytest.mark.asyncio
async def test_manual_funding_review_requires_reason_and_preserves_original_record(monkeypatch):
    from app.capital_partners.services import funding_lifecycle, listings

    monkeypatch.setattr(funding_lifecycle, "reconcile_listing", AsyncMock(return_value=False))

    row = listing()
    row.status = "open"
    row.source_snapshot = {"funding_lifecycle": {"state": "review_required", "review_required": True},
                           "financials": {"proposed_terms": {"amount": 100000}}}
    actor_id = uuid4()
    event = AsyncMock()
    monkeypatch.setattr(listings, "log_event", event)
    with pytest.raises(listings.RuleError, match="reason"):
        await listings.transition(SimpleNamespace(), row, to="funded", actor_user_id=actor_id,
                                  reason=None, outcome=None, effective_at=None)
    assert row.status == "open"
    await listings.transition(SimpleNamespace(), row, to="funded", actor_user_id=actor_id,
                              reason="Reviewed the original executed funding evidence", outcome=None, effective_at=None)
    assert row.status == "funded"
    assert row.source_snapshot["financials"]["proposed_terms"]["amount"] == 100000
    assert row.source_snapshot["funding_lifecycle"]["reviewed_by_user_id"] == str(actor_id)
    assert row.source_snapshot["funding_lifecycle"]["review_required"] is False
    event.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconcile_endpoint_is_super_admin_only_and_does_not_publish():
    from app.tests.test_capital_partners import Scenario
    from app.tests.test_marketplace_ppm_lifecycle import ppm_harness

    async with ppm_harness() as h:
        scenario = Scenario(h)
        admin = await scenario.admin()
        row = await scenario.listing(admin, publish=False)
        h.current = admin
        response = await h.client.post("/api/v1/capital/admin/listings/reconcile-funding")
        assert response.status_code == 200, response.text
        assert response.json() == {"updated": 0, "review_required": 0}
        assert row.status == "draft" and row.published_at is None
        investor, _ = await scenario.member()
        h.current = investor
        assert (await h.client.post("/api/v1/capital/admin/listings/reconcile-funding")).status_code == 403


@pytest.mark.asyncio
async def test_retired_unpublished_draft_stays_private_to_members():
    from app.capital_partners.services import listings
    from app.tests.test_capital_partners import Scenario
    from app.tests.test_marketplace_ppm_lifecycle import ppm_harness

    async with ppm_harness() as h:
        scenario = Scenario(h)
        admin = await scenario.admin()
        row = await scenario.listing(admin, publish=False)
        row.status = "funded"
        row.source_snapshot = {"funding_lifecycle": {"state": "funded", "facility_id": str(uuid4())}}
        await h.db.flush()
        investor, _ = await scenario.member()
        h.current = investor
        assert (await h.client.get(f"/api/v1/capital/listings/{row.ref}")).status_code == 404
        assert all(item["id"] != row.id for item in (await listings.sold(h.db))["rows"])
        assert row.status == "funded" and row.published_at is None
