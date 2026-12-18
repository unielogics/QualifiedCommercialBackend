from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bucket import BucketFile, BucketFileAnalysis, BucketRequestedDocument

#: Mirrors services/merchant_processing.OFFER_SOURCE_DETAIL, kept as a literal
#: here so this module stays import-light.
OFFER_SOURCE_DETAIL = "Merchant processing offer"

CATEGORY_CLASSIFICATIONS: dict[str, set[str]] = {
    "bank statement": {"bank_statement"},
    "tax return": {"tax_return"},
    "p&l": {"current_p_and_l"},
    "profit and loss": {"current_p_and_l"},
    "profit & loss": {"current_p_and_l"},
    "income statement": {"current_p_and_l"},
    "balance sheet": {"balance_sheet"},
    "lease": {"lease_or_rent", "commercial_lease"},
    "rent": {"lease_or_rent"},
    "rent roll": {"lease_or_rent"},
    "purchase contract": {"purchase_contract"},
    "payoff": {"payoff_or_mortgage_statement"},
    "mortgage statement": {"payoff_or_mortgage_statement"},
    "insurance": {"insurance"},
    "hoa": {"hoa"},
    "entity": {"entity_or_vesting"},
    "vesting": {"entity_or_vesting"},
    "identity": {"identity"},
    "floorplan": {"floorplan_mca_inventory"},
    "mca": {"floorplan_mca_inventory"},
    "inventory": {"floorplan_mca_inventory"},
    "debt schedule": {"debt_schedule"},
    "real estate schedule": {"real_estate_schedule"},
    "operating expenses and earnings plan": {"operating_plan"},
    "schedule of real estate": {"real_estate_schedule"},
    "real estate owned": {"real_estate_schedule"},
    "reo schedule": {"real_estate_schedule"},
    "personal financial statement": {"personal_financial_statement"},
    "pfs": {"personal_financial_statement"},
    "merchant processing": {"merchant_processing_statement"},
    "vendor quote": {"equipment_quote_or_invoice"},
    "equipment schedule": {"equipment_quote_or_invoice"},
    "fleet schedule": {"fleet_or_vehicle_schedule"},
    "operating authority": {"transportation_authority"},
    "ifta": {"transportation_authority"},
    "license": {"business_license_or_permit"},
    "permit": {"business_license_or_permit"},
    "franchise": {"franchise_agreement"},
    "receivable": {"accounts_receivable_aging"},
    "purchase ledger": {"inventory_or_purchase_ledger"},
    "payroll": {"payroll_report"},
}


def classifications_for_requested_doc(name: str, category: str | None) -> set[str]:
    value = f"{name} {category or ''}".casefold()
    matched: set[str] = set()
    for keyword, classifications in CATEGORY_CLASSIFICATIONS.items():
        if keyword in value:
            matched.update(classifications)
    return matched


