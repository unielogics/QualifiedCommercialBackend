"""Print-ready accountant briefs with embedded QC vector identity."""

from __future__ import annotations

import math
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import fitz
from pydantic import ValidationError

from app.schemas.settings import BlueprintBrandingSettings

NAVY = (0.043, 0.114, 0.227)
TEAL = (0.055, 0.38, 0.36)
INK = (0.12, 0.16, 0.20)
MUTED = (0.39, 0.43, 0.46)
LINE = (0.83, 0.86, 0.85)
GOLD = (0.63, 0.52, 0.34)
# Increment for any personalized PDF template, layout or copy release.
PDF_TEMPLATE_VERSION = 3

DEFAULT_BRANDING = BlueprintBrandingSettings().model_dump(mode="json")


def public_branding(raw: object) -> dict:
    """Project current support details even when a queued job holds an older snapshot."""
    try:
        brand = BlueprintBrandingSettings.model_validate(raw or {})
    except ValidationError:
        return DEFAULT_BRANDING.copy()
    return brand.model_dump(mode="json")


def money(value):
    return (
        f"${value:,.0f}"
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else "Pending"
    )


@lru_cache(maxsize=1)
def _logo_pdf():
    artwork = (Path(__file__).resolve().parents[1] / "assets/qc-icon.svg").read_text(
        encoding="utf-8"
    )
    # MuPDF's SVG importer does not preserve gradients. Use the actual brand
    # paths with their approved solid colors so the C remains visible in print.
    artwork = artwork.replace("url(#bg)", "#0B1D3A").replace("url(#teal)", "#21D3C7")
    svg = fitz.open(stream=artwork.encode("utf-8"), filetype="svg")
    pdf = svg.convert_to_pdf()
    svg.close()
    return pdf


class Brief:
    def __init__(self, locale="en", branding=None, date="", reference=""):
        self.es = locale == "es"
        self.brand = public_branding(branding)
        self.date = date
        self.reference = reference
        self.doc = fitz.open()
        self.logo = fitz.open(stream=_logo_pdf(), filetype="pdf")
        self.page = None
        self.y = 0
        self.new_page()

    def t(self, en, es):
        return es if self.es else en

    def new_page(self):
        self.page = self.doc.new_page(width=612, height=792)
        self.page.show_pdf_page(fitz.Rect(44, 30, 80, 66), self.logo, 0)
        self.page.insert_text(
            (91, 44), "QUALIFIED COMMERCIAL", fontsize=10, fontname="hebo", color=NAVY
        )
        self.page.insert_text(
            (91, 59),
            self.t("CAPITAL PLANNING | PRIVATE CLIENT BRIEF", "PLAN DE CAPITAL | INFORME PRIVADO"),
            fontsize=6.8,
            color=MUTED,
        )
        phone = self.brand["support_phone"]
        phone_line = (self.t("Phone ", "Teléfono ") + phone) if phone else ""
        contact = [
            phone_line,
            self.brand.get("support_email"),
            self.brand.get("address_line1"),
            self.brand.get("address_line2"),
        ]
        for index, text in enumerate(filter(None, contact)):
            self.page.insert_textbox(
                fitz.Rect(345, 27 + index * 10, 568, 40 + index * 10),
                str(text),
                fontsize=7.2,
                color=MUTED,
                align=2,
            )
        self.page.draw_line((44, 83), (568, 83), color=NAVY, width=0.65)
        self.page.draw_line((44, 727), (568, 727), color=LINE, width=0.5)
        self.page.insert_text(
            (44, 744),
            str(self.brand["company_name"])
            + " | "
            + self.t("Private & confidential", "Privado y confidencial"),
            fontsize=7,
            color=MUTED,
        )
        self.page.insert_textbox(
            fitz.Rect(360, 736, 568, 750),
            f"{self.date}    {self.reference}    {len(self.doc):02d}",
            fontsize=7,
            color=MUTED,
            align=2,
        )
        self.page.insert_text(
            (44, 756),
            " | ".join(filter(None, [phone_line, self.brand.get("support_email")])),
            fontsize=7,
            color=MUTED,
        )
        self.y = 112

    def ensure(self, height):
        if self.y + height > 707:
            self.new_page()

    def lines(self, text, size, font):
        lines = []
        for paragraph in str(text or "").replace("–", "-").replace("—", "-").replace(
            "’", "'"
        ).splitlines() or [""]:
            words = []
            for word in paragraph.split():
                chunk = ""
                for char in word:
                    if fitz.get_text_length(chunk + char, fontname=font, fontsize=size) > 500:
                        words.append(chunk)
                        chunk = char
                    else:
                        chunk += char
                words.append(chunk)
            line = ""
            for word in words:
                candidate = f"{line} {word}".strip()
                if fitz.get_text_length(candidate, fontname=font, fontsize=size) > 500 and line:
                    lines.append(line)
                    line = word
                else:
                    line = candidate
            lines.append(line)
        return lines

    def text(self, text, size=9.4, bold=False, color=INK, gap=9, serif=False):
        font = "tibo" if serif and bold else "tiro" if serif else "hebo" if bold else "helv"
        if size >= 20:
            self.y += 20
        lines = self.lines(text, size, font)
        for line in lines:
            self.ensure(size * 1.45)
            self.page.insert_text((44, self.y), line, fontsize=size, fontname=font, color=color)
            self.y += size * 1.45
        self.y += gap

    def section(self, number, title):
        self.ensure(70)
        self.y += 9
        self.page.insert_text(
            (44, self.y), f"{number:02d}", fontsize=8, fontname="hebo", color=GOLD
        )
        self.page.insert_text((68, self.y), title, fontsize=12, fontname="hebo", color=NAVY)
        self.y += 10
        self.page.draw_line((44, self.y), (568, self.y), color=LINE, width=0.45)
        self.y += 20

    def row(self, label, value):
        self.ensure(27)
        self.page.insert_text((44, self.y), label, fontsize=9, color=MUTED)
        x = 565 - fitz.get_text_length(value, fontname="hebo", fontsize=10)
        self.page.insert_text((max(300, x), self.y), value, fontsize=10, fontname="hebo", color=INK)
        self.y += 22

    def bullets(self, items):
        for item in items:
            self.text("- " + str(item), gap=6)

    def finish(self):
        payload = self.doc.tobytes(garbage=4, deflate=True)
        self.logo.close()
        self.doc.close()
        return payload


def _dos_donts(brief, number, *, bank_only=False):
    brief.section(number, brief.t("Do's and don'ts", "Qué hacer y qué evitar"))
    brief.text(brief.t("DO", "QUÉ HACER"), 8, True, TEAL, gap=6)
    brief.bullets(
        [
            brief.t(
                "Keep complete bank statements and supporting deposit records for the selected account and period." if bank_only else "Keep complete returns, schedules and supporting records for the same business and period.",
                "Conserve estados bancarios completos y comprobantes de depósitos de la cuenta y período seleccionados." if bank_only else "Conserve declaraciones, anexos y comprobantes completos del mismo negocio y período.",
            ),
            brief.t(
                "Reconcile sales, deposits and existing loan/MCA payments before reviewing capacity.",
                "Concilie ventas, depósitos y pagos de préstamos o MCA antes de revisar su capacidad.",
            ),
            brief.t(
                "Review deposit exclusions and the selected bank checks with your accountant or funding team." if bank_only else "Ask your accountant to substantiate candidate adjustments and supportable future earnings.",
                "Revise las exclusiones de depósitos y las verificaciones bancarias con su contador o equipo financiero." if bank_only else "Pida a su contador que respalde los posibles ajustes y las ganancias futuras justificables.",
            ),
        ]
    )
    brief.text(brief.t("DON'T", "QUÉ EVITAR"), 8, True, TEAL, gap=6)
    brief.bullets(
        [
            brief.t(
                "Don't count transfers, owner contributions or new loan proceeds as business sales.",
                "No cuente transferencias, aportes del propietario ni nuevos préstamos como ventas.",
            ),
            brief.t(
                "Don't assume every deduction is a lender-accepted add-back or omit existing debt.",
                "No suponga que toda deducción es un ajuste aceptado ni omita deudas existentes.",
            ),
            brief.t(
                "Don't change historical facts to match a target, or treat a projection as a filed return or approval.",
                "No cambie hechos históricos para alcanzar un objetivo ni trate una proyección como declaración presentada o aprobación.",
            ),
        ]
    )


