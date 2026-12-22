from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin
from app.retention import (
    APPLICATION_RETENTION_CLASS,
    ProtectedRecordDeletionError,
    default_deadline,
    physical_deletion_prohibited,
    retention_state,
)


class ApplicationProfile(TimestampMixin, Base):
    """One explicit business-file lineage across intake and funding sources."""

    __tablename__ = "application_profiles"
    __table_args__ = (
        UniqueConstraint("deal_id", name="uq_application_profiles_deal"),
        UniqueConstraint("loan_id", name="uq_application_profiles_loan"),
        UniqueConstraint("intake_id", name="uq_application_profiles_intake"),
        UniqueConstraint("dealer_id", name="uq_application_profiles_dealer"),
        Index("ix_application_profiles_client", "client_id"),
        Index("ix_application_profiles_bucket", "primary_bucket_id"),
        Index("ix_application_profiles_underwriting_status", "underwriting_status"),
        Index("ix_application_profiles_estimated_close_date", "estimated_close_date"),
        CheckConstraint(
            "plaid_assets_enabled OR plaid_statements_enabled",
            name="ck_application_profiles_plaid_product_enabled",
        ),
        CheckConstraint(
            "program_selection_mode IN ('auto', 'manual')",
            name="ck_application_profiles_program_selection_mode",
        ),
        CheckConstraint(
            "forecast_fee_points IS NULL OR "
            "(forecast_fee_points >= 0 AND forecast_fee_points <= 100)",
            name="ck_application_profiles_forecast_fee_points",
        ),
        CheckConstraint(
            "underwriting_funded_amount IS NULL OR underwriting_funded_amount >= 0",
            name="ck_application_profiles_underwriting_funded_amount",
        ),
        CheckConstraint(
            "underwriting_accepted_amount IS NULL OR underwriting_accepted_amount >= 0",
            name="ck_application_profiles_underwriting_accepted_amount",
        ),
        CheckConstraint(
            "forecast_consulting_fee IS NULL OR forecast_consulting_fee >= 0",
            name="ck_application_profiles_forecast_consulting_fee",
        ),
        CheckConstraint(
            "communication_locale IN ('en', 'es')",
            name="ck_application_profiles_communication_locale",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("clients.id", ondelete="SET NULL")
    )
    deal_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("deals.id", ondelete="SET NULL")
    )
    loan_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("loans.id", ondelete="SET NULL")
    )
    intake_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("public_underwriting_intakes.id", ondelete="SET NULL"),
    )
    dealer_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("dos_dealers.id", ondelete="SET NULL")
    )
    primary_bucket_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="SET NULL")
    )
    retention_class: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=APPLICATION_RETENTION_CLASS,
        server_default=APPLICATION_RETENTION_CLASS,
    )
    protected_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=default_deadline,
    )
    legal_hold: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    @property
    def retention_state(self) -> str:
        return retention_state(
            protected_until=self.protected_until,
            legal_hold=self.legal_hold,
        )

    def is_physical_deletion_prohibited(
        self,
        *,
        at: datetime | None = None,
        governed_purge: bool = False,
    ) -> bool:
        return physical_deletion_prohibited(
            protected_until=self.protected_until,
            legal_hold=self.legal_hold,
            at=at,
            governed_purge=governed_purge,
        )
    # File-scoped client language. This is deliberately independent from an
    # operator's UI locale and must be snapshotted by generated artifacts.
    communication_locale: Mapped[str] = mapped_column(
        String(8), nullable=False, default="en", server_default="en"
    )
    communication_locale_source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="system_default", server_default="system_default"
    )
    communication_locale_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    communication_locale_updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    self_reported_readiness_diagnostic: Mapped[dict | None] = mapped_column(JSONB)
    # The company on the file: the agent's referral partner company, derived
    # from the agent's link unless the desk set it (company_set_by_user_id).
    # The house row is never a company on a file. See services/file_team.py.
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="SET NULL")
    )
    company_set_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # Standalone Funding files own this policy. Linked profiles defer to the
    # DealerBusiness row while retaining this snapshot for future handoffs.
    plaid_assets_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # On for every file (0254): statement PDFs are the evidence a lender reads.
    # Honoured only once the deployment's Plaid account has the product — see
    # plaid_policy.from_owner.
    plaid_statements_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    plaid_policy_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plaid_policy_updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    vertical: Mapped[str] = mapped_column(
        String(32), nullable=False, default="main_street", server_default="main_street"
    )
    funding_category: Mapped[str | None] = mapped_column(String(64))
    use_of_funds: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    use_of_funds_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Current staff-reviewed request belongs to this file, not the business's
    # company-wide funding goal or the approved/issued loan terms.
    current_funding_request: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    investor_collateral: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    deal_budget: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    #: Account keys (bank + last four, as financial_cockpit names them) the desk
    #: chose to count toward the statement-months requirement and to read by
    #: default in the cockpit. Empty means every account counts.
    counted_bank_accounts: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: The financial plan (app/services/financial_plan.py): obligations the
    #: new loan pays off, payees that are not operating spend, the new payment.
    financial_plan: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # Source-bound factual corrections, separate from hypothetical plan inputs.
    financial_metric_review: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: Requirements the desk added to this file from the library (app/services/
    #: requirement_library.py): [{key, source_requirement_id, required_level, note,
    #: added_by, added_at, custom}]. Materialized like evidence-policy requirements.
    extra_requirements: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: Account keys the desk declared to be the same account: {key: canonical key}.
    bank_account_aliases: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    use_of_funds_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    use_of_funds_updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    entity_type: Mapped[str | None] = mapped_column(String(32))
    industry: Mapped[str | None] = mapped_column(String(80))
    subindustry: Mapped[str | None] = mapped_column(String(120))
    naics_code: Mapped[str | None] = mapped_column(String(8))
    naics_label: Mapped[str | None] = mapped_column(String(180))
    custom_industry: Mapped[str | None] = mapped_column(String(180))
    industry_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_taxonomy_entries.id", ondelete="SET NULL")
    )
    subindustry_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_taxonomy_entries.id", ondelete="SET NULL")
    )
    activity_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_taxonomy_entries.id", ondelete="SET NULL")
    )
    taxonomy_version: Mapped[str] = mapped_column(
        String(24), nullable=False, default="2022", server_default="2022"
    )
    classification_provenance: Mapped[dict | None] = mapped_column(JSONB)
    classification_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    classification_state: Mapped[dict | None] = mapped_column(JSONB)
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    classified_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    backfill_needs_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    is_draft: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    draft_finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    extraction_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bank_verification_override_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bank_verification_override_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    bank_verification_override_reason: Mapped[str | None] = mapped_column(Text)
    underwriting_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="collecting_docs", server_default="collecting_docs"
    )
    underwriting_approved_amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    underwriting_accepted_amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    #: When the acceptance was recorded, and which terms it answered:
    #: {kind, id, version, amount, rate_pct, term_months, label}.
    underwriting_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_terms_ref: Mapped[dict | None] = mapped_column(JSONB)
    underwriting_funded_amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    underwriting_term_sheet_amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    underwriting_current_dscr: Mapped[float | None] = mapped_column(Numeric(8, 4))
    underwriting_target_dscr: Mapped[float | None] = mapped_column(Numeric(8, 4))
    underwriting_approved_dscr: Mapped[float | None] = mapped_column(Numeric(8, 4))
    underwriting_close_outcome: Mapped[str | None] = mapped_column(String(32))
    underwriting_notes: Mapped[str | None] = mapped_column(Text)
    underwriting_updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    underwriting_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Internal QC revenue forecast. One point is one percent of the amount the
    # client accepted. This is intentionally separate from borrower pricing and
    # lender discount/origination fields on Loan.
    forecast_fee_points: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    forecast_consulting_fee: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    estimated_close_date: Mapped[date | None] = mapped_column(Date)
    #: Stipulations to close: [{id, text, source, status, note, updated_at,
    #: updated_by}], listed once the client accepts; see
    #: app/services/closing_stipulations.py.
    closing_stipulations: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    program_selection_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="auto", server_default="auto"
    )
    program_selection_locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    program_selection_locked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    missing_item_email_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    client_sms_delivery_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    missing_item_email_last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missing_item_email_next_send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missing_item_email_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    missing_item_email_requirement_key: Mapped[str | None] = mapped_column(String(120))


