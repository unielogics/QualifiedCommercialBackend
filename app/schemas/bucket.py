from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, computed_field, field_validator

from app.schemas.application_profile import (
    ClientEvidenceBankingSummary,
    UnlockedCopyRequestStateRead,
)
from app.schemas.common import ORMModel
from app.schemas.communication import CommunicationImage

#: Shown when the desk types a PIN for a new share or upload link that is not one.
NEW_ACCESS_PIN_MESSAGE = "The access PIN must be exactly 6 digits (0-9)."


def new_access_pin(value: object) -> object:
    """A PIN typed for a NEW share or upload link: six ASCII digits, or blank.

    Blank (or absent) means the route generates one. Only new credentials are
    checked here: shares and links issued earlier with a longer code still open
    with it, because the access routes verify whatever was hashed.
    """
    if not isinstance(value, str):
        return value
    code = value.strip()
    if not code:
        return None
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError(NEW_ACCESS_PIN_MESSAGE)
    return code


PublicAnalysisClassification = Literal[
    "accounts_receivable_aging",
    "balance_sheet",
    "bank_statement",
    "business_license_or_permit",
    "collateral_debt_evidence",
    "commercial_lease",
    "current_p_and_l",
    "debt_schedule",
    "entity_or_vesting",
    "equipment_quote_or_invoice",
    "fleet_or_vehicle_schedule",
    "floorplan_mca_inventory",
    "franchise_agreement",
    "hoa",
    "identity",
    "insurance",
    "inventory_or_purchase_ledger",
    "lease_or_rent",
    "merchant_processing_offer",
    "merchant_processing_statement",
    "other",
    "payoff_or_mortgage_statement",
    "payroll_report",
    "personal_financial_statement",
    "purchase_contract",
    "real_estate_schedule",
    "tax_return",
    "transportation_authority",
    "unreadable",
]
PublicFileReviewState = Literal["checking", "received", "needs_another_copy"]
ReplacementReviewState = Literal[
    "requested", "checking", "received", "needs_another_copy"
]


class BucketTemplateRead(ORMModel):
    id: UUID
    name: str
    category: str | None
    description: str | None
    required: bool
    allow_multiple_files: bool
    is_active: bool


class BucketRequestedDocumentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    category: str | None = Field(default=None, max_length=100)
    description: str | None = None
    required: bool = True
    allow_multiple_files: bool = False
    is_custom: bool = False
    save_to_library: bool = False
    # Generic e-sign extension — a requested document can require the client
    # to sign rather than upload a file (the signed certificate becomes the
    # satisfying file). signature_kind="credit_authorization" drives the
    # identity-fields form; "custom" is any other admin-requested signed form.
    requires_signature: bool = False
    signature_kind: str | None = Field(default=None, max_length=32)
    template_file_id: UUID | None = None
    signature_document_text: str | None = None


class BucketRequestedDocumentRead(ORMModel):
    id: UUID
    bucket_id: UUID
    template_id: UUID | None
    name: str
    category: str | None
    description: str | None
    required: bool
    allow_multiple_files: bool
    status: str
    is_custom: bool
    requires_signature: bool
    signature_kind: str | None
    template_file_id: UUID | None
    signature_document_text: str | None
    #: SHA-256 of the text that signing certifies (public projections fill it
    #: in, along with the server's own credit-authorization text when the row
    #: carries none), so the page shows and echoes exactly what is certified.
    signature_document_sha256: str | None = None
    requirement_key: str | None = None
    requirement_source: dict | None = None
    # Public-room projections redact requirement_source and populate these
    # explicit, client-safe fields for password-free replacement requests.
    request_kind: Literal["unlocked_copy"] | None = None
    source_file_id: UUID | None = None
    replacement_review_state: ReplacementReviewState | None = None
    template_download_url: str | None = None
    closed_at: datetime | None = None
    closed_reason: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def source_kind(self) -> Literal["rule", "system", "manual"]:
        """Rule-driven, system-supporting, or typed by a person."""

        from app.services.bucket_requests import source_kind

        return source_kind(self.requirement_source)  # type: ignore[return-value]



