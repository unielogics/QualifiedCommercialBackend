"""Staff-facing fields selected from Middesk Verify and business UCC research."""

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.business_profile import normalize_website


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
    loan_principal_amount_cents: int | None = Field(default=None, strict=True, ge=0, le=9007199254740991)
    liability_cents: int | None = Field(default=None, strict=True, ge=0, le=9007199254740991)
    filing_number: str | None = None
    status: str | None = None
    state: str | None = None
    filing_date: str | None = None
    lapse_date: str | None = None
    secured_parties: list[str] = Field(default_factory=list)
    collateral: str | None = None
    collateral_type: str | None = None
    document_count: int = 0


SearchStatus = Literal[
    "not_ordered", "submitting", "pending", "complete", "failed", "submission_unconfirmed", "unavailable"
]
SearchProduct = Literal[
    "web_analysis", "industry_classification", "tax_liens", "ucc_liens", "litigations", "bankruptcies",
]
PRODUCTS = get_args(SearchProduct)


class ProductSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    products: list[SearchProduct] = Field(default_factory=list, max_length=len(PRODUCTS))

    @field_validator("products")
    @classmethod
    def distinct_products(cls, products):
        if len(set(products)) != len(products):
            raise ValueError("Select each search only once.")
        return products


class VerifyOrdersRequest(ProductSelection):
    products: list[SearchProduct] = Field(min_length=1, max_length=len(PRODUCTS))
    confirmed: bool = Field(strict=True)
    website: str | None = Field(default=None, max_length=255)

    @field_validator("website")
    @classmethod
    def website_for_analysis(cls, value, info):
        if value is None:
            return None
        if "web_analysis" not in info.data.get("products", []):
            raise ValueError("Only Web Analysis accepts a website.")
        url, _ = normalize_website(value)
        if (
            not url or len(url) > 255 or not url.startswith("https://") or any(char in url[8:] for char in ":/")
            or url.endswith((".local", ".localhost", ".internal", ".invalid", ".home", ".test", ".example"))
        ):
            raise ValueError("Enter a business website domain without a path or port.")
        return url


class SearchField(BaseModel):
    label: str
    value: str


class SearchRecord(BaseModel):
    title: str
    fields: list[SearchField]


class SearchRead(BaseModel):
    product: SearchProduct
    status: SearchStatus
    can_request: bool = False
    count: int | None = None
    records: list[SearchRecord] = Field(default_factory=list)


class VerifyUccRead(BaseModel):
    status: SearchStatus
    can_request: bool = False
    filing_count: int | None = None
    filings: list[VerifyUccFiling] = Field(default_factory=list)
