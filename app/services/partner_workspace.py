"""Referral firm operations. No provider payments, implicit consent or QC fee writes."""
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.orm import selectinload

from app.enums import ContractSubjectType, ContractType, Role
from app.models.bucket import Bucket, BucketFile
from app.models.contract_agreement import ContractAgreement
from app.models.funding_program import FundingProgramCatalog
from app.models.partner_workspace import (
    PartnerCollectionBinding,
    PartnerCompensationAgreement,
    PartnerFileCompensationVersion,
    PartnerFileLink,
    PartnerFirmVault,
    PartnerLedgerEntry,
    PartnerPayable,
    PartnerProspect,
    PartnerWorkspaceAudit,
)
from app.models.professional_partner_application import (
    ACCOUNTING_FIRM_TYPES,
    BROKERAGE_FIRM_TYPES,
    ProfessionalPartnerApplication,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.referral_partner_company import KIND_REFERRAL_PARTNER, ReferralPartnerCompany
from app.models.user import User
from app.schemas.partner_workspace import LeadRead, ProspectRead
from app.services import dealer_partner_access, funding_requests
from app.services.accounting_firm_agreements import (
    approved_firm_owner_application,
    signed_company_agreement,
)

DESK = {Role.SUPER_ADMIN, Role.LOAN_EXEC}
PARTNERS = dealer_partner_access.REFERRAL_INTAKE_ROLES


def now():
    return datetime.now(UTC)


def today():
    return now().astimezone(ZoneInfo("America/New_York")).date()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def live(user):
    return getattr(user, "deleted_at", None) is None and getattr(user, "account_status", "active") == "active"


def require_desk(user):
    if user.role not in DESK or not live(user):
        raise HTTPException(403, "QC staff must approve compensation and record settlements")


def intake_scope(user):
    """SQL visibility for callers which already enforced active standing.

    An immutable firm link wins over mutable owner/company pointers. Legacy
    files resolve only recorded owner/company links, never names or contacts.
    """
    if not live(user):
        return false()
    if user.role in DESK:
        return true()
    if user.role not in PARTNERS:
        return false()
    company = getattr(user, "referral_partner_company_id", None)
    linked = select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == Intake.id).exists()
    if company is None:
        return and_(~linked, Intake.referral_partner_company_id.is_(None), Intake.broker_id == user.id)
    same_legacy_company = or_(Intake.referral_partner_company_id == company,
        and_(Intake.referral_partner_company_id.is_(None), select(User.id).where(
            User.id == Intake.broker_id, User.referral_partner_company_id == company).exists()))
    admin = bool(getattr(user, "referral_partner_company_admin", False))
    access = true() if admin else or_(PartnerFileLink.assigned_user_id == user.id,
        PartnerFileLink.collaborator_ids.contains([str(user.id)]))
    assigned = select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == Intake.id,
        PartnerFileLink.company_id == company, access).exists()
    return or_(assigned, and_(~linked, same_legacy_company, true() if admin else Intake.broker_id == user.id))


def campaign_intake_scope():
    firms = select(PartnerCompensationAgreement.company_id).where(PartnerCompensationAgreement.campaign_key == "tax-season-2027")
    linked = select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == Intake.id).exists()
    return or_(select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == Intake.id,
        PartnerFileLink.company_id.in_(firms)).exists(), and_(~linked, or_(Intake.referral_partner_company_id.in_(firms),
            and_(Intake.referral_partner_company_id.is_(None), select(User.id).where(User.id == Intake.broker_id,
                User.referral_partner_company_id.in_(firms)).exists()))))


async def allowed(db, intake, user):
    if user.role in DESK:
        return live(user)
    try:
        await dealer_partner_access.require_dealer_partner_standing(db, user)
    except HTTPException:
        return False
    return bool(await db.scalar(select(Intake.id).where(Intake.id == intake.id, intake_scope(user))))


async def require_workspace(db, user):
    if user.role in DESK:
        if not live(user):
            raise HTTPException(403, "Active account required")
        return None
    await dealer_partner_access.require_dealer_partner_standing(db, user)
    company_id = getattr(user, "referral_partner_company_id", None)
    company = await db.get(ReferralPartnerCompany, company_id) if company_id else None
    if not company or company.kind != KIND_REFERRAL_PARTNER:
        raise HTTPException(403, "Approved referral firm membership is required")
    # Existing BROKER standing remains compatible outside this new workspace.
    # Firm administration and earnings require the same two actual agreements.
    if user.role == Role.BROKER:
        individual = await db.scalar(select(ContractAgreement.id).where(
            ContractAgreement.contract_type == ContractType.PLATFORM_ACCESS,
            ContractAgreement.subject_type == ContractSubjectType.USER,
            ContractAgreement.subject_id == user.id,
            ContractAgreement.signed_at.is_not(None),
        ).limit(1))
        application = await approved_firm_owner_application(db, company.id)
        if not individual or not await signed_company_agreement(db, company.id, application):
            raise HTTPException(403, "Complete the firm and individual partner agreements")
    return company


async def portal_type(db, company_id) -> Literal["accountant", "broker", "partner"]:
    """Resolve branding for a firm already authorized by require_workspace."""
    application = ProfessionalPartnerApplication
    firm_type = await db.scalar(
        select(application.firm_type)
        .where(application.promoted_company_id == company_id, application.status == "approved")
        .order_by(func.coalesce(application.reviewed_at, application.created_at).desc(), application.id.desc())
        .limit(1)
    )
    if firm_type in ACCOUNTING_FIRM_TYPES:
        return "accountant"
    if firm_type in BROKERAGE_FIRM_TYPES:
        return "broker"
    if firm_type is not None:
        return "partner"

    signed_platform_access = select(ContractAgreement.id).where(
        ContractAgreement.contract_type == ContractType.PLATFORM_ACCESS,
        ContractAgreement.subject_type == ContractSubjectType.USER,
        ContractAgreement.subject_id == User.id,
        ContractAgreement.signed_at.is_not(None),
    ).exists()
    broker_admin = await db.scalar(
        select(User.id).where(
            User.referral_partner_company_id == company_id,
            User.referral_partner_company_admin.is_(True),
            User.role == Role.BROKER,
            User.account_status == "active",
            User.deleted_at.is_(None),
            signed_platform_access,
        ).limit(1)
    )
    return "broker" if broker_admin is not None else "partner"


async def firm_id(db, user, requested=None):
    company = await require_workspace(db, user)
    if user.role in DESK:
        if requested is None:
            raise HTTPException(422, "Choose a referral firm")
        company = await db.get(ReferralPartnerCompany, requested)
        if not company or company.kind != KIND_REFERRAL_PARTNER:
            raise HTTPException(404, "Referral firm not found")
    elif requested is not None and requested != company.id:
        raise HTTPException(404, "Referral firm not found")
    return company.id


def require_admin(user):
    if user.role not in DESK and not getattr(user, "referral_partner_company_admin", False):
        raise HTTPException(403, "Firm administrator access required")


def audit(db, company_id, user, action, target, before=None, after=None):
    db.add(PartnerWorkspaceAudit(company_id=company_id, actor_user_id=user.id, action=action,
        target_id=target, before=before or {}, after=after or {}, created_at=now()))


async def member(db, company_id, identity):
    value = await db.get(User, identity)
    if not value or value.referral_partner_company_id != company_id or value.role not in PARTNERS or not live(value):
        raise HTTPException(422, "Choose an active member of this firm")
    return value


async def file_link(db, intake, user, *, create=False):
    row = await db.get(PartnerFileLink, intake.id)
    if row or not create:
        return row
    owner = await db.get(User, intake.broker_id) if intake.broker_id else None
    company_id = intake.referral_partner_company_id or getattr(owner, "referral_partner_company_id", None)
    if not company_id:
        raise HTTPException(409, "QC must assign this file to a referral firm before editing it")
    row = PartnerFileLink(intake_id=intake.id, company_id=company_id, origin_company_id=company_id,
        origin_user_id=intake.source_user_id or intake.broker_id, origin_kind="legacy_adopted",
        assigned_user_id=intake.broker_id, collaborator_ids=[], record_version=1)
    db.add(row)
    await db.flush()
    audit(db, company_id, user, "file.origin_preserved", intake.id, after={"origin_company_id": str(company_id),
        "origin_user_id": str(row.origin_user_id) if row.origin_user_id else None})
    return row


async def register_created_file(db, intake, user):
    """Call inside the validated creation transaction, never from a GET."""
    if user.role not in PARTNERS or not getattr(user, "referral_partner_company_id", None):
        return None
    row = await db.get(PartnerFileLink, intake.id)
    if row:
        return row
    row = PartnerFileLink(intake_id=intake.id, company_id=user.referral_partner_company_id,
        origin_company_id=user.referral_partner_company_id, origin_user_id=user.id,
        assigned_user_id=user.id, collaborator_ids=[], origin_kind="partner_created", record_version=1)
    db.add(row)
    await db.flush()
    return row


