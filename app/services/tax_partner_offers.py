"""Public campaign configuration and exact, source-bound origination shares."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import select

from app.models.bucket import BucketFile
from app.models.partner_workspace import PartnerPayable
from app.models.payments import FeeObligation
from app.models.tax_partner_network import (
    TaxPartnerAccrualState,
    TaxPartnerActionReceipt,
    TaxPartnerClosingEvidence,
    TaxPartnerOfferVersion,
    TaxPartnerReferralProfile,
)
from app.services import partner_workspace as workspace
from app.services.us_banking_calendar import add_banking_days

CAMPAIGN = "tax-season-2027"
BUSINESS_PROGRAMS = (
    "small_business_fast_working_capital", "mca_refinance", "revenue_based_financing",
    "small_business_ez_term", "small_business_secured_mca_refinancing", "small_business_jumbo_term", "equipment_financing",
)


async def public_offer(db):
    from app.services.public_funding_programs import public_catalog
    latest = await db.scalar(select(TaxPartnerOfferVersion).where(TaxPartnerOfferVersion.effective_from <= workspace.today())
        .order_by(TaxPartnerOfferVersion.version.desc()).limit(1))
    rows = {row.program_key: row for row in await public_catalog(db)}
    numerator, denominator = (latest.share_numerator, latest.share_denominator) if latest else (1, 3)
    programs = []
    for key in BUSINESS_PROGRAMS:
        item = rows.get(key)
        if item is None:
            continue
        terms = item.commercial_terms
        model = public_earnings_model(terms, numerator, denominator)
        sample = sample_financing_amount(terms)
        programs.append({"program_key": key, "name": item.name,
            "sample_financing_amount": float(sample),
            "sample_partner_earnings_cents": illustrative_partner_cents(sample, model), "earnings_model": model,
            **{name: getattr(terms, source, None) for name, source in (
                ("min_amount", "minimum_amount"), ("max_amount", "maximum_amount"), ("min_term_months", "minimum_term_months"),
                ("max_term_months", "maximum_term_months"), ("published_version", "version"))}})
    return {"schema_version": 2, "campaign_key": CAMPAIGN, "version": f"2027.{latest.version if latest else 1}",
        "payout": {"business_days": 3, "anchor": "verified_closing", "requires_verified_funding": True},
        "defaults": {"funded_share_percent": 30, "financing_amount": 120000, "program_key": BUSINESS_PROGRAMS[0]},
        "programs": programs}


def _public_number(value):
    try:
        result = Decimal(str(value)) if value is not None and not isinstance(value, bool) else None
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result is not None and result.is_finite() and result >= 0 else None


def sample_financing_amount(terms):
    amount = Decimal(120000)
    minimum = _public_number(getattr(terms, "minimum_amount", None))
    maximum = _public_number(getattr(terms, "maximum_amount", None))
    if minimum is not None:
        amount = max(amount, minimum)
    if maximum is not None:
        amount = min(amount, maximum)
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def public_earnings_model(terms, numerator, denominator):
    """Reduce private policy to partner dollars only; do not serialize its inputs.

    This proportional illustration rounds the final partner amount once. Actual
    signed client-charge and payable calculations remain separate and unchanged.
    """
    rate = _public_number(getattr(terms, "qc_fee_default_percent", None))
    raw_cap = getattr(terms, "qc_fee_cap_percent", None)
    cap = _public_number(raw_cap)
    if rate is None or rate > 100 or type(numerator) is not int or type(denominator) is not int or not 0 <= numerator <= denominator or denominator < 1:
        return None
    if raw_cap is not None and (cap is None or cap > 100):
        return None
    if cap is not None:
        rate = min(rate, cap)
    effective = Fraction(rate) * Fraction(numerator, denominator) / 100
    return {"kind": "proportional", "partner_cents_numerator": str(effective.numerator),
        "financing_cents_denominator": str(effective.denominator), "rounding": "half_up"}


def illustrative_partner_cents(amount, model):
    if model is None:
        return None
    cents = int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    numerator, denominator = int(model["partner_cents_numerator"]), int(model["financing_cents_denominator"])
    return (2 * cents * numerator + denominator) // (2 * denominator)


def ratio_cents(amount, numerator, denominator):
    """Rational share; round only the final currency amount, never the ratio."""
    if amount is None:
        return None
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value < 0 or value > Decimal("100000000000000") or type(numerator) is not int or type(denominator) is not int or denominator < 1 or numerator < 0 or numerator > denominator:
        return None
    return int((value * 100 * numerator / denominator).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def source_fingerprint(funding, obligation, proof):
    return workspace.fingerprint({"funding_id": funding.id, "funding_version": funding.version,
        "funded_amount": str(funding.actual_funded_amount), "funded_on": funding.actual_funding_date,
        "funding_party": funding.funding_party_name, "package": funding.production_package_id,
        "obligation_id": obligation.id, "version": obligation.version, "currency": obligation.currency,
        "origination_fee_cents": obligation.origination_fee_cents, "economics": obligation.economics_snapshot,
        "signed_agreement_hash": obligation.agreement_sha256, "proof_id": proof.id, "proof_hash": proof.content_hash})


def frozen_facility_source(context, funding, facility):
    """Only the exact closed facility's retained client charges, never live fees."""
    if not funding or not facility or facility.status != "closed" or not facility.closed_at or not facility.closing_date or facility.refinanced_by_id or facility.funding_confirmation_id != funding.id:
        return None
    sheet = context.sheets.get((facility.term_kind, facility.term_sheet_id, facility.term_sheet_version))
    budget = getattr(sheet, "deal_budget_snapshot", None)
    if not sheet or not isinstance(budget, dict) or not budget.get("currency") or budget["currency"].upper() != "USD":
        return None
    from app.services.fee_economics import projection
    frozen = SimpleNamespace(deal_budget=budget, underwriting_accepted_amount=(facility.terms or {}).get("amount"),
        financial_plan={}, underwriting_term_sheet_amount=None, forecast_fee_points=None, forecast_consulting_fee=None)
    fees = projection(frozen, allow_proposal=False)
    value = fees["origination_amount"]
    origin_rows = [row for row in fees["rows"] if row["category"] == "origination"]
    if value is None and origin_rows and all(row["amount"] == 0 for row in origin_rows):
        value = 0  # Explicit disabled/inapplicable origination is a known waiver, not a default.
    if value is None:
        return None
    source = {"kind": "closed_terms", "facility_id": str(facility.id), "facility_revision": facility.revision,
        "term_kind": facility.term_kind, "term_sheet_id": str(facility.term_sheet_id), "term_sheet_version": facility.term_sheet_version,
        "origination_amount": str(value), "budget_hash": workspace.fingerprint(budget), "closing_on": facility.closing_date.isoformat()}
    return {"amount": Decimal(str(value)), "closing_on": facility.closing_date, "source": source}


