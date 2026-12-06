"""Public calculator allowlist: partner illustrations, never QC fee structure."""
from typing import Literal

from pydantic import BaseModel, Field


class PublicPartnerEarningsModel(BaseModel):
    kind: Literal["proportional"] = "proportional"
    # Partner cents per financing cent. Strings preserve exact local BigInt math.
    partner_cents_numerator: str = Field(pattern=r"^\d+$")
    financing_cents_denominator: str = Field(pattern=r"^[1-9]\d*$")
    rounding: Literal["half_up"] = "half_up"


class PublicPartnerProgramIllustration(BaseModel):
    program_key: str
    name: str
    min_amount: float | None
    max_amount: float | None
    min_term_months: int | None
    max_term_months: int | None
    published_version: int | None
    sample_financing_amount: float
    sample_partner_earnings_cents: int | None
    earnings_model: PublicPartnerEarningsModel | None


class PublicPartnerPayoutPolicy(BaseModel):
    business_days: Literal[3] = 3
    anchor: Literal["verified_closing"] = "verified_closing"
    requires_verified_funding: Literal[True] = True


class PublicPartnerIllustrationDefaults(BaseModel):
    funded_share_percent: Literal[30] = 30
    financing_amount: Literal[120000] = 120000
    program_key: Literal["small_business_fast_working_capital"] = "small_business_fast_working_capital"


class PublicPartnerCampaignOffer(BaseModel):
    """Response models intentionally ignore/strip fields outside this allowlist."""
    schema_version: Literal[2] = 2
    campaign_key: Literal["tax-season-2027"] = "tax-season-2027"
    version: str
    payout: PublicPartnerPayoutPolicy
    defaults: PublicPartnerIllustrationDefaults
    programs: list[PublicPartnerProgramIllustration]