async def sync_assignment(db, intake, actor):
    """Existing desk reassignment paths retain immutable origin and firm scope."""
    row = await db.get(PartnerFileLink, intake.id)
    if row is None:
        row = await preserve_assignment_origin(db, intake, actor)
        return row
    if intake.broker_id:
        await member(db, row.company_id, intake.broker_id)
    if row.assigned_user_id != intake.broker_id:
        row.assigned_user_id = intake.broker_id
        row.record_version += 1
        audit(db, row.company_id, actor, "file.assignee_synchronized", intake.id,
            after={"assigned_user_id": str(intake.broker_id) if intake.broker_id else None})
    return row


async def preserve_assignment_origin(db, intake, actor):
    """Preserve a real firm origin without inventing one for legacy brokers."""
    row = await db.get(PartnerFileLink, intake.id)
    if row is not None:
        return row
    owner = await db.get(User, intake.broker_id) if intake.broker_id else None
    company_id = intake.referral_partner_company_id or getattr(owner, "referral_partner_company_id", None)
    if company_id is None:
        return None
    return await file_link(db, intake, actor, create=True)


def lead_read(intake, link, profile, names):
    from app.services.intake_lifecycle import intake_workspace_state
    state, reason = intake_workspace_state(bucket_archived_at=intake.bucket.archived_at,
        intake_status=intake.status, outcome_status=intake.outcome_status,
        foreclosure_status=intake.foreclosure_rescue_status,
        underwriting_status=getattr(profile, "underwriting_status", None))
    status = getattr(profile, "underwriting_status", None) or intake.status
    archived = bool((link and link.archived_at) or state == "archived")
    if archived:
        status = "archived"
    elif status == "closed_won" or intake.foreclosure_rescue_status == "funded":
        status = "funded"
    elif state == "closed":
        status = "denied" if reason in {"denied", "disqualified", "declined"} else "closed"
    elif status != "approved":
        status = "active"
    company_id = link.company_id if link else intake.referral_partner_company_id or names.get(("company", intake.broker_id))
    return LeadRead(id=intake.id, intake_id=intake.id, bucket_id=intake.bucket_id,
        profile_id=profile.id if profile else None, client_id=intake.client_id, company_id=company_id,
        origin_company_id=link.origin_company_id if link else company_id,
        origin_user_id=link.origin_user_id if link else intake.source_user_id or intake.broker_id,
        assigned_user_id=link.assigned_user_id if link else intake.broker_id,
        assignee_name=names.get(link.assigned_user_id if link else intake.broker_id),
        collaborator_ids=link.collaborator_ids if link else [], contact_name=intake.full_name,
        full_name=intake.full_name, business_name=intake.business_name, email=intake.email, phone=intake.phone,
        program_keys=[item.get("program_key") or item.get("key") for item in funding_requests.requested_programs(intake) if item.get("program_key") or item.get("key")],
        status=status, follow_up_on=link.follow_up_on if link else None, archived=archived,
        expected_version=link.record_version if link else 1, created_at=intake.created_at, updated_at=intake.updated_at)


async def leads(db, user, *, q=None, status="all", assignee_id=None, program_key=None, follow_up=None, sort="updated", offset=0, limit=50):
    await require_workspace(db, user)
    rows = list((await db.scalars(select(Intake).where(intake_scope(user)).options(selectinload(Intake.bucket))
        .order_by(Intake.updated_at.desc(), Intake.id))).all())
    ids = [row.id for row in rows]
    links = {row.intake_id: row for row in (await db.scalars(select(PartnerFileLink).where(PartnerFileLink.intake_id.in_(ids)))).all()} if ids else {}
    from app.services.file_economics_projection import intake_owners
    profiles = await intake_owners(db, rows)
    user_ids = {row.broker_id for row in rows} | {row.assigned_user_id for row in links.values()}
    people = (await db.scalars(select(User).where(User.id.in_(user_ids - {None})))).all() if user_ids - {None} else []
    names = {row.id: row.name for row in people}
    names.update({("company", row.id): row.referral_partner_company_id for row in people})
    rows = [row for row in rows if row.id in links or row.referral_partner_company_id or names.get(("company", row.broker_id))]
    result = [lead_read(row, links.get(row.id), profiles.get(row.id), names) for row in rows]
    needle = (q or "").casefold().strip()
    result = [row for row in result if (not needle or needle in " ".join(str(value or "") for value in
        (row.business_name, row.contact_name, row.email, row.phone)).casefold()) and (status == "all" or row.status == status)
        and (assignee_id is None or row.assigned_user_id == assignee_id) and (not program_key or program_key in row.program_keys)
        and (not follow_up or follow_up == "none" and row.follow_up_on is None
            or follow_up == "due" and row.follow_up_on is not None and row.follow_up_on <= today()
            or follow_up == "upcoming" and row.follow_up_on is not None and row.follow_up_on > today())]
    if sort == "follow_up":
        result.sort(key=lambda row: (row.follow_up_on is None, row.follow_up_on or date.max, str(row.id)))
    return {"items": result[offset:offset + limit], "total": len(result), "offset": offset, "limit": limit}


async def patch_lead(db, user, identity, payload):
    await require_workspace(db, user)
    candidate = await db.scalar(select(Intake).where(Intake.id == identity, intake_scope(user)))
    if not candidate:
        raise HTTPException(404, "Referral file not found")
    profile = None
    if payload.model_fields_set & {"contact_name", "business_name", "email", "phone"}:
        from app.services.file_economics_projection import intake_owners
        from app.services.financial_workspace import lock_financial_profile
        profile = (await intake_owners(db, [candidate])).get(identity)
        if profile:
            await lock_financial_profile(db, profile)
    intake = await db.scalar(select(Intake).where(Intake.id == identity, intake_scope(user)).with_for_update().execution_options(populate_existing=True))
    if not intake:
        raise HTTPException(404, "Referral file not found")
    link = await file_link(db, intake, user, create=True)
    if payload.expected_version != link.record_version:
        raise HTTPException(409, "The file changed. Reload before saving your corrections")
    values = payload.model_dump(exclude_unset=True)
    before = {"assigned_user_id": str(link.assigned_user_id), "version": link.record_version}
    if "assigned_user_id" in values or "collaborator_ids" in values:
        require_admin(user)
        if "assigned_user_id" in values:
            if payload.assigned_user_id is None:
                raise HTTPException(422, "Choose an active assignee")
            await member(db, link.company_id, payload.assigned_user_id)
            link.assigned_user_id = payload.assigned_user_id
            intake.broker_id = payload.assigned_user_id
        if "collaborator_ids" in values:
            for identity in payload.collaborator_ids or []:
                await member(db, link.company_id, identity)
            link.collaborator_ids = [str(value) for value in dict.fromkeys(payload.collaborator_ids or [])]
    contact_changed = False
    for name, column in (("contact_name", "full_name"), ("business_name", "business_name"), ("email", "email"), ("phone", "phone")):
        if name not in values:
            continue
        value = str(values[name]).strip() if values[name] is not None else None
        if value is None:
            raise HTTPException(422, "Contact corrections cannot erase required identity fields")
        if name == "email":
            value = value.casefold()
            conflict = await db.scalar(select(Intake.id).where(func.lower(Intake.email) == value, Intake.id != intake.id).limit(1))
            if conflict:
                raise HTTPException(409, "QC must review a contact already used by another file")
        if name == "phone":
            from app.dealer_os.services.consent_delivery import normalize_phone
            value = normalize_phone(value)
            if not value:
                raise HTTPException(422, "Enter a valid client phone number")
        contact_changed |= getattr(intake, column) != value
        setattr(intake, column, value)
    if "follow_up_on" in values:
        link.follow_up_on = payload.follow_up_on
    if "archived" in values:
        link.archived_at = now() if payload.archived else None
    link.record_version += 1
    intake.updated_at = now()
    if contact_changed:
        if profile:
            from app.services.partner_client_authority import invalidate_for_contact_change
            await invalidate_for_contact_change(db, profile, actor=user)
    audit(db, link.company_id, user, "file.updated", intake.id, before,
        {"version": link.record_version, "assigned_user_id": str(link.assigned_user_id), "contact_changed": contact_changed, "reason": payload.reason})
    await db.flush()
    return {"id": intake.id, "expected_version": link.record_version}


