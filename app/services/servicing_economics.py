"""Funded source economics and adjustments that never initiate money movement."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import or_, select

from app.capital_partners import enums as capital_enums
from app.capital_partners.models import CpListing
from app.capital_partners.services import listings, refs
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.loan_economics import LoanFeePolicy, ServicingClientCredit
from app.models.payments import PrivateFundingPaymentPlan, ServicingInstallment
from app.services import application_profiles, deal_budget, servicing_portfolio
from app.services import loan_servicing_payments as servicing
from app.services.investor_payoff import cash_interest
from app.services.loan_dates import firm_today
from app.services.servicing_communications import resolve_collection_recipient


def _money(value):
    return float(value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


def _approved(facility):
    terms = facility.terms or {}
    budget = terms.get("deal_budget_snapshot")
    budget = deepcopy(budget) if isinstance(budget, dict) and budget else None
    forecast = terms.get("deal_budget_calculation")
    return budget, deepcopy(forecast) if isinstance(forecast, dict) and forecast else None


async def _policies(db, facility_id):
    return list(
        (
            await db.scalars(
                select(LoanFeePolicy)
                .where(LoanFeePolicy.facility_id == facility_id)
                .order_by(LoanFeePolicy.revision)
            )
        ).all()
    )


async def credit_entries(db, installment_ids):
    result = defaultdict(list)
    if not installment_ids:
        return result
    rows = (
        await db.scalars(
            select(ServicingClientCredit).where(
                ServicingClientCredit.installment_id.in_(installment_ids)
            )
        )
    ).all()
    for row in rows:
        result[row.installment_id].append(
            {
                "id": row.id,
                "installment_id": row.installment_id,
                "method": "client_credit",
                "amount_cents": row.amount_cents,
                "credited_cents": row.amount_cents,
                "status": "credited",
                "date": row.effective_on,
                "reference": row.reason,
            }
        )
    return result


def prospective_forecast(facility, budget, policies):
    """Price future intervals with original bases; never rebill elapsed intervals."""
    if not budget or not policies or not budget.get("costs_confirmed"):
        return None
    schedule = deal_budget._schedule(facility.terms)
    if schedule is None:
        return None
    try:
        contractual = servicing.build_contractual_schedule(facility)
    except HTTPException:
        return None
    if len(contractual) != len(schedule["rows"]):
        return None
    number = deal_budget.number
    loan = number(facility.terms.get("amount"))
    funding = number(budget.get("investor_funding_amount"))
    if funding is None and budget.get("funding_mode") == "multiple_investors":
        return None
    funding = loan if funding is None else funding
    if loan is None or funding is None or not 0 < funding <= loan:
        return None
    if (budget.get("currency") or "USD") != (facility.terms.get("currency") or "USD"):
        return None
    share = funding / loan
    ppy = number(schedule["periods_per_year"])
    previous_month, opening = Decimal(0), loan
    first = max(firm_today(), min(policy.effective_from for policy in policies))
    flows, row_totals = {}, {}
    total_platform = Decimal(0)
    platform_unknown = investor_unknown = False
    for payment, due in zip(schedule["rows"], contractual, strict=True):
        due_month = (
            number(payment.get("payoff_horizon_month"))
            if "payoff_horizon_month" in payment
            else number(payment["period"]) * 12 / ppy
        )
        active = [policy for policy in policies if policy.effective_from <= due.due_date]
        if due.due_date >= first:
            chosen = max(active, key=lambda policy: policy.revision) if active else None
            rows = (
                chosen.rows
                if chosen
                else [
                    row
                    for row in budget.get("rows", [])
                    if row.get("timing", "closing") != "closing"
                ]
            )
            month = max(1, int(due_month.to_integral_value(rounding="ROUND_CEILING")))
            flow = flows.setdefault(
                month,
                {
                    "month": month,
                    "gross_receipts": Decimal(0),
                    "interest": Decimal(0),
                    "fees": Decimal(0),
                    "reserve_release": Decimal(0),
                },
            )
            flow["gross_receipts"] += number(payment["cash_payment"]) * share
            flow["interest"] += cash_interest(payment) * share
            for row in rows:
                applies = deal_budget.cost_applies(row, budget)
                if not row.get("enabled", True) or applies is False:
                    continue
                investor = row.get("payer") == "investor"
                platform = row.get("recipient_role") == "platform"
                value = number(row.get("value"))
                base = {
                    "loan_amount": loan,
                    "investor_funding": funding,
                    "outstanding_principal": opening,
                    "interest": cash_interest(payment),
                }.get(row.get("basis", "loan_amount"))
                if row.get("basis") in {"outstanding_principal", "interest"} and investor:
                    base = base * share if base is not None else None
                if (
                    applies is None
                    or value is None
                    or (row.get("method") == "percent" and base is None)
                ):
                    investor_unknown |= investor
                    platform_unknown |= platform
                    row_totals[str(row["id"])] = None
                    continue
                factor = (due_month - previous_month) / (12 if row.get("timing") == "annual" else 1)
                amount = value
                if row.get("method") == "percent":
                    amount = value * base / 100
                    if row.get("basis") == "interest":
                        factor = Decimal(1)
                amount = (amount * factor).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                key = str(row["id"])
                if key not in row_totals or row_totals[key] is not None:
                    row_totals[key] = row_totals.get(key, Decimal(0)) + amount
                if investor:
                    flow["fees"] += amount
                if platform:
                    total_platform += amount
        previous_month, opening = due_month, number(payment["balance_after_cash"])
    gross = sum((row["gross_receipts"] for row in flows.values()), Decimal(0))
    interest = sum((row["interest"] for row in flows.values()), Decimal(0))
    fees = sum((row["fees"] for row in flows.values()), Decimal(0))
    return {
        "status": "needs_review" if investor_unknown or platform_unknown else "ready",
        "investor_gross_receipts": _money(gross),
        "investor_gross_interest": _money(interest),
        "investor_fees": None if investor_unknown else _money(fees),
        "investor_net_income": None if investor_unknown else _money(interest - fees),
        "platform_fee_revenue": None if platform_unknown else _money(total_platform),
        "investor_initial_outlay": None,
        "investor_net_roi_pct": None,
        "investor_gross_roi_pct": None,
        "cash_flows": [
            {
                **{
                    key: (_money(value) if isinstance(value, Decimal) else value)
                    for key, value in flow.items()
                },
                "net_cash_flow": None
                if investor_unknown
                else _money(flow["gross_receipts"] - flow["fees"]),
            }
            for flow in flows.values()
        ],
        "rows": [
            {"id": key, "total_amount": _money(value) if value is not None else None}
            for key, value in row_totals.items()
        ],
        "assumptions": [
            "Future contractual intervals only, beginning on the recorded effective date.",
            "Fee settings are projections. They do not amend borrower terms or authorize a transfer.",
            "Client credits are noncash adjustments and are excluded from cash collected.",
        ],
    }


def _listing_read(row):
    return {
        "id": str(row.id),
        "ref": row.ref,
        "status": str(row.status),
        "name": row.name,
        "href": f"/admin/marketplace/{row.id}",
    }


def _borrower_frequency(facility):
    return (facility.terms.get("production_schedule") or {}).get(
        "payment_frequency"
    ) or facility.terms.get("repayment_frequency")


async def _marketplace(db, facility, profile, user):
    can_manage = user.role == Role.SUPER_ADMIN
    current = await _sale_listing(db, facility, profile)
    if not can_manage:
        current = None
    return {
        "can_manage": can_manage,
        "listing": _listing_read(current) if current else None,
        "new_listing_href": None,
        "borrower_payment_frequency": _borrower_frequency(facility),
        "needs_investor_payment_frequency": _borrower_frequency(facility)
        not in set(capital_enums.PaymentFrequency),
    }


async def _sale_listing(db, facility, profile):
    lineage = CpListing.profile_id == profile.id
    if profile.loan_id is not None:
        lineage = or_(lineage, CpListing.loan_id == profile.loan_id)
    rows = (
        await db.scalars(
            select(CpListing)
            .where(
                lineage,
                CpListing.status.in_(
                    {
                        capital_enums.ListingStatus.DRAFT,
                        capital_enums.ListingStatus.OPEN,
                        capital_enums.ListingStatus.CLOSING,
                        capital_enums.ListingStatus.FULLY_SUBSCRIBED,
                    }
                ),
            )
            .order_by(CpListing.created_at.desc(), CpListing.id.desc())
        )
    ).all()
    return next(
        (
            row
            for row in rows
            if str((row.source_snapshot or {}).get("servicing_facility_id")) == str(facility.id)
        ),
        None,
    )


async def read_economics(db, loan_id, user):
    facility, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user)
    budget, forecast = _approved(facility)
    approved_rows = deepcopy(budget.get("rows") or []) if budget else []
    policies = await _policies(db, facility.id)
    latest = policies[-1] if policies else None
    installments = await servicing._installments(db, [facility.id])
    entries = await servicing._entries(db, [row.id for row in installments])
    cash = sum(
        entry["credited_cents"]
        for rows in entries.values()
        for entry in rows
        if entry["method"] != "client_credit"
    )
    credits_total = sum(
        entry["credited_cents"]
        for rows in entries.values()
        for entry in rows
        if entry["method"] == "client_credit"
    )
    remaining = sum(
        max(0, row.amount_cents - sum(entry["credited_cents"] for entry in entries[row.id]))
        for row in installments
    )
    credit_rows = (
        await db.scalars(
            select(ServicingClientCredit)
            .where(ServicingClientCredit.facility_id == facility.id)
            .order_by(ServicingClientCredit.created_at.desc(), ServicingClientCredit.id.desc())
            .limit(200)
        )
    ).all()
    warnings = []
    if budget is None or forecast is None:
        warnings.append(
            "The approved file does not contain a complete frozen cost calculation. Missing fees and returns are not assumed to be zero."
        )
    if not installments:
        warnings.append("No contractual installment schedule has been recorded for this loan.")
    if facility.refinanced_by_id:
        warnings.append(
            "This facility was refinanced. Its remaining contractual amounts are historical; new credits are disabled."
        )
    if credits_total:
        warnings.append(
            "The approved forecast retains the original contract. Noncash credits reduce cash still due, so realized investor returns may differ from that forecast."
        )
    warnings.append(
        "Scheduled returns are forecasts. Cash collected and noncash client credits are shown separately; investor and platform disbursements require their own payment evidence."
    )
    return {
        "loan_id": facility.id,
        "profile_id": profile.id,
        "currency": (budget or {}).get("currency") or facility.terms.get("currency") or "USD",
        "source": {
            "term_kind": facility.term_kind,
            "term_sheet_id": facility.term_sheet_id,
            "term_sheet_version": facility.term_sheet_version,
            "closed_on": facility.closing_date,
            "deal_budget_revision": facility.terms.get("deal_budget_revision"),
            "has_approved_budget": budget is not None,
        },
        "approved_fees": approved_rows,
        "forecast": forecast,
        "received": {
            "cash_received_cents": cash,
            "client_credit_cents": credits_total,
            "remaining_scheduled_cents": 0 if facility.refinanced_by_id else remaining,
            "scheduled_cents": sum(row.amount_cents for row in installments),
            "investor_paid_cents": None,
            "platform_paid_cents": None,
        },
        "policy": {
            "revision": latest.revision if latest else 0,
            "effective_from": latest.effective_from if latest else None,
            "rows": latest.rows
            if latest
            else [row for row in approved_rows if row.get("timing", "closing") != "closing"],
            "reason": latest.reason if latest else None,
            "source": "staff_override" if latest else "approved_terms",
        },
        "prospective_forecast": prospective_forecast(facility, budget, policies),
        "credits": [
            {
                "id": row.id,
                "installment_id": row.installment_id,
                "amount_cents": row.amount_cents,
                "reason": row.reason,
                "effective_on": row.effective_on,
                "created_at": row.created_at,
                "recorded_by_user_id": row.recorded_by_user_id,
            }
            for row in credit_rows
        ],
        "marketplace": await _marketplace(db, facility, profile, user),
        "warnings": warnings,
    }


async def save_fee_policy(db, loan_id, user, payload):
    facility, profile = await servicing_portfolio.load_servicing_file(
        db, loan_id, user, for_update=True
    )
    if facility.refinanced_by_id:
        raise HTTPException(409, "This loan was refinanced; review the replacement facility")
    budget, _ = _approved(facility)
    if budget is None:
        raise HTTPException(
            409, "A frozen approved cost schedule is required before projecting fee overrides"
        )
    existing = await _policies(db, facility.id)
    revision = existing[-1].revision if existing else 0
    if payload.expected_revision != revision:
        raise HTTPException(409, "Loan fee settings changed. Reload before saving")
    if payload.effective_from <= firm_today():
        raise HTTPException(422, "Fee changes must begin on a future date")
    if any(row.timing == "closing" for row in payload.rows):
        raise HTTPException(
            422, "Funded closing charges cannot be changed; edit recurring projection rows only"
        )
    if len({row.id for row in payload.rows}) != len(payload.rows):
        raise HTTPException(422, "Each recurring cost needs a distinct row identifier")
    rows = [row.model_dump(mode="json") for row in payload.rows]
    record = LoanFeePolicy(
        facility_id=facility.id,
        revision=revision + 1,
        effective_from=payload.effective_from,
        rows=rows,
        reason=payload.reason,
        recorded_by_user_id=user.id,
    )
    db.add(record)
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "servicing.fee_projection",
        "Saved prospective loan fee projections",
        target_type="serviced_loan",
        target_id=facility.id,
        metadata={
            "revision": revision + 1,
            "effective_from": payload.effective_from.isoformat(),
            "reason": payload.reason,
            "rows": rows,
        },
    )
    await db.flush()


async def record_credit(db, loan_id, user, payload):
    facility, profile = await servicing_portfolio.load_servicing_file(
        db, loan_id, user, for_update=True
    )
    replay = (
        await db.scalars(
            select(ServicingClientCredit).where(
                ServicingClientCredit.idempotency_key == payload.idempotency_key
            )
        )
    ).one_or_none()
    if replay is not None:
        if (replay.facility_id, replay.installment_id, replay.amount_cents, replay.reason) != (
            facility.id,
            payload.installment_id,
            payload.amount_cents,
            payload.reason,
        ):
            raise HTTPException(409, "Credit reference was reused for a different adjustment")
        return replay
    if facility.refinanced_by_id:
        raise HTTPException(
            409, "This loan was refinanced; credit the replacement facility if appropriate"
        )
    row = (
        await db.scalars(
            select(ServicingInstallment)
            .where(
                ServicingInstallment.id == payload.installment_id,
                ServicingInstallment.facility_id == facility.id,
            )
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Loan installment not found")
    linked = await servicing._ach_rows(db, [row.id], lock=True)
    entries = (await servicing._entries(db, [row.id]))[row.id]
    view = servicing._installment_view(row, entries, firm_today(), facility.refinanced_by_id)
    if not view["can_record_manual"]:
        raise HTTPException(409, view["manual_blocker"])
    if payload.amount_cents > view["remaining_cents"]:
        raise HTTPException(422, "Credit exceeds the unpaid installment amount")
    record = ServicingClientCredit(
        facility_id=facility.id,
        installment_id=row.id,
        idempotency_key=payload.idempotency_key,
        amount_cents=payload.amount_cents,
        effective_on=firm_today(),
        reason=payload.reason,
        recorded_by_user_id=user.id,
    )
    db.add(record)
    for item in linked:
        if item.status not in {"completed", "cancelled"}:
            item.status = "credited_elsewhere"
    await db.flush()
    if linked:
        plans = (
            await db.scalars(
                select(PrivateFundingPaymentPlan)
                .where(
                    PrivateFundingPaymentPlan.id.in_({item.plan_id for item in linked}),
                    PrivateFundingPaymentPlan.servicing_facility_id == facility.id,
                )
                .with_for_update()
            )
        ).all()
        for plan in plans:
            await servicing.refresh_servicing_plan(db, plan, facility=facility)
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "servicing.client_credit",
        "Recorded a noncash client credit",
        target_type="serviced_loan",
        target_id=facility.id,
        metadata={
            "installment_id": str(row.id),
            "amount_cents": payload.amount_cents,
            "reason": payload.reason,
            "credit_id": str(record.id),
        },
    )
    return record


async def marketplace_draft(db, loan_id, user, payload=None):
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(403, "Marketplace listing management requires super-admin access")
    facility, profile = await servicing_portfolio.load_servicing_file(
        db, loan_id, user, for_update=True
    )
    if facility.refinanced_by_id:
        raise HTTPException(409, "A refinanced facility cannot be offered for sale")
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    current = await _sale_listing(db, facility, profile)
    if current:
        return _listing_read(current)
    frequency = getattr(payload, "investor_payment_frequency", None) or _borrower_frequency(
        facility
    )
    if frequency not in set(capital_enums.PaymentFrequency):
        raise HTTPException(
            422,
            "Choose the investor distribution cadence. The borrower's payment cadence is preserved separately.",
        )
    budget, calculation = _approved(facility)
    recipient = await resolve_collection_recipient(db, profile)
    vertical = {"real_estate": "real_estate", "dealer": "auto"}.get(
        str(profile.vertical), "business"
    )
    terms = deepcopy(facility.terms)
    views, _entries = await servicing._views(db, [facility], firm_today())
    summary = servicing._summary(views[facility.id], firm_today(), facility)
    if not summary["remaining_scheduled_cents"]:
        raise HTTPException(
            409, "A loan with no open contractual installments cannot be offered for sale"
        )
    row = CpListing(
        ref=await refs.next_listing_ref(db, vertical),
        source_kind="profile",
        profile_id=profile.id,
        loan_id=profile.loan_id,
        vertical=vertical,
        name=f"{recipient['name'] or facility.creditor_name or 'Funded loan'} · funded loan"[:200],
        program_label=str(terms.get("program_name") or "Funded loan")[:80],
        summary="Draft offering from the funded loan's recorded terms. Review sale pricing, remaining balance and offering documents before publication.",
        loan_amount=deal_budget.number(terms.get("amount")),
        note_rate_pct=deal_budget.number(terms.get("rate_pct")),
        term_months=terms.get("term_months"),
        offered_amount=None,
        minimum_investment=None,
        payment_frequency=frequency,
        status=capital_enums.ListingStatus.DRAFT,
        created_by_id=user.id,
        source_snapshot=jsonable_encoder(
            {
                "servicing_facility_id": facility.id,
                "servicing_terms_ref": {
                    "kind": facility.term_kind,
                    "id": facility.term_sheet_id,
                    "version": facility.term_sheet_version,
                },
                "funded_terms": terms,
                "financials": {
                    "proposed_terms": terms,
                    "deal_budget": {"current": budget, "calculation": calculation},
                },
                "servicing_as_of": firm_today(),
                "remaining_principal_cents": summary["remaining_principal_cents"],
                "remaining_scheduled_cents": summary["remaining_scheduled_cents"],
                "borrower_payment_frequency": _borrower_frequency(facility),
                "investor_payment_frequency": frequency,
                "sale_review_required": True,
            }
        ),
    )
    db.add(row)
    await db.flush()
    await listings.log_event(
        db,
        row.id,
        "servicing.sale_draft",
        actor_user_id=user.id,
        detail={"facility_id": str(facility.id), "term_sheet_version": facility.term_sheet_version},
    )
    return _listing_read(row)
