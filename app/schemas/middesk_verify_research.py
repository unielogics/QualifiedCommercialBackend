"""Staff-facing fields selected from Middesk Verify and business UCC research."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class VerifyEvidenceAddress(BaseModel):
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    full_address: str | None = None
    property_type: str | None = None
    deliverable: bool | None = None
    risk_rating: str | None = None
    location_count: int | None = None
    source_types: list[str] = Field(default_factory=list)
    lien_source_count: int | None = None
    lien_source_states: list[str] = Field(default_factory=list)


class VerifyEvidenceName(BaseModel):
    name: str
    type: str | None = None
    submitted: bool | None = None
    source_types: list[str] = Field(default_factory=list)
    lien_source_count: int | None = None
    lien_source_states: list[str] = Field(default_factory=list)


class VerifyEvidencePerson(BaseModel):
    name: str
    titles: list[str] = Field(default_factory=list)
    source_types: list[str] = Field(default_factory=list)


class VerifyEvidenceFormation(BaseModel):
    date: str | None = None
    entity_type: str | None = None
    state: str | None = None
    status: str | None = None


class VerifyEvidenceRegistration(BaseModel):
    name: str | None = None
    state: str | None = None
    status: str | None = None
    sub_status: str | None = None
    jurisdiction: str | None = None
    entity_type: str | None = None
    file_number: str | None = None
    filing_date: str | None = None


class VerifyResearchCheck(BaseModel):
    category: str
    label: str
    sub_label: str | None = None
    status: Literal["match", "review", "no_match", "pending", "unavailable"]


class VerifyConnection(BaseModel):
    name: str
    confidence: float | None = None
    people: list[str] = Field(default_factory=list)
    addresses: list[str] = Field(default_factory=list)
    businesses: list[str] = Field(default_factory=list)


class VerifyResearchDetails(BaseModel):
    name: str | None = None
    website: str | None = None
    addresses: list[VerifyEvidenceAddress] = Field(default_factory=list)
    names: list[VerifyEvidenceName] = Field(default_factory=list)
    people: list[VerifyEvidencePerson] = Field(default_factory=list)
    formation: VerifyEvidenceFormation | None = None
    registrations: list[VerifyEvidenceRegistration] = Field(default_factory=list)
    checks: list[VerifyResearchCheck] = Field(default_factory=list)
    watchlist_hit_count: int | None = None
    connections: list[VerifyConnection] | None = None
    connections_count: int | None = None


class VerifyUccRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: bool = Field(strict=True)


class VerifyUccFiling(BaseModel):
    filing_number: str | None = None
    status: str | None = None
    state: str | None = None
    filing_date: str | None = None
    lapse_date: str | None = None
    secured_parties: list[str] = Field(default_factory=list)
    collateral: str | None = None
    collateral_type: str | None = None
    document_count: int = 0


class VerifyUccRead(BaseModel):
    status: Literal[
        "not_ordered", "submitting", "pending", "complete", "failed", "submission_unconfirmed", "unavailable"
    ]
    can_request: bool = False
    filing_count: int | None = None
    filings: list[VerifyUccFiling] = Field(default_factory=list)