def prospect_read(row):
    return ProspectRead(id=row.id, company_id=row.company_id, origin_user_id=row.origin_user_id,
        assigned_user_id=row.assigned_user_id, business_name=row.business_name, contact_name=row.contact_name,
        email=row.email, phone=row.phone, program_key=row.program_key, status=row.status,
        follow_up_on=row.follow_up_on, archived=bool(row.archived_at), converted_intake_id=row.converted_intake_id,
        expected_version=row.record_version, created_at=row.created_at, updated_at=row.updated_at)


def prospect_scope(user):
    if user.role in DESK:
        return true()
    company = getattr(user, "referral_partner_company_id", None)
    if not company or not live(user):
        return false()
    return and_(PartnerProspect.company_id == company, true() if user.referral_partner_company_admin else PartnerProspect.assigned_user_id == user.id)


async def prospects(db, user, *, q=None, status="all", assignee_id=None, program_key=None, follow_up=None, sort="updated", offset=0, limit=50):
    await require_workspace(db, user)
    stmt = select(PartnerProspect).where(prospect_scope(user)).order_by(PartnerProspect.updated_at.desc(), PartnerProspect.id)
    if q and q.strip():
        needle = "%" + q.strip().casefold() + "%"
        stmt = stmt.where(or_(*(func.lower(getattr(PartnerProspect, name)).like(needle) for name in ("business_name", "contact_name", "email", "phone"))))
    if status == "archived":
        stmt = stmt.where(PartnerProspect.archived_at.is_not(None))
    elif status != "all":
        stmt = stmt.where(PartnerProspect.status == status, PartnerProspect.archived_at.is_(None))
    if assignee_id:
        stmt = stmt.where(PartnerProspect.assigned_user_id == assignee_id)
    if program_key:
        stmt = stmt.where(PartnerProspect.program_key == program_key)
    if follow_up == "due":
        stmt = stmt.where(PartnerProspect.follow_up_on <= today())
    elif follow_up == "upcoming":
        stmt = stmt.where(PartnerProspect.follow_up_on > today())
    elif follow_up == "none":
        stmt = stmt.where(PartnerProspect.follow_up_on.is_(None))
    if sort == "follow_up":
        stmt = stmt.order_by(None).order_by(PartnerProspect.follow_up_on.asc().nullslast(), PartnerProspect.id)
    total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = (await db.scalars(stmt.offset(offset).limit(limit))).all()
    return {"items": [prospect_read(row) for row in rows], "total": total, "offset": offset, "limit": limit}


async def create_prospect(db, user, payload):
    company_id = await firm_id(db, user)
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    digest = fingerprint(payload.model_dump())
    existing = await db.scalar(select(PartnerProspect).where(PartnerProspect.company_id == company_id, PartnerProspect.idempotency_key == payload.idempotency_key))
    if existing:
        if existing.request_fingerprint != digest or not (user.role in DESK or user.referral_partner_company_admin or existing.assigned_user_id == user.id):
            raise HTTPException(409, "Prospect retry does not match the original request")
        return prospect_read(existing)
    assignee = payload.assigned_user_id or user.id
    if assignee != user.id:
        require_admin(user)
    await member(db, company_id, assignee)
    values = payload.model_dump(exclude={"assigned_user_id", "idempotency_key"})
    if values["email"]:
        values["email"] = str(values["email"]).casefold()
    row = PartnerProspect(company_id=company_id, origin_user_id=user.id, assigned_user_id=assignee,
        idempotency_key=payload.idempotency_key, request_fingerprint=digest, record_version=1, **values)
    db.add(row)
    await db.flush()
    audit(db, company_id, user, "prospect.created", row.id)
    return prospect_read(row)


async def patch_prospect(db, user, identity, payload):
    await require_workspace(db, user)
    row = await db.scalar(select(PartnerProspect).where(PartnerProspect.id == identity, prospect_scope(user)).with_for_update())
    if not row:
        raise HTTPException(404, "Prospect not found")
    if row.record_version != payload.expected_version or row.converted_intake_id:
        raise HTTPException(409, "The prospect changed or was converted. Reload before editing")
    values = payload.model_dump(exclude_unset=True, exclude={"expected_version", "archived"})
    if "assigned_user_id" in values:
        require_admin(user)
        if payload.assigned_user_id is None:
            raise HTTPException(422, "Choose an active assignee")
        await member(db, row.company_id, payload.assigned_user_id)
    for key, value in values.items():
        if key in {"business_name", "contact_name", "status"} and value is None:
            raise HTTPException(422, "A required prospect field cannot be null")
        setattr(row, key, str(value).casefold() if key == "email" and value else value)
    if "archived" in payload.model_fields_set:
        row.archived_at = now() if payload.archived else None
    row.record_version += 1
    audit(db, row.company_id, user, "prospect.updated", row.id, after={"version": row.record_version})
    await db.flush()
    await db.refresh(row)
    return prospect_read(row)


async def link_converted_prospect(db, prospect_id, intake, user):
    """Existing creation validation/authorization must succeed in this transaction."""
    await require_workspace(db, user)
    row = await db.scalar(select(PartnerProspect).where(PartnerProspect.id == prospect_id, prospect_scope(user)).with_for_update())
    if not row or row.archived_at:
        raise HTTPException(404, "Active prospect not found")
    if row.converted_intake_id:
        if row.converted_intake_id != intake.id:
            raise HTTPException(409, "This prospect has already been converted")
        return
    if row.company_id != getattr(user, "referral_partner_company_id", None) or intake.broker_id != user.id:
        raise HTTPException(409, "Prospect and validated file must belong to the same firm and creator")
    link = await register_created_file(db, intake, user)
    link.origin_user_id = row.origin_user_id
    link.origin_company_id = row.company_id
    link.origin_kind = "prospect_conversion"
    link.assigned_user_id = row.assigned_user_id
    intake.broker_id = row.assigned_user_id
    link.follow_up_on = row.follow_up_on
    row.converted_intake_id = intake.id
    row.status = "converted"
    row.record_version += 1
    audit(db, row.company_id, user, "prospect.converted", row.id, after={"intake_id": str(intake.id)})
    await db.flush()


def member_read(row):
    clerk_id = getattr(row, "clerk_id", None)
    return {"id": row.id, "name": row.name, "email": row.email, "phone": getattr(row, "phone", None), "active": live(row),
        "is_admin": bool(row.referral_partner_company_admin),
        "invitation_status": "accepted" if clerk_id and not clerk_id.startswith("pending:") else getattr(row, "last_invite_status", None),
        "last_invited_at": getattr(row, "last_invited_at", None)}


async def members(db, user, company_id=None):
    company_id = await firm_id(db, user, company_id)
    rows = (await db.scalars(select(User).where(User.referral_partner_company_id == company_id,
        User.role.in_(PARTNERS)).order_by(User.name, User.id))).all()
    return {"items": [member_read(row) for row in rows]}


async def invite_member(db, user, payload, company_id=None):
    company_id = await firm_id(db, user, company_id)
    require_admin(user)
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    email = str(payload.email).casefold()
    if await db.scalar(select(User.id).where(func.lower(User.email) == email)):
        raise HTTPException(409, "That account already exists. QC must review any membership change")
    from app.services.user_phone import store_phone

    row = User(email=email, name=payload.name, role=Role.PROFESSIONAL_REFERRAL_PARTNER,
        phone=store_phone(getattr(payload, "phone", None)),
        referral_partner_company_id=company_id, referral_partner_company_admin=False,
        account_status="active", account_access_types=[])
    db.add(row)
    await db.flush()
    # This endpoint is invoked only after an explicit invitation action. It is
    # never called by a read, prospect save, conversion or earnings operation.
    from app.services import clerk as clerk_service
    invitation = await clerk_service.invite_user(email=email, name=row.name, role=row.role,
        redirect_url=clerk_service.partner_invite_landing(), account_types=[], account_status="active")
    row.last_invited_at = now()
    row.last_invite_status = "sent" if invitation is not None else "failed"
    row.last_invite_error = None if invitation is not None else "Clerk invitation was not accepted"
    audit(db, company_id, user, "member.invited", row.id, after={"invitation_status": row.last_invite_status})
    return member_read(row)


