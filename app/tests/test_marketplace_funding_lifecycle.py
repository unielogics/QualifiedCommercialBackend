"""Exact-source funding retirement, ambiguity protection and funding hook replays."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.capital_partners.models import CpListing, CpListingEvent
from app.capital_partners.services import funding_lifecycle as lifecycle
from app.enums import Role
from app.models.payments import ActualFundingConfirmation
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.schemas.payments import FundingConfirmationCreate
from app.services import coverage_closing, payments
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_investor_loan_access import Harness

NOW = datetime(2026, 12, 3, 14, tzinfo=UTC)


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "marketplace_funding")


@pytest.fixture
async def h(database, tmp_path):
    async with sqlite_session(database, tmp_path) as db:
        harness = Harness(db)
        async with harness.client:
            yield harness


def ref(facility):
    return {"kind": facility.term_kind, "id": str(facility.term_sheet_id), "version": facility.term_sheet_version}


async def offer(h, profile, *, terms=None, status="open", snapshot=None, created_at=None):
    source = deepcopy(snapshot or {})
    if terms:
        source["financials"] = {"proposed_terms": {"recorded_terms_ref": terms}}
    row = CpListing(id=uuid4(), ref=f"QC-{uuid4().hex[:15]}", profile_id=profile.id,
        source_kind="profile", vertical="business", name="Original raise", loan_amount=1200,
        offered_amount=1200, minimum_investment=100, status=status, source_snapshot=source,
        created_at=created_at or NOW - timedelta(days=10))
    h.db.add(row)
    await h.db.flush()
    return row


async def funded(h):
    loan, profile = await h.facility()
    loan.closed_at = NOW
    loan.creditor_name = "Example Capital"
    loan.closing_reference = "Actual wire 123"
    await h.db.flush()
    return loan, profile


async def confirmation(h, profile, *, at=NOW, package_id=None):
    row = ActualFundingConfirmation(id=uuid4(), application_profile_id=profile.id,
        actual_funding_date=date(2026, 1, 1), actual_funded_amount=Decimal("1200"), funding_party_name="Example Capital",
        funding_reference="Actual wire 123", version=1, confirmed_at=at,
        production_package_id=package_id, source="production_attestation" if package_id else "manual")
    h.db.add(row)
    await h.db.flush()
    return row


@pytest.mark.parametrize("status", ["draft", "open", "closing", "fully_subscribed"])
async def test_exact_closed_facility_retires_initial_offering_once_preserving_history(h, status):
    loan, profile = await funded(h)
    recorded = {**ref(loan), "kind": "client_terms"}
    listing = await offer(h, profile, terms=recorded, status=status)
    listing.published_at = NOW - timedelta(days=5)
    listing.source_snapshot = {**listing.source_snapshot, "active_financials": deepcopy(listing.source_snapshot["financials"]),
        "financials": {"proposed_terms": {"recorded_terms_ref": {**recorded, "id": str(uuid4())}}},
        "published": {"package": {"generation_id": "retained"}}}
    preserved = deepcopy(listing.source_snapshot)
    assert await lifecycle.reconcile_listing(h.db, listing)
    assert listing.status == "funded" and listing.outcome == "performing"
    assert listing.source_snapshot["published"] == preserved["published"]
    assert listing.source_snapshot["active_financials"] == preserved["active_financials"]
    assert listing.source_snapshot["financials"] == preserved["financials"]
    metadata = lifecycle.funding_metadata(listing)
    assert metadata["facility_id"] == str(loan.id) and metadata["term_ref"] == ref(loan)
    first_funded_at = listing.funded_at
    assert not await lifecycle.reconcile_listing(h.db, listing)
    assert listing.funded_at.replace(tzinfo=None) == first_funded_at.replace(tzinfo=None)
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent)) == 1


async def test_resale_future_financing_and_terminal_rows_are_not_retired(h):
    loan, profile = await funded(h)
    initial = await offer(h, profile, terms=ref(loan))
    resale = await offer(h, profile, terms=ref(loan), snapshot={"servicing_facility_id": str(loan.id)})
    future = await offer(h, profile, terms={**ref(loan), "id": str(uuid4())}, created_at=NOW + timedelta(days=1))
    old = await offer(h, profile, terms=ref(loan), status="repaid")
    result = await lifecycle.sync_funding(h.db, profile.id, facility=loan)
    assert result == {"funded": 1, "review_required": 0}
    assert initial.status == "funded" and resale.status == "open" and future.status == "open" and old.status == "repaid"
    assert lifecycle.offering_type(resale) == "resale"


async def test_manual_unbound_confirmation_requires_review_without_amount_inference(h):
    loan, profile = await funded(h)
    loan.status = "scheduled"
    row = await offer(h, profile)
    future = await offer(h, profile, created_at=NOW + timedelta(days=1))
    receipt = await confirmation(h, profile)
    result = await lifecycle.sync_funding(h.db, profile.id, confirmation=receipt)
    assert result == {"funded": 0, "review_required": 1}
    assert row.status == "open" and lifecycle.review_required(row)
    assert future.status == "open" and not lifecycle.review_required(future)
    assert lifecycle.funding_metadata(row)["confirmation_id"] == str(receipt.id)
    await lifecycle.sync_funding(h.db, profile.id, confirmation=receipt)
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent)) == 1
    # Later exact closed-facility provenance resolves the review flag.
    loan.status = "closed"
    loan.funding_confirmation_id = receipt.id
    row.source_snapshot = {**row.source_snapshot, "financials": {"proposed_terms": {"recorded_terms_ref": ref(loan)}}}
    await h.db.flush()
    assert await lifecycle.reconcile_listing(h.db, row)
    assert row.status == "funded" and not lifecycle.review_required(row)


async def test_production_attestation_hook_then_closing_bind_exact_facility(h, monkeypatch):
    loan, profile = await funded(h)
    loan.term_kind = "production_term_sheet"
    sheet = ProductionTermSheet(id=loan.term_sheet_id, profile_id=profile.id, version=1, status="current",
        funding_party_kind="private", funding_party_name="Example Capital", facility_type="term_loan",
        approved_amount=1200, min_activation_amount=1200, rate_pct=5, term_months=12, monthly_debt_service=110)
    parent = ProductionPackage(id=uuid4(), profile_id=profile.id, stage=1, status="executed")
    revision = ProductionPackageRevision(id=uuid4(), package_id=parent.id, revision_no=1, document_key="agreement",
        document_title="Agreement", document_version="1", content_sha256="a" * 64)
    package = ProductionPackage(id=uuid4(), profile_id=profile.id, stage=2, status="executed", term_sheet_id=sheet.id,
        parent_package_id=parent.id, source_revision_id=revision.id, executed_at=NOW,
        executed_pdf_s3_key="immutable/executed.pdf", executed_pdf_sha256="b" * 64)
    final_revision = ProductionPackageRevision(id=uuid4(), package_id=package.id, revision_no=1, stage=2,
        document_key="agreement", document_title="Agreement", document_version="1", content_sha256="b" * 64)
    package.frozen_revision_id = final_revision.id
    h.db.add_all([sheet, parent, revision, package, final_revision])
    loan.status = "scheduled"  # The actual attestation can precede servicing closing.
    listing = await offer(h, profile, snapshot={"term_sheet_id": str(sheet.id), "term_sheet": {"version": 1}})
    await h.db.flush()
    actor = await h.user(Role.SUPER_ADMIN)
    monkeypatch.setattr(payments, "log_event", AsyncMock())
    receipt = await payments.confirm_actual_funding(h.db, profile=profile, actor=actor,
        trusted_production_attestation=True, payload=FundingConfirmationCreate(
            actual_funding_date=date(2026, 1, 1), actual_funded_amount=1200, funding_party_name="Example Capital",
            funding_reference="Actual wire 123", production_package_id=package.id, source="production_attestation"))
    assert listing.status == "funded"
    assert lifecycle.funding_metadata(listing)["confirmation_id"] == str(receipt.id)
    assert lifecycle.funding_metadata(listing)["facility_id"] is None
    listing.source_snapshot = {**listing.source_snapshot, "funding_lifecycle": {
        **lifecycle.funding_metadata(listing), "reviewed_by_user_id": str(actor.id), "reviewed_at": NOW.isoformat(),
        "review_reason": "Staff confirmed the original financing"}}
    loan.status = "closed"
    loan.funding_confirmation_id = receipt.id
    await lifecycle.sync_funding(h.db, profile.id, facility=loan, actor_user_id=actor.id)
    assert lifecycle.funding_metadata(listing)["facility_id"] == str(loan.id)
    assert lifecycle.funding_metadata(listing)["review_reason"] == "Staff confirmed the original financing"
    await lifecycle.sync_funding(h.db, profile.id, facility=loan, actor_user_id=actor.id)
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent).where(CpListingEvent.kind == "status.funded")) == 1
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent).where(CpListingEvent.kind == "funding.provenance_bound")) == 1


async def test_unrelated_profiles_and_rollback_do_not_mutate_offerings(h):
    loan, profile = await funded(h)
    other_loan, other_profile = await funded(h)
    listing = await offer(h, profile, terms=ref(loan))
    stranger = await offer(h, other_profile, terms=ref(other_loan))
    await h.db.commit()
    assert await lifecycle.reconcile_listing(h.db, listing)
    await h.db.rollback()
    await h.db.refresh(listing)
    await h.db.refresh(stranger)
    assert listing.status == "open" and stranger.status == "open"
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent)) == 0


async def test_manual_payment_confirmation_hook_and_replay_keep_single_review_event(h, monkeypatch):
    loan, profile = await funded(h)
    loan.status = "scheduled"
    listing = await offer(h, profile)
    actor = await h.user(Role.SUPER_ADMIN)
    monkeypatch.setattr(payments, "log_event", AsyncMock())
    payload = FundingConfirmationCreate(actual_funding_date=date(2026, 1, 1), actual_funded_amount=1200,
        funding_party_name="Example Capital", funding_reference="Wire manual", note="Confirmed cleared funding")
    first = await payments.confirm_actual_funding(h.db, profile=profile, payload=payload, actor=actor)
    assert lifecycle.review_required(listing) and listing.status == "open"
    second = await payments.confirm_actual_funding(h.db, profile=profile, payload=payload, actor=actor)
    assert second.id == first.id
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent)) == 1


async def test_closed_posting_replay_reconciles_exact_listing_with_real_orm(h, monkeypatch):
    loan, profile = await funded(h)
    listing = await offer(h, profile, terms=ref(loan))
    actor = await h.user(Role.SUPER_ADMIN)
    state = {"status": "closed", "creditor_name": loan.creditor_name}
    monkeypatch.setattr(coverage_closing, "context", AsyncMock(return_value=(loan, object(), state)))
    payload = SimpleNamespace(kind=loan.term_kind, term_sheet_id=loan.term_sheet_id,
                              creditor_name=loan.creditor_name, reference=loan.closing_reference)
    assert await coverage_closing.close(h.db, profile, actor, payload) == state
    assert listing.status == "funded"
    await coverage_closing.close(h.db, profile, actor, payload)
    assert await h.db.scalar(select(func.count()).select_from(CpListingEvent)) == 1


async def test_manual_reference_can_attach_confirmation_to_legacy_closing(h):
    loan, profile = await funded(h)
    listing = await offer(h, profile, terms=ref(loan))
    receipt = await confirmation(h, profile)
    receipt.funding_reference = "  Actual wire 123  "
    await h.db.flush()
    assert await lifecycle.reconcile_listing(h.db, listing)
    assert lifecycle.funding_metadata(listing)["facility_id"] == str(loan.id)
    assert lifecycle.funding_metadata(listing)["confirmation_id"] == str(receipt.id)


@pytest.mark.parametrize("future_terms", [False, True])
async def test_unrelated_exact_funding_does_not_hide_manual_ambiguity_or_capture_future_terms(h, future_terms):
    loan_a, profile = await funded(h)
    sheet_b = ProductionTermSheet(id=uuid4(), profile_id=profile.id, version=1, status="current",
        funding_party_kind="private", funding_party_name="Different Capital", facility_type="term_loan",
        approved_amount=1200, min_activation_amount=1200, rate_pct=5, term_months=12, monthly_debt_service=110,
        created_at=NOW + timedelta(days=2) if future_terms else NOW - timedelta(days=5))
    h.db.add(sheet_b)
    listing_b = await offer(h, profile, terms={"kind": "production_term_sheet", "id": str(sheet_b.id), "version": 1})
    manual_b = await confirmation(h, profile, at=NOW + timedelta(days=1))
    manual_b.funding_reference = "Separate financing B"
    await h.db.flush()
    assert not await lifecycle.reconcile_listing(h.db, listing_b)
    assert listing_b.status == "open"
    assert lifecycle.review_required(listing_b) is (not future_terms)
    if not future_terms:
        assert lifecycle.funding_metadata(listing_b)["confirmation_id"] == str(manual_b.id)
    assert loan_a.status == "closed"
