"""Server evidence for funding response clocks. No event grants contact permission."""

import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os.models import DealerBusiness, DealerRepAppointment
from app.dealer_os.services import client_room
from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.bucket import BucketUploadLink
from app.models.client import Client
from app.models.dealer_prospect import DealerProspect
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.tax_partner_application import TaxPartnerApplicationDraft, TaxPartnerConsent
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.user import User
from app.services.concierge import response
from app.services.intake_lifecycle import intake_workspace_state
from app.services.user_access import is_funding_client


def _funding(intake):
    state = intake.intake_state or {}
    return (
        intake.client_id is not None
        and intake.bucket_id is not None
        and intake.archived_at is None
        and intake.delete_requested_at is None
        and state.get("experience_mode") != "blueprint"
        and intake.referral_source != "merchant_application"
    )


async def _verified_start(db, intake, state, profile):
    if state.get("experience_mode") == "ultraflex_staged":
        # The public form provisions a file *before* the challenge. Ignore the
        # progress projection and bind the verified contact to this exact file.
        return bool(
            await db.scalar(
                select(UltraFlexDraft.id).where(
                    UltraFlexDraft.profile_id == profile.id,
                    UltraFlexDraft.intake_id == intake.id,
                    UltraFlexDraft.bucket_id == intake.bucket_id,
                    UltraFlexDraft.email == intake.email,
                    UltraFlexDraft.phone == intake.phone,
                    UltraFlexDraft.sms_verified_at.is_not(None)
                    | UltraFlexDraft.email_verified_at.is_not(None),
                )
            )
        )
    legal = state.get("legal_acceptance") or {}
    if (
        intake.source_kind != "client_application"
        or not intake.source_user_id
        or not legal.get("terms_accepted")
        or not legal.get("privacy_accepted")
        or legal.get("user_id") != str(intake.source_user_id)
    ):
        return False
    owner = await db.scalar(
        select(User)
        .join(Client, Client.user_id == User.id)
        .where(
            Client.id == intake.client_id,
            User.id == intake.source_user_id,
            User.role == Role.CLIENT,
            User.deleted_at.is_(None),
            User.account_status == "active",
            User.email == intake.email,
        )
    )
    return bool(owner and is_funding_client(owner))


async def _referral(db, intake):
    # A prospect, calendar booking, attribution tag or dealer portfolio entry
    # alone is not a referral. Only a completed conversion to the QC file counts.
    prospect = select(DealerProspect.id).where(
        DealerProspect.converted_intake_id == intake.id,
        DealerProspect.conversion_target == "dealer_ai_intake",
        DealerProspect.converted_at.is_not(None),
    )
    appointment = select(DealerRepAppointment.id).where(
        DealerRepAppointment.converted_intake_id == intake.id,
        DealerRepAppointment.conversion_target == "ai_intake",
        DealerRepAppointment.outcome == "converted",
        DealerRepAppointment.outcome_by_user_id.is_not(None),
        DealerRepAppointment.archived_at.is_(None),
    )
    handoff = select(DealerBusiness.id).where(
        DealerBusiness.handoff_intake_id == intake.id,
        DealerBusiness.is_training.is_(False),
    )
    return bool(
        await db.scalar(select(prospect.exists() | appointment.exists() | handoff.exists()))
    )


async def _submitted_review(db, intake, state, profile):
    # A completed public request is an internal review, never evidence of a
    # verified phone or a messaging grant. A private EZ worksheet has no receipt.
    legal = state.get("legal_acceptance") or {}
    program = (state.get("requested_funding_program") or {}).get("program_key")
    if (
        intake.source_kind != "public_form"
        or intake.referral_source != "small_business_loans"
        or not re.fullmatch(r"[0-9a-f]{64}", str(state.get("small_business_request_hash") or ""))
        or legal.get("email") is not True
        or not legal.get("consent_at")
        or legal.get("disclosure") != "small-business-loan-contact-v1"
        or not program
        or profile.funding_category != program
    ):
        return False
    return bool(
        await db.scalar(
            select(Activity.id).where(
                Activity.client_id == intake.client_id,
                Activity.actor_label == "website",
                Activity.kind == "small_business_loan.requested",
                Activity.payload["intake_id"].as_string() == str(intake.id),
                Activity.payload["profile_id"].as_string() == str(profile.id),
                Activity.payload["program_key"].as_string() == program,
            )
        )
    )