def filename_evidence_classification(file_name: str) -> str | None:
    """Classify only high-signal filenames while document analysis is pending."""
    value = re.sub(r"[^a-z0-9]+", " ", Path(file_name).stem.casefold()).strip()
    compact = value.replace(" ", "")
    if "taxreturn" in compact or "business tax return" in value:
        return "tax_return"
    if "balancesheet" in compact:
        return "balance_sheet"
    if any(token in compact for token in ("profitandloss", "profitloss")) or "p l" in value:
        return "current_p_and_l"
    if "debt schedule" in value or "debtschedule" in compact:
        return "debt_schedule"
    if any(phrase in value for phrase in ("real estate schedule", "schedule of real estate", "real estate owned", "reo schedule")):
        return "real_estate_schedule"
    if "operating expenses" in value and "earnings plan" in value:
        return "operating_plan"
    if "personal financial statement" in value or compact.startswith("pfs"):
        return "personal_financial_statement"
    if "statement" in value or "estmt" in compact:
        if any(token in value for token in ("merchant", "processing", "credit card")):
            return "merchant_processing_statement"
        if any(token in value for token in ("income statement", "cash flow")):
            return "current_p_and_l"
        if any(token in value for token in ("brokerage", "investment")):
            return None
        if any(token in value for token in ("mortgage", "payoff", "loan statement")):
            return "payoff_or_mortgage_statement"
        return "bank_statement"
    return None


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_UUID_SUFFIX = re.compile(
    r"[-_. ]+[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def statement_months_from_filename(file_name: str) -> set[str]:
    value = _UUID_SUFFIX.sub("", Path(file_name).stem.casefold())
    result: set[str] = set()
    for match in re.finditer(r"(?<!\d)(20\d{2})[-_. /](0?[1-9]|1[0-2])(?:[-_. /](?:0?[1-9]|[12]\d|3[01]))?(?!\d)", value):
        result.add(f"{match.group(1)}-{int(match.group(2)):02d}")
    # Bank exports carry the closing date with no separators at all:
    # "20260630-statements-1204-.pdf" is the June statement.
    for match in re.finditer(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)", value):
        result.add(f"{match.group(1)}-{match.group(2)}")
    for match in re.finditer(r"(?<!\d)(0?[1-9]|1[0-2])[-_. /](?:0?[1-9]|[12]\d|3[01])[-_. /](20\d{2})(?!\d)", value):
        result.add(f"{match.group(2)}-{int(match.group(1)):02d}")
    month_names = "|".join(sorted(_MONTHS, key=len, reverse=True))
    for match in re.finditer(rf"\b({month_names})\b[^0-9]{{0,12}}(20\d{{2}})\b", value):
        result.add(f"{match.group(2)}-{_MONTHS[match.group(1)]:02d}")
    for match in re.finditer(rf"\b(20\d{{2}})\b[^a-z0-9]{{0,12}}({month_names})\b", value):
        result.add(f"{match.group(1)}-{_MONTHS[match.group(2)]:02d}")
    return result


_ISO_MONTH = re.compile(r"(?<!\d)(20\d{2})[-/.](0?[1-9]|1[0-2])(?:[-/.](?:0?[1-9]|[12]\d|3[01]))?(?!\d)")
_US_MONTH = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])[-/.](20\d{2})(?!\d)")


def _month_mentions(value: str) -> list[str]:
    """Every month a period string names, in the order it names them."""
    text = value.casefold()
    found: list[tuple[int, str]] = []
    for match in _ISO_MONTH.finditer(text):
        found.append((match.start(), f"{match.group(1)}-{int(match.group(2)):02d}"))
    for match in _US_MONTH.finditer(text):
        found.append((match.start(), f"{match.group(2)}-{int(match.group(1)):02d}"))
    month_names = "|".join(sorted(_MONTHS, key=len, reverse=True))
    for match in re.finditer(rf"\b({month_names})\b[^a-z]{{0,16}}?(20\d{{2}})\b", text):
        found.append((match.start(), f"{match.group(2)}-{_MONTHS[match.group(1)]:02d}"))
    found.sort()
    return [month for _, month in found]


def statement_period_month(value: object) -> str | None:
    """The month a statement is filed under.

    A cycle that opens on May 30 and closes on June 30 is the June statement:
    the bank names it by its closing date, and so does the file the client
    downloads. A period therefore answers with the month it ends in. Taking the
    first month it mentioned filed that statement under May, and a six-month
    checklist with all six statements uploaded stood at five.
    """
    mentions = _month_mentions(str(value or ""))
    return mentions[-1] if mentions else None


def statement_months_from_analysis(analysis: dict | None) -> set[str]:
    if not isinstance(analysis, dict):
        return set()
    key_facts = analysis.get("key_facts")
    if not isinstance(key_facts, dict):
        return set()
    values: list[object] = [key_facts.get("statement_period")]
    for row in key_facts.get("months") or []:
        if isinstance(row, dict):
            if key_facts.get("source") == "plaid_assets" and row.get("transaction_period_complete") is False:
                continue
            # One row is one statement: its period names the month. A bare
            # start date is the fallback when the model offered nothing better.
            period = next((row.get(key) for key in ("statement_period", "period", "month") if row.get(key)), None)
            values.append(period or row.get("end_date") or row.get("start_date"))
        else:
            values.append(row)
    result: set[str] = set()
    for value in values:
        month = statement_period_month(value)
        if month:
            result.add(month)
    return result


def effective_file_classification(file_name: str, analysis: BucketFileAnalysis | None = None) -> str | None:
    if analysis is not None and analysis.status == "completed" and analysis.classification:
        return analysis.classification
    # Names remain useful for suggestions, never for automatic evidence routing.
    return None


