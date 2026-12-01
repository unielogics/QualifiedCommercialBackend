from copy import deepcopy
from decimal import Decimal

import pytest

from app.services.quidity_working_capital import (
    industry_intelligence,
    industry_structure_screen,
    pricing_quote,
    private_metadata,
)
from app.tests.quidity_policy_fixture import sample_metadata


def sample_facts():
    return dict(sic_code="1234", naics_code="111110", guarantor_ownership_pct=12,
                guarantor_count=2, competitor_payoff_positions=7, net_proceeds_pct=18)


def test_private_configuration_is_validated_before_use():
    assert private_metadata({}) is None
    metadata = sample_metadata()
    assert private_metadata({"private_working_capital": metadata}) == metadata
    del metadata["pricing"]["weekly_origination_pct"]
    assert private_metadata({"private_working_capital": metadata}) is None


def test_selected_version_governs_structure_and_its_classifications():
    metadata = sample_metadata()
    facts = sample_facts()
    assert industry_structure_screen(facts, metadata)["screen"] == "potential_fit"
    new = deepcopy(metadata)
    new["structure"]["maximum_competitor_payoff_positions"] = 6
    assert industry_structure_screen(facts, new)["screen"] == "outside_guidelines"
    assert industry_structure_screen({**facts, "sic_code": "1235"}, metadata)["screen"] == "outside_guidelines"
    assert industry_structure_screen({**facts, "sic_code": "1237"}, metadata)["screen"] == "review"
    new["financing_industries"]["preferred"][0]["label"] = "Edited"
    assert industry_intelligence(facts, metadata)["financing"]["label"] == "Sample activity"
    assert industry_intelligence(facts, new)["financing"]["label"] == "Edited"
    assert industry_intelligence(facts, new)["processing"]["question"] == "Sample question"


def test_conditionals_use_the_configured_sic_and_strict_boundary():
    metadata = sample_metadata()
    facts = {**sample_facts(), "sic_code": "1236", "negative_days": 0, "average_monthly_nsfs": 0.9}
    assert industry_structure_screen(facts, metadata)["screen"] == "outside_guidelines"
    assert industry_structure_screen({**facts, "average_monthly_nsfs": 0}, metadata)["screen"] == "potential_fit"


def test_pricing_is_versioned_including_month_ranges_cutover_days_and_percentages():
    metadata = sample_metadata()
    def quote(day, config):
        return pricing_quote("weekly", True, 2, day, Decimal("125"), Decimal("20"), metadata=config)
    before, after = quote(8, metadata), quote(9, metadata)
    assert before["origination_fee_amount"] == Decimal("2.75")
    assert before["remaining_interest_discount_amount"] == Decimal("2.20")
    assert after["remaining_interest_discount_amount"] == Decimal("15.40")
    new = deepcopy(metadata)
    new["pricing"]["enhanced_discount_after_day"] = 10
    assert quote(9, new)["remaining_interest_discount_pct"] == Decimal("11")
    assert quote(11, new)["remaining_interest_discount_pct"] == Decimal("77")
    assert pricing_quote("monthly", False, metadata=metadata)["origination_fee_pct"] == Decimal("1.7")
    with pytest.raises(ValueError):
        pricing_quote("weekly", True, 10, metadata=metadata)