async def campaign_facts(db, *, intake, profile, context, funding, facility, company_id, lock=False):
    holds = []
    firm = await db.get(TaxPartnerReferralProfile, company_id, populate_existing=True, with_for_update=lock)
    from app.services.tax_partner_network import firm_compensation_eligible
    if not firm_compensation_eligible(firm):
        holds.append("firm_eligibility_review_required")
    from app.services.tax_partner_applications import consent_eligibility
    consent = await consent_eligibility(db, intake_id=intake.id, profile_id=profile.id if profile else None,
        company_id=company_id, purpose="commission", lock=lock)
    if not consent.get("eligible"):
        holds.append("client_jurisdiction_disclosure_review_required")
    source = frozen_facility_source(context, funding, facility)
    if source is None and funding and profile:
        reviews = (await db.scalars(select(TaxPartnerClosingEvidence).where(TaxPartnerClosingEvidence.intake_id == intake.id,
            TaxPartnerClosingEvidence.funding_confirmation_id == funding.id).order_by(TaxPartnerClosingEvidence.reviewed_at.desc(), TaxPartnerClosingEvidence.id.desc())
            .execution_options(populate_existing=True))).all()
        # Latest reviewed evidence is authoritative; no fallback to an older proof after revocation/replacement.
        review = reviews[0] if reviews else None
        if review:
            obligation = await db.get(FeeObligation, review.fee_obligation_id, populate_existing=True)
            proof = await db.get(BucketFile, review.evidence_file_id, populate_existing=True)
            if (obligation and obligation.application_profile_id == profile.id and obligation.currency.lower() == "usd"
                    and obligation.superseded_at is None and obligation.status != "cancelled"
                    and proof and proof.status == "uploaded" and not proof.deleted_at and proof.content_hash == review.evidence_hash
                    and obligation.agreement_document_id == proof.id and (obligation.agreement_sha256 or "").lower() == (proof.content_hash or "").lower()
                    and review.funding_version == funding.version and review.obligation_version == obligation.version
                    and source_fingerprint(funding, obligation, proof) == review.source_fingerprint):
                source = {"amount": Decimal(obligation.origination_fee_cents) / 100, "closing_on": review.verified_closing_on,
                    "source": {"kind": "reviewed_closed_fee", "review_id": str(review.id), "obligation_id": str(obligation.id),
                        "obligation_version": obligation.version, "origination_fee_cents": obligation.origination_fee_cents,
                        "proof_hash": proof.content_hash, "source_fingerprint": review.source_fingerprint}}
    if not funding:
        holds.append("verified_funding_required")
    if not source:
        holds.append("verified_closing_and_agreed_origination_required")
    elif source["closing_on"] > workspace.today():
        holds.append("verified_closing_cannot_be_future")
    return {"eligible": not holds, "holds": holds, "amount": source["amount"] if source else None,
        "closing_on": source["closing_on"] if source else None, "source": source["source"] if source else None,
        "consent": consent, "firm_version": firm.record_version if firm else None}