async def deactivate_member(db, user, identity, payload, company_id=None):
    company_id = await firm_id(db, user, company_id)
    require_admin(user)
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    target = await member(db, company_id, identity)
    if target.id == user.id or target.referral_partner_company_admin:
        raise HTTPException(409, "QC must review administrator succession; administrators cannot deactivate themselves")
    # Capture legacy ownership before changing it, preserving its origin.
    owned = (await db.scalars(select(Intake).where(Intake.broker_id == target.id).with_for_update())).all()
    links = (await db.scalars(select(PartnerFileLink).where(PartnerFileLink.company_id == company_id,
        PartnerFileLink.assigned_user_id == target.id).with_for_update())).all()
    drafts = (await db.scalars(select(PartnerProspect).where(PartnerProspect.company_id == company_id,
        PartnerProspect.assigned_user_id == target.id).with_for_update())).all()
    handoff = None
    if owned or links or drafts:
        if payload.handoff_user_id is None or payload.handoff_user_id == target.id:
            raise HTTPException(409, "Choose an active firm member to receive this member's files and prospects")
        handoff = await member(db, company_id, payload.handoff_user_id)
    for intake in owned:
        link = await file_link(db, intake, user, create=True)
        if link.company_id != company_id:
            raise HTTPException(409, "QC must review an ownership link outside this firm")
        link.assigned_user_id = handoff.id
        link.record_version += 1
        intake.broker_id = handoff.id
    for link in links:
        if link.assigned_user_id != handoff.id:
            link.assigned_user_id = handoff.id
            link.record_version += 1
        intake = await db.get(Intake, link.intake_id)
        if intake:
            intake.broker_id = handoff.id
    for draft in drafts:
        draft.assigned_user_id = handoff.id
        draft.record_version += 1
    target.account_status = "suspended"
    target.deleted_at = now()
    audit(db, company_id, user, "member.deactivated", target.id,
        after={"handoff_user_id": str(handoff.id) if handoff else None})
    await db.flush()
    return member_read(target)


async def company_buckets(db, company_id):
    vault = await db.get(PartnerFirmVault, company_id)
    return {vault.bucket_id} if vault else set()


async def agreement_vault(db, user, company_id):
    require_desk(user)
    company_id = await firm_id(db, user, company_id)
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    row = await db.get(PartnerFirmVault, company_id)
    if row is None:
        bucket = Bucket(name="Private partner compensation agreements", bucket_type="general", created_by_id=user.id,
            purpose="Staff-only signed partner compensation evidence; never link to a client room")
        db.add(bucket)
        await db.flush()
        row = PartnerFirmVault(company_id=company_id, bucket_id=bucket.id)
        db.add(row)
        await db.flush()
        audit(db, company_id, user, "agreement.vault_created", bucket.id)
    return {"bucket_id": row.bucket_id, "manage_href": f"/admin/buckets?bucket={row.bucket_id}", "can_upload": user.role == Role.SUPER_ADMIN}


async def agreement_evidence(db, user, company_id, q=None):
    require_desk(user)
    company_id = await firm_id(db, user, company_id)
    rooms = await company_buckets(db, company_id)
    stmt = select(BucketFile).where(BucketFile.bucket_id.in_(rooms), BucketFile.status == "uploaded",
        BucketFile.deleted_at.is_(None), BucketFile.content_type == "application/pdf", BucketFile.content_hash.is_not(None))
    if q and q.strip():
        stmt = stmt.where(func.lower(BucketFile.file_name).like("%" + q.strip().casefold() + "%"))
    files = (await db.scalars(stmt.order_by(BucketFile.created_at.desc(), BucketFile.id).limit(100))).all()
    return {"items": [{"id": row.id, "filename": row.file_name, "file_name": row.file_name,
        "created_at": row.created_at, "content_hash": row.content_hash, "content_type": row.content_type,
        "bucket_id": row.bucket_id, "preview_path": f"/partner-workspace/agreement-evidence/{row.id}/preview?company_id={company_id}"}
        for row in files if len(row.content_hash or "") == 64]}


async def evidence_file(db, user, company_id, identity):
    require_desk(user)
    rooms = await company_buckets(db, await firm_id(db, user, company_id))
    row = await db.get(BucketFile, identity)
    if not row or row.bucket_id not in rooms or row.deleted_at or row.status != "uploaded" or row.content_type != "application/pdf":
        raise HTTPException(404, "Agreement PDF not found in this firm's authorized files")
    return row


def agreement_read(row):
    return {"id": row.id, "company_id": row.company_id, "program_key": row.program_key,
        "campaign_key": row.campaign_key, "share_numerator": row.share_numerator, "share_denominator": row.share_denominator,
        "method": row.method, "value": float(row.value), "basis": row.basis, "status": row.status,
        "require_qc_collected": row.require_qc_collected, "signed_on": row.signed_on,
        "effective_from": row.effective_from, "effective_to": row.effective_to,
        "signed_document_file_id": row.signed_document_file_id, "signed_document_name": row.signed_document_name}


async def agreements(db, user, company_id=None):
    await require_workspace(db, user)
    stmt = select(PartnerCompensationAgreement).order_by(PartnerCompensationAgreement.approved_at.desc())
    if user.role not in DESK:
        company_id = await firm_id(db, user, company_id)
    if company_id:
        stmt = stmt.where(PartnerCompensationAgreement.company_id == company_id)
    return {"items": [agreement_read(row) for row in (await db.scalars(stmt)).all()]}


async def approve_agreement(db, user, payload):
    require_desk(user)
    company_id = await firm_id(db, user, payload.company_id)
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    if payload.signed_on > today():
        raise HTTPException(422, "Approve only an already signed agreement")
    if payload.effective_to and payload.effective_to < today():
        raise HTTPException(422, "The agreement has expired")
    program = await db.scalar(select(FundingProgramCatalog).where(FundingProgramCatalog.program_key == payload.program_key,
        FundingProgramCatalog.status == "active"))
    if not program:
        raise HTTPException(422, "Choose an active eligible program")
    file = await evidence_file(db, user, company_id, payload.signed_document_file_id)
    if not file.content_hash or file.content_hash.casefold() != payload.expected_content_hash.casefold():
        raise HTTPException(409, "The signed agreement file changed. Review the exact current PDF again")
    previous = (await db.scalars(select(PartnerCompensationAgreement).where(
        PartnerCompensationAgreement.company_id == company_id, PartnerCompensationAgreement.program_key == payload.program_key,
        PartnerCompensationAgreement.status.in_({"approved", "superseded"})).with_for_update())).all()
    if any(payload.effective_from <= item.effective_from for item in previous):
        raise HTTPException(409, "A new agreement version must start after the existing version's effective start; revoke an invalid agreement explicitly")
    previous_windows = [{"id": str(item.id), "status": item.status, "effective_from": item.effective_from.isoformat(),
        "effective_to": item.effective_to.isoformat() if item.effective_to else None} for item in previous]
    for row in previous:
        if row.effective_to is None or row.effective_to >= payload.effective_from:
            row.effective_to = payload.effective_from - timedelta(days=1)
        row.status = "superseded"
    row = PartnerCompensationAgreement(company_id=company_id, program_key=payload.program_key,
        signed_document_file_id=file.id, signed_document_hash=file.content_hash.casefold(), signed_document_name=file.file_name,
        signed_on=payload.signed_on, effective_from=payload.effective_from, effective_to=payload.effective_to,
        method=payload.method, basis=payload.basis, value=payload.value, require_qc_collected=payload.require_qc_collected,
        campaign_key=payload.campaign_key, share_numerator=payload.share_numerator, share_denominator=payload.share_denominator,
        status="approved", approved_by_user_id=user.id, approved_at=now(), reason=payload.reason)
    db.add(row)
    await db.flush()
    audit(db, company_id, user, "compensation.approved", row.id,
        before={"prior_windows": previous_windows},
        after={"program_key": row.program_key, "method": row.method, "basis": row.basis,
            "value": str(row.value), "signed_document_hash": row.signed_document_hash,
            "effective_from": row.effective_from.isoformat(), "effective_to": row.effective_to.isoformat() if row.effective_to else None,
            "eligibility_confirmed": True, "signed_agreement_reviewed": True, "reason": payload.reason})
    return agreement_read(row)


def compensation_cents(agreement, *, principal=None, qc_fees=None, origination=None):
    """Only the specific agreement's basis. No fallback to QC's fee rate."""
    if agreement.method == "ratio":
        from app.services.tax_partner_offers import ratio_cents
        return ratio_cents(origination, getattr(agreement, "share_numerator", None), getattr(agreement, "share_denominator", None))
    if agreement.method == "fixed":
        amount = Decimal(str(agreement.value))
    else:
        base = principal if agreement.basis == "funded_principal" else qc_fees
        if base is None and agreement.value != 0:
            return None
        amount = Decimal(str(base or 0)) * Decimal(str(agreement.value)) / 100
    return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


