"""QC-branded educational marketing and contact-only intake.

No counterparty identities, source records, numeric terms or policy approvals
are published by this projection. Private catalog approval gates remain intact.
"""
from __future__ import annotations

# ruff: noqa: B008
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.routers.arf import ReadinessFocus, ReferralCreate, save_contact_referral
from app.services.merchant_activities import find_activity

public_router = APIRouter(prefix="/public/business-capital", tags=["business-capital"])

# Mapping is server-private. Public requests and responses use descriptive slugs.
PRODUCT_KEYS = {
    "business-line-of-credit": "arf_bankroll",
    "interest-only-line-of-credit": "arf_io_bankroll",
    "flexible-payment-line-of-credit": "arf_elevate_bankroll",
    "interest-only-business-loan": "arf_io_flex_pay",
}
INDUSTRY_KEYS = {"plumbing-business": "plumbing", "electrical-contractor": "electrical", "hvac-business": "hvac"}

CATALOG = {
    "products": [
        {
            "slug": "business-line-of-credit", "title": "Business Revolving Line of Credit",
            "description": "Explore a line-of-credit structure for recurring operating needs. Your review considers access to funds, repayment schedules, and how the financing fits your business cash flow.",
            "features": ["Recurring operating needs", "Draw and repayment structure review", "Business cash-flow review"],
        },
        {
            "slug": "interest-only-line-of-credit", "title": "Interest-Only Business Line of Credit",
            "description": "Review a line-of-credit structure with an interest-only feature. Understand when principal is due, how costs accumulate, and what changes when the interest-only period ends.",
            "features": ["Interest-only feature review", "Principal repayment planning", "Total financing cost comparison"],
        },
        {
            "slug": "flexible-payment-line-of-credit", "title": "Flexible-Payment Business Line of Credit",
            "description": "Explore whether a line-of-credit structure can fit changing operating expenses. The review considers payment timing, draw conditions, and the business's ability to repay.",
            "features": ["Payment schedule review", "Seasonal cash-flow planning", "Draw conditions and repayment terms"],
        },
        {
            "slug": "interest-only-business-loan", "title": "Interest-Only Business Loan",
            "description": "Review a business-loan structure with an interest-only feature. Compare the initial payment period, later principal obligations, and total cost against your intended use of funds.",
            "features": ["Initial payment period review", "Later principal obligations", "Use-of-funds and cost comparison"],
        },
    ],
    "industries": [
        {"slug": "plumbing-business", "title": "Plumbing Business Financing", "uses": ["Materials and inventory", "Payroll and project timing", "Vehicles and operating expenses"]},
        {"slug": "electrical-contractor", "title": "Electrical Contractor Financing", "uses": ["Materials and equipment", "Payroll between project milestones", "Contract and operating expenses"]},
        {"slug": "hvac-business", "title": "HVAC Business Financing", "uses": ["Equipment and replacement inventory", "Seasonal working capital", "Payroll and service operations"]},
    ],
}


class ContactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: UUID
    full_name: str = Field(min_length=2, max_length=160)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=32)
    business_name: str | None = Field(default=None, max_length=180)
    product_slug: Literal["business-line-of-credit", "interest-only-line-of-credit", "flexible-payment-line-of-credit", "interest-only-business-loan"] | None = None
    industry_slug: Literal["plumbing-business", "electrical-contractor", "hvac-business"] | None = None
    merchant_industry_id: str | None = Field(default=None, max_length=80)
    merchant_naics_code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    readiness_focus: ReadinessFocus | None = None
    source: str | None = Field(default=None, max_length=160)
    source_path: str | None = Field(default=None, max_length=256)
    campaign: str | None = Field(default=None, max_length=160)
    partner: str | None = Field(default=None, max_length=160)
    consent: Literal[True]
    email_marketing_consent: bool = Field(default=False, strict=True)
    locale: Literal["en", "es"] = "en"
    website: str = Field(default="", max_length=0)


@public_router.get("/catalog")
async def catalog():
    return CATALOG


@public_router.post("/referrals", status_code=status.HTTP_201_CREATED)
async def referral(payload: ContactRequest, db: AsyncSession = Depends(get_db)):
    values = payload.model_dump(exclude={"product_slug", "industry_slug", "merchant_industry_id", "merchant_naics_code", "readiness_focus"})
    values["program_key"] = PRODUCT_KEYS.get(payload.product_slug)
    values["industry_key"] = INDUSTRY_KEYS.get(payload.industry_slug)
    if payload.readiness_focus:
        if any((payload.product_slug, payload.industry_slug, payload.merchant_industry_id, payload.merchant_naics_code)):
            raise HTTPException(422, "Use this contact request for a readiness review only.")
        return await save_contact_referral(ReferralCreate(**values), db, readiness_focus=payload.readiness_focus)
    if payload.merchant_industry_id or payload.merchant_naics_code:
        from app.routers.quidity_reviews import naics_codes, processing_industries

        if payload.product_slug or payload.industry_slug:
            raise HTTPException(422, "Choose a separate processing fee review.")
        entries = (await processing_industries(db))["industries"] if payload.merchant_industry_id not in (None, "other") else []
        entry = find_activity(payload.merchant_industry_id, entries)
        if payload.merchant_industry_id not in (None, "other") and not entry:
            raise HTTPException(422, "Unknown processing activity.")
        if payload.merchant_naics_code and payload.merchant_naics_code not in naics_codes():
            raise HTTPException(422, "Unknown NAICS activity.")
        if entry and entry.naics and payload.merchant_naics_code and payload.merchant_naics_code not in entry.naics:
            raise HTTPException(422, "Choose a NAICS code for the selected processing activity.")
        return await save_contact_referral(ReferralCreate(**values), db, merchant_context={
            "id": payload.merchant_industry_id, "naics": payload.merchant_naics_code,
            "sic": entry.sic if entry else None, "label": entry.label if entry else None})
    return await save_contact_referral(ReferralCreate(**values), db)