def payout_state(*, campaign, facts, earned, paid, review=False, as_of=None):
    if not campaign:
        return None
    holds = list(facts.get("holds", []))
    if review:
        holds.append("current_source_review_required")
    due = add_banking_days(facts["closing_on"], 3) if facts.get("closing_on") else None
    if earned > 0 and paid >= earned and not holds:
        status = "paid"
    elif holds or not due or earned <= 0:
        status = "held"
        if earned <= 0 and not holds:
            holds.append("earnings_not_recorded")
    else:
        status = "due" if due <= (as_of or workspace.today()) else "scheduled"
    return {"status": status, "due_on": due, "verified_closing_on": facts.get("closing_on"),
        "hold_reasons": list(dict.fromkeys(holds)), "business_days": 3, "calendar": "Federal Reserve Banks", "timezone": "America/New_York"}


async def review_closing(db, user, intake_id, payload):
    workspace.require_desk(user)
    intake = await workspace.lock_earnings_sources(db, intake_id)
    link = await workspace.file_link(db, intake, user, create=True)
    digest = workspace.fingerprint(payload.model_dump(exclude={"idempotency_key"}))
    prior = await db.scalar(select(TaxPartnerClosingEvidence).where(TaxPartnerClosingEvidence.intake_id == intake_id,
        TaxPartnerClosingEvidence.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry belongs to different closing evidence")
        return {"id": prior.id, "deduplicated": True}
    from app.services import file_economics_projection as financing
    owners, contexts, _ = await financing.intake_contexts(db, [intake])
    profile = owners.get(intake_id)
    if not profile:
        raise HTTPException(409, "The exact canonical file is required")
    context = contexts[profile.id]
    ref, active, unresolved = financing._current_identity(profile, context)
    funding, _ = financing._funding(profile, context, ref, active, unresolved)
    obligation = await db.get(FeeObligation, payload.fee_obligation_id, populate_existing=True)
    proof = await db.get(BucketFile, payload.evidence_file_id, with_for_update=True, populate_existing=True)
    if (not funding or funding.id != payload.funding_confirmation_id or funding.version != payload.expected_funding_version
            or not obligation or obligation.application_profile_id != profile.id or obligation.record_version != payload.expected_obligation_version
            or obligation.superseded_at or obligation.status == "cancelled" or obligation.currency.lower() != "usd"
            or not proof or proof.bucket_id not in {profile.primary_bucket_id, intake.bucket_id}
            or proof.status != "uploaded" or proof.deleted_at or proof.content_type != "application/pdf"
            or not proof.content_hash or proof.content_hash.lower() != payload.expected_content_hash.lower()
            or obligation.agreement_document_id != proof.id or (obligation.agreement_sha256 or "").lower() != proof.content_hash.lower()):
        raise HTTPException(409, "Review current verified funding and its exact same-file signed fee evidence")
    if payload.verified_closing_on > workspace.today() or payload.verified_closing_on > funding.actual_funding_date:
        raise HTTPException(422, "Verified closing must be on or before confirmed funding and today")
    row = TaxPartnerClosingEvidence(intake_id=intake_id, funding_confirmation_id=funding.id, funding_version=funding.version,
        fee_obligation_id=obligation.id, obligation_version=obligation.version, verified_closing_on=payload.verified_closing_on,
        evidence_file_id=proof.id, evidence_hash=proof.content_hash, source_fingerprint=source_fingerprint(funding, obligation, proof),
        reason=payload.reason, reviewed_by_user_id=user.id, reviewed_at=workspace.now(), idempotency_key=payload.idempotency_key,
        request_fingerprint=digest)
    db.add(row)
    await db.flush()
    workspace.audit(db, link.company_id, user, "tax_campaign.closing_reviewed", row.id,
        after={"funding_id": str(funding.id), "obligation_id": str(obligation.id), "proof_hash": proof.content_hash,
            "closing_on": payload.verified_closing_on.isoformat(), "reason": payload.reason})
    return {"id": row.id, "deduplicated": False}


async def closing_candidates(db, user, intake_id):
    workspace.require_desk(user)
    result = await workspace.collection_evidence(db, user, intake_id)
    profile_id = result["profile_id"]
    rows = (await db.scalars(select(FeeObligation).where(FeeObligation.application_profile_id == profile_id,
        FeeObligation.superseded_at.is_(None), FeeObligation.status != "cancelled")
        .order_by(FeeObligation.version.desc()).execution_options(populate_existing=True))).all() if profile_id else []
    # Collection is deliberately NOT an eligibility filter for this campaign.
    ids = {row.agreement_document_id for row in rows} - {None}
    files = {row.id: row for row in (await db.scalars(select(BucketFile).where(BucketFile.id.in_(ids))
        .execution_options(populate_existing=True))).all()} if ids else {}
    items = []
    for row in rows:
        proof = files.get(row.agreement_document_id)
        current = bool(proof and proof.status == "uploaded" and not proof.deleted_at and proof.content_hash
            and proof.content_hash.lower() == (row.agreement_sha256 or "").lower())
        items.append({"id": row.id, "record_version": row.record_version, "version": row.version,
            "currency": row.currency.upper(), "origination_cents": row.origination_fee_cents,
            "consulting_cents": row.consulting_fee_cents, "status": row.status,
            "signed_document_file_id": proof.id if current else None, "signed_document_hash": proof.content_hash if current else None,
            "signed_document_file_name": proof.file_name if current else None,
            "preview_path": f"/partner-workspace/leads/{intake_id}/tax-campaign/closing-evidence/{proof.id}/preview" if current else None,
            "created_at": row.created_at, "label": f"QC origination charge · fee agreement v{row.version}",
            "source_context": {"production_package_id": row.production_package_id, "agreement_reference": row.agreement_reference}})
    return {**result, "obligations": items,
        "required_review": "Exact signed origination charge and verified closing date; no QC collection is required"}


async def closing_preview_file(db, user, intake_id, file_id):
    candidates = await closing_candidates(db, user, intake_id)
    if not any(row["signed_document_file_id"] == file_id for row in candidates["obligations"]):
        raise HTTPException(404, "Current same-file signed fee evidence not found")
    return await db.get(BucketFile, file_id, populate_existing=True)


async def payout_queue(db, user, *, status=None, company_id=None, offset=0, limit=50):
    workspace.require_desk(user)
    result = await workspace.earnings(db, user, company_id=company_id, limit=1000000, campaign_only=True)
    rows = [row for row in result["items"] if row.get("campaign_key") == CAMPAIGN
        and (status is None or row["payout"]["status"] == status)]
    return {"items": workspace.public_earnings({"items": rows[offset:offset + limit]})["items"],
        "total": len(rows), "offset": offset, "limit": limit, "as_of": workspace.today()}


async def create_offer_version(db, user, payload):
    workspace.require_desk(user)
    # Global transaction lock serializes even the first template across staff members.
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy import text
        await db.execute(text("SELECT pg_advisory_xact_lock(2027, 312)"))
    target = UUID("20270000-0000-0000-0000-000000000312")
    digest = workspace.fingerprint({"actor": user.id, **payload.model_dump(exclude={"idempotency_key", "expected_version"})})
    prior = await db.scalar(select(TaxPartnerActionReceipt).where(TaxPartnerActionReceipt.target_id == target,
        TaxPartnerActionReceipt.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry belongs to another campaign template")
        return {**prior.result, "deduplicated": True}
    rows = (await db.scalars(select(TaxPartnerOfferVersion).order_by(TaxPartnerOfferVersion.version.desc()).with_for_update())).all()
    latest = rows[0] if rows else None
    if payload.expected_version != (latest.version if latest else 1) or payload.share_numerator > payload.share_denominator:
        raise HTTPException(409, "Offer version changed or the share is invalid")
    if payload.effective_from < workspace.today() or latest and payload.effective_from <= latest.effective_from:
        raise HTTPException(422, "Use a current/future effective date after the prior template")
    row = TaxPartnerOfferVersion(version=(latest.version if latest else 1) + 1,
        share_numerator=payload.share_numerator, share_denominator=payload.share_denominator, effective_from=payload.effective_from,
        created_by_user_id=user.id, created_at=workspace.now(), reason=payload.reason)
    db.add(row)
    await db.flush()
    result = {"version": row.version, "share_numerator": row.share_numerator, "share_denominator": row.share_denominator,
        "effective_from": row.effective_from.isoformat()}
    db.add(TaxPartnerActionReceipt(target_id=target, idempotency_key=payload.idempotency_key,
        request_fingerprint=digest, result=result, created_at=workspace.now()))
    await db.flush()
    return {**result, "deduplicated": False}


async def due_alerts(db):
    """Called by the scheduler in its transaction. In-app only; never mail/push/money."""
    from app.models.notification import Notification
    from app.models.user import User
    await accrue_verified_campaign(db)
    staff = list((await db.scalars(select(User).where(User.role.in_(workspace.DESK), User.deleted_at.is_(None), User.account_status == "active"))).all())
    if not staff:
        return 0
    queue = await payout_queue(db, staff[0], status="due", limit=1000000)
    count = 0
    for item in queue["items"]:
        if not item["id"]:
            continue
        payable = await db.get(PartnerPayable, item["id"], with_for_update=True, populate_existing=True)
        key = f"tax-payout:{payable.id}:{item['payout']['due_on']}"
        for user in staff:
            existing = await db.scalar(select(Notification.id).where(Notification.recipient_user_id == user.id, Notification.batch_key == key))
            if existing:
                continue
            db.add(Notification(recipient_user_id=user.id, event_type="partner.payout_due", category="payments", priority="high",
                title="Tax campaign partner payout due", body="Review the verified closing and record the external partner settlement.",
                target_type="partner_payable", target_id=str(payable.id), deep_link="/admin/partner-compensation",
                channels=["in_app"], meta={"payable_id": str(payable.id)}, batch_key=key))
            count += 1
    return count


async def accrue_verified_campaign(db, *, limit=25):
    """Record initial eligible earnings only; no amendments, settlements or messaging.

    Null actor explicitly identifies system-recorded verified facts. Do not
    attribute background work to an arbitrary staff recipient or reviewer.
    """
    from app.enums import Role
    from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
    from app.schemas.partner_workspace import Reconcile
    system = SimpleNamespace(id=None, role=Role.SUPER_ADMIN, account_status="active", deleted_at=None)
    candidates = list((await db.scalars(select(Intake.id).outerjoin(TaxPartnerAccrualState,
        TaxPartnerAccrualState.intake_id == Intake.id).where(workspace.campaign_intake_scope())
        .order_by(TaxPartnerAccrualState.checked_at.asc().nullsfirst(), Intake.id).limit(min(max(limit, 1), 100)))).all())
    earned_count = 0
    for identity in candidates:
        try:
            async with db.begin_nested():
                await workspace.lock_earnings_sources(db, identity)
                state = await db.get(TaxPartnerAccrualState, identity, with_for_update=True, populate_existing=True)
                if state is None:
                    state = TaxPartnerAccrualState(intake_id=identity, checked_at=workspace.now(), status="held")
                    db.add(state)
                state.checked_at = workspace.now()
                values = await workspace.earnings(db, system, intake_id=identity, lock_campaign_evidence=True)
                row = values["items"][0] if values["items"] else None
                # Historical corrections/amendments always remain an explicit desk
                # action. An earning reversal must never be silently replenished.
                eligible = bool(row and row.get("campaign_key") == CAMPAIGN and row["agreement_status"] == "approved"
                    and not row["requires_review"] and not row["requires_amendment"] and row["earned_basis"] is None
                    and row["_target_cents"] is not None and row["_target_cents"] > 0)
                if not eligible:
                    state.status = "recorded" if row and row["earned_basis"] is not None else "held"
                    continue
                signature = workspace.fingerprint({"campaign": CAMPAIGN, "intake_id": identity,
                    "agreement_id": row["agreement_id"], "cycle": row["_funding_cycle"],
                    "terms": row["_working_pricing"], "target": row["_target_cents"]})
                result = await workspace.reconcile(db, system, identity, Reconcile(
                    idempotency_key=uuid5(NAMESPACE_URL, "qc-tax-campaign-initial:" + signature),
                    reason="System recorded initial tax campaign earnings from verified closing, funding and reviewed eligibility"))
                state.status = "recorded"
                if not result.get("deduplicated"):
                    earned_count += 1
        except HTTPException:
            # Current source/eligibility conflicts are a hold, never a speculative
            # zero or a permanent failure that prevents other files being checked.
            state = await db.get(TaxPartnerAccrualState, identity, populate_existing=True)
            if state is None:
                state = TaxPartnerAccrualState(intake_id=identity, checked_at=workspace.now(), status="held")
                db.add(state)
            state.checked_at, state.status = workspace.now(), "held"
    await db.flush()
    return earned_count
