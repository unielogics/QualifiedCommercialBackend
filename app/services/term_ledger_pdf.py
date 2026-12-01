"""Private, printable schedules built exclusively from the selected term sheet."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from html import escape
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from app.services.financing_budget_disclosure import cost_formula

TITLES = {
    "collateral_schedule": "Collateral schedule",
    "investment_closing_costs": "Investment & closing cost statement",
}
CSS = """
body { font-family: sans-serif; color: #182c46; font-size: 9pt; }
h1 { font-size: 24pt; color: #173952; margin: 4pt 0 8pt; }
h2 { font-size: 13pt; color: #163e56; margin: 16pt 0 5pt; page-break-after: avoid; }
p { margin: 4pt 0; }
.brand { color: #096653; font-size: 9pt; font-weight: bold; }
.meta, .detail { color: #485b70; font-size: 8pt; }
table { width: 100%; border-collapse: collapse; margin-top: 5pt; }
thead { display: table-header-group; }
th { background-color: #dce8ec; color: #173952; text-align: left; font-size: 8pt; }
td, th { padding: 5pt 3pt; border-bottom: 0.6pt solid #cbd6df; vertical-align: top; }
tr { page-break-inside: avoid; }
"""


def _label(value):
    return str(value or "").replace("_", " ").capitalize()


def _money(value):
    try:
        number = Decimal(str(value))
    except (TypeError, InvalidOperation, ValueError):
        return "Unknown"
    return f"{number:,.2f}" if number.is_finite() else "Unknown"


def _percent(value):
    return f"{Decimal(str(value)):,.2f}%" if value is not None else "Unknown"


def _text(value):
    # Staff sometimes paste an unbroken serial number or asset identifier. A
    # renderer that treats it as a single word expands the entire table off-page.
    parts = re.split(r"(\S{24,})", str(value))
    return "".join(
        "<br/>".join(escape(part[start : start + 16]) for start in range(0, len(part), 16))
        if i % 2
        else escape(part)
        for i, part in enumerate(parts)
    )


def _cell(label, detail=None):
    cell = _text(label)
    if detail:
        cell += f'<br/><span class="detail">{_text(detail)}</span>'
    return f"<td>{cell}</td>"


def _table(headers, rows):
    header = "".join(f"<th>{escape(label)}</th>" for label in headers)
    body = "".join(f"<tr>{''.join(row)}</tr>" for row in rows)
    return f"<table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table>"


def _collateral(snapshot, calculation):
    from app.services.investor_collateral import collateral_ledger

    if not snapshot.get("enabled"):
        return "<h2>Collateral election</h2><p>This terms version excludes collateral from the financing proposal.</p>"
    ledger = collateral_ledger(
        snapshot,
        loan_amount=calculation.get("gross_loan_amount"),
        loan_currency=calculation.get("loan_currency"),
    )
    assets = []
    for prop in snapshot.get("properties") or []:
        address = prop.get("address") or {}
        description = ", ".join(
            str(address[key])
            for key in ("street", "city", "state", "postal_code")
            if address.get(key)
        )
        assets.append(("Real estate", description or "Property", prop))
    for asset in snapshot.get("assets") or []:
        assets.append((_label(asset.get("asset_type")), asset.get("description") or "Asset", asset))
    content = []
    for currency, totals in ledger["totals"].items():
        content.append(f"<h2>Collateral in {escape(currency)}</h2>")
        rows = []
        for category, description, row in assets:
            if (row.get("currency") or "Unconfirmed") != currency:
                continue
            position = row.get("proposed_lien_position")
            details = " / ".join(
                str(v)
                for v in (
                    category,
                    row.get("owner_name"),
                    f"Lien position {position}" if position else None,
                    row.get("valuation_date"),
                )
                if v
            )
            metrics = ledger["rows"].get(str(row.get("id")), {})
            rows.append(
                [
                    _cell(description, details),
                    _cell(_money(row.get("estimated_value"))),
                    _cell(_money(row.get("existing_liens_total"))),
                    _cell(_money(row.get("available_lien_amount"))),
                    _cell(_money(row.get("proposed_pledge_amount"))),
                    _cell(_percent(metrics.get("advance_pct"))),
                ]
            )
        rows.append(
            [_cell("Total")]
            + [
                _cell(_money(totals[key]))
                for key in (
                    "estimated_value",
                    "existing_liens_total",
                    "available_lien_amount",
                    "proposed_pledge_amount",
                )
            ]
            + [_cell(_percent(totals["advance_pct"]))]
        )
        content.append(
            _table(
                (
                    "Asset / owner",
                    "Est. value",
                    "Prior liens",
                    "Available lien",
                    "Pledged",
                    "Advance",
                ),
                rows,
            )
        )
        content.append(
            f"<p>Estimated net equity ({escape(currency)}): {_money(totals['net_equity'])}.</p>"
        )
    content.append(
        f"<p>Loan principal as a percentage of total collateral value: {_percent(ledger['loan_to_value_pct'])}.</p>"
    )
    content.append(
        '<p class="meta">Advance percentage uses pledged amount divided by estimated value. Totals require complete values in the same currency. Valuations and lien priority are subject to verification.</p>'
    )
    return "".join(content)


def _costs(snapshot, calculation):
    currency = snapshot.get("currency") or "Currency unrecorded"
    loan_currency = calculation.get("loan_currency")
    heading = "Confirmed" if snapshot.get("costs_confirmed") else "Pending confirmation"
    content = [
        f"<p>Cost schedule: {heading}. Funding structure: {escape(_label(snapshot.get('funding_mode')) or 'Unknown')}.</p>"
    ]
    if calculation.get("status") == "needs_review":
        content.append("<p>One or more saved charges or funding assumptions require review.</p>")
    computed = {
        str(row["id"]): row for row in calculation.get("rows") or [] if row.get("id") is not None
    }
    rows = []
    for row in snapshot.get("rows") or []:
        amount = computed.get(str(row.get("id"))) or {}
        payer = _label(row.get("payer")) or "Unknown"
        recipient = row.get("recipient") or _label(row.get("recipient_role"))
        status = (
            "Excluded"
            if row.get("enabled") is False or amount.get("applies") is False
            else _label(amount.get("status"))
        )
        rows.append(
            [
                _cell(row.get("label") or _label(row.get("category")), _label(row.get("category"))),
                _cell(payer, f"To {recipient}" if recipient else None),
                _cell(
                    cost_formula(row, currency),
                    " / ".join(filter(None, (_label(row.get("settlement")), status))),
                ),
                _cell(_money(amount.get("closing_amount"))),
                _cell(_money(amount.get("total_amount"))),
            ]
        )
    content.append(f"<h2>Itemized costs ({escape(currency)})</h2>")
    content.append(
        _table(
            ("Item", "Payer / payee", "Calculation / treatment", "At closing", "Over term"), rows
        )
        if rows
        else "<p>This version records no cost items.</p>"
    )
    totals = calculation.get("closing_costs_by_payer") or {}
    if rows or totals:
        content.append(
            _table(
                ("Closing totals by payer", currency),
                [
                    [_cell(payer.capitalize()), _cell(_money(totals.get(payer)))]
                    for payer in ("borrower", "investor", "sponsor")
                ],
            )
        )
    content.append("<h2>Funding and proceeds</h2>")
    money_fields = (
        ("Gross loan principal", "gross_loan_amount"),
        ("Investor funding", "investor_funding_amount"),
        ("Minimum investor contribution", "minimum_investor_contribution"),
        ("Other funding required", "other_funding_required"),
        ("Borrower fees financed at closing", "borrower_financed_fees"),
        ("Borrower fees withheld at closing", "borrower_withheld_fees"),
        ("Borrower fees paid separately", "borrower_paid_separately"),
        ("Borrower net proceeds at funding", "net_client_cash"),
        ("Borrower cash after separately paid costs", "borrower_cash_after_separate_costs"),
    )
    content.append(
        _table(
            ("Funding summary", loan_currency or "Currency unrecorded"),
            [
                [_cell(label), _cell(_money(calculation.get(field)))]
                for label, field in money_fields
            ],
        )
    )
    content.append(
        '<p class="meta">Amounts reflect the saved financing proposal. Unknown identifies a missing amount or unresolved calculation.</p>'
    )
    return "".join(content)


def print_layout(
    kind, *, snapshot, calculation, version, term_kind, profile_id, business_name=None
):
    title = TITLES[kind]
    term_label = "Client terms" if term_kind == "application_term_sheet" else "Production terms"
    body = (
        _collateral(snapshot, calculation)
        if kind == "collateral_schedule"
        else _costs(snapshot, calculation)
    )
    business = f"<p><b>{_text(business_name)}</b></p>" if business_name else ""
    footer = f"{title} | {term_label} v{version}"
    page_css = f"""@page {{ size: Letter; margin: 0.55in; @bottom-left {{
        content: "{footer} | Page " counter(page) " of " counter(pages);
        font: 8pt sans-serif; color: #485b70; }} }}"""
    html = f"""<html><head><title>{escape(title)}</title><style>{CSS}{page_css}</style></head><body>
    <p class="brand">QUALIFIED COMMERCIAL</p><h1>{escape(title)}</h1>{business}
    <p class="meta">{term_label} v{version} &nbsp; / &nbsp; File {profile_id}</p>{body}</body></html>"""
    return {"html": html, "title": title, "footer": footer}


def print_documents(layouts):
    # Native PDF engines have process-level state. Keep concurrent web requests
    # isolated, with bounded runtime and no borrower information in arguments or files.
    result = subprocess.run(
        [sys.executable, "-m", "app.services.term_ledger_print"],
        cwd=Path(__file__).resolve().parents[2],
        input=json.dumps(layouts).encode(),
        capture_output=True,
        check=True,
        timeout=60,
    )
    with ZipFile(BytesIO(result.stdout)) as archive:
        documents = {kind: archive.read(kind) for kind in layouts}
    if any(not data.startswith(b"%PDF-") for data in documents.values()):
        raise RuntimeError("Terms schedule printer did not return a PDF")
    return documents