# The labels the create-room form offered before the kind became a closed set.
# Folding them here keeps a dashboard still serving the old form working while
# its own deploy catches up, and matches what migration 0244 did to the rows.
LEGACY_BUCKET_TYPE_LABELS: dict[str, str] = {
    "Loan File": "loan_file",
    "Underwriting": "underwriting",
    "UrChoice Dealer Funding": "general",
    "Partner Package": "general",
    "Borrower": "general",
    "Funding Opportunity": "general",
}


def fold_legacy_bucket_type(value: object) -> object:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return None
    return LEGACY_BUCKET_TYPE_LABELS.get(stripped, stripped)


class BucketCreate(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    bucket_type: str | None = Field(
        default=None,
        max_length=80,
        pattern=r"^(general|loan_file|underwriting|application_profile|dealer_ai_intake|main_street_intake|real_estate_ai_intake|mca_refinance_intake|commercial_foreclosure_rescue|business_capital_referral)$",
    )
    client_name: str | None = Field(default=None, max_length=180)
    purpose: str | None = Field(default=None, max_length=255)
    description: str | None = None

    @field_validator("bucket_type", mode="before")
    @classmethod
    def _fold_legacy_bucket_type_labels(cls, value: object) -> object:
        return fold_legacy_bucket_type(value)



class BucketUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=180)
    bucket_type: str | None = Field(
        default=None,
        max_length=80,
        pattern=r"^(general|loan_file|underwriting|application_profile|dealer_ai_intake|main_street_intake|real_estate_ai_intake|mca_refinance_intake|commercial_foreclosure_rescue|business_capital_referral)$",
    )
    client_name: str | None = Field(default=None, max_length=180)
    purpose: str | None = Field(default=None, max_length=255)
    description: str | None = None
    status: str | None = Field(default=None, max_length=40)
    name_sync_mode: Literal["linked", "custom"] | None = None

    @field_validator("bucket_type", mode="before")
    @classmethod
    def _fold_legacy_bucket_type_labels(cls, value: object) -> object:
        return fold_legacy_bucket_type(value)



class BucketLinkedFileRead(BaseModel):
    id: UUID
    kind: str
    label: str
    reference: str | None = None
    email: str | None = None
    phone: str | None = None
    route: str
    surface: str


class BucketRead(ORMModel):
    id: UUID
    name: str
    bucket_type: str | None
    client_name: str | None
    purpose: str | None
    description: str | None
    status: str
    name_sync_mode: Literal["linked", "custom"] = "custom"
    linked_name: str | None = None
    created_by_id: UUID | None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    retention_class: str = "bucket_record"
    protected_until: datetime | None = None
    legal_hold: bool = False
    retention_state: Literal[
        "legal_hold", "protected", "expired", "unclassified"
    ] = "unclassified"
    file_count: int = 0
    uploaded_file_count: int = 0
    # What the client still owes versus what the archive closed, so the list
    # can show overload (one live bucket carries 17 open asks) at a glance.
    open_request_count: int = 0
    closed_request_count: int = 0
    file_names: list[str] = Field(default_factory=list)
    linked_files: list[BucketLinkedFileRead] = Field(default_factory=list)


class BucketDetail(BucketRead):
    ai_context: dict | None = None
    requested_documents: list[BucketRequestedDocumentRead] = []
    files: list[BucketFileRead] = []
    upload_links: list[BucketUploadLinkRead] = []
    shares: list[BucketShareRead] = []
    vendor_access: list[BucketVendorAccessRead] = []
    public_shares: list[BucketPublicShareRead] = []
    notes: list[BucketNoteRead] = []
    activity: list[BucketActivityRead] = []