PALE = (0.94, 0.965, 0.96)
MINT = (0.88, 0.94, 0.92)
ROSE = (0.985, 0.94, 0.935)
WHITE = (1, 1, 1)


def _numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Editorial:
    """Editorial page system matching the supplied Funding Blueprint playbook."""

    def __init__(self, locale, branding, date, reference):
        self.es = locale == "es"
        self.brand = public_branding(branding)
        self.date, self.reference = date, reference
        self.doc = fitz.open()
        self.logo = fitz.open(stream=_logo_pdf(), filetype="pdf")
        self.page, self.y, self.title = None, 0, ""
        base = Path(__file__).resolve().parents[1] / "assets" / "fonts"
        self.face_files = {key: base / name for key, name in (
            ("body", "NotoSans-Regular.ttf"), ("bold", "NotoSans-Bold.ttf"),
            ("serif", "NotoSerifDisplay-Regular.ttf"))}
        self.faces = {key: fitz.Font(fontfile=str(path)) if path.is_file() else fitz.Font(fontname={
            "body": "helv", "bold": "hebo", "serif": "tiro"}[key]) for key, path in self.face_files.items()}
        self.font_names = {key: "QC" + key if path.is_file() else {
            "body": "helv", "bold": "hebo", "serif": "tiro"}[key] for key, path in self.face_files.items()}

    def t(self, en, es):
        return es if self.es else en

    def wrap(self, text, width, size, face="body"):
        text = str(text or "").replace("—", "-").replace("–", "-").replace("’", "'")
        lines = []
        for paragraph in text.splitlines() or [""]:
            line = ""
            for word in paragraph.split():
                if self.faces[face].text_length(word, fontsize=size) > width:
                    chunks, chunk = [], ""
                    for char in word:
                        if self.faces[face].text_length(chunk + char, fontsize=size) > width:
                            chunks.append(chunk)
                            chunk = char
                        else:
                            chunk += char
                    words = chunks + [chunk]
                else:
                    words = [word]
                for part in words:
                    candidate = (line + " " + part).strip()
                    if line and self.faces[face].text_length(candidate, fontsize=size) > width:
                        lines.append(line)
                        line = part
                    else:
                        line = candidate
            lines.append(line)
        return lines

    def draw(self, text, x, y, width=524, size=9.2, face="body", color=INK, leading=1.4):
        lines = self.wrap(text, width, size, face)
        for index, line in enumerate(lines):
            self.page.insert_text((x, y + size + index * size * leading), line,
                                  fontsize=size, fontname=self.font_names[face], color=color)
        return len(lines) * size * leading

    def new_page(self, title="", kicker="", subtitle="", *, cover=False):
        self.page = self.doc.new_page(width=612, height=792)
        for key, path in self.face_files.items():
            if path.is_file():
                self.page.insert_font(fontname=self.font_names[key], fontfile=str(path))
        self.page.show_pdf_page(fitz.Rect(44, 28, 74, 58), self.logo, 0)
        self.draw("QUALIFIED COMMERCIAL", 84, 29, 260, 8.8, "bold", NAVY)
        self.draw(self.t("BUSINESS FINANCING READINESS", "PREPARACIÓN FINANCIERA EMPRESARIAL"), 84, 43, 300, 6.3, color=MUTED)
        if not cover:
            self.draw(self.t("FUNDING BLUEPRINT", "PLAN DE FINANCIAMIENTO"), 390, 34, 178, 7.1, color=MUTED)
            self.page.draw_line((44, 70), (568, 70), color=LINE, width=0.6)
            self.draw(kicker.upper(), 44, 88, size=7.8, face="bold", color=TEAL)
            self.y = 108 + self.draw(title, 44, 108, size=25, face="serif", color=NAVY, leading=1.13)
            if subtitle:
                self.y += 9
                self.y += self.draw(subtitle, 44, self.y, size=9.1, color=MUTED)
            self.y += 21
        else:
            self.y = 116
        self.title = title

    def ensure(self, height):
        if self.y + height > 700:
            self.new_page(self.title, self.t("CONTINUED", "CONTINUACIÓN"))

    def paragraph(self, text, *, size=9.2, face="body", color=INK, gap=10):
        height = len(self.wrap(text, 524, size, face)) * size * 1.4
        self.ensure(height + gap)
        self.y += self.draw(text, 44, self.y, size=size, face=face, color=color) + gap

    def label(self, text):
        self.paragraph(str(text).upper(), size=8, face="bold", color=TEAL, gap=9)

    def callout(self, title, text, *, fill=PALE):
        height = 36 + len(self.wrap(text, 492, 9)) * 12.6
        self.ensure(height + 14)
        self.page.draw_rect(fitz.Rect(44, self.y, 568, self.y + height), color=None, fill=fill)
        self.draw(title, 59, self.y + 12, 494, 9, "bold", TEAL)
        self.draw(text, 59, self.y + 30, 494, 9)
        self.y += height + 16

    def cards(self, items):
        gap = 10
        width = (524 - gap * (len(items) - 1)) / len(items)
        self.ensure(88)
        for index, (label, value, note) in enumerate(items):
            x = 44 + index * (width + gap)
            self.page.draw_rect(fitz.Rect(x, self.y, x + width, self.y + 77), color=None, fill=PALE)
            self.draw(label.upper(), x + 12, self.y + 10, width - 24, 6.8, "bold", TEAL)
            value_size = 20
            while value_size > 10 and len(self.wrap(value, width - 24, value_size, "serif")) > 1:
                value_size -= 1
            self.draw(value, x + 12, self.y + 27, width - 24, value_size, "serif", NAVY)
            self.draw(note, x + 12, self.y + 58, width - 24, 6.7, color=MUTED)
        self.y += 94

    def table(self, headers, rows, widths, *, row_min=32):
        def header():
            self.ensure(66)
            self.page.draw_rect(fitz.Rect(44, self.y, 568, self.y + 38), color=None, fill=NAVY)
            x = 44
            for text, width in zip(headers, widths, strict=True):
                self.draw(str(text).upper(), x + 10, self.y + 9, width - 20, 7, "bold", WHITE, 1.25)
                x += width
            self.y += 38
        header()
        for index, cells in enumerate(rows):
            sizes = [8.7 if n != len(cells) - 1 else 8.0 for n in range(len(cells))]
            height = max(row_min, max(len(self.wrap(cell, width - 20, size)) * size * 1.35 + 17
                         for cell, width, size in zip(cells, widths, sizes, strict=True)))
            if self.y + height > 696:
                self.new_page(self.title, self.t("CONTINUED", "CONTINUACIÓN"))
                header()
            self.page.draw_rect(fitz.Rect(44, self.y, 568, self.y + height), color=None, fill=PALE if index % 2 == 0 else WHITE)
            x = 44
            for cell, width, size in zip(cells, widths, sizes, strict=True):
                self.draw(cell, x + 10, self.y + 8, width - 20, size)
                x += width
            self.y += height
        self.y += 16

    def bars(self, title, items, note=""):
        valid = [(label, value, color) for label, value, color in items if _numeric(value) and value >= 0]
        if not valid or max(value for _, value, _ in valid) <= 0:
            return
        self.ensure(45 + len(valid) * 37 + 50)
        self.label(title)
        scale = max(value for _, value, _ in valid)
        for label, value, color in valid:
            self.draw(label, 44, self.y + 1, 145, 8.5, "bold", NAVY)
            self.page.draw_rect(fitz.Rect(200, self.y, 200 + 250 * value / scale, self.y + 19), color=None, fill=color)
            self.draw(money(value), 462, self.y + 2, 106, 8.8, "bold", NAVY)
            self.y += 34
        if note:
            self.paragraph(note, size=8, color=MUTED, gap=15)

    def finish(self, *, sample=False):
        total = len(self.doc)
        phone = self.brand["support_phone"]
        text_label = self.t("Phone", "Teléfono")
        contact = " | ".join(filter(None, [f"{text_label} {phone}" if phone else "", self.brand.get("support_email")]))
        address = ", ".join(filter(None, [self.brand.get("address_line1"), self.brand.get("address_line2")]))
        edition = self.t("Fictional sample | Illustrative figures", "Ejemplo ficticio | Cifras ilustrativas") if sample else self.t(
            "Private planning edition | Subject to lender review", "Edición privada de planificación | Sujeta a revisión")
        for index in range(total):
            self.page = self.doc[index]
            self.page.draw_line((44, 725), (568, 725), color=LINE, width=0.5)
            self.draw(edition, 44, 731, 450, 6.6, color=MUTED)
            self.draw(f"{index + 1:02d} / {total:02d}", 527, 731, 41, 6.6, color=MUTED)
            self.draw(contact, 44, 740, 524, 6.6, color=MUTED)
            self.draw(str(self.brand["company_name"]) + " | " + address, 44, 750, 524, 6.1, color=MUTED)
        result = self.doc.tobytes(garbage=4, deflate=True)
        self.logo.close()
        self.doc.close()
        return result