async def collection_facts(db, profile_ids):
    """Read actual QC collections/refunds. Never refresh or mutate QC obligations."""
    from app.models.payments import (
        BankDirectFeeReceipt,
        FeeObligation,
        PaymentRefund,
        PaymentTransfer,
    )
    obligations = (await db.scalars(select(FeeObligation).where(FeeObligation.application_profile_id.in_(profile_ids),
        FeeObligation.superseded_at.is_(None), FeeObligation.status != "cancelled"))).all() if profile_ids else []
    ids = [row.id for row in obligations]
    if not ids:
        return {}
    transfers = (await db.scalars(select(PaymentTransfer).where(PaymentTransfer.fee_obligation_id.in_(ids)))).all()
    receipts = (await db.execute(select(BankDirectFeeReceipt.obligation_id, func.sum(BankDirectFeeReceipt.amount_cents))
        .where(BankDirectFeeReceipt.obligation_id.in_(ids)).group_by(BankDirectFeeReceipt.obligation_id))).all()
    refunds = (await db.execute(select(PaymentTransfer.fee_obligation_id, func.sum(PaymentRefund.amount_cents)).join(
        PaymentRefund, PaymentRefund.transfer_id == PaymentTransfer.id).where(PaymentTransfer.fee_obligation_id.in_(ids),
        PaymentRefund.status.in_({"settled", "completed"})).group_by(PaymentTransfer.fee_obligation_id))).all()
    received = dict(receipts)
    refunded = dict(refunds)
    result = {}
    for row in obligations:
        net = max(0, sum(item.amount_cents for item in transfers if item.fee_obligation_id == row.id and item.status == "funds_available")
            - int(refunded.get(row.id) or 0)) + int(received.get(row.id) or 0)
        collectible = max(0, row.gross_fee_cents - row.deferred_cents - row.waived_cents)
        result.setdefault(row.application_profile_id, []).append({"amount": Decimal(net) / 100 if row.currency.lower() == "usd" else None,
            "complete": row.currency.lower() == "usd" and collectible > 0 and net >= collectible,
            "obligation_id": str(row.id), "record_version": row.record_version, "collected_cents": net,
            "gross_fee_cents": row.gross_fee_cents, "currency": row.currency.upper(),
            "production_package_id": str(row.production_package_id) if row.production_package_id else None,
            "label": f"QC fee obligation v{row.version}", "source_kind": "production_package" if row.production_package_id else "file_fee_agreement",
            "source_context": {"agreement_reference": row.agreement_reference,
                "agreement_document_id": str(row.agreement_document_id) if row.agreement_document_id else None,
                "production_package_id": str(row.production_package_id) if row.production_package_id else None},
            "created_at": row.created_at.isoformat()})
    return result


def ledger_totals(entries):
    earned = sum(row.amount_cents * (-1 if row.kind == "earning_reversal" else 1) for row in entries if row.kind in {"earned", "earning_reversal"})
    paid = sum(row.amount_cents * (-1 if row.kind == "payment_reversal" else 1) for row in entries if row.kind in {"payment", "payment_reversal"})
    return earned, paid