class BucketUploadLinkCreate(BaseModel):
    recipient_name: str = Field(min_length=1, max_length=180)
    recipient_email: EmailStr | None = None
    expires_at: datetime | None = None
    allow_notes: bool = True
    allow_multiple_sessions: bool = True
    can_use_ai_chat: bool = True
    can_view_ai_tasks: bool = True
    passcode: str | None = Field(default=None, pattern=r"^[0-9]{6}$")

    @field_validator("recipient_email", mode="before")
    @classmethod
    def empty_email_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("passcode", mode="before")
    @classmethod
    def six_digit_pin(cls, value: object) -> object:
        return new_access_pin(value)


class BucketUploadLinkRead(ORMModel):
    id: UUID
    bucket_id: UUID
    token: str
    recipient_name: str
    recipient_email: str | None
    expires_at: datetime | None
    allow_notes: bool
    allow_multiple_sessions: bool
    can_use_ai_chat: bool
    can_view_ai_tasks: bool
    status: str
    completed_at: datetime | None
    created_at: datetime
    upload_url: str | None = None
    passcode: str | None = None


class BucketUploadLinkPasscodeResetRead(BaseModel):
    upload_link: BucketUploadLinkRead
    passcode: str


class BucketRequestBucketRead(BaseModel):
    name: str
    client_name: str | None = None
    purpose: str | None = None


class BucketRequestInfoRead(BaseModel):
    locale: Literal["en", "es"] = "en"
    experience_mode: Literal["application", "blueprint"] = "application"
    bucket: BucketRequestBucketRead
    recipient_name: str
    recipient_email: str | None
    requires_passcode: bool
    status: str


class BucketRequestAccessRequest(BaseModel):
    passcode: str = Field(min_length=1, max_length=80)


class BucketRequestPasscodeChange(BucketRequestAccessRequest):
    """The client replaces the PIN we generated with six digits of their own."""

    new_passcode: str = Field(min_length=1, max_length=12)


class BucketRequestPasscodeChanged(BaseModel):
    ok: bool = True
    passcode_needs_setup: bool = False


class BucketRequestUploadedFileRead(ORMModel):
    id: UUID
    bucket_id: UUID
    document_family_id: UUID | None = None
    document_version_number: int = 1
    is_current_document_version: bool = True
    document_version_status: str = "current"
    supersedes_file_id: UUID | None = None
    duplicate_of_file_id: UUID | None = None
    requested_document_id: UUID | None
    parent_zip_file_id: UUID | None = None
    zip_entry_path: str | None = None
    extraction_status: str | None = None
    extraction_reason: str | None = None
    file_name: str
    content_type: str
    size_bytes: int
    uploaded_by_name: str | None
    uploaded_by_email: str | None
    #: How this document got here. Null on rows written before the trail existed.
    source_kind: str | None = None
    source_detail: str | None = None
    #: One readable line for the operator, e.g. "Uploaded by a field rep · Dana Ruiz".
    source_label: str | None = None
    status: str
    is_password_protected: bool = False
    unlocked_copy_request: UnlockedCopyRequestStateRead | None = None
    analysis_status: Literal[
        "pending",
        "queued",
        "processing",
        "running",
        "completed",
        "failed",
        "skipped",
    ] | None = None
    analysis_reason_code: Literal[
        "analysis_pending",
        "analysis_failed",
        "password_protected",
        "archive_container",
        "unreadable",
    ] | None = None
    analysis_classification: PublicAnalysisClassification | None = None
    analysis_review_state: PublicFileReviewState = "checking"
    created_at: datetime
    updated_at: datetime


