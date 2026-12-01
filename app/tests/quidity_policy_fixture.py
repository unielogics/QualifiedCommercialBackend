"""Synthetic, intentionally small Programs metadata for contract tests."""


def sample_metadata():
    return {
        "schema_version": 1,
        "source": {"title": "Test policy", "effective_date": "2030-01-01", "policy_version": "test-v1"},
        "financing_industries": {
            "naicsEdition": "2022", "asOf": "2030-01-01", "sources": {}, "mappingNote": "Fixture",
            "preferred": [{"sic": "1234", "label": "Sample activity", "sourceLabel": "Sample activity",
                           "labelEs": "Actividad", "group": "Test", "groupEs": "Prueba", "manualReview": False,
                           "naics": [{"code": "111110", "label": "Sample classification"}], "reviewReason": None}],
            "restrictions": [
                {"id": "blocked_sample", "label": "Blocked sample", "policy": "no_exceptions", "note": "Review",
                 "sicExact": ["1235"], "sicPrefixes": [], "naicsExact": []},
                {"id": "conditional_sample", "label": "Conditional sample", "policy": "conditional", "note": "Review",
                 "sicExact": ["1236"], "sicPrefixes": [], "naicsExact": []},
            ],
        },
        "processing_industries": {
            "naicsEdition": "2022", "sources": {}, "groups": [{"id": "test", "label": "Test", "labelEs": "Prueba"}],
            "industries": [{"id": "sample", "sic": "1234", "group": "test", "label": "Test profile",
                            "labelEs": "Prueba", "processingInsight": "Sample insight", "processingInsightEs": "Prueba",
                            "reviewPrompt": "Sample question", "reviewPromptEs": "Prueba",
                            "naics": [{"code": "111110", "label": "Sample classification"}]}],
        },
        "structure": {"personal_guarantee_required": True, "minimum_guarantor_ownership_pct": 12,
                      "minimum_guarantor_count": 2, "maximum_guarantor_count": 5,
                      "maximum_competitor_payoff_positions": 7, "minimum_net_proceeds_pct": 18,
                      "activity_limits": [{"sic": "1236", "monthly_nsfs_strictly_below": 0.9,
                                           "require_review_for_positive_nsfs_or_negative_days": True}]},
        "pricing": {"weekly_origination_pct": 1.1, "monthly_origination_pct": 1.7,
                    "standard_remaining_interest_discount_pct": 11, "enhanced_origination_pct": 2.2,
                    "enhanced_remaining_interest_discount_pct": 77, "enhanced_min_term_months": 2,
                    "enhanced_max_term_months": 9, "enhanced_discount_after_day": 8,
                    "funding_day": 0},
        "operations": {"workflow": "staff_review", "approval_exclusivity_days": 3,
                       "guide_disclosure_states": ["XX"], "stipulations": ["sample"]},
        "pricing_disclosures": ["Sample policy discounts remaining interest."],
    }
