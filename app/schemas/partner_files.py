from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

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