class BucketRequestAccessRead(BaseModel):
    locale: Literal["en", "es"] = "en"
    # The generic upload room serves three distinct backends.  Returning the
    # resolved kind after the PIN gate keeps the browser from probing the
    # other two backends and treating their expected 404s as feature errors.
    room_kind: Literal["dealer", "application", "basic"] = "basic"
    capabilities: list[str] = Field(default_factory=list)
    bucket: BucketRequestBucketRead
    recipient_name: str
    recipient_email: str | None
    allow_notes: bool
    can_use_ai_chat: bool = True
    can_view_ai_tasks: bool = True
    # True until the client replaces the generated PIN with one they chose.
    passcode_needs_setup: bool = False
    requested_documents: list[BucketRequestedDocumentRead]
    files: list[BucketRequestUploadedFileRead] = []
    ai_summary: dict | None = None
    evidence_banking_summary: ClientEvidenceBankingSummary | None = None


class BucketEvidenceUploadInit(BaseModel):
    replaces_file_id: UUID | None = None
    expected_document_version: int | None = Field(default=None, ge=1)
    idempotency_key: UUID | None = None
    requested_document_id: UUID | None = None
    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = "application/octet-stream"
    size_bytes: int = Field(default=0, ge=0)


class BucketFileUploadInit(BucketEvidenceUploadInit):
    uploader_name: str = Field(min_length=1, max_length=180)
    uploader_email: EmailStr | None = None
    note: str | None = None
    passcode: str | None = None

    @field_validator("uploader_email", mode="before")
    @classmethod
    def empty_email_to_none(cls, value: object) -> object:
        return None if value == "" else value


class BucketFileUploadInitResponse(BaseModel):
    file_id: UUID
    upload_url: str
    s3_key: str
    required_headers: dict[str, str]
    already_uploaded: bool = False


class BucketUploadComplete(BaseModel):
    file_id: UUID
    note: str | None = None


class BucketFileRead(ORMModel):
    id: UUID
    bucket_id: UUID
    document_family_id: UUID | None = None
    document_version_number: int = 1
    is_current_document_version: bool = True
    document_version_status: str = "current"
    supersedes_file_id: UUID | None = None
    duplicate_of_file_id: UUID | None = None
    requested_document_id: UUID | None
    parent_zip_file_id: UUID | None = None
    zip_entry_path: str | None = None
    extraction_status: str | None = None
    extraction_reason: str | None = None
    file_name: str
    s3_key: str
    content_type: str
    size_bytes: int
    uploaded_by_name: str | None
    uploaded_by_email: str | None
    uploaded_by_user_id: UUID | None = None
    source_kind: str | None = None
    source_detail: str | None = None
    source_label: str | None = None
    retention_class: str | None = None
    protected_until: datetime | None = None
    legal_hold: bool = False
    retention_state: Literal[
        "legal_hold", "protected", "expired", "unclassified"
    ] = "unclassified"
    source_entity_type: str | None = None
    source_entity_id: UUID | None = None
    source_immutable_ref: str | None = None
    status: str
    deleted_at: datetime | None = None
    deleted_by_user_id: UUID | None = None
    delete_storage_status: str | None = None
    created_at: datetime
    updated_at: datetime


class BucketFileUrl(BaseModel):
    url: str
    expires_in: int


class BucketDocumentVersionRead(ORMModel):
    id: UUID
    bucket_id: UUID
    file_name: str
    content_type: str
    size_bytes: int
    created_at: datetime
    updated_at: datetime
    uploaded_by_name: str | None = None
    status: str
    document_family_id: UUID
    document_version_number: int
    is_current_document_version: bool
    document_version_status: str
    supersedes_file_id: UUID | None = None
    duplicate_of_file_id: UUID | None = None
    analysis_status: str | None = None
    analysis_reason_code: str | None = None
    analysis_review_state: str | None = None
    can_preview: bool = False
    can_download: bool = False


class BucketDocumentHistoryRead(BaseModel):
    document_family_id: UUID
    current_file_id: UUID | None = None
    latest_file_id: UUID
    can_upload_new_version: bool
    versions: list[BucketDocumentVersionRead]


class BucketFileSelection(BaseModel):
    """Ids of files in one room, as the operator checked them."""

    file_ids: list[UUID] = Field(min_length=1, max_length=200)


