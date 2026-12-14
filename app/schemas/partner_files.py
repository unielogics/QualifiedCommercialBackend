from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.partner_file_comments import PartnerFileCommentRead
from app.services.upload_validation import DEFAULT_MAX_UPLOAD_BYTES

PartnerFileFilter = Literal["all", "draft", "with_lender", "needs_info", "decided"]
PartnerFileStatus = Literal[
    "draft", "in_review", "with_lender", "needs_info", "approved", "funded", "declined", "closed"
]


class PartnerFileItem(BaseModel):
    id: UUID
    kind: Literal["draft", "file"]
    reference: str
    business_name: str
    created_at: datetime
    profile_id: UUID | None
    document_progress: str
    status: PartnerFileStatus
    approved_amount: float | None = None


class PartnerFileCounts(BaseModel):
    all: int
    draft: int
    with_lender: int
    needs_info: int
    decided: int


class PartnerFilePage(BaseModel):
    items: list[PartnerFileItem]
    counts: PartnerFileCounts
    total: int
    offset: int
    limit: int


class PartnerFileSubmission(BaseModel):
    contact_name: str
    email: str | None
    phone: str | None
    program_name: str | None
    requested_amount: float | None
    loan_purpose: str | None


class PartnerFileDocument(BaseModel):
    id: UUID
    file_name: str
    content_type: str | None
    size_bytes: int
    received_at: datetime
    preview_available: bool = False


class PartnerSubmittedFile(BaseModel):
    id: UUID
    reference: str
    business_name: str
    company_name: str
    status: PartnerFileStatus
    approved_amount: float | None = None
    submitted_at: datetime
    submission: PartnerFileSubmission
    documents: list[PartnerFileDocument]
    qc_comments: list[PartnerFileCommentRead]
    notes: list[PartnerFileCommentRead]
    can_upload_documents: bool


class PartnerFileUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="application/octet-stream", max_length=180)
    size_bytes: int = Field(gt=0, le=DEFAULT_MAX_UPLOAD_BYTES)
    idempotency_key: UUID
    source_confirmed: Literal[True]
    includes_tax_information: bool


class PartnerFileUploadInit(BaseModel):
    file_id: UUID
    upload_url: str
    required_headers: dict[str, str]
    already_uploaded: bool = False


class PartnerFileUploadComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: UUID
