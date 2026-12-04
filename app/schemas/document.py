from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field

from app.enums import DocStatus
from app.schemas.common import ORMModel


class DocumentRead(ORMModel):
    id: UUID
    loan_id: UUID
    name: str
    category: str | None
    s3_key: str | None
    status: DocStatus
    requested_on: date | None
    received_on: date | None
    verified_at: datetime | None
    verified_by: str | None
    # AI scan + checklist linkage (alembic 0017)
    checklist_key: str | None = None
    is_other: bool = False
    ai_notes: str | None = None
    ai_scan_status: str = "unscanned"
    ai_scan_confidence: Decimal | None = None
    # Per-loan due date (alembic 0022). When set, overrides the
    # default `requested_on + due_offset_days` math; the cron uses
    # whatever non-null value lives here. NULL = computed default.
    due_date: date | None = None
    document_version_number: int = 0
    document_latest_version_number: int = 0
    document_version_status: str = "current"
    document_has_pending_version: bool = False
    file_name: str | None = None
    uploaded_at: datetime | None = None
    content_type: str | None = None
    preview_path: str | None = None


class VaultTotals(BaseModel):
    borrowers: int
    loan_files: int
    documents: int
    need_attention: int


class VaultLoanSummary(BaseModel):
    loan_id: UUID
    deal_id: str
    borrower_id: UUID
    borrower_name: str
    entity_name: str | None = None
    address: str
    city: str | None = None
    state: str | None = None
    stage: str
    documents: int
    requested: int
    pending_review: int
    verified: int
    flagged: int
    updated_at: datetime


class VaultLoanPage(BaseModel):
    items: list[VaultLoanSummary]
    totals: VaultTotals
    total: int
    limit: int
    offset: int


class VaultDocumentPage(BaseModel):
    items: list[DocumentRead]
    total: int
    limit: int
    offset: int


class DocumentPatch(BaseModel):
    """Partial update from the loan detail's Workflow tab.
    Fields are independently optional; missing keys leave the column
    alone, explicit `null` (where applicable) clears the override.

    Mutable today:
      - `due_date` — set/clear the per-loan due date override
      - `status`   — flip between REQUESTED ↔ SKIPPED (alembic 0023)
      - `name`     — rename a custom doc the agent created"""

    due_date: date | None = None
    status: DocStatus | None = None
    name: str | None = None
    # Sentinel string the PATCH handler reads to distinguish
    # "leave alone" (key absent) from "clear" (key=null). pydantic
    # collapses both to None, so the handler uses model_fields_set.


class DocumentCustomCreate(BaseModel):
    """POST /loans/{id}/documents/custom — operator/agent adds a
    one-off doc to a single loan's collection plan. Creates a
    `Document` row with `is_other=True, checklist_key=null,
    status=REQUESTED, requested_on=today` and returns the new row.
    Used by the WorkflowTab's "+ Add custom item" button and the
    SmartIntakeModal's pre-loan Documents step."""

    name: str
    due_date: date | None = None
    # Optional checklist anchor. When set, points the custom doc at
    # an existing checklist key so the cron knows which slot it
    # fulfills. Most custom items leave this null.
    checklist_key: str | None = None


class WorkflowDocRead(BaseModel):
    """One row of the loan's Workflow tab — the AI's collection
    plan for that document. Joins the Document with the per-loan-type
    checklist offset + the live scenario classifier so the operator
    sees exactly what the AI will do next.

    Surfaced by `GET /loans/{loan_id}/workflow`. Read-only; mutations
    go through PATCH /documents/{id}.
    """

    document_id: UUID
    name: str
    status: DocStatus
    checklist_key: str | None
    is_other: bool
    requested_on: date | None
    received_on: date | None
    # The actual due_date stored on the row (NULL when default).
    due_date: date | None
    # The default that would apply if `due_date` is cleared —
    # `requested_on + due_offset_days` (per-item if available, else
    # the loan-type's `first_reminder_days`).
    default_due_date: date | None
    # The date the cron will use today. Equals `due_date` if set,
    # otherwise `default_due_date`. NULL only when both are unknown
    # (e.g. requested_on missing on a malformed legacy row).
    effective_due_date: date | None
    # Positive = before due, negative = overdue, 0 = due today.
    # NULL when no effective due date.
    days_until_due: int | None
    # Active collection scenario or None when out of range
    # (4+ days before due, or doc not in REQUESTED status).
    scenario: str | None
    # The next scenario the doc will transition into (and how many
    # days from today). Helps the operator see what's coming.
    next_scenario: str | None = None
    next_scenario_in_days: int | None = None
    # Which side of the transaction this doc applies to (alembic
    # 0023). Carried so the Workflow tab can show a side pill per
    # row. Falls back to "both" for is_other / custom rows.
    side: str = "both"


class WorkflowRunResult(BaseModel):
    """Returned by POST /loans/{loan_id}/run-doc-reminders. Echoes
    the per-scenario count so the UI can show "1 just_late, 2
    heads_up sent" alongside any chat preview."""

    counts: dict[str, int]


class DocumentRequest(BaseModel):
    loan_id: UUID
    name: str
    category: str | None = None
    due_in_days: int = 7


class DocumentUploadInit(BaseModel):
    loan_id: UUID
    name: str
    content_type: str = "application/pdf"
    # Legacy free-form vault tab — "experience" / "active_asset".
    category: str | None = None

    # ── Categorization (Phase B) ─────────────────────────────────
    # Picks one of three paths in upload-init:
    #   fulfill_document_id set → fill the existing REQUESTED row
    #   checklist_key set       → create a new doc linked to that
    #                              checklist item (no requested row
    #                              existed, e.g. legacy loan)
    #   is_other = True         → off-checklist upload; vision scan
    #                              may auto-link if the model
    #                              recognizes a known type.
    fulfill_document_id: UUID | None = None
    checklist_key: str | None = None
    is_other: bool = False
    replace_document_id: UUID | None = None
    expected_document_version: int | None = Field(default=None, ge=0)
    idempotency_key: UUID | None = None


class DocumentUploadInitResponse(BaseModel):
    document_id: UUID
    upload_url: str | None  # presigned S3 PUT URL; None when S3 not configured
    s3_key: str
    version_id: UUID | None = None


class DocumentUploadComplete(BaseModel):
    """Posted from the client after the S3 PUT succeeds. Flips the
    doc to RECEIVED + queues a vision scan."""

    document_id: UUID
    version_id: UUID | None = None


# ── Required documents (drives upload modal's checklist picker) ──

class RequiredDocumentRead(BaseModel):
    """One row of the loan's outstanding doc requirements. Joins the
    loan's `LoanTypeChecklist` against existing Document rows so the
    UI knows which slots are filled, in flight, or empty.

    Sentinel "Other" entry has checklist_key=None, is_other=True.
    """

    checklist_key: str | None
    label: str
    required: bool = False
    auto_request: bool = False
    is_other: bool = False
    current_document_id: UUID | None = None
    current_status: DocStatus | None = None
    received_on: date | None = None
    verified_at: datetime | None = None
    days_since_requested: int | None = None