def _pdf_amount(value, b):
    return money(value) if _numeric(value) else b.t("Pending", "Pendiente")


def _pdf_sources(row, b):
    parts = []
    for source in row.get("sources", []):
        chunks = [source.get("reference"), source.get("form")]
        if source.get("page"):
            chunks.append(b.t("page ", "página ") + str(source["page"]))
        if source.get("line"):
            chunks.append(b.t("line ", "línea ") + str(source["line"]))
        parts.append(" | ".join(str(value) for value in chunks if value))
    return "\n".join(parts) or b.t("Owner input; source review pending", "Dato del titular; fuente por revisar")


def _pdf_cover(b, report, contact):
    t, facts = b.t, report.get("facts") or {}
    b.new_page(cover=True)
    b.page.draw_rect(fitz.Rect(44, 112, 325 if b.es else 269, 135), color=None, fill=MINT)
    b.draw(t("YOUR PERSONAL CAPITAL PLAN", "SU PLAN PERSONAL DE CAPITAL"), 55, 119, 285, 7.3, "bold", TEAL)
    b.draw(t("Funding", "Plan de"), 44, 153, 524, 51, "serif", NAVY, 1.05)
    b.draw(t("Blueprint", "financiamiento"), 44, 211, 524, 51 if not b.es else 43, "serif", NAVY, 1.05)
    b.page.draw_line((44, 281), (111, 281), color=TEAL, width=2)
    b.draw(t("The numbers. The next move.", "Sus cifras. Su próximo paso."), 44, 302, 524, 18, "bold", NAVY)
    b.draw(t("A clear picture of your business, the records to reconcile, and a useful conversation with your accountant.",
             "Una visión clara de su negocio, los documentos que debe conciliar y una conversación útil con su contador."), 44, 337, 515, 10, color=MUTED)
    b.page.draw_rect(fitz.Rect(44, 395, 568, 477), color=None, fill=PALE)
    b.draw(t("PREPARED FOR", "PREPARADO PARA"), 60, 407, 492, 7.2, "bold", TEAL)
    business = contact.get("business_name") or contact.get("name") or t("Your business", "Su negocio")
    size = 21
    while size > 9 and len(b.wrap(business, 488, size, "serif")) > 2:
        size -= 1
    if len(b.wrap(business, 488, size, "serif")) > 1:
        size = min(size, 15)
    b.draw(business, 60, 425, 488, size, "serif", NAVY)
    if contact.get("business_name") and contact.get("name"):
        b.draw(contact["name"], 60, 466, 488, 7.0, color=MUTED)
    goal = facts.get("requested_amount", facts.get("requested_2027_amount"))
    bank = next((section for section in (report.get("accountant_worksheet") or {}).get("sections", []) if section["key"] == "bank_reconciliation"), {})
    months = {str(row.get("key", ""))[:7] for row in bank.get("rows", []) if re.match(r"\d{4}-\d{2}", str(row.get("key", "")))}
    cards = [(t("YOUR FUNDING GOAL", "SU OBJETIVO"), _pdf_amount(goal, b), t("A planning objective", "Objetivo de planificación")),
             (t("BANK MONTHS", "MESES BANCARIOS"), str(len(months)) if months else "-", t("Confirmed periods", "Períodos confirmados")),
             (t("RETURN YEAR", "AÑO FISCAL"), str(facts.get("tax_year") or "-"), t("Owner-reported basis", "Base del titular"))]
    b.y = 497
    b.cards(cards)
    b.y = 611
    b.paragraph(t("YOUR NEXT MOVE", "SU PRÓXIMO PASO"), size=7.5, face="bold", color=TEAL, gap=7)
    actions = report.get("actions") or []
    first = actions[0].get("label") if actions and isinstance(actions[0], dict) else None
    b.paragraph(first or t("Review this blueprint with your accountant and confirm the supporting records.", "Revise este plan con su contador y confirme los documentos de respaldo."), size=10, gap=15)
    b.paragraph(b.date + (" | " + b.reference if b.reference else "") + " | " + t("Educational and conditional. No approval or funding guarantee.", "Educativo y condicional. Sin garantía de aprobación o fondos."), size=7.2, color=MUTED)
    if report.get("sample"):
        b.paragraph(t("ILLUSTRATIVE SAMPLE | FICTITIOUS FIGURES", "EJEMPLO ILUSTRATIVO | CIFRAS FICTICIAS"), size=7, face="bold", color=TEAL)


def _pdf_position(b, report):
    t, facts = b.t, report.get("facts") or {}
    b.new_page(t("Know where you stand.", "Conozca su punto de partida."), t("01 / YOUR STARTING POINT", "01 / SU PUNTO DE PARTIDA"),
               t("Keep your goal, filed results and continuing obligations in the same conversation.", "Considere juntos su objetivo, resultados declarados y obligaciones vigentes."))
    b.cards([(t("BUSINESS RECEIPTS", "COBROS DEL NEGOCIO"), _pdf_amount(facts.get("annual_revenue"), b), t("Reported annual figure", "Cifra anual declarada")),
             (t("REPORTED PROFIT", "GANANCIA DECLARADA"), _pdf_amount(facts.get("tax_income"), b), t("Not bank deposits", "No son depósitos")),
             (t("FUNDING GOAL", "OBJETIVO"), _pdf_amount(facts.get("requested_amount", facts.get("requested_2027_amount")), b), t("Not an approval", "No es aprobación"))])
    form = {"1120s": "1120-S", "schedule_c": "Schedule C"}.get(str(facts.get("tax_form")), facts.get("tax_form"))
    debt = facts.get("current_monthly_debt_payments")
    if facts.get("no_debt") is True:
        debt = 0
    b.table([t("RECORD", "DATO"), t("YOUR CURRENT INPUT", "SU DATO ACTUAL"), t("WHAT TO CONFIRM", "QUÉ CONFIRMAR")], [
        [t("Return form and year", "Formulario y año"), " | ".join(str(item) for item in (form, facts.get("tax_year")) if item) or t("Pending", "Pendiente"), t("The latest filed business return", "La última declaración del negocio")],
        [t("Reporting period", "Período"), str(facts["period_months"]) + t(" months", " meses") if _numeric(facts.get("period_months")) else t("Pending", "Pendiente"), t("Exact start and end dates", "Fechas exactas de inicio y cierre")],
        [t("Continuing monthly debt", "Deuda mensual vigente"), _pdf_amount(debt, b), t("Every continuing obligation; no assumed payoff", "Todas las obligaciones; sin suponer cancelaciones")],
    ], [160, 150, 214])
    b.callout(t("Keep three different numbers separate", "Separe tres cifras distintas"),
              t("Bank deposits are cash inflows. Filed profit is a tax-return measure. Qualifying cash flow follows each lender's policy. One cannot substitute for another.",
                "Los depósitos son entradas de efectivo. La ganancia declarada es una medida fiscal. El flujo elegible depende del prestamista. Una cifra no sustituye a otra."))
    comparison = report.get("goal_comparison") or {}
    if _numeric(comparison.get("minimum")) and _numeric(comparison.get("maximum")):
        b.bars(t("YOUR GOAL VS CONDITIONAL MODELED SUPPORT", "SU OBJETIVO FRENTE AL APOYO ESTIMADO"), [
            (t("Your goal", "Su objetivo"), comparison.get("requested_amount", facts.get("requested_amount")), NAVY),
            (t("Modeled lower range", "Extremo inferior"), comparison["minimum"], (0.61, 0.76, 0.72)),
            (t("Modeled upper range", "Extremo superior"), comparison["maximum"], TEAL)],
            t("Same-dollar comparison from the report's supported scenarios. Conditional gross principal, before any lender decision.", "Comparación monetaria de escenarios respaldados en este informe. Principal bruto condicional, previo a una decisión."))
    else:
        b.label(t("WHAT YOU CAN DO NOW", "QUÉ PUEDE HACER AHORA"))
        b.paragraph(t("A borrowing range is still pending. Your useful next step is to reconcile the source records and complete the personal action plan in this blueprint.",
                      "El rango de financiamiento sigue pendiente. El próximo paso útil es conciliar los documentos y completar el plan de acción de este informe."), size=10)


