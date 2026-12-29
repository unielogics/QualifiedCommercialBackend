"""Unified operator file read models.

These schemas are the API contract for QCDashboard's Operator Console spine:
Deals, Loans, Buckets, AI intakes, and Dealer OS rep files are still stored in
their domain tables, but the dashboard reads them through one normalized shape.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from app.schemas.fee_economics import (
    ClosingMilestone,
    FeeEconomics,
    FeePricingPatch,
    ProjectedFeeEconomics,
)

UnifiedVertical = Literal["real_estate", "main_street", "dealer", "mca"]
UnifiedOrigin = Literal["console", "agent", "rep", "dealer", "ai_intake"]
UnifiedSourceKind = Literal["deal", "loan", "intake", "bucket", "dealer"]
UnifiedTone = Literal["ok", "warn", "bad", "mut", "acc", "gold", "pet"]
UnderwritingLifecycleStatus = Literal[
    "screening",
    "submitted",
    "collecting_docs",
    "in_underwriting",
    "term_sheet_provided",
    "approved",
    "closed_won",
    "closed_lost",
    "denied",
]


class UnifiedStage(BaseModel):
    key: str
    label: str
    index: int
    total: int
    family: Literal["working", "funding"]


class UnifiedDocumentProgress(BaseModel):
    docs_uploaded: int = 0
    docs_total: int = 0
    signatures_uploaded: int = 0
    signatures_total: int = 0
    bucket_progress_label: str = "No room"


class UnifiedGate(BaseModel):
    key: str
    label: str
    state: Literal["locked", "ready", "passed"]
    ready: bool
    blockers: list[str] = Field(default_factory=list)


class UnifiedDocumentRequirement(BaseModel):
    key: str
    label: str
    kind: Literal["document", "signature"] = "document"
    required: bool = True
    status: Literal["missing", "requested", "received", "complete"] = "missing"


class UnifiedDocumentPack(BaseModel):
    vertical: UnifiedVertical
    documents: list[UnifiedDocumentRequirement] = Field(default_factory=list)
    signatures: list[UnifiedDocumentRequirement] = Field(default_factory=list)


class UnifiedSource(BaseModel):
    kind: UnifiedSourceKind
    id: UUID
    ref: str
    label: str
    relationship: str
    route: str | None = None


class UnifiedParticipant(BaseModel):
    name: str
    role: str
    email: str | None = None
    phone: str | None = None


class UnifiedProfile(BaseModel):
    shape: Literal["person", "business", "person_and_business"]
    person: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    business: dict[str, str | int | float | bool | None] = Field(default_factory=dict)


class UnifiedActivity(BaseModel):
    id: UUID
    source: Literal["funding", "client", "bucket", "intake", "dealer"]
    action: str
    actor_name: str | None = None
    actor_role: str | None = None
    detail: str | None = None
    metadata: dict = Field(default_factory=dict)
    created_at: datetime


class UnifiedActionDefinition(BaseModel):
    key: str
    label: str
    method: Literal["POST", "PATCH", "DELETE"]
    path: str
    tone: Literal["default", "danger"] = "default"
    effects: list[str] = Field(default_factory=list)
    reversible: bool
    external: bool = False
    confirmation_label: str


class PlaidMonitoring(BaseModel):
    status: Literal["reconnect", "error", "overdue", "paused", "pending", "active", "disconnected"]
    connection_count: int
    auto_refresh_count: int
    last_evidence_at: datetime | None
    next_refresh_at: datetime | None
    latest_report_status: str | None


class LeadReceipt(BaseModel):
    received_at: datetime
    email_status: str | None = None
    emailed_at: datetime | None = None


class WorkingCapitalSummary(LeadReceipt):
    id: UUID
    status: str
    screening: str


class PlaybookLead(LeadReceipt):
    stage: Literal["signup", "completed"]
    alert_id: UUID
    acknowledged_at: datetime | None = None


class PlaybookReview(BaseModel):
    alert_id: UUID


AcquisitionSource = Literal[
    "facebook", "instagram", "meta", "google_search", "google_pmax",
    "referral", "organic", "direct", "unknown",
]


class FileAcquisition(BaseModel):
    """Read-only first-party evidence. Never a native conversion or a customer identifier."""

    source: AcquisitionSource
    evidence: Literal["url_tagged", "recorded", "unknown"]
    acquired_at: datetime | None = None
    funnel: Literal["playbook", "ultraflex", "unknown"]
    utm_campaign: str | None = None
    utm_content: str | None = None
    campaign_id: str | None = None
    adset_id: str | None = None
    ad_group_id: str | None = None
    ad_id: str | None = None


class PipelineLeadFields(BaseModel):
    field_assist: dict[str, str] | None = None
    acquisition: FileAcquisition | None = None
    public_page: str | None = None
    public_page_inferred: bool = False
    ultraflex_progress_stage: str | None = None
    ultraflex_guide_source: str | None = None
    ultraflex_last_saved_at: str | None = None
    ultraflex_email_verified: bool | None = None
    ultraflex_sms_verified: bool | None = None
    ultraflex_completion_pct: int | None = Field(default=None, ge=0, le=100)
    ultraflex_completed_steps: list[str] | None = None
    working_capital_review: WorkingCapitalSummary | None = None
    playbook_lead: PlaybookLead | None = None


class UnifiedFileRow(PipelineLeadFields):
    experience_mode: Literal["application", "blueprint"] = "application"
    blueprint_revision: int | None = None
    id: str
    source_kind: UnifiedSourceKind
    source_id: UUID
    ref: str
    title: str
    subtitle: str | None = None
    principal: str | None = None
    phone: str | None = None
    client_id: UUID | None = None
    client_name: str | None = None
    deal_id: UUID | None = None
    loan_id: UUID | None = None
    intake_id: UUID | None = None
    bucket_id: UUID | None = None
    dealer_id: UUID | None = None
    profile_id: UUID | None = None
    vertical: UnifiedVertical
    vertical_label: str
    origin: UnifiedOrigin
    origin_label: str
    source_label: str
    amount: float | None = None
    amount_label: str | None = None
    working_stage: UnifiedStage | None = None
    funding_stage: UnifiedStage | None = None
    normalized_stage: str
    stage_tone: UnifiedTone = "mut"
    pipeline_status: UnderwritingLifecycleStatus | None = None
    underwriting_status: UnderwritingLifecycleStatus | None = None
    approved_amount: float | None = None
    accepted_amount: float | None = None
    requested_amount: float | None = None
    funded_amount: float | None = None
    forecast_fee_points: float | None = None
    origination_fee_points: float | None = None
    forecast_consulting_fee: float | None = None
    forecast_origination_earnings: float | None = None
    forecast_consulting_earnings: float | None = None
    forecast_amount: float | None = None
    forecast_amount_basis: Literal["requested", "approved", "funded"] | None = None
    forecast_earnings: float | None = None
    fee_economics: FeeEconomics | None = None
    projected_fee_economics: ProjectedFeeEconomics | None = None
    closing_milestone: ClosingMilestone | None = None
    estimated_close_date: date | None = None
    approved_dscr: float | None = None
    funding_opportunity: dict | None = None
    capital_readiness: dict | None = None
    plaid_monitoring: PlaidMonitoring | None = None
    capital_readiness_score: float | None = None
    capital_readiness_band: str | None = None
    capital_readiness_review_status: str | None = None
    capital_readiness_evidence_coverage_pct: float | None = None
    capital_readiness_confidence_pct: float | None = None
    capital_readiness_top_blocker: str | None = None
    capital_readiness_as_of: datetime | None = None
    can_move_pipeline: bool = False
    allowed_transitions: list[UnderwritingLifecycleStatus] = Field(default_factory=list)
    health: str
    health_tone: UnifiedTone = "mut"
    document_progress: UnifiedDocumentProgress = Field(default_factory=UnifiedDocumentProgress)
    program_tags: list[str] = Field(default_factory=list)
    owner_name: str | None = None
    rep_name: str | None = None
    dealer_name: str | None = None
    # The file's team (services/file_team): all agent and underwriter seats,
    # plus the company. `agent_name` remains the primary-agent compatibility
    # field while `agent_names` carries the complete roster.
    agent_name: str | None = None
    agent_names: list[str] = Field(default_factory=list)
    underwriter_names: list[str] = Field(default_factory=list)
    company_name: str | None = None
    case_ref: str | None = None
    linked_bucket_ids: list[UUID] = Field(default_factory=list)
    linked_intake_ids: list[UUID] = Field(default_factory=list)
    source_deal_id: UUID | None = None
    promoted_loan_id: UUID | None = None
    updated_at: datetime

    @computed_field
    @property
    def label(self) -> str:
        return self.title

    @computed_field
    @property
    def business_name(self) -> str | None:
        if (
            self.title
            and self.title != self.principal
            and self.source_kind in {"intake", "loan", "dealer"}
        ):
            return self.title
        return None

    @computed_field
    @property
    def bucket_name(self) -> str | None:
        return self.title if self.source_kind == "bucket" else None

    @computed_field
    @property
    def source_url(self) -> str | None:
        return None

    @computed_field
    @property
    def created_at(self) -> datetime:
        return self.updated_at

    @computed_field
    @property
    def stage(self) -> UnifiedStage:
        if self.funding_stage is not None:
            return self.funding_stage
        if self.working_stage is not None:
            return self.working_stage
        key = self.normalized_stage.lower().replace(" ", "_")
        return UnifiedStage(
            key=key, label=self.normalized_stage, index=1, total=1, family="working"
        )

    @computed_field
    @property
    def coverage(self) -> str:
        progress = self.document_progress
        total = progress.docs_total + progress.signatures_total
        uploaded = progress.docs_uploaded + progress.signatures_uploaded
        if total <= 0:
            return "none"
        if uploaded >= total:
            return "complete"
        if uploaded > 0:
            return "partial"
        return "missing"


class UnifiedPipelineEconomics(BaseModel):
    count: int = 0
    value: float = 0
    forecasted_count: int = 0
    forecast_coverage_pct: float = 0
    forecast_earnings: float = 0
    projected_earnings: float | None = None
    projected_earnings_count: int = 0
    projected_earnings_unknown_count: int = 0
    projected_earnings_excluded_currency_count: int = 0
    projected_earnings_currency: Literal["USD"] = "USD"


class UnifiedRollup(BaseModel):
    total: int = 0
    by_vertical: dict[str, int] = Field(default_factory=dict)
    by_origin: dict[str, int] = Field(default_factory=dict)
    by_stage: dict[str, int] = Field(default_factory=dict)
    needs_attention: int = 0
    promoted: int = 0
    pipeline_economics: dict[str, UnifiedPipelineEconomics] = Field(default_factory=dict)

    @computed_field
    @property
    def working(self) -> int:
        return max(0, self.total - self.promoted)

    @computed_field
    @property
    def real_estate(self) -> int:
        return self.by_vertical.get("real_estate", 0)

    @computed_field
    @property
    def main_street(self) -> int:
        return self.by_vertical.get("main_street", 0)

    @computed_field
    @property
    def dealer(self) -> int:
        return self.by_vertical.get("dealer", 0)

    @computed_field
    @property
    def mca(self) -> int:
        return self.by_vertical.get("mca", 0)


class UnifiedFilePage(BaseModel):
    items: list[UnifiedFileRow]
    rollup: UnifiedRollup
    limit: int = 250
    filters: dict[str, str | None] = Field(default_factory=dict)


class PipelineMoveRequest(BaseModel):
    target_status: UnderwritingLifecycleStatus
    note: str | None = Field(default=None, max_length=1000)
    expected_status: UnderwritingLifecycleStatus | None = None
    approved_amount: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    approved_dscr: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class PipelineMoveResult(BaseModel):
    source_kind: UnifiedSourceKind
    source_id: UUID
    profile_id: UUID
    underwriting_status: UnderwritingLifecycleStatus
    loan_id: UUID | None = None
    loan_stage: str | None = None
    created_loan: bool = False
    audit_id: UUID | None = None


class UnifiedFileEconomicsPatch(BaseModel):
    fee_pricing: FeePricingPatch | None = None
    accepted_amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    forecast_fee_points: float | None = Field(
        default=None, ge=0, le=100, allow_inf_nan=False
    )
    origination_fee_points: float | None = Field(
        default=None, ge=0, le=100, allow_inf_nan=False
    )
    forecast_consulting_fee: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    estimated_close_date: date | None = None
    funded_amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def matching_origination_point_aliases(self) -> UnifiedFileEconomicsPatch:
        if self.fee_pricing is not None and self.model_fields_set & {"forecast_fee_points", "origination_fee_points", "forecast_consulting_fee"}:
            raise ValueError("Use fee_pricing or legacy fee settings, not both")
        if (
            "forecast_fee_points" in self.model_fields_set
            and "origination_fee_points" in self.model_fields_set
            and self.forecast_fee_points != self.origination_fee_points
        ):
            raise ValueError(
                "forecast_fee_points and origination_fee_points must match when both are supplied"
            )
        return self


class UnifiedFileEconomicsRead(BaseModel):
    source_kind: UnifiedSourceKind
    source_id: UUID
    profile_id: UUID
    pipeline_status: UnderwritingLifecycleStatus
    requested_amount: float | None = None
    approved_amount: float | None = None
    accepted_amount: float | None = None
    funded_amount: float | None = None
    forecast_fee_points: float | None = None
    origination_fee_points: float | None = None
    forecast_consulting_fee: float | None = None
    forecast_origination_earnings: float | None = None
    forecast_consulting_earnings: float | None = None
    forecast_amount: float | None = None
    forecast_amount_basis: Literal["requested", "approved", "funded"] | None = None
    forecast_earnings: float | None = None
    fee_economics: FeeEconomics | None = None
    projected_fee_economics: ProjectedFeeEconomics | None = None
    closing_milestone: ClosingMilestone | None = None
    estimated_close_date: date | None = None
    qc_fee_cap_percent: float | None = None
    qc_fee_review_required: bool = False
    qc_fee_review_reason: str | None = None
    fee_label: str = "QC origination/success fee"
    updated_at: datetime | None = None


class UnifiedAuditItem(BaseModel):
    id: UUID
    action: str
    actor_name: str | None = None
    actor_role: str | None = None
    detail: str | None = None
    created_at: datetime


class UnifiedFileDetail(BaseModel):
    file: UnifiedFileRow
    audit: list[UnifiedAuditItem] = Field(default_factory=list)
    ladder: list[UnifiedStage] = Field(default_factory=list)
    gate: UnifiedGate
    blockers: list[str] = Field(default_factory=list)
    document_pack: UnifiedDocumentPack
    linked_sources: list[UnifiedSource] = Field(default_factory=list)
    participants: list[UnifiedParticipant] = Field(default_factory=list)
    profile: UnifiedProfile
    activities: list[UnifiedActivity] = Field(default_factory=list)
    actions: list[UnifiedActionDefinition] = Field(default_factory=list)


class BucketIntakeLinkRequest(BaseModel):
    bucket_id: UUID
    intake_id: UUID
    relationship: Literal["primary", "supporting", "source"] = "primary"
    file_ids: list[UUID] = Field(default_factory=list)
    note: str | None = Field(default=None, max_length=500)


class BucketIntakeLinkResult(BaseModel):
    ok: bool = True
    link_id: UUID
    bucket_id: UUID
    intake_id: UUID
    relationship: Literal["primary", "supporting", "source"] = "primary"
    linked_file_ids: list[UUID]
    audit_ids: list[UUID] = Field(default_factory=list)
    audit_action: str
    review_id: UUID | None = None
    status: Literal["active", "unlinked"] = "active"


class BucketIntakeLinkRead(BaseModel):
    link_id: UUID
    bucket_id: UUID
    intake_id: UUID
    relationship: Literal["primary", "supporting", "source"]
    linked_file_ids: list[UUID] = Field(default_factory=list)
    note: str | None = None
    status: Literal["active", "unlinked"]
    created_at: datetime
    updated_at: datetime


class BucketIntakeLinkUpdate(BaseModel):
    relationship: Literal["primary", "supporting", "source"] | None = None
    file_ids: list[UUID] | None = None
    note: str | None = Field(default=None, max_length=500)


class BucketIntakeLinkOption(BaseModel):
    id: UUID
    label: str
    subtitle: str | None = None
    file_count: int = 0
    linked: bool = False


class BucketIntakeLinkOptions(BaseModel):
    buckets: list[BucketIntakeLinkOption] = Field(default_factory=list)
    intakes: list[BucketIntakeLinkOption] = Field(default_factory=list)


class IntakePromotionRequest(BaseModel):
    funding_file_kind: str | None = Field(default=None, max_length=32)
    notes: str | None = Field(default=None, max_length=1000)


class IntakePromotionResult(BaseModel):
    intake_id: UUID
    loan_id: UUID
    client_id: UUID
    created: bool
    audit_id: UUID


AttentionKind = Literal["intake_no_files", "no_client_entry", "request_overdue", "action_items_stale"]
AttentionStatus = Literal["active", "archived", "dismissed", "duplicate"]
AttentionView = Literal["active", "hidden", "all"]


class AttentionDuplicateTarget(BaseModel):
    item_key: str
    kind: AttentionKind
    title: str
    href: str
    current_source_active: bool = True


class AttentionItem(BaseModel):
    """One thing on the desk that is stalling, with the one link that fixes it."""

    kind: AttentionKind
    severity: Literal["warn", "bad"]
    title: str
    detail: str
    age_days: int
    count: int = 1
    href: str
    bucket_id: UUID | None = None
    intake_id: UUID | None = None
    profile_id: UUID | None = None
    link_last_sent_at: datetime | None = None
    actions: list[Literal["resend_link"]] = Field(default_factory=list)
    item_key: str = ""
    queue_status: AttentionStatus = "active"
    queue_revision: int = 0
    queue_updated_at: datetime | None = None
    queue_actor_name: str | None = None
    queue_reason: str | None = None
    duplicate_of: AttentionDuplicateTarget | None = None
    current_source_active: bool = True


class AttentionQueue(BaseModel):
    generated_at: datetime
    items: list[AttentionItem]
    counts: dict[str, int]
    total: int = Field(ge=0)
    filtered_total: int = Field(ge=0)
    limit: int = Field(default=60, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    hidden_total: int = Field(default=0, ge=0)
    status_counts: dict[AttentionStatus, int] = Field(default_factory=dict)


class AttentionAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_key: str = Field(min_length=1, max_length=120)
    action: Literal["archive", "dismiss", "duplicate", "restore"]
    expected_revision: int = Field(ge=0)
    idempotency_key: UUID
    reason: str = Field(default="", max_length=1000)
    duplicate_of_key: str | None = Field(default=None, min_length=1, max_length=120)


class AttentionEventRead(BaseModel):
    id: UUID
    item_key: str
    action: Literal["archive", "dismiss", "duplicate", "restore"]
    previous_status: AttentionStatus
    status: AttentionStatus
    revision: int
    reason: str | None
    actor_user_id: UUID | None
    actor_name: str
    occurred_at: datetime
    duplicate_of: AttentionDuplicateTarget | None = None


class AttentionActionResult(BaseModel):
    item: AttentionItem
    event: AttentionEventRead
    replayed: bool
    current_source_active: bool
    message: str


class AttentionHistory(BaseModel):
    item_key: str
    items: list[AttentionEventRead]
    total: int
    limit: int
    offset: int