def analysis_classifications(analysis: BucketFileAnalysis | None) -> set[str]:
    """Content-level types/capabilities; a single packet may prove several types."""
    if analysis is None or analysis.status != "completed":
        return set()
    result = {str(analysis.classification)} if analysis.classification else set()
    detail = getattr(analysis, "analysis", None) or {}
    detail = detail if isinstance(detail, dict) else {}
    for rows in (
        getattr(analysis, "document_type_candidates", None) or detail.get("document_type_candidates") or [],
        getattr(analysis, "evidence_claims", None) or detail.get("evidence_claims") or [],
    ):
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                value = row.get("classification") or row.get("document_type") or row.get("capability")
                if value:
                    result.add(str(value))
    return result - {"other", "unreadable", ""}


def classification_confidence(analysis: BucketFileAnalysis, expected: set[str]) -> str:
    detail = getattr(analysis, "analysis", None) or {}
    detail = detail if isinstance(detail, dict) else {}
    values = [analysis.confidence] if analysis.classification in expected else []
    candidates = getattr(analysis, "document_type_candidates", None) or detail.get("document_type_candidates") or []
    for row in candidates if isinstance(candidates, list) else []:
        if isinstance(row, dict) and row.get("classification") in expected:
            values.append(row.get("confidence"))
    for confidence in ("high", "medium", "low"):
        if confidence in {str(value or "").casefold() for value in values}:
            return confidence
    return str(analysis.confidence or "low").casefold()


def analysis_usability(analysis: BucketFileAnalysis | None) -> str:
    if analysis is None or analysis.status in {"pending", "running"}:
        return "processing"
    explicit = getattr(analysis, "usability_status", None)
    if explicit and explicit != "processing":
        return explicit
    if analysis.status == "failed":
        return "needs_review"
    if analysis.status == "skipped":
        return "needs_replacement" if analysis.skip_reason in {"password_protected", "pdf_text_unavailable", "legacy_spreadsheet_unsupported", "spreadsheet_locked", "legacy_office_unsupported"} else "needs_review"
    if getattr(analysis, "classification", None) == "unreadable":
        return "needs_replacement"
    detail = getattr(analysis, "analysis", None) or {}
    detail = detail if isinstance(detail, dict) else {}
    if str(getattr(analysis, "confidence", None) or "").casefold() != "high":
        return "needs_review"
    return "usable_with_warning" if detail.get("limitations") or detail.get("red_flags") else "usable"


async def reconcile_uploaded_file(
    db: AsyncSession,
    file: BucketFile,
    analysis: BucketFileAnalysis | None = None,
) -> BucketRequestedDocument | None:
    """Route an unassigned upload only when one checklist destination is unambiguous."""
    if file.deleted_at is not None or file.status != "uploaded":
        return None
    if (file.source_detail or "") == OFFER_SOURCE_DETAIL:
        # The processing partner's proposal is not the borrower's processing
        # statement; by filename it would satisfy that checklist slot.
        return None
    classifications = analysis_classifications(analysis)
    if "bank_statement" in classifications and not file.statement_period:
        months = statement_months_from_analysis(analysis.analysis if analysis else None)
        if months:
            file.statement_period = sorted(months)[-1]

    if file.requested_document_id:
        requested = await db.get(BucketRequestedDocument, file.requested_document_id)
        if requested is not None and not requested.requires_signature:
            requested.status = "uploaded"
        return requested
    if not classifications:
        return None

    documents = list(
        (
            await db.execute(
                select(BucketRequestedDocument).where(
                    BucketRequestedDocument.bucket_id == file.bucket_id,
                    BucketRequestedDocument.requires_signature.is_(False),
                )
            )
        ).scalars().all()
    )
    candidates = [
        document
        for document in documents
        if classifications.intersection(classifications_for_requested_doc(document.name, document.category))
    ]
    if len(candidates) != 1:
        return None
    requested = candidates[0]
    if not requested.allow_multiple_files:
        existing = (
            await db.execute(
                select(BucketFile.id)
                .where(
                    BucketFile.requested_document_id == requested.id,
                    BucketFile.id != file.id,
                    BucketFile.status == "uploaded",
                    BucketFile.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None
    file.requested_document_id = requested.id
    requested.status = "uploaded"
    return requested
