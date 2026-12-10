"""Conservative, current-hash tax facts for an educational owner confirmation.

This projection does not accept financial sources for underwriting. A document
must name a supported business form and year; generic personal taxable/net
income is never silently relabelled as business earnings.
"""
from __future__ import annotations

import calendar
import math
import re
from datetime import date

from app.services.financial_tax_earnings import entities_match, normalize_tax_earnings

CONTAINERS = ("key_facts", "facts", "financial_facts", "financials", "tax_return", "extracted_facts")
PROFIT_KEYS = {
    "1120S": ("ordinary_business_income", "ordinary_business_income_loss", "ordinary_business_income_loss_current"),
    "1065": ("ordinary_business_income", "ordinary_business_income_loss", "ordinary_business_income_loss_current"),
    "1120": ("taxable_income_before_nol_special_deductions", "taxable_income_before_nol_and_special_deductions", "income_before_nol_and_special_deductions"),
    "schedule_c": ("net_profit", "net_profit_or_loss", "schedule_c_net_profit"),
}


def _scalar(value):
    return value.get("value") if isinstance(value, dict) else value


def _number(value):
    value = _scalar(value)
    if isinstance(value, bool) or value is None:
        return None
    try:
        raw = str(value).strip().replace(",", "").replace("$", "")
        if raw.startswith("(") and raw.endswith(")"):
            raw = "-" + raw[1:-1]
        value = float(raw)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _period_months(facts, normalized):
    first, last = normalized["period_start"], normalized["period_end"]
    duration = _number(facts.get("period_months", facts.get("reporting_period_months")))
    explicit = duration if duration and duration.is_integer() and 1 <= duration <= 12 else None
    if first and last:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        if start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1] and 1 <= months <= 12:
            return (None, True) if explicit is not None and explicit != months else (months, False)
        return None, True
    return explicit, False


