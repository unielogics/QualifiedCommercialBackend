"""Opt-in tax services directory and staff-reviewed, consent-bound introductions.

No messaging, automatic document sharing, or file/beneficiary reassignment.
"""
import json

from fastapi import HTTPException
from sqlalchemy import select

from app.models.partner_workspace import PartnerFileLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.tax_partner_network import (
    TaxPartnerActionReceipt,
    TaxPartnerReferralCase,
    TaxPartnerReferralProfile,
)
from app.schemas.tax_partner_network import ReferralProfilePatch
from app.services import partner_workspace as workspace

PROFILE_FIELDS = tuple(key for key in ReferralProfilePatch.model_fields if key not in {"expected_version", "reason"})


def safe(value):
    return json.loads(json.dumps(value, default=str))


def eligibility_signature(row):
    return workspace.fingerprint({key: getattr(row, key) for key in (
        "service_states", "credentials", "professional_status_confirmed", "compensation_rules_confirmed", "independent_engagement_confirmed")})


def firm_compensation_eligible(row):
    return bool(row and row.compensation_eligible and row.compensation_review_signature == eligibility_signature(row)
        and all((row.professional_status_confirmed, row.compensation_rules_confirmed, row.independent_engagement_confirmed)))


def profile_read(row, company_id, *, can_edit=False):
    defaults = {"opted_in": False, "service_states": [], "service_cities": [], "service_zips": [], "specialties": [],
        "credentials": [], "availability": "unavailable", "professional_status_confirmed": False,
        "compensation_rules_confirmed": False, "independent_engagement_confirmed": False}
    return {"company_id": company_id, "version": row.record_version if row else 0,
        **{key: getattr(row, key) if row else value for key, value in defaults.items()},
        "review_status": row.review_status if row else "pending", "compensation_eligible": firm_compensation_eligible(row),
        "compensation_review_status": "approved" if firm_compensation_eligible(row) else "requires_review",
        "reviewed_at": row.reviewed_at if row else None, "can_edit": can_edit}


async def read_profile(db, user, company_id=None):
    identity = await workspace.firm_id(db, user, company_id)
    row = await db.get(TaxPartnerReferralProfile, identity, populate_existing=True)
    return profile_read(row, identity, can_edit=user.role in workspace.DESK or bool(user.referral_partner_company_admin))


async def save_profile(db, user, payload, company_id=None):
    identity = await workspace.firm_id(db, user, company_id)
    workspace.require_admin(user)
    await db.get(ReferralPartnerCompany, identity, with_for_update=True, populate_existing=True)
    row = await db.get(TaxPartnerReferralProfile, identity, with_for_update=True, populate_existing=True)
    if payload.expected_version != (row.record_version if row else 0):
        raise HTTPException(409, "Firm preferences changed. Reload before saving")
    before = profile_read(row, identity)
    changes = payload.model_dump(mode="json", exclude={"expected_version", "reason"})
    if payload.opted_in and (not payload.service_states or not payload.credentials or not payload.professional_status_confirmed or not payload.independent_engagement_confirmed):
        raise HTTPException(422, "Opt-in requires service jurisdictions, credentials and independent-engagement attestations")
    if row is None:
        row = TaxPartnerReferralProfile(company_id=identity, record_version=0, updated_at=workspace.now())
        db.add(row)
    eligibility_changed = any(before.get(key) != changes[key] for key in (
        "service_states", "credentials", "professional_status_confirmed", "compensation_rules_confirmed", "independent_engagement_confirmed"))
    for key, value in changes.items():
        setattr(row, key, value)
    row.record_version += 1
    row.updated_at = workspace.now()
    row.review_status = "pending"
    if eligibility_changed:
        row.compensation_eligible = False
        row.compensation_review_signature = None
    workspace.audit(db, identity, user, "tax_network.preferences_saved", identity, before=safe(before),
        after=safe({**profile_read(row, identity), "reason": payload.reason}))
    await db.flush()
    return profile_read(row, identity, can_edit=True)


async def review_profile(db, user, payload):
    workspace.require_desk(user)
    identity = await workspace.firm_id(db, user, payload.company_id)
    await db.get(ReferralPartnerCompany, identity, with_for_update=True, populate_existing=True)
    row = await db.get(TaxPartnerReferralProfile, identity, with_for_update=True, populate_existing=True)
    if not row or row.record_version != payload.expected_version:
        raise HTTPException(409, "Read the current firm preferences before review")
    if payload.decision == "approved" and not (row.credentials and row.professional_status_confirmed and row.independent_engagement_confirmed):
        raise HTTPException(422, "Review the firm's professional credentials and independent engagement attestation")
    if payload.compensation_eligible and (payload.decision != "approved" or not row.compensation_rules_confirmed):
        raise HTTPException(422, "Compensation eligibility needs a specific reviewed professional/jurisdiction attestation")
    before = profile_read(row, identity)
    row.review_status = payload.decision
    row.compensation_eligible = payload.compensation_eligible
    row.compensation_review_signature = eligibility_signature(row) if payload.compensation_eligible else None
    row.reviewed_at, row.reviewed_by_user_id = workspace.now(), user.id
    row.record_version += 1
    row.updated_at = workspace.now()
    workspace.audit(db, identity, user, "tax_network.firm_reviewed", identity, before=safe(before),
        after=safe({**profile_read(row, identity), "reason": payload.reason}))
    await db.flush()
    return profile_read(row, identity, can_edit=True)


