"""Pure closing-fee projection. Saved cost rows are never recreated as aliases."""
from decimal import Decimal

from app.services.deal_economics import DealEarnings, _money, optional_float

_UNSET = object()


def eligible_row(row, category=None):
    return (row.get("category") in ({category} if category else {"origination", "consulting"})
        and row.get("payer", "borrower") == "borrower" and row.get("timing", "closing") == "closing"
        and (row.get("recipient_role") or "platform") == "platform")


def pricing_control(rows, category):
    candidates = [row for row in rows if eligible_row(row, category) and row.get("enabled", True)]
    if len(candidates) > 1:
        return None
    row = candidates[0] if candidates else None
    return {"row_id": str(row["id"]) if row else None, "method": row.get("method", "fixed") if row else "percent" if category == "origination" else "fixed",
        "value": _float(row.get("value")) if row else None, "editable": pricing_editable(row) if row else True,
        "origin": row.get("origin") if row else None, "source_ref": row.get("source_ref") if row else None}


def pricing_editable(row):
    return row.get("applicability", "all") == "all" and (row.get("method", "fixed") != "percent" or row.get("basis", "loan_amount") == "loan_amount")


def _float(value):
    from app.services.deal_budget import number
    parsed = number(value)
    return float(parsed) if parsed is not None else None


def pricing_loan_amount(profile, proposal_amount=None, *, term_sheet_amount=_UNSET):
    from app.services.deal_budget import number
    amount = (getattr(profile, "financial_plan", None) or {}).get("new_loan_amount")
    if amount is None:
        amount = getattr(profile, "underwriting_term_sheet_amount", None) if term_sheet_amount is _UNSET else term_sheet_amount
    if amount is None:
        amount = proposal_amount
    if amount is None:
        amount = getattr(profile, "underwriting_accepted_amount", None)
    return number(amount)


def projection(profile, *, proposal_amount=None, requested_amount=None, allow_proposal=True):
    from app.services.deal_budget import cost_applies, number, snapshot

    budget = snapshot(profile)
    raw = getattr(profile, "deal_budget", None)
    accepted = number(getattr(profile, "underwriting_accepted_amount", None))
    if proposal_amount is None:
        proposal_amount = (getattr(profile, "financial_plan", None) or {}).get("new_loan_amount")
    if proposal_amount is None:
        proposal_amount = getattr(profile, "underwriting_term_sheet_amount", None)
    proposed = number(proposal_amount) if allow_proposal else None
    requested = number(requested_amount) if allow_proposal else None
    if requested is None and allow_proposal:
        from app.services.funding_requests import current_for_profile
        requested = current_for_profile(profile)
    amount = accepted if accepted is not None else proposed if proposed is not None else requested
    basis = "accepted_amount" if accepted is not None else "proposal_amount" if proposed is not None else "requested_amount" if requested is not None else "unavailable"
    currency = budget.get("currency", "USD")
    rows, totals = [], {"origination": [], "consulting": []}
    for row in budget.get("rows") or []:
        if not eligible_row(row):
            continue
        enabled = row.get("enabled", True)
        applies = cost_applies(row, budget)
        value = number(row.get("value"))
        fee = Decimal(0) if not enabled or applies is False else None
        if enabled and applies is not False:
            if applies is True and value is not None:
                if row.get("method", "fixed") == "fixed":
                    fee = _money(value)
                elif currency == "USD":
                    base = amount if row.get("basis", "loan_amount") in {"loan_amount", "outstanding_principal"} else number(budget.get("investor_funding_amount")) if row.get("basis") == "investor_funding" else None
                    if row.get("basis") == "investor_funding" and base is None and budget.get("funding_mode", "single_investor") == "single_investor":
                        base = amount
                    fee = _money(base * value / 100) if base is not None else None
            totals[row["category"]].append(fee)
        rows.append({"id": str(row.get("id") or ""), "label": row.get("label") or "Closing fee", "category": row["category"],
            "method": row.get("method", "fixed"), "value": _float(value), "basis": row.get("basis", "loan_amount"),
            "amount": optional_float(fee), "enabled": enabled, "payer": "borrower", "recipient_role": "platform",
            "applicability": row.get("applicability", "all"), "applies": applies})
    category_totals = {category: _money(sum(values, Decimal(0))) if values and all(value is not None for value in values) else None
        for category, values in totals.items()}
    values = [value for group in totals.values() for value in group]
    complete = all(value is not None for value in values)
    total = _money(sum(values, Decimal(0))) if values and complete else None
    return {"source": "deal_budget" if isinstance(raw, dict) and raw else "legacy", "budget_revision": budget.get("revision", 0),
        "currency": currency, "amount_basis": basis, "basis_amount": optional_float(_money(amount)),
        "pricing_loan_amount": optional_float(_money(pricing_loan_amount(profile, proposal_amount))),
        "origination_amount": optional_float(category_totals["origination"]), "consulting_amount": optional_float(category_totals["consulting"]),
        "total_amount": optional_float(total), "known_subtotal": optional_float(_money(sum((value for value in values if value is not None), Decimal(0)))),
        "complete": complete, "rows": rows,
        "origination_pricing": pricing_control(budget.get("rows") or [], "origination"),
        "consulting_pricing": pricing_control(budget.get("rows") or [], "consulting")}


def accepted_earnings(profile):
    """Legacy scalar consumers retain accepted-amount semantics, never proposal fallback."""
    from app.services.deal_budget import number
    result = projection(profile, allow_proposal=False)
    if result["source"] == "legacy":
        from app.services.deal_economics import calculate_deal_earnings
        return calculate_deal_earnings(accepted_amount=getattr(profile, "underwriting_accepted_amount", None),
            origination_points=getattr(profile, "forecast_fee_points", None), consulting_fee=getattr(profile, "forecast_consulting_fee", None))
    comparable = result["currency"] == "USD"
    return DealEarnings(accepted_amount=_money(number(getattr(profile, "underwriting_accepted_amount", None))),
        origination_points=number(getattr(profile, "forecast_fee_points", None)),
        origination_earnings=number(result["origination_amount"]) if comparable else None,
        consulting_fee=number(result["consulting_amount"]) if comparable else None,
        total=number(result["total_amount"]) if comparable else None)


def require_selected_pricing(economics, *, origination, consulting):
    from fastapi import HTTPException
    value = economics.fee_economics
    if value is None or value.source == "legacy":
        return
    for category, selected in (("origination", origination), ("consulting", consulting)):
        if selected and getattr(value, f"{category}_amount") is None and any(
            row.category == category and row.enabled and row.applies is not False for row in value.rows
        ):
            raise HTTPException(409, "Confirm the selected fee pricing and accepted amount before preparing a payment or agreement")