class BucketFileRemovalBlocked(BaseModel):
    file_id: UUID
    file_name: str
    reason: str


class BucketFilesRemoveResult(BaseModel):
    removed: list[UUID]
    blocked: list[BucketFileRemovalBlocked]
    missing: list[UUID]


class BucketFileAnnotationCreate(BaseModel):
    page_number: int = Field(default=1, ge=1)
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)
    comment: str = Field(min_length=1)
    passcode: str | None = Field(default=None, max_length=80)


class BucketFileAnnotationRead(ORMModel):
    id: UUID
    bucket_id: UUID
    file_id: UUID
    share_id: UUID | None
    vendor_access_id: UUID | None = None
    page_number: int
    x: float
    y: float
    width: float
    height: float
    comment: str
    author_name: str
    author_role: str
    created_at: datetime
    updated_at: datetime


class BucketSheetPreviewRead(BaseModel):
    name: str
    rows: list[list[str]]
    total_rows: int
    total_cols: int
    truncated_rows: bool = False
    truncated_cols: bool = False
    warnings: list[str] = Field(default_factory=list)


class BucketFileSheetsRead(BaseModel):
    """A spreadsheet's visible sheets as rows, parsed server-side by the same
    reader the AI analysis uses, so the review screen shows what the AI saw.
    When the file could not be read, `error_code` says why (locked,
    not_a_workbook, empty, parse_failed) and `sheets` is empty."""

    kind: str | None = None
    sheet_names: list[str] = Field(default_factory=list)
    sheets: list[BucketSheetPreviewRead] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    encoding: str | None = None
    delimiter: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class BucketFileReviewRead(BaseModel):
    file: BucketFileRead
    preview_url: str | None
    annotations: list[BucketFileAnnotationRead]
    # Present only for .xlsx / .xls / .csv files (by name or stored type).
    sheets: BucketFileSheetsRead | None = None


class BucketShareCreate(BaseModel):
    recipient_name: str = Field(min_length=1, max_length=180)
    recipient_email: EmailStr | None = None
    file_ids: list[UUID] = Field(min_length=1)
    # New shares get six digits like every other PIN. Shares created before
    # this rule keep their longer code: share access verifies the stored hash.
    passcode: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    can_preview: bool = True
    can_download: bool = False
    can_add_notes: bool = True
    can_upload: bool = False
    can_see_internal_notes: bool = False
    can_use_ai_chat: bool = True
    can_view_ai_summary: bool = True
    can_view_ai_tasks: bool = True
    can_propose_tasks: bool = True
    expires_at: datetime | None = None

    @field_validator("recipient_email", mode="before")
    @classmethod
    def empty_email_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("passcode", mode="before")
    @classmethod
    def six_digit_pin(cls, value: object) -> object:
        return new_access_pin(value)


class BucketShareEmailRequest(BaseModel):
    """Email an existing share's access (link + one-time passcode) from the acting
    admin's connected Gmail. The passcode is supplied by the caller (known only at
    create/regenerate time — the server stores only its hash), so the composer echoes
    it back here to embed in the body."""

    to_emails: list[EmailStr] = Field(min_length=1, max_length=25)
    cc_emails: list[EmailStr] = Field(default_factory=list, max_length=25)
    subject: str = Field(min_length=1, max_length=512)
    body: str = Field(min_length=1, max_length=12000)


class BucketShareEmailResponse(BaseModel):
    ok: bool
    sent: int
    detail: str | None = None


class BucketShareRead(ORMModel):
    id: UUID
    bucket_id: UUID
    token: str
    recipient_name: str
    recipient_email: str | None
    file_delivery_only: bool = False
    can_preview: bool
    can_download: bool
    can_add_notes: bool
    can_upload: bool
    can_see_internal_notes: bool
    can_use_ai_chat: bool
    can_view_ai_summary: bool
    can_view_ai_tasks: bool
    can_propose_tasks: bool
    status: str
    expires_at: datetime | None
    last_accessed_at: datetime | None
    view_count: int
    download_count: int
    created_at: datetime
    files: list[BucketFileRead] = []
    share_url: str | None = None
    passcode: str | None = None