async def directory(db, user, *, state=None, city=None, zip_code=None, specialty=None, availability=None, offset=0, limit=50):
    workspace.require_desk(user)
    rows = (await db.execute(select(TaxPartnerReferralProfile, ReferralPartnerCompany.name)
        .join(ReferralPartnerCompany, ReferralPartnerCompany.id == TaxPartnerReferralProfile.company_id)
        .where(TaxPartnerReferralProfile.opted_in.is_(True), TaxPartnerReferralProfile.review_status == "approved",
            TaxPartnerReferralProfile.availability.in_({"available", "limited"}))
        .order_by(ReferralPartnerCompany.name, TaxPartnerReferralProfile.company_id))).all()
    items = [{**profile_read(row, row.company_id), "company_name": name} for row, name in rows
        if (state is None or state in row.service_states) and (city is None or city.casefold() in {x.casefold() for x in row.service_cities})
        and (zip_code is None or zip_code in row.service_zips) and (specialty is None or specialty in row.specialties)
        and (availability is None or row.availability == availability)]
    return {"items": items[offset:offset + limit], "total": len(items), "offset": offset, "limit": limit}


async def _permission(db, case, *, lock=False):
    link = await db.get(PartnerFileLink, case.intake_id, populate_existing=True)
    intake = await db.get(Intake, case.intake_id, populate_existing=True)
    source_company = link.company_id if link else intake.referral_partner_company_id if intake else None
    if source_company is None and intake and intake.broker_id:
        from app.models.user import User
        owner = await db.get(User, intake.broker_id, populate_existing=True)
        source_company = getattr(owner, "referral_partner_company_id", None)
    source_company = source_company or case.target_company_id
    from app.services.tax_partner_applications import consent_eligibility
    # Exact target is part of the explicit client permission, not inferred from firm opt-in.
    return await consent_eligibility(db, intake_id=case.intake_id, company_id=source_company,
        purpose="referral", recipient_company_id=case.target_company_id, lock=lock)


async def _case_read(db, user, row):
    staff = user.role in workspace.DESK
    company = await db.get(ReferralPartnerCompany, row.target_company_id)
    permission = await _permission(db, row)
    share_contact = row.status in {"offered", "accepted"} and permission.get("eligible")
    intake = await db.get(Intake, row.intake_id, populate_existing=True) if staff or share_contact else None
    return {"id": row.id, "target_company_id": row.target_company_id, "target_company_name": company.name,
        "intake_id": row.intake_id if staff else None, "status": row.status, "reason_kind": row.reason_kind,
        "summary": row.summary if staff or permission.get("eligible") else "Client permission requires review", "service_state": row.service_state, "service_city": row.service_city,
        "service_zip": row.service_zip, "expected_version": row.record_version, "created_at": row.created_at,
        "updated_at": row.updated_at, "outcome": row.outcome,
        "permission_status": permission.get("status", "missing"), "can_respond": bool(share_contact and row.status == "offered"),
        "client_contact": {"name": intake.full_name, "email": intake.email, "phone": intake.phone} if intake and (staff or share_contact) else None}


async def cases(db, user, *, status=None, company_id=None, offset=0, limit=50):
    await workspace.require_workspace(db, user)
    stmt = select(TaxPartnerReferralCase).order_by(TaxPartnerReferralCase.updated_at.desc(), TaxPartnerReferralCase.id)
    if user.role not in workspace.DESK:
        workspace.require_admin(user)
        identity = await workspace.firm_id(db, user, company_id)
        stmt = stmt.where(TaxPartnerReferralCase.target_company_id == identity, TaxPartnerReferralCase.status != "draft")
    elif company_id:
        stmt = stmt.where(TaxPartnerReferralCase.target_company_id == company_id)
    if status:
        stmt = stmt.where(TaxPartnerReferralCase.status == status)
    from sqlalchemy import func
    total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = (await db.scalars(stmt.offset(offset).limit(limit).execution_options(populate_existing=True))).all()
    return {"items": [await _case_read(db, user, row) for row in rows], "total": total, "offset": offset, "limit": limit}


