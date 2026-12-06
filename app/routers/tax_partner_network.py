"""Staff-reviewed tax-campaign offers and opt-in local tax-service introductions."""
# ruff: noqa: B008
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.tax_partner_network import (
    ClosingEvidenceCreate,
    OfferVersionCreate,
    ReferralCaseAction,
    ReferralCaseCreate,
    ReferralDecision,
    ReferralOutcome,
    ReferralProfilePatch,
    ReferralProfileReview,
)
from app.schemas.tax_partner_public import PublicPartnerCampaignOffer
from app.services import tax_partner_network as network
from app.services import tax_partner_offers as offers

router = APIRouter(prefix="/partner-workspace", tags=["tax-partner-network"])
public_router = APIRouter(prefix="/public/partner-offers", tags=["public-partner-offers"])


@public_router.get("/tax-season-2027", response_model=PublicPartnerCampaignOffer)
async def public_offer(db: AsyncSession = Depends(get_db)):
    return await offers.public_offer(db)


@router.post("/tax-campaign/offer-versions", status_code=201)
async def offer_version(payload: OfferVersionCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await offers.create_offer_version(db, user, payload)


@router.get("/tax-campaign/payouts")
async def payouts(user: CurrentUser, db: AsyncSession = Depends(get_db),
        payout_status: Literal["due", "scheduled", "held", "paid"] | None = None,
        company_id: UUID | None = None, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await offers.payout_queue(db, user, status=payout_status, company_id=company_id, offset=offset, limit=limit)


@router.get("/leads/{identity}/tax-campaign/closing-evidence")
async def closing_evidence(identity: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await offers.closing_candidates(db, user, identity)


@router.get("/leads/{identity}/tax-campaign/closing-evidence/{file_id}/preview")
async def closing_preview(identity: UUID, file_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    file = await offers.closing_preview_file(db, user, identity, file_id)
    from app.models.bucket import PROTECTED_RETENTION_CLASSES
    from app.routers.buckets import _download_url
    from app.services import ach_fee_workflow
    url = await ach_fee_workflow.verified_protected_download_url(file, ttl_seconds=60) if file.retention_class in PROTECTED_RETENTION_CLASSES else _download_url(
        file.s3_key, file_name=file.file_name, content_type=file.content_type, version_id=file.s3_version_id, ttl=60)
    return {"url": url, "expires_in": 60, "file": {"id": file.id, "file_name": file.file_name,
        "content_type": file.content_type, "created_at": file.created_at, "content_hash": file.content_hash}}


@router.post("/leads/{identity}/tax-campaign/closing-evidence", status_code=201)
async def review_closing(identity: UUID, payload: ClosingEvidenceCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await offers.review_closing(db, user, identity, payload)


@router.get("/referral-profile")
async def profile(user: CurrentUser, db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await network.read_profile(db, user, company_id)


@router.patch("/referral-profile")
async def update_profile(payload: ReferralProfilePatch, user: CurrentUser, db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await network.save_profile(db, user, payload, company_id)


@router.post("/referral-profile/review")
async def review_profile(payload: ReferralProfileReview, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await network.review_profile(db, user, payload)


@router.get("/referral-network")
async def directory(user: CurrentUser, db: AsyncSession = Depends(get_db), state: str | None = Query(None, max_length=2),
        city: str | None = Query(None, max_length=100), zip: str | None = Query(None, max_length=5),
        specialty: str | None = Query(None, max_length=40), availability: Literal["available", "limited"] | None = None,
        offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await network.directory(db, user, state=state, city=city, zip_code=zip, specialty=specialty,
        availability=availability, offset=offset, limit=limit)


@router.get("/referral-cases")
async def cases(user: CurrentUser, db: AsyncSession = Depends(get_db),
        status: Literal["draft", "offered", "accepted", "declined", "completed", "withdrawn"] | None = None,
        company_id: UUID | None = None, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await network.cases(db, user, status=status, company_id=company_id, offset=offset, limit=limit)


@router.post("/referral-cases", status_code=201)
async def create_case(payload: ReferralCaseCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await network.create_case(db, user, payload)


@router.post("/referral-cases/{identity}/offer")
async def offer_case(identity: UUID, payload: ReferralCaseAction, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await network.case_action(db, user, identity, payload, "offer")


@router.post("/referral-cases/{identity}/decision")
async def decide_case(identity: UUID, payload: ReferralDecision, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await network.case_action(db, user, identity, payload, "decision")


@router.post("/referral-cases/{identity}/outcome")
async def outcome(identity: UUID, payload: ReferralOutcome, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await network.case_action(db, user, identity, payload, "outcome")
