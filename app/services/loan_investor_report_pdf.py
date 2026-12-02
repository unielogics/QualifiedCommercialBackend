"""Investor-shareable servicing statements built only from safe ledger snapshots."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab import __file__ as reportlab_file
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Image,
    LongTable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

INK = colors.HexColor("#163047")
MUTED = colors.HexColor("#526477")
GREEN = colors.HexColor("#08745D")
PALE = colors.HexColor("#F1F6F5")
LINE = colors.HexColor("#DCE4E9")
WIDTH = letter[0] - 84
_FONT_LOCK = Lock()
# The same QC mark used by the public website and Capital Partners portal.
LOGO_ASSET = Path(__file__).resolve().parents[1] / "assets" / "qc_logo.png"


def _fonts():
    with _FONT_LOCK:
        if "QCReport" not in pdfmetrics.getRegisteredFontNames():
            folder = Path(reportlab_file).parent / "fonts"
            pdfmetrics.registerFont(TTFont("QCReport", str(folder / "Vera.ttf")))
            pdfmetrics.registerFont(TTFont("QCReportBold", str(folder / "VeraBd.ttf")))
    return "QCReport", "QCReportBold"


def _text(value):
    raw = str(value if value is not None else "Not recorded")
    # Standardize punctuation and remove nonprinting controls before XML parsing.
    for old, new in (("\u2010", "-"), ("\u2011", "-"), ("\u2013", "-"),
                     ("\u2014", "-"), ("\u2212", "-"), ("\u00a0", " ")):
        raw = raw.replace(old, new)
    return escape("".join(char for char in raw if ord(char) >= 32 or char in "\n\t"))


def _label(value):
    return str(value).replace("_", " ").capitalize() if value else "Not recorded"


def _money(value, currency="USD", *, cents=True):
    if value is None:
        return "Not established"
    try:
        amount = Decimal(str(value)) / (100 if cents else 1)
        if not amount.is_finite():
            return "Not established"
    except (InvalidOperation, ValueError, TypeError):
        return "Not established"
    prefix = "$" if currency == "USD" else f"{currency} "
    return f"{'-' if amount < 0 else ''}{prefix}{abs(amount):,.2f}"


def _day(value):
    if not value:
        return "Not recorded"
    try:
        if isinstance(value, datetime):
            parsed = value.astimezone(ZoneInfo("America/New_York")).date()
        elif isinstance(value, date):
            parsed = value
        else:
            parsed = date.fromisoformat(str(value)[:10])
        return parsed.strftime("%b %d, %Y").replace(" 0", " ")
    except (ValueError, TypeError):
        return "Not recorded"


def _timestamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        parsed = parsed.astimezone(ZoneInfo("America/New_York"))
        return f"{_day(parsed)} at {parsed:%I:%M %p %Z}".replace(" at 0", " at ")
    except (ValueError, TypeError):
        return _day(value)


def _duration(days):
    return f"{days} day{'s' if abs(days) != 1 else ''}"


class _NumberedCanvas(canvas.Canvas):
    def __init__(self, *args, report_reference="", **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_pages = []
        self._report_reference = report_reference

    def showPage(self):  # noqa: N802 - ReportLab canvas API
        self._saved_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        for state in self._saved_pages:
            self.__dict__.update(state)
            self.setStrokeColor(LINE)
            self.line(42, 35, letter[0] - 42, 35)
            self.setFont("QCReport", 7)
            self.setFillColor(MUTED)
            self.drawString(42, 23, "Qualified Commercial | Confidential investor loan report")
            self.drawRightString(letter[0] - 42, 23, f"Page {self._pageNumber} of {len(self._saved_pages)}")
            if self._pageNumber > 1:
                self.drawImage(str(LOGO_ASSET), 42, letter[1] - 36, width=14, height=14, mask="auto")
                self.setFont("QCReportBold", 7.5)
                self.drawString(62, letter[1] - 29, "INVESTOR LOAN REPORT")
                self.setFont("QCReport", 7)
                self.drawRightString(letter[0] - 42, letter[1] - 29, self._report_reference)
            super().showPage()
        super().save()


def render_report(snapshot: dict) -> bytes:
    """Render every selected activity row and the complete current loan schedule."""
    body_font, bold_font = _fonts()
    base = getSampleStyleSheet()
    styles = {
        "body": ParagraphStyle("ReportBody", parent=base["BodyText"], fontName=body_font,
                               fontSize=8.4, leading=12, textColor=INK, spaceAfter=5, splitLongWords=True),
        "small": ParagraphStyle("ReportSmall", fontName=body_font, fontSize=7.2, leading=10,
                                textColor=MUTED, spaceAfter=4, splitLongWords=True),
        "title": ParagraphStyle("ReportTitle", fontName=bold_font, fontSize=23, leading=28,
                                textColor=INK, spaceAfter=9, keepWithNext=True),
        "loan": ParagraphStyle("ReportLoan", fontName=bold_font, fontSize=13, leading=17,
                               textColor=INK, spaceAfter=5, keepWithNext=True),
        "section": ParagraphStyle("ReportSection", fontName=bold_font, fontSize=12, leading=16,
                                  textColor=GREEN, spaceBefore=14, spaceAfter=7, keepWithNext=True),
        "cell": ParagraphStyle("ReportCell", fontName=body_font, fontSize=7.3, leading=10.3,
                               textColor=INK, splitLongWords=True),
        "header": ParagraphStyle("ReportHeader", fontName=bold_font, fontSize=7.1, leading=10,
                                 textColor=INK, splitLongWords=True),
        "metric_label": ParagraphStyle("MetricLabel", fontName=body_font, fontSize=7.6, leading=11, textColor=MUTED),
        "metric_value": ParagraphStyle("MetricValue", fontName=bold_font, fontSize=16, leading=22, textColor=INK),
    }
    right = ParagraphStyle("ReportNumber", parent=styles["cell"], alignment=TA_RIGHT)
    loan, ledger = snapshot["loan"], snapshot["ledger"]
    has_schedule = ledger.get("summary", {}).get("installment_count", len(ledger.get("installments") or [])) > 0
    period = snapshot["period"]
    summary = snapshot["period_summary"]
    currency = loan.get("currency") or "USD"
    money = lambda value: _money(value, currency)  # noqa: E731 - local display helper
    title = loan.get("business_name") or loan.get("borrower_name") or "Funded loan"
    reference = loan.get("closing_reference") or str(loan.get("id", ""))[:8]
    as_of = _day(loan.get("as_of") or ledger.get("as_of"))
    story = []

    def p(value, style="body"):
        return Paragraph(_text(value).replace("\n", "<br/>"), styles[style])

    def section(value):
        story.append(p(value, "section"))

    def table(headers, rows, widths, numeric=()):
        values = [[p(label, "header") for label in headers]]
        for row in rows:
            values.append([Paragraph(_text(cell).replace("\n", "<br/>"), right if i in numeric else styles["cell"])
                           for i, cell in enumerate(row)])
        grid = LongTable(values, colWidths=widths, repeatRows=1, hAlign="LEFT", splitByRow=1, splitInRow=1)
        grid.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), PALE),
            ("LINEBELOW", (0, 0), (-1, 0), 0.7, GREEN),
            ("LINEBELOW", (0, 1), (-1, -1), 0.35, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.append(grid)

    def metrics(items):
        cells = [[p(label, "metric_label"), p(value, "metric_value"), p(detail, "small")]
                 for label, value, detail in items]
        rows = [cells[i:i + 2] for i in range(0, len(cells), 2)]
        if len(rows[-1]) == 1:
            rows[-1].append("")
        grid = Table(rows, colWidths=[WIDTH / 2] * 2, hAlign="LEFT")
        grid.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), PALE),
            ("BOX", (0, 0), (-1, -1), 0.5, LINE),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 12),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("TOPPADDING", (0, 0), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.append(grid)

    brand = Table([[
        Image(str(LOGO_ASSET), width=34, height=34),
        Paragraph("QUALIFIED COMMERCIAL", ParagraphStyle("Brand", fontName=bold_font,
                  fontSize=10, leading=14, textColor=INK)),
    ]], colWidths=[44, WIDTH - 44], hAlign="LEFT")
    brand.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([
        brand, Spacer(1, 12),
        p("Investor loan report", "title"), p(title, "loan"),
        p(f"Loan reference: {reference} | Status: {_label(loan.get('status'))}", "body"),
        p(f"Activity period: {period['label']}\nGenerated {_timestamp(snapshot.get('generated_at'))} | Currency: {currency}", "small"),
        Spacer(1, 9),
    ])
    metrics([
        ("CURRENT OUTSTANDING PRINCIPAL", money(loan.get("outstanding_principal_cents")),
         "Awaiting principal allocation" if loan.get("outstanding_principal_cents") is None else f"Original principal {money(loan.get('original_principal_cents'))}"),
        ("NEXT SCHEDULED PAYMENT", money(loan.get("next_due_cents") if has_schedule else None),
         (f"Due {_day(loan.get('next_due_on'))}" if loan.get("next_due_on") else "No open installment") if has_schedule else "No contractual schedule recorded"),
        ("PAST-DUE PAYMENTS", money(loan.get("past_due_cents") if has_schedule else None),
         (f"{_duration(loan.get('days_past_due', 0))} past due" if loan.get("days_past_due") else "No recorded past-due payment") if has_schedule else "Payment schedule unavailable"),
        ("REMAINING SCHEDULED PAYMENTS", money(ledger.get("summary", {}).get("remaining_scheduled_cents") if has_schedule else None),
         "Scheduled payments are separate from outstanding principal"),
    ])
    story.append(p(f"Balances and installment states are current as of {as_of}. The activity date range does not reconstruct historical balances.", "small"))

    section("Loan at a glance")
    table(["Borrower / loan terms", "Recorded value", "Borrower / loan terms", "Recorded value"], [
        ("Borrower", loan.get("borrower_name") or title, "Original principal", money(loan.get("original_principal_cents"))),
        ("Creditor", loan.get("creditor_name") or "Not recorded", "Interest rate", f"{loan['rate_pct']}%" if loan.get("rate_pct") is not None else "Not established"),
        ("Closing date", _day(loan.get("closed_on")), "Maturity", _day(loan.get("maturity_date"))),
        ("Loan status", _label(loan.get("status")), "Refinanced on", _day(loan.get("refinanced_on"))),
    ], [100, 164, 100, 164])

    section("Financial activity in the selected period")
    table(["Activity measure", f"Amount ({currency})", "Interpretation"], [
        ("Settled payments - gross", money(summary.get("gross_settled_cash_cents")), "Dated manual receipts and currently settled ACH payments before their refunds"),
        ("Refunds allocated to those payments", money(summary.get("completed_refunds_cents")), "Completed refunds attached to the selected payments, regardless of refund date"),
        ("Cash credited - net", money(summary.get("net_cash_credited_cents")), "Current net credit on payments dated in this period; noncash credits excluded"),
        ("Noncash client credits", money(summary.get("noncash_credits_cents")), "Adjustments reducing scheduled amounts due; no cash received"),
        ("Completed refunds recorded in period", money(summary.get("refunds_recorded_cents")), "Refunds selected by their completion date; shown separately from payment-date totals"),
        ("Pending payment attempts", money(summary.get("pending_cents")), "Processing amounts are excluded from cash credited"),
        ("Returned payment attempts", money(summary.get("returned_cents")), "Returned amounts are excluded from cash credited"),
        ("Failed or cancelled attempts", money(summary.get("failed_cents")), "Failed and cancelled amounts are excluded from cash credited"),
    ], [174, 100, 254], numeric=(1,))
    story.append(p("Payment-date totals use each entry's recorded activity date and current posting state. They are not a historical cash-flow statement. Refund-date activity is listed separately below.", "small"))

    notes = snapshot.get("notes") or []
    attention = []
    if loan.get("past_due_cents", 0) > 0:
        attention.append(f"Past-due scheduled payments total {money(loan['past_due_cents'])}; the oldest open due date is {_duration(loan.get('days_past_due', 0))} past due.")
    if loan.get("outstanding_principal_cents") is None:
        attention.append("The outstanding principal balance is not established. Principal allocation needs to be completed before a reliable balance can be reported.")
    if loan.get("status") == "refinanced":
        attention.append("This facility was refinanced. Its recorded history remains here; the replacement loan is a separate facility.")
    if loan.get("status") == "needs_schedule":
        attention.append("The contractual repayment schedule has not been established.")
    for key, label in (("pending_cents", "Pending payment attempts"),
                       ("returned_cents", "Returned payment attempts"),
                       ("failed_cents", "Failed or cancelled payment attempts")):
        if summary.get(key, 0) > 0:
            attention.append(f"{label} in the selected period total {money(summary[key])} and are excluded from cash credited.")
    if loan.get("maturity_date"):
        try:
            days = (date.fromisoformat(str(loan["maturity_date"])[:10]) - date.fromisoformat(str(loan["as_of"])[:10])).days
            if days < 0 and loan.get("status") not in {"paid_in_full", "refinanced"}:
                attention.append(f"The recorded maturity date has passed by {_duration(abs(days))}.")
            elif 0 <= days <= 30 and loan.get("status") not in {"paid_in_full", "refinanced"}:
                attention.append(f"The loan reaches its recorded maturity date in {_duration(days)}.")
        except (ValueError, TypeError):
            pass
    if attention:
        section("Financial items to address")
        for note in attention:
            story.append(p(f"- {note}", "body"))

    history = snapshot.get("period_history") or []
    cash_history = [row for row in history if row.get("method") != "client_credit"]
    credits = [row for row in history if row.get("method") == "client_credit"]
    section("Payment activity")
    if cash_history:
        def payment_row(row):
            method = "Manual receipt" if row.get("method") == "manual" else "ACH"
            detail = row.get("reference")
            state = _label(row.get("status"))
            if row.get("refunded_cents"):
                state += f"\n{money(row['refunded_cents'])} refunded"
            return (_day(row.get("date")), method + (f"\n{detail}" if detail else ""),
                    money(row.get("amount_cents")), money(row.get("credited_cents")), state)
        table(["Activity date", "Method / reference", "Amount", "Cash credited", "Current state"],
              [payment_row(row) for row in cash_history], [76, 142, 92, 94, 124], numeric=(2, 3))
    else:
        story.append(p("No payment activity is recorded in the selected period."))

    section("Noncash credits and adjustments")
    if credits:
        table(["Effective date", "Credit amount", "Recorded reason"],
              [(_day(row.get("effective_on") or row.get("date")), money(row.get("amount_cents")),
                row.get("reason") or row.get("reference") or "Not recorded") for row in credits],
              [95, 105, 328], numeric=(1,))
    else:
        story.append(p("No noncash credits are recorded in the selected period."))

    section("Refund activity by completion date")
    refunds = snapshot.get("period_refunds") or []
    if refunds:
        table(["Completed on", "Amount", "Status"],
              [(_day(row.get("date")), money(row.get("amount_cents")), _label(row.get("status"))) for row in refunds],
              [150, 150, 228], numeric=(1,))
    else:
        story.append(p("No completed refunds with a recorded completion date fall in this period."))
    if summary.get("undated_refund_count"):
        story.append(p(f"{summary['undated_refund_count']} completed refund(s) have no completion date. The in-period refund total is not established; the known dated subtotal is {money(summary.get('known_refunds_recorded_cents'))}.", "small"))

    section("Fees and charges")
    table(["Late-fee activity in period", f"Amount ({currency})"], [
        ("Late fees assessed", money(summary.get("late_fees_assessed_cents"))),
        ("Late fees waived", money(summary.get("late_fees_waived_cents"))),
    ], [378, 150], numeric=(1,))
    late_fees = snapshot.get("period_late_fees") or []
    if late_fees:
        table(["Activity date", "Activity", "Amount", "Current state / reason"],
              [(_day(row.get("date")), _label(row.get("activity_type")), money(row.get("amount_cents")),
                _label(row.get("status")) + (f"\n{row['waiver_reason']}" if row.get("waiver_reason") else "")) for row in late_fees],
              [90, 83, 105, 250], numeric=(2,))
    charges = ledger.get("charges") or []
    if charges:
        story.extend([Spacer(1, 8), p("Recorded charges from the funded terms", "body")])
        def charge_row(row):
            value = row.get("value")
            formula = (f"{value}% of {_label(row.get('basis')).lower()}" if row.get("method") == "percent" and value is not None
                       else _money(value, currency, cents=False))
            return (row.get("label") or "Loan charge", _label(row.get("payer")), _label(row.get("timing")), formula)
        table(["Charge", "Paid by", "Timing", "Recorded terms"], [charge_row(row) for row in charges], [174, 86, 90, 178])
    else:
        story.append(p("No closing or recurring charge terms were recorded with this funded loan."))
    current_fees = ledger.get("late_fees") or []
    outstanding_fees = sum(row.get("amount_cents", 0) for row in current_fees if row.get("status") == "assessed")
    story.append(p(f"Currently assessed, unwaived late fees: {money(outstanding_fees)}. Assessed fees and charge terms do not establish that fees have been collected. Late fees are shown separately from scheduled payments and principal.", "small"))

    lifetime = ledger.get("summary") or {}
    section("Whole-loan totals as of the report date")
    table(["Servicing measure", f"Amount ({currency})"], [
        ("Contractual scheduled payments", money(lifetime.get("scheduled_cents") if has_schedule else None)),
        ("Cash credited to date - net of completed refunds", money(ledger.get("cash_received_cents"))),
        ("Noncash credits applied to date", money(ledger.get("noncash_credits_cents"))),
        ("Total payments and credits applied", money(lifetime.get("paid_cents") if has_schedule else None)),
        ("Remaining scheduled payments", money(lifetime.get("remaining_scheduled_cents") if has_schedule else None)),
        ("Remaining amounts settled by refinance", money(lifetime.get("refinanced_cents") if has_schedule else None)),
    ], [378, 150], numeric=(1,))
    story.append(p("This report describes the whole borrower's loan. Borrower receipts are not investor distributions. Individual ownership allocations, investor payouts, and realized investor returns are not calculated here.", "small"))

    if notes:
        section("Report basis")
        story.append(p("\n".join(f"- {note}" for note in notes), "small"))

    installments = ledger.get("installments") or []
    if installments:
        story.append(PageBreak())
        section("Appendix - complete repayment schedule")
        story.append(p(f"Current installment positions as of {as_of}. This appendix includes the complete recorded schedule, including dates outside the activity period. Scheduled principal is the contractual allocation; applied amounts may include noncash credits.", "small"))
        table(["#", "Due date", "Scheduled", "Scheduled principal", "Applied", "Remaining", "State"],
              [(row.get("sequence"), _day(row.get("due_date")), money(row.get("amount_cents")),
                money(row.get("principal_cents")), money(row.get("paid_cents")), money(row.get("remaining_cents")),
                _label(row.get("status")) + (f"\n{money(row['refinanced_cents'])} refinanced" if row.get("refinanced_cents") else "")) for row in installments],
              [36, 64, 78, 84, 78, 78, 110], numeric=(2, 3, 4, 5))
    else:
        section("Repayment schedule")
        story.append(p("No contractual repayment schedule is recorded. Missing schedule values are not assumed to be zero."))

    stream = BytesIO()
    document = SimpleDocTemplate(stream, pagesize=letter, leftMargin=42, rightMargin=42,
                                 topMargin=45, bottomMargin=47, title=f"Investor loan report - {title}",
                                 author="Qualified Commercial", subject="Loan servicing and payment activity")
    document.build(story, canvasmaker=lambda *args, **kwargs: _NumberedCanvas(*args, report_reference=str(reference), **kwargs))
    return stream.getvalue()
