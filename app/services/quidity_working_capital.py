"""Evaluate a versioned staff-owned working capital policy."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError


class IndustryCode(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")
    label: str


class Industry(BaseModel):
    sic: str = Field(pattern=r"^[0-9]{4}$")
    label: str
    naics: list[IndustryCode]
    manualReview: bool = False


class Restriction(BaseModel):
    id: str
    label: str
    policy: Literal["no_exceptions", "restricted", "conditional", "case_review"]
    note: str
    sicExact: list[Annotated[str, Field(pattern=r"^[0-9]{4}$")]]
    sicPrefixes: list[Annotated[str, Field(pattern=r"^[0-9]{1,4}$")]]
    naicsExact: list[Annotated[str, Field(pattern=r"^[0-9]{6}$")]]


class FinancingDirectory(BaseModel):
    preferred: list[Industry]
    restrictions: list[Restriction]


class ProcessingIndustry(BaseModel):
    id: str
    sic: str = Field(pattern=r"^[0-9]{4}$")
    label: str
    processingInsight: str
    reviewPrompt: str
    naics: list[IndustryCode]


class ProcessingDirectory(BaseModel):
    industries: list[ProcessingIndustry]


class StatedActivityLimit(BaseModel):
    sic: str = Field(pattern=r"^[0-9]{4}$")
    monthly_nsfs_strictly_below: float = Field(gt=0, allow_inf_nan=False)
    require_review_for_positive_nsfs_or_negative_days: bool


class Structure(BaseModel):
    personal_guarantee_required: bool
    minimum_guarantor_ownership_pct: float = Field(ge=0, le=100)
    minimum_guarantor_count: int = Field(ge=0)
    maximum_guarantor_count: int = Field(ge=0)
    maximum_competitor_payoff_positions: int = Field(ge=0)
    minimum_net_proceeds_pct: float = Field(ge=0, le=100)
    activity_limits: list[StatedActivityLimit]


class Pricing(BaseModel):
    weekly_origination_pct: float = Field(ge=0, le=100)
    monthly_origination_pct: float = Field(ge=0, le=100)
    standard_remaining_interest_discount_pct: float = Field(ge=0, le=100)
    enhanced_origination_pct: float = Field(ge=0, le=100)
    enhanced_remaining_interest_discount_pct: float = Field(ge=0, le=100)
    enhanced_min_term_months: int = Field(gt=0)
    enhanced_max_term_months: int = Field(gt=0)
    enhanced_discount_after_day: int = Field(ge=0)
    funding_day: int = Field(ge=0)


class Operations(BaseModel):
    workflow: Literal["staff_review"]
    approval_exclusivity_days: int = Field(ge=0)
    guide_disclosure_states: list[Annotated[str, Field(pattern=r"^[A-Z]{2}$")]]
    stipulations: list[str]


class PrivateConfiguration(BaseModel):
    schema_version: Literal[1]
    financing_industries: FinancingDirectory
    processing_industries: ProcessingDirectory
    structure: Structure
    pricing: Pricing
    pricing_disclosures: list[str]
    operations: Operations


def private_metadata(rules: dict | None) -> dict | None:
    value = (rules or {}).get("private_working_capital")
    if not isinstance(value, dict):
        return None
    try:
        config = PrivateConfiguration.model_validate(value, strict=True)
    except ValidationError:
        return None
    financing = config.financing_industries
    processing = config.processing_industries.industries
    if (config.structure.maximum_guarantor_count < config.structure.minimum_guarantor_count
            or config.pricing.enhanced_max_term_months < config.pricing.enhanced_min_term_months
            or config.pricing.enhanced_discount_after_day < config.pricing.funding_day
            or len({row.sic for row in financing.preferred}) != len(financing.preferred)
            or len({row.id for row in financing.restrictions}) != len(financing.restrictions)
            or len({row.id for row in processing}) != len(processing)
            or len({row.sic for row in config.structure.activity_limits}) != len(config.structure.activity_limits)):
        return None
    return value


def _restriction_matches(rule: dict, sic: str, naics: str, flags: list) -> bool:
    return (
        sic in rule["sicExact"]
        or any(sic.startswith(prefix) for prefix in rule["sicPrefixes"])
        or naics in rule["naicsExact"]
        or rule["id"] in flags
    )


def industry_intelligence(facts: dict, metadata: dict) -> dict:
    """Select only the relevant reference rows for this file and underwriting context."""
    catalog = metadata["financing_industries"]
    sic = str(facts.get("sic_code") or "").strip()
    naics = str(facts.get("naics_code") or "").strip()
    flags = facts.get("business_activity_flags") or []
    match = next((row for row in catalog["preferred"] if sic == row["sic"]), None)
    restrictions = [
        {key: rule[key] for key in ("label", "policy", "note")}
        for rule in catalog["restrictions"]
        if _restriction_matches(rule, sic, naics, flags)
    ]
    if any(row["policy"] in {"restricted", "no_exceptions"} for row in restrictions):
        status = "restricted"
    elif restrictions or (match and match.get("manualReview")):
        status = "requires_review"
    elif match:
        status = "preferred"
    else:
        status = "unlisted" if sic else "needs_classification"
    processing = None
    spotlight = next((row for row in metadata["processing_industries"]["industries"] if row["sic"] == sic), None)
    if spotlight:
        processing = {
            "label": spotlight["label"],
            "sic": sic,
            "insight": spotlight["processingInsight"],
            "question": spotlight["reviewPrompt"],
        }
    return {
        "sic": sic or None,
        "naics": naics or None,
        "financing": {
            "status": status,
            "label": match["label"] if match else None,
            "candidates": match["naics"] if match else [],
            "review_note": match.get("reviewReason") if match else None,
            "restrictions": restrictions,
        },
        "processing": processing,
    }


def _number(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return number if number.is_finite() else None


def _industry_screen(facts: dict, metadata: dict, outside: list[str], review: list[str]) -> None:
    catalog = metadata["financing_industries"]
    sic = str(facts.get("sic_code") or "").strip()
    naics = str(facts.get("naics_code") or "").strip()
    flags = facts.get("business_activity_flags") or []
    # This is an audited underwriting decision. Public intake cannot set it.
    verified = facts.get("industry_review_verified") is True
    if not (len(sic) == 4 and sic.isascii() and sic.isdigit()):
        review.append("Confirm the four-digit SIC against the business's principal activity.")
        sic = ""
    preferred = next((item for item in catalog["preferred"] if item["sic"] == sic), None)
    if preferred and preferred.get("manualReview") and not verified:
        review.append("The program directory needs a staff check for this SIC and activity.")
    if (
        preferred
        and naics
        and naics not in {row["code"] for row in preferred["naics"]}
        and not verified
    ):
        review.append("Verify the primary activity because the SIC and NAICS entries differ.")
    activity_limit = next((row for row in metadata["structure"]["activity_limits"] if row["sic"] == sic), None)
    matched_policy = False
    for rule in catalog["restrictions"]:
        if not _restriction_matches(rule, sic, naics, flags):
            continue
        matched_policy = True
        label = rule["label"]
        if rule["policy"] in {"restricted", "no_exceptions"}:
            outside.append(f"{label} is restricted under the program guidelines.")
        elif activity_limit is not None:
            nsfs = _number(facts.get("average_monthly_nsfs"))
            negative = _number(facts.get("negative_days"))
            if nsfs is None or negative is None:
                review.append(f"{label} needs a review of monthly NSFs and negative days.")
            elif nsfs >= Decimal(str(activity_limit["monthly_nsfs_strictly_below"])):
                outside.append(f"{label} exceeds the permitted monthly NSF frequency.")
            elif activity_limit["require_review_for_positive_nsfs_or_negative_days"] and (nsfs != 0 or negative != 0) and not verified:
                review.append(f"Review the account's NSFs and negative days for {label}.")
        elif not verified:
            review.append(f"{label} requires an individual activity and eligibility review.")
    if sic and not preferred and not matched_policy and not verified:
        review.append(
            "This activity is outside the preferred directory. Staff can review its eligibility."
        )


def _structure(facts: dict, config: dict, outside: list[str], review: list[str]) -> None:
    ownership = _number(facts.get("guarantor_ownership_pct"))
    count = _number(facts.get("guarantor_count"))
    payoffs = _number(facts.get("competitor_payoff_positions"))
    proceeds = _number(facts.get("net_proceeds_pct"))
    if config["personal_guarantee_required"]:
        minimum_pct = _number(config["minimum_guarantor_ownership_pct"])
        low, high = config["minimum_guarantor_count"], config["maximum_guarantor_count"]
        if ownership is not None and ownership < minimum_pct:
            outside.append(f"The program requires at least {minimum_pct}% guarantor ownership.")
        if count is not None and not low <= count <= high:
            outside.append(f"The permitted guarantor count is {low} through {high}.")
        if ownership is None or count is None:
            review.append("Verify guarantor ownership and the number of guarantors.")
    limit = config["maximum_competitor_payoff_positions"]
    if payoffs is not None and payoffs > limit:
        outside.append(f"The program permits a maximum of {limit} competitor payoff positions.")
    minimum = _number(config["minimum_net_proceeds_pct"])
    if proceeds is not None and proceeds < minimum:
        outside.append(f"The business must receive at least {minimum}% of proceeds.")
    if payoffs is None or proceeds is None:
        review.append("Verify competitor payoff positions and the merchant's net proceeds.")


def _outcome(outside: list[str], review: list[str]) -> dict:
    if outside:
        return {"screen": "outside_guidelines", "reasons": outside + review}
    if review:
        return {"screen": "review", "reasons": review}
    return {
        "screen": "potential_fit",
        "reasons": ["The reported facts meet the screening criteria."],
    }


def industry_structure_screen(facts: dict, metadata: dict) -> dict:
    """Activity, guarantees and payoff rules, independent of editable financial minima."""
    outside: list[str] = []
    review: list[str] = []
    _industry_screen(facts, metadata, outside, review)
    _structure(facts, metadata["structure"], outside, review)
    return _outcome(outside, review)


def pricing_quote(
    payment_frequency: str,
    enhanced: bool,
    term_months: int | None = None,
    payoff_day: int | None = None,
    gross_amount: Decimal | None = None,
    remaining_interest: Decimal | None = None,
    *,
    metadata: dict,
) -> dict:
    """Compute the fees and remaining-interest discount in the selected criteria version."""
    config = metadata["pricing"]
    minimum, maximum = config["enhanced_min_term_months"], config["enhanced_max_term_months"]
    if payment_frequency not in {"weekly", "monthly"}:
        raise ValueError("Choose weekly or monthly payments.")
    if term_months is not None and (type(term_months) is not int or term_months < 1):
        raise ValueError("Term must be a positive whole number of months.")
    if enhanced and (term_months is None or not minimum <= term_months <= maximum):
        raise ValueError(f"The enhanced option requires a term of {minimum} through {maximum} months.")
    if payoff_day is not None and (type(payoff_day) is not int or payoff_day < config['funding_day']):
        raise ValueError("Payoff day must be a whole number at or after the funding day.")
    for amount in (gross_amount, remaining_interest):
        if amount is not None and (_number(amount) is None or Decimal(str(amount)) < 0):
            raise ValueError("Enter a finite, nonnegative amount.")
    fee_key = "enhanced_origination_pct" if enhanced else f"{payment_frequency}_origination_pct"
    fee = Decimal(str(config[fee_key]))
    discount = None
    if not enhanced or payoff_day is not None:
        benefit = enhanced and payoff_day > config["enhanced_discount_after_day"]
        key = "enhanced_remaining_interest_discount_pct" if benefit else "standard_remaining_interest_discount_pct"
        discount = Decimal(str(config[key]))

    def dollars(base: Decimal | None, percent: Decimal | None) -> Decimal | None:
        if base is None or percent is None:
            return None
        amount = Decimal(str(base)) * percent / 100
        return amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)

    return {
        "origination_fee_pct": fee,
        "origination_fee_amount": dollars(gross_amount, fee),
        "remaining_interest_discount_pct": discount,
        "remaining_interest_discount_amount": dollars(remaining_interest, discount),
    }
