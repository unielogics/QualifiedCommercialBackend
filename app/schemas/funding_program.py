from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from app.schemas.requirement_review import DocumentReviewChecks

PRIVATE_WORKING_CAPITAL_KEY = "quidity_working_capital"
INTERNAL_FUNDING_PROGRAM_KEYS = frozenset({"private_funding"})
PRIVATE_COMMERCIAL_PROGRAM_KEYS = INTERNAL_FUNDING_PROGRAM_KEYS | {PRIVATE_WORKING_CAPITAL_KEY}


class FundingProgramScopeRead(BaseModel):
    id: UUID
    vertical: Literal["real_estate", "dealer", "main_street", "mca"]
    scope_key: str
    intake_variants: list[str] = Field(default_factory=list)
    intent_keys: list[str] = Field(default_factory=list)
    naics_prefixes: list[str] = Field(default_factory=list)
    excluded_naics_prefixes: list[str] = Field(default_factory=list)
    industry_keys: list[str] = Field(default_factory=list)
    required_fact_keys: list[str] = Field(default_factory=list)
    is_active: bool = True

    model_config = {"from_attributes": True}


class FundingProgramRequirementRead(BaseModel):
    requirement_key: str
    requirement_kind: Literal["field", "document", "form", "consent", "human_review"] = "document"
    canonical_key: str | None = None
    collection_config: dict = Field(default_factory=dict)
    label: str
    category: str
    required_level: str
    applies_when: dict | None = None
    blocks_stage: str | None = None
    visibility: list[str] = Field(default_factory=list)
    can_underwriter_waive: bool = True
    verification_required: bool = False
    expiration_days: int | None = None
    ai_request_message_template: str | None = None
    display_order: int = 0
    objective_text: str = ""
    completion_criteria: str = ""
    completion_mode: str = "ai_can_complete"
    review_checks: DocumentReviewChecks = Field(default_factory=list)


