"""Open one staff file for the Small Business Loans selected by the applicant."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.db import get_db
from app.deps import require_role
from app.enums import Role
from app.models.activity import Activity
from app.models.ai_playbook import AIPlaybookTemplate
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.funding_program import (
    FundingProgramCatalog,
    FundingProgramCommercialTerms,
    FundingProgramScope,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers.quidity_reviews import naics_codes
from app.schemas.quidity_review import ReviewRequest
from app.services import application_profiles, funding_programs, funding_requests
from app.services.intake_source import safe_source_url
from app.services.merchant_activities import PUBLIC_ACTIVITIES

LoanProgram = Literal[
    "small_business_ez_term",
    "small_business_fast_working_capital",
    "small_business_secured_mca_refinancing",
    "small_business_jumbo_term",
]


class LoanReviewRequest(ReviewRequest):
    program_key: LoanProgram
    program_keys: list[LoanProgram] | None = Field(default=None, min_length=1, max_length=4)
    requested_amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    annual_revenue: float | None = Field(default=None, ge=0, le=1e13)
    monthly_revenue: float | None = Field(default=None, ge=0, le=1e13)
    average_daily_balance: float | None = Field(default=None, ge=-1e13, le=1e13)
    years_in_business: float | None = Field(default=None, ge=0, le=200)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.program_keys is not None:
            if self.program_keys[0] != self.program_key:
                raise ValueError("The primary program must be the first selection.")
            if len(set(self.program_keys)) != len(self.program_keys):
                raise ValueError("Select each program once.")
        return self


class LoanReviewReceipt(BaseModel):
    reference: UUID
    status: Literal["received"] = "received"
    screen: Literal["review"] = "review"
    reasons: list[str]


router = APIRouter(prefix="/public/small-business-loans", tags=["small-business-loans"])
admin = APIRouter(prefix="/admin/small-business-loans", tags=["small-business-loans"])
_STARTS: dict[str, float] = {}


def _receipt(intake: PublicUnderwritingIntake, fingerprint: str) -> LoanReviewReceipt:
    if (intake.intake_state or {}).get("small_business_request_hash") != fingerprint:
        raise HTTPException(409, "The request changed. Start a new review.")
    message = (
        "Un especialista de Qualified Commercial revisará su solicitud."
        if intake.preferred_language == "es"
        else "A Qualified Commercial specialist will review your request."
    )
    return LoanReviewReceipt(reference=intake.id, reasons=[message])


async def _published_offers(
    db: AsyncSession, keys: list[LoanProgram], amount: Decimal
) -> list[dict]:
    # Read and lock the whole selection in one database snapshot. Always acquire
    # the locks in catalog order, independently of the applicant's display order.
    rows = (
        await db.execute(
            select(FundingProgramCatalog, FundingProgramCommercialTerms, AIPlaybookTemplate)
            .join(FundingProgramScope, FundingProgramScope.program_id == FundingProgramCatalog.id)
            .join(
                FundingProgramCommercialTerms,
                FundingProgramCommercialTerms.program_id == FundingProgramCatalog.id,
            )
            .join(
                AIPlaybookTemplate,
                AIPlaybookTemplate.funding_program_id == FundingProgramCatalog.id,
            )
            .where(
                FundingProgramCatalog.program_key.in_(keys),
                FundingProgramCatalog.status == "active",
                FundingProgramScope.vertical == "main_street",
                FundingProgramScope.is_active.is_(True),
                FundingProgramCommercialTerms.status == "published",
                AIPlaybookTemplate.playbook_type == "loan_product",
                AIPlaybookTemplate.status == "published",
                AIPlaybookTemplate.is_active.is_(True),
            )
            .order_by(
                FundingProgramCatalog.program_key, FundingProgramScope.id, AIPlaybookTemplate.id
            )
            .with_for_update(read=True)
        )
    ).all()
    published = funding_programs.authoritative_published_versions(
        [criteria for _, _, criteria in rows]
    )
    offers = {
        product.program_key: _offer_snapshot(product, terms, criteria.version, amount)
        for product, terms, criteria in rows
        if criteria is published[product.id]
    }
    unavailable = [key for key in keys if key not in offers]
    if unavailable:
        if len(keys) == 1:
            raise HTTPException(409, "This loan is currently unavailable. Choose another program.")
        raise HTTPException(409, {"code": "program_unavailable", "program_keys": unavailable})
    return [offers[key] for key in keys]


def _offer_snapshot(product, terms, criteria_version: int, amount: Decimal) -> dict:
    outside = (terms.minimum_amount is not None and amount < terms.minimum_amount) or (
        terms.maximum_amount is not None and amount > terms.maximum_amount
    )
    return {
        "program_key": product.program_key,
        "name": product.name,
        "public_slug": product.public_slug,
        "criteria_version": criteria_version,
        "terms_version": terms.version,
        "requested_amount": float(amount),
        "minimum_amount": float(terms.minimum_amount) if terms.minimum_amount is not None else None,
        "maximum_amount": float(terms.maximum_amount) if terms.maximum_amount is not None else None,
        "minimum_term_months": terms.minimum_term_months,
        "maximum_term_months": terms.maximum_term_months,
        "amount_status": "outside_published_range" if outside else "within_published_range",
        "review_mode": "staff_review",
    }


def _industry(payload: LoanReviewRequest) -> tuple[str | None, str | None]:
    if payload.naics_code and payload.naics_code not in naics_codes():
        raise HTTPException(422, "Choose a valid six-digit 2022 NAICS code.")
    if payload.industry_id == "other":
        if not any((payload.sic_code, payload.naics_code, payload.industry_description)):
            raise HTTPException(
                422, "Describe the main business activity or enter an industry code."
            )
        return payload.sic_code, payload.industry_description
    activity = PUBLIC_ACTIVITIES.get(payload.industry_id)
    if not activity:
        raise HTTPException(422, "Choose a listed industry or Other.")
    if (payload.sic_code and payload.sic_code != activity.sic) or (
        payload.naics_code and payload.naics_code not in activity.naics
    ):
        raise HTTPException(
            422, "Choose a classification matching the selected activity, or choose Other."
        )
    return activity.sic, activity.label


@router.post("/reviews", status_code=201, response_model=LoanReviewReceipt)
async def receive(
    payload: LoanReviewRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    from app.routers.dealer_ai_intake import _throttle_or_429

    response.headers["Cache-Control"] = "no-store"
    keys = payload.program_keys or [payload.program_key]
    values = payload.model_dump(mode="json", exclude={"idempotency_key", "program_keys"})
    # A single selection must match receipts issued before multi-select existed.
    if len(keys) > 1:
        values["program_keys"] = keys
    fingerprint = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    intake_id = uuid5(
        NAMESPACE_URL,
        f"https://qualifiedcommercial.com/small-business-loans/reviews/{payload.idempotency_key}",
    )
    if db.get_bind().dialect.name == "postgresql":
        # Serialize a double submission before the per-IP throttle or any writes.
        lock_id = int.from_bytes(intake_id.bytes[:8], "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(lock_id)))
    previous = await db.get(PublicUnderwritingIntake, intake_id)
    if previous is not None:
        return _receipt(previous, fingerprint)

    sic, industry = _industry(payload)
    snapshots = await _published_offers(db, keys, payload.requested_amount)
    snapshot = snapshots[0]
    purpose = ", ".join(item["name"] for item in snapshots)
    page = ("/es" if payload.locale == "es" else "") + "/small-business-loans"
    campaign = "small_business_loans"
    if payload.program_keys:
        page += "/compare"
        campaign = "small_business_loan_comparison"
    _throttle_or_429(
        _STARTS,
        request_context.client_ip(request) or "unknown",
        2,
        "Please wait before starting another review.",
    )
    intent = (
        "refinance_debt"
        if payload.program_key == "small_business_secured_mca_refinancing"
        else "working_capital"
    )
    facts = payload.model_dump(
        mode="json",
        exclude_none=True,
        exclude={
            "idempotency_key",
            "program_key",
            "program_keys",
            "email_consent",
            "sms_consent",
            "phone",
            "email",
            "full_name",
            "business_name",
        },
    )
    facts["sic_code"] = sic
    facts["naics_code"] = payload.naics_code
    consent = {
        "email": True,
        "sms": True,
        "disclosure": "small-business-loan-contact-v1",
        "consent_at": datetime.now(UTC).isoformat(),
    }
    client = Client(
        name=payload.full_name,
        email=str(payload.email),
        phone=payload.phone,
        referral_source="small_business_loans",
    )
    bucket = Bucket(
        name=payload.business_name,
        client_name=payload.full_name,
        bucket_type="main_street_intake",
        status="collecting_documents",
        purpose=purpose[:255],
        ai_context={"requested_program_key": payload.program_key, "requested_program_keys": keys},
    )
    try:
        db.add_all([client, bucket])
        await db.flush()
        intake = PublicUnderwritingIntake(
            id=intake_id,
            bucket_id=bucket.id,
            client_id=client.id,
            variant="main_street_v1",
            source_kind="public_form",
            source_detail="Small Business Loans",
            referral_source="small_business_loans",
            token_hash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
            full_name=payload.full_name,
            email=str(payload.email),
            phone=payload.phone,
            business_name=payload.business_name,
            preferred_language=payload.locale,
            loan_purpose=purpose[:255],
            requested_loan_amount=payload.requested_amount,
            intake_state={
                "source": "small_business_loans",
                "signup_attribution": {
                    "campaign": campaign,
                    "page": page,
                    "entry_url": safe_source_url(request.headers.get("referer")),
                },
                "funding_intent": intent,
                "requested_funding_program": snapshot,
                "requested_funding_programs": snapshots,
                "small_business_loan_facts": facts,
                "small_business_request_hash": fingerprint,
                "legal_acceptance": consent,
                "messages": [],
                "main_street_details": {
                    "intent": intent,
                    "requested_amount": float(payload.requested_amount),
                    "years_in_business": payload.years_in_business,
                },
            },
        )
        db.add(intake)
        await db.flush()
        profile = await application_profiles.provision_profile_for_intake(db, intake)
        profile.funding_category = payload.program_key
        profile.program_selection_mode = "manual"
        profile.industry = (industry or "")[:80] or None
        profile.naics_code = payload.naics_code
        profile.naics_label = naics_codes().get(payload.naics_code)
        db.add(
            Activity(
                client_id=client.id,
                actor_label="website",
                kind="small_business_loan.requested",
                summary=f"Requested staff review for {purpose}"[:512],
                payload={
                    "intake_id": str(intake.id),
                    "profile_id": str(profile.id),
                    "program_key": payload.program_key,
                    "program_keys": keys,
                    "terms_version": snapshot["terms_version"],
                    "amount_status": snapshot["amount_status"],
                },
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        winner = await db.get(PublicUnderwritingIntake, intake_id)
        if winner is None:
            raise
        return _receipt(winner, fingerprint)
    return _receipt(intake, fingerprint)


@admin.get("/reviews/{intake_id}")
async def read_request(
    intake_id: UUID,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(require_role(Role.SUPER_ADMIN, Role.LOAN_EXEC))],
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    row = (
        await db.execute(
            select(PublicUnderwritingIntake, ApplicationProfile.id)
            .join(ApplicationProfile, ApplicationProfile.intake_id == PublicUnderwritingIntake.id)
            .where(
                PublicUnderwritingIntake.id == intake_id,
                PublicUnderwritingIntake.referral_source == "small_business_loans",
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Small business loan request not found.")
    intake, profile_id = row
    await application_profiles.load_profile(db, profile_id, user)
    state = intake.intake_state or {}
    return {
        "intake_id": intake.id,
        "profile_id": profile_id,
        "requested_funding_program": state.get("requested_funding_program", {}),
        "requested_funding_programs": funding_requests.requested_programs(intake),
        "small_business_loan_facts": state.get("small_business_loan_facts", {}),
    }