def tax_suggestions(rows, answers, *, business_name=None):
    documents, seen, files = [], set(), []
    processing = False
    for file, analysis in rows:
        if file.id in seen:
            continue
        seen.add(file.id)
        files.append({"id": str(file.id), "file_name": file.file_name,
                      "status": analysis.status if analysis else "pending"})
        if not analysis or analysis.status in {"pending", "queued", "running", "processing"}:
            processing = True
        if (not analysis or analysis.classification != "tax_return"
                or analysis.status not in {"complete", "completed", "ready"}
                or file.content_hash and analysis.content_hash != file.content_hash):
            continue
        data = analysis.analysis or {}
        candidates = [data] + [data[key] for key in CONTAINERS if isinstance(data.get(key), dict)]
        facts = {}
        ambiguous_keys = set()
        for item in candidates:
            for key, value in item.items():
                if key in CONTAINERS:
                    continue
                if key in facts and _scalar(facts[key]) != _scalar(value):
                    ambiguous_keys.add(key)
                else:
                    facts[key] = value
        # API form codes use underscores; shared tax normalization expects printed form labels.
        for key in ("tax_form", "form", "form_type"):
            if _scalar(facts.get(key)) == "schedule_c":
                facts[key] = "Schedule C"
        normalized = normalize_tax_earnings(facts)
        form = normalized["form"]
        years = {int(match.group(1)) for key in ("tax_year", "year", "fiscal_year", "return_year")
                 if (match := re.search(r"\b((?:19|20)\d{2})\b", str(_scalar(facts.get(key)) or "")))}
        year = next(iter(years)) if len(years) == 1 else None
        forms = {normalize_tax_earnings({"tax_form": _scalar(facts[key])})["form"]
                 for key in ("tax_form", "form", "form_type", "return_form", "return_type", "tax_form_type") if key in facts}
        forms.discard(None)
        profile_facts = data.get("profile_facts") if isinstance(data.get("profile_facts"), dict) else {}
        entity = _scalar(facts.get("entity_name", facts.get("business_name", facts.get("entity")))) or _scalar(profile_facts.get("legal_entity_name"))
        identity_mismatch = bool(business_name and entity and not entities_match(business_name, entity))
        values, provenance = {}, {}
        reasons = []
        if len(forms) > 1 or len(years) > 1:
            reasons.append("conflicting_source_identity")
        if ambiguous_keys.intersection({"tax_form", "form", "form_type", "tax_year", "year", "entity_name", "business_name", "period_start", "period_end"}):
            reasons.append("conflicting_source_identity")
        if form not in PROFIT_KEYS or year is None:
            reasons.append("unsupported_form_or_year")
        if identity_mismatch:
            reasons.append("entity_mismatch")
        if business_name and not entity:
            reasons.append("entity_not_identified")
        status = str(_scalar(facts.get("return_status", facts.get("document_status"))) or "").strip().casefold()
        if (status in {"draft", "unfiled", "not filed", "projection", "pro forma", "pro_forma", "estimated"}
                or facts.get("is_draft") is True or facts.get("filed") is False):
            reasons.append("not_filed_return")
        currency = normalized["currency"]
        if currency and currency != "USD":
            reasons.append("unsupported_currency")
        period, period_conflict = _period_months(facts, normalized)
        if period_conflict:
            reasons.append("conflicting_period")
        aliases = {"annual_revenue": ("gross_receipts", "gross_receipts_or_sales", "annual_revenue", "revenue"),
                   "cost_of_goods_sold": ("cost_of_goods_sold", "total_cost_of_goods_sold"),
                   "tax_income": PROFIT_KEYS.get(form, ()), "interest": ("interest", "interest_expense", "interest_deduction", "interest_paid"),
                   "depreciation": ("depreciation", "depreciation_expense", "depreciation_current", "current_year_depreciation", "depreciation_current_year"),
                   "amortization": ("amortization", "amortization_expense", "amortization_current", "current_year_amortization", "amortization_current_year", "amortization_within_other_deductions")}
        for target, keys in aliases.items():
            present = [(key, _number(facts.get(key))) for key in keys if _number(facts.get(key)) is not None]
            if not present:
                continue
            if len({value for _, value in present}) > 1 or any(key in ambiguous_keys for key, _ in present):
                reasons.append("conflicting_" + target)
                continue
            key, value = present[0]
            if target not in {"tax_income"} and value < 0:
                continue
            raw = facts[key]
            citations = (data.get("fact_citations") or {}).get(key) or []
            citation = citations[0] if citations and isinstance(citations[0], dict) else {}
            values[target] = value
            provenance[target] = {"file_id": str(file.id), "fact_key": key,
                                  "page": raw.get("page") if isinstance(raw, dict) else citation.get("page"),
                                  "line_label": citation.get("line_label"), "requires_confirmation": True}
        if form in PROFIT_KEYS and year is not None:
            values.update(tax_form={"1120S": "1120s"}.get(form, form), tax_year=year)
            if period is not None:
                values["period_months"] = period
            for key in ("tax_form", "tax_year", "period_months"):
                if key in values:
                    provenance[key] = {"file_id": str(file.id), "fact_key": key, "requires_confirmation": True}
        documents.append({"file_id": str(file.id), "year": year, "form": form,
                          "entity": entity, "values": values, "sources": provenance, "reasons": reasons,
                          "period_start": normalized["period_start"], "period_end": normalized["period_end"],
                          "currency": currency, "basis": normalized["basis"]})
    eligible = [doc for doc in documents if not doc["reasons"]]
    highest_year = max((doc["year"] for doc in eligible), default=None)
    latest = [doc for doc in eligible if doc["year"] == highest_year]
    selected = latest[0] if latest else None
    # Multiple entities, forms or nonidentical facts in the latest supported year
    # require review, even when a caller manually entered one of the figures.
    conflicts = set()
    if selected:
        for other in latest[1:]:
            if ((selected["entity"] and other["entity"] and not entities_match(selected["entity"], other["entity"]))
                    or selected["form"] != other["form"] or selected["values"] != other["values"]):
                conflicts.add("latest_return_conflict")
    # A newer ambiguous return must not silently fall back to an older filing.
    if selected and any(doc["year"] is None or doc["year"] >= highest_year for doc in documents if doc["reasons"]):
        conflicts.add("unresolved_return_source")
    blocked = bool(conflicts)
    result = dict(selected["values"]) if selected and not blocked else {}
    sources = dict(selected["sources"]) if selected and not blocked else {}
    return {"suggested_answers": result, "sources": sources, "files": files, "processing": processing,
            "selected_source_file_id": selected["file_id"] if selected and not blocked else None,
            "additional_tax_returns": [doc["file_id"] for doc in documents if not selected or doc["file_id"] != selected["file_id"]],
            "selection_required": blocked,
            "tax_evidence": {"status": "conflict" if blocked or documents and not selected else "ready" if selected else "pending",
                             "review_reasons": sorted({reason for doc in documents for reason in doc["reasons"]} | conflicts),
                             "conflicts": sorted(conflicts), "period_start": selected["period_start"] if selected and not blocked else None,
                             "period_end": selected["period_end"] if selected and not blocked else None,
                             "identity_status": "matched" if selected and not blocked and business_name and selected["entity"] else "unconfirmed",
                             "currency": selected["currency"] if selected and not blocked else None,
                             "basis": selected["basis"] if selected and not blocked else None,
                             "source_count": len(documents), "unresolved_sources": sum(bool(doc["reasons"]) for doc in documents)}}
