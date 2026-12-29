"""Open one staff file for the Small Business Loans selected by the applicant."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from ipaddress import IPv6Address, ip_address, ip_network
from math import ceil
from time import monotonic
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app import request_context
from app.config import get_settings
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
from app.program_display import ULTRAFLEX_PROGRAM_KEY, ULTRAFLEX_PROGRAM_NAME
from app.routers import ultraflex_documents
from app.routers.ez_term_drafts import router as ez_term_draft_router
from app.routers.quidity_reviews import naics_codes
from app.routers.ultraflex_application import router as ultraflex_application_router
from app.routers.ultraflex_owners import router as ultraflex_owner_router
from app.routers.ultraflex_sessions import router as ultraflex_session_router
from app.schemas.ez_term_draft import Version as EzDraftVersion
from app.schemas.quidity_review import ReviewRequest
from app.schemas.quidity_submission import Purpose, QuidityCapture, SafeValidationRoute
from app.services import (
    application_profiles,
    ez_term_drafts,
    funding_programs,
    funding_requests,
    middesk_prefill,
    middesk_prefill_cache,
    quidity_client,
    quidity_submissions,
)
from app.services.business_ein import normalize_ein
from app.services.intake_source import safe_source_url
from app.services.merchant_activities import PUBLIC_ACTIVITIES
from app.services.pilot_campaign_attribution import file_campaign
from app.services.ultraflex_offer_labels import campaign_for_start

LoanProgram = Literal[
    "small_business_ez_term",
    "small_business_fast_working_capital",
    "small_business_secured_mca_refinancing",
    "small_business_jumbo_term",
]
QUIDITY_PROGRAM = ULTRAFLEX_PROGRAM_KEY
ULTRAFLEX_PUBLIC_MIN_AMOUNT = Decimal("50000")
ULTRAFLEX_PUBLIC_MAX_AMOUNT = Decimal("250000")


class LoanReviewRequest(ReviewRequest):
    program_key: LoanProgram
    program_keys: list[LoanProgram] | None = Field(default=None, min_length=1, max_length=4)
    requested_amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    annual_revenue: float | None = Field(default=None, ge=0, le=1e13)
    monthly_revenue: float | None = Field(default=None, ge=0, le=1e13)
    average_daily_balance: float | None = Field(default=None, ge=-1e13, le=1e13)
    years_in_business: float | None = Field(default=None, ge=0, le=200)
    quidity_application: QuidityCapture | None = None
    quidity_consent: Literal[True] | None = None
    quidity_environment: Literal["sandbox", "live"] | None = None
    use_of_funds: list[Purpose] | None = Field(default=None, min_length=1, max_length=7)
    campaign_attribution: dict[str, str] = Field(default_factory=dict)
    ez_draft: EzDraftVersion | None = Field(default=None, exclude=True)
    field_handoff_id: UUID | None = Field(default=None, exclude=True)
    field_share_progress: Literal[True] | None = Field(default=None, exclude=True)
    field_room_pin: SecretStr | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="before")
    @classmethod
    def known_campaign_tags(cls, data):
        if not isinstance(data, dict):
            return data
        direct = data.get("program_key") == QUIDITY_PROGRAM and data.get("program_keys") in (None, [QUIDITY_PROGRAM])
        return campaign_for_start(data, direct_ultraflex=direct)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.ez_draft is not None and (
            self.program_key != "small_business_ez_term" or self.program_keys is not None
        ):
            raise ValueError("Saved EZ Term answers apply only to a direct EZ Term review.")
        if self.program_keys is not None:
            if self.program_keys[0] != self.program_key:
                raise ValueError("The primary program must be the first selection.")
            if len(set(self.program_keys)) != len(self.program_keys):
                raise ValueError("Select each program once.")
        if QUIDITY_PROGRAM in (self.program_keys or [self.program_key]) and (
            get_settings().quidity_public_enabled
            or self.quidity_application is not None
            or self.quidity_consent is not None
        ):
            if self.quidity_application is None or self.quidity_consent is not True:
                raise ValueError(
                    f"Complete the {ULTRAFLEX_PROGRAM_NAME} application and authorize submission to Quidity."
                )
            self.quidity_application.require_person_names()
            if any(owner.ssn_ref for owner in self.quidity_application.owners):
                raise ValueError(
                    "Saved identity references are available only on an authenticated existing file."
                )
            owner_emails = [str(owner.email).casefold() for owner in self.quidity_application.owners]
            if len(set(owner_emails)) != len(owner_emails):
                raise ValueError("Each owner needs their own personal email address for the internal application record.")
            if self.quidity_application.loan.amount_requested != self.requested_amount:
                raise ValueError("The Quidity amount must match the requested loan amount.")
            if (
                self.annual_revenue is not None
                and self.quidity_application.loan.annual_revenue
                != Decimal(str(self.annual_revenue))
            ):
                raise ValueError(
                    "Use the same annual revenue for this review and the Quidity application."
                )
            if self.use_of_funds is not None:
                if len(set(self.use_of_funds)) != len(self.use_of_funds):
                    raise ValueError("Select each use of funds once.")
                if self.quidity_application.loan.purpose not in self.use_of_funds:
                    raise ValueError("Choose a primary use of funds from your selections.")
        elif self.use_of_funds is not None:
            raise ValueError(
                f"Use of funds selections require an {ULTRAFLEX_PROGRAM_NAME} application."
            )
        elif self.quidity_application is not None or self.quidity_consent is not None:
            raise ValueError(
                f"Automatic submission to Quidity is available only for the {ULTRAFLEX_PROGRAM_NAME}."
            )
        return self


class LoanReviewReceipt(BaseModel):
    reference: UUID
    status: Literal["received"] = "received"
    screen: Literal["review"] = "review"
    reasons: list[str]
    quidity_submission: dict | None = None
    document_upload_token: str | None = None


router = APIRouter(
    prefix="/public/small-business-loans",
    tags=["small-business-loans"],
    route_class=SafeValidationRoute,
)
router.include_router(ultraflex_documents.router)
router.include_router(ultraflex_session_router)
router.include_router(ultraflex_application_router)
router.include_router(ultraflex_owner_router)
router.include_router(ez_term_draft_router)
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


async def _receipt_with_submission(db, intake, fingerprint):
    result = _receipt(intake, fingerprint)
    result.document_upload_token = await ultraflex_documents.receipt_token(db, intake)
    if (intake.intake_state or {}).get("quidity_submission_id"):
        profile_id = await db.scalar(
            select(ApplicationProfile.id).where(ApplicationProfile.intake_id == intake.id)
        )
        result.quidity_submission = quidity_submissions.summary(
            await quidity_submissions.latest(db, profile_id)
        )
    return result


def _request_values(payload):
    values = payload.model_dump(
        mode="json",
        exclude={
            "idempotency_key", "program_keys", "quidity_application", "quidity_consent", "quidity_environment", "use_of_funds", "campaign_attribution", "source_path",
        },
    )
    # Older receipts were hashed before this optional selection field existed.
    if payload.use_of_funds is not None:
        values["use_of_funds"] = payload.use_of_funds
    if payload.quidity_application is not None:
        # The hash includes the real normalized identifiers; masked SecretStr
        # dumps would incorrectly treat changed SSNs/EINs as the same request.
        values["quidity_application_hash"] = quidity_submissions.application_hash(
            payload.quidity_application
        )
        values["quidity_consent"] = payload.quidity_consent
    return values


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
            if payload.quidity_application is not None:
                return None, None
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


_PREFILL_PATH = "/fast-working-capital-loan/business-prefill"
_PREFILL_NO_STORE = {"Cache-Control": "no-store"}
_PREFILL_MINUTE_SECONDS = 60
_PREFILL_DAY_SECONDS = 86400
_PREFILL_MAX_PER_MINUTE = 30
_PREFILL_MAX_PER_SOURCE = 6
_PREFILL_MAX_BODY = 512
# The API runs one Uvicorn worker. Accepted attempts bound both rolling queues.
_PREFILL_MINUTE: deque[tuple[float, str]] = deque()
_PREFILL_DAY: deque[float] = deque()


def _prefill_source(ip: str | None) -> str:
    try:
        address = ip_address(ip)
    except ValueError:
        return "unknown"
    if not isinstance(address, IPv6Address):
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ip_network((address, 64), strict=False))


def _allow_prefill(ip: str | None, daily_limit: int) -> None:
    now = monotonic()
    while _PREFILL_MINUTE and now - _PREFILL_MINUTE[0][0] >= _PREFILL_MINUTE_SECONDS:
        _PREFILL_MINUTE.popleft()
    while _PREFILL_DAY and now - _PREFILL_DAY[0] >= _PREFILL_DAY_SECONDS:
        _PREFILL_DAY.popleft()

    source = _prefill_source(ip)
    retry_after = None
    if len(_PREFILL_DAY) >= daily_limit:
        retry_after = max(1, ceil(_PREFILL_DAY[0] + _PREFILL_DAY_SECONDS - now))
    elif len(_PREFILL_MINUTE) >= _PREFILL_MAX_PER_MINUTE or sum(
        previous == source for _, previous in _PREFILL_MINUTE
    ) >= _PREFILL_MAX_PER_SOURCE:
        retry_after = _PREFILL_MINUTE_SECONDS
    if retry_after is not None:
        raise HTTPException(
            429, "Business lookup is temporarily unavailable. Enter the details manually.",
            headers={**_PREFILL_NO_STORE, "Retry-After": str(retry_after)},
        )
    _PREFILL_MINUTE.append((now, source))
    _PREFILL_DAY.append(now)


async def _read_prefill_ein(request: Request) -> str:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().casefold()
    if content_type != "application/json":
        raise HTTPException(415, "Invalid business lookup request.", headers=_PREFILL_NO_STORE)
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _PREFILL_MAX_BODY:
                raise HTTPException(413, "Invalid business lookup request.", headers=_PREFILL_NO_STORE)
            body.extend(chunk)
        values = json.loads(body)
        if isinstance(values, dict) and values.keys() == {"ein"}:
            ein = normalize_ein(values["ein"])
            if ein:
                return ein.replace("-", "")
    except (ValueError, ClientDisconnect, RecursionError):
        pass
    raise HTTPException(422, "Use a nine-digit EIN.", headers=_PREFILL_NO_STORE)


@router.get(_PREFILL_PATH, response_model=middesk_prefill.PrefillAvailability)
async def business_prefill_availability(response: Response):
    response.headers.update(_PREFILL_NO_STORE)
    return middesk_prefill.PrefillAvailability(enabled=middesk_prefill.configured_key(get_settings()) is not None)


@router.post(_PREFILL_PATH, response_model=middesk_prefill.PrefillResult)
async def business_prefill(request: Request, response: Response, db: Annotated[AsyncSession, Depends(get_db)]):
    response.headers.update(_PREFILL_NO_STORE)
    settings = get_settings()
    key = middesk_prefill.configured_key(settings)
    if key is None:
        return middesk_prefill.PrefillResult(status="unavailable")
    ein = await _read_prefill_ein(request)
    _allow_prefill(request_context.client_ip(request), settings.middesk_prefill_daily_limit)
    return await middesk_prefill_cache.lookup_cached(db, ein, key)


@router.post("/reviews", status_code=201, response_model=LoanReviewReceipt)
async def receive(
    payload: LoanReviewRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    from app.routers.dealer_ai_intake import _throttle_or_429

    response.headers["Cache-Control"] = "no-store"
    if payload.quidity_application is not None and not get_settings().quidity_public_enabled:
        raise HTTPException(
            503, "The Quidity application form is temporarily unavailable. Please contact our team."
        )
    if payload.quidity_application is not None:
        environment = quidity_client.environment()
        if (
            environment == "live" and payload.quidity_environment != "live"
            or environment == "sandbox" and payload.quidity_environment == "live"
        ):
            raise HTTPException(
                409,
                {
                    "code": "quidity_environment_mismatch",
                    "message": "The Quidity submission environment changed. Reload this form and review the submission notice before submitting again.",
                },
                headers={"Cache-Control": "no-store"},
            )
    keys = payload.program_keys or [payload.program_key]
    values = _request_values(payload)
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
        return await _receipt_with_submission(db, previous, fingerprint)

    direct_ez = payload.program_key == "small_business_ez_term" and payload.program_keys is None
    ez_record = (
        await ez_term_drafts.for_submission(db, request, payload)
        if payload.ez_draft is not None else None
    )
    if payload.field_room_pin is not None and not (
        direct_ez and ez_record and payload.field_handoff_id and payload.field_share_progress and payload.sms_consent
    ):
        raise HTTPException(422, "Verify email, share progress and authorize texts before requesting a room.")
    if payload.field_handoff_id and (not ez_record or not payload.field_share_progress):
        raise HTTPException(422, "Verify your email and agree to share progress with your field representative.")
    if payload.quidity_application is not None and not (
        ULTRAFLEX_PUBLIC_MIN_AMOUNT <= payload.requested_amount <= ULTRAFLEX_PUBLIC_MAX_AMOUNT
    ):
        raise HTTPException(
            422,
            f"Request ${ULTRAFLEX_PUBLIC_MIN_AMOUNT:,.0f} to ${ULTRAFLEX_PUBLIC_MAX_AMOUNT:,.0f} "
            f"for the {ULTRAFLEX_PROGRAM_NAME}.",
        )
    sic, industry = _industry(payload)
    snapshots = await _published_offers(db, keys, payload.requested_amount)
    snapshot = snapshots[0]
    purpose = ", ".join(item["name"] for item in snapshots)
    from app.services.application_pages import form_attribution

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
            "quidity_application",
            "quidity_consent",
            "quidity_environment",
            "campaign_attribution",
            "source_path",
        },
    )
    facts["sic_code"] = sic
    facts["naics_code"] = payload.naics_code
    if payload.use_of_funds is not None and payload.quidity_application is not None:
        facts["primary_use_of_funds"] = payload.quidity_application.loan.purpose
    consent = {
        "email": payload.email_consent,
        "sms": payload.sms_consent,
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
                **(quidity_submissions.public_business_state(payload.quidity_application, payload.industry_description) if payload.quidity_application else {}),
                "source": "small_business_loans",
                **({"experience_mode": "ez_term_direct"} if direct_ez else {}),
                "signup_attribution": {
                    "campaign": campaign,
                    **form_attribution("loan", payload.source_path, fallback=page),
                    "entry_url": safe_source_url(request.headers.get("referer")),
                    **(file_campaign(payload.campaign_attribution) if QUIDITY_PROGRAM in keys else {}),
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
        if payload.quidity_application is not None:
            ultraflex_documents.provision(db, intake)
        await db.flush()
        profile = await application_profiles.provision_profile_for_intake(db, intake)
        if ez_record is not None:
            ez_term_drafts.submitted(ez_record, response, intake.id)
        profile.funding_category = payload.program_key
        if payload.field_handoff_id:
            from app.dealer_os.field_desk_router import link_verified_visit

            linked = await link_verified_visit(db, payload.field_handoff_id, intake,
                email=payload.email, phone=payload.phone, program_key=payload.program_key)
            if payload.field_room_pin is not None:
                from app.services.field_room import prepare

                if not linked:
                    raise HTTPException(409, "Check your contact details with your representative before requesting a text.")
                await prepare(db, intake, payload.field_room_pin.get_secret_value())
        profile.program_selection_mode = "manual"
        profile.industry = (industry or "")[:80] or None
        profile.naics_code = payload.naics_code
        profile.naics_label = naics_codes().get(payload.naics_code)
        delivery = None
        if payload.quidity_application is not None:
            from app.services import business_ein

            await quidity_submissions.record_public_owners(db, profile, payload.quidity_application)
            await business_ein.record_application(db, profile, payload.quidity_application.business.tax_id.get_secret_value())
            delivery = await quidity_submissions.enqueue(
                db,
                profile,
                payload.quidity_application,
                source="public_fast_working_capital",
                audit={"locale": payload.locale, "ip": request_context.client_ip(request)},
                hold_for_review=getattr(get_settings(), "ultraflex_staged_enabled", False),
            )
            intake.intake_state = {**intake.intake_state, "quidity_submission_id": str(delivery.id)}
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
        from app.services.concierge.response import ingest

        await ingest(db, intake, kind="submission")
        await db.commit()
    except IntegrityError:
        await db.rollback()
        winner = await db.get(PublicUnderwritingIntake, intake_id)
        if winner is None:
            raise
        return await _receipt_with_submission(db, winner, fingerprint)
    if delivery is not None:
        try:
            await quidity_submissions.dispatch(delivery.id)
        except Exception:  # noqa: BLE001 - committed job is recovered by the durable drain
            logging.getLogger(__name__).warning(
                "Quidity delivery deferred submission_id=%s", delivery.id
            )
        # Dispatch owns another session; refresh only the safe metadata for this receipt.
        await db.refresh(delivery)
    return await _receipt_with_submission(db, intake, fingerprint)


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
        "requested_funding_program": funding_requests.requested_program_for_display(
            state.get("requested_funding_program") or {}
        ),
        "requested_funding_programs": funding_requests.requested_programs_for_display(intake),
        "small_business_loan_facts": state.get("small_business_loan_facts", {}),
    }
