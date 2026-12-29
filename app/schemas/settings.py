"""Settings shape — typed sections that mirror the desktop Settings page."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, ValidationInfo, field_validator, model_validator

from app.qc_address import QC_CITY, QC_STREET, is_retired_qc_address
from app.services.contact_safety import (
    SUPPORT_EMAIL,
    SUPPORT_PHONE,
    contains_retired_contact,
    is_retired_phone,
)

# --- Section: doc checklists ---------------------------------------------


class DocChecklistItem(BaseModel):
    """One row in the per-loan-type doc checklist.

    Backwards compatible: every new field has a default, so older
    AppSettings JSONB blobs still parse cleanly.
    """

    # Stable internal key — used to match Document.checklist_key,
    # to anchor dependents, and as the de-dup key on retry. Keep
    # short + canonical (e.g. "Bank Statements (2 mo)"). Don't show
    # this raw string to borrowers if `display_name` is set.
    name: str
    # What the borrower / operator sees in the UI. Falls back to
    # `name` when null. Lets us write "Personal Financial Statement
    # (PFS)" without changing the internal key.
    display_name: str | None = None
    # Who owns the item:
    #   external — borrower uploads (Lease, Bank Statements, etc.).
    #              Spawns Document(REQUESTED) + calendar event.
    #   internal — operator orders (Appraisal, Title, Insurance,
    #              PFS). Spawns AITask only — no Document, no
    #              calendar event. Borrower never sees it.
    type: Literal["internal", "external"] = "external"
    required: bool = True
    auto_request: bool = True
    # Days from when this item's anchor event fires until the doc
    # is "due" (drives the calendar event's starts_at). Used by
    # both kickoff + the eager anchor scheduler.
    due_offset_days: int = 3
    # When this item gets created. One of:
    #   "loan_created"               — at kickoff
    #   "doc_received:<doc name>"    — when the named doc flips to
    #                                  RECEIVED (eager scheduler
    #                                  fires this in
    #                                  /documents/upload-complete)
    anchor: str = "loan_created"
    # When True, fan out to N copies on kickoff — one per unit on
    # the property. e.g. a 4-plex with per_unit=True on "Lease"
    # creates 4 Documents named "Lease — Unit 1" through
    # "Lease — Unit 4". Each carries `checklist_key=<name>` so
    # uploads still match the right slot.
    per_unit: bool = False
    # For internal items only — short tag the operator UI uses to
    # render the right CTA on the AITask. Examples:
    #   order_appraisal | order_title | shop_insurance | request_pfs
    internal_action: str | None = None
    # Which side of the transaction this item applies to (alembic
    # 0023). The kickoff cron filters by `loan.side`:
    #   "buyer"  — only materialize when loan.side == buyer
    #   "seller" — only materialize when loan.side == seller
    #   "both"   — fires regardless (default; preserves existing
    #              behavior for un-split firm checklists)
    side: Literal["buyer", "seller", "both"] = "both"


class LoanTypeChecklist(BaseModel):
    docs: list[DocChecklistItem] = Field(default_factory=list)
    first_reminder_days: int = 3
    second_reminder_days: int = 7
    escalate_after_days: int = 14
    auto_approve_risk_score: int = 90


# --- Section: AI cadence -------------------------------------------------


class AICadence(BaseModel):
    morning_digest: str = "08:00"
    evening_summary: str = "17:30"
    auto_nudge_borrower: bool = True
    auto_escalate_overdue: bool = True
    auto_draft_replies: bool = True
    anomaly_alerts: bool = True
    weekend_ops: bool = False
    confidence_floor_default: float = 0.80  # 0..1
    # Firm master switches for the Google-connected automated emails (Phase 4).
    # A per-user toggle (google_accounts.automation_settings) must ALSO be on.
    auto_re_agent_emails: bool = False
    auto_status_change_emails: bool = False


# --- Section: AI spend monitoring ----------------------------------------


class AISpendSettings(BaseModel):
    """Super-admin managed AI spend policy.

    Thresholds are alert-only by default. Manual emergency switches can
    pause categories, but crossing a threshold never shuts down agent
    workflows by itself.
    """

    daily_warning_usd: float = 10.0
    daily_critical_usd: float = 25.0
    avg_client_file_warning_usd: float = 1.50
    avg_client_file_critical_usd: float = 3.00
    master_enabled: bool = True
    chat_enabled: bool = True
    automations_enabled: bool = True
    document_scanning_enabled: bool = True
    summaries_enabled: bool = True
    lender_ai_enabled: bool = True


class PropertyIntelligenceSettings(BaseModel):
    """Provider-backed property intelligence controls.

    Secrets live in provider_secrets; these are safe non-secret toggles
    that can be carried in the normal settings blob.
    """

    ai_report_enabled: bool = True
    cache_ttl_hours: int = Field(default=24, ge=1, le=720)
    address_provider: Literal["google", "geoapify"] = "google"


# --- Section: referrals --------------------------------------------------


class ReferralSettings(BaseModel):
    require_approval: bool = True
    auto_link_from_url: bool = True
    block_re_attribution: bool = True
    notify_broker_on_signup: bool = True
    points_per_dollar: float = 1.0
    refi_multiplier: float = 1.25
    expiry_days: int = 365
    dispute_sla_business_days: int = 5


# --- Section: pricing ----------------------------------------------------


class PricingSettings(BaseModel):
    daily_pull_time: str = "07:00"
    auto_publish_threshold_bps: int = 25
    notify_clients_on_change: bool = True
    lock_window_business_days: int = 5


# --- Section: security --------------------------------------------------


class SecuritySettings(BaseModel):
    sso_enabled: bool = True
    mfa_enforced: bool = True
    mfa_renewal_days: int = 14
    borrower_portal_mfa: bool = False
    session_timeout_minutes: int = 30
    ip_allowlist: list[str] = Field(default_factory=list)


# --- Section: simulator -------------------------------------------------


class SimulatorSettings(BaseModel):
    """Bounds + toggles for the borrower-facing Simulator screen.

    Super-admins set the ranges; the screen renders sliders / chips clamped
    to these limits. `advanced_mode_enabled` exposes the taxes/insurance/HOA
    inputs in the UI (the recalc endpoint always accepts them).
    """

    points_min: float = 0.0
    points_max: float = 3.0
    points_step: float = 0.5
    amount_min: float = 100_000
    amount_max: float = 5_000_000
    amount_step: float = 25_000
    ltv_min: float = 0.50  # 0..1
    ltv_max: float = 0.90
    ltv_step: float = 0.05
    advanced_mode_enabled: bool = True
    show_taxes: bool = True
    show_insurance: bool = True
    show_hoa: bool = True
    show_ltv_toggle: bool = True


# --- Section: prequal auto-approval ------------------------------------


class PrequalAutoApprovalSettings(BaseModel):
    """Deterministic gate for auto-approving prequalification requests.
    See app/services/prequal_auto_approve.py — only when ALL conditions
    pass does the system approve without admin review. Anything that
    falls through stays in `status='pending'` for manual review.

    The kill-switch: set `enabled=False` to revert to 100% manual
    approval if the auto path ever causes a problem in prod."""

    enabled: bool = True

    # Borrowers below this score never auto-approve. Tighter than the
    # tier_max_ltv gate because we want a margin of safety even
    # within the "basic" tier.
    fico_floor: int = 660

    # Hard ceiling on auto-approved loan size. Anything above this
    # always lands on the admin's desk no matter how clean the math.
    safety_loan_ceiling_usd: int = 1_000_000

    # Block auto-approve when the borrower has no credit pull on
    # file. Prevents the system from issuing a letter against a
    # borrower whose risk profile we haven't actually verified.
    require_credit_pull: bool = True


# --- Section: letterhead ------------------------------------------------


class LetterheadSettings(BaseModel):
    """Configurable letterhead values that get rendered into every
    pre-qualification PDF — office address, signing officer's name and
    title, and the officer's saved signature image (stored in S3, fetched
    + base64-embedded by the PDF renderer at render time).

    Edited by SUPER_ADMIN only via the firm-letterhead settings page.
    Used by app/services/prequal_pdf.py:render_letter.
    """

    # Officer / signer identity (full first + last name).
    officer_name: str = "Franco Pellegrino"
    officer_title: str = "Managing Director | Qualified Commercial LLC"

    # Three address lines on the letterhead header (top-right block).
    # Empty string = blank that line.
    office_address_line_1: str = QC_STREET
    office_address_line_2: str = QC_CITY
    office_address_line_3: str = "www.qualifiedcommercial.com"

    # S3 key of the uploaded signature image (transparent PNG ideal).
    # None until the super admin uploads one — templates fall back to a
    # plain underline + typed name in that case.
    signature_s3_key: str | None = None

    @model_validator(mode="after")
    def current_office_address(self):
        lines = self.office_address_line_1.strip(), self.office_address_line_2.strip()
        placeholder = ("123 Financial Way, Suite 400", "Garfield, NJ 07026")
        if lines == placeholder or is_retired_qc_address(", ".join(lines)):
            self.office_address_line_1, self.office_address_line_2 = QC_STREET, QC_CITY
        return self


# --- Section: email footer ----------------------------------------------


class EmailFooterSettings(BaseModel):
    """The sign-off appended to email sent from a file's communications tab.

    One firm-wide template rather than a field per operator, with the sender
    substituted in — the wording and the disclaimer are the firm's, the name on
    the bottom is whoever pressed send. Placeholders, each dropped along with
    its line when we do not hold the value:

        {name} {title} {email} {phone}

    Empty `text` disables it. Nothing is appended to automated mail, which
    carries its own footers and its own unsubscribe obligations.
    """

    enabled: bool = True
    text: str = ""


# --- Aggregate ----------------------------------------------------------

_DEFAULT_TRANSACTION_CHECKLISTS: dict[str, LoanTypeChecklist] = {
    "buyer": LoanTypeChecklist(
        docs=[
            DocChecklistItem(name="Government ID", side="buyer"),
            DocChecklistItem(name="Pre-Approval Letter", side="buyer"),
            DocChecklistItem(name="Buyer Agency Agreement", side="buyer"),
            DocChecklistItem(name="Purchase Agreement", side="buyer"),
            DocChecklistItem(name="Earnest Money Receipt", side="buyer"),
            DocChecklistItem(name="Inspection Report", side="buyer"),
            DocChecklistItem(name="Proof of Funds", side="buyer"),
        ],
    ),
    "seller": LoanTypeChecklist(
        docs=[
            DocChecklistItem(name="Government ID", side="seller"),
            DocChecklistItem(name="Listing Agreement", side="seller"),
            DocChecklistItem(name="Property Disclosure", side="seller"),
            DocChecklistItem(name="HOA Documents", side="seller"),
            DocChecklistItem(name="Lead-Based Paint Disclosure", side="seller"),
            DocChecklistItem(name="Title / Deed", side="seller"),
            DocChecklistItem(name="Agency Disclosure", side="seller"),
        ],
    ),
}


class DscrRateTier(BaseModel):
    """One credit tier for DSCR-potential pricing: files at or above min_fico
    (and below the next-higher tier) price from annual_rate (decimal)."""

    min_fico: int = Field(ge=300, le=850)
    annual_rate: float = Field(gt=0.0, lt=0.30)


class DscrPricingSettings(BaseModel):
    """Rate assumptions for the deterministic DSCR-potential screen on
    real-estate leads (app/routers/dealer_ai_intake.py::_compute_dscr_potential).
    Admin-editable so pricing moves without a deploy. The screen shows three
    scenarios: base rate for the file's credit tier ± band_spread."""

    rate_tiers: list[DscrRateTier] = Field(
        default_factory=lambda: [
            DscrRateTier(min_fico=760, annual_rate=0.0675),
            DscrRateTier(min_fico=700, annual_rate=0.075),
            DscrRateTier(min_fico=300, annual_rate=0.0825),
        ]
    )
    band_spread: float = Field(default=0.0075, ge=0.0, lt=0.05)
    amortization_months: int = Field(default=360, ge=60, le=480)
    tax_insurance_annual_pct_of_value: float = Field(default=0.016, gt=0.0, lt=0.10)