async def _submission(db, intake, state, profile):
    mode = state.get("experience_mode")
    if mode == "ultraflex_staged":
        return bool(
            (state.get("ultraflex_application") or {}).get("submitted_at")
            and await db.scalar(
                select(UltraFlexDraft.id).where(
                    UltraFlexDraft.profile_id == profile.id,
                    UltraFlexDraft.intake_id == intake.id,
                    UltraFlexDraft.bucket_id == intake.bucket_id,
                    UltraFlexDraft.room_link_id == intake.bucket_upload_link_id,
                    UltraFlexDraft.pin_configured_at.is_not(None),
                    UltraFlexDraft.submitted_at.is_not(None),
                )
            )
        )
    if state.get("source") == "small_business_loans" and state.get("small_business_request_hash"):
        return await _submitted_review(db, intake, state, profile)
    if state.get("application_completion") == "client" and state.get(
        "client_application_submitted_at"
    ):
        return bool(
            await db.scalar(
                select(BucketUploadLink.id).where(
                    BucketUploadLink.bucket_id == intake.bucket_id,
                    BucketUploadLink.id == intake.bucket_upload_link_id,
                    BucketUploadLink.passcode_set_by_client_at.is_not(None),
                )
            )
        )
    receipt = state.get("partner_application_submission") or {}
    if not receipt.get("submitted_at") or not intake.referral_partner_company_id:
        return False
    try:
        consent_id, draft_id = UUID(receipt["consent_id"]), UUID(receipt["draft_id"])
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    return bool(
        await db.scalar(
            select(TaxPartnerConsent.id)
            .join(
                TaxPartnerApplicationDraft,
                TaxPartnerApplicationDraft.id == TaxPartnerConsent.draft_id,
            )
            .where(
                TaxPartnerConsent.profile_id == profile.id,
                TaxPartnerConsent.id == consent_id,
                TaxPartnerConsent.intake_id == intake.id,
                TaxPartnerConsent.company_id == intake.referral_partner_company_id,
                TaxPartnerConsent.revoked_at.is_(None),
                TaxPartnerApplicationDraft.id == draft_id,
                TaxPartnerApplicationDraft.company_id == intake.referral_partner_company_id,
                TaxPartnerApplicationDraft.status == "submitted",
                TaxPartnerApplicationDraft.submission["intake_id"].as_string() == str(intake.id),
            )
        )
    )


async def eligible_origin(db: AsyncSession, intake: Intake, kind: str) -> bool:
    """Called after ingest flushes and checks the active intake and bucket."""
    if not _funding(intake):
        return False
    # A team handoff can precede provisioning. Never guess between profiles or
    # adopt a profile linked to a different client, bucket or private portfolio.
    profiles = (
        await db.execute(
            select(
                Profile.id,
                Profile.primary_bucket_id,
                Profile.client_id,
                Profile.dealer_id,
                Profile.underwriting_status,
                Profile.funding_category,
            )
            .where(Profile.intake_id == intake.id)
            .limit(2)
        )
    ).all()
    if len(profiles) > 1:
        return False
    profile = profiles[0] if profiles else None
    if profile and (
        profile.dealer_id
        or profile.primary_bucket_id != intake.bucket_id
        or profile.client_id != intake.client_id
    ):
        return False
    status = profile.underwriting_status if profile else None
    workspace, _ = intake_workspace_state(
        bucket_archived_at=None,
        intake_status=intake.status,
        outcome_status=intake.outcome_status,
        foreclosure_status=intake.foreclosure_rescue_status,
        underwriting_status=status,
    )
    if (
        workspace != "active"
        or intake.outcome_status == "closed"
        or status == "closed_won"
        or intake.foreclosure_rescue_status == "funded"
        or intake.promoted_loan_id
    ):
        return False
    state = intake.intake_state or {}
    return (
        (
            profile is not None
            and kind in {"verified_start", "manual"}
            and await _verified_start(db, intake, state, profile)
        )
        or (
            profile is not None
            and kind in {"submission", "manual"}
            and await _submission(db, intake, state, profile)
        )
        or (kind in {"referral", "manual"} and await _referral(db, intake))
    )


async def record_referral(db: AsyncSession, intake_id: UUID):
    if response.enabled():
        intake = await db.get(Intake, intake_id)
        if intake is not None:
            await response.ingest(db, intake, kind="referral")


async def portal_inbound(db, message, *, intake=None, user=None, link=None):
    """Called only after authenticated client access or validated room PIN."""
    if not response.enabled():
        return
    if (
        message.audience != "uploader"
        or message.role != "user"
        or message.sender_kind != "client"
        or message.share_id
        or message.vendor_access_id
        or not message.id
    ):
        return
    if user is not None:
        if (
            user.role != Role.CLIENT
            or not user.client
            or not intake
            or user.client.id != intake.client_id
            or user.id != message.user_id
            or not is_funding_client(user)
        ):
            return
    else:
        if (
            not link
            or client_room.passcode_needs_setup(link)
            or not link.can_use_ai_chat
            or message.user_id
            or message.upload_link_id != link.id
            or link.bucket_id != message.bucket_id
        ):
            return
        matches = (
            await db.scalars(
                select(Intake)
                .where(
                    Intake.bucket_upload_link_id == link.id,
                    Intake.bucket_id == link.bucket_id,
                )
                .limit(2)
            )
        ).all()
        if len(matches) != 1:
            return
        intake = matches[0]
    if (
        _funding(intake)
        and message.bucket_id == intake.bucket_id
        and message.upload_link_id == intake.bucket_upload_link_id
    ):
        await response.ingest(db, intake, kind="inbound", reference=f"portal:{message.id}")
