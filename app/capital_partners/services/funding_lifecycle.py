"""Retire the original capital raise when its exact financing is funded.

Funded-loan resale offerings are independent listings. Profile identity and
matching dollar amounts alone never establish that an offering was funded.
"""

from copy import deepcopy
from datetime import UTC, datetime, time
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from app.models.application_profile import ApplicationProfile
from app.models.application_terms import ApplicationTermSheet
from app.models.coverage_closing import CoverageClosing
from app.models.payments import ActualFundingConfirmation
from app.models.production_package import ProductionPackage, ProductionTermSheet

from .. import enums as E
from ..models import CpListing, CpListingEvent

INITIAL_STATES = frozenset({E.ListingStatus.DRAFT, E.ListingStatus.OPEN,
                            E.ListingStatus.CLOSING, E.ListingStatus.FULLY_SUBSCRIBED})


def _snapshot(listing):
    value = getattr(listing, "source_snapshot", None)
    return value if isinstance(value, dict) else {}


def offering_type(listing):
    return "resale" if _snapshot(listing).get("servicing_facility_id") else "initial_funding"


def funding_metadata(listing):
    value = _snapshot(listing).get("funding_lifecycle")
    return value if isinstance(value, dict) else None


def review_required(listing):
    metadata = funding_metadata(listing) or {}
    return bool(metadata.get("review_required") or metadata.get("state") == "review_required")


