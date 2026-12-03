"""Branded Coverage Plan PDF, rendered only from its immutable safe snapshot."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.graphics.shapes import Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    KeepTogether,
    LongTable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.services.coverage_plan_snapshot import number
from app.services.loan_investor_report_pdf import LOGO_ASSET, _fonts

INK = colors.HexColor("#0B2038")
TEAL = colors.HexColor("#0CAEA5")
MUTED = colors.HexColor("#53677A")
PALE = colors.HexColor("#F0F7F7")
LINE = colors.HexColor("#DBE5EB")
AMBER = colors.HexColor("#8B5B14")
WIDTH = letter[0] - 84


def _text(value):
    value = str(value if value is not None else "Not established")
    for old in ("\u2010", "\u2011", "\u2013", "\u2014", "\u2212"):
        value = value.replace(old, "-")
    return escape("".join(char for char in value if ord(char) >= 32 or char in "\n\t"))


def _money(value, currency="USD"):
    value = number(value)
    if value is None:
        return "Not established"
    prefix = "$" if currency == "USD" else f"{currency} " if currency else ""
    return f"{'-' if value < 0 else ''}{prefix}{abs(value):,.2f}" + (" (currency unconfirmed)" if not currency and value else "")


def _ratio(value):
    value = number(value)
    return f"{value:.2f}x" if value is not None else "Not established"


def _phase_payment(row, currency):
    count = row.get("payment_count")
    count_label = f"{count} payments" if count is not None else "payment count not established"
    low, high = number(row.get("payment_min")), number(row.get("payment_max"))
    if low is not None and high is not None and low != high:
        return f"{_money(low, currency)} - {_money(high, currency)} per payment\n({count_label})"
    return f"{_money(row.get('payment'), currency)} per payment\n({count_label})"


def _day(value):
    if not value:
        return "Not recorded"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(ZoneInfo("America/New_York"))
        return parsed.strftime("%b %d, %Y")
    except ValueError:
        return str(value)[:40]


def _payoff_cell(row):
    quote = row.get("payoff_quote") or {}
    lines = [_money(row.get("payoff"), row.get("currency"))]
    label = {"manual": "Staff-entered quote", "pdf": "PDF-backed quote", "legacy_document": "Recorded document quote"}.get(quote.get("kind"))
    if label:
        lines.append(label)
    if quote.get("quoted_on"):
        lines.append(f"As of {_day(quote['quoted_on'])}")
    if quote.get("good_through"):
        lines.append(f"Good through {_day(quote['good_through'])}")
    return "\n".join(lines)


class _Pages(canvas.Canvas):
    def __init__(self, *args, snapshot, **kwargs):
        super().__init__(*args, **kwargs)
        self._states = []
        self._snapshot = snapshot

    def showPage(self):  # noqa: N802
        self._states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        count = len(self._states)
        for state in self._states:
            self.__dict__.update(state)
            package = self._snapshot.get("package") or {}
            version = f"Version {package['version']}" if package.get("version") is not None else "Saved illustration"
            self.setFillColor(INK)
            self.rect(0, letter[1] - 76, letter[0], 76, fill=1, stroke=0)
            self.drawImage(str(LOGO_ASSET), 42, letter[1] - 61, 38, 38, mask="auto")
            self.setFillColor(colors.white)
            self.setFont("QCReportBold", 12)
            self.drawString(91, letter[1] - 36, "QUALIFIED COMMERCIAL")
            self.setFillColor(colors.HexColor("#5FDDD3"))
            self.setFont("QCReport", 9)
            self.drawString(91, letter[1] - 53, "COVERAGE PLAN  |  CLIENT ILLUSTRATION")
            self.setFillColor(colors.white)
            self.setFont("QCReport", 8)
            self.drawRightString(letter[0] - 42, letter[1] - 35, version)
            self.drawRightString(letter[0] - 42, letter[1] - 51, _day(package.get("created_at") or self._snapshot.get("generated_at")))
            self.setStrokeColor(LINE)
            self.line(42, 39, letter[0] - 42, 39)
            self.setFont("QCReport", 7)
            self.setFillColor(MUTED)
            self.drawString(42, 26, "Confidential | Illustration only - not a financing commitment")
            self.drawRightString(letter[0] - 42, 26, f"Page {self._pageNumber} of {count}")
            super().showPage()
        super().save()


def _bars(monthly, *, compact=False):
    drawing = Drawing(WIDTH, 82 if compact else 102)
    values = [number(monthly.get("before")), number(monthly.get("after"))]
    if any(value is None for value in values):
        drawing.add(String(12, 65, "Complete comparable payments are needed for a relief chart.", fontName="QCReport", fontSize=9, fillColor=MUTED))
        return drawing
    maximum = max(*values, 1)
    after_color = MUTED if not monthly.get("complete") else TEAL if values[1] <= values[0] else AMBER
    positions = (50, 10) if compact else (66, 21)
    bar_height = 24 if compact else 28
    for label, value, y, color in (("Today", values[0], positions[0], INK), ("With the plan", values[1], positions[1], after_color)):
        drawing.add(String(0, y + 10, label, fontName="QCReportBold", fontSize=9, fillColor=INK))
        drawing.add(Rect(98, y, 286, bar_height, fillColor=PALE, strokeColor=None))
        drawing.add(Rect(98, y, 286 * value / maximum, bar_height, fillColor=color, strokeColor=None))
        drawing.add(String(397, y + 9, _money(value, monthly.get("currency")), fontName="QCReportBold", fontSize=10, fillColor=INK))
    return drawing


def render_coverage_plan_pdf(snapshot: dict) -> bytes:
    """No financial reevaluation or live reads occur while downloading a version."""
    body_font, bold_font = _fonts()
    styles = {
        "body": ParagraphStyle("CoverageBody", fontName=body_font, fontSize=9, leading=13, textColor=INK, spaceAfter=6),
        "small": ParagraphStyle("CoverageSmall", fontName=body_font, fontSize=7.6, leading=10.5, textColor=MUTED, spaceAfter=5),
        "small_right": ParagraphStyle("CoverageSmallRight", fontName=body_font, fontSize=7.6, leading=10.5, textColor=MUTED, spaceAfter=5, alignment=TA_RIGHT),
        "title": ParagraphStyle("CoverageTitle", fontName=bold_font, fontSize=25, leading=29, textColor=INK, spaceAfter=9),
        "h1": ParagraphStyle("CoverageH1", fontName=bold_font, fontSize=18, leading=23, textColor=INK, spaceAfter=10, keepWithNext=True),
        "h2": ParagraphStyle("CoverageH2", fontName=bold_font, fontSize=11, leading=15, textColor=INK, spaceBefore=11, spaceAfter=7, keepWithNext=True),
        "metric": ParagraphStyle("CoverageMetric", fontName=bold_font, fontSize=17, leading=21, textColor=INK),
        "warn": ParagraphStyle("CoverageWarning", fontName=body_font, fontSize=8.4, leading=12, textColor=AMBER, spaceAfter=6),
    }

    def p(value, style="body"):
        return Paragraph(_text(value).replace("\n", "<br/>"), styles[style])

    def table(head, rows, widths, *, numeric=None):
        numeric = tuple(range(1, len(head))) if numeric is None else numeric
        data = [[p(value, "small_right" if index in numeric else "small") for index, value in enumerate(head)]] + [[p(value, "small_right" if index in numeric else "small") for index, value in enumerate(row)] for row in rows]
        result = LongTable(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
        commands = [("BACKGROUND", (0, 0), (-1, 0), PALE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, 0), .7, LINE), ("LINEBELOW", (0, 1), (-1, -1), .4, LINE),
            ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        for column in numeric:
            commands.append(("ALIGN", (column, 0), (column, -1), "RIGHT"))
        result.setStyle(TableStyle(commands))
        return result

    monthly, balances = snapshot.get("monthly") or {}, snapshot.get("balances") or {}
    coverage, loan = snapshot.get("coverage") or {}, snapshot.get("loan") or {}
    currency = monthly.get("currency")
    loan_currency = loan.get("currency") or "USD"
    plan = snapshot.get("plan") or {}
    before, after = coverage.get("before") or {}, coverage.get("after") or {}
    comparison = coverage.get("comparison") or {}
    story = [p(snapshot.get("business_name") or "Business coverage plan", "small"),
        p(snapshot.get("title") or "Coverage Plan", "title"),
        p("Your current responsibilities and the proposed path forward."),
        p(f"Saved plan: {_day(plan.get('saved_at'))} | Financial snapshot: {_day(snapshot.get('generated_at'))}", "small")]
    if snapshot.get("status") != "complete":
        story += [p("Conditional illustration - items need confirmation", "h2"),
                  p("Some inputs or source reviews remain incomplete. Unavailable figures are not zero, and this report does not establish approval or final closing amounts.", "warn")]
    story += [p("Monthly responsibility", "h2"), _bars(monthly),
              p(monthly.get("basis"), "small")]
    percentage = number(monthly.get("relief_pct"))
    if percentage is not None:
        story.append(p(f"{abs(percentage):.1f}% {'lower' if percentage >= 0 else 'higher'} monthly responsibility in the regular repayment phase.", "small"))
    cards = []
    relief = number(monthly.get("relief"))
    for label, value in ((("Monthly payment increase", abs(relief)) if relief is not None and relief < 0 else ("Monthly relief", relief)), ("Saved stated balance", balances.get("before")),
                         ("Illustrative balance after", balances.get("after"))):
        cards.append([p(label, "small"), p(_money(value, currency), "metric")])
    card = Table([cards], colWidths=[WIDTH / 3] * 3)
    card.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), PALE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                             ("BOX", (0, 0), (-1, -1), .5, LINE), ("TOPPADDING", (0, 0), (-1, -1), 12), ("BOTTOMPADDING", (0, 0), (-1, -1), 12)]))
    story += [Spacer(1, 8), card, p("How the monthly payment changes", "h2"),
        table(["Current total", "Less payments removed", "Plus replacement loan", "Plus new recurring costs", "Total with plan"],
              [[_money(monthly.get(key), currency) for key in ("before", "removed", "new_loan", "other", "after")]], [WIDTH / 5] * 5, numeric=tuple(range(5))),
        p(f"Retained responsibilities: {_money(monthly.get('retained'), currency)} per month. New recurring costs are an annual-window monthly equivalent; regular loan payments are shown separately from balloons.", "small")]
    final_summary = [p(f"Annualized run-rate relief: {_money(monthly.get('annualized_run_rate_relief'), currency)}. This is not first-year or cumulative savings; debts may mature and payments may change.", "small")]
    if comparison.get("has_nonpositive_earnings"):
        final_summary.append(p("Operating earnings remain zero or negative. Payment relief can reduce a funding shortfall without making the business profitable. Review the separate signed coverage figures.", "warn"))
    story.append(KeepTogether(final_summary))
    story += [PageBreak(), p("The obligations in this plan", "h1"), p("Selected debts are shown as proposed payoffs. They remain due until paid and released.")]
    obligations = snapshot.get("obligations") or {}
    for key, label in (("retired", "Selected to be paid off"), ("retained", "Remaining responsibilities")):
        story.append(p(label, "h2"))
        rows = obligations.get(key) or []
        if rows:
            story.append(table(["Obligation / stated date", "Stated balance", "Monthly", "Recorded payoff"],
                [[f"{row.get('lender')}\n{_day(row.get('balance_as_of'))}" + ("\nExcluded from DSCR" if not row.get("count_in_dscr") else ""),
                  _money(row.get("balance"), row.get("currency")), _money(row.get("monthly"), row.get("currency")), _payoff_cell(row)] for row in rows],
                [184, 118, 108, 118]))
        else:
            story.append(p("No obligations in this group.", "small"))
    annualized = number(coverage.get("months_covered")) is not None and coverage["months_covered"] < 12
    ebitda_label = "Annualized source EBITDA" if annualized else "Historical annual EBITDA"
    story += [p("Balances and payoff funding", "h2"), table(["Saved balance view", "Amount"],
        [["Total stated balance", _money(balances.get("before"), currency)], ["Stated balances selected for retirement", _money(balances.get("retired"), currency)],
         ["Recorded payoff amounts", _money(balances.get("payoffs"), currency)], ["Retained stated balances", _money(balances.get("retained"), currency)],
         ["New gross principal", _money(balances.get("new_principal"), currency)], ["Illustrative balance after replacement", _money(balances.get("after"), currency)]], [WIDTH - 150, 150]),
        p(balances.get("basis"), "small"), p("A payoff quote can differ from a stated balance. Net closing cash is not calculated as principal minus payoffs; fees, reserves and other closing allocations must also be reconciled.", "small"),
        PageBreak(), p("Coverage and repayment structure", "h1"),
        p(f"Historical earnings basis: {coverage.get('earnings_label') or 'Not established'} | Period: {coverage.get('period') or 'Not recorded'}", "small"),
        p(f"Source covers {coverage.get('months_covered') or 'an unconfirmed number of'} months. Annualization factor: {coverage.get('annualization_factor') if coverage.get('annualization_factor') is not None else 'not established'}. Partial-period annualized figures are run-rate illustrations, not a filed full-year result or seasonal forecast.", "small"),
        table(["Annual coverage", "Before", "With the plan"],
            [[ebitda_label, _money(coverage.get("ebitda_annual"), coverage.get("currency")), "Source figure unchanged"],
             ["Coverage earnings", _money(before.get("income_annual"), coverage.get("currency")), _money(after.get("income_annual"), coverage.get("after_currency"))],
             ["Annual coverage debt service", _money(before.get("debt_service_annual"), currency), _money(after.get("debt_service_annual"), loan_currency)],
             ["DSCR", _ratio(before.get("dscr")), _ratio(after.get("dscr"))],
             ["Annual funding shortfall", _money(before.get("cash_shortfall_annual"), currency), _money(after.get("cash_shortfall_annual"), loan_currency)]], [228, 150, 150]),
        p(coverage.get("debt_service_basis"), "small"), p("With-plan earnings are illustrative and may include separate operating assumptions. Loan proceeds and payoff cash never increase historical EBITDA.", "small")]
    if comparison.get("note"):
        story.append(p(comparison["note"], "warn"))
    if comparison.get("has_nonpositive_earnings"):
        story += [p("Annual coverage shortfall", "h2"), _bars({
            "before": before.get("cash_shortfall_annual"), "after": after.get("cash_shortfall_annual"),
            "currency": currency, "complete": before.get("cash_shortfall_annual") is not None and after.get("cash_shortfall_annual") is not None}, compact=True),
            p("Shortfall = annual coverage debt service minus annual coverage earnings, floored at zero. This annual coverage window is not a dated first-year cash forecast.", "small")]
    terms = loan.get("terms") or {}
    story += [p("The proposed replacement loan", "h2"),
        p("Review monthly relief alongside the repayment term, total scheduled cost and the cash needed for balloons."),
        table(["Terms", "Saved illustration"],
        [["Gross principal", _money(terms.get("amount"), loan_currency)], ["Rate / term", f"{terms.get('rate_pct') if terms.get('rate_pct') is not None else 'Unknown'}% / {terms.get('term_months') or 'Unknown'} months"],
         ["Repayment structure", str(terms.get("structure") or "Not established").replace("_", " ")],
         ["Payment cadence", f"{terms.get('payments_per_year') or 'Unknown'} payments per year; actual per-payment amounts are shown below"],
         ["Expected funding / maturity", f"{_day(terms.get('expected_funding_date'))} / {_day(terms.get('maturity_date'))}"],
         ["Maturity balloon / residual", _money(loan.get("maturity_balloon"), loan_currency)],
         ["Total scheduled loan interest", _money(terms.get("total_interest"), loan_currency)],
         ["Total scheduled repayment cash", _money(terms.get("total_paid"), loan_currency)]], [228, 300]),
        p("These loan-only totals describe scheduled principal and interest, including the saved balloon convention. Separate borrower costs, retained debts and closing allocations are not added to these totals.", "small")]
    phases = loan.get("phases") or []
    if phases:
        story += [p("Payment phases - do not extend interest-only relief through the full term", "h2"),
            table(["Phase / loan months", "Actual per payment", "Illustrated monthly", "Illustrated total"],
                [[f"{str(row.get('phase') or '').replace('_', ' ')} / {row.get('start_month')} - {row.get('end_month')}",
                  _phase_payment(row, loan_currency),
                  _money(row.get("monthly_equivalent"), loan_currency), _money(row.get("total_monthly_responsibility"), currency)] for row in phases], [154, 132, 121, 121])]
    if loan.get("balloons"):
        story += [p("Separate balloon cash obligations", "h2"), table(["Loan month", "Scheduled balloon", "Maturity residual", "Total cash payment"],
            [[row.get("month"), _money(row.get("scheduled_balloon"), loan_currency), _money(row.get("maturity_balloon"), loan_currency), _money(row.get("cash_payment"), loan_currency)] for row in loan["balloons"]], [90, 146, 146, 146])]
    story += [Spacer(1, 12), p("Sources, confirmations and next steps", "h1"),
        p("This document keeps the saved financial snapshot. Later edits to a plan or a source do not rewrite this version."),
        p("Financial sources", "h2")]
    sources = snapshot.get("sources") or []
    if sources:
        story.append(table(["Source / business", "Reporting period", "Currency / status"],
            [[f"{row.get('file_name') or 'Financial source'}\n{row.get('entity') or 'Business identity unconfirmed'}",
              f"{row.get('period_start') or 'Unknown'} - {row.get('period_end') or 'Unknown'}",
              f"{row.get('currency') or 'Unconfirmed'} / {'accepted' if row.get('accepted') else 'needs review'}"] for row in sources], [228, 170, 130], numeric=()))
    else:
        story.append(p("No current source references were established.", "warn"))
    story += [p("Review these items before proceeding", "h2")]
    if snapshot.get("warnings"):
        story += [p(item.get("message"), "warn") for item in snapshot["warnings"] if item.get("code") != "coverage_interpretation"]
    else:
        story.append(p("No incomplete-input warning was recorded. Final underwriting, payoff confirmation and closing review are still required."))
    story += [p("What this plan means", "h2")]
    story += [p(value, "small") for value in snapshot.get("disclosures") or []]
    stream = BytesIO()
    document = SimpleDocTemplate(stream, pagesize=letter, rightMargin=42, leftMargin=42,
                                 topMargin=98, bottomMargin=54, title=str(snapshot.get("title") or "Coverage Plan"),
                                 author="Qualified Commercial")
    document.build(story, canvasmaker=lambda *args, **kwargs: _Pages(*args, snapshot=snapshot, **kwargs))
    return stream.getvalue()
