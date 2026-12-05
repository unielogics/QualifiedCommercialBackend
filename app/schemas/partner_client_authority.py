from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

AuthorityScope = Literal["prepare_financial_forms", "upload_financial_documents", "view_financial_documents", "submit_to_qc"]


class AuthorityEvidenceWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    idempotency_key: UUID
    scopes: list[AuthorityScope] = Field(min_length=1, max_length=4)
    purpose: str = Field(min_length=3, max_length=1000)
    recipient: str = Field(min_length=3, max_length=300)
    source_reference: str | None = Field(default=None, max_length=1000)
    evidence_file_id: UUID | None = None
    expires_at: datetime | None = None
    authority_attested: Literal[True]

    @model_validator(mode="after")
    def evidence_required(self):
        if not self.evidence_file_id and not (self.source_reference or "").strip():
            raise ValueError("Identify the existing client authorization document or its auditable reference")
        if self.expires_at is not None:
            if self.expires_at.tzinfo is None:
                raise ValueError("expires_at must include a timezone")
            if self.expires_at <= datetime.now(UTC):
                raise ValueError("Authorization evidence must not already be expired")
        self.scopes = sorted(set(self.scopes))
        return self


class AuthorityRevoke(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=1000)


class AuthorityClientDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passcode: str = Field(min_length=6, max_length=16)
    authority_id: UUID
    idempotency_key: UUID
    acknowledged: bool
    name: str = Field(min_length=2, max_length=160)


class AuthorityClientAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passcode: str = Field(min_length=6, max_length=16)