def _pdf_options(b, report):
    programs = report.get("program_results") or []
    if not programs:
        return
    t = b.t
    b.new_page(t("Explore the supported options.", "Explore las opciones respaldadas."), t("02 / CONDITIONAL PROGRAM ILLUSTRATIONS", "02 / ILUSTRACIONES CONDICIONALES"),
               t("Only the program results included in your report appear here. Amounts and payments require lender review.", "Solo se muestran los programas incluidos en su informe. Los montos y pagos requieren revisión del prestamista."))
    rows = []
    for program in programs:
        scenarios = program.get("scenarios") or []
        def span(key, scenarios=scenarios):
            values = [item[key] for item in scenarios if _numeric(item.get(key))]
            return money(min(values)) + " - " + money(max(values)) if values else t("Pending", "Pendiente")
        name = program.get("program_name") or program.get("name") or t("Program", "Programa")
        months = [item["term_months"] for item in scenarios if _numeric(item.get("term_months"))]
        term = (str(int(min(months))) + (" - " + str(int(max(months))) if max(months) != min(months) else "") + t(" months", " meses")) if months else t("Term pending", "Plazo pendiente")
        rows.append([name, span("financing_amount"), span("monthly_payment"), term])
    b.table([t("PROGRAM", "PROGRAMA"), t("GROSS FINANCING", "FINANCIAMIENTO BRUTO"), t("MONTHLY PAYMENT", "PAGO MENSUAL"), t("TERM", "PLAZO")], rows, [160, 143, 143, 78], row_min=49)
    for program in programs:
        scenarios = program.get("scenarios") or []
        net = [item["net_cash"] for item in scenarios if _numeric(item.get("net_cash"))]
        name = program.get("program_name") or program.get("name") or t("Program", "Programa")
        b.paragraph(name + " | " + f"Policy {program.get('criteria_version') or '-'} | Terms {program.get('terms_version') or '-'}", size=7.4, color=MUTED, gap=4)
        if net:
            b.paragraph(t("Estimated net proceeds: ", "Efectivo neto estimado: ") + money(min(net)) + " - " + money(max(net)), size=8.4, gap=6)
        target = program.get("required_annual_earnings") or {}
        if target.get("within_program_amount_limits") is False:
            b.paragraph(t("The requested goal is outside this program's published amount limits. Higher earnings do not remove that limit.", "El objetivo solicitado está fuera de los límites publicados de este programa. Mayores ganancias no eliminan ese límite."), size=8.1, color=TEAL)
        elif _numeric(target.get("minimum")) and _numeric(target.get("maximum")):
            b.paragraph(t("Required annual qualifying earnings: ", "Ganancias anuales elegibles requeridas: ") + money(target["minimum"]) + " - " + money(target["maximum"]), size=8.4)
    b.callout(t("A planning range, not an offer", "Un rango de planificación, no una oferta"),
              t("These educational illustrations use the listed program versions and confirmed inputs. Actual eligibility, fees, structure, documentation and underwriting can change the result.",
                "Estas ilustraciones usan las versiones indicadas y los datos confirmados. La elegibilidad, cargos, estructura, documentos y evaluación pueden cambiar el resultado."))

def _pdf_bank(b, report):
    t = b.t
    worksheet = report.get("accountant_worksheet") or {}
    section = next((item for item in worksheet.get("sections", []) if item.get("key") == "bank_reconciliation"), {})
    b.new_page(t("Make every dollar easy to explain.", "Explique cada dólar con claridad."), t("03 / BUSINESS BANKING", "03 / ACTIVIDAD BANCARIA"),
               t("Separate observed deposits from confirmed non-sales inflows and eligible business deposits.", "Separe los depósitos de las entradas no comerciales y de los depósitos comerciales elegibles."))
    rows = section.get("rows") or []
    totals = {item.get("key"): item.get("value") for item in rows}
    b.cards([(t("GROSS DEPOSITS", "DEPÓSITOS BRUTOS"), _pdf_amount(totals.get("total_deposits"), b), t("Listed closed months", "Meses cerrados indicados")),
             (t("NON-SALES INFLOWS", "ENTRADAS NO COMERCIALES"), _pdf_amount(totals.get("total_excluded_deposits"), b), t("Explicit exclusions only", "Solo exclusiones explícitas")),
             (t("ELIGIBLE DEPOSITS", "DEPÓSITOS ELEGIBLES"), _pdf_amount(totals.get("total_eligible_deposits"), b), t("Not filed profit", "No son ganancias fiscales"))])
    months = {}
    for row in rows:
        key = str(row.get("key") or "")
        if not re.match(r"\d{4}-\d{2}", key):
            continue
        month = key[:7]
        field = next((field for field in ("excluded_deposits", "eligible_deposits", "deposits") if key.endswith("_" + field)), None)
        if field:
            months.setdefault(month, {})[field] = row.get("value") if row.get("state") != "conflict" else None
    if months:
        b.label(section.get("period_label") or t("CONFIRMED BANK PERIOD", "PERÍODO BANCARIO CONFIRMADO"))
        b.paragraph(t("NAVY: gross deposits   TEAL: eligible deposits. Each bar uses the same monthly dollar scale.", "AZUL: depósitos brutos   VERDE: depósitos elegibles. Todas las barras usan la misma escala monetaria mensual."), size=7.6, color=MUTED, gap=10)
        widths = [72, 102, 105, 103, 142]
        headers = [t("MONTH", "MES"), t("GROSS", "BRUTOS"), t("NON-SALES", "NO COMERCIALES"), t("ELIGIBLE", "ELEGIBLES"), t("COMPARISON", "COMPARACIÓN")]
        maximum = max([value for item in months.values() for key, value in item.items()
                       if key in {"deposits", "eligible_deposits"} and _numeric(value) and value >= 0] or [0])
        b.ensure(55 + len(months) * 27)
        b.page.draw_rect(fitz.Rect(44, b.y, 568, b.y + 33), color=None, fill=NAVY)
        x = 44
        for header, width in zip(headers, widths, strict=True):
            b.draw(header, x + 9, b.y + 11, width - 18, 6.8, "bold", WHITE)
            x += width
        b.y += 33
        for index, (month, values) in enumerate(sorted(months.items())):
            b.page.draw_rect(fitz.Rect(44, b.y, 568, b.y + 27), color=None, fill=PALE if index % 2 == 0 else WHITE)
            b.draw(month, 53, b.y + 7, 63, 8.3, "bold", NAVY)
            x = 116
            for key, width in zip(("deposits", "excluded_deposits", "eligible_deposits"), widths[1:4], strict=True):
                b.draw(_pdf_amount(values.get(key), b), x + 9, b.y + 7, width - 18, 8.2)
                x += width
            for key, top, color in (("deposits", 7, NAVY), ("eligible_deposits", 16, TEAL)):
                value = values.get(key)
                if maximum > 0 and _numeric(value) and value > 0:
                    b.page.draw_rect(fitz.Rect(435, b.y + top, 435 + 122 * value / maximum, b.y + top + 5), color=None, fill=color)
            b.y += 27
        b.y += 15
        b.paragraph(t("Only listed closed months and the selected account are shown. Unknown exclusions remain pending; accounts are not combined and deposits are not annualized here.",
                      "Solo se muestran meses cerrados y la cuenta seleccionada. Las exclusiones desconocidas siguen pendientes; aquí no se combinan cuentas ni se anualizan depósitos."), size=8, color=MUTED)
    else:
        b.callout(t("Start with complete source records", "Comience con documentos completos"),
                  t("Connect your business account through Plaid to confirm your latest complete months.",
                    "Conecte su cuenta empresarial por Plaid para confirmar los últimos meses completos.") if report.get("mobile") else
                  t("Connect your business account through Plaid or upload complete original statements. Confirm the account and closed-month coverage before using any deposit total.",
                    "Conecte su cuenta empresarial mediante Plaid o cargue estados originales completos. Confirme la cuenta y los meses cerrados antes de usar totales."))
        for label in [t("Identify the business account and the complete statement period.", "Identifique la cuenta y el período completo del estado."),
                      t("Label transfers, loan proceeds and owner contributions with supporting records.", "Identifique transferencias, préstamos y aportes con respaldo."),
                      t("Confirm gross deposits and exclusions separately. An unknown amount is not zero.", "Confirme depósitos brutos y exclusiones por separado. Un importe desconocido no equivale a cero.")]:
            b.paragraph("- " + label, size=9.2)
    if report.get("mobile"):
        sourced = (report.get("facts") or {}).get("bank_months") or []
        deposits = [
            (t("Identified customer receipts", "Cobros identificados"), ("identified_customer_receipts", "eligible_deposits"), TEAL),
            (t("Transfers", "Transferencias"), ("transfer_deposits",), NAVY),
            (t("Borrowed funds", "Fondos prestados"), ("loan_proceeds_deposits",), MUTED),
            (t("Owner contributions", "Aportes del titular"), ("owner_contribution_deposits",), GOLD),
            (t("Unclassified", "Sin clasificar"), ("unclassified_deposits",), LINE),
        ]
        breakdown = []
        for label, keys, color in deposits:
            values = [next((row[key] for key in keys if _numeric(row.get(key))), None) for row in sourced]
            if values and all(value is not None for value in values):
                breakdown.append((label, sum(values), color))
        if any(amount > 0 for _, amount, _ in breakdown):
            b.bars(t("Deposit source breakdown", "Origen de los depósitos"), breakdown,
                   t("Amounts cover the displayed account and period. Unclassified deposits await reconciliation.",
                     "Los montos corresponden a esta cuenta y período. Los depósitos sin clasificar quedan pendientes."))
        metrics = ("withdrawals", "average_daily_balance", "negative_balance_days", "nsf_count", "unclassified_deposits")
        if any(_numeric(row.get(key)) for row in sourced for key in metrics):
            def bank_cell(row, key):
                value = row.get(key)
                if key in {"negative_balance_days", "nsf_count"} and _numeric(value):
                    return str(int(value))
                return _pdf_amount(value, b)

            b.table([t("Month", "Mes"), t("Withdrawals", "Retiros"), t("Avg. daily balance", "Saldo diario prom."),
                     t("Negative days", "Días negativos"), t("NSF", "NSF"), t("Unclassified", "Sin clasificar")],
                    [[row["month"], *(bank_cell(row, key) for key in metrics)] for row in sourced],
                    [66, 96, 98, 81, 69, 114], row_min=23)
    b.callout(t("Reconcile the period, not just the total", "Concilie el período, no solo el total"),
              t("Customer collections and filed sales can differ because of timing, receivables, refunds, fees and accounting method. Match the entity, accounts and exact dates before comparing. Do not force deposits to equal tax revenue or profit.",
                "Los cobros y ventas declaradas pueden diferir por plazos, cuentas por cobrar, reembolsos, cargos y método contable. Confirme entidad, cuentas y fechas antes de comparar. No fuerce depósitos a igualar ingresos o ganancias fiscales."))


