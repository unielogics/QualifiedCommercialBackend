"""Explicit opt-in and reviewed introductions, never implied client consent."""
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from app.schemas.partner_workspace import Input

STATES = frozenset("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU AS MP".split())


class Credential(Input):
    kind: Literal["cpa", "enrolled_agent", "tax_preparer", "other"]
    identifier: str = Field(min_length=1, max_length=100)
    state: str | None = None

    @field_validator("state")
    @classmethod
    def state_code(cls, value):
        if value is not None and value not in STATES:
            raise ValueError("Choose a US jurisdiction code")
        return value


class ReferralProfilePatch(Input):
    expected_version: int = Field(ge=0)
    opted_in: bool
    service_states: list[str] = Field(max_length=56)
    service_cities: list[str] = Field(default_factory=list, max_length=100)
    service_zips: list[str] = Field(default_factory=list, max_length=200)
    specialties: list[Literal["business_tax", "individual_tax", "tax_transcripts", "filing_corrections", "bookkeeping", "tax_planning"]] = Field(default_factory=list, max_length=6)
    credentials: list[Credential] = Field(default_factory=list, max_length=30)
    availability: Literal["available", "limited", "unavailable"]
    professional_status_confirmed: bool
    compensation_rules_confirmed: bool
    independent_engagement_confirmed: bool
    reason: str = Field(min_length=5, max_length=1000)

    @field_validator("service_states")
    @classmethod
    def states(cls, values):
        if any(value not in STATES for value in values):
            raise ValueError("Choose US jurisdiction codes")
        return sorted(set(values))

    @field_validator("service_cities")
    @classmethod
    def cities(cls, values):
        if any(not value.strip() or len(value) > 100 for value in values):
            raise ValueError("Enter bounded city names")
        return list(dict.fromkeys(value.strip() for value in values))

    @field_validator("service_zips")
    @classmethod
    def zips(cls, values):
        if any(len(value) != 5 or not value.isascii() or not value.isdigit() for value in values):
            raise ValueError("Enter five-digit ZIP codes")
        return sorted(set(values))


class ReferralProfileReview(Input):
    company_id: UUID
    expected_version: int = Field(ge=1)
    decision: Literal["approved", "suspended"]
    compensation_eligible: bool
    reason: str = Field(min_length=5, max_length=2000)


class ReferralCaseCreate(Input):
    intake_id: UUID
    target_company_id: UUID
    reason_kind: Literal["filing_help", "transcript_discrepancy", "tax_review"]
    summary: str = Field(min_length=10, max_length=1000)
    service_state: str = Field(min_length=2, max_length=2)
    service_city: str | None = Field(default=None, max_length=100)
    service_zip: str | None = Field(default=None, pattern=r"^\d{5}$")
    idempotency_key: UUID

    @field_validator("service_state")
    @classmethod
    def state(cls, value):
        if value not in STATES:
            raise ValueError("Choose a US jurisdiction")
        return value


class ReferralCaseAction(Input):
    expected_version: int = Field(ge=1)
    idempotency_key: UUID
    reason: str = Field(min_length=5, max_length=1000)


class ReferralDecision(ReferralCaseAction):
    decision: Literal["accepted", "declined"]


class ReferralOutcome(ReferralCaseAction):
    outcome: Literal["completed", "unable_to_assist", "client_declined", "withdrawn"]


class ClosingEvidenceCreate(Input):
    funding_confirmation_id: UUID
    expected_funding_version: int = Field(ge=1)
    fee_obligation_id: UUID
    expected_obligation_version: int = Field(ge=1)
    verified_closing_on: date
    evidence_file_id: UUID
    expected_content_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    signed_origination_charge_reviewed: Literal[True]
    verified_closing_reviewed: Literal[True]
    idempotency_key: UUID
    reason: str = Field(min_length=10, max_length=2000)


class OfferVersionCreate(Input):
    expected_version: int = Field(ge=0)
    idempotency_key: UUID
    share_numerator: int = Field(ge=0, le=1000000)
    share_denominator: int = Field(ge=1, le=1000000)
    effective_from: date
    reason: str = Field(min_length=10, max_length=2000)
