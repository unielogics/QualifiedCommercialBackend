"""File-scoped communications for the AI Intake workspace.

The secure room remains the canonical client chat. This router adds the two
provider-backed capabilities the operator workspace was missing: auditable SMS
delivery on that chat and mailbox-owned email threads for the application file.
"""

# FastAPI dependencies intentionally use callable defaults.
# ruff: noqa: B008

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.dealer_os.models import DealerRepInboxMessage, DealerRepInboxThread, DealerSmsConsent
from app.dealer_os.schemas import SmsConsentIn, SmsConsentOut, SmsDisclosureOut
from app.dealer_os.services import consent_delivery
from app.dealer_os.services import sms_consent as sms_consent_svc
from app.dealer_os.services import storage as dealer_storage
from app.deps import CurrentUser
from app.enums import Role
from app.models.application_profile import ApplicationOwner, ApplicationProfile
from app.models.application_terms import ApplicationTermSheet
from app.models.bucket import BucketFile
from app.models.client import Client
from app.models.communication_dispatch import CommunicationDispatch
from app.models.lender import Lender
from app.models.merchant_processing_offer import MerchantProcessingOffer
from app.models.message_send import MessageSend
from app.models.production_package import ProductionPackage, ProductionTermSheet
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.user import User
from app.qc_address import current_qc_footer
from app.routers import application_profiles as profile_routes
from app.schemas.application_profile import FileCreditInviteRequest, VerificationInvitationCreate
from app.schemas.communication import CommunicationImage, UnifiedCommunicationCompose
from app.services import application_profiles as profiles
from app.services import (
    application_terms,
    communication_delivery,
    communication_images,
    file_contacts,
    inline_images,
    production_term_sheets,
    provenance,
)
from app.services import merchant_processing as merchant_offers
from app.services.application_terms_pdf import filename_for as application_terms_filename
from app.services.application_terms_pdf import render_terms_pdf
from app.services.contact_safety import is_retired_phone, support_copy
from app.services.merchant_offer_pdf import filename_for as merchant_offer_filename
from app.services.merchant_offer_pdf import render_merchant_offer_pdf
from app.services.messaging import outbox
from app.services.production_term_sheet_pdf import filename_for as production_terms_filename
from app.services.production_term_sheet_pdf import render_term_sheet_pdf
from app.services.sms import is_opted_out, sms_available, unavailable_reason

router = APIRouter(prefix="/application-profiles", tags=["application-communications"])

MAX_EMAIL_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_EMAIL_ATTACHMENTS_TOTAL_BYTES = 6 * 1024 * 1024
DIRECT_CONTACT_SUPPRESSION_REASON = (
    "Direct client contact is suppressed on this referral-managed file. "
    "Route the email through the referring professional."
)
MERCHANT_EMAIL_ATTACHMENT_STATUSES = frozenset(
    {merchant_offers.STATUS_EXTRACTED, *merchant_offers.CLIENT_VISIBLE_STATUSES}
)


def _require_operator(user: User) -> None:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Underwriting role required")


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first[:64]
    return request.client.host[:64] if request.client else None


def _email(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


def _subject_key(value: str) -> str:
    value = value.strip().lower()
    while re.match(r"^(re|fw|fwd)\s*:", value):
        value = re.sub(r"^(re|fw|fwd)\s*:\s*", "", value)
    return " ".join(value.split())[:200]


class ApplicationCommunicationContact(BaseModel):
    id: str
    kind: Literal["client", "owner"]
    name: str
    email: str | None = None
    phone: str | None = None
    is_primary: bool = False
    owner_id: UUID | None = None
    credit_required: bool = False


class ApplicationSmsState(BaseModel):
    phone: str | None = None
    can_send: bool = False
    direct_client_contact_suppressed: bool = False
    suppression_reason: str | None = None
    delivery_enabled: bool = False
    transactional_consented: bool = False
    marketing_consented: bool = False
    opted_out: bool = False
    provider_available: bool = False
    blocked_reason: str | None = None
    grants: list[SmsConsentOut] = Field(default_factory=list)
    #: What the client chose when they started the application, kept whether
    #: they agreed or not: {"transactional": bool, "marketing": bool,
    #: "asked_at": iso or None}. None when the file predates the choice.
    onboarding_choice: dict | None = None


class ApplicationSmsPreferencePatch(BaseModel):
    enabled: bool


class ApplicationEmailThreadRead(BaseModel):
    id: UUID
    subject: str
    owner_user_id: UUID | None = None
    owner_name: str | None = None
    owner_email: str | None = None
    to_email: str
    cc_emails: list[str] = Field(default_factory=list)
    participant_names: list[str] = Field(default_factory=list)
    last_message_at: datetime | None = None
    unread_count: int = 0
    can_reply: bool = False
    created_at: datetime


class ApplicationEmailMessageRead(BaseModel):
    id: UUID
    thread_id: UUID
    direction: Literal["inbound", "outbound"]
    subject: str | None = None
    body: str
    sender: str | None = None
    recipient: str | None = None
    cc_emails: list[str] = Field(default_factory=list)
    provider: str | None = None
    delivery_status: str
    delivery_detail: str | None = None
    delivery: dict | None = None
    retry_of_message_id: UUID | None = None
    attachment_names: list[str] = Field(default_factory=list)
    images: list[CommunicationImage] = Field(default_factory=list)
    created_at: datetime


class ApplicationEmailThreadDetail(BaseModel):
    thread: ApplicationEmailThreadRead
    messages: list[ApplicationEmailMessageRead]
    delivery_warning: str | None = None
    delivery: dict | None = None
    dispatch_id: UUID | None = None


class MerchantOfferEmailAttachmentRef(BaseModel):
    kind: Literal["merchant_offer"]
    offer_id: UUID
    expected_version: int = Field(ge=1)


class ProductionTermSheetEmailAttachmentRef(BaseModel):
    kind: Literal["production_term_sheet"]
    term_sheet_id: UUID
    expected_version: int = Field(ge=1)


class ApplicationTermSheetEmailAttachmentRef(BaseModel):
    kind: Literal["application_term_sheet"]
    term_sheet_id: UUID
    expected_version: int = Field(ge=1)


class EvidenceFileEmailAttachmentRef(BaseModel):
    kind: Literal["evidence_file"]
    file_id: UUID


ApplicationEmailAttachmentRef = Annotated[
    MerchantOfferEmailAttachmentRef
    | ProductionTermSheetEmailAttachmentRef
    | ApplicationTermSheetEmailAttachmentRef
    | EvidenceFileEmailAttachmentRef,
    Field(discriminator="kind"),
]


class ApplicationEmailAttachmentOption(BaseModel):
    kind: Literal[
        "merchant_offer", "production_term_sheet", "application_term_sheet", "evidence_file"
    ]
    id: UUID
    label: str
    file_name: str
    content_type: str
    size_bytes: int | None = None
    expected_version: int | None = None
    created_at: datetime | None = None
    preview_path: str | None = None


class ApplicationEmailAttachmentOptions(BaseModel):
    direct_client_contact_suppressed: bool = False
    suppression_reason: str | None = None
    options: list[ApplicationEmailAttachmentOption] = Field(default_factory=list)


class ApplicationEmailCreate(UnifiedCommunicationCompose):
    idempotency_key: UUID | None = None
    to_contact_id: str = Field(min_length=1, max_length=80)
    cc_contact_ids: list[str] = Field(default_factory=list, max_length=8)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=10000)
    attachments: list[ApplicationEmailAttachmentRef] = Field(default_factory=list, max_length=10)