def _pdf_return(b, report):
    t = b.t
    worksheet = report.get("accountant_worksheet") or {}
    section = next((item for item in worksheet.get("sections", []) if item.get("key") == "filed_return"), {})
    b.new_page(t("Start with the return you filed.", "Comience con su declaración real."), t("04 / FILED BUSINESS FIGURES", "04 / CIFRAS DEL NEGOCIO DECLARADAS"),
               t("Preserve the real filed result. Discuss support and lender adjustments separately from tax treatment.", "Conserve el resultado declarado real. Revise respaldo y ajustes crediticios por separado del tratamiento fiscal."))
    table_rows = []
    for row in section.get("rows", []):
        value = row.get("value")
        if value is None:
            shown = t("Pending", "Pendiente")
        elif row.get("unit") == "currency":
            shown = _pdf_amount(value, b)
        elif row.get("unit") == "count" and _numeric(value):
            shown = str(int(value))
        else:
            shown = {"1120s": "1120-S", "schedule_c": "Schedule C"}.get(str(value), str(value))
        source = _pdf_sources(row, b)
        if row.get("state") == "conflict":
            source = t("RECONCILE SOURCE DIFFERENCE", "CONCILIE LA DIFERENCIA") + "\n" + source
            proposed = row.get("source_value")
            if proposed is not None:
                shown += "\n" + t("Source: ", "Fuente: ") + (_pdf_amount(proposed, b) if row.get("unit") == "currency" else str(proposed))
        table_rows.append([row.get("label") or "", shown, source])
    if table_rows:
        b.table([t("RETURN ITEM", "DATO FISCAL"), t("CONFIRMED INPUT", "DATO CONFIRMADO"), t("SOURCE / REVIEW", "FUENTE / REVISIÓN")], table_rows, [218, 124, 182], row_min=38)
    else:
        b.callout(t("Your return can be added later", "Puede agregar la declaración después"),
                  t("Bring the latest filed business return and every relevant schedule. Confirm the form, tax year, entity and complete reporting period with your accountant.", "Prepare la última declaración del negocio y sus anexos. Confirme formulario, año fiscal, entidad y período completo con su contador."))
    b.paragraph(t("A tax year alone does not prove a full 12-month reporting period. These are owner-confirmed inputs; a source match is not verified underwriting EBITDA.",
                  "El año fiscal por sí solo no demuestra un período de 12 meses. Estos datos son confirmados por el titular; coincidir con una fuente no equivale a EBITDA verificado."), size=8, color=MUTED)
    b.callout(t("Lender add-backs do not amend a return", "Los ajustes crediticios no modifican la declaración"),
              t("Support current-period interest, depreciation and amortization with schedules. Only an adjustment expressly allowed by a program may enter its cash-flow analysis. A legitimate tax deduction is not an error merely because it reduces reported profit.",
                "Respalde intereses, depreciación y amortización con anexos. Solo los ajustes permitidos por un programa entran en su análisis. Una deducción fiscal legítima no es un error por reducir la ganancia declarada."))


def _pdf_accountant(b, report):
    t = b.t
    worksheet = report.get("accountant_worksheet") or {}
    b.new_page(t("Turn the gap into a conversation.", "Convierta la brecha en conversación."), t("05 / YOUR ACCOUNTANT DISCUSSION", "05 / CONVERSACIÓN CON SU CONTADOR"),
               t("A next-return plan should improve operating clarity and document real earnings. It should not rewrite history.", "El plan debe aclarar las operaciones y documentar ganancias reales. No debe cambiar los hechos históricos."))
    targets = [target for target in worksheet.get("next_return_targets", []) if _numeric(target.get("target_earnings_min"))]
    if targets:
        rows = []
        for target in targets:
            span = _pdf_amount(target.get("target_earnings_min"), b) + " - " + _pdf_amount(target.get("target_earnings_max"), b)
            gap = (_pdf_amount(target.get("additional_earnings_needed_min"), b) + " - " + _pdf_amount(target.get("additional_earnings_needed_max"), b)
                   if _numeric(target.get("additional_earnings_needed_min")) else t("Pending annual baseline", "Falta base anual"))
            rows.append([target.get("program_name") or target.get("program_key"), span, gap])
        b.table([t("PROGRAM", "PROGRAMA"), t("ANNUAL QUALIFYING EARNINGS", "GANANCIAS ANUALES ELEGIBLES"), t("ADDITIONAL VS CURRENT", "ADICIONALES FRENTE A ACTUALES")], rows, [170, 177, 177])
        b.paragraph(t("Conditional targets follow the listed policy versions and continuing debt. They are qualifying-cash-flow targets, not proposed taxable income, calculated taxes or instructions to remove deductions.",
                      "Los objetivos condicionales siguen las políticas y deuda vigente. Son objetivos de flujo elegible, no ingresos fiscales propuestos, cálculos de impuestos ni instrucciones para quitar deducciones."), size=8, color=MUTED)
    else:
        b.callout(t("Make the next discussion useful", "Prepare una conversación útil"),
                  t("A numeric earnings target is still pending. Ask your accountant to reconcile the bank, books and filed return, confirm continuing debt and identify supportable operating improvements for the next unfiled year.",
                    "El objetivo numérico sigue pendiente. Pida conciliar bancos, libros y declaración, confirmar deuda vigente e identificar mejoras operativas justificables para el próximo año sin declarar."))
    adjustment = report.get("cpa_what_if")
    if adjustment:
        b.callout(t("Tax scenario reported by the owner", "Escenario fiscal comunicado por el titular"),
                  adjustment["reference"] + " · " + adjustment["explanation"] + " · " +
                  t("Change in projected profit", "Cambio en la ganancia proyectada") + " " + money(adjustment["profit_change"]) + " · " +
                  t("Scenario profit", "Ganancia del escenario") + " " + money(adjustment["projected_profit"]))
        b.paragraph(t("Ask your accountant to verify the supporting documentation. This scenario is separate from the base forecast and lending calculations.",
                      "Pida a su contador que verifique el respaldo. Este escenario va separado del pronóstico base y de los cálculos de financiamiento."), size=8, color=MUTED)
    if report.get("mobile"):
        b.paragraph(t("Review lawful options for planned purchases and eligible tax elections with your accountant. Compare the effect on cash, projected profit and taxes separately. Keep actual costs in the books and retain the records supporting each option.",
                      "Revise con su contador las opciones legales para compras previstas y elecciones fiscales aplicables. Compare por separado el efecto en caja, ganancia proyectada e impuestos. Conserve los costos reales en los libros y el respaldo de cada opción."), size=8.5, color=MUTED)
        if not any((report.get("post_funding") or {}).values()):
            b.paragraph(t("Prepare a separate post-funding monthly cash plan. Include use of proceeds, expected operating benefit and all continuing payments.",
                          "Prepare una proyección mensual de caja posterior al financiamiento. Incluya el uso de los fondos, el beneficio y los pagos que continúan."))
    conflicts = worksheet.get("conflicts") or []
    if conflicts:
        b.label(t("RESOLVE SOURCE DIFFERENCES FIRST", "RESUELVA PRIMERO LAS DIFERENCIAS"))
        for issue in conflicts[:3]:
            b.paragraph(str(issue.get("label")) + ": " + str(issue.get("detail")), size=8.5, gap=6)
    prompts = worksheet.get("review_prompts") or []
    if not prompts:
        prompts = [{"title": t("Bring complete records", "Prepare documentos completos"), "detail": t("Review the actual return, bank reconciliation, debt schedule and next-year operating plan with your accountant.", "Revise la declaración real, conciliación bancaria, deuda y plan operativo futuro con su contador.")}]
    b.label(t("ACCOUNTANT REVIEW CHECKLIST", "LISTA DE REVISIÓN CONTABLE"))
    width = 228
    for index in range(0, len(prompts), 2):
        cells = [(str(prompt.get("title") or ""), str(prompt.get("detail") or ""))
                 for prompt in prompts[index:index + 2]]
        height = max(len(b.wrap(title, width, 9.1, "bold")) * 9.1 * 1.4
                     + len(b.wrap(detail, width, 8.5)) * 8.5 * 1.4 + 17 for title, detail in cells)
        b.ensure(height)
        for column, (title, detail) in enumerate(cells):
            x = 44 + column * 268
            b.draw(f"{index + column + 1:02d}", x, b.y + 1, 20, 8, "bold", TEAL)
            title_height = b.draw(title, x + 23, b.y, width, 9.1, "bold", NAVY)
            b.draw(detail, x + 23, b.y + title_height + 4, width, 8.5)
        b.y += height