async def earnings(db, user, *, company_id=None, offset=0, limit=50, intake_id=None, proposed_terms=None, lock_campaign_evidence=False, campaign_only=False, exact_company_only=False):
    from app.services.partner_file_compensation import (
        as_terms,
        context_matches,
        eligible_terms,
        financing_context,
        pricing_signature,
        pricing_snapshot,
    )
    if exact_company_only:
        from app.services import partner_cockpit

        partner_cockpit.require_admin(user)
        if company_id is None:
            raise HTTPException(422, "Choose a referral firm")
        await partner_cockpit.require_company(db, user, company_id)
    else:
        await require_workspace(db, user)
    stmt = select(Intake).where(intake_scope(user)).options(selectinload(Intake.bucket)).order_by(Intake.updated_at.desc(), Intake.id)
    if campaign_only:
        stmt = stmt.where(campaign_intake_scope())
    if intake_id is not None:
        stmt = stmt.where(Intake.id == intake_id)
    if company_id:
        if user.role not in DESK and company_id != user.referral_partner_company_id:
            raise HTTPException(404, "Referral firm not found")
        firm_link = select(PartnerFileLink.company_id).where(PartnerFileLink.intake_id == Intake.id).scalar_subquery()
        if exact_company_only:
            stmt = stmt.where(func.coalesce(firm_link, Intake.referral_partner_company_id) == company_id)
        else:
            stmt = stmt.where(or_(Intake.referral_partner_company_id == company_id, firm_link == company_id,
                and_(Intake.referral_partner_company_id.is_(None), select(User.id).where(User.id == Intake.broker_id,
                    User.referral_partner_company_id == company_id).exists())))
    intakes = list((await db.scalars(stmt)).all())
    from app.services import file_economics_projection as financing
    owners, contexts, policies = await financing.intake_contexts(db, intakes)
    ids = [row.id for row in intakes]
    version_stmt = select(PartnerFileCompensationVersion).where(PartnerFileCompensationVersion.intake_id.in_(ids))
    if exact_company_only:
        version_stmt = version_stmt.where(PartnerFileCompensationVersion.company_id == company_id)
    versions = (await db.scalars(version_stmt.order_by(
        PartnerFileCompensationVersion.version.desc(),
    ).execution_options(populate_existing=True))).all() if ids else []
    file_terms = {}
    for version in versions:
        file_terms.setdefault(version.intake_id, version)
    links = {row.intake_id: row for row in (await db.scalars(select(PartnerFileLink).where(PartnerFileLink.intake_id.in_(ids)))).all()} if ids else {}
    owner_ids = {row.broker_id for row in intakes} - {None}
    people = {row.id: row for row in (await db.scalars(select(User).where(User.id.in_(owner_ids)))).all()} if owner_ids else {}
    firms = {company_id} if exact_company_only else {
        link.company_id for link in links.values()
    } | {row.referral_partner_company_id or getattr(people.get(row.broker_id), "referral_partner_company_id", None) for row in intakes}
    firms.discard(None)
    all_agreements = (await db.scalars(select(PartnerCompensationAgreement).where(PartnerCompensationAgreement.company_id.in_(firms))
        .execution_options(populate_existing=True))).all() if firms else []
    proof_ids = {row.signed_document_file_id for row in all_agreements}
    proofs = {row.id: row for row in (await db.scalars(select(BucketFile).where(BucketFile.id.in_(proof_ids))
        .execution_options(populate_existing=True))).all()} if proof_ids else {}
    payable_stmt = select(PartnerPayable).where(PartnerPayable.intake_id.in_(ids))
    if exact_company_only:
        payable_stmt = payable_stmt.where(PartnerPayable.beneficiary_company_id == company_id)
    payables = (await db.scalars(payable_stmt.execution_options(populate_existing=True))).all() if ids else []
    payable_ids = [row.id for row in payables]
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id.in_(payable_ids)).order_by(PartnerLedgerEntry.created_at))).all() if payable_ids else []
    collected = await collection_facts(db, [profile.id for profile in owners.values()])
    bindings = (await db.scalars(select(PartnerCollectionBinding).where(PartnerCollectionBinding.intake_id.in_(ids))
        .order_by(PartnerCollectionBinding.approved_at.desc()))).all() if ids else []
    output = []
    for intake in intakes:
        link, profile = links.get(intake.id), owners.get(intake.id)
        firm = link.company_id if link else intake.referral_partner_company_id or getattr(people.get(intake.broker_id), "referral_partner_company_id", None)
        if not firm:
            continue
        keys = contexts[profile.id].program_keys if profile and contexts[profile.id].program_keys else [item.get("program_key") or item.get("key") for item in funding_requests.requested_programs(intake)]
        keys = sorted({key for key in keys if isinstance(key, str) and key})
        context = contexts[profile.id] if profile else financing.Context(program_keys=keys, policies=policies)
        display = financing.project(profile, context, identity=intake.id, program_keys=keys,
            requested_amount=funding_requests.intake_requested_amount(intake), requested_source="intake_request")
        projected = display["projected_fee_economics"]
        ref, active, unresolved = financing._current_identity(profile, context) if profile else (None, True, True)
        funding, facility = financing._funding(profile, context, ref, active, unresolved) if profile else (None, None)
        financing_program = getattr(context.sheets.get(ref), "program_key", None) if ref else None
        contract_date = funding.actual_funding_date if funding else today()
        prior = [row for row in payables if row.intake_id == intake.id]
        # Once accrued/settled, retain its exact beneficiary and agreement;
        # a later rate version never rewrites an existing entitlement.
        historical = [row for row in prior if any(item.payable_id == row.id and item.kind == "earned" for item in entries)]
        instruction = proposed_terms if proposed_terms is not None and intake_id == intake.id else file_terms.get(intake.id)
        source_context = financing_context(funding, projected.get("financing_ref"))
        instruction_valid = instruction is None or (instruction.company_id == firm and instruction.program_key in keys
            and context_matches(instruction.source_context, source_context))
        candidates = [row for row in all_agreements if row.company_id == firm and row.program_key in keys and row.status in {"approved", "superseded"}
            and (instruction is None or row.program_key == instruction.program_key)
            and row.effective_from <= contract_date and (row.effective_to is None or row.effective_to >= contract_date)]
        default_agreement = candidates[0] if len(candidates) == 1 else None
        agreement = next((row for row in all_agreements if historical and row.id == historical[0].agreement_id), None) if historical else default_agreement
        payable = next((row for row in prior if agreement and row.agreement_id == agreement.id), None)
        proof = proofs.get(agreement.signed_document_file_id) if agreement else None
        confirmed = bool(agreement and proof and proof.status == "uploaded" and not proof.deleted_at and
            (proof.content_hash or "").casefold() == agreement.signed_document_hash)
        default_proof = proofs.get(default_agreement.signed_document_file_id) if default_agreement else None
        default_confirmed = bool(default_agreement and default_proof and default_proof.status == "uploaded" and not default_proof.deleted_at
            and (default_proof.content_hash or "").casefold() == default_agreement.signed_document_hash)
        source = "file_override" if instruction and instruction.mode == "file_override" else "firm_default" if default_agreement else "unconfigured"
        settings = instruction if instruction and instruction.mode == "file_override" else default_agreement if default_confirmed else None
        working = pricing_snapshot(settings, source=source, version=instruction.version if instruction else 0,
            program_key=instruction.program_key if instruction else default_agreement.program_key if default_agreement else None)
        if working is not None:
            working["require_qc_collected"] = bool(working["require_qc_collected"] or agreement and agreement.require_qc_collected)
        working_terms = as_terms(working)
        cash_candidates = collected.get(profile.id, []) if profile else []
        package_matches = [cash for cash in cash_candidates if funding and funding.production_package_id is not None
            and str(funding.production_package_id) == cash.get("production_package_id")]
        latest_binding = next((item for item in bindings if funding and item.intake_id == intake.id
            and item.company_id == firm and item.funding_confirmation_id == funding.id), None)
        binding_cash = next((cash for cash in cash_candidates if latest_binding and funding
            and latest_binding.funding_version == funding.version and str(latest_binding.fee_obligation_id) == cash.get("obligation_id")
            and latest_binding.obligation_version == cash.get("record_version")
            and latest_binding.source_fingerprint == collection_binding_fingerprint(funding, cash)), None)
        cash = binding_cash or (package_matches[0] if len(package_matches) == 1 and latest_binding is None else {})
        bound = bool(cash)
        principal_basis = projected["basis_amount"]
        qc_fee_basis = projected["total_amount"] if projected["complete"] and projected["currency"] == "USD" else None
        origination_basis = projected.get("origination_amount") if projected["currency"] == "USD" else None
        campaign = getattr(agreement, "campaign_key", None)
        campaign_facts = None
        if campaign == "tax-season-2027":
            from app.services.tax_partner_offers import campaign_facts as load_campaign_facts
            campaign_facts = await load_campaign_facts(db, intake=intake, profile=profile, context=context,
                funding=funding, facility=facility, company_id=firm, lock=lock_campaign_evidence)
        estimate = compensation_cents(working_terms, principal=principal_basis, qc_fees=qc_fee_basis,
            origination=origination_basis) if working_terms and instruction_valid else None
        program_review = bool(funding and financing_program and agreement and agreement.program_key != financing_program)
        active_agreement = bool(agreement and not program_review and agreement.status in {"approved", "superseded"} and agreement.effective_from <= contract_date
            and (agreement.effective_to is None or agreement.effective_to >= contract_date))
        if campaign_facts is not None:
            active_agreement = active_agreement and campaign_facts["eligible"]
        own_entries = [item for item in entries if payable and item.payable_id == payable.id]
        earned, paid = ledger_totals(own_entries)
        applied_entries = [item for item in own_entries if item.compensation_snapshot] if historical else []
        applied = max(applied_entries, key=lambda item: int(item.compensation_snapshot.get("applied_payable_version", 0))).compensation_snapshot if applied_entries else None
        if applied is None and historical:
            saved = payable.basis_snapshot or {}
            applied = {"method": saved.get("method", agreement.method), "value": saved.get("value", str(agreement.value)),
                "basis": saved.get("basis", agreement.basis), "require_qc_collected": saved.get("require_qc_collected", agreement.require_qc_collected),
                "program_key": saved.get("program_key", agreement.program_key), "source": saved.get("source", "firm_default"),
                "version": saved.get("version", 0)}
            applied.update(share_numerator=saved.get("share_numerator", agreement.share_numerator),
                share_denominator=saved.get("share_denominator", agreement.share_denominator))
        applied_terms = as_terms(applied) if applied else working_terms
        eligibility = {"agreement": agreement, "confirmed": confirmed, "active_agreement": active_agreement,
            "funding": funding, "bound": bound, "cash": cash}
        working_target = compensation_cents(working_terms, principal=funding.actual_funded_amount,
            qc_fees=cash.get("amount"), origination=campaign_facts["amount"] if campaign_facts else None) if instruction_valid and eligible_terms(working_terms, **eligibility) else None
        target = compensation_cents(applied_terms, principal=funding.actual_funded_amount,
            qc_fees=cash.get("amount"), origination=campaign_facts["amount"] if campaign_facts else None) if eligible_terms(applied_terms, **eligibility) else None
        # A first earned entitlement belongs to one exact financing cycle.
        # Corrected/new funding and changed programs cannot add a delta to an
        # old payable, even when the new dollar amount happens to be larger.
        cycle = {"funding_confirmation_id": str(funding.id), "funding_version": funding.version,
            "funded_amount": str(funding.actual_funded_amount), "funding_date": funding.actual_funding_date.isoformat(),
            "funding_party": funding.funding_party_name, "production_package_id": str(funding.production_package_id) if funding.production_package_id else None,
            "facility_id": str(facility.id) if facility else None, "program_keys": sorted(set(keys))} if funding else None
        if cycle is not None and campaign_facts is not None:
            cycle["campaign_source"] = campaign_facts["source"]
            cycle["verified_closing_on"] = str(campaign_facts["closing_on"])
        baseline = (payable.basis_snapshot or {}).get("funding_cycle") if payable else None
        cycle_changed = bool(historical and (baseline is None or baseline != cycle))
        requires_review = bool(program_review or not instruction_valid or agreement and not confirmed or historical and (len(historical) != 1 or cycle_changed)
            or campaign_facts is not None and not campaign_facts["eligible"]
            or earned and (not funding or agreement.status == "revoked" or (applied_terms.require_qc_collected or agreement.require_qc_collected) and not (bound and cash.get("complete"))
                or target is not None and target < earned))
        if cycle_changed:
            target = None
            working_target = None
        amendment = bool(historical and pricing_signature(working) != pricing_signature(applied))
        from app.services.tax_partner_offers import payout_state
        payout = payout_state(campaign=campaign, facts=campaign_facts or {}, earned=earned, paid=paid, review=requires_review)
        if exact_company_only and payout is not None:
            payout = {**payout, "hold_reasons": []}
        output.append({"id": payable.id if payable else None, "intake_id": intake.id,
            "business_name": intake.business_name or intake.full_name, "program_key": agreement.program_key if agreement else keys[0] if len(keys) == 1 else None,
            "agreement_id": agreement.id if agreement else None, "agreement_status": "needs_review" if requires_review else "approved" if confirmed else "pending_agreement",
            "method": settings.method if settings else None, "value": float(settings.value) if settings else None,
            "campaign_key": campaign, "share_numerator": working.get("share_numerator") if working else None,
            "share_denominator": working.get("share_denominator") if working else None,
            "origination_basis_cents": round(origination_basis * 100) if origination_basis is not None else None,
            "earned_origination_basis_cents": round(campaign_facts["amount"] * 100) if campaign_facts and campaign_facts["amount"] is not None else None,
            "payout": payout,
            "basis": settings.basis if settings else None, "projected_cents": estimate,
            "compensation_source": source, "compensation_terms_version": instruction.version if instruction else 0,
            "requires_amendment": amendment, "earned_basis": applied if historical else None,
            "earned_cents": earned, "paid_cents": paid, "outstanding_cents": max(0, earned - paid),
            "requires_review": requires_review, "expected_version": payable.record_version if payable else 0,
            "beneficiary_company_id": payable.beneficiary_company_id if payable else firm,
            "origin_user_id": payable.origin_user_id if payable else link.origin_user_id if link else intake.source_user_id or intake.broker_id,
            "ledger": [{"id": item.id, "kind": item.kind, "amount_cents": item.amount_cents,
                "occurred_on": item.occurred_on, "reference": item.reference,
                "terms_version": (item.compensation_snapshot or {}).get("version"),
                "reason": item.reason if user.role in DESK and not exact_company_only else {"earned": "Earned under the approved agreement", "payment": "Payment recorded by QC", "payment_reversal": "Payment reversal recorded by QC", "earning_reversal": "Earnings correction recorded by QC", "terms_amended": "File compensation terms applied by QC"}.get(item.kind, "Review recorded")}
                for item in own_entries if item.kind != "review"],
            "_target_cents": target, "_funding_id": str(funding.id) if funding else None,
            "_collection": cash, "_agreement": agreement, "_funding_cycle": cycle,
            "_working_pricing": working, "_applied_pricing": applied, "_working_target_cents": working_target,
            "_financing_program": financing_program,
            "_origination_basis": origination_basis, "_campaign_facts": campaign_facts,
            "_source_context": source_context, "_program_keys": keys, "_principal_basis": principal_basis, "_qc_fee_basis": qc_fee_basis,
            "_proof_signature": {"expected": agreement.signed_document_hash, "actual": getattr(proof, "content_hash", None),
                "status": getattr(proof, "status", None), "deleted": bool(getattr(proof, "deleted_at", None))} if agreement else None,
            "_default_pricing": pricing_snapshot(default_agreement, source="firm_default", version=0, program_key=default_agreement.program_key) if default_agreement else None})
    known = [row["projected_cents"] for row in output if row["projected_cents"] is not None]
    summary = {"projected_cents": sum(known) if len(known) == len(output) else None,
        "known_projected_cents": sum(known), "unknown_count": len(output) - len(known),
        "earned_cents": sum(row["earned_cents"] for row in output), "paid_cents": sum(row["paid_cents"] for row in output),
        "outstanding_cents": sum(row["outstanding_cents"] for row in output), "currency": "USD"}
    return {"items": output[offset:offset + limit], "summary": summary, "total": len(output), "offset": offset,
        "limit": limit, "agreements": [agreement_read(row) for row in all_agreements]}