def _aware(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _ref(value):
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    kind = "application_term_sheet" if kind == "client_terms" else kind
    if kind not in {"application_term_sheet", "production_term_sheet"}:
        return None
    try:
        identity = str(UUID(str(value.get("id"))))
    except (ValueError, TypeError, AttributeError):
        return None
    version = value.get("version")
    if type(version) is not int or version < 1:
        return None
    return {"kind": kind, "id": identity, "version": version}


def listing_terms(listing):
    snapshot = _snapshot(listing)
    # Published economics stay authoritative even when the desk edits a new draft.
    financials = (snapshot.get("active_financials") if getattr(listing, "published_at", None) and
                  isinstance(snapshot.get("active_financials"), dict) else snapshot.get("financials")) or {}
    proposed = financials.get("proposed_terms") or {}
    recorded = _ref(proposed.get("recorded_terms_ref"))
    if recorded:
        return recorded
    # Older prefill snapshots record a production-sheet identity separately.
    legacy = {"kind": "production_term_sheet", "id": snapshot.get("term_sheet_id"),
              "version": (snapshot.get("term_sheet") or {}).get("version")}
    return _ref(legacy)


async def _profile(db, *, profile_id=None, loan_id=None):
    stmt = select(ApplicationProfile)
    if profile_id is not None:
        stmt = stmt.where(ApplicationProfile.id == profile_id)
    elif loan_id is not None:
        stmt = stmt.where(ApplicationProfile.loan_id == loan_id)
    else:
        return None
    return (await db.scalars(stmt.with_for_update().execution_options(populate_existing=True))).one_or_none()


async def _evidence(db, profile, *, confirmation=None, facility=None):
    facilities = list((await db.scalars(select(CoverageClosing).where(
        CoverageClosing.profile_id == profile.id, CoverageClosing.status == "closed",
    ))).all())
    if facility is not None and facility.status == "closed" and facility.profile_id == profile.id:
        facilities = [row for row in facilities if row.id != facility.id] + [facility]
    confirmations = list((await db.scalars(select(ActualFundingConfirmation).where(
        ActualFundingConfirmation.application_profile_id == profile.id,
    ).order_by(ActualFundingConfirmation.version.desc(), ActualFundingConfirmation.id))).all())
    if confirmation is not None and confirmation.application_profile_id == profile.id:
        confirmations = [confirmation, *[row for row in confirmations if row.id != confirmation.id]]
    by_confirmation = {row.funding_confirmation_id: row for row in facilities if row.funding_confirmation_id}
    result = []
    for row in facilities:
        receipt = next((item for item in confirmations if item.id == row.funding_confirmation_id), None)
        result.append({"term_ref": {"kind": row.term_kind, "id": str(row.term_sheet_id), "version": row.term_sheet_version},
            "facility_id": str(row.id), "confirmation_id": str(receipt.id) if receipt else None,
            "funded_on": row.closing_date, "recorded_at": row.closed_at or (receipt.confirmed_at if receipt else None)})
    for receipt in confirmations:
        if receipt.id in by_confirmation:
            continue
        owner = None
        if receipt.funding_reference:
            # A recorded transaction reference can bind a closing that predates its FK.
            from app.services.servicing_funding import _amount_and_party_match
            matched = [row for row in facilities if row.creditor_name and row.closing_date and row.terms.get("amount") is not None
                       and (row.closing_reference or "").strip() == receipt.funding_reference.strip()
                       and _amount_and_party_match(receipt, row)]
            owner = matched[0] if len(matched) == 1 else None
        ref = None
        if owner is not None:
            ref = {"kind": owner.term_kind, "id": str(owner.term_sheet_id), "version": owner.term_sheet_version}
        elif receipt.production_package_id:
            row = (await db.execute(select(ProductionPackage, ProductionTermSheet).join(
                ProductionTermSheet, ProductionTermSheet.id == ProductionPackage.term_sheet_id,
            ).where(ProductionPackage.id == receipt.production_package_id,
                    ProductionPackage.profile_id == profile.id, ProductionPackage.stage == 2,
                    ProductionTermSheet.profile_id == profile.id))).one_or_none()
            if row:
                ref = {"kind": "production_term_sheet", "id": str(row[1].id), "version": row[1].version}
        result.append({"term_ref": ref, "facility_id": str(owner.id) if owner else None,
            "confirmation_id": str(receipt.id), "funded_on": receipt.actual_funding_date,
            "recorded_at": receipt.confirmed_at})
    return result


async def _event(db, listing, kind, actor_user_id, metadata):
    db.add(CpListingEvent(listing_id=listing.id, kind=kind, actor_user_id=actor_user_id,
        detail=deepcopy(metadata), occurred_at=datetime.now(UTC)))
    await db.flush()


async def _reconcile(db, listing, profile, evidence, actor_user_id):
    if offering_type(listing) == "resale" or listing.status not in INITIAL_STATES | {E.ListingStatus.FUNDED}:
        return False
    ref = listing_terms(listing)
    exact = [proof for proof in evidence if ref and proof["term_ref"] == ref]
    if exact:
        # Prefer the proof that preserves the exact serviced facility identity.
        proof = next((item for item in exact if item["facility_id"] and item["confirmation_id"]),
                     next((item for item in exact if item["facility_id"]), exact[0]))
        funded_on = proof["funded_on"]
        if funded_on is None:
            return False
        reviewed = {key: value for key, value in (funding_metadata(listing) or {}).items()
                    if key in {"reviewed_by_user_id", "reviewed_at", "review_reason"}}
        metadata = {**reviewed, "review_required": False, "state": "funded", "facility_id": proof["facility_id"],
            "confirmation_id": proof["confirmation_id"], "funded_on": funded_on.isoformat(), "term_ref": ref}
        if listing.status == E.ListingStatus.FUNDED:
            if funding_metadata(listing) != metadata:
                listing.source_snapshot = {**_snapshot(listing), "funding_lifecycle": metadata}
                await _event(db, listing, "funding.provenance_bound", actor_user_id, metadata)
            return False
        listing.status = E.ListingStatus.FUNDED
        listing.funded_at = listing.funded_at or datetime.combine(funded_on, time.min, ZoneInfo("America/New_York"))
        listing.outcome = listing.outcome or E.ListingOutcome.PERFORMING
        listing.source_snapshot = {**_snapshot(listing), "funding_lifecycle": metadata}
        await _event(db, listing, "status.funded", actor_user_id, {"automatic": True, **metadata})
        return True
    if listing.status == E.ListingStatus.FUNDED:
        return False
    # Never turn the next loan's offering into the preceding loan's funded offer.
    preexisting = [proof for proof in evidence if _aware(listing.created_at) is not None
                   and _aware(proof["recorded_at"]) is not None
                   and _aware(listing.created_at) <= _aware(proof["recorded_at"])]
    if not preexisting:
        return False
    # Other exact financings do not belong to this offer, but they must not
    # hide a separate unbound manual funding record on the same file.
    if ref:
        preexisting = [proof for proof in preexisting if proof["term_ref"] is None]
        if not preexisting:
            return False
    if ref:
        model = ApplicationTermSheet if ref["kind"] == "application_term_sheet" else ProductionTermSheet
        sheet = await db.get(model, UUID(ref["id"]))
        if sheet is None or sheet.profile_id != profile.id:
            return False
        if all(_aware(sheet.created_at) > _aware(proof["recorded_at"]) for proof in preexisting):
            return False
    if review_required(listing):
        return False
    metadata = {"review_required": True, "state": "review_required", "facility_id": None,
        "confirmation_id": preexisting[0]["confirmation_id"],
        "reason": "Funding is recorded for this file, but this original offering is not bound to its exact financing. Review the funding linkage before publishing or accepting subscriptions."}
    listing.source_snapshot = {**_snapshot(listing), "funding_lifecycle": metadata}
    await _event(db, listing, "funding.review_required", actor_user_id, metadata)
    return False


async def reconcile_listing(db, listing, *, actor_user_id=None):
    """Lock profile before listing, refresh, and apply only source-proven transitions."""
    profile = await _profile(db, profile_id=getattr(listing, "profile_id", None), loan_id=getattr(listing, "loan_id", None))
    if profile is None:
        await db.refresh(listing, with_for_update=True)
        await db.refresh(listing, attribute_names=["documents"])
        return False
    await db.refresh(listing, with_for_update=True)
    await db.refresh(listing, attribute_names=["documents"])
    if listing.profile_id not in {None, profile.id} or (listing.profile_id is None and listing.loan_id != profile.loan_id):
        raise HTTPException(409, "The offering source changed. Reload before continuing")
    return await _reconcile(db, listing, profile, await _evidence(db, profile), actor_user_id)


async def sync_funding(db, profile_id, *, confirmation=None, facility=None, actor_user_id=None):
    """Flush alongside the funding transaction; callers retain commit/rollback ownership."""
    profile = await _profile(db, profile_id=profile_id)
    if profile is None:
        return {"funded": 0, "review_required": 0}
    lineage = CpListing.profile_id == profile.id
    if profile.loan_id is not None:
        lineage = or_(lineage, and_(CpListing.profile_id.is_(None), CpListing.loan_id == profile.loan_id))
    rows = (await db.scalars(select(CpListing).where(lineage, CpListing.status.in_(INITIAL_STATES | {E.ListingStatus.FUNDED}))
        .order_by(CpListing.id).with_for_update().execution_options(populate_existing=True))).all()
    evidence = await _evidence(db, profile, confirmation=confirmation, facility=facility)
    funded = 0
    for row in rows:
        funded += int(await _reconcile(db, row, profile, evidence, actor_user_id))
    return {"funded": funded, "review_required": sum(review_required(row) for row in rows)}


async def guard_initial_funding(db, listing):
    await reconcile_listing(db, listing)
    if offering_type(listing) == "initial_funding" and (listing.status == E.ListingStatus.FUNDED or review_required(listing)):
        raise HTTPException(409, "This initial funding offer is funded or requires funding review. Create a separate resale offering from the serviced loan when appropriate")
