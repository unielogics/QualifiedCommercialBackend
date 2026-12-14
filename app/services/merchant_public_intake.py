"""A merchant draft becomes submitted only after its report package is received."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, select, text

from app import request_context
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile, BucketRequestedDocument, BucketUploadLink
from app.models.client import Client
from app.models.file_team_member import SEAT_UNDERWRITER, FileTeamMember
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.merchant_application import MerchantApplicationFields
from app.services import business_profile, file_events, intake_lifecycle
from app.services.document_version_selection import latest_document_file_clause

SOURCE = "Merchant processing application"
UPLOAD_ONLY = "merchant_upload_only"
REQUIREMENT_KEY = "merchant_processing_reports"
_STARTS: dict[str, float] = {}
_LINK_KEY = "merchant_application_upload_link_id"
_STAMP_KEY = "merchant_application_start_stamp"
_MAX_FILES = 24
_NO_STORE = {"Cache-Control": "no-store"}
FIELD_KEYS = tuple(MerchantApplicationFields.model_fields)
STAFF_KEYS = (*FIELD_KEYS, "status", "created_at", "updated_at", "submitted_at", "required_periods",
              "report_coverage", "coverage_confirmed", "report_verification")


def now():
    return datetime.now(UTC)


def required_periods(application, *, at=None):
    if application.get("business_status") == "new":
        return []
    day = (at or now()).astimezone(ZoneInfo("America/New_York")).date()
    if application.get("report_basis") == "annual":
        return [str(day.year - 1)]
    month_index = day.year * 12 + day.month - 1
    return [f"{index // 12:04d}-{index % 12 + 1:02d}" for index in (month_index - 2, month_index - 1)]


def application_of(intake):
    data = (intake.intake_state or {}).get("merchant_application")
    return data if isinstance(data, dict) else {}


def staff_projection(value):
    if not isinstance(value, dict):
        return None
    result = {key: value[key] for key in STAFF_KEYS if key in value}
    if isinstance(result.get("report_coverage"), list):
        result["report_coverage"] = [{key: item[key] for key in ("file_id", "periods") if key in item}
                                     for item in result["report_coverage"] if isinstance(item, dict)]
    return result


def report_policy(application):
    if application.get("business_status") == "new":
        return {"required": False, "periods": [], "description": "New business: no prior processing reports are required."}
    return {"required": True, "periods": application.get("required_periods") or required_periods(application),
            "description": "Prior calendar-year merchant processing report OR the latest two completed monthly merchant processing reports. A combined report may cover both months."}


def _stamp(payload):
    data = payload.model_dump(mode="json", exclude={"idempotency_key"})
    data["email"] = data["email"].casefold()
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identifier(key):
    return uuid5(NAMESPACE_URL, f"https://qualifiedcommercial.com/public/merchant-processing/{key}")


def _unavailable():
    return HTTPException(404, "This merchant application is unavailable.", headers=_NO_STORE)


def token_for(reference, link):
    expires = link.expires_at.replace(tzinfo=link.expires_at.tzinfo or UTC) if link.expires_at else None
    if link.status != UPLOAD_ONLY or expires is None or expires <= now():
        return None
    return hmac.digest(link.token.encode(), f"merchant:application:{reference}".encode(), "sha256").hex()


async def reserved_link(db, intake, *, lock=False):
    try:
        link_id = UUID((intake.intake_state or {})[_LINK_KEY])
    except (KeyError, TypeError, ValueError):
        raise _unavailable() from None
    query = (select(BucketUploadLink).join(Bucket, Bucket.id == BucketUploadLink.bucket_id)
             .where(BucketUploadLink.id == link_id, BucketUploadLink.bucket_id == intake.bucket_id,
                    BucketUploadLink.status == UPLOAD_ONLY, Bucket.archived_at.is_(None)))
    link = await db.scalar(query.with_for_update(of=BucketUploadLink) if lock else query)
    if link is None:
        raise _unavailable()
    return link


async def authorize(db, reference, provided_token):
    if provided_token is None or not re.fullmatch(r"[0-9a-f]{64}", provided_token):
        raise _unavailable()
    intake = await db.scalar(select(PublicUnderwritingIntake).where(
        PublicUnderwritingIntake.id == reference, PublicUnderwritingIntake.archived_at.is_(None)
    ).with_for_update())
    if intake is None or not application_of(intake):
        raise _unavailable()
    link = await reserved_link(db, intake, lock=True)
    expected = token_for(reference, link)
    if expected is None or not hmac.compare_digest(expected, provided_token):
        raise _unavailable()
    return intake, link


def require_draft(intake):
    if application_of(intake).get("status") != "draft":
        raise HTTPException(409, "This merchant application has already been submitted.", headers=_NO_STORE)


async def receipt(db, intake, link, *, include_token=False):
    application = application_of(intake)
    files = list(await db.scalars(select(BucketFile).where(
        BucketFile.bucket_id == intake.bucket_id, BucketFile.upload_link_id == link.id,
        BucketFile.source_detail == SOURCE, BucketFile.deleted_at.is_(None), BucketFile.status == "uploaded",
        latest_document_file_clause(BucketFile.id),
    ).order_by(BucketFile.created_at, BucketFile.id)))
    result = {"reference": str(intake.id), "status": application["status"],
              "required_periods": application["required_periods"],
              "expires_at": link.expires_at.replace(tzinfo=link.expires_at.tzinfo or UTC).isoformat(),
              "files": [{"file_id": str(file.id), "file_name": file.file_name, "status": "uploaded"} for file in files]}
    if include_token:
        result["application_token"] = token_for(intake.id, link)
    if application.get("submitted_at"):
        result["submitted_at"] = application["submitted_at"]
    return result


async def _save_fields(db, intake, link, payload, *, initial=False):
    previous = application_of(intake)
    fields = payload.model_dump(mode="json", exclude={"idempotency_key"})
    fields["email"] = fields["email"].casefold()
    changed_package = (previous.get("business_status"), previous.get("report_basis")) != (
        fields["business_status"], fields["report_basis"])
    application = {**previous, **fields, "status": "draft", "updated_at": now().isoformat(),
                   "created_at": previous.get("created_at") or now().isoformat(),
                   "required_periods": required_periods(fields), "report_verification": "not_reviewed"}
    if changed_package:
        application.update(report_coverage=[], coverage_confirmed=False)
    intake.full_name, intake.email, intake.phone = payload.full_name, fields["email"], payload.phone
    intake.business_name, intake.preferred_language = payload.business_name, payload.locale
    state = dict(intake.intake_state or {})
    # Merchant industry is a typed activity label rather than the financing
    # questionnaire's broad selector. Preserve it on the contact projection;
    # Main Street's routing normalizer still maps unknown sectors to "other".
    partial_profile = business_profile.record(SimpleNamespace(business_website=payload.business_website), now=now()) or {}
    partial_profile.update(industry=payload.industry, captured_at=now().isoformat())
    state.update(merchant_application=application, funding_intent="merchant_services", lead_type="main_street",
                 business_profile=partial_profile, years_in_business=payload.years_in_business,
                 main_street_details={"intent": "merchant_services", "industry": payload.industry,
                     "years_in_business": payload.years_in_business,
                     "merchant_business_status": payload.business_status, "merchant_report_basis": payload.report_basis})
    state["signup_attribution"] = {key: fields[key] for key in ("source", "page", "campaign", "cta") if fields.get(key)}
    intake.intake_state = state
    link.recipient_name, link.recipient_email = payload.full_name, fields["email"]
    client = await db.get(Client, intake.client_id)
    if client is not None:
        client.name, client.email, client.phone = payload.full_name[:160], fields["email"], payload.phone
        client.language = "Spanish" if payload.locale == "es" else "English"
        client.lead_intake = {"business_name": payload.business_name, "lead_type": "main_street", "funding_intent": "merchant_services"}
    bucket = await db.get(Bucket, intake.bucket_id)
    bucket.name = f"{payload.business_name} Merchant Processing"[:180]
    bucket.client_name = payload.business_name
    bucket.ai_context = {"review_type": "main_street_v1", "funding_intent": "merchant_services", "intent": "merchant_services",
        "intent_kind": "non_lending", "merchant_report_policy": report_policy(application),
        "custom_instructions": "Merchant services application only. Review the applicant's processing setup and requested reports. Never request lending documents, ownership, a credit pull, an EIN, bank statements, tax returns, or a third processing-statement month. New businesses need no processing reports. Upload coverage is applicant-declared and still needs staff verification."}
    document = await db.scalar(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.requirement_key == REQUIREMENT_KEY
    ))
    if document is None:
        document = BucketRequestedDocument(bucket_id=intake.bucket_id, requirement_key=REQUIREMENT_KEY,
            name="Merchant processing reports", category="Merchant Processing", allow_multiple_files=True, is_custom=True)
        db.add(document)
    document.required = payload.business_status == "existing"
    document.description = report_policy(application)["description"]
    document.status = "requested" if document.required else "not_applicable"
    if not initial:
        profile = await db.scalar(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
        if profile is not None:
            profile.communication_locale = payload.locale
            profile.communication_locale_source = "borrower_selection"
    await db.flush()


async def start(db, payload, request):
    from app.routers import dealer_ai_intake as core
    from app.services import application_profiles
    from app.services.payment_authorization import primary_super_admin

    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                         {"key": "merchant-public-start:" + str(payload.idempotency_key)})
    existing = await db.get(PublicUnderwritingIntake, identifier(payload.idempotency_key))
    if existing is not None:
        if (existing.intake_state or {}).get(_STAMP_KEY) != _stamp(payload) or existing.archived_at is not None:
            raise HTTPException(409, "Choose a new application request or use your current application.", headers=_NO_STORE)
        link = await reserved_link(db, existing)
        if token_for(existing.id, link) is None:
            raise HTTPException(409, "Your application session expired. Start a new application.", headers=_NO_STORE)
        return await receipt(db, existing, link, include_token=True)
    core._throttle_or_429(_STARTS, request_context.client_ip(request) or "unknown", 10,
                         "Please wait a moment before starting another merchant application.")
    owner = await primary_super_admin(db)
    client = Client(id=uuid5(identifier(payload.idempotency_key), "client"), name=payload.full_name[:160],
        email=str(payload.email).casefold(), phone=payload.phone, source_channel="merchant_application",
        referral_source="merchant_application", lead_source="other", stage="lead", lead_temperature="warm",
        financing_support_needed="no", contact_permission="agent_will_introduce_first", relationship_context="new_lead",
        current_agent_id=owner.id if owner else None, originating_agent_id=owner.id if owner else None,
        client_experience_mode="self_directed", lead_intake={})
    bucket = Bucket(id=uuid4(), name="Merchant Processing", bucket_type="main_street_intake",
        purpose="Merchant processing application", name_sync_mode="linked", status="collecting_documents")
    db.add_all([client, bucket])
    await db.flush()
    link = BucketUploadLink(id=uuid4(), bucket_id=bucket.id, token=secrets.token_urlsafe(32),
        recipient_name=payload.full_name, recipient_email=str(payload.email).casefold(), status=UPLOAD_ONLY,
        expires_at=now() + timedelta(hours=24), allow_notes=False, can_use_ai_chat=False, can_view_ai_tasks=False)
    db.add(link)
    await db.flush()
    intake = PublicUnderwritingIntake(id=identifier(payload.idempotency_key), client_id=client.id, bucket_id=bucket.id,
        token_hash=secrets.token_hex(32), variant="main_street_v1", status="collecting", outcome_status="screening",
        source_kind="public_form", source_detail=SOURCE, full_name=payload.full_name, email=str(payload.email).casefold(),
        phone=payload.phone, business_name=payload.business_name, preferred_language=payload.locale,
        loan_purpose="Merchant processing", referral_source="merchant_application",
        assigned_underwriter_user_id=owner.id if owner else None,
        intake_state={_LINK_KEY: str(link.id), _STAMP_KEY: _stamp(payload), "messages": [],
            "legal_acceptance": {"merchant_contact_consent": True, "accepted_at": now().isoformat(), **core._request_audit(request)}})
    db.add(intake)
    await db.flush()
    await _save_fields(db, intake, link, payload, initial=True)
    profile = await application_profiles.provision_profile_for_intake(db, intake, seed_primary_owner=False,
                                                                     seed_origination_fee=False)
    profile.funding_category, profile.underwriting_status = "merchant_services", "screening"
    profile.communication_locale_source = "borrower_selection"
    if owner is not None:
        db.add(FileTeamMember(profile_id=profile.id, user_id=owner.id, seat=SEAT_UNDERWRITER))
    db.add(Activity(client_id=client.id, actor_label="public_merchant_application", kind="merchant.application_draft",
                    summary="Started a merchant application draft", payload={"intake_id": str(intake.id)}))
    await db.commit()
    return await receipt(db, intake, link, include_token=True)


async def save(db, intake, link, payload):
    require_draft(intake)
    await _save_fields(db, intake, link, payload)
    await db.commit()
    return await receipt(db, intake, link)


async def uploaded_file(db, intake, link, file_id, *, received=False):
    query = select(BucketFile).join(BucketRequestedDocument,
        BucketRequestedDocument.id == BucketFile.requested_document_id).where(
        BucketFile.id == file_id, BucketFile.bucket_id == intake.bucket_id, BucketFile.upload_link_id == link.id,
        BucketFile.source_kind == "public_form", BucketFile.source_detail == SOURCE, BucketFile.deleted_at.is_(None),
        BucketRequestedDocument.bucket_id == intake.bucket_id,
        BucketRequestedDocument.requirement_key == REQUIREMENT_KEY)
    if received:
        # Completion, not successful AI analysis, is the submission boundary.
        # A received replacement must still prevent an older copy being counted.
        query = query.where(latest_document_file_clause(BucketFile.id))
    return await db.scalar(query)


async def start_upload(db, intake, link, payload, request):
    from app.routers import dealer_ai_intake as core
    from app.routers.ultraflex_documents import UploadStart

    require_draft(intake)
    if application_of(intake)["business_status"] == "new":
        raise HTTPException(422, "New businesses do not need processing reports.", headers=_NO_STORE)
    document = await db.scalar(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.requirement_key == REQUIREMENT_KEY,
        BucketRequestedDocument.closed_at.is_(None), BucketRequestedDocument.status != "not_applicable"))
    if document is None:
        raise _unavailable()
    existing = await db.scalar(select(BucketFile).where(BucketFile.bucket_id == intake.bucket_id,
                                                      BucketFile.upload_idempotency_key == payload.idempotency_key))
    if existing is not None:
        if (existing.upload_link_id != link.id or existing.requested_document_id != document.id
                or existing.file_name != payload.file_name or existing.content_type != payload.content_type
                or existing.size_bytes != payload.size_bytes or existing.deleted_at is not None
                or existing.status not in {"uploading", "uploaded"}):
            raise HTTPException(409, "Choose the file again for a new upload.", headers=_NO_STORE)
        if existing.status == "uploaded":
            return UploadStart(file_id=existing.id, upload_url="", required_headers={}, already_uploaded=True)
    else:
        count = await db.scalar(select(func.count()).select_from(BucketFile).where(
            BucketFile.upload_link_id == link.id, BucketFile.deleted_at.is_(None),
            BucketFile.status.in_(("uploading", "uploaded"))))
        if count >= _MAX_FILES:
            raise HTTPException(409, "This application has reached its upload limit.", headers=_NO_STORE)
    result = await core._start_upload(db, intake, core.DealerFileUploadInit(
        requested_document_id=document.id, idempotency_key=payload.idempotency_key,
        file_name=payload.file_name, content_type=payload.content_type, size_bytes=payload.size_bytes), request,
        actor_name=intake.full_name, actor_email=intake.email, source_kind="public_form", source_detail=SOURCE,
        bind_size=True, upload_link=link)
    return UploadStart(file_id=result.file_id, upload_url=result.upload_url, required_headers=result.required_headers,
                       already_uploaded=result.already_uploaded)


async def complete_upload(db, intake, link, file_id, request):
    from app.routers import dealer_ai_intake as core

    require_draft(intake)
    file = await uploaded_file(db, intake, link, file_id)
    if file is None:
        raise _unavailable()
    if file.status != "uploaded":
        await core._complete_upload(db, intake, core.DealerUploadComplete(file_id=file_id), request,
                                    actor_name=intake.full_name, actor_email=intake.email, upload_link=link)
    return {"file_id": str(file_id), "status": "uploaded"}


async def submit(db, intake, link, payload, request):
    application = application_of(intake)
    if application.get("status") == "submitted":
        return await receipt(db, intake, link)
    require_draft(intake)
    MerchantApplicationFields.model_validate({key: application[key] for key in FIELD_KEYS if key in application})
    expected = set(application["required_periods"])
    covered = set()
    coverage = []
    for item in payload.report_coverage:
        file = await uploaded_file(db, intake, link, item.file_id, received=True)
        periods = set(item.periods)
        if (file is None or file.status != "uploaded" or not periods or not periods <= expected
                or len(periods) != len(item.periods)):
            raise HTTPException(422, "Select completed reports for the required periods.", headers=_NO_STORE)
        coverage.append({"file_id": str(item.file_id), "periods": sorted(periods)})
        covered |= periods
    if expected and (not payload.coverage_confirmed or covered != expected):
        raise HTTPException(422, "Upload and confirm the prior-year report or both required monthly reports.", headers=_NO_STORE)
    application = {**application, "status": "submitted", "submitted_at": now().isoformat(),
                   "updated_at": now().isoformat(), "report_coverage": coverage,
                   "coverage_confirmed": payload.coverage_confirmed, "report_verification": "not_reviewed"}
    intake.intake_state = {**intake.intake_state, "merchant_application": application,
                           "client_application_submitted_at": application["submitted_at"]}
    profile = await db.scalar(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id).with_for_update())
    profile.underwriting_status = "submitted"
    document = await db.scalar(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.requirement_key == REQUIREMENT_KEY))
    if document is not None:
        document.status = "uploaded" if expected else "not_applicable"
    intake_lifecycle.sync_intake_from_underwriting(intake, "submitted")
    db.add(Activity(client_id=intake.client_id, actor_label="public_merchant_application", kind="merchant.application_submitted",
        summary="Submitted merchant processing application", payload={"intake_id": str(intake.id),
            "business_status": application["business_status"], "report_basis": application["report_basis"]}))
    await file_events.emit(db, profile=profile, kind="merchant.application_submitted", visibility=file_events.VISIBILITY_DESK,
        title="Merchant application submitted", actor_label=intake.full_name, target_type="merchant_application",
        target_id=intake.id, meta={"report_basis": application["report_basis"], "reports_received": len(coverage)})
    from app.services import email_marketing
    await email_marketing.enroll(db, email=intake.email, consent=application["email_marketing_consent"],
        source="merchant_application", program="merchant_services", outcome="submitted", client_id=intake.client_id,
        intake_id=intake.id, locale=application["locale"])
    await db.commit()
    return await receipt(db, intake, link)
