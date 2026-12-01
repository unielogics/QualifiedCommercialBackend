"""Authenticated presentation of the selected criteria and published commercial terms."""

from __future__ import annotations

from app.services.quidity_working_capital import pricing_quote

_LABELS = {
    "annual_revenue": "Annual business revenue",
    "monthly_revenue": "Monthly business revenue",
    "years_in_business": "Years in business",
    "average_daily_balance": "Average daily balance",
    "credit_score": "Personal credit score",
    "working_capital_fit": "Industry, payoffs and guarantor structure",
}
_OPERATORS = {
    "gte": "at least",
    "lte": "at most",
    "gt": "more than",
    "lt": "less than",
    "eq": "equals",
    "in": "one of",
    "present": "must be available",
    "evidence_available": "requires supporting evidence",
}


def _rule(node):
    if not isinstance(node, dict):
        return "Review the saved criteria in Programs."
    for group, text in (("all", "All of"), ("any", "Any of")):
        if group in node:
            return text + " (" + " / ".join(_rule(child) for child in node[group]) + ")"
    if "not" in node:
        return "Exclude when (" + _rule(node["not"]) + ")"
    name = str(node.get("field", "criterion")).removeprefix("quidity_")
    label = _LABELS.get(name, name.replace("_", " ").capitalize())
    operator = node.get("op")
    value = node.get("value")
    if name == "working_capital_fit" and operator == "eq" and value is True:
        return (
            "The business activity, payoff structure and guarantees must meet the program checks."
        )
    if isinstance(value, list):
        value = ", ".join(map(str, value))
    elif isinstance(value, bool):
        value = "yes" if value else "no"
    elif isinstance(value, (int, float)):
        value = (
            "$" if name in {"annual_revenue", "monthly_revenue", "average_daily_balance"} else ""
        ) + f"{value:,}"
    return " ".join(
        str(item) for item in (label, _OPERATORS.get(operator, operator), value) if item is not None
    )


def supports_source_pricing(terms, metadata):
    return bool(
        terms
        and metadata.get("pricing")
        and metadata.get("pricing_disclosures")
        and list(terms.disclosures or []) == metadata["pricing_disclosures"]
        and terms.pricing_basis == "file_specific"
        and all(
            getattr(terms, field, None) is None
            for field in (
                "minimum_pricing",
                "maximum_pricing",
                "qc_fee_default_percent",
                "qc_fee_cap_percent",
                "minimum_term_months",
                "maximum_term_months",
            )
        )
    )


def guide(playbook, requirements, terms, program_name, metadata):
    fit = (playbook.rules or {}).get("fit") or {}
    conditions = fit.get("all") if set(fit) == {"all"} else [fit]
    screening = []
    for index, node in enumerate(conditions, 1):
        name = (
            str(node.get("field") or "").removeprefix("quidity_") if isinstance(node, dict) else ""
        )
        screening.append(
            {
                "label": _LABELS.get(
                    name, name.replace("_", " ").capitalize() or f"Condition {index}"
                ),
                "guidance": _rule(node),
            }
        )
    disclosures = list(terms.disclosures or []) if terms else []
    pricing = []
    supported = supports_source_pricing(terms, metadata)
    if supported:
        parameters = metadata["pricing"]
        first_period = parameters["enhanced_discount_after_day"]
        minimum_term = parameters["enhanced_min_term_months"]
        maximum_term = parameters["enhanced_max_term_months"]
        for frequency, enhanced in (("weekly", False), ("monthly", False), ("monthly", True)):
            quote = pricing_quote(
                frequency,
                enhanced,
                term_months=minimum_term,
                payoff_day=first_period + 1,
                metadata=metadata,
            )
            discount = f"{quote['remaining_interest_discount_pct']}% of remaining interest"
            if enhanced:
                first = pricing_quote(
                    frequency,
                    enhanced,
                    term_months=minimum_term,
                    payoff_day=first_period,
                    metadata=metadata,
                )
                discount += f" after day {first_period} ({first['remaining_interest_discount_pct']}% in the first {first_period} days)"
            pricing.append(
                {
                    "option": f"Enhanced ({minimum_term}–{maximum_term} months)"
                    if enhanced
                    else f"Standard ({frequency})",
                    "fee": f"{quote['origination_fee_pct']}%",
                    "discount": discount,
                }
            )
    notes = (playbook.rules or {}).get("baseline") or {}
    return {
        "program_name": program_name,
        "criteria_version": playbook.version,
        "terms_version": terms.version if terms else None,
        "source_reference": (notes.get("source_notes") or [None])[0],
        "terms_source_reference": terms.source_reference if terms else None,
        "as_of": terms.effective_date if terms else None,
        "screening_rows": screening,
        "review_rows": [
            {"label": r.label, "guidance": r.completion_criteria or r.objective_text or r.label}
            for r in requirements
        ],
        "pricing_rows": pricing,
        "supports_pricing_quote": supported,
        "pricing_disclosures": disclosures,
        "pricing_note": "Commercial terms shown are the latest published terms for this program."
        if terms
        else "No commercial terms are currently published.",
        "guide_note": "The screening rows follow the applicable criteria version. The checklist retains its authored guidance. Record differences for underwriting review.",
    }