def _pdf_actions(b, report):
    t = b.t
    b.new_page(t("Make the next step easy.", "Facilite el próximo paso."), t("06 / YOUR PREPARATION PLAN", "06 / SU PLAN DE PREPARACIÓN"),
               t("Use this checklist with your accountant. Share the blueprint after reviewing the figures and supporting records.", "Use esta lista con su contador. Comparta el plan después de revisar cifras y documentos."))
    actions = report.get("actions") or []
    b.label(t("YOUR CURRENT PRIORITIES", "SUS PRIORIDADES ACTUALES"))
    if not actions:
        actions = [{"label": t("Review your confirmed figures and source records with your accountant.", "Revise cifras confirmadas y documentos con su contador.")}]
    for index, action in enumerate(actions[:6]):
        label = action.get("label", "") if isinstance(action, dict) else str(action)
        b.paragraph(f"{index + 1:02d}  " + label, size=9, gap=9)
    b.paragraph(t("Accountant handoff: share this blueprint, the full filed return and schedules, original bank statements, and your continuing debt schedule.",
                  "Para su contador: comparta este plan, la declaración completa y anexos, estados bancarios originales y calendario de deuda vigente."), size=8.5, color=MUTED, gap=18)
    b.ensure(174)
    top = b.y
    dos = [t("Keep original returns and complete statements.", "Conserve declaraciones y estados originales completos."),
           t("Document receipts, exclusions and continuing debt.", "Documente cobros, exclusiones y deuda vigente."),
           t("Ask your CPA to support lawful deductions and adjustments.", "Pida respaldo de deducciones y ajustes a su contador.")]
    donts = [t("Don't count transfers or borrowed funds as sales.", "No cuente transferencias ni préstamos como ventas."),
             t("Don't omit legitimate costs or existing obligations.", "No omita costos legítimos ni obligaciones vigentes."),
             t("Don't treat projections as filed facts or approval.", "No trate proyecciones como hechos declarados ni aprobación.")]
    for x, label, items, fill, color in ((44, t("DO", "QUÉ HACER"), dos, MINT, TEAL),
                                        (312, t("DON'T", "QUÉ EVITAR"), donts, ROSE, (0.61, 0.20, 0.18))):
        b.page.draw_rect(fitz.Rect(x, top, x + 256, top + 162), color=None, fill=fill)
        b.draw(label, x + 13, top + 12, 230, 8.4, "bold", color)
        y = top + 35
        for item in items:
            y += b.draw(item, x + 13, y, 230, 8.3) + 10
    b.y = top + 180
    b.label(t("RESOURCES FOR THE CONVERSATION", "RECURSOS PARA LA CONVERSACIÓN"))
    for resource in report.get("resources", []):
        label, uri = str(resource.get("label") or ""), str(resource.get("url") or "")
        height = len(b.wrap(label, 524, 8.4)) * 11.8
        b.ensure(height + 7)
        top = b.y
        b.y += b.draw(label, 44, top, 524, 8.4, color=TEAL) + 7
        if uri.startswith("https://"):
            b.page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(44, top, 568, b.y), "uri": uri})
    b.paragraph(t("Educational planning only. No credit decision, approval, commitment, offer or tax-liability calculation. Financing and any tax treatment require the appropriate professional and lender review.",
                  "Solo planificación educativa. No es decisión crediticia, aprobación, compromiso, oferta ni cálculo fiscal. El financiamiento y tratamiento fiscal requieren revisión profesional y del prestamista."), size=7.5, color=MUTED, gap=4)