async def create_case(db, user, payload):
    workspace.require_desk(user)
    intake = await db.get(Intake, payload.intake_id, with_for_update=True, populate_existing=True)
    if not intake or not await workspace.allowed(db, intake, user):
        raise HTTPException(404, "Client file not found")
    digest = workspace.fingerprint(payload.model_dump(exclude={"idempotency_key"}))
    prior = await db.scalar(select(TaxPartnerReferralCase).where(TaxPartnerReferralCase.created_by_user_id == user.id,
        TaxPartnerReferralCase.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry key belongs to a different referral")
        return {**await _case_read(db, user, prior), "deduplicated": True}
    firm = await db.get(TaxPartnerReferralProfile, payload.target_company_id, populate_existing=True)
    if not firm or not firm.opted_in or firm.review_status != "approved" or firm.availability == "unavailable" or payload.service_state not in firm.service_states:
        raise HTTPException(409, "Choose an approved, available firm serving the client's jurisdiction")
    row = TaxPartnerReferralCase(**payload.model_dump(exclude={"idempotency_key"}), idempotency_key=payload.idempotency_key,
        status="draft", record_version=1, consent_snapshot={}, created_by_user_id=user.id,
        created_at=workspace.now(), updated_at=workspace.now(), request_fingerprint=digest)
    db.add(row)
    await db.flush()
    workspace.audit(db, row.target_company_id, user, "tax_referral.created", row.id,
        after={"intake_id": str(row.intake_id), "reason_kind": row.reason_kind, "status": "draft"})
    return await _case_read(db, user, row)


async def case_action(db, user, identity, payload, action):
    await workspace.require_workspace(db, user)
    if action == "offer":
        workspace.require_desk(user)
    elif user.role not in workspace.DESK:
        workspace.require_admin(user)
    candidate = await db.get(TaxPartnerReferralCase, identity)
    if not candidate or user.role not in workspace.DESK and (candidate.target_company_id != user.referral_partner_company_id or candidate.status == "draft"):
        raise HTTPException(404, "Referral case not found")
    # Same financial source lock order as consent review/revocation and earning.
    await workspace.lock_earnings_sources(db, candidate.intake_id)
    row = await db.get(TaxPartnerReferralCase, identity, with_for_update=True, populate_existing=True)
    if not row or user.role not in workspace.DESK and (row.target_company_id != user.referral_partner_company_id or row.status == "draft"):
        raise HTTPException(404, "Referral case not found")
    digest = workspace.fingerprint({"action": action, **payload.model_dump(exclude={"idempotency_key", "expected_version"})})
    prior = await db.scalar(select(TaxPartnerActionReceipt).where(TaxPartnerActionReceipt.target_id == identity,
        TaxPartnerActionReceipt.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry belongs to another referral action")
        return {**await _case_read(db, user, row), "deduplicated": True}
    if row.record_version != payload.expected_version:
        raise HTTPException(409, "Referral changed. Read the latest version before acting")
    permission = await _permission(db, row, lock=True)
    before = {"status": row.status, "version": row.record_version}
    if action in {"offer", "decision"} and not permission.get("eligible"):
        raise HTTPException(409, "Reviewed client permission naming this recipient is required before introduction or acceptance")
    if action == "offer":
        target = await db.get(TaxPartnerReferralProfile, row.target_company_id, populate_existing=True)
        if row.status != "draft" or not target or not target.opted_in or target.review_status != "approved" or target.availability == "unavailable" or row.service_state not in target.service_states:
            raise HTTPException(409, "Only an approved, available firm's reviewed draft can be introduced")
        row.status = "offered"
        row.consent_snapshot = json.loads(json.dumps(permission, default=str))
    elif action == "decision":
        if row.status != "offered":
            raise HTTPException(409, "Respond to a current offered introduction")
        row.status = payload.decision
    else:
        if row.status not in {"draft", "offered", "accepted"} or row.status != "accepted" and payload.outcome != "withdrawn":
            raise HTTPException(409, "Record an outcome for an accepted referral or explicitly withdraw the introduction")
        row.status = "withdrawn" if payload.outcome == "withdrawn" else "completed"
        row.outcome = payload.outcome
    row.record_version += 1
    row.updated_at = workspace.now()
    db.add(TaxPartnerActionReceipt(target_id=row.id, idempotency_key=payload.idempotency_key,
        request_fingerprint=digest, result={"status": row.status, "version": row.record_version}, created_at=workspace.now()))
    workspace.audit(db, row.target_company_id, user, "tax_referral." + action, row.id, before=before,
        after={"status": row.status, "version": row.record_version, "reason": payload.reason, "outcome": row.outcome})
    await db.flush()
    return {**await _case_read(db, user, row), "deduplicated": False}