class ApplicationEmailReply(UnifiedCommunicationCompose):
    idempotency_key: UUID | None = None
    body: str = Field(default="", max_length=10000)
    attachments: list[ApplicationEmailAttachmentRef] = Field(default_factory=list, max_length=10)


class ApplicationCommunicationLinkOption(BaseModel):
    key: str
    kind: Literal["business_banking", "financial_form", "credit_authorization"]
    label: str
    form_kind: str | None = None
    owner_id: UUID | None = None
    recipient_contact_id: str | None = None
    enabled: bool = True
    disabled_reason: str | None = None


class ApplicationCommunicationLinkCreate(BaseModel):
    kind: Literal["business_banking", "financial_form", "credit_authorization"]
    form_kind: Literal["packet", "p_and_l", "balance_sheet", "debt_schedule", "pfs"] | None = None
    owner_id: UUID | None = None


class ApplicationCommunicationLinkRead(BaseModel):
    label: str
    url: str
    expires_at: datetime | None = None
    required_recipient_contact_id: str | None = None
    required_recipient_email: str | None = None
    exclusive_recipient: bool = False


async def _load_profile(db: AsyncSession, profile_id: UUID, user: User) -> ApplicationProfile:
    _require_operator(user)
    return await profiles.load_profile(db, profile_id, user)


async def _contacts(
    db: AsyncSession, profile: ApplicationProfile
) -> tuple[list[ApplicationCommunicationContact], list[ApplicationOwner]]:
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    owners = await profiles.owner_rows(db, profile)
    client_name = (
        (intake.full_name if intake else None) or (client.name if client else None) or "Client"
    )
    client_email = _email((intake.email if intake else None) or (client.email if client else None))
    client_phone = (intake.phone if intake else None) or (client.phone if client else None)
    if not client_email and getattr(profile, "dealer_id", None):
        sources = await file_contacts.load_sources(db, profile)
        primary = await file_contacts.client_recipient(db, profile, sources)
        client_email = _email(primary.email)
        client_name = primary.name or client_name
        client_phone = client_phone or (sources.dealer.phone if sources.dealer else None)
    rows = [
        ApplicationCommunicationContact(
            id="client",
            kind="client",
            name=client_name,
            email=client_email,
            phone=client_phone,
            is_primary=True,
        )
    ]
    seen = {client_email} if client_email else set()
    for owner in owners:
        owner_email = _email(owner.email)
        # One recipient choice per actual mailbox. Credit links still resolve
        # to this canonical contact when an owner shares the client's email.
        if owner_email and owner_email in seen:
            continue
        if owner_email:
            seen.add(owner_email)
        rows.append(
            ApplicationCommunicationContact(
                id=f"owner:{owner.id}",
                kind="owner",
                name=owner.full_name,
                email=owner_email,
                phone=owner.phone,
                owner_id=owner.id,
                credit_required=bool(owner.credit_required),
            )
        )
    return rows, owners


async def _direct_client_contact_suppressed(db: AsyncSession, profile: ApplicationProfile) -> bool:
    sources = await file_contacts.load_sources(db, profile)
    return bool(sources.intake and sources.intake.client_contact_suppressed)


async def _enforce_direct_client_contact(db: AsyncSession, profile: ApplicationProfile) -> None:
    if await _direct_client_contact_suppressed(db, profile):
        raise HTTPException(status.HTTP_409_CONFLICT, DIRECT_CONTACT_SUPPRESSION_REASON)


def _safe_attachment_filename(value: str) -> str:
    name = re.sub(r"[\\/\x00-\x1f]", "_", (value or "").strip()).strip(" .")
    return name[:200] or "attachment.bin"


async def _merchant_partner_name(db: AsyncSession, offer: MerchantProcessingOffer) -> str | None:
    lender = await db.get(Lender, offer.lender_id) if offer.lender_id else None
    return lender.name if lender else (offer.terms or {}).get("provider_name")