def _pdf_forecast(b, report):
    t = b.t
    forecast = report.get("forecast") or {}
    filed = forecast.get("baseline") or {}
    reviewed = forecast.get("confirmed") is True
    base = (forecast.get("scenarios") or {}).get("base") or {} if reviewed else {}
    filed_year = forecast.get("filed_year") or t("Filed", "Declarado")
    year = forecast.get("year") or t("Projected", "Proyectado")
    b.new_page(t("Filed results and the forecast.", "Resultados declarados y pronóstico."),
               t("01 / FINANCIAL COMPARISON", "01 / COMPARACIÓN FINANCIERA"),
               t("Review the baseline, each estimate and the records behind it.",
                 "Revise la base, cada estimado y los documentos de respaldo."))
    labels = (
        ("revenue", t("Revenue", "Ingresos"), t("Filed sales; books and reconciled receipts for forecast.", "Ventas declaradas; libros y cobros conciliados.")),
        ("cost_of_goods_sold", t("Cost of goods sold", "Costo de ventas"), t("Filed cost basis; actual costs or reviewed ratio.", "Costo declarado; costos reales o proporción revisada.")),
        ("gross_profit", t("Gross profit", "Ganancia bruta"), t("Revenue less cost of goods sold.", "Ingresos menos costo de ventas.")),
        ("operating_expenses", t("Operating expenses before interest and D&A", "Gastos operativos antes de intereses y D&A"), t("Books and reviewed operating expense assumptions.", "Libros y supuestos de gastos revisados.")),
        ("ebitda", "EBITDA", t("Gross profit less operating expenses on the forecast basis.", "Ganancia bruta menos gastos operativos del pronóstico.")),
        ("interest", t("Interest", "Intereses"), t("Return and supporting schedules; review timing.", "Declaración y anexos; revise el período.")),
        ("depreciation", t("Depreciation", "Depreciación"), t("Review applicable schedules.", "Revise anexos aplicables.")),
        ("amortization", t("Amortization", "Amortización"), t("Review applicable schedules.", "Revise anexos aplicables.")),
        ("profit", t("Business profit measure", "Medida de ganancia del negocio"), t("Filed profit or projected profit after interest and D&A.", "Ganancia declarada o proyectada después de intereses y D&A.")),
    )
    period = forecast.get("period") or []
    if len(period) == 2:
        b.paragraph(t("Forecast reporting period", "Período del pronóstico") + " " + " – ".join(period), size=8, color=MUTED)
    rows = []
    for key, label, basis in labels:
        past = filed.get(key)
        next_value = base.get(key)
        change = t("Pending", "Pendiente")
        if _numeric(past) and _numeric(next_value):
            change = f"{(next_value - past) / past:+.1%}" if past > 0 else money(next_value - past)
        rows.append([label, _pdf_amount(past, b), _pdf_amount(next_value, b), change, basis])
    b.table([t("Measure", "Medida"), f"{filed_year} " + t("reported / derived", "declarado / derivado"),
             f"{year} " + t("forecast", "pronóstico"), t("Change", "Cambio"), t("Basis / review", "Base / revisión")],
            rows, [141, 83, 87, 65, 148], row_min=26)
    if not reviewed:
        reasons = {
            "filed_period": t("Provide the filed business return and its full reporting period that precedes this forecast.", "Agregue la declaración del negocio y el período completo que precede a este pronóstico."),
            "bank_history_or_books": t("Connect at least three closed months with reconciled receipts, or review three complete months of books. Six months of bank history are preferred.", "Conecte al menos tres meses cerrados con cobros conciliados, o revise tres meses completos de libros. Se prefieren seis meses bancarios."),
            "revenue_assumptions": t("Confirm sales for the remaining months.", "Confirme las ventas de los meses restantes."),
            "expense_assumptions": t("Reconcile costs and confirm expense assumptions, including zero amounts when supported.", "Concilie los costos y confirme los supuestos de gastos, incluidos los valores de cero respaldados."),
        }
        missing = [reasons[key] for key in forecast.get("missing", []) if key in reasons]
        b.callout(t("Forecast pending", "Pronóstico pendiente"),
                  " ".join(missing) if missing else t("Review and confirm the source records and assumptions in your private playbook.",
                                                       "Revise y confirme documentos y supuestos en su plan privado."))
        return
    months = forecast.get("monthly") or []
    b.new_page(t("How the forecast was built.", "Cómo se construyó el pronóstico."),
               t("02 / MONTHLY EVIDENCE", "02 / EVIDENCIA MENSUAL"),
               t("Each month has a source. Replacing estimates with reviewed accounting figures updates the forecast.",
                 "Cada mes tiene una fuente. Los datos contables revisados actualizan el pronóstico."))
    colors = {"books": NAVY, "bank_proxy": TEAL, "earlier_estimate": (0.38, 0.53, 0.65),
              "remaining_forecast": GOLD, "missing": LINE}
    captions = {"books": t("Books", "Libros"), "bank_proxy": t("Receipts proxy", "Base de cobros"),
                "earlier_estimate": t("Earlier estimate", "Estimado previo"),
                "remaining_forecast": t("Remaining forecast", "Pronóstico restante"), "missing": t("Pending", "Pendiente")}
    values = [row.get("revenue") for row in months if _numeric(row.get("revenue"))]
    if values and max(values) > 0:
        b.ensure(165)
        bottom = b.y + 105
        for index, row in enumerate(months):
            value = row.get("revenue")
            x = 46 + index * 43.5
            if _numeric(value) and value >= 0:
                height = 99 * value / max(values)
                b.page.draw_rect(fitz.Rect(x, bottom - height, x + 27, bottom), color=None, fill=colors[row["source"]])
            b.draw(str(row["month"])[5:], x + 6, bottom + 7, 24, 7, color=MUTED)
        b.y = bottom + 24
        legend = [captions[key] for key in colors if any(row["source"] == key for row in months)]
        b.paragraph(" · ".join(legend), size=8, color=MUTED)
    summary = []
    for key, label in captions.items():
        matching = [row for row in months if row["source"] == key]
        if not matching:
            continue
        amounts = [row.get("revenue") for row in matching]
        total = sum(amounts) if all(_numeric(amount) for amount in amounts) else None
        summary.append([label, ", ".join(row["month"] for row in matching), _pdf_amount(total, b)])
    if summary:
        b.table([t("Source", "Fuente"), t("Months", "Meses"), t("Revenue", "Ingresos")], summary, [143, 262, 119], row_min=25)
    assumptions = forecast.get("assumptions") or {}
    drivers = (
        ("earlier_sales_growth_pct", t("Earlier-month sales growth", "Crecimiento de ventas previas")),
        ("earlier_expense_growth_pct", t("Earlier-month expense growth", "Crecimiento de gastos previos")),
        ("cost_ratio_pct", t("Cost of goods ratio", "Proporción de costo de ventas")),
        ("remaining_monthly_sales", t("Remaining-month sales", "Ventas de meses restantes")),
        ("remaining_monthly_expenses", t("Remaining-month expenses", "Gastos de meses restantes")),
    )
    b.table([t("Reviewed driver", "Supuesto revisado"), t("Value", "Valor")],
            [[label, f"{assumptions[key]:.2f}%" if key.endswith("_pct") else money(assumptions[key])]
             for key, label in drivers if _numeric(assumptions.get(key))], [304, 220], row_min=23)
    b.new_page(t("From revenue to operating profit.", "De los ingresos a la ganancia operativa."),
               t("03 / EARNINGS BRIDGE", "03 / COMPOSICIÓN DE GANANCIAS"),
               t("Read operating earnings separately from the reported profit and lender policy.",
                 "Considere las ganancias operativas por separado de la utilidad fiscal y la política crediticia."))
    bridge = [(labels[index][1], base.get(key), color) for index, key, color in (
        (0, "revenue", NAVY), (1, "cost_of_goods_sold", MUTED), (3, "operating_expenses", GOLD),
        (4, "ebitda", TEAL), (8, "profit", NAVY))]
    b.bars(t("Revenue and cost components", "Componentes de ingresos y costos"), bridge)
    scenarios = forecast.get("scenarios") or {}
    if len(scenarios) > 1:
        options = {"downside": t("Downside", "Desfavorable"), "base": t("Base", "Base"), "upside": t("Upside", "Favorable")}
        b.table([t("Scenario", "Escenario"), t("Sales", "Ventas"), "EBITDA", t("Profit", "Ganancia")],
                [[options[key], _pdf_amount(scenarios[key]["revenue"], b), _pdf_amount(scenarios[key]["ebitda"], b),
                  _pdf_amount(scenarios[key]["profit"], b)] for key in options if key in scenarios], [140, 128, 128, 128])
    earlier_revenue, earlier_profit = filed.get("revenue"), filed.get("profit")
    if _numeric(earlier_revenue) and earlier_revenue > 0 and _numeric(earlier_profit) and earlier_profit > 0 and _numeric(base.get("revenue")) and _numeric(base.get("profit")):
        sales_change = base["revenue"] / earlier_revenue - 1
        profit_change = base["profit"] / earlier_profit - 1
        if profit_change > sales_change:
            b.callout(t("Explain the margin change", "Explique el cambio de margen"),
                      t(f"Forecast profit changes {profit_change:+.1%} while sales change {sales_change:+.1%}. Reconcile payroll and supplier costs with the books before using the forecast for review.",
                        f"La ganancia proyectada cambia {profit_change:+.1%} y las ventas {sales_change:+.1%}. Concilie nómina y costos de proveedores con los libros."))


