"""Public working capital review and the underwriting desk's internal review queue."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.db import get_db
from app.deps import require_role
from app.enums import Role
from app.models.activity import Activity
from app.models.ai_playbook import AICollectionRequirement
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.funding_program import FundingProgramCatalog
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.working_capital_review import WorkingCapitalReview
from app.schemas.quidity_review import (
    FromProfile,
    PricingRequest,
    ReviewFacts,
    ReviewRequest,
    Verification,
)
from app.schemas.quidity_submission import SafeValidationRoute
from app.services import (
    application_profiles,
    application_programs,
    quidity_published_screen,
)
from app.services import quidity_working_capital as policy
from app.services.application_pages import page_fields
from app.services.merchant_activities import find_activity
from app.services.pipeline_intake import working_intake
from app.services.working_capital_alerts import deliver_receipt, queue_receipt

PROGRAM = "quidity_working_capital"
DATA = Path(__file__).resolve().parents[1] / "data"
Db = Annotated[AsyncSession, Depends(get_db)]
Officer = Annotated[User, Depends(require_role(Role.SUPER_ADMIN, Role.LOAN_EXEC))]
_STARTS: dict[str, float] = {}


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


public = APIRouter(
    prefix="/public/working-capital", tags=["working-capital"], dependencies=[Depends(no_store)],
    route_class=SafeValidationRoute,
)
admin = APIRouter(
    prefix="/admin/working-capital", tags=["working-capital"], dependencies=[Depends(no_store)]
)


@lru_cache(maxsize=1)
def naics_codes():
    with (DATA / "naics_2022.csv").open(encoding="utf-8-sig", newline="") as stream:
        return {
            row["code"]: row["label"]
            for row in csv.DictReader(stream)
            if row["level"] == "6"
            and len(row["code"]) == 6
            and "census_2022" in row["source"].split(",")
        }


@public.get("/naics")
def naics_search(q: Annotated[str, Query(min_length=1, max_length=100)]):
    query = q.strip().casefold()
    if not query:
        return []
    return [
        {"code": code, "label": label}
        for code, label in naics_codes().items()
        if code.startswith(query) or query in label.casefold()
    ][:60]


async def applicable_policy(db, user, profile_id=None):
    if profile_id is None:
        published = await quidity_published_screen.load_published_policy(db)
    else:
        await application_profiles.load_profile(db, profile_id, user)
        policies = await quidity_published_screen.policies_for_profiles(db, [profile_id])
        published = policies.get(profile_id)
    if not published or not published.metadata:
        raise HTTPException(404, "No published working capital guidance is available.")
    return published


def public_directory(published, section):
    # Independently authored public selections. The private directory is never
    # a default source, even when a public selection has no rows.
    rules = (published.playbook.rules or {}) if published else {}
    projection = rules.get("public_working_capital")
    source = projection.get(section) if isinstance(projection, dict) else None
    if not isinstance(source, dict):
        source = {}
    edition = source.get("naicsEdition", "2022")
    processing = section == "processing_industries"
    key = "industries" if processing else "preferred"
    fields = (
        ("id", "group", "label", "labelEs", "sic")
        if processing
        else ("sic", "label", "labelEs", "group", "groupEs")
    )
    result = {
        "naicsEdition": edition,
        key: [
            {
                **{field: row[field] for field in fields if field in row},
                "naics": [
                    {k: item[k] for k in ("code", "label", "labelEs") if k in item}
                    for item in row.get("naics", [])
                ],
            }
            for row in source.get(key, [])
        ],
    }
    if processing:
        result["groups"] = [
            {k: row[k] for k in ("id", "label", "labelEs") if k in row}
            for row in source.get("groups", [])
        ]
    return result


@admin.get("/industries")
async def staff_processing_industries(db: Db, user: Officer, profile_id: UUID | None = None):
    published = await applicable_policy(db, user, profile_id)
    return published.metadata["processing_industries"]


@admin.get("/financing-industries")
async def staff_financing_industries(db: Db, user: Officer, profile_id: UUID | None = None):
    published = await applicable_policy(db, user, profile_id)
    financing = published.metadata["financing_industries"]
    return {**financing, "manualActivityFlags": [row["id"] for row in financing["restrictions"]]}


@public.get("/industries")
async def processing_industries(db: Db):
    return public_directory(
        await quidity_published_screen.load_published_policy(db), "processing_industries"
    )


@public.get("/financing-industries")
async def financing_industries(db: Db):
    return public_directory(
        await quidity_published_screen.load_published_policy(db), "financing_industries"
    )


def audit(db, row, action, actor=None, **detail):
    db.add(
        Activity(
            actor_id=actor.id if actor else None,
            actor_label="underwriting" if actor else "website",
            kind=f"working_capital.{action}",
            summary=f"Working capital review {action.replace('_', ' ')}",
            payload={"review_id": str(row.id), **detail},
        )
    )


def received(row, fingerprint):
    if row.request_hash != fingerprint:
        raise HTTPException(409, "The request has changed. Start a new review.")
    message = (
        "Un analista de QC verificará la actividad de su negocio y los datos de su solicitud."
        if row.applicant_data.get("locale") == "es"
        else "A QC reviewer will confirm your business activity and the details of your request."
    )
    return {"reference": row.id, "status": "received", "screen": "review", "reasons": [message]}


@public.post("/reviews", status_code=201)
async def receive(payload: ReviewRequest, request: Request, db: Db, background_tasks: BackgroundTasks = None):
    data = payload.model_dump(mode="json", exclude={"idempotency_key", "source_path"})
    fingerprint = hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    review_id = uuid5(
        NAMESPACE_URL,
        f"https://qualifiedcommercial.com/working-capital/reviews/{payload.idempotency_key}",
    )
    existing = await db.get(WorkingCapitalReview, review_id)
    if existing:
        return received(existing, fingerprint)
    published = await quidity_published_screen.load_published_policy(db)
    if not published and await quidity_published_screen.intake_closed_without_policy(db):
        raise HTTPException(503, "This program is currently unavailable.")
    public_rules = (published.playbook.rules or {}) if published else {}
    public_options = public_rules.get("public_working_capital") or {}
    validate_industry(
        data,
        public_directory(published, "processing_industries"),
        flag_ids=set(public_options.get("activity_flags") or []),
    )
    from app.routers.dealer_ai_intake import _throttle_or_429

    _throttle_or_429(
        _STARTS,
        request_context.client_ip(request) or "unknown",
        2,
        "Please wait before starting another review.",
    )
    applicant = {
        key: val for key, val in data.items() if key not in {"email_consent", "sms_consent"}
    }
    consent = {
        "email": payload.email_consent,
        "sms": payload.sms_consent,
        "consent_at": datetime.now(UTC).isoformat(),
        "disclosure": "working-capital-contact-v1",
    }
    client = Client(
        name=payload.full_name,
        email=str(payload.email),
        phone=payload.phone,
        referral_source=PROGRAM,
    )
    bucket = Bucket(
        name=payload.business_name,
        client_name=payload.full_name,
        bucket_type="business_capital_referral",
        status="collecting_documents",
        purpose="Working capital review",
    )
    db.add_all([client, bucket])
    await db.flush()
    intake = working_intake(applicant, client.id, bucket.id, path=payload.source_path)
    db.add(intake)
    await db.flush()
    profile = ApplicationProfile(
        intake_id=intake.id,
        client_id=client.id,
        primary_bucket_id=bucket.id,
        vertical="main_street",
        funding_category=PROGRAM,
        industry=(payload.industry_description or "")[:80] or None,
        naics_code=payload.naics_code,
        naics_label=naics_codes().get(payload.naics_code),
        communication_locale=payload.locale,
        is_draft=True,
    )
    db.add(profile)
    await db.flush()
    from app.services.fee_pricing_policy import seed_default_origination
    seed_default_origination(profile)
    screening = quidity_published_screen.screen_from_policy(published, applicant)
    row = WorkingCapitalReview(
        id=review_id,
        profile_id=profile.id,
        request_hash=fingerprint,
        applicant_data=applicant,
        consent=consent,
        screening=screening,
        initial_screening=screening,
        verification={},
        revision=0,
        status="received",
    )
    db.add(row)
    audit(db, row, "received")
    alert_id = queue_receipt(db, row)
    try:
        from app.services.pipeline_follow_up import enroll

        await enroll(db, intake.id, intake.email)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        winner = await db.get(WorkingCapitalReview, review_id)
        if winner is None:
            raise
        return received(winner, fingerprint)
    if background_tasks is not None:
        background_tasks.add_task(deliver_receipt, alert_id)
    return received(row, fingerprint)


def validate_industry(facts, processing, flag_ids):
    if facts.get("naics_code") and facts["naics_code"] not in naics_codes():
        raise HTTPException(422, "Choose a valid six-digit 2022 NAICS activity.")
    industry_id = facts.get("industry_id")
    activity = find_activity(industry_id, processing["industries"])
    if industry_id not in (None, "other") and not activity:
        raise HTTPException(422, "Choose a listed processing activity or Other.")
    if set(facts.get("business_activity_flags") or []) - flag_ids:
        raise HTTPException(422, "Choose activities from the applicable program version.")


def review_blockers(facts, screening):
    blockers = list(screening["reasons"]) if screening["screen"] != "potential_fit" else []
    checks = {
        "industry_description": "Confirm the business's principal activity.",
        "sic_code": "Verify its four-digit SIC.",
        "guarantor_ownership_pct": "Verify ownership covered by the proposed guarantor(s) against the program guide.",
        "guarantor_count": "Verify how many guarantors will sign.",
        "competitor_payoff_positions": "Verify the number of competitor payoff positions.",
        "net_proceeds_pct": "Verify the percentage of proceeds the merchant will receive.",
    }
    blockers.extend(message for key, message in checks.items() if facts.get(key) in (None, ""))
    return list(dict.fromkeys(blockers))


def queue_item(row, published):
    verification = row.verification or {}
    facts = row.applicant_data | verification.get("facts", {})
    last_version = row.screening.get("criteria_version")
    if published and last_version != published.playbook.version:
        facts.pop("industry_review_verified", None)
    current = quidity_published_screen.screen_from_policy(published, facts)
    changed = current.get("criteria_version") != last_version
    blockers = review_blockers(facts, current)
    display_status = row.status
    if row.status == "ready_for_underwriting" and (changed or blockers):
        display_status = "needs_information"
        if changed:
            blockers.append("Record an updated staff review against the current program criteria.")
    return {
        **facts,
        "id": row.id,
        "profile_id": row.profile_id,
        "program_key": PROGRAM,
        **current,
        "review_status": display_status,
        "status": display_status,
        "disposition": row.status,
        "verified_at": verification.get("verified_at"),
        "verification_note": verification.get("note"),
        "verification": verification,
        "revision": row.revision,
        "review_blockers": blockers,
        "last_reviewed_criteria_version": row.screening.get("criteria_version"),
        "criteria_changed_since_review": changed,
        "industry_intelligence": policy.industry_intelligence(facts, published.metadata)
        if published and published.metadata
        else None,
        "created_at": row.created_at,
        "consent_at": row.consent.get("consent_at"),
        "email_consent": row.consent.get("email"),
        "sms_consent": row.consent.get("sms"),
    }


@admin.get("/reviews")
async def queue(
    db: Db,
    user: Officer,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
):
    from app.dealer_os.models import DealerBusiness

    query = select(WorkingCapitalReview).join(
        ApplicationProfile, ApplicationProfile.id == WorkingCapitalReview.profile_id
    )
    if user.role != Role.SUPER_ADMIN:
        query = query.where(
            ~select(DealerBusiness.id)
            .where(
                DealerBusiness.id == ApplicationProfile.dealer_id,
                DealerBusiness.is_training.is_(True),
            )
            .exists()
        )
    rows = list(
        await db.scalars(
            query.order_by(WorkingCapitalReview.created_at.desc(), WorkingCapitalReview.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
    )
    policies = await quidity_published_screen.policies_for_profiles(
        db, [row.profile_id for row in rows[:limit]]
    )
    return {
        "items": [queue_item(row, policies.get(row.profile_id)) for row in rows[:limit]],
        "has_more": len(rows) > limit,
    }


async def review_detail(db, row, published, profile):
    intake_id = getattr(profile, "intake_id", None)
    intake = await db.get(PublicUnderwritingIntake, intake_id) if isinstance(intake_id, UUID) else None
    return {**queue_item(row, published), "intake_id": getattr(intake, "id", None), **page_fields(intake)}


@admin.post("/reviews/from-profile")
async def from_profile(payload: FromProfile, db: Db, user: Officer):
    profile = await application_profiles.load_profile(db, payload.profile_id, user)
    # This profile is the canonical identity for all simultaneous openings of its review.
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    existing = await db.scalar(
        select(WorkingCapitalReview).where(WorkingCapitalReview.profile_id == profile.id)
    )
    policies = await quidity_published_screen.policies_for_profiles(db, [profile.id])
    published = policies.get(profile.id)
    if existing:
        return await review_detail(db, existing, published, profile)
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    bucket = await db.get(Bucket, profile.primary_bucket_id) if profile.primary_bucket_id else None
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    facts = {
        "full_name": getattr(intake, "full_name", None) or getattr(client, "name", None),
        "business_name": getattr(intake, "business_name", None) or getattr(bucket, "name", None),
        "email": getattr(intake, "email", None) or getattr(client, "email", None),
        "phone": getattr(intake, "phone", None) or getattr(client, "phone", None),
        "locale": profile.communication_locale,
        "industry_description": profile.custom_industry or profile.industry,
        "naics_code": profile.naics_code if profile.naics_code in naics_codes() else None,
    }
    # The rest remain missing until corroborated on this specific file.
    context = await application_programs.profile_fit_context(db, profile)
    for source, target in (
        ("annual_revenue", "annual_revenue"),
        ("credit_score", "credit_score"),
        ("requested_amount", "requested_amount"),
    ):
        provenance = (context.get("fact_sources") or {}).get(source) or {}
        value = context.get(source)
        if provenance.get("verification_status") == "verified" and value is not None:
            facts[target] = float(value)
    initial = quidity_published_screen.screen_from_policy(published, facts)
    if not published and await quidity_published_screen.intake_closed_without_policy(db):
        raise HTTPException(409, "This program is currently unavailable.")
    review_id = uuid5(NAMESPACE_URL, f"working-capital:profile:{profile.id}")
    row = WorkingCapitalReview(
        id=review_id,
        profile_id=profile.id,
        request_hash=hashlib.sha256(str(review_id).encode()).hexdigest(),
        applicant_data=facts,
        consent={},
        initial_screening=initial,
        screening=initial,
        verification={},
        revision=0,
        status="received",
    )
    db.add(row)
    audit(db, row, "opened_from_file", user)
    await db.commit()
    return await review_detail(db, row, published, profile)


@admin.get("/reviews/{review_id}")
async def get_review(review_id: UUID, db: Db, user: Officer):
    row = await db.get(WorkingCapitalReview, review_id)
    if row is None or row.profile_id is None:
        raise HTTPException(404, "Review request not found.")
    profile = await application_profiles.load_profile(db, row.profile_id, user)
    policies = await quidity_published_screen.policies_for_profiles(db, [row.profile_id])
    return await review_detail(db, row, policies.get(row.profile_id), profile)


@admin.patch("/reviews/{review_id}/verification")
async def verify(review_id: UUID, payload: Verification, db: Db, user: Officer):
    row = await db.scalar(
        select(WorkingCapitalReview).where(WorkingCapitalReview.id == review_id).with_for_update()
    )
    if row is None or row.profile_id is None:
        raise HTTPException(404, "Review request not found.")
    profile = await application_profiles.load_profile(db, row.profile_id, user)
    prior = row.verification or {}
    patch = payload.facts.model_dump(mode="json", exclude_unset=True)
    approved = {**prior.get("facts", {}), **patch}
    policies = await quidity_published_screen.policies_for_profiles(db, [row.profile_id])
    published = policies.get(row.profile_id)
    metadata = published.metadata if published else None
    changed_criteria = row.screening.get("criteria_version") != (published.playbook.version if published else None)
    # An activity correction removes any previous exception resolution until explicitly reviewed again.
    changed_industry = any(
        key in patch and patch[key] != (row.applicant_data | prior.get("facts", {})).get(key)
        for key in (
            "sic_code",
            "naics_code",
            "industry_description",
            "business_activity_flags",
            "average_monthly_nsfs",
            "negative_days",
        )
    )
    if (
        changed_criteria
        or changed_industry
        or ("exception_reviewed" in payload.model_fields_set and not payload.exception_reviewed)
    ):
        approved.pop("industry_review_verified", None)
    if payload.exception_reviewed:
        approved["industry_review_verified"] = True
    combined = row.applicant_data | approved
    if payload.exception_reviewed and not (
        combined.get("sic_code") and combined.get("industry_description")
    ):
        raise HTTPException(
            422, "Record the SIC and actual business activity before resolving an industry review."
        )
    validate_industry(
        combined,
        metadata["processing_industries"] if metadata else {"industries": []},
        flag_ids={
            rule["id"] for rule in metadata["financing_industries"]["restrictions"]
        } if metadata else set(row.applicant_data.get("business_activity_flags") or []),
    )
    current = quidity_published_screen.screen_from_policy(published, combined)
    if current.get("criteria_version") is None and (
        payload.exception_reviewed or payload.disposition != "needs_information"
    ):
        raise HTTPException(409, "Publish criteria before recording an eligibility decision.")
    blockers = review_blockers(combined, current)
    if payload.disposition == "ready_for_underwriting" and blockers:
        raise HTTPException(422, " ".join(blockers))
    if payload.disposition == "ready_for_underwriting":
        # Staff have now checked the displayed facts against the file.
        approved = {
            key: value
            for key, value in combined.items()
            if value is not None
            and (key in ReviewFacts.model_fields or key == "industry_review_verified")
        }
    if (
        prior.get("facts") == approved
        and prior.get("note") == payload.note
        and row.status == payload.disposition
        and row.screening.get("criteria_version") == current["criteria_version"]
    ):
        return await review_detail(db, row, published, profile)
    if row.revision != payload.expected_revision:
        raise HTTPException(409, "Another reviewer changed this review. Refresh before saving.")
    previous_status = row.status
    row.revision += 1
    row.verification = {
        "facts": approved,
        "note": payload.note,
        "verified_at": datetime.now(UTC).isoformat(),
        "verified_by": str(user.id),
    }
    row.screening = current
    row.status = payload.disposition
    audit(
        db,
        row,
        "reviewed",
        user,
        previous_status=previous_status,
        disposition=row.status,
        revision=row.revision,
        criteria_version=current["criteria_version"],
        verified_fields=sorted(approved),
        review_note=payload.note,
    )
    await db.commit()
    return await review_detail(db, row, published, profile)


@admin.get("/program-guide")
async def program_guide(db: Db, user: Officer, profile_id: UUID | None = None):
    from app.services import funding_programs, quidity_staff_guide

    published = await applicable_policy(db, user, profile_id)
    playbook = published.playbook
    program_id = playbook.funding_program_id
    name = await db.scalar(
        select(FundingProgramCatalog.name).where(FundingProgramCatalog.id == program_id)
    )
    requirements = list(
        await db.scalars(
            select(AICollectionRequirement)
            .where(AICollectionRequirement.playbook_id == playbook.id)
            .order_by(AICollectionRequirement.display_order, AICollectionRequirement.id)
        )
    )
    by_program = await funding_programs.commercial_terms_by_program(
        db, [program_id], include_drafts=False
    )
    terms = (by_program.get(program_id) or [None])[0]
    return quidity_staff_guide.guide(playbook, requirements, terms, name, published.metadata)


@admin.post("/pricing-quote")
async def quote(payload: PricingRequest, user: Officer, db: Db, profile_id: UUID | None = None):
    from app.services import funding_programs, quidity_staff_guide

    published = await applicable_policy(db, user, profile_id)
    program_id = published.playbook.funding_program_id
    by_program = await funding_programs.commercial_terms_by_program(
        db, [program_id], include_drafts=False
    )
    terms = (by_program.get(program_id) or [None])[0]
    if not quidity_staff_guide.supports_source_pricing(terms, published.metadata):
        raise HTTPException(409, "The current published terms require individual pricing review.")
    try:
        return policy.pricing_quote(**payload.model_dump(), metadata=published.metadata)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