def public_earnings(value):
    return {**value, "items": [{key: item for key, item in row.items() if not key.startswith("_")} for row in value["items"]]}


async def lock_earnings_sources(db, intake_id):
    """Use financial writer order, then pin funding and actual collection facts.

    Transfer/refund locks precede the obligation lock, matching payment-event
    handlers. Re-reading after these locks prevents an already-committed
    return/correction from being accrued through stale identity-map objects.
    """
    from app.models.coverage_closing import CoverageClosing
    from app.models.payments import (
        ActualFundingConfirmation,
        FeeObligation,
        PaymentRefund,
        PaymentTransfer,
    )
    from app.services.file_economics_projection import intake_owners
    from app.services.financial_workspace import lock_financial_profile

    intake = await db.get(Intake, intake_id)
    if not intake:
        raise HTTPException(404, "Referral file not found")
    profile = (await intake_owners(db, [intake])).get(intake_id)
    if profile is not None:
        await lock_financial_profile(db, profile)
        await db.refresh(profile)
    intake = await db.scalar(select(Intake).where(Intake.id == intake_id)
        .with_for_update().execution_options(populate_existing=True))
    if profile is not None:
        (await db.scalars(select(ActualFundingConfirmation).where(ActualFundingConfirmation.application_profile_id == profile.id)
            .order_by(ActualFundingConfirmation.id).with_for_update().execution_options(populate_existing=True))).all()
        (await db.scalars(select(CoverageClosing).where(CoverageClosing.profile_id == profile.id)
            .order_by(CoverageClosing.id).with_for_update().execution_options(populate_existing=True))).all()
        obligations = select(FeeObligation.id).where(FeeObligation.application_profile_id == profile.id)
        transfers = list((await db.scalars(select(PaymentTransfer).where(PaymentTransfer.fee_obligation_id.in_(obligations))
            .order_by(PaymentTransfer.id).with_for_update().execution_options(populate_existing=True))).all())
        if transfers:
            (await db.scalars(select(PaymentRefund).where(PaymentRefund.transfer_id.in_([item.id for item in transfers]))
                .order_by(PaymentRefund.id).with_for_update().execution_options(populate_existing=True))).all()
        (await db.scalars(select(FeeObligation).where(FeeObligation.application_profile_id == profile.id)
            .order_by(FeeObligation.id).with_for_update().execution_options(populate_existing=True))).all()
    return intake


async def reconcile(db, user, intake_id, payload):
    from app.services.partner_file_compensation import context_signature
    require_desk(user)
    intake = await lock_earnings_sources(db, intake_id)
    link = await file_link(db, intake, user, create=True)
    digest = fingerprint({"intake_id": intake_id, **payload.model_dump(exclude={"idempotency_key"})})
    existing = await db.scalar(select(PartnerLedgerEntry).join(PartnerPayable).where(
        PartnerPayable.intake_id == intake_id, PartnerLedgerEntry.idempotency_key == payload.idempotency_key))
    if existing:
        if existing.request_fingerprint != digest:
            raise HTTPException(409, "Retry key belongs to a different reconciliation")
        return {"payable_id": existing.payable_id, "entry_id": existing.id, "deduplicated": True}
    values = await earnings(db, user, company_id=link.company_id, intake_id=intake_id, lock_campaign_evidence=True)
    row = next((item for item in values["items"] if item["intake_id"] == intake_id), None)
    if not row or not row["_agreement"] or row["agreement_status"] != "approved" or row["_agreement"].status not in {"approved", "superseded"}:
        raise HTTPException(409, "An approved, reviewed signed compensation agreement is required")
    agreement = await db.get(PartnerCompensationAgreement, row["_agreement"].id, with_for_update=True, populate_existing=True)
    await db.get(BucketFile, agreement.signed_document_file_id, with_for_update=True, populate_existing=True)
    # The agreement/proof can have changed while waiting for its row lock.
    current = await earnings(db, user, company_id=link.company_id, intake_id=intake_id, lock_campaign_evidence=True)
    row = current["items"][0] if current["items"] else None
    if agreement.status not in {"approved", "superseded"} or not row or row["agreement_id"] != agreement.id or row["agreement_status"] != "approved":
        raise HTTPException(409, "The approved agreement changed. Review the current version")
    if row["requires_amendment"] and not payload.apply_current_terms:
        raise HTTPException(409, "Working file terms differ from recorded earnings. Review and explicitly apply the saved terms")
    if payload.apply_current_terms and (payload.expected_terms_version != row["compensation_terms_version"]
            or payload.expected_terms_context != context_signature(row)):
        raise HTTPException(409, "File terms, financial evidence or recorded settlements changed. Review the amendment again")
    payable = await db.get(PartnerPayable, row["id"], with_for_update=True, populate_existing=True) if row["id"] else None
    if payable is None:
        payable = PartnerPayable(intake_id=intake_id, agreement_id=agreement.id,
            beneficiary_company_id=agreement.company_id, origin_company_id=link.origin_company_id,
            origin_user_id=link.origin_user_id, projected_cents=row["projected_cents"], basis_snapshot={}, record_version=1)
        db.add(payable)
        await db.flush()
    target = row["_working_target_cents"] if payload.apply_current_terms else row["_target_cents"]
    if payload.apply_current_terms and target is None:
        raise HTTPException(409, "Current signed eligibility, verified funding and required collection evidence must support the amendment")
    if payload.apply_current_terms and target < row["paid_cents"]:
        raise HTTPException(409, "Amended earnings cannot be below already-paid compensation. Record an actual payment reversal first")
    # A PATCH never changes money. Only this explicit staff action may append
    # a bounded correction; prior entries and the original cycle remain intact.
    delta = (target or 0) - row["earned_cents"]
    if not payload.apply_current_terms:
        delta = max(0, delta)
    if not (payable.basis_snapshot or {}).get("earned_baseline"):
        payable.projected_cents = row["projected_cents"]
        payable.basis_snapshot = json.loads(json.dumps({**(row["_working_pricing"] or {}), "agreement_id": str(agreement.id),
            "funding_confirmation_id": row["_funding_id"], "funding_cycle": row["_funding_cycle"],
            "earned_baseline": delta > 0, "collection": row["_collection"], "review_required": row["requires_review"]}, default=str))
    kind = "earned" if delta > 0 else "earning_reversal" if delta < 0 else "terms_amended" if payload.apply_current_terms else "review"
    entry = PartnerLedgerEntry(payable_id=payable.id, kind=kind, amount_cents=abs(delta),
        occurred_on=today(), reason=payload.reason, idempotency_key=payload.idempotency_key,
        request_fingerprint=digest, created_by_user_id=user.id, created_at=now(),
        compensation_snapshot={**row["_working_pricing"], "applied_payable_version": payable.record_version + 1}
            if (delta > 0 or payload.apply_current_terms) and row["_working_pricing"] else None)
    db.add(entry)
    payable.record_version += 1
    audit(db, link.company_id, user, "earnings.reconciled", payable.id,
        after={"entry_kind": entry.kind, "amount_cents": abs(delta), "funding_confirmation_id": row["_funding_id"],
            "terms": row["_working_pricing"] if delta > 0 or payload.apply_current_terms else None,
            "explicit_amendment": payload.apply_current_terms, "reason": payload.reason})
    await db.flush()
    return {"payable_id": payable.id, "entry_id": entry.id, "earned_cents": row["earned_cents"] + delta,
        "expected_version": payable.record_version, "deduplicated": False}


