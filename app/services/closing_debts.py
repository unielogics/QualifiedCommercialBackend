"""Post a confirmed closing to the same versioned debt schedule used by underwriting."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.models.coverage_closing import CoverageClosing
from app.services import debt_balance_dates, plan_terms_link
from app.services import financial_workspace as workspace
from app.services.financial_debt_actions import superseded_payoff_debt_ids
from app.services.financial_version_selection import accepted_debt_schedule_snapshot


def money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal(".01")):
            raise InvalidOperation
    except (ValueError, InvalidOperation):
        raise HTTPException(409, "Review the debt schedule amount before closing.") from None
    return format(amount, ".2f")


async def _canonical(db, profile):
    version = await accepted_debt_schedule_snapshot(db, profile.id)
    if version is not None:
        return version.body, version.family_id
    body, _ = await workspace._legacy_body(db, profile, "debt_schedule")
    # Before the first publication, inferred obligations are working proposals.
    # Leave them in the working draft for review when filing the closing version.
    candidates = {row["id"] for row in body.get("debts", [])
                  if row.get("origin") == "ai_draft" and row.get("status", "active") == "active"}
    if candidates:
        body = {**body, "debts": [row for row in body["debts"]
                                 if row["id"] not in candidates and row.get("duplicate_of_id") not in candidates]}
    return body, None


def _snapshot(body, retire, superseded, *, accepted):
    by_id = {str(row.get("id")): row for row in body.get("debts", [])}
    result = []
    seen = set()
    for selection in retire:
        key = str(selection).removeprefix("row:")
        row = by_id.get(key) if str(selection) == f"row:{key}" else None
        if key in seen or not row or row.get("status", "active") != "active" or row.get("duplicate_of_id"):
            raise HTTPException(409, "A selected payoff is missing, duplicated or retired. Review the coverage plan.")
        if key in superseded or (not accepted and row.get("origin") == "ai_draft"):
            raise HTTPException(409, "Review and save the selected debt and its current payoff before proceeding.")
        lender = str(row.get("lender") or "").strip()
        if not lender or lender.casefold() == "unnamed lender":
            raise HTTPException(409, "Confirm the lender on each selected debt.")
        links = row.get("evidence_links") or row.get("documents") or []
        letter = next((item for item in links if item.get("role") == "payoff" and item.get("is_current")), {})
        amount = row.get("payoff_amount")
        if (row.get("evidence") or {}).get("servicing_loan_id") and amount is None:
            raise HTTPException(409, "Record a current payoff amount for the serviced loan before refinancing it.")
        basis = "payoff_amount" if amount is not None else "schedule_balance"
        amount = money(amount if amount is not None else row.get("balance"))
        if amount == "0.00":
            raise HTTPException(409, "Enter a positive payoff or remove the settled debt from this plan.")
        snapshot = {"debt_id": key, "lender": lender, "amount": amount, "basis": basis,
                       "balance": money(row["balance"]) if row.get("balance") is not None else None,
                       "payoff_file_id": letter.get("file_id"), "payoff_date": letter.get("payoff_date") or row.get("payoff_date")}
        through = (row.get("evidence") or {}).get("closing_payoff_review", {}).get("good_through")
        if through:
            snapshot["payoff_good_through"] = through
        result.append(snapshot)
        seen.add(key)
    return result


async def snapshot_payoffs(db, profile, retire):
    if not retire:
        return []
    body, family_id = await _canonical(db, profile)
    return _snapshot(body, retire, await superseded_payoff_debt_ids(db, profile.id), accepted=family_id is not None)


def _replacement(facility):
    from app.services.loan_servicing_payments import build_contractual_schedule

    terms = facility.terms
    if not facility.creditor_name or not facility.creditor_name.strip():
        raise HTTPException(422, "Enter the creditor named on the executed loan.")
    principal = money(terms.get("amount"))
    if principal == "0.00":
        raise HTTPException(422, "The executed note must have a positive principal amount.")
    schedule = build_contractual_schedule(facility)
    return {"id": str(uuid5(facility.id, "business-debt")), "status": "active", "origin": "admin",
            "lender": facility.creditor_name.strip(), "original_amount": principal, "balance": principal,
            "debt_type": terms.get("debt_type") or "term_loan", "monthly_payment": money(terms.get("payment_monthly")),
            "rate": terms.get("rate_pct"), "term_months": terms.get("term_months"), "count_in_dscr": True,
            "originated_on": facility.closing_date.isoformat(), "maturity_on": schedule[-1].due_date.isoformat(),
            "evidence": {"servicing_loan_id": str(facility.id), "term_sheet_id": str(facility.term_sheet_id),
                         "term_sheet_version": facility.term_sheet_version}}


def _post_body(body, facility, replacement):
    result = deepcopy(body)
    rows = result.setdefault("debts", [])
    by_id = {str(row["id"]): row for row in rows}
    if replacement["id"] in by_id:
        raise HTTPException(409, "This closing already has a debt schedule entry.")
    for item in facility.payoffs:
        row = by_id[item["debt_id"]]
        row.update(status="paid_off", balance="0.00", paid_off_at_closing=str(facility.id))
        # Keep the payoff letter as evidence. It no longer supplies a live quote.
        for link in row.get("evidence_links") or row.get("documents") or []:
            if link.get("role") == "payoff":
                link["is_current"] = False
    rows.append(deepcopy(replacement))
    result["no_debt"] = False
    return result


def _remaining_plan(plan, facility):
    plan = dict(plan or {})
    ref = plan.get("terms_ref") or {}
    if str(ref.get("id")) == str(facility.term_sheet_id) and ref.get("version") == facility.term_sheet_version:
        plan = plan_terms_link.release(plan, str(facility.term_sheet_id))
        plan["new_loan_structure"] = None
        plan["new_loan_interest_only_months"] = 0
    settled = {f"row:{item['debt_id']}" for item in facility.payoffs}
    plan["retire"] = [key for key in plan.get("retire", []) if key not in settled]
    return plan


async def post_closing_debts(db, *, profile, facility, user):
    """Caller holds the financial profile and closing locks and owns the commit."""
    from app.services.application_profiles import ensure_evidence_bucket

    await ensure_evidence_bucket(db, profile, user)
    body, family_id = await _canonical(db, profile)
    selected = {item["debt_id"] for item in facility.payoffs}
    keys = [f"row:{item['debt_id']}" for item in facility.payoffs]
    current = _snapshot(body, keys, await superseded_payoff_debt_ids(db, profile.id) if keys else set(),
                        accepted=family_id is not None)
    if current != facility.payoffs:
        raise HTTPException(409, "A selected payoff changed after this term sheet was saved. Review and issue updated terms.")
    family, draft = await workspace.resolve_family(db, profile, kind="debt_schedule", family_id=family_id, actor=user)
    replacement = _replacement(facility)
    # Preserve edits to unrelated obligations. Closing must never implicitly
    # approve someone else's edits or overwrite a conflicting payoff revision.
    canonical_rows = {row["id"]: row for row in body.get("debts", [])}
    draft_rows = {row["id"]: row for row in draft.body.get("debts", [])}
    validated_before = workspace.validate_body("debt_schedule", body)
    normalized = {row["id"]: row for row in validated_before["debts"]}
    for key in selected:
        if draft_rows.get(key) != normalized.get(key) and draft_rows.get(key) != canonical_rows[key]:
            raise HTTPException(409, "The working schedule has edits to a selected payoff. Reconcile those edits before closing.")
    posted = _post_body(body, facility, replacement)
    pending = _post_body(draft.body, facility, replacement) if draft.body != validated_before else None
    posting_ids = frozenset(UUID(key) for key in selected)
    if posting_ids:
        from app.services.loan_servicing_payments import settle_refinanced_facility

        previous_loans = (await db.scalars(select(CoverageClosing).where(
            CoverageClosing.profile_id == profile.id, CoverageClosing.debt_id.in_(posting_ids),
            CoverageClosing.status == "closed",
        ).order_by(CoverageClosing.id).with_for_update())).all()
        for prior in previous_loans:
            if next(item for item in current if item["debt_id"] == str(prior.debt_id))["basis"] != "payoff_amount":
                raise HTTPException(409, "Confirm a current payoff amount for the prior serviced loan.")
            await settle_refinanced_facility(db, prior, closing_id=facility.id)
    # Normalize against the accepted schedule; a pending edit to a different
    # row must not change who supplied that row in the version being filed.
    draft.body = validated_before
    await workspace.stage_draft(db, profile, family, draft, posted, actor=user, payoff_ids=posting_ids)
    profile.financial_plan = _remaining_plan(profile.financial_plan, facility)
    await workspace.publish_version(db, profile, kind="debt_schedule", family_id=family.id,
                                    expected_revision=draft.revision, base_version_id=draft.base_version_id,
                                    idempotency_key=f"closing-{facility.id}", actor=user, submit=True, payoff_ids=posting_ids)
    for key in [*selected, replacement["id"]]:
        row = await db.get(DealerDebt, UUID(key))
        debt_balance_dates.mark(row, facility.closing_date, source=debt_balance_dates.SOURCE_DESK,
                                servicing_loan_id=str(facility.id), by=str(user.id))
    if pending is not None and pending != posted:
        await workspace.stage_draft(db, profile, family, draft, pending, actor=user)
    await db.flush()
    return UUID(replacement["id"])
