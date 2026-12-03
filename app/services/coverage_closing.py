"""Post only the coverage plan that accompanied a documented term-sheet decision."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import or_, select

from app.models.application_offer_delivery import (
    DESK_PROVIDER,
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_terms import ApplicationTermSheet
from app.models.coverage_closing import CoverageClosing
from app.models.production_package import ProductionPackage, ProductionTermSheet
from app.services import application_profiles as profiles
from app.services import closing_stipulations, plan_terms_link
from app.services.financial_workspace import lock_financial_profile
from app.services.local_time import firm_today

CLIENT = "application_term_sheet"
PRODUCTION = "production_term_sheet"
SOURCES = {CLIENT: ApplicationTermSheet, PRODUCTION: ProductionTermSheet}
LEGACY = (
    "Save a new term-sheet version to document the coverage plan and its selected payoffs, "
    "then send it or record its decision yourself."
)


async def freeze_plan(db, profile):
    plan = getattr(profile, "financial_plan", None) or {}
    retire = sorted(plan.get("retire") or [])
    payoffs, blockers = [], []
    if retire:
        from app.services.closing_debts import snapshot_payoffs

        try:
            if any(not key.startswith("row:") or str(UUID(key[4:])) != key[4:] for key in retire):
                raise ValueError
            payoffs = await snapshot_payoffs(db, profile, retire)
        except ValueError:
            blockers.append(
                "Match each selected payoff to an identified business debt, then save a new version."
            )
        except HTTPException as exc:
            if exc.status_code not in {409, 422}:
                raise
            blockers.append(str(exc.detail))
    assumptions = {
        key: plan[key]
        for key in ("exclude", "add_backs", "overrides", "note", "updated_at", "updated_by")
        if key in plan
    }
    return {
        "retire": retire,
        "payoffs": payoffs,
        "blockers": blockers,
        "assumptions": jsonable_encoder(assumptions),
    }


def plan_digest(snapshot):
    return hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def public_payoffs(snapshot):
    if not isinstance(snapshot, dict) or snapshot.get("blockers"):
        return None
    return [{"lender": row["lender"], "balance": str(row["amount"])} for row in snapshot["payoffs"]]


def terms_snapshot(kind, sheet):
    if kind == CLIENT:
        terms = plan_terms_link.recorded_from_client_terms(sheet)
        terms.update(
            funder_name=sheet.funder_name,
            repayment_frequency=sheet.repayment_frequency,
            custom_payment_frequency=sheet.custom_repayment_label,
            periodic_payment=float(sheet.periodic_payment),
            payment_count=sheet.payment_count,
            dscr_before=getattr(sheet, "dscr_before", None),
            dscr_after=getattr(sheet, "dscr_after", None),
        )
    else:
        from app.services.production_term_sheets import sheet_structure

        details = sheet_structure(sheet)
        terms = plan_terms_link.recorded_from_production_sheet(sheet)
        terms.update(
            funder_name=sheet.funding_party_name,
            program_name=sheet.facility_type,
            amount=details["payment_basis_amount"],
            rate_pct=details["effective_rate_pct"],
            approved_amount=float(sheet.approved_amount),
            repayment_frequency=details["payment_frequency"],
            periodic_payment=details["periodic_payment"],
            payment_count=details["payment_count"],
            payments_per_year=details["payments_per_year"],
            interest_only_months=details["interest_only_months"],
            payment_monthly=details["monthly_equivalent_payment"],
            production_structure=details["repayment_structure"],
            production_schedule=details,
            dscr_before=details.get("dscr_before"),
            dscr_after=details.get("dscr_after"),
        )
    terms["coverage_assumptions"] = (sheet.coverage_plan_snapshot or {}).get("assumptions", {})
    return jsonable_encoder(terms)


async def get_sheet(db, profile, kind, sheet_id):
    sheet = await db.get(SOURCES[kind], sheet_id, populate_existing=True)
    if sheet is None or sheet.profile_id != profile.id:
        raise HTTPException(404, "Term sheet not found on this file.")
    return sheet


def current(kind, sheet):
    return bool(sheet.is_current) if kind == CLIENT else sheet.status == "current"


async def get_facility(db, profile, kind, sheet_id, *, lock=False):
    stmt = (
        select(CoverageClosing)
        .where(
            CoverageClosing.profile_id == profile.id,
            CoverageClosing.term_kind == kind,
            CoverageClosing.term_sheet_id == sheet_id,
        )
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()


async def record_decision(db, profile, item, response, responded_at):
    """Called under the shared profile lock before updating the immutable delivery receipt."""
    sheet = await get_sheet(db, profile, item.kind, item.source_id)
    if not current(item.kind, sheet) or sheet.version != item.source_version:
        raise HTTPException(
            409, "These terms were replaced or withdrawn. Respond to the current version."
        )
    snapshot = sheet.coverage_plan_snapshot
    if snapshot is None:
        raise HTTPException(409, LEGACY)
    if (item.canonical_summary or {}).get("coverage_plan_sha256") != plan_digest(snapshot):
        raise HTTPException(
            409, "Send the term sheet with its coverage plan before recording this decision."
        )
    if response == "accepted" and snapshot["blockers"]:
        raise HTTPException(409, snapshot["blockers"][0])
    facility = await get_facility(db, profile, item.kind, sheet.id, lock=True)
    if facility:
        accepted = facility.status in {"accepted", "scheduled", "closed"}
        if (response == "accepted") != accepted:
            raise HTTPException(
                409, "A different decision is already recorded for this term-sheet version."
            )
        return
    terms = terms_snapshot(item.kind, sheet)
    db.add(
        CoverageClosing(
            profile_id=profile.id,
            term_kind=item.kind,
            term_sheet_id=sheet.id,
            term_sheet_version=sheet.version,
            offer_item_id=item.id,
            decision_at=responded_at,
            revision=1,
            status=response,
            payoffs=snapshot["payoffs"],
            terms=terms,
            creditor_name=terms.get("funder_name"),
        )
    )


def read_state(profile, kind, sheet, facility):
    snapshot = sheet.coverage_plan_snapshot
    state = facility.status if facility else "awaiting_decision"
    blockers = list(snapshot.get("blockers") or []) if snapshot else [LEGACY]
    if state != "closed":
        if not current(kind, sheet):
            state = "superseded"
            blockers.append("Use the current term-sheet version.")
        elif state in {"accepted", "scheduled"}:
            plan = profile.financial_plan or {}
            ref = plan.get("terms_ref") or {}
            if str(ref.get("id")) != str(sheet.id) or ref.get("version") != sheet.version:
                blockers.append(
                    "The business coverage plan now references different terms. Review and reissue it."
                )
            if snapshot and sorted(plan.get("retire") or []) != snapshot["retire"]:
                blockers.append(
                    "The selected payoff loans changed after these terms were saved. Review and reissue the terms."
                )
            accepted = (
                profile.accepted_terms_ref if isinstance(profile.accepted_terms_ref, dict) else {}
            )
            if str(accepted.get("id")) != str(sheet.id) or accepted.get("version") != sheet.version:
                blockers.append(
                    "The accepted terms on this file have changed. Review the current offer response."
                )
            if profile.underwriting_status in {"denied", "closed_lost"}:
                blockers.append(
                    "Reopen the underwriting file before scheduling or recording a closing."
                )
    funding_blockers = []
    if state in {"accepted", "scheduled"}:
        conditions = closing_stipulations.conditions_text_lines(sheet.conditions)
        stips = closing_stipulations.read_block(profile, conditions)
        if not stips["ready_to_close"]:
            funding_blockers.append(
                "Review the closing stipulations and mark each condition received or waived before recording funding."
            )
    return dict(
        status=state,
        kind=kind,
        profile_id=profile.id,
        term_sheet_id=sheet.id,
        term_sheet_version=sheet.version,
        revision=facility.revision if facility else 0,
        loan_principal=format(Decimal(str(facility.terms["amount"])), ".2f") if facility else None,
        as_of=firm_today(),
        accepted_on=firm_today(facility.decision_at)
        if facility and facility.status != "declined"
        else None,
        payoffs=facility.payoffs if facility else (snapshot or {}).get("payoffs", []),
        closing_date=facility.closing_date if facility else None,
        first_payment_date=facility.first_payment_date if facility else None,
        contracted_first_payment_date=(sheet.extra or {}).get("first_payment_date")
        if kind == PRODUCTION
        else None,
        creditor_name=facility.creditor_name
        if facility
        else getattr(sheet, "funder_name" if kind == CLIENT else "funding_party_name"),
        closed_at=facility.closed_at if facility else None,
        servicing_loan_id=facility.id if state == "closed" else None,
        debt_id=facility.debt_id if state == "closed" else None,
        blockers=blockers,
        funding_blockers=funding_blockers,
    )


async def context(db, profile, kind, sheet_id, *, lock=False):
    if lock:
        await lock_financial_profile(db, profile)
        await db.refresh(profile)
    sheet = await get_sheet(db, profile, kind, sheet_id)
    facility = await get_facility(db, profile, kind, sheet_id, lock=lock)
    state = read_state(profile, kind, sheet, facility)
    if not sheet.coverage_plan_snapshot and not facility and state["status"] == "awaiting_decision":
        # Display retained decisions, without attaching today's debt schedule
        # to any offer dispatched before payoff selections were frozen.
        decisions = (
            await db.scalars(
                select(ApplicationOfferDeliveryItem.decision_status)
                .join(
                    ApplicationOfferDelivery,
                    ApplicationOfferDelivery.id == ApplicationOfferDeliveryItem.delivery_id,
                )
                .where(
                    ApplicationOfferDelivery.profile_id == profile.id,
                    # What the client was shown, or what the desk decided itself.
                    or_(
                        ApplicationOfferDelivery.published_at.is_not(None),
                        ApplicationOfferDelivery.provider == DESK_PROVIDER,
                    ),
                    ApplicationOfferDeliveryItem.kind == kind,
                    ApplicationOfferDeliveryItem.source_id == sheet_id,
                    ApplicationOfferDeliveryItem.source_version == sheet.version,
                    ApplicationOfferDeliveryItem.decision_status.in_(["accepted", "declined"]),
                )
                .distinct()
            )
        ).all()
        if len(decisions) == 1:
            state["status"] = decisions[0]
        elif len(decisions) > 1:
            state["blockers"].append(
                "The previous deliveries contain conflicting client responses."
            )
        else:
            record = profile.accepted_terms_ref
            if (
                isinstance(record, dict)
                and record.get("id") == str(sheet.id)
                and record.get("version") == sheet.version
            ):
                state["status"] = "accepted"
    return facility, sheet, state


async def has_governed_terms(db, profile_id):
    for kind, source in SOURCES.items():
        is_current = source.is_current if kind == CLIENT else source.status == "current"
        if await db.scalar(
            select(source.id)
            .where(
                source.profile_id == profile_id,
                is_current,
                source.coverage_plan_snapshot.is_not(None),
            )
            .limit(1)
        ):
            return True
    return False


async def guard_linked_funding_stage(db, loan, new_stage):
    from app.enums import LoanStage
    from app.models.application_profile import ApplicationProfile

    if new_stage is None or new_stage == loan.stage:
        return
    linked = (
        await db.scalars(
            select(ApplicationProfile)
            .where(ApplicationProfile.loan_id == loan.id)
            .order_by(ApplicationProfile.id)
        )
    ).all()
    for profile in linked:
        if new_stage == LoanStage.FUNDED:
            await guard_legacy_edit(db, profile, {"underwriting_status": "closed_won"})
        else:
            # Check a concurrent closing under the same lock even when the caller
            # loaded its Loan row before the funding transaction committed.
            await lock_financial_profile(db, profile)
            await db.refresh(profile, attribute_names=["underwriting_status", "financial_plan"])
            await _guard_posted_stage(db, profile)


async def _guard_posted_stage(db, profile):
    if profile.underwriting_status != "closed_won":
        return
    posted = select(CoverageClosing.id).where(
        CoverageClosing.profile_id == profile.id, CoverageClosing.status == "closed"
    )
    if not await db.scalar(posted.limit(1)):
        return
    # Funding clears the adopted terms from Financials. A subsequent, separately
    # recorded loan adopts its own sheet and may begin a new underwriting cycle.
    ref = (profile.financial_plan or {}).get("terms_ref")
    ref = ref if isinstance(ref, dict) else {}
    kind = CLIENT if ref.get("kind") == "client_terms" else ref.get("kind")
    source = SOURCES.get(kind) if isinstance(kind, str) else None
    try:
        term_id = UUID(str(ref.get("id")))
    except ValueError:
        term_id = None
    if source is not None and term_id and type(ref.get("version")) is int:
        active = source.is_current if kind == CLIENT else source.status == "current"
        if await db.scalar(
            select(source.id).where(
                source.id == term_id,
                source.profile_id == profile.id,
                source.version == ref["version"],
                active,
                ~posted.where(CoverageClosing.term_sheet_id == term_id).exists(),
            )
        ):
            return
    raise HTTPException(
        409,
        "Funding has already been posted. Open the serviced loan, or save new terms for a separate financing.",
    )


async def guard_legacy_edit(db, profile, changes):
    funding = (
        changes.get("underwriting_status") == "closed_won" or changes.get("close_outcome") == "won"
    )
    amounts = {"accepted_terms_ref", "accepted_amount", "funded_amount"}.intersection(changes)
    dates = "estimated_close_date" in changes
    lifecycle = (
        "underwriting_status" in changes
        and changes["underwriting_status"] != profile.underwriting_status
    ) or (
        "close_outcome" in changes
        and changes["close_outcome"] != profile.underwriting_close_outcome
    )
    if not (funding or amounts or dates or lifecycle):
        return
    await lock_financial_profile(db, profile)
    # Generic form saves can echo the displayed values while editing fees or
    # notes. Compare them to the locked record before rejecting an overwrite.
    await db.refresh(
        profile,
        attribute_names=[
            "accepted_terms_ref",
            "underwriting_accepted_amount",
            "underwriting_funded_amount",
            "estimated_close_date",
            "underwriting_status",
            "underwriting_close_outcome",
            "financial_plan",
        ],
    )
    mapped = {
        "accepted_amount": "underwriting_accepted_amount",
        "funded_amount": "underwriting_funded_amount",
        "accepted_terms_ref": "accepted_terms_ref",
    }

    def amount_changed(name):
        old, new = getattr(profile, mapped[name]), changes[name]
        if name != "accepted_terms_ref" and old is not None and new is not None:
            return Decimal(str(old)) != Decimal(str(new))
        return old != new

    amounts = {name for name in amounts if amount_changed(name)}
    dates = dates and profile.estimated_close_date != changes["estimated_close_date"]
    if (
        "underwriting_status" in changes
        and changes["underwriting_status"] != profile.underwriting_status
    ) or (
        "close_outcome" in changes
        and changes["close_outcome"] != profile.underwriting_close_outcome
    ):
        await _guard_posted_stage(db, profile)
    if not (funding or amounts or dates):
        return
    # Preserve historical files without a governed version, and ordinary
    # forecasting before a closing date is actually agreed.
    if (funding or amounts) and await has_governed_terms(db, profile.id):
        raise HTTPException(409, "Use the term-sheet response and closing controls for this file.")
    protected = await db.scalar(
        select(CoverageClosing.id)
        .where(
            CoverageClosing.profile_id == profile.id,
            CoverageClosing.status.in_(["scheduled", "closed"]),
        )
        .limit(1)
    )
    if protected:
        raise HTTPException(
            409, "Manage the accepted loan and its closing date through its term sheet."
        )


def require_state(state, revision, allowed):
    if state["blockers"]:
        raise HTTPException(409, state["blockers"][0])
    if state["revision"] != revision:
        raise HTTPException(409, "The closing changed in another session. Reload the file.")
    if state["status"] not in allowed:
        raise HTTPException(
            409, "Record a client acceptance and schedule its closing before posting funding."
        )


async def schedule(db, profile, user, payload):
    facility, sheet, state = await context(
        db, profile, payload.kind, payload.term_sheet_id, lock=True
    )
    same = (state["closing_date"], state["first_payment_date"]) == (
        payload.closing_date,
        payload.first_payment_date,
    )
    if same and state["status"] == "scheduled" and not state["blockers"]:
        return state
    require_state(state, payload.expected_revision, {"accepted", "scheduled"})
    if payload.first_payment_date <= payload.closing_date:
        raise HTTPException(422, "The first payment must fall after closing.")
    if payload.closing_date < firm_today(facility.decision_at):
        raise HTTPException(422, "The closing date cannot precede the accepted term sheet.")
    fixed = (facility.terms.get("production_schedule") or {}).get("first_payment_date")
    if fixed and payload.first_payment_date.isoformat() != fixed:
        raise HTTPException(409, f"The accepted terms specify a first payment on {fixed}.")
    facility.status = "scheduled"
    profile.closing_stipulations = closing_stipulations.seed_items(
        profile.closing_stipulations or [],
        closing_stipulations.conditions_text_lines(sheet.conditions),
        by=str(user.id),
    )
    facility.closing_date = payload.closing_date
    facility.first_payment_date = payload.first_payment_date
    facility.revision += 1
    profile.estimated_close_date = payload.closing_date
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "coverage_closing.scheduled",
        "Scheduled closing on accepted terms",
        target_type="coverage_closing",
        target_id=facility.id,
        metadata={
            "closing_date": payload.closing_date.isoformat(),
            "first_payment_date": payload.first_payment_date.isoformat(),
        },
    )
    return read_state(profile, payload.kind, sheet, facility)


async def close(db, profile, user, payload):
    from app.capital_partners.services.funding_lifecycle import sync_funding
    from app.routers.application_profiles import apply_underwriting_changes
    from app.services.closing_debts import post_closing_debts
    from app.services.loan_servicing_payments import initialize_servicing_schedule

    facility, sheet, state = await context(
        db, profile, payload.kind, payload.term_sheet_id, lock=True
    )
    creditor = payload.creditor_name or state["creditor_name"]
    if (
        state["status"] == "closed"
        and facility.closing_reference == payload.reference
        and creditor == facility.creditor_name
    ):
        await sync_funding(db, profile.id, facility=facility, actor_user_id=user.id)
        return state
    require_state(state, payload.expected_revision, {"scheduled"})
    if state["funding_blockers"]:
        raise HTTPException(409, state["funding_blockers"][0])
    if facility.closing_date > firm_today():
        raise HTTPException(409, "Funding can be recorded once the scheduled closing date arrives.")
    if not creditor:
        raise HTTPException(422, "Enter the creditor named on the executed loan.")
    if facility.creditor_name and creditor != facility.creditor_name:
        raise HTTPException(409, "The creditor must match the accepted term sheet.")
    if payload.kind == PRODUCTION:
        final = (
            await db.execute(
                select(ProductionPackage.status).where(
                    ProductionPackage.term_sheet_id == sheet.id,
                    ProductionPackage.stage == 2,
                    ProductionPackage.status != "void",
                )
            )
        ).scalar_one_or_none()
        if final and final != "executed":
            raise HTTPException(
                409, "Execute the final production agreement before recording funding."
            )
    principal = Decimal(str(facility.terms["amount"]))
    payoff_total = sum((Decimal(row["amount"]) for row in facility.payoffs), Decimal("0"))
    if principal <= 0 or payoff_total > principal:
        raise HTTPException(
            409,
            "The funded amount must cover the selected payoffs. Review and reissue the loan terms.",
        )
    facility.creditor_name = creditor
    facility.closing_reference = payload.reference
    facility.closed_by_user_id = user.id
    facility.closed_at = datetime.now(UTC)
    facility.status = "closed"
    facility.revision += 1
    from app.services.servicing_funding import record_funding_at_close

    await record_funding_at_close(db, profile, facility, user)
    await sync_funding(db, profile.id, facility=facility, actor_user_id=user.id)
    await initialize_servicing_schedule(db, facility)
    facility.debt_id = await post_closing_debts(db, profile=profile, facility=facility, user=user)
    await apply_underwriting_changes(
        db,
        profile,
        user,
        {
            "underwriting_status": "closed_won",
            "funded_amount": float(principal),
            "approved_amount": facility.terms.get("approved_amount") or float(principal),
            "estimated_close_date": facility.closing_date,
        },
    )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "coverage_closing.closed",
        "Recorded funding and posted the business debt schedule",
        target_type="coverage_closing",
        target_id=facility.id,
        metadata={
            "term_sheet_id": str(sheet.id),
            "debt_id": str(facility.debt_id),
            "payoffs": [row["debt_id"] for row in facility.payoffs],
            "reference": facility.closing_reference,
            "closing_date": facility.closing_date.isoformat(),
        },
    )
    await db.flush()
    return read_state(profile, payload.kind, sheet, facility)