async def settlement(db, user, payable_id, payload):
    require_desk(user)
    candidate = await db.get(PartnerPayable, payable_id)
    if not candidate:
        raise HTTPException(404, "Partner payable not found")
    await lock_earnings_sources(db, candidate.intake_id)
    row = await db.scalar(select(PartnerPayable).where(PartnerPayable.id == payable_id)
        .with_for_update().execution_options(populate_existing=True))
    if not row:
        raise HTTPException(404, "Partner payable not found")
    digest = fingerprint(payload.model_dump(exclude={"expected_version", "idempotency_key"}))
    prior = await db.scalar(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == row.id,
        PartnerLedgerEntry.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry key belongs to a different settlement")
        return {"entry_id": prior.id, "expected_version": row.record_version, "deduplicated": True}
    if row.record_version != payload.expected_version:
        raise HTTPException(409, "Partner payable changed. Reload before recording the settlement")
    if payload.occurred_on > today():
        raise HTTPException(422, "Record completed settlements, not a future payment")
    if payload.kind == "payment":
        current = await earnings(db, user, company_id=row.beneficiary_company_id, intake_id=row.intake_id, lock_campaign_evidence=True)
        fact = next((item for item in current["items"] if item["id"] == row.id), None)
        if not fact or fact["requires_review"]:
            raise HTTPException(409, "Review the current funding and collection evidence before recording a payment")
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == row.id))).all()
    earned, paid = ledger_totals(entries)
    available = earned - paid if payload.kind in {"payment", "earning_reversal"} else paid
    if payload.amount_cents > available:
        raise HTTPException(422, "Amount exceeds the recorded earned/unpaid or paid balance")
    entry = PartnerLedgerEntry(payable_id=row.id, kind=payload.kind, amount_cents=payload.amount_cents,
        occurred_on=payload.occurred_on, reference=payload.reference, reason=payload.reason,
        idempotency_key=payload.idempotency_key, request_fingerprint=digest, created_by_user_id=user.id, created_at=now())
    db.add(entry)
    row.record_version += 1
    audit(db, row.beneficiary_company_id, user, "earnings." + payload.kind, row.id,
        after={"amount_cents": payload.amount_cents, "reference": payload.reference})
    await db.flush()
    return {"entry_id": entry.id, "expected_version": row.record_version, "deduplicated": False}


async def get_lead(db, user, identity):
    await require_workspace(db, user)
    intake = await db.scalar(select(Intake).where(Intake.id == identity, intake_scope(user)).options(selectinload(Intake.bucket)))
    if not intake:
        raise HTTPException(404, "Referral file not found")
    link = await db.get(PartnerFileLink, identity)
    from app.services.file_economics_projection import intake_owners
    profile = (await intake_owners(db, [intake])).get(identity)
    assignee = link.assigned_user_id if link else intake.broker_id
    person = await db.get(User, assignee) if assignee else None
    if not (link or intake.referral_partner_company_id or person and person.referral_partner_company_id):
        raise HTTPException(409, "QC must assign this file to a referral firm")
    names = {assignee: person.name, ("company", assignee): person.referral_partner_company_id} if person else {}
    return lead_read(intake, link, profile, names)


async def revoke_agreement(db, user, identity, reason):
    require_desk(user)
    row = await db.get(PartnerCompensationAgreement, identity)
    if not row:
        raise HTTPException(404, "Compensation agreement not found")
    await db.get(ReferralPartnerCompany, row.company_id, with_for_update=True)
    row = await db.get(PartnerCompensationAgreement, identity, with_for_update=True, populate_existing=True)
    if row.status != "revoked":
        before = row.status
        row.status = "revoked"
        audit(db, row.company_id, user, "compensation.revoked", row.id, {"status": before}, {"reason": reason})
        await db.flush()
    return agreement_read(row)


def collection_binding_fingerprint(funding, cash):
    return fingerprint({"funding_id": funding.id, "version": funding.version,
        "amount": str(funding.actual_funded_amount), "date": funding.actual_funding_date,
        "party": funding.funding_party_name, "fee_obligation_id": cash.get("obligation_id"),
        "obligation_version": cash.get("record_version"), "collected_cents": cash.get("collected_cents"),
        "gross_fee_cents": cash.get("gross_fee_cents"), "currency": cash.get("currency")})


async def collection_evidence(db, user, intake_id):
    require_desk(user)
    intake = await db.get(Intake, intake_id)
    if not intake:
        raise HTTPException(404, "Referral file not found")
    from app.services import file_economics_projection as financing
    owners, contexts, _policies = await financing.intake_contexts(db, [intake])
    profile = owners.get(intake_id)
    if not profile:
        return {"profile_id": None, "current_funding": None, "obligations": [], "bindings": []}
    context = contexts[profile.id]
    ref, active, unresolved = financing._current_identity(profile, context)
    funding, _facility = financing._funding(profile, context, ref, active, unresolved)
    cash = (await collection_facts(db, [profile.id])).get(profile.id, [])
    bindings = (await db.scalars(select(PartnerCollectionBinding).where(PartnerCollectionBinding.intake_id == intake_id)
        .order_by(PartnerCollectionBinding.approved_at.desc()))).all()
    return {"profile_id": profile.id, "current_funding": {"id": funding.id, "version": funding.version,
        "actual_funded_amount": float(funding.actual_funded_amount), "actual_funding_date": funding.actual_funding_date,
        "reference": funding.funding_reference, "source": funding.source} if funding else None,
        "obligations": [{key: value for key, value in item.items() if key != "amount"} | {"id": item["obligation_id"]} for item in cash if item.get("complete")],
        "bindings": [{"id": row.id, "funding_confirmation_id": row.funding_confirmation_id,
            "fee_obligation_id": row.fee_obligation_id, "approved_at": row.approved_at} for row in bindings]}


async def bind_collection(db, user, intake_id, payload):
    require_desk(user)
    intake = await lock_earnings_sources(db, intake_id)
    link = await file_link(db, intake, user, create=True)
    digest = fingerprint(payload.model_dump(exclude={"idempotency_key"}))
    prior = await db.scalar(select(PartnerCollectionBinding).where(PartnerCollectionBinding.intake_id == intake_id,
        PartnerCollectionBinding.idempotency_key == payload.idempotency_key))
    if prior:
        if prior.request_fingerprint != digest:
            raise HTTPException(409, "Retry key belongs to a different collection review")
        return {"id": prior.id, "deduplicated": True}
    from app.models.payments import ActualFundingConfirmation, FeeObligation
    await db.get(ActualFundingConfirmation, payload.funding_confirmation_id, with_for_update=True)
    await db.get(FeeObligation, payload.fee_obligation_id, with_for_update=True)
    evidence = await collection_evidence(db, user, intake_id)
    funding = evidence["current_funding"]
    cash = next((row for row in evidence["obligations"] if row["id"] == str(payload.fee_obligation_id)), None)
    if not funding or funding["id"] != payload.funding_confirmation_id or funding["version"] != payload.expected_funding_version or not cash or cash["record_version"] != payload.expected_obligation_version:
        raise HTTPException(409, "Choose current verified funding and its same-profile settled QC obligation after review")
    record = await db.get(ActualFundingConfirmation, funding["id"])
    row = PartnerCollectionBinding(intake_id=intake_id, company_id=link.company_id,
        funding_confirmation_id=record.id, funding_version=record.version,
        fee_obligation_id=payload.fee_obligation_id, obligation_version=payload.expected_obligation_version,
        source_fingerprint=collection_binding_fingerprint(record, cash), reason=payload.reason,
        idempotency_key=payload.idempotency_key, request_fingerprint=digest, approved_by_user_id=user.id, approved_at=now())
    db.add(row)
    await db.flush()
    audit(db, link.company_id, user, "earnings.collection_bound", row.id,
        after={"funding_confirmation_id": str(record.id), "fee_obligation_id": str(payload.fee_obligation_id),
            "source_fingerprint": row.source_fingerprint, "reason": payload.reason, "eligibility_confirmed": True})
    return {"id": row.id, "deduplicated": False}