async def _production_pdf_context(
    db: AsyncSession, profile: ApplicationProfile
) -> tuple[str, str | None, str]:
    sources = await file_contacts.load_sources(db, profile)
    recipient = await file_contacts.client_recipient(db, profile, sources)
    sponsor_name = "UrChoice"
    package = (
        await db.execute(
            select(ProductionPackage)
            .where(
                ProductionPackage.profile_id == profile.id,
                ProductionPackage.stage == 1,
                ProductionPackage.status != "void",
            )
            .order_by(ProductionPackage.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if package is not None and package.sponsor_company_id:
        sponsor = await db.get(ReferralPartnerCompany, package.sponsor_company_id)
        if sponsor is not None and sponsor.name.strip():
            sponsor_name = sponsor.name.strip()
    return file_contacts.business_label(sources), recipient.name, sponsor_name


async def _raw_merchant_offer_file_ids(db: AsyncSession, profile_id: UUID) -> set[UUID]:
    values = (
        (
            await db.execute(
                select(MerchantProcessingOffer.source_file_id).where(
                    MerchantProcessingOffer.profile_id == profile_id,
                    MerchantProcessingOffer.source_file_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return {value for value in values if value is not None}


async def _email_attachment_options(
    db: AsyncSession, profile: ApplicationProfile
) -> ApplicationEmailAttachmentOptions:
    suppressed = await _direct_client_contact_suppressed(db, profile)
    options: list[ApplicationEmailAttachmentOption] = []
    sources = await file_contacts.load_sources(db, profile)
    business_name = file_contacts.business_label(sources)

    offer = await merchant_offers.current_offer(db, profile.id)
    if offer is not None and offer.status in MERCHANT_EMAIL_ATTACHMENT_STATUSES:
        options.append(
            ApplicationEmailAttachmentOption(
                kind="merchant_offer",
                id=offer.id,
                label=f"Merchant processing offer v{offer.terms_version}",
                file_name=merchant_offer_filename(offer, business_name),
                content_type="application/pdf",
                expected_version=offer.terms_version,
            )
        )

    sheet = await production_term_sheets.current_sheet(db, profile.id)
    if sheet is not None:
        options.append(
            ApplicationEmailAttachmentOption(
                kind="production_term_sheet",
                id=sheet.id,
                label=f"Client loan terms v{sheet.version}",
                file_name=production_terms_filename(sheet, business_name),
                content_type="application/pdf",
                expected_version=sheet.version,
            )
        )

    application_sheet = await application_terms.current_term_sheet(db, profile.id)
    if application_sheet is not None:
        options.append(
            ApplicationEmailAttachmentOption(
                kind="application_term_sheet",
                id=application_sheet.id,
                label=f"Application financing terms v{application_sheet.version}",
                file_name=application_terms_filename(application_sheet, business_name),
                content_type="application/pdf",
                expected_version=application_sheet.version,
            )
        )

    evidence = await profiles.evidence_state(db, profile)
    raw_offer_ids = await _raw_merchant_offer_file_ids(db, profile.id)
    for item in evidence.files:
        file = await db.get(BucketFile, item.id)
        if (
            file is None
            or file.id in raw_offer_ids
            or merchant_offers.is_offer_document(file)
            or provenance.is_internal_package_output(file)
            or file.status != "uploaded"
            or file.deleted_at is not None
            or int(file.size_bytes or 0) > MAX_EMAIL_ATTACHMENT_BYTES
        ):
            continue
        options.append(
            ApplicationEmailAttachmentOption(
                kind="evidence_file",
                id=file.id,
                label=file.file_name,
                file_name=_safe_attachment_filename(file.file_name),
                content_type=file.content_type or "application/octet-stream",
                size_bytes=int(file.size_bytes or 0),
                created_at=getattr(file, "created_at", None),
                preview_path=f"/application-profiles/{profile.id}/evidence/files/{file.id}/url",
            )
        )
    return ApplicationEmailAttachmentOptions(
        direct_client_contact_suppressed=suppressed,
        suppression_reason=DIRECT_CONTACT_SUPPRESSION_REASON if suppressed else None,
        options=options,
    )


async def _resolve_email_attachments(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    refs: list[ApplicationEmailAttachmentRef],
) -> tuple[list[tuple[str, bytes, str]], list[dict[str, object]]]:
    """Resolve untrusted typed references into exact, audited MIME parts."""

    if not refs:
        return [], []
    evidence_ids = {item.id for item in (await profiles.evidence_state(db, profile)).files}
    raw_offer_ids = await _raw_merchant_offer_file_ids(db, profile.id)
    sources = await file_contacts.load_sources(db, profile)
    business_name = file_contacts.business_label(sources)
    attachments: list[tuple[str, bytes, str]] = []
    manifest: list[dict[str, object]] = []
    seen: set[tuple[str, UUID]] = set()
    total_bytes = 0

    for ref in refs:
        if ref.kind == "merchant_offer":
            key = (ref.kind, ref.offer_id)
        elif ref.kind in {"production_term_sheet", "application_term_sheet"}:
            key = (ref.kind, ref.term_sheet_id)
        else:
            key = (ref.kind, ref.file_id)
        if key in seen:
            continue
        seen.add(key)

        source_version: int | None = None
        if ref.kind == "merchant_offer":
            offer = await merchant_offers.current_offer(db, profile.id)
            if offer is None or offer.id != ref.offer_id:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "A newer merchant offer is available. Reload the email before sending.",
                )
            offer = await db.get(MerchantProcessingOffer, offer.id, with_for_update=True)
            if offer is None or offer.status not in MERCHANT_EMAIL_ATTACHMENT_STATUSES:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "The merchant offer is no longer ready for client email. Reload the email before sending.",
                )
            if offer.terms_version != ref.expected_version:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "The merchant offer changed. Reload the email before sending.",
                )
            partner_name = await _merchant_partner_name(db, offer)
            try:
                data = await asyncio.to_thread(
                    render_merchant_offer_pdf,
                    offer,
                    business_name=business_name,
                    partner_name=partner_name,
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The client-safe merchant offer PDF could not be rendered.",
                ) from exc
            filename = merchant_offer_filename(offer, business_name)
            content_type = "application/pdf"
            source_id = offer.id
            source_version = offer.terms_version
        elif ref.kind == "production_term_sheet":
            sheet = await production_term_sheets.current_sheet(db, profile.id)
            if sheet is None or sheet.id != ref.term_sheet_id or sheet.status != "current":
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "A newer loan-terms version is available. Reload the email before sending.",
                )
            sheet = await db.get(ProductionTermSheet, sheet.id, with_for_update=True)
            if sheet is None or sheet.status != "current":
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "A newer loan-terms version is available. Reload the email before sending.",
                )
            if sheet.version != ref.expected_version:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "A newer loan-terms version is available. Reload the email before sending.",
                )
            business, client_name, sponsor_name = await _production_pdf_context(db, profile)
            try:
                data = await asyncio.to_thread(
                    render_term_sheet_pdf,
                    sheet,
                    business_name=business,
                    client_name=client_name,
                    sponsor_name=sponsor_name,
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The client loan-terms PDF could not be rendered.",
                ) from exc
            filename = production_terms_filename(sheet, business)
            content_type = "application/pdf"
            source_id = sheet.id
            source_version = sheet.version
        elif ref.kind == "application_term_sheet":
            sheet = await application_terms.current_term_sheet(db, profile.id)
            if sheet is None or sheet.id != ref.term_sheet_id or not sheet.is_current:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "A newer application term sheet is available. Reload the email before sending.",
                )
            sheet = await db.get(ApplicationTermSheet, sheet.id, with_for_update=True)
            if sheet is None or not sheet.is_current or sheet.version != ref.expected_version:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "The application terms changed. Reload the email before sending.",
                )
            sources = await file_contacts.load_sources(db, profile)
            recipient = await file_contacts.client_recipient(db, profile, sources)
            application_terms.issue(sheet)
            try:
                if sheet.issued_pdf_bytes:
                    data = bytes(sheet.issued_pdf_bytes)
                else:
                    data = await asyncio.to_thread(
                        render_terms_pdf,
                        sheet,
                        business_name=file_contacts.business_label(sources),
                        client_name=recipient.name,
                    )
                    sheet.issued_pdf_bytes = data
                    sheet.issued_pdf_sha256 = hashlib.sha256(data).hexdigest()
                    sheet.issued_filename = application_terms_filename(
                        sheet, file_contacts.business_label(sources)
                    )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The application term sheet PDF could not be rendered.",
                ) from exc
            filename = application_terms_filename(sheet, file_contacts.business_label(sources))
            content_type = "application/pdf"
            source_id = sheet.id
            source_version = sheet.version
        else:
            if ref.file_id not in evidence_ids:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "A selected attachment is not available on this application file.",
                )
            file = await db.get(BucketFile, ref.file_id, with_for_update=True)
            if file is None or file.status != "uploaded" or file.deleted_at is not None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "A selected attachment is no longer available.",
                )
            if (
                file.id in raw_offer_ids
                or merchant_offers.is_offer_document(file)
                or provenance.is_internal_package_output(file)
            ):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "This internal underwriting document cannot be sent to the client.",
                )
            if int(file.size_bytes or 0) > MAX_EMAIL_ATTACHMENT_BYTES:
                raise HTTPException(
                    status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    f"{file.file_name} is too large to attach to an email.",
                )
            data = await asyncio.to_thread(dealer_storage.get_bytes, file.s3_key)
            if data is None:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    f"{file.file_name} could not be read from secure storage.",
                )
            filename = _safe_attachment_filename(file.file_name)
            content_type = file.content_type or "application/octet-stream"
            source_id = file.id

        if len(data) > MAX_EMAIL_ATTACHMENT_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"{filename} is too large to attach to an email.",
            )
        total_bytes += len(data)
        if total_bytes > MAX_EMAIL_ATTACHMENTS_TOTAL_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                "The selected attachments are too large to send in one email.",
            )
        digest = hashlib.sha256(data).hexdigest()
        attachments.append((filename, data, content_type))
        manifest.append(
            {
                "kind": ref.kind,
                "source_id": str(source_id),
                "version": source_version,
                "file_name": filename,
                "content_type": content_type,
                "size_bytes": len(data),
                "sha256": digest,
            }
        )
    return attachments, manifest


def _contact_for_owner(
    contacts: list[ApplicationCommunicationContact], owner: ApplicationOwner
) -> ApplicationCommunicationContact | None:
    exact = next((item for item in contacts if item.owner_id == owner.id), None)
    if exact:
        return exact
    owner_email = _email(owner.email)
    return next((item for item in contacts if item.email == owner_email), None)


def _onboarding_choice(intake: PublicUnderwritingIntake | None) -> dict | None:
    """What the client ticked, or declined, on the first screen of the file."""
    legal = ((intake.intake_state or {}).get("legal_acceptance") or {}) if intake else {}
    choices = legal.get("sms_choices")
    if not isinstance(choices, dict):
        return None
    return {
        "transactional": bool(choices.get("transactional")),
        "marketing": bool(choices.get("marketing")),
        "asked_at": legal.get("timestamp"),
    }