class AdminNotificationSettings(BaseModel):
    """Client/broker activity email digest for super admins
    (services/admin_activity.py). recipients empty = every super admin."""

    enabled: bool = True
    recipients: list[str] = Field(default_factory=list)
    max_lookback_hours: int = Field(default=24, ge=1, le=168)


class MerchantProcessingSettings(BaseModel):
    """The merchant-processing offer (services/merchant_processing.py).
    `partner_email_enabled` is the kill switch on the one lender-bound email
    that goes out with no operator in the loop — the partner is told the
    moment a client accepts or declines. Off, the answer is still recorded
    and the desk sees "skipped" with a Resend button."""

    partner_email_enabled: bool = True


class FileUpdatesSettings(BaseModel):
    """Email notices from a file's timeline (services/file_events.py). In-app
    and push notices always go; these switches govern the batched emails the
    one-minute drain sends. The company address is a legal-notice address from
    the signed referral agreement, not a working inbox, so it is off until a
    partner asks for it."""

    client_email_enabled: bool = True
    team_email_enabled: bool = True
    company_email_enabled: bool = False


class ProspectOutreachAISettings(BaseModel):
    """Firm-managed preferences layered under immutable outreach safeguards.

    This is deliberately policy, not fine-tuning. Guidance may steer tone and
    emphasis, while blocked phrases are enforced after generation (including
    deterministic fallback copy) so a prompt alone is never the control.
    """

    drafting_guidance: str = Field(default="", max_length=3000)
    additional_blocked_phrases: list[str] = Field(default_factory=list, max_length=50)
    updated_at: datetime | None = None
    updated_by_user_id: UUID | None = None

    @field_validator("drafting_guidance")
    @classmethod
    def clean_guidance(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("additional_blocked_phrases")
    @classmethod
    def clean_blocked_phrases(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            phrase = " ".join(str(raw or "").split())
            if not phrase:
                continue
            if len(phrase) > 160:
                raise ValueError("blocked phrases must be 160 characters or fewer")
            key = phrase.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(phrase)
        return cleaned


class CreditLinkingSettings(BaseModel):
    """Whether credit pulls attach to file owners on their own or only by hand.

    `last_run` is the most recent sweep report (app/services/credit_links.py);
    the dedicated /credit-links routes own this section.
    """

    mode: Literal["manual", "automatic"] = "manual"
    last_run: dict[str, Any] | None = None
    #: A completed soft pull younger than this is reused instead of pulling again.
    reuse_window_days: int = 30


class AutoReviewSettings(BaseModel):
    """Whether a file's AI review runs again by itself when the file changes
    (app/services/auto_review.py), and the limits that keep that calm.

    The service reads these with its own bounds too, so a hand-edited value
    out of range falls back to the default instead of stopping the sweep.
    """

    enabled: bool = True
    #: How long a file must be quiet before its review starts.
    quiet_minutes: int = Field(default=2, ge=1, le=60)
    #: The shortest time between two automatic reviews of one file.
    min_interval_minutes: int = Field(default=10, ge=1, le=1440)
    #: Automatic reviews of one file in a day.
    daily_limit: int = Field(default=12, ge=1, le=96)
    #: Automatic reviews of all files together in a day.
    daily_total_limit: int = Field(default=100, ge=1, le=5000)


def _retired_brand_contact(field: str, value: object) -> bool:
    if field == "support_phone" and is_retired_phone(value):
        return True
    return isinstance(value, str) and contains_retired_contact(value)


class BlueprintBrandingSettings(BaseModel):
    """Public firm contact details snapshotted into each personalized blueprint."""

    company_name: str = Field(default="Qualified Commercial LLC", min_length=2, max_length=160)
    address_line1: str = Field(default=QC_STREET, min_length=2, max_length=180)
    address_line2: str = Field(default=QC_CITY, min_length=2, max_length=180)
    support_email: EmailStr = SUPPORT_EMAIL
    support_phone: str = Field(default=SUPPORT_PHONE, max_length=50)

    @field_validator(
        "support_phone", "support_email", "company_name", "address_line1", "address_line2", mode="before"
    )
    @classmethod
    def current_contact(cls, value, info: ValidationInfo):
        field = info.field_name
        value = value.strip() if isinstance(value, str) else value
        if field == "support_phone" and (not value or _retired_brand_contact(field, value)):
            # An explicitly omitted contact stays email-only. Only absent keys use the default.
            return ""
        if _retired_brand_contact(field, value) or (field == "support_email" and not value):
            return cls.model_fields[field].default
        return value

    @model_validator(mode="after")
    def current_office_address(self):
        if is_retired_qc_address(f"{self.address_line1}, {self.address_line2}"):
            self.address_line1, self.address_line2 = QC_STREET, QC_CITY
        return self


class AppSettingsData(BaseModel):
    """Full settings blob. Each section has sensible defaults so a bare table
    row still produces usable values for the UI."""

    checklists: dict[str, LoanTypeChecklist] = Field(default_factory=dict)
    # Transaction-side defaults (alembic 0025 / realtor overhaul). Keyed by
    # `"buyer"` | `"seller"`. Used by the agent's lead-stage checklist surfaces
    # (settings page, AddLeadWizard) — distinct from `checklists` above which
    # is keyed by loan type and drives funding-stage doc collection.
    transaction_checklists: dict[str, LoanTypeChecklist] = Field(
        default_factory=lambda: dict(_DEFAULT_TRANSACTION_CHECKLISTS)
    )
    ai_cadence: AICadence = Field(default_factory=AICadence)
    ai_spend: AISpendSettings = Field(default_factory=AISpendSettings)
    referrals: ReferralSettings = Field(default_factory=ReferralSettings)
    pricing: PricingSettings = Field(default_factory=PricingSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    simulator: SimulatorSettings = Field(default_factory=SimulatorSettings)
    letterhead: LetterheadSettings = Field(default_factory=LetterheadSettings)
    blueprint_branding: BlueprintBrandingSettings = Field(default_factory=BlueprintBrandingSettings)
    email_footer: EmailFooterSettings = Field(default_factory=EmailFooterSettings)
    prequal_auto_approval: PrequalAutoApprovalSettings = Field(
        default_factory=PrequalAutoApprovalSettings
    )
    property_intelligence: PropertyIntelligenceSettings = Field(
        default_factory=PropertyIntelligenceSettings
    )
    dscr_pricing: DscrPricingSettings = Field(default_factory=DscrPricingSettings)
    admin_notifications: AdminNotificationSettings = Field(
        default_factory=AdminNotificationSettings
    )
    merchant_processing: MerchantProcessingSettings = Field(
        default_factory=MerchantProcessingSettings
    )
    file_updates: FileUpdatesSettings = Field(default_factory=FileUpdatesSettings)
    credit_linking: CreditLinkingSettings = Field(default_factory=CreditLinkingSettings)
    auto_review: AutoReviewSettings = Field(default_factory=AutoReviewSettings)


class AppSettingsRead(BaseModel):
    data: AppSettingsData


class AppSettingsUpdate(BaseModel):
    """PATCH body — every section is optional. We deep-merge keys present in
    the payload onto the persisted JSONB and leave the rest untouched."""

    checklists: dict[str, LoanTypeChecklist] | None = None
    transaction_checklists: dict[str, LoanTypeChecklist] | None = None
    ai_cadence: AICadence | None = None
    ai_spend: AISpendSettings | None = None
    referrals: ReferralSettings | None = None
    pricing: PricingSettings | None = None
    security: SecuritySettings | None = None
    simulator: SimulatorSettings | None = None
    letterhead: LetterheadSettings | None = None
    blueprint_branding: BlueprintBrandingSettings | None = None
    prequal_auto_approval: PrequalAutoApprovalSettings | None = None
    property_intelligence: PropertyIntelligenceSettings | None = None
    dscr_pricing: DscrPricingSettings | None = None
    admin_notifications: AdminNotificationSettings | None = None
    email_footer: EmailFooterSettings | None = None
    merchant_processing: MerchantProcessingSettings | None = None
    file_updates: FileUpdatesSettings | None = None
    credit_linking: CreditLinkingSettings | None = None
    auto_review: AutoReviewSettings | None = None

    @field_validator("blueprint_branding", mode="before")
    @classmethod
    def reject_retired_support_phone(cls, value):
        # A saved legacy value can be omitted on reads. Refuse new writes before
        # normalization so that a stale editor cannot clear a replacement phone.
        if isinstance(value, dict) and any(
            _retired_brand_contact(field, value.get(field))
            for field in BlueprintBrandingSettings.model_fields
        ):
            from fastapi import HTTPException

            # Avoid reflecting the submitted phone or the rest of the brand in a validation error.
            raise HTTPException(422, "This support number is retired. Clear it or use an active number.")
        return value


# --- Signature image upload ---------------------------------------------


class SignatureUploadInitResponse(BaseModel):
    """Response from POST /settings/letterhead/signature/upload-init.

    s3_key      — caller PUTs the bytes to upload_url and then PATCHes
                  /settings with letterhead.signature_s3_key set to this.
    upload_url  — presigned PUT URL (expires in 5 min). None when the
                  backend is running without S3 credentials (local dev).
    """

    s3_key: str
    upload_url: str | None
