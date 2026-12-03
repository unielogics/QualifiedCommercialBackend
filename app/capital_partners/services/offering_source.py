"""Keep a resale bound to its funded facility instead of the file's next proposal."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from uuid import UUID

from fastapi import HTTPException

from app.models.coverage_closing import CoverageClosing

RESALE_REVIEW_MESSAGE = (
    "This resale uses the exact funded loan's recorded terms. Review its sale pricing and PPM; "
    "refreshing or replacing it from the current application proposal is not supported."
)


def is_resale(listing):
    snapshot = getattr(listing, "source_snapshot", None)
    return isinstance(snapshot, dict) and snapshot.get("servicing_facility_id") not in (None, "")


def file_refresh_blocker(listing):
    if is_resale(listing):
        return {"code": "resale_source_frozen", "message": RESALE_REVIEW_MESSAGE}
    snapshot = getattr(listing, "source_snapshot", None)
    if ((isinstance(snapshot, dict) and "funding_lifecycle" in snapshot)
        or getattr(listing, "status", None) in {"funded", "repaid", "workout"}):
        return {"code": "funded_source_frozen", "message": (
            "This initial funding offer has recorded funding or requires funding review. "
            "Its financing is retained; review the funding record or prepare a separate resale "
            "from the exact serviced loan instead of refreshing the current proposal."
        )}
    return None


def require_file_refresh_allowed(listing):
    blocker = file_refresh_blocker(listing)
    if blocker:
        raise HTTPException(409, blocker)


def _invalid():
    return HTTPException(409, {"code": "resale_source_invalid", "message": (
        "The resale's funded-loan source could not be verified. Open the exact funded loan "
        "and prepare a new resale draft before reviewing or publishing."
    )})


def frozen_source(listing):
    """Return deterministic saved facts; never trust a later profile financial snapshot."""
    if not is_resale(listing):
        raise _invalid()
    snapshot = deepcopy(listing.source_snapshot)
    ref, terms = snapshot.get("servicing_terms_ref"), snapshot.get("funded_terms")
    try:
        facility_id = UUID(str(snapshot["servicing_facility_id"]))
        if not isinstance(ref, dict) or ref.get("kind") not in {"application_term_sheet", "production_term_sheet"}:
            raise ValueError
        sheet_id = UUID(str(ref.get("id")))
        if type(ref.get("version")) is not int or ref["version"] < 1 or not isinstance(terms, dict):
            raise ValueError
        amount = Decimal(str(terms.get("amount")))
        if not amount.is_finite() or amount <= 0:
            raise ValueError
    except (ValueError, TypeError, InvalidOperation, KeyError) as exc:
        raise _invalid() from exc

    from .sync import saved_source_fingerprint

    reference = {"kind": ref["kind"], "id": str(sheet_id), "version": ref["version"]}
    budget = {"current": deepcopy(terms.get("deal_budget_snapshot")) or {},
              "calculation": deepcopy(terms.get("deal_budget_calculation")) or {}}
    financials = {"proposed_terms": deepcopy(terms), "deal_budget": budget}
    if isinstance(terms.get("collateral_snapshot"), dict):
        financials["collateral"] = deepcopy(terms["collateral_snapshot"])
    if isinstance(terms.get("use_of_funds_snapshot"), dict):
        financials["use_of_funds"] = deepcopy(terms["use_of_funds_snapshot"])
    return {**snapshot, "servicing_facility_id": str(facility_id), "servicing_terms_ref": reference,
        "financials": financials,
        "file_fingerprints": {
            "terms": saved_source_fingerprint({"facility_id": str(facility_id), "ref": reference, "terms": terms}),
            "deal_budget": saved_source_fingerprint(budget),
            "collateral": saved_source_fingerprint(financials.get("collateral")),
        }}


async def source_snapshot_for_listing(db, listing, profile):
    if not is_resale(listing):
        from . import prefill
        return await prefill.readiness_snapshot(db, profile)
    source = frozen_source(listing)
    if profile is None and getattr(listing, "profile_id", None) is not None:
        from app.models.application_profile import ApplicationProfile
        profile = await db.get(ApplicationProfile, listing.profile_id, populate_existing=True)
    facility = await db.get(CoverageClosing, UUID(source["servicing_facility_id"]), populate_existing=True)
    ref = source["servicing_terms_ref"]
    if (facility is None or facility.status != "closed" or profile is None
        or facility.profile_id != profile.id or getattr(listing, "profile_id", None) != profile.id
        or facility.term_kind != ref["kind"] or str(facility.term_sheet_id) != ref["id"]
        or facility.term_sheet_version != ref["version"]):
        raise _invalid()
    from .sync import saved_source_fingerprint
    if saved_source_fingerprint(facility.terms) != saved_source_fingerprint(source["funded_terms"]):
        raise _invalid()
    return source