async def _sms_state(db: AsyncSession, profile: ApplicationProfile) -> ApplicationSmsState:
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    onboarding_choice = _onboarding_choice(intake)
    client = await db.get(Client, profile.client_id) if profile.client_id else None
    phone = (consent_delivery.normalize_phone(intake.phone if intake else None)
             or consent_delivery.normalize_phone(client.phone if client else None))
    if not phone and getattr(profile, "dealer_id", None):
        from app.services.servicing_communications import resolve_collection_recipient

        phone = (await resolve_collection_recipient(db, profile))["phone"]
    suppressed = bool(intake and getattr(intake, "client_contact_suppressed", False))
    suppression_reason = DIRECT_CONTACT_SUPPRESSION_REASON if suppressed else None
    grants = list(
        (
            await db.execute(
                select(DealerSmsConsent)
                .where(DealerSmsConsent.profile_id == profile.id)
                .order_by(DealerSmsConsent.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    provider_ready = sms_available()
    if not phone:
        return ApplicationSmsState(
            phone=None,
            delivery_enabled=profile.client_sms_delivery_enabled,
            provider_available=provider_ready,
            blocked_reason=suppression_reason or "No mobile number is on this file.",
            direct_client_contact_suppressed=suppressed,
            suppression_reason=suppression_reason,
            grants=grants,
            onboarding_choice=onboarding_choice,
        )
    opted_out = await is_opted_out(db, phone)
    transactional = await sms_consent_svc.consent_for(db, phone_e164=phone, kind="transactional")
    marketing = await sms_consent_svc.consent_for(db, phone_e164=phone, kind="marketing")
    reason = None
    if suppressed:
        reason = suppression_reason
    elif opted_out:
        reason = "This number opted out of text messages."
    elif transactional is None:
        reason = "Transactional SMS consent is required."
    elif not provider_ready:
        reason = unavailable_reason() or "SMS delivery is not configured."
    return ApplicationSmsState(
        phone=phone,
        can_send=bool(transactional and not opted_out and provider_ready and not suppressed),
        direct_client_contact_suppressed=suppressed,
        suppression_reason=suppression_reason,
        delivery_enabled=profile.client_sms_delivery_enabled,
        transactional_consented=transactional is not None,
        marketing_consented=marketing is not None,
        opted_out=opted_out,
        provider_available=provider_ready,
        blocked_reason=reason,
        grants=grants,
        onboarding_choice=onboarding_choice,
    )


@router.get(
    "/{profile_id}/communications/contacts", response_model=list[ApplicationCommunicationContact]
)
async def list_application_communication_contacts(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[ApplicationCommunicationContact]:
    profile = await _load_profile(db, profile_id, user)
    contacts, _ = await _contacts(db, profile)
    return contacts


@router.get("/{profile_id}/communications/sms-disclosure", response_model=SmsDisclosureOut)
async def get_application_sms_disclosure(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> SmsDisclosureOut:
    await _load_profile(db, profile_id, user)
    return SmsDisclosureOut(**asdict(sms_consent_svc.disclosure()))


@router.get("/{profile_id}/communications/sms-consent", response_model=ApplicationSmsState)
async def get_application_sms_consent(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationSmsState:
    profile = await _load_profile(db, profile_id, user)
    return await _sms_state(db, profile)


@router.patch(
    "/{profile_id}/communications/sms-preference",
    response_model=ApplicationSmsState,
)
async def update_application_sms_preference(
    profile_id: UUID,
    payload: ApplicationSmsPreferencePatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationSmsState:
    profile = await _load_profile(db, profile_id, user)
    profile.client_sms_delivery_enabled = payload.enabled
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "sms.delivery_enabled" if payload.enabled else "sms.delivery_disabled",
        f"{'Enabled' if payload.enabled else 'Disabled'} persistent SMS delivery for client replies",
        metadata={"enabled": payload.enabled},
    )
    await db.commit()
    return await _sms_state(db, profile)


@router.post(
    "/{profile_id}/communications/sms-consent",
    response_model=ApplicationSmsState,
    status_code=status.HTTP_201_CREATED,
)
async def capture_application_sms_consent(
    profile_id: UUID,
    payload: SmsConsentIn,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationSmsState:
    profile = await _load_profile(db, profile_id, user)
    current = await _sms_state(db, profile)
    if current.direct_client_contact_suppressed or current.opted_out:
        raise HTTPException(409, current.blocked_reason or "This contact cannot grant SMS consent through staff controls.")
    phone = consent_delivery.normalize_phone(payload.phone)
    if not current.phone or phone != current.phone:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Consent must be captured for the mobile number currently on this file.",
        )
    if not (payload.transactional or payload.marketing):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select at least one SMS consent type.")
    if not payload.accepted_legal:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "The Terms and Privacy Policy must be accepted before SMS consent can be recorded.",
        )
    for kind, enabled in (
        ("transactional", payload.transactional),
        ("marketing", payload.marketing),
    ):
        if enabled:
            await sms_consent_svc.record_consent(
                db,
                dealer_id=None,
                profile_id=profile.id,
                phone_e164=phone,
                kind=kind,
                method=payload.method,
                captured_by_user_id=user.id,
                captured_by_name=user.name,
                consenter_name=payload.consenter_name,
                ip_address=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
    await profiles.log_profile_action(
        db,
        profile,
        user,
        "sms.consent_captured",
        "Recorded client SMS consent",
        metadata={
            "phone": phone,
            "transactional": payload.transactional,
            "marketing": payload.marketing,
            "method": payload.method,
        },
    )
    await db.commit()
    return await _sms_state(db, profile)


async def _thread_read(
    db: AsyncSession,
    thread: DealerRepInboxThread,
    user: User,
    contacts: list[ApplicationCommunicationContact],
) -> ApplicationEmailThreadRead:
    owner = await db.get(User, thread.owner_user_id) if thread.owner_user_id else None
    emails = [_email(str(value)) for value in (thread.participant_emails or [])]
    emails = [value for value in emails if value]
    names_by_email = {item.email: item.name for item in contacts if item.email}
    return ApplicationEmailThreadRead(
        id=thread.id,
        subject=thread.subject,
        owner_user_id=thread.owner_user_id,
        owner_name=owner.name if owner else None,
        owner_email=owner.email if owner else None,
        to_email=emails[0] if emails else "",
        cc_emails=emails[1:],
        participant_names=[names_by_email.get(value, value) for value in emails],
        last_message_at=thread.last_message_at,
        unread_count=int(thread.unread_count or 0) if thread.owner_user_id == user.id else 0,
        can_reply=thread.owner_user_id == user.id,
        created_at=thread.created_at,
    )


async def _thread_detail(
    db: AsyncSession,
    profile: ApplicationProfile,
    thread: DealerRepInboxThread,
    user: User,
) -> ApplicationEmailThreadDetail:
    contacts, _ = await _contacts(db, profile)
    messages = list(
        (
            await db.execute(
                select(DealerRepInboxMessage)
                .where(DealerRepInboxMessage.thread_id == thread.id)
                .order_by(DealerRepInboxMessage.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    send_ids = [item.message_send_id for item in messages if item.message_send_id]
    sends = {}
    if send_ids:
        sends = {
            row.id: row
            for row in (await db.execute(select(MessageSend).where(MessageSend.id.in_(send_ids))))
            .scalars()
            .all()
        }
    message_images = await inline_images.hydrate(db, "rep_inbox_message", [str(item.id) for item in messages])
    failed_ids = [item.id for item in messages if item.direction == "outbound" and item.delivery_status in {"failed", "blocked"}]
    children = await communication_delivery.retry_children(db, "email_message", failed_ids)
    retry_sources = {row.email_message_id: row.retry_of_id for row in children.values() if row.email_message_id}
    approved_emails = {_email(contact.email) for contact in contacts if contact.email}
    suppressed = await _direct_client_contact_suppressed(db, profile)
    return ApplicationEmailThreadDetail(
        thread=await _thread_read(db, thread, user, contacts),
        messages=[
            ApplicationEmailMessageRead(
                id=item.id,
                thread_id=item.thread_id,
                direction=item.direction,
                subject=item.subject,
                body=item.body,
                sender=item.sender,
                recipient=item.recipient,
                cc_emails=[str(value) for value in (item.cc_emails or [])],
                provider=item.provider,
                delivery_status=(
                    sends[item.message_send_id].status
                    if item.message_send_id in sends
                    else item.delivery_status
                ),
                delivery_detail=(
                    sends[item.message_send_id].detail
                    if item.message_send_id in sends
                    else item.provider_error
                ),
                delivery=communication_delivery.delivery_state(
                    "received" if item.direction == "inbound" else sends[item.message_send_id].status if item.message_send_id in sends else item.delivery_status,
                    sends[item.message_send_id].detail if item.message_send_id in sends else item.provider_error,
                    can_send=thread.owner_user_id == user.id,
                    blocked_reason="Only the mailbox owner can retry this message." if thread.owner_user_id != user.id else None,
                    has_phone=bool(item.recipient and _email(item.recipient)),
                    consumed=item.id in children,
                    suppressed=suppressed,
                    recipient_matches=all(_email(str(address)) in approved_emails for address in [item.recipient, *(item.cc_emails or [])]),
                ),
                retry_of_message_id=retry_sources.get(item.id),
                attachment_names=(
                    [str(value) for value in (sends[item.message_send_id].attachment_names or [])]
                    if item.message_send_id in sends
                    else []
                ),
                images=message_images.get(str(item.id), []),
                created_at=item.created_at,
            )
            for item in messages
        ],
    )


async def _profile_thread(
    db: AsyncSession, profile: ApplicationProfile, thread_id: UUID
) -> DealerRepInboxThread:
    thread = (
        await db.execute(
            select(DealerRepInboxThread).where(
                DealerRepInboxThread.id == thread_id,
                DealerRepInboxThread.profile_id == profile.id,
                DealerRepInboxThread.channel == "email",
            )
        )
    ).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File email thread not found.")
    return thread


async def _enforce_private_credit_recipient(
    db: AsyncSession,
    profile: ApplicationProfile,
    *,
    body: str,
    to_email: str,
    cc_emails: list[str],
) -> None:
    tokens = [value.rstrip(".,);]") for value in re.findall(r"/credit-consent#t=([^\s]+)", body)]
    if not tokens:
        return
    required: set[str] = set()
    for token in tokens:
        owner = (
            await db.execute(
                select(ApplicationOwner).where(
                    ApplicationOwner.profile_id == profile.id,
                    ApplicationOwner.invite_token_hash == profile_routes._hash_token(token),
                    ApplicationOwner.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if owner is None or not _email(owner.email):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "A private credit link in this draft is not valid for this file.",
            )
        required.add(_email(owner.email))
    if len(required) != 1 or to_email not in required or cc_emails:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Private credit links must be emailed only to the matching owner, with no Cc recipients.",
        )


async def _email_footer(db: AsyncSession, user: User) -> str:
    """The firm's sign-off, with this sender substituted in.

    One template rather than a field per operator: the wording and any
    disclaimer belong to the firm, and the name at the bottom belongs to
    whoever pressed send. A placeholder we cannot fill takes its whole line
    with it, so an operator with no phone number on file does not send
    "Phone:" followed by nothing.
    """
    from app.models.app_settings import AppSettings

    row = (await db.execute(select(AppSettings).limit(1))).scalar_one_or_none()
    section = ((row.data if row else None) or {}).get("email_footer") or {}
    if not section.get("enabled", True):
        return ""
    template = str(section.get("text") or "").strip()
    if not template:
        return ""

    return _render_footer(current_qc_footer(template), user)


def _render_footer(template: str, user: User) -> str:
    """Substitute the sender into the template.

    A line whose every placeholder is empty is dropped rather than rendered
    hollow — an operator with no phone number on file should not send "Phone:"
    followed by nothing. A line that mixes a known and an unknown placeholder
    keeps what it has.
    """
    values = {
        "name": (getattr(user, "name", "") or "").strip(),
        "title": (getattr(user, "title", "") or "").strip(),
        "email": (getattr(user, "email", "") or "").strip(),
        "phone": (getattr(user, "phone", "") or "").strip(),
    }
    if is_retired_phone(values["phone"]):
        values["phone"] = ""
    lines: list[str] = []
    for line in support_copy(template).splitlines():
        used = [key for key in values if "{" + key + "}" in line]
        if used and not any(values[key] for key in used):
            continue
        for key, value in values.items():
            line = line.replace("{" + key + "}", value)
        lines.append(line.rstrip())
    # Collapse the blank run a dropped line can leave behind.
    out: list[str] = []
    for line in lines:
        if not line and (not out or not out[-1]):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _with_footer(body: str, footer: str) -> str:
    """Append once. A reply quoting an earlier message already carries the
    footer inside the quote, which is not the same as signing this one."""
    if not footer:
        return body
    if body.rstrip().endswith(footer):
        return body
    return f"{body.rstrip()}\n\n{footer}"


async def _send_thread_email(
    db: AsyncSession,
    *,
    profile: ApplicationProfile,
    thread: DealerRepInboxThread,
    user: User,
    to_email: str,
    cc_emails: list[str],
    subject: str,
    body: str,
    body_html: str | None = None,
    attachments: list[tuple[str, bytes, str]] | None = None,
    headers: dict[str, str] | None = None,
    images=None,
) -> DealerRepInboxMessage:
    # The firm sign-off goes on here rather than at each call site, so every
    # route out of this tab — new thread, reply, retry — is signed the same.
    body = _with_footer(body, await _email_footer(db, user))
    outcome = await outbox.deliver_email(
        db,
        outbox.Draft(
            to=to_email,
            cc=cc_emails,
            subject=subject,
            body_text=body,
            body_html=body_html,
            attachments=list(attachments or []),
            headers=dict(headers or {}),
        ),
        context="ai_intake_email",
        subject=outbox.Subject(
            owner_user_id=user.id,
            client_id=profile.client_id,
            profile_id=profile.id,
            intake_id=profile.intake_id,
        ),
        sender_user_id=user.id,
    )
    if outcome.provider_thread_id:
        thread.provider_thread_id = outcome.provider_thread_id
    now = datetime.now(UTC)
    message = DealerRepInboxMessage(
        id=uuid4(),
        thread_id=thread.id,
        owner_user_id=thread.owner_user_id,
        contact_id=None,
        dealer_id=thread.dealer_id,
        profile_id=profile.id,
        message_send_id=outcome.row.id if outcome.row else None,
        direction="outbound",
        channel="email",
        subject=subject,
        body=body,
        provider=(outcome.row.provider if outcome.row else None),
        provider_message_id=outcome.message_id,
        provider_error=None if outcome.ok else outcome.detail,
        delivery_status=communication_delivery.delivery_state("sent" if outcome.ok else "failed", outcome.detail)["status"],
        sender=user.email,
        recipient=to_email,
        cc_emails=cc_emails or None,
        read_at=now,
    )
    try:
        async with db.begin_nested():
            db.add(message)
            thread.last_message_at = now
            await db.flush()
            if images:
                await communication_images.bind(db, images, subject_kind="rep_inbox_message", subject_id=str(message.id))
    except Exception:
        if not outcome.ok:
            raise
        message.delivery_warning = "The email was sent, but its delivery history could not be saved. Do not send it again automatically."
        message.provider_error = "sent_not_recorded"
    return message


async def _add_outbound_images(db, payload, user, attachments, manifest):
    try:
        images = await communication_images.load(db, payload.image_ids, user.id)
    except inline_images.InlineImageError as exc:
        raise HTTPException(400, str(exc)) from exc
    files = [*attachments, *communication_images.attachment_bytes(images)]
    if len(files) > 10 or sum(len(data) for _, data, _ in files) > MAX_EMAIL_ATTACHMENTS_TOTAL_BYTES:
        raise HTTPException(413, "All files and images together must fit within 10 attachments and 6 MB per email.")
    manifest = [*manifest, *[{"kind": "image", "image_id": str(image.row.id), "filename": image.row.filename,
                             "size_bytes": image.row.size_bytes} for image in images]]
    return files, manifest, images


def _email_send_receipt(thread, user):
    emails = list(thread.participant_emails or [])
    return ApplicationEmailThreadRead(
        id=thread.id, subject=thread.subject, owner_user_id=thread.owner_user_id,
        owner_name=user.name, owner_email=user.email, to_email=emails[0] if emails else "",
        cc_emails=emails[1:], participant_names=emails, last_message_at=thread.last_message_at,
        unread_count=int(thread.unread_count or 0), can_reply=True,
        created_at=thread.created_at or datetime.now(UTC),
    )


async def _complete_thread_send(db, profile, thread, user, message, receipt, *, action, detail, metadata):
    try:
        await profiles.log_profile_action(db, profile, user, action, detail,
                                          target_type="email_thread", target_id=thread.id, metadata=metadata)
        await db.commit()
        result = await _thread_detail(db, profile, thread, user)
    except Exception:
        if message.delivery_status != "sent":
            raise
        await db.rollback()
        return ApplicationEmailThreadDetail(thread=receipt, messages=[], delivery_warning=
            "The email was sent, but its delivery history could not be saved. Do not send it again automatically.",
            delivery=communication_delivery.delivery_state("sent", "sent_not_recorded"))
    if getattr(message, "delivery_warning", None):
        result.delivery_warning = message.delivery_warning
    result.delivery = communication_delivery.delivery_state(message.delivery_status, message.provider_error)
    return result


async def _email_dispatch_replay(db, profile, user, key, kind, subject_id, payload):
    if key is None:
        return None
    row = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == key
    ))).one_or_none()
    if row is None:
        return None
    row, _ = await communication_delivery.claim(db, channel="email", profile_id=profile.id,
        actor_user_id=user.id, subject_kind=kind, subject_id=subject_id,
        payload=payload, idempotency_key=key)
    if row.result_thread_id is None:
        raise HTTPException(409, "Delivery is being confirmed. Check delivery status before sending another copy.")
    thread = await _profile_thread(db, profile, row.result_thread_id)
    result = await _thread_detail(db, profile, thread, user)
    result.dispatch_id = row.id
    result.delivery = communication_delivery.delivery_state(row.status, row.detail)
    match = next((message for message in result.messages if message.id == row.email_message_id), None)
    if match is not None and match.delivery is not None:
        result.delivery = match.delivery
    return result


async def _finish_email_dispatch(db, dispatch, message):
    if dispatch is None:
        return
    await communication_delivery.finish(db, dispatch, ok=message.delivery_status == "sent",
        detail=message.provider_error or "", provider_message_id=message.provider_message_id,
        email_message_id=message.id, blocked=message.delivery_status == "blocked")


async def _deliver_claimed_email(db, dispatch=None, **kwargs):
    try:
        message = await _send_thread_email(db, **kwargs)
        await _finish_email_dispatch(db, dispatch, message)
        return message
    except Exception as exc:
        if dispatch is None:
            raise
        await communication_delivery.uncertain(db, dispatch.id)
        raise HTTPException(503, "Email delivery could not be confirmed. Check delivery status before sending another copy.") from exc


async def _complete_claimed_email(db, profile, thread, user, message, receipt, *, dispatch=None, **kwargs):
    result = await _complete_thread_send(db, profile, thread, user, message, receipt, **kwargs)
    if dispatch is not None:
        result.dispatch_id = dispatch.id
        result.delivery = communication_delivery.delivery_state(dispatch.status, dispatch.detail)
    return result


@router.get("/{profile_id}/communications/deliveries/{idempotency_key}")
async def get_application_delivery_status(profile_id: UUID, idempotency_key: UUID,
    user: CurrentUser, db: AsyncSession = Depends(get_db)):
    profile = await _load_profile(db, profile_id, user)
    row = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == idempotency_key,
        CommunicationDispatch.profile_id == profile.id,
        CommunicationDispatch.actor_user_id == user.id,
    ))).one_or_none()
    if row is None:
        raise HTTPException(404, "No delivery was recorded for this reference. Keep the draft while checking the request.")
    delivery = communication_delivery.delivery_state(row.status, row.detail)
    if row.channel == "sms":
        current = await _sms_state(db, profile)
        delivery = communication_delivery.delivery_state(row.status, row.detail,
            can_send=current.can_send, blocked_reason=current.blocked_reason,
            opted_out=current.opted_out, has_phone=bool(current.phone),
            consented=current.transactional_consented, provider_available=current.provider_available,
            suppressed=current.direct_client_contact_suppressed,
            recipient_matches=current.phone == row.to_phone)
    elif row.email_message_id and row.status not in {"queued", "sending", "uncertain"}:
        message = await db.get(DealerRepInboxMessage, row.email_message_id)
        if message is not None and message.profile_id == profile.id and message.owner_user_id == user.id:
            send = await db.get(MessageSend, message.message_send_id) if message.message_send_id else None
            contacts, _ = await _contacts(db, profile)
            approved = {_email(contact.email) for contact in contacts if contact.email}
            children = await communication_delivery.retry_children(db, "email_message", [message.id])
            delivery = communication_delivery.delivery_state(send.status if send else message.delivery_status,
                send.detail if send else message.provider_error, consumed=message.id in children,
                suppressed=await _direct_client_contact_suppressed(db, profile),
                recipient_matches=all(_email(str(address)) in approved for address in [message.recipient, *(message.cc_emails or [])]))
    return {"dispatch_id": row.id, "delivery": delivery, "thread_id": row.result_thread_id,
        "message_id": row.email_message_id, "sms_message_id": row.sms_message_id,
        "loan_id": row.facility_id}


@router.get(
    "/{profile_id}/communications/email/attachments",
    response_model=ApplicationEmailAttachmentOptions,
)
async def list_application_email_attachments(
    profile_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationEmailAttachmentOptions:
    profile = await _load_profile(db, profile_id, user)
    return await _email_attachment_options(db, profile)


@router.get(
    "/{profile_id}/communications/email/threads", response_model=list[ApplicationEmailThreadRead]
)
async def list_application_email_threads(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[ApplicationEmailThreadRead]:
    profile = await _load_profile(db, profile_id, user)
    contacts, _ = await _contacts(db, profile)
    threads = list(
        (
            await db.execute(
                select(DealerRepInboxThread)
                .where(
                    DealerRepInboxThread.profile_id == profile.id,
                    DealerRepInboxThread.channel == "email",
                )
                .order_by(
                    DealerRepInboxThread.last_message_at.desc().nullslast(),
                    DealerRepInboxThread.created_at.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return [await _thread_read(db, thread, user, contacts) for thread in threads]


@router.post(
    "/{profile_id}/communications/email/threads",
    response_model=ApplicationEmailThreadDetail,
    status_code=status.HTTP_201_CREATED,
)
async def create_application_email_thread(
    profile_id: UUID,
    payload: ApplicationEmailCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationEmailThreadDetail:
    profile = await _load_profile(db, profile_id, user)
    await _enforce_direct_client_contact(db, profile)
    intent = payload.model_dump(mode="json", exclude={"idempotency_key"})
    replay = await _email_dispatch_replay(db, profile, user, payload.idempotency_key,
        "file_email_create", profile.id, intent)
    if replay is not None:
        return replay
    contacts, _ = await _contacts(db, profile)
    by_id = {item.id: item for item in contacts}
    to = by_id.get(payload.to_contact_id)
    if to is None or not to.email:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Choose a current file contact with an email address.",
        )
    cc_contacts = []
    for contact_id in dict.fromkeys(payload.cc_contact_ids):
        contact = by_id.get(contact_id)
        if contact is None or not contact.email:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Every Cc recipient must be a current file contact with an email address.",
            )
        if contact.email != to.email:
            cc_contacts.append(contact)
    cc_emails = list(dict.fromkeys(item.email for item in cc_contacts if item.email))
    await _enforce_private_credit_recipient(
        db, profile, body=payload.body, to_email=to.email, cc_emails=cc_emails
    )
    await profile_routes._require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Start AI Intake email conversation",
        provider="Gmail / SES",
        recipient=to.email,
        effect="Send a live email from the application file",
    )
    attachments, attachment_manifest = await _resolve_email_attachments(
        db,
        profile=profile,
        refs=payload.attachments,
    )
    attachments, attachment_manifest, images = await _add_outbound_images(db, payload, user, attachments, attachment_manifest)
    now = datetime.now(UTC)
    thread = DealerRepInboxThread(
        owner_user_id=user.id,
        contact_id=None,
        dealer_id=profile.dealer_id,
        profile_id=profile.id,
        participant_emails=[to.email, *cc_emails],
        subject=payload.subject.strip(),
        subject_key=_subject_key(payload.subject),
        channel="email",
        source="ai_intake",
        last_message_at=now,
    )
    db.add(thread)
    await db.flush()
    dispatch = None
    if payload.idempotency_key is not None:
        dispatch, created = await communication_delivery.claim(db, channel="email",
            profile_id=profile.id, actor_user_id=user.id, subject_kind="file_email_create",
            subject_id=profile.id, payload=intent, idempotency_key=payload.idempotency_key,
            result_thread_id=thread.id)
        if not created:
            await db.rollback()
            return await _email_dispatch_replay(db, profile, user, payload.idempotency_key,
                "file_email_create", profile.id, intent)
    receipt = _email_send_receipt(thread, user)
    sent_message = await _deliver_claimed_email(
        db,
        dispatch=dispatch,
        profile=profile,
        thread=thread,
        user=user,
        to_email=to.email,
        cc_emails=cc_emails,
        subject=payload.subject.strip(),
        body=payload.body.strip(),
        attachments=attachments,
        **({"images": images} if images else {}),
    )
    return await _complete_claimed_email(
        db, profile, thread, user, sent_message, receipt,
        dispatch=dispatch,
        action="email.thread_created", detail=f"Started email conversation with {to.name}",
        metadata={"to": to.email, "cc": cc_emails, "subject": payload.subject.strip(), "attachments": attachment_manifest},
    )


@router.get(
    "/{profile_id}/communications/email/threads/{thread_id}",
    response_model=ApplicationEmailThreadDetail,
)
async def get_application_email_thread(
    profile_id: UUID, thread_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> ApplicationEmailThreadDetail:
    profile = await _load_profile(db, profile_id, user)
    thread = await _profile_thread(db, profile, thread_id)
    return await _thread_detail(db, profile, thread, user)


@router.post(
    "/{profile_id}/communications/email/threads/{thread_id}/messages",
    response_model=ApplicationEmailThreadDetail,
    status_code=status.HTTP_201_CREATED,
)
async def reply_application_email_thread(
    profile_id: UUID,
    thread_id: UUID,
    payload: ApplicationEmailReply,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationEmailThreadDetail:
    profile = await _load_profile(db, profile_id, user)
    await _enforce_direct_client_contact(db, profile)
    thread = await _profile_thread(db, profile, thread_id)
    if thread.owner_user_id != user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the mailbox owner can reply in this thread. Start a new email from your mailbox instead.",
        )
    intent = payload.model_dump(mode="json", exclude={"idempotency_key"})
    replay = await _email_dispatch_replay(db, profile, user, payload.idempotency_key,
        "file_email_reply", thread.id, intent)
    if replay is not None:
        return replay
    emails = [_email(str(value)) for value in (thread.participant_emails or [])]
    emails = [value for value in emails if value]
    if not emails:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This thread no longer has a valid recipient."
        )
    await _enforce_private_credit_recipient(
        db, profile, body=payload.body, to_email=emails[0], cc_emails=emails[1:]
    )
    await profile_routes._require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Reply to AI Intake email conversation",
        provider="Gmail / SES",
        recipient=emails[0],
        effect="Send a live email reply from the application file",
    )
    attachments, attachment_manifest = await _resolve_email_attachments(
        db,
        profile=profile,
        refs=payload.attachments,
    )
    attachments, attachment_manifest, images = await _add_outbound_images(db, payload, user, attachments, attachment_manifest)
    dispatch = None
    if payload.idempotency_key is not None:
        dispatch, created = await communication_delivery.claim(db, channel="email",
            profile_id=profile.id, actor_user_id=user.id, subject_kind="file_email_reply",
            subject_id=thread.id, payload=intent, idempotency_key=payload.idempotency_key,
            result_thread_id=thread.id)
        if not created:
            return await _email_dispatch_replay(db, profile, user, payload.idempotency_key,
                "file_email_reply", thread.id, intent)
    receipt = _email_send_receipt(thread, user)
    sent_message = await _deliver_claimed_email(
        db,
        dispatch=dispatch,
        profile=profile,
        thread=thread,
        user=user,
        to_email=emails[0],
        cc_emails=emails[1:],
        subject=f"Re: {thread.subject}",
        body=payload.body.strip(),
        attachments=attachments,
        **({"images": images} if images else {}),
    )
    return await _complete_claimed_email(
        db, profile, thread, user, sent_message, receipt,
        dispatch=dispatch,
        action="email.thread_replied", detail="Replied in the file email conversation",
        metadata={"attachments": attachment_manifest},
    )


@router.post(
    "/{profile_id}/communications/email/threads/{thread_id}/messages/{message_id}/retry",
    response_model=ApplicationEmailThreadDetail,
    status_code=status.HTTP_201_CREATED,
)
async def retry_application_email_message(
    profile_id: UUID,
    thread_id: UUID,
    message_id: UUID,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    idempotency_key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None,
) -> ApplicationEmailThreadDetail:
    """Send a failed email again, as it was written.

    A send can fail for reasons that have nothing to do with the message — an
    expired Gmail grant, a provider having a bad minute — and before this the
    only way back was to retype it into a new thread, which also lost the
    conversation. The body is taken from the stored message, so a retry sends
    what was actually written rather than an approximation of it.

    A new row, not a mutated one: the failure happened and stays on the record.

    Validated image bytes can be replayed from the authorized original message.
    Legacy attachments whose bytes were not retained still require the composer.
    """
    profile = await _load_profile(db, profile_id, user)
    await _enforce_direct_client_contact(db, profile)
    thread = await _profile_thread(db, profile, thread_id)
    if thread.owner_user_id != user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the mailbox owner can retry a send in this thread.",
        )

    message = (
        await db.execute(
            select(DealerRepInboxMessage).where(
                DealerRepInboxMessage.id == message_id,
                DealerRepInboxMessage.thread_id == thread.id,
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if message is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That message is not on this thread.")
    if message.direction != "outbound":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Only an outbound message can be sent again."
        )
    intent = {"message_id": str(message.id)}
    replay = await _email_dispatch_replay(db, profile, user, idempotency_key,
        "file_email_retry", message.id, intent)
    if replay is not None:
        return replay
    children = await communication_delivery.retry_children(db, "email_message", [message.id])
    stored_send = await db.get(MessageSend, message.message_send_id) if message.message_send_id else None
    delivery = communication_delivery.delivery_state(
        stored_send.status if stored_send else message.delivery_status,
        stored_send.detail if stored_send else message.provider_error,
        consumed=message.id in children)
    if not delivery["can_retry"]:
        # Guards the double-click and the stale tab. A delivered message resent
        # is a second email to a client who already had the first.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            delivery["reason"] or "That message cannot be retried safely. Refresh delivery status.",
        )

    to_email = _email(str(message.recipient or "")) or ""
    cc_emails = [value for value in (_email(str(v)) for v in (message.cc_emails or [])) if value]
    if not to_email:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This message no longer has a valid recipient."
        )
    current_contacts, _ = await _contacts(db, profile)
    approved = {_email(contact.email) for contact in current_contacts if contact.email}
    if any(address not in approved for address in [to_email, *cc_emails]):
        raise HTTPException(409, "The email contact changed. Review the current file contacts before sending another message.")

    names = await _attachment_names_for(db, message)
    images = []
    if names:
        from collections import Counter

        try:
            images = await communication_images.load_bound(db, "rep_inbox_message", str(message.id), user.id)
        except inline_images.InlineImageError as exc:
            raise HTTPException(422, str(exc)) from exc
        if Counter(names) != Counter(image.row.filename for image in images):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "This email includes attachments whose bytes cannot be re-sent automatically. Reply with those files attached.",
            )

    await _enforce_private_credit_recipient(
        db, profile, body=message.body, to_email=to_email, cc_emails=cc_emails
    )
    await profile_routes._require_training_live_action(
        db,
        profile=profile,
        user=user,
        request=request,
        action="Retry a failed file email",
        provider="Gmail / SES",
        recipient=to_email,
        effect="Send a live email from the application file",
    )

    receipt = _email_send_receipt(thread, user)
    dispatch, _ = await communication_delivery.claim(db, channel="email", profile_id=profile.id,
        actor_user_id=user.id, subject_kind="file_email_retry", subject_id=message.id,
        payload=intent, idempotency_key=idempotency_key, result_thread_id=thread.id,
        retry_of_kind="email_message", retry_of_id=message.id)
    sent_message = await _deliver_claimed_email(
        db,
        dispatch=dispatch,
        profile=profile,
        thread=thread,
        user=user,
        to_email=to_email,
        cc_emails=cc_emails,
        subject=message.subject or thread.subject,
        # Already signed when it was first composed; _with_footer will not
        # append a second copy.
        body=message.body,
        **({"images": images, "attachments": communication_images.attachment_bytes(images)} if images else {}),
    )
    return await _complete_claimed_email(
        db, profile, thread, user, sent_message, receipt,
        dispatch=dispatch,
        action="email.retried", detail=f"Retried a failed email to {to_email}",
        metadata={"retried_message_id": str(message.id), "original_error": (message.provider_error or "")[:300]},
    )


async def _attachment_names_for(db: AsyncSession, message: DealerRepInboxMessage) -> list[str]:
    """What the original send carried, by name. The ledger keeps the names and
    not the bytes, which is exactly enough to refuse honestly."""
    if message.message_send_id is None:
        return []
    from app.models.message_send import MessageSend

    row = await db.get(MessageSend, message.message_send_id)
    return [str(name) for name in ((row.attachment_names if row else None) or []) if name]


_FORM_LABELS = {
    "packet": "Financial forms packet",
    "p_and_l": "Profit and loss statement",
    "balance_sheet": "Balance sheet",
    "debt_schedule": "Debt schedule",
    "pfs": "Personal financial statement",
}


@router.get(
    "/{profile_id}/communications/links", response_model=list[ApplicationCommunicationLinkOption]
)
async def list_application_communication_links(
    profile_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> list[ApplicationCommunicationLinkOption]:
    profile = await _load_profile(db, profile_id, user)
    contacts, owners = await _contacts(db, profile)
    options = [
        ApplicationCommunicationLinkOption(
            key="business_banking", kind="business_banking", label="Connect business banking"
        )
    ]
    options.extend(
        ApplicationCommunicationLinkOption(
            key=f"financial_form:{kind}", kind="financial_form", form_kind=kind, label=label
        )
        for kind, label in _FORM_LABELS.items()
    )
    for owner in owners:
        if not owner.credit_required:
            continue
        contact = _contact_for_owner(contacts, owner)
        options.append(
            ApplicationCommunicationLinkOption(
                key=f"credit_authorization:{owner.id}",
                kind="credit_authorization",
                label=f"Credit authorization — {owner.full_name}",
                owner_id=owner.id,
                recipient_contact_id=contact.id if contact else None,
                enabled=bool(
                    contact and contact.email and consent_delivery.normalize_phone(owner.phone)
                ),
                disabled_reason=None
                if contact and contact.email and consent_delivery.normalize_phone(owner.phone)
                else "Add this owner's personal email and mobile number before creating the link.",
            )
        )
    return options


@router.post(
    "/{profile_id}/communications/links",
    response_model=ApplicationCommunicationLinkRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_application_communication_link(
    profile_id: UUID,
    payload: ApplicationCommunicationLinkCreate,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ApplicationCommunicationLinkRead:
    profile = await _load_profile(db, profile_id, user)
    origin = get_settings().frontend_app_url.rstrip("/")
    if payload.kind == "business_banking":
        result = await profile_routes.create_bank_verification_invitation(
            profile_id,
            VerificationInvitationCreate(channel="none"),
            request,
            user,
            db,
        )
        return ApplicationCommunicationLinkRead(
            label="Connect business banking",
            url=f"{origin}{result.path}",
            expires_at=result.expires_at,
        )
    if payload.kind == "financial_form":
        if not payload.form_kind:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose a financial form.")
        result = await profile_routes.mint_financial_form_link(
            profile_id, payload.form_kind, user, db
        )
        return ApplicationCommunicationLinkRead(
            label=_FORM_LABELS[payload.form_kind],
            url=str(result["url"]),
            expires_at=result.get("expires_at"),
        )
    if payload.owner_id is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Choose the owner whose credit authorization is required.",
        )
    owner = await profile_routes._owner_for_profile(db, profile, payload.owner_id)
    if not owner.credit_required:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "This owner does not require a credit authorization.",
        )
    contacts, _ = await _contacts(db, profile)
    contact = _contact_for_owner(contacts, owner)
    if contact is None or not contact.email:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Add this owner's personal email before creating a private credit link.",
        )
    result = await profile_routes._mint_credit_invite(
        db, profile, owner, user, FileCreditInviteRequest(channel="none").channel, request
    )
    return ApplicationCommunicationLinkRead(
        label=f"Credit authorization — {owner.full_name}",
        url=f"{origin}{result.path}",
        required_recipient_contact_id=contact.id,
        required_recipient_email=contact.email,
        exclusive_recipient=True,
    )