def _pdf_funding_gap(b, report):
    t = b.t
    now = (report.get("current") or {}).get("program_results") or []
    later = (report.get("prospective") or {}).get("program_results") or []
    b.new_page(t("Connect your funding goal to cash flow.", "Conecte su meta de financiamiento con el flujo de caja."),
               t("FINANCING AND REPAYMENT", "FINANCIAMIENTO Y PAGO"),
               t("Each program uses its own published payment, sizing and evidence rules.",
                 "Cada programa usa sus propias reglas publicadas de pago, monto y respaldo."))
    requested = (report.get("facts") or {}).get("requested_amount")
    b.cards([(t("PLANNING GOAL", "META DE PLANIFICACIÓN"), _pdf_amount(requested, b),
              t("Requested gross principal", "Capital bruto solicitado")),
             (t("CONTINUING DEBT / MONTH", "DEUDA MENSUAL VIGENTE"),
              _pdf_amount((report.get("facts") or {}).get("current_monthly_debt_payments"), b),
              t("Include obligations that stay in place", "Incluya obligaciones que siguen vigentes"))])
    if not now and not later:
        b.callout(t("Program range pending", "Rango del programa pendiente"),
                  t("Use the preparation plan to confirm your records. A program illustration needs a complete published policy and the required evidence.",
                    "Confirme sus documentos con el plan de preparación. Una ilustración requiere reglas publicadas completas y el respaldo exigido."))
        return
    combined = [("filed", row) for row in now] + [("forecast", row) for row in later]
    combined.sort(key=lambda item: (not any(term["months"] == 24 for term in item[1].get("goal_terms", [])),
                                    item[1]["program_key"], item[0]))
    for basis, result in combined:
        terms = result.get("goal_terms") or []
        label = t("Reviewed forecast", "Pronóstico revisado") if basis == "forecast" else t("Current figures", "Cifras actuales")
        name = result.get("program_name") or result["program_key"]
        two_year = next((row for row in terms if row["months"] == 24), None)
        has_gap = bool(two_year and _numeric(two_year.get("cash_gap")) and two_year["cash_gap"] > 0)
        b.ensure(254 if has_gap else 122)
        b.label(name + " · " + label)
        b.paragraph(f"{t('Policy', 'Política')} {result['criteria_version']} | {t('Terms', 'Condiciones')} {result['terms_version']}", size=8, color=MUTED)
        if not terms:
            limits = result.get("published_amount_limits") or {}
            minimum, maximum = limits.get("minimum"), limits.get("maximum")
            if _numeric(requested) and _numeric(minimum) and _numeric(maximum) and not minimum <= requested <= maximum:
                b.paragraph(t("The goal falls outside this program’s published limits.",
                              "La meta está fuera de los límites publicados del programa."), size=8.7)
            else:
                b.paragraph(t("Range pending. Confirm the program’s remaining requirements in the preparation plan.",
                              "Rango pendiente. Confirme los requisitos restantes del programa en el plan."), size=8.7)
                for reason in (result.get("missing_information") or result.get("screening_reasons") or [])[:3]:
                    b.paragraph(reason, size=8, color=MUTED, gap=5)
            continue
        if has_gap:
            b.bars(t("Two-year annual cash-flow gap", "Brecha anual de flujo a dos años"),
                   [(t("Cash available", "Flujo disponible"), two_year["cash_available"], TEAL),
                    (t("Cash required", "Flujo requerido"), two_year["annual_cash_required"], NAVY),
                    (t("Additional cash flow", "Flujo adicional"), two_year["cash_gap"], GOLD)])
        b.table([t("Term / rate", "Plazo / tasa"), t("Monthly at goal", "Pago de la meta"),
                 t("Annual cash needed", "Flujo anual requerido"), "DSCR", t("Modeled capacity", "Capacidad estimada")],
                [[f"{row['months']} " + t("mo", "mes") + f" / {row['rate']:g}%", money(row["payment"]),
                  _pdf_amount(row["annual_cash_required"], b), f"{row['dscr']:.2f}x" if _numeric(row.get("dscr")) else "—",
                  _pdf_amount(row["capacity"], b)] for row in terms], [102, 117, 120, 58, 127], row_min=28)
        for row in terms:
            b.paragraph(f"{row['months']} " + t("months", "meses") + f" · {t('Net proceeds', 'Efectivo neto')} {money(row['net_proceeds'])} · {t('Fees', 'Cargos')} {money(row['fee'])} · {t('Scheduled interest', 'Intereses programados')} {money(row['total_interest'])}", size=7.6, color=MUTED, gap=5)
        b.y += 12
    b.paragraph(t("The conditional examples depend on the verified evidence, policy versions and the stated pricing used.",
                  "Los ejemplos condicionales dependen del respaldo, las versiones y el precio indicados."), size=8, color=MUTED)



def _pdf_post_funding(b, report):
    t = b.t
    data = report.get("post_funding") or {}
    rows = data.get("rows") or []
    if not rows and not data.get("use"):
        return
    b.new_page(t("Plan cash after funding.", "Planifique la caja después del financiamiento."),
               t("POST-FUNDING MONTHLY PROJECTION", "PROYECCIÓN MENSUAL POSTERIOR"),
               t("Owner estimates for a separate post-funding period. Confirm costs, taxes and cash timing before reliance.",
                 "Estimados del titular para un período posterior. Confirme costos, impuestos y tiempos antes de usarlos."))
    if data.get("use"):
        b.callout(t("Use of proceeds", "Uso de los fondos"), data["use"])
    if rows:
        b.table([t("Month", "Mes"), t("Sales", "Ventas"), t("Cost of goods / operating", "Costo de ventas / operación"),
                 t("Continuing / new debt", "Deuda vigente / nueva"), t("Cash after debt", "Caja tras deuda")],
                [[str(row["month"]), _pdf_amount(row.get("revenue"), b),
                  _pdf_amount(row.get("cost_of_goods_sold"), b) + " / " + _pdf_amount(row.get("operating_expenses"), b),
                  _pdf_amount(row.get("continuing_payment"), b) + " / " + _pdf_amount(row.get("new_payment"), b),
                  _pdf_amount(row.get("after_debt"), b)] for row in rows], [52, 106, 126, 125, 115], row_min=32)


def render_blueprint_pdf(report: dict, contact: dict, locale: str, created_at: datetime) -> bytes:
    """Personalized edition: actual figures and explicit gaps, never sample defaults."""
    b = Editorial(locale, report.get("branding"), created_at.strftime("%Y-%m-%d"), report.get("reference", ""))
    _pdf_cover(b, report, contact)
    if report.get("mobile"):
        _pdf_forecast(b, report)
        _pdf_funding_gap(b, report)
    else:
        _pdf_position(b, report)
        _pdf_options(b, report)
    _pdf_bank(b, report)
    _pdf_return(b, report)
    _pdf_accountant(b, report)
    if report.get("mobile"):
        _pdf_post_funding(b, report)
    _pdf_actions(b, report)
    return b.finish(sample=bool(report.get("sample")))


def render_preparation_guide(locale="en", branding=None) -> bytes:
    b = Brief(locale, branding, reference="GUIDE / 01")
    t = b.t
    b.text(
        t("The funding preparation brief", "Guía de preparación financiera"),
        26,
        True,
        NAVY,
        serif=True,
        gap=15,
    )
    b.text(
        t(
            "A practical working guide for business owners and their accountants.",
            "Una guía práctica para propietarios de negocios y sus contadores.",
        ),
        10,
        color=MUTED,
        gap=18,
    )
    sections = [
        (
            t("Prepare the evidence", "Prepare la evidencia"),
            [
                t(
                    "Start with the complete latest filed business return and schedules. A lender may request two or more years; the selected program determines the final checklist.",
                    "Comience con la última declaración comercial completa y sus anexos. El prestamista puede solicitar dos o más años; el programa determina la lista final.",
                ),
                t(
                    "Match financial statements, sales and operating-account records to the same periods.",
                    "Compare estados financieros, ventas y registros bancarios de los mismos períodos.",
                ),
            ],
        ),
        (
            t("Establish the debt picture", "Identifique las deudas"),
            [
                t(
                    "List term loans and active MCAs, balances, payment amounts and frequency. Mark unknown figures for confirmation.",
                    "Anote préstamos a plazo y MCA activos, saldos, pagos y frecuencia. Marque lo desconocido para confirmarlo.",
                ),
                t(
                    "Compare gross financing with net proceeds and the full repayment cost, including fees.",
                    "Compare el financiamiento bruto, efectivo neto y costo total de pago, incluidos cargos.",
                ),
            ],
        ),
        (
            t("Plan with your accountant", "Planifique con su contador"),
            [
                t(
                    "Substantiate potential lender add-backs. A deductible expense is not automatically an accepted underwriting adjustment.",
                    "Respalde los posibles ajustes crediticios. Un gasto deducible no es automáticamente un ajuste aceptado.",
                ),
                t(
                    "Set supportable next-return earnings targets. Keep filed results, documented adjustments and hypothetical projections separate.",
                    "Establezca objetivos justificables para la próxima declaración. Separe resultados declarados, ajustes documentados y proyecciones hipotéticas.",
                ),
            ],
        ),
    ]
    for index, (heading, items) in enumerate(sections, 1):
        b.section(index, heading)
        b.bullets(items)
    _dos_donts(b, 4)
    b.text(
        t(
            "Educational guidance only. Program requirements vary; review tax matters with your accountant and financing with the lending team.",
            "Guía educativa. Los requisitos varían; revise los asuntos fiscales con su contador y el financiamiento con el equipo de crédito.",
        ),
        7.8,
        color=MUTED,
    )
    return b.finish()