class BucketSharePatch(BaseModel):
    can_download: bool | None = None
    can_add_notes: bool | None = None
    can_upload: bool | None = None
    can_use_ai_chat: bool | None = None
    can_view_ai_summary: bool | None = None
    can_view_ai_tasks: bool | None = None
    can_propose_tasks: bool | None = None
    expires_at: datetime | None = None
    file_ids: list[UUID] | None = None
    status: str | None = None


class BucketSharePasscodeResetRead(BaseModel):
    share: BucketShareRead
    passcode: str


class BucketVendorRead(ORMModel):
    id: UUID
    email: EmailStr | str
    name: str
    role: str
    created_at: datetime | None = None


class BucketVendorAccessCreate(BaseModel):
    vendor_user_id: UUID | None = None
    vendor_name: str | None = Field(default=None, max_length=180)
    vendor_email: EmailStr | None = None
    file_scope: str = Field(default="all_active", pattern="^(all_active|selected)$")
    file_ids: list[UUID] = []
    can_preview: bool = True
    can_download: bool = False
    can_add_notes: bool = True
    can_see_internal_notes: bool = False
    can_use_ai_chat: bool = True
    can_view_ai_summary: bool = True
    can_view_ai_tasks: bool = True
    can_propose_tasks: bool = True
    expires_at: datetime | None = None

    @field_validator("vendor_email", mode="before")
    @classmethod
    def empty_vendor_email_to_none(cls, value: object) -> object:
        return None if value == "" else value


class BucketVendorAccessPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|revoked)$")
    expires_at: datetime | None = None
    file_scope: str | None = Field(default=None, pattern="^(all_active|selected)$")
    file_ids: list[UUID] | None = None
    can_preview: bool | None = None
    can_download: bool | None = None
    can_add_notes: bool | None = None
    can_see_internal_notes: bool | None = None
    can_use_ai_chat: bool | None = None
    can_view_ai_summary: bool | None = None
    can_view_ai_tasks: bool | None = None
    can_propose_tasks: bool | None = None


class BucketVendorAccessRead(ORMModel):
    id: UUID
    bucket_id: UUID
    vendor_user_id: UUID
    vendor_name: str | None = None
    vendor_email: str | None = None
    status: str
    expires_at: datetime | None
    file_scope: str
    can_preview: bool
    can_download: bool
    can_add_notes: bool
    can_see_internal_notes: bool
    can_use_ai_chat: bool
    can_view_ai_summary: bool
    can_view_ai_tasks: bool
    can_propose_tasks: bool
    last_accessed_at: datetime | None
    view_count: int
    download_count: int
    created_at: datetime
    updated_at: datetime
    files: list[BucketFileRead] = []


class BucketVendorBucketRead(BucketRead):
    vendor_access: BucketVendorAccessRead


class BucketVendorAccessReadResponse(BaseModel):
    bucket: BucketRead
    vendor_access: BucketVendorAccessRead
    files: list[BucketShareFileRead]
    notes: list[BucketNoteRead]
    ai_summary: dict | None = None
    ai_tasks: list[BucketAIActionItemRead] = []


class BucketShareAccessRequest(BaseModel):
    passcode: str


class BucketShareInfoRead(BaseModel):
    bucket: BucketRead
    file_delivery_only: bool = False
    recipient_name: str
    recipient_email: str | None
    can_download: bool
    can_add_notes: bool
    can_use_ai_chat: bool = True
    can_view_ai_summary: bool = True
    can_view_ai_tasks: bool = True
    can_propose_tasks: bool = True