class FundingProgramFinancialLimits(BaseModel):
    minimum_annual_ebitda: float = Field(strict=True, allow_inf_nan=False)
    currency: Literal["USD"] = "USD"
    source_reference: str = Field(min_length=1, max_length=1000)

    model_config = {"extra": "forbid"}

    @field_validator("source_reference")
    @classmethod
    def _source_reference(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("An explicit annual EBITDA limit requires its policy source")
        return value.strip()


class FundingProgramVersionRead(BaseModel):
    playbook_id: UUID
    version: int
    status: Literal["draft", "published", "archived"]
    rules: dict = Field(default_factory=dict)
    financial_limits: FundingProgramFinancialLimits | None = None
    requirements: list[FundingProgramRequirementRead] = Field(default_factory=list)
    published_at: datetime | None = None


class FundingProgramBankCheck(BaseModel):
    """An explicitly enabled bank metric and its approved limits."""

    model_config = {"extra": "forbid", "allow_inf_nan": False}
    metric: Literal["average_monthly_deposits", "annualized_eligible_deposits", "average_monthly_withdrawals",
                    "average_daily_balance", "negative_balance_days", "nsf_or_overdraft_count", "average_ending_balance"]
    minimum: float | None = None
    maximum: float | None = None

    @model_validator(mode="after")
    def ordered_limits(self):
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Bank-check minimum cannot exceed maximum")
        if self.metric not in {"average_daily_balance", "average_ending_balance"}:
            if any(value is not None and value < 0 for value in (self.minimum, self.maximum)):
                raise ValueError("Deposit, withdrawal and event-count limits cannot be negative")
        if self.metric in {"negative_balance_days", "nsf_or_overdraft_count"}:
            if any(value is not None and value != int(value) for value in (self.minimum, self.maximum)):
                raise ValueError("Bank event limits must be whole numbers")
        return self


class FundingProgramAnalysisConfig(BaseModel):
    """An approved calculation model, saved with its commercial-terms version.

    Fields are optional to permit partial drafts. The readiness evaluator, rather
    than guessed defaults, decides which capabilities a published model enables.
    """

    model_config = {"extra": "forbid", "allow_inf_nan": False}
    amortization: Literal["level_payment"] | None = None
    pricing_mode: Literal["fixed", "indexed"] | None = None
    index_name: str | None = Field(default=None, max_length=80)
    index_rate_pct: float | None = Field(default=None, ge=0, le=100)
    index_as_of: date | None = None
    index_valid_through: date | None = None
    minimum_margin_pct: float | None = Field(default=None, ge=0, le=100)
    maximum_margin_pct: float | None = Field(default=None, ge=0, le=100)
    fee_treatment: Literal["none", "deducted", "financed"] | None = None
    fee_basis: Literal["gross_principal", "net_proceeds"] | None = None
    minimum_fee_pct: float | None = Field(default=None, ge=0, lt=100)
    maximum_fee_pct: float | None = Field(default=None, ge=0, lt=100)
    minimum_fixed_fee: float | None = Field(default=None, ge=0)
    maximum_fixed_fee: float | None = Field(default=None, ge=0)
    sizing_method: Literal["dscr", "revenue_percentage", "dscr_and_revenue"] | None = None
    minimum_dscr: float | None = Field(default=None, ge=1, le=10)
    revenue_multiplier: float | None = Field(default=None, gt=0, le=10)
    revenue_basis: Literal["reported_revenue", "bank_deposits"] | None = None
    bank_lookback_months: int | None = Field(default=None, ge=1, le=12, strict=True)
    bank_checks: list[FundingProgramBankCheck] = Field(default_factory=list, max_length=7)
    debt_balance_treatment: Literal["none", "subtract"] | None = None
    earnings_basis: Literal["reported_profit", "profit_plus_addbacks"] | None = None
    allowed_addbacks: list[Literal["interest", "depreciation", "amortization"]] = Field(default_factory=list)
    policy_source: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def ordered_calculation_ranges(self):
        if len({check.metric for check in self.bank_checks}) != len(self.bank_checks):
            raise ValueError("Choose each bank metric only once")
        for low, high in ((self.minimum_margin_pct, self.maximum_margin_pct),
                          (self.minimum_fee_pct, self.maximum_fee_pct),
                          (self.minimum_fixed_fee, self.maximum_fixed_fee)):
            if low is not None and high is not None and low > high:
                raise ValueError("Calculation minimum cannot exceed maximum")
        if self.index_as_of and self.index_valid_through and self.index_as_of > self.index_valid_through:
            raise ValueError("Index validity cannot end before its observation date")
        if self.fee_treatment == "none" and any(value not in (None, 0) for value in (self.minimum_fee_pct, self.maximum_fee_pct, self.minimum_fixed_fee, self.maximum_fixed_fee)):
            raise ValueError("A no-fee model cannot include a positive fee")
        return self


class FundingProgramReadiness(BaseModel):
    status: Literal["ready", "partial", "blocked", "not_applicable"]
    capabilities: dict[str, bool] = Field(default_factory=dict)
    issues: list[dict] = Field(default_factory=list)
    criteria_version: int | None = None
    terms_version: int | None = None
    checked_at: datetime | None = None


class FundingProgramCommercialTermsRead(BaseModel):
    id: UUID
    version: int
    status: Literal["draft", "published", "retired"]
    minimum_amount: float | None = None
    maximum_amount: float | None = None
    minimum_term_months: int | None = None
    maximum_term_months: int | None = None
    pricing_basis: Literal["apr", "interest_rate", "factor_rate", "file_specific"] | None = None
    minimum_pricing: float | None = None
    maximum_pricing: float | None = None
    analysis_config: FundingProgramAnalysisConfig | None = None
    qc_fee_cap_percent: float | None = None
    qc_fee_default_percent: float | None = None
    disclosures: list[str] = Field(default_factory=list)
    source_reference: str | None = None
    effective_date: date | None = None
    published_at: datetime | None = None

    model_config = {"from_attributes": True}


class FundingProgramCommercialTermsCreate(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)
    minimum_amount: float | None = Field(default=None, ge=0)
    maximum_amount: float | None = Field(default=None, ge=0)
    minimum_term_months: int | None = Field(default=None, ge=1, le=600)
    maximum_term_months: int | None = Field(default=None, ge=1, le=600)
    pricing_basis: Literal["apr", "interest_rate", "factor_rate", "file_specific"] | None = None
    minimum_pricing: float | None = Field(default=None, ge=0)
    maximum_pricing: float | None = Field(default=None, ge=0)
    analysis_config: FundingProgramAnalysisConfig | None = None
    qc_fee_cap_percent: float | None = Field(default=None, ge=0, le=100)
    qc_fee_default_percent: float | None = Field(default=None, ge=0, le=100)
    disclosures: list[str] = Field(default_factory=list, max_length=20)
    source_reference: str | None = Field(default=None, max_length=1000)
    effective_date: date | None = None
    confirmed: Literal[True]

    @model_validator(mode="after")
    def _ordered_ranges(self):
        if self.minimum_amount is not None and self.maximum_amount is not None and self.minimum_amount > self.maximum_amount:
            raise ValueError("minimum_amount cannot exceed maximum_amount")
        if self.minimum_term_months is not None and self.maximum_term_months is not None and self.minimum_term_months > self.maximum_term_months:
            raise ValueError("minimum_term_months cannot exceed maximum_term_months")
        if self.minimum_pricing is not None and self.maximum_pricing is not None and self.minimum_pricing > self.maximum_pricing:
            raise ValueError("minimum_pricing cannot exceed maximum_pricing")
        if self.qc_fee_cap_percent is not None and self.qc_fee_default_percent is not None and self.qc_fee_default_percent > self.qc_fee_cap_percent:
            raise ValueError("QC fee default cannot exceed the published cap")
        return self


class FundingProgramCatalogItem(BaseModel):
    id: UUID
    program_key: str
    public_slug: str
    name: str
    short_description: str | None = None
    aliases: list[str] = Field(default_factory=list)
    display_order: int
    new_loan_ucc: bool | None = None
    status: Literal["active", "retired"]
    scopes: list[FundingProgramScopeRead] = Field(default_factory=list)
    published_version: FundingProgramVersionRead | None = None
    draft_versions: list[FundingProgramVersionRead] = Field(default_factory=list)
    published_commercial_terms: FundingProgramCommercialTermsRead | None = None
    draft_commercial_terms: list[FundingProgramCommercialTermsRead] = Field(default_factory=list)
    blueprint_readiness: FundingProgramReadiness | None = None
    created_at: datetime
    updated_at: datetime


class PublicFundingProgramCatalogItem(BaseModel):
    program_key: str
    public_slug: str
    name: str
    short_description: str | None = None
    display_order: int
    verticals: list[Literal["real_estate", "dealer", "main_street", "mca"]]
    commercial_terms: FundingProgramCommercialTermsRead | None = None
    blueprint_readiness: FundingProgramReadiness | None = None

    @model_validator(mode="before")
    @classmethod
    def withhold_private_terms(cls, values):
        if isinstance(values, dict) and values.get("program_key") in PRIVATE_COMMERCIAL_PROGRAM_KEYS:
            return {**values, "commercial_terms": None}
        return values


class FundingProgramScopeWrite(BaseModel):
    vertical: Literal["real_estate", "dealer", "main_street", "mca"]
    scope_key: str = Field(default="default", min_length=1, max_length=80)
    intake_variants: list[str] = Field(default_factory=list, max_length=20)
    intent_keys: list[str] = Field(default_factory=list, max_length=30)
    naics_prefixes: list[str] = Field(default_factory=list, max_length=30)
    excluded_naics_prefixes: list[str] = Field(default_factory=list, max_length=30)
    industry_keys: list[str] = Field(default_factory=list, max_length=30)
    required_fact_keys: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("scope_key")
    @classmethod
    def _normalize_scope_key(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Routing reference cannot be blank")
        return normalized

    @field_validator("naics_prefixes", "excluded_naics_prefixes")
    @classmethod
    def _valid_naics_prefixes(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            value = str(raw).strip()
            direct = re.fullmatch(r"\d{2,6}", value)
            bounded_range = re.fullmatch(r"(\d{2,6})\s*-\s*(\d{2,6})", value)
            if direct:
                expanded = [value]
            elif bounded_range:
                start_text, end_text = bounded_range.groups()
                start, end = int(start_text), int(end_text)
                if len(start_text) != len(end_text) or end < start or end - start > 20:
                    raise ValueError("NAICS prefix ranges must be ascending and bounded")
                expanded = [
                    str(item).zfill(len(start_text))
                    for item in range(start, end + 1)
                ]
            else:
                raise ValueError(
                    "NAICS prefixes must contain 2 to 6 digits or a bounded numeric range"
                )
            for prefix in expanded:
                if prefix not in normalized:
                    normalized.append(prefix)
        if len(normalized) > 100:
            raise ValueError("At most 100 expanded NAICS prefixes are allowed per list")
        return normalized

    @field_validator("intake_variants", "intent_keys", "industry_keys", "required_fact_keys")
    @classmethod
    def _normalize_scope_keys(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            value = str(raw).strip().casefold()
            if not value:
                raise ValueError("Scope keys cannot be blank")
            if value not in normalized:
                normalized.append(value)
        return normalized


def _unique_scope_pairs(
    rows: list[FundingProgramScopeWrite] | None,
) -> list[FundingProgramScopeWrite] | None:
    """Reject duplicate routing rows before the database unique constraint does.

    The database protects ``(program_id, vertical, scope_key)``, but surfacing the
    same rule during request validation gives the editor a useful 422 response
    instead of an IntegrityError/500 after it has replaced the existing rows.
    """

    if rows is None:
        return None
    seen: set[tuple[str, str]] = set()
    for row in rows:
        pair = (row.vertical, row.scope_key)
        if pair in seen:
            raise ValueError(
                f"Duplicate workspace routing row: {row.vertical} / {row.scope_key}"
            )
        seen.add(pair)
    return rows


class _OptionalReviewReason(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)

    @field_validator("reason", mode="before")
    @classmethod
    def _normalize_optional_reason(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


class FundingProgramCreate(BaseModel):
    program_key: str = Field(pattern=r"^[a-z0-9_]{2,64}$")
    public_slug: str = Field(pattern=r"^[a-z0-9-]{2,100}$")
    name: str = Field(min_length=2, max_length=160)
    short_description: str | None = Field(default=None, max_length=1000)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    display_order: int = Field(default=100, ge=0, le=10000)
    new_loan_ucc: StrictBool | None = None
    scopes: list[FundingProgramScopeWrite] = Field(min_length=1, max_length=20)
    confirmed: Literal[True]

    @field_validator("scopes")
    @classmethod
    def _validate_unique_scopes(
        cls, rows: list[FundingProgramScopeWrite]
    ) -> list[FundingProgramScopeWrite]:
        return _unique_scope_pairs(rows) or []


class FundingProgramRequirementWrite(BaseModel):
    requirement_key: str = Field(pattern=r"^[a-z0-9_]{2,120}$")
    requirement_kind: Literal["field", "document", "form", "consent", "human_review"] = "document"
    canonical_key: str | None = Field(default=None, pattern=r"^[a-z0-9_]{2,120}$")
    collection_config: dict = Field(default_factory=dict)
    label: str = Field(min_length=2, max_length=200)
    category: Literal[
        "borrower_info",
        "property_data",
        "financials",
        "credit",
        "agreements",
        "insurance",
        "title_and_escrow",
        "appraisal_and_inspection",
        "scheduling",
        "compliance",
        "communication",
        "ai_internal",
    ] = "financials"
    required_level: Literal["required", "recommended", "optional"] = "required"
    applies_when: dict | None = None
    blocks_stage: (
        Literal[
            "prequalification",
            "term_sheet",
            "underwriting",
            "closing",
            "showings",
            "listed",
        ]
        | None
    ) = "underwriting"
    visibility: list[Literal["agent", "borrower", "underwriter"]] = Field(
        default_factory=lambda: ["borrower", "underwriter"],
        min_length=1,
        max_length=3,
    )
    can_underwriter_waive: bool = True
    verification_required: bool = False
    expiration_days: int | None = Field(default=None, ge=1, le=3650)
    ai_request_message_template: str | None = Field(default=None, max_length=4000)
    display_order: int = Field(default=0, ge=0, le=10000)
    objective_text: str = Field(default="", max_length=2000)
    completion_criteria: str = Field(default="", max_length=4000)
    review_checks: DocumentReviewChecks = Field(default_factory=list)
    completion_mode: Literal["ai_can_complete", "requires_human_verify", "borrower_self_attest"] = (
        "ai_can_complete"
    )

    @field_validator("requirement_key")
    @classmethod
    def _bounded_period_key(cls, value: str) -> str:
        bank = re.fullmatch(r"business_bank_statements_(\d+)_months", value)
        tax = re.fullmatch(r"business_tax_returns_(\d+)_years", value)
        if bank and not 1 <= int(bank.group(1)) <= 60:
            raise ValueError("Bank statement requirements must specify 1 to 60 months")
        if tax and not 1 <= int(tax.group(1)) <= 10:
            raise ValueError("Tax return requirements must specify 1 to 10 years")
        return value

    @model_validator(mode="after")
    def _known_online_form(self):
        # An online form and its signature are configuration the registry
        # checks on write (app/services/form_kinds.py).
        from app.services import form_kinds

        try:
            self.collection_config = form_kinds.normalize_collection_config(
                self.collection_config, requirement_kind=self.requirement_kind, strict=True
            )
        except form_kinds.FormConfigError as exc:
            raise ValueError(str(exc)) from None
        return self

    @model_validator(mode="after")
    def _no_self_attested_document_checks(self):
        if self.review_checks and self.completion_mode == "borrower_self_attest":
            raise ValueError("Document checks require AI verification or staff verification, not borrower self-attestation")
        value_type = self.collection_config.get("value_type", "text")
        if value_type not in {"text", "number", "integer", "boolean", "date", "email", "enum"}:
            raise ValueError("Unsupported field value type")
        field_key = self.collection_config.get("field_key")
        if field_key is not None and not re.fullmatch(r"[a-z0-9_]{2,64}", str(field_key)):
            raise ValueError("Field keys must be 2 to 64 lowercase letters, numbers or underscores")
        fields = self.collection_config.get("fields", [])
        if not isinstance(fields, list) or len(fields) > 100:
            raise ValueError("Structured forms support at most 100 fields")
        field_keys = set()
        for field in fields:
            key = field.get("key") if isinstance(field, dict) else None
            if not key or not re.fullmatch(r"[a-z0-9_]{1,64}", str(key)) or key in field_keys:
                raise ValueError("Structured form fields need unique stable keys")
            field_keys.add(key)
            if field.get("value_type", "text") not in {"text", "number", "integer", "boolean", "date", "email", "enum"}:
                raise ValueError("Unsupported structured form value type")
        if self.requirement_kind == "human_review" and "borrower" in self.visibility:
            self.visibility = [item for item in self.visibility if item != "borrower"] or ["underwriter"]
        return self


class FundingProgramVersionCreate(_OptionalReviewReason):
    name: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=4000)
    rules: dict = Field(default_factory=dict)
    financial_limits: FundingProgramFinancialLimits | None = None
    requirements: list[FundingProgramRequirementWrite] = Field(default_factory=list, max_length=100)
    confirmed: Literal[True]

    @model_validator(mode="after")
    def _compile_financial_limits(self):
        from app.services.program_rules import compile_financial_limits

        stored = self.rules.get("financial_limits")
        if self.financial_limits is not None:
            supplied = self.financial_limits.model_dump()
            if stored is not None and FundingProgramFinancialLimits.model_validate(stored).model_dump() != supplied:
                raise ValueError("financial_limits conflicts with rules.financial_limits")
        elif stored is not None:
            self.financial_limits = FundingProgramFinancialLimits.model_validate(stored)
        if self.financial_limits is not None:
            self.rules = compile_financial_limits(self.rules, self.financial_limits.model_dump())
        return self

    @field_validator("requirements")
    @classmethod
    def _validate_requirements(
        cls, rows: list[FundingProgramRequirementWrite]
    ) -> list[FundingProgramRequirementWrite]:
        keys: set[str] = set()
        for row in rows:
            key = row.requirement_key
            if key in keys:
                raise ValueError(f"Duplicate requirement key: {key}")
            keys.add(key)
        return rows


class FundingProgramPublishRequest(_OptionalReviewReason):
    confirmed: Literal[True]


class FundingProgramRetireRequest(_OptionalReviewReason):
    retired: bool = True
    confirmed: Literal[True]


class FundingProgramScopePatch(_OptionalReviewReason):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    short_description: str | None = Field(default=None, max_length=1000)
    display_order: int | None = Field(default=None, ge=0, le=10000)
    new_loan_ucc: StrictBool | None = None
    scopes: list[FundingProgramScopeWrite] | None = Field(default=None, min_length=1, max_length=20)
    confirmed: Literal[True]

    @field_validator("scopes")
    @classmethod
    def _validate_unique_scopes(
        cls, rows: list[FundingProgramScopeWrite] | None
    ) -> list[FundingProgramScopeWrite] | None:
        return _unique_scope_pairs(rows)

    @model_validator(mode="after")
    def _has_change(self) -> FundingProgramScopePatch:
        if not self.model_fields_set.intersection(
            {"name", "short_description", "display_order", "new_loan_ucc", "scopes"}
        ):
            raise ValueError("At least one catalog field must change")
        return self