class ApplicationProgramSelection(TimestampMixin, Base):
    __tablename__ = "application_program_selections"
    __table_args__ = (
        Index(
            "uq_application_program_selection_active",
            "profile_id",
            "program_key",
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
        Index("ix_application_program_selections_profile", "profile_id", "selected_at"),
        CheckConstraint(
            "source IN ('ai_auto', 'operator')",
            name="ck_application_program_selection_source",
        ),
        CheckConstraint(
            "(playbook_id IS NULL) = (playbook_version IS NULL)",
            name="ck_application_program_criteria_pair",
        ),
        CheckConstraint(
            "source = 'operator' OR playbook_id IS NOT NULL",
            name="ck_application_program_auto_criteria",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    playbook_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_playbook_templates.id", ondelete="RESTRICT"),
        nullable=True,
    )
    playbook_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    program_key: Mapped[str] = mapped_column(String(64), nullable=False)
    program_name: Mapped[str] = mapped_column(String(160), nullable=False)
    source: Mapped[str] = mapped_column(
        String(24), nullable=False, default="operator", server_default="operator"
    )
    fit_score: Mapped[float | None] = mapped_column(Numeric(8, 4))
    fit_confidence: Mapped[float | None] = mapped_column(Numeric(5, 4))
    fit_reasons: Mapped[list | None] = mapped_column(JSONB)
    selected_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    selected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    removed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    needs_scope_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class ApplicationRequirementState(TimestampMixin, Base):
    __tablename__ = "application_requirement_states"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "requirement_key", name="uq_application_requirement_profile_key"
        ),
        Index("ix_application_requirement_states_profile_status", "profile_id", "status"),
        CheckConstraint(
            "status IN ('missing','requested','received_unverified','verified','waived','not_applicable','stale','failed')",
            name="ck_application_requirement_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    requirement_key: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    required_level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="required", server_default="required"
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="missing", server_default="missing"
    )
    requested_document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_requested_documents.id", ondelete="SET NULL")
    )
    evidence_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL")
    )
    verification_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    source_program_keys: Mapped[list] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    source_policy_keys: Mapped[list] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    provenance: Mapped[dict | None] = mapped_column(JSONB)
    state_reason: Mapped[str | None] = mapped_column(Text)
    first_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class ApplicationRequirementResponse(TimestampMixin, Base):
    """Append-only structured answers; accepted values are never silently replaced."""

    __tablename__ = "application_requirement_responses"
    __table_args__ = (
        Index("ix_application_requirement_responses_state", "requirement_state_id", "created_at"),
        Index("ix_application_requirement_responses_profile", "profile_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False)
    requirement_state_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("application_requirement_states.id", ondelete="CASCADE"), nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_version: Mapped[str | None] = mapped_column(String(80))
    review_state: Mapped[str] = mapped_column(String(24), nullable=False, default="submitted", server_default="submitted")
    provenance: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    submitted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplicationCollectionTask(TimestampMixin, Base):
    """One deduplicated action shared by all requirements for the same evidence."""

    __tablename__ = "application_collection_tasks"
    __table_args__ = (
        UniqueConstraint("profile_id", "canonical_identity", name="uq_application_collection_task_identity"),
        Index("ix_application_collection_tasks_profile_status", "profile_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False)
    canonical_identity: Mapped[str] = mapped_column(String(200), nullable=False)
    requirement_state_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    requirement_keys: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    assignee: Mapped[str] = mapped_column(String(24), nullable=False, default="borrower", server_default="borrower")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open", server_default="open")
    channel: Mapped[str] = mapped_column(String(16), nullable=False, default="portal", server_default="portal")
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    automation_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    cadence_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24, server_default="24")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    state_reason: Mapped[str | None] = mapped_column(Text)


class ApplicationRequirementEvidence(TimestampMixin, Base):
    """One evidence document linked to one shared program requirement.

    The legacy ``ApplicationRequirementState.evidence_file_id`` remains as a
    compatibility pointer to the first active document. This table is the
    authoritative collection and allows statements, tax returns, and split
    financial packages to be reviewed as a set.
    """

    __tablename__ = "application_requirement_evidence_files"
    __table_args__ = (
        Index(
            "uq_application_requirement_evidence_active",
            "requirement_state_id",
            "file_id",
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
        Index(
            "ix_application_requirement_evidence_state",
            "requirement_state_id",
            "removed_at",
        ),
        CheckConstraint(
            "source IN ('automatic','filename_suggestion','operator')",
            name="ck_application_requirement_evidence_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requirement_state_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_requirement_states.id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="automatic", server_default="automatic")
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    linked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    reason: Mapped[str | None] = mapped_column(Text)
    provenance: Mapped[dict | None] = mapped_column(JSONB)


class ApplicationProgramRequirementOverride(TimestampMixin, Base):
    __tablename__ = "application_program_requirement_overrides"
    __table_args__ = (
        Index(
            "uq_application_program_requirement_override_active",
            "selection_id",
            "requirement_key",
            unique=True,
            postgresql_where=text("restored_at IS NULL"),
        ),
        CheckConstraint(
            "disposition IN ('waived','not_applicable','required','recommended')",
            name="ck_application_program_requirement_override_disposition",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    selection_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_program_selections.id", ondelete="CASCADE"), nullable=False
    )
    requirement_key: Mapped[str] = mapped_column(String(120), nullable=False)
    disposition: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    restored_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class FundingCategory(TimestampMixin, Base):
    __tablename__ = "application_funding_categories"
    __table_args__ = (
        UniqueConstraint("vertical", "slug", name="uq_application_funding_category_slug"),
        Index("ix_application_funding_categories_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vertical: Mapped[str] = mapped_column(String(32), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    requirements: Mapped[dict | None] = mapped_column(JSONB)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class ApplicationTaxonomyEntry(TimestampMixin, Base):
    __tablename__ = "application_taxonomy_entries"
    __table_args__ = (
        Index("ix_application_taxonomy_level_status", "level", "status"),
        Index("ix_application_taxonomy_parent", "parent_id"),
        Index("ix_application_taxonomy_normalized", "normalized_label"),
        Index(
            "uq_application_taxonomy_active_code",
            "taxonomy_version", "level", "code",
            unique=True,
            postgresql_where=text("code IS NOT NULL AND status IN ('official', 'approved')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str | None] = mapped_column(String(8))
    label: Mapped[str] = mapped_column(String(180), nullable=False)
    normalized_label: Mapped[str] = mapped_column(String(180), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_taxonomy_entries.id", ondelete="SET NULL")
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="custom", server_default="custom")
    taxonomy_version: Mapped[str] = mapped_column(String(24), nullable=False, default="2022", server_default="2022")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", server_default="pending")
    aliases: Mapped[list | None] = mapped_column(JSONB)
    originating_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="SET NULL")
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canonical_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_taxonomy_entries.id", ondelete="SET NULL")
    )
    review_note: Mapped[str | None] = mapped_column(Text)


class ApplicationExtractedFact(TimestampMixin, Base):
    __tablename__ = "application_extracted_facts"
    __table_args__ = (
        Index("ix_application_extracted_facts_profile_status", "profile_id", "status"),
        Index("ix_application_extracted_facts_source", "source_file_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False
    )
    field_key: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    normalized_value: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Numeric(5, 4))
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL")
    )
    source_analysis_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_file_analyses.id", ondelete="SET NULL")
    )
    extraction_method: Mapped[str] = mapped_column(String(32), nullable=False, default="document_ai", server_default="document_ai")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="suggested", server_default="suggested")
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplicationVerificationInvitation(TimestampMixin, Base):
    __tablename__ = "application_verification_invitations"
    __table_args__ = (
        Index("ix_application_verification_invitations_profile", "profile_id"),
        Index("ix_application_verification_invitations_expires", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    recipient_email: Mapped[str | None] = mapped_column(String(320))
    recipient_phone: Mapped[str | None] = mapped_column(String(48))
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="business_banking", server_default="business_banking")
    delivery_status: Mapped[str] = mapped_column(String(24), nullable=False, default="created", server_default="created")
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplicationRoomDelivery(TimestampMixin, Base):
    """Persistent result of a secure-room request or reminder delivery.

    Room tokens and PINs are intentionally absent. The row records only the
    destination, provider outcome, and the business record that caused it.
    """

    __tablename__ = "application_room_deliveries"
    __table_args__ = (
        Index("ix_application_room_deliveries_profile", "profile_id", "created_at"),
        Index("ix_application_room_deliveries_bucket", "bucket_id", "created_at"),
        Index("ix_application_room_deliveries_request", "requested_document_id"),
        Index(
            "uq_application_room_delivery_idempotency",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="SET NULL"),
    )
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False
    )
    requested_document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("bucket_requested_documents.id", ondelete="SET NULL"),
    )
    action_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_email: Mapped[str | None] = mapped_column(String(320))
    recipient_phone: Mapped[str | None] = mapped_column(String(48))
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="created", server_default="created"
    )
    detail: Mapped[str | None] = mapped_column(Text)
    provider_result: Mapped[dict | None] = mapped_column(JSONB)
    initiation_source: Mapped[str | None] = mapped_column(String(32))
    idempotency_key: Mapped[str | None] = mapped_column(String(160))
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class ApplicationOwner(TimestampMixin, Base):
    """An owner on a non-Dealer application profile.

    Dealer-backed profiles continue to use dos_owners through the profile
    adapter so rep and Audit records remain canonical and unchanged.
    """

    __tablename__ = "application_owners"
    __table_args__ = (
        Index("ix_application_owners_profile", "profile_id"),
        Index("ix_application_owners_credit_pull", "credit_pull_id"),
        Index(
            "uq_application_owners_primary",
            "profile_id",
            unique=True,
            postgresql_where=text("is_primary AND archived_at IS NULL"),
        ),
        Index(
            "uq_application_owners_email",
            "profile_id",
            text("lower(email)"),
            unique=True,
            postgresql_where=text("email IS NOT NULL AND archived_at IS NULL"),
        ),
        CheckConstraint(
            "ownership_pct IS NULL OR (ownership_pct >= 0 AND ownership_pct <= 100)",
            name="ck_application_owners_percentage",
        ),
        CheckConstraint(
            "archived_at IS NULL OR invite_token_hash IS NULL",
            name="ck_application_owners_archived_token_revoked",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    first_name: Mapped[str] = mapped_column(String(80), nullable=False)
    last_name: Mapped[str] = mapped_column(String(80), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(48))
    ownership_pct: Mapped[float | None] = mapped_column(Numeric(5, 2))
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    is_guarantor: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    dob: Mapped[date | None] = mapped_column(Date)
    street: Mapped[str | None] = mapped_column(String(240))
    city: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(8))
    zip: Mapped[str | None] = mapped_column(String(12))
    invite_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    invite_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invite_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credit_pull_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("credit_pulls.id", ondelete="SET NULL")
    )
    credit_score: Mapped[int | None] = mapped_column(Integer)
    credit_tier: Mapped[str | None] = mapped_column(String(16))
    credit_pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credit_summary: Mapped[dict | None] = mapped_column(JSONB)
    notes: Mapped[str | None] = mapped_column(Text)
    backfill_needs_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Removing an owner from the active application is reversible case-state,
    # not physical destruction. The row remains available to retention/audit
    # controls while ordinary owner queries exclude it.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    archive_reason: Mapped[str | None] = mapped_column(String(160))

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def credit_required(self) -> bool:
        return float(self.ownership_pct or 0) >= 20.0

    @property
    def credit_complete(self) -> bool:
        return self.credit_pulled_at is not None

    @property
    def credit_contact_complete(self) -> bool:
        return bool((self.email or "").strip() and (self.phone or "").strip())

    @property
    def has_invite(self) -> bool:
        return self.invite_token_hash is not None


class ApplicationPlaidItem(TimestampMixin, Base):
    __tablename__ = "application_plaid_items"
    __table_args__ = (
        Index("ix_application_plaid_items_profile", "profile_id"),
        Index(
            "uq_application_plaid_items_primary",
            "profile_id",
            unique=True,
            postgresql_where=text("is_primary_operating AND status <> 'removed'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    item_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    environment: Mapped[str] = mapped_column(
        String(16), nullable=False, default="sandbox", server_default="sandbox"
    )
    institution_name: Mapped[str | None] = mapped_column(String(160))
    accounts_label: Mapped[str | None] = mapped_column(String(200))
    encrypted_access_token: Mapped[str | None] = mapped_column(Text)
    encryption_provider: Mapped[str] = mapped_column(
        String(16), nullable=False, default="fernet", server_default="fernet"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    error: Mapped[str | None] = mapped_column(Text)
    last_pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    auto_refresh: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    is_primary_operating: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    update_mode_reason: Mapped[str | None] = mapped_column(String(32))
    update_mode_account_selection: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    last_webhook_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plaid_products: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    plaid_consented_products: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    plaid_billed_products: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    plaid_unavailable_products: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    plaid_products_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    statements_refresh_state: Mapped[str | None] = mapped_column(String(16))
    statements_refresh_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    statements_through: Mapped[date | None] = mapped_column(Date)


class PlaidAssetReport(TimestampMixin, Base):
    __tablename__ = "plaid_asset_reports"
    __table_args__ = (
        CheckConstraint(
            "(profile_id IS NOT NULL)::int + (dealer_id IS NOT NULL)::int = 1",
            name="ck_plaid_asset_report_one_owner",
        ),
        Index("ix_plaid_asset_reports_profile", "profile_id"),
        Index("ix_plaid_asset_reports_dealer", "dealer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
    )
    dealer_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("dos_dealers.id", ondelete="CASCADE")
    )
    asset_report_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    encrypted_asset_report_token: Mapped[str | None] = mapped_column(Text)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    error: Mapped[str | None] = mapped_column(Text)
    days_requested: Mapped[int] = mapped_column(Integer, nullable=False, default=210)
    source_item_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("dos_documents.id", ondelete="SET NULL")
    )
    bucket_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL")
    )
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Remote report cleanup is separate from local evidence removal. An
    # ingested report stays downloadable from our archive after Plaid deletion.
    provider_removal_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_removal_error: Mapped[str | None] = mapped_column(Text)


class ApplicationBankConsent(TimestampMixin, Base):
    __tablename__ = "application_bank_consents"
    __table_args__ = (Index("ix_application_bank_consents_profile", "profile_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    method: Mapped[str] = mapped_column(String(24), nullable=False)
    disclosure_version: Mapped[str] = mapped_column(String(24), nullable=False)
    disclosure_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    disclosure_text: Mapped[str] = mapped_column(Text, nullable=False)
    product_scope: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    consenter_name: Mapped[str | None] = mapped_column(String(160))
    captured_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(400))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


@event.listens_for(ApplicationProfile, "before_delete")
def _guard_application_profile_physical_delete(
    _mapper,
    _connection,
    target: ApplicationProfile,
) -> None:
    if target.is_physical_deletion_prohibited():
        raise ProtectedRecordDeletionError(
            "Application file is inside its minimum retention period; close or archive it instead"
        )