class BucketShareFileRead(BucketFileRead):
    # Internal storage key must never reach external share/vendor recipients;
    # they download via the server-signed preview_url/download_url only.
    s3_key: str = Field(exclude=True)
    preview_url: str | None = None
    download_url: str | None = None


class BucketShareAccessRead(BaseModel):
    bucket: BucketRead
    share: BucketShareRead
    files: list[BucketShareFileRead]
    notes: list[BucketNoteRead]
    ai_summary: dict | None = None
    ai_tasks: list[BucketAIActionItemRead] = []


class BucketPublicShareCreate(BaseModel):
    """No-login, no-passcode share link. Preview/download only — no notes,
    AI chat, or task capabilities, unlike BucketShare."""

    recipient_name: str | None = Field(default=None, max_length=180)
    file_ids: list[UUID] = Field(min_length=1)
    can_preview: bool = True
    can_download: bool = True
    expires_at: datetime | None = None


class BucketPublicShareRead(ORMModel):
    id: UUID
    bucket_id: UUID
    token: str
    recipient_name: str | None
    can_preview: bool
    can_download: bool
    status: str
    expires_at: datetime | None
    last_accessed_at: datetime | None
    view_count: int
    download_count: int
    created_at: datetime
    files: list[BucketFileRead] = []
    share_url: str | None = None


class BucketPublicShareFileRead(BucketFileRead):
    s3_key: str = Field(exclude=True)
    preview_url: str | None = None
    download_url: str | None = None


class BucketPublicShareAccessRead(BaseModel):
    bucket: BucketRead
    share: BucketPublicShareRead
    files: list[BucketPublicShareFileRead]


class BucketNoteCreate(BaseModel):
    content: str = Field(min_length=1)
    visibility: str = "admin"


class BucketSharedNoteCreate(BaseModel):
    passcode: str
    content: str = Field(min_length=1)


class BucketSharedDownloadCreate(BaseModel):
    passcode: str


class BucketNoteImageRead(BaseModel):
    id: UUID
    filename: str
    mime_type: str
    size_bytes: int
    #: Signed and short-lived. None when object storage is not configured.
    url: str | None = None


class BucketNoteRead(ORMModel):
    id: UUID
    bucket_id: UUID
    share_id: UUID | None
    vendor_access_id: UUID | None = None
    author_name: str
    author_role: str
    visibility: str
    content: str
    created_at: datetime
    updated_at: datetime
    #: Images pasted into this note, oldest first.
    images: list[BucketNoteImageRead] = []


class BucketActivityRead(ORMModel):
    id: UUID
    bucket_id: UUID
    actor_user_id: UUID | None
    actor_name: str | None
    actor_email: str | None
    actor_role: str | None
    action: str
    target_type: str | None
    target_id: str | None
    detail: str | None
    ip_address: str | None
    user_agent: str | None
    created_at: datetime


class BucketActivityPage(BaseModel):
    items: list[BucketActivityRead]
    total: int
    limit: int
    offset: int


class BucketAIContextPatch(BaseModel):
    deal_type: str | None = Field(default=None, max_length=160)
    documentation_level: str | None = Field(default=None, max_length=120)
    collateral_type: str | None = Field(default=None, max_length=160)
    loan_purpose: str | None = Field(default=None, max_length=180)
    underwriting_focus: str | None = Field(default=None, max_length=1200)
    custom_instructions: str | None = Field(default=None, max_length=2500)


class BucketAIReviewCreate(BaseModel):
    context: BucketAIContextPatch | None = None


class BucketAIReviewRead(ORMModel):
    id: UUID
    bucket_id: UUID
    requested_by_user_id: UUID | None
    status: str
    context_snapshot: dict | None
    file_ids: list | None
    provider: str | None
    model: str | None
    result: dict | None
    error: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class BucketAIChatMessageCreate(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    passcode: str | None = Field(default=None, max_length=80)


class BucketAIMessageRead(ORMModel):
    id: UUID
    bucket_id: UUID
    upload_link_id: UUID | None
    share_id: UUID | None
    vendor_access_id: UUID | None = None
    user_id: UUID | None
    audience: str
    role: str
    # "operator" when a person from the desk typed it, "client" for the borrower,
    # None on rows written before the takeover work. The rooms render an operator
    # turn as a human reply rather than as the borrower's own message.
    sender_kind: str | None = None
    author_name: str | None
    content: str
    proposed_context_patch: dict | None
    metadata_json: dict | None
    provider: str | None
    model: str | None
    created_at: datetime
    images: list[CommunicationImage] = Field(default_factory=list)


class IntakeChatActionRead(ORMModel):
    id: UUID
    source_message_id: UUID
    requested_document_id: UUID | None = None
    requirement_key: str
    action_type: str
    template_kind: str | None = None
    label: str
    status: str
    expires_at: datetime
    executed_at: datetime | None = None
    result: dict | None = None


class IntakeChatActionExecute(BaseModel):
    passcode: str | None = Field(default=None, max_length=80)


class IntakeChatActionResult(BaseModel):
    action_id: UUID
    status: Literal["executed", "failed"]
    detail: str
    download_url: str | None = None
    room_url: str | None = None
    delivery: dict | None = None
    #: The form or worksheet page a "Complete now" / "Open the worksheet" click
    #: opens. `room_url` stays populated beside it for clients that predate it.
    form_url: str | None = None
    #: The worksheet PIN, when the link carries one. Shown by the page once.
    access_code: str | None = None


class BucketAIChatResponse(BaseModel):
    messages: list[BucketAIMessageRead]
    proposed_action_items: list[BucketAIActionItemRead] = []
    chat_actions: list[IntakeChatActionRead] = []


class BucketAIActionItemRead(ORMModel):
    id: UUID
    bucket_id: UUID
    source_message_id: UUID | None
    upload_link_id: UUID | None
    share_id: UUID | None
    vendor_access_id: UUID | None = None
    file_id: UUID | None
    requested_document_id: UUID | None
    status: str
    route: str
    title: str
    instructions: str
    rationale: str | None
    created_by: str
    created_by_user_id: UUID | None
    approved_by_user_id: UUID | None
    approved_at: datetime | None
    completed_at: datetime | None
    # With status "closed": when and why the system closed it (file_closed,
    # room_archived). services/ai_suggestion_closure owns both.
    closed_at: datetime | None = None
    closed_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class BucketAIActionItemQueueRead(BucketAIActionItemRead):
    """An action item seen from the desk's queue rather than from its bucket."""

    bucket_name: str
    client_name: str | None = None
    intake_id: UUID | None = None
    href: str
    # Only an admin-routed item can be approved without choosing a recipient;
    # the others need the bucket workspace to pick the share, vendor or uploader.
    approvable_here: bool = True


class BucketAIActionItemCreate(BaseModel):
    status: str = Field(default="approved", pattern="^(proposed|approved|rejected|completed)$")
    route: str = Field(default="admin", pattern="^(admin|uploader|share|vendor)$")
    upload_link_id: UUID | None = None
    share_id: UUID | None = None
    vendor_access_id: UUID | None = None
    file_id: UUID | None = None
    requested_document_id: UUID | None = None
    title: str = Field(min_length=1, max_length=220)
    instructions: str = Field(min_length=1)
    rationale: str | None = None


class BucketAIActionItemPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(proposed|approved|rejected|completed)$")
    route: str | None = Field(default=None, pattern="^(admin|uploader|share|vendor)$")
    upload_link_id: UUID | None = None
    share_id: UUID | None = None
    vendor_access_id: UUID | None = None
    file_id: UUID | None = None
    requested_document_id: UUID | None = None
    title: str | None = Field(default=None, min_length=1, max_length=220)
    instructions: str | None = Field(default=None, min_length=1)
    rationale: str | None = None


class BucketAISummaryRead(BaseModel):
    summary: dict | None = None
