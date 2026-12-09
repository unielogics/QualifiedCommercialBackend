"""Print-ready accountant briefs with embedded QC vector identity."""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from pathlib import Path

import fitz

NAVY = (0.043, 0.114, 0.227)
TEAL = (0.055, 0.38, 0.36)
INK = (0.12, 0.16, 0.20)
MUTED = (0.39, 0.43, 0.46)
LINE = (0.83, 0.86, 0.85)
GOLD = (0.63, 0.52, 0.34)
DEFAULT_BRANDING = {
    "company_name": "Qualified Commercial LLC",
    "address_line1": "275 Huyler St",
    "address_line2": "Hackensack, NJ 07606",
    "support_email": "support@qualifiedcommercial.com",
    "support_phone": "+18623841951",
}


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
        self.brand = {**DEFAULT_BRANDING, **(branding or {})}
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
        phone = str(self.brand.get("support_phone") or "")
        if phone == "+18623841951":
            phone = "(862) 384-1951"
        phone_line = (self.t("Text / WhatsApp: ", "SMS / WhatsApp: ") + phone) if phone else ""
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


def _accountant_worksheet(brief, worksheet, number):
    """Render the data contract without squeezing long bilingual labels into rows."""
    if not worksheet:
        return False
    b, t = brief, brief.t
    b.section(number, t("Accountant worksheet", "Hoja para su contador"))
    b.text(worksheet.get("summary"), 9)
    states = {"pending": t("Pending", "Pendiente"), "conflict": t("Review", "Revisar"),
              "confirmed": t("Confirmed input", "Dato confirmado"), "calculated": t("Calculated", "Calculado")}

    def display(row, key="value"):
        value = row.get(key)
        if value is None:
            return t("Pending", "Pendiente")
        if row.get("unit") == "currency":
            return money(value)
        if row.get("unit") == "count":
            return str(int(value))
        return {"1120s": "1120-S", "schedule_c": "Schedule C"}.get(str(value), str(value))

    for section in worksheet.get("sections", []):
        b.ensure(60)
        b.text(section.get("title"), 10, True, TEAL, gap=4)
        b.text(section.get("period_label"), 8, color=MUTED, gap=7)
        monthly = {}
        for row in section.get("rows", []):
            if section.get("key") == "bank_reconciliation" and not row["key"].startswith("total_"):
                month = row["label"].split(" | ", 1)[0]
                monthly.setdefault(month, []).append(row)
                continue
            b.text(str(row.get("label")) + ": " + display(row) + " | " + states.get(row.get("state"), ""), 8.8, gap=4)
            if row.get("state") == "conflict" and "source_value" in row:
                b.text(t("Selected source: ", "Fuente seleccionada: ") + display(row, "source_value"), 8, color=TEAL, gap=3)
            for source in row.get("sources", []):
                parts = [source.get("reference"), source.get("form")]
                if source.get("page"):
                    parts.append(t("page ", "página ") + str(source["page"]))
                if source.get("line"):
                    parts.append(t("line ", "línea ") + str(source["line"]))
                b.text(" | ".join(str(part) for part in parts if part), 7.4, color=MUTED, gap=4)
        if monthly:
            b.text(t("Month | Gross deposits | Non-sales inflows | Eligible deposits", "Mes | Depósitos brutos | Entradas no comerciales | Depósitos elegibles"), 8, True, gap=5)
            for month, rows in monthly.items():
                b.text(month + " | " + " | ".join(display(row) for row in rows)
                       + (" | " + t("Review", "Revisar") if any(row["state"] == "conflict" for row in rows) else ""), 8.5, gap=4)
            if any(row.get("sources") for row in section.get("rows", [])):
                b.text(t("Bank source 1: matched current analysis; values still require owner and accountant review.", "Fuente bancaria 1: análisis actual coincidente; las cifras requieren revisión del titular y contador."), 7.8, color=MUTED, gap=5)
        for note in section.get("notes", []):
            b.text(note, 8, color=MUTED, gap=7)
    if worksheet.get("conflicts"):
        b.text(t("Resolve before relying on the figures", "Resuelva antes de usar las cifras"), 10, True, TEAL, gap=5)
        for issue in worksheet["conflicts"]:
            b.text(str(issue.get("label")) + ": " + str(issue.get("detail")), 8.4, gap=5)
    if worksheet.get("next_return_targets"):
        b.ensure(65)
        b.text(t("Hypothetical next-return earnings discussion", "Conversación hipotética sobre ganancias futuras"), 10, True, TEAL, gap=6)
        numeric_targets = [target for target in worksheet["next_return_targets"] if target.get("target_earnings_min") is not None]
        pending_count = worksheet.get("pending_program_count", len(worksheet["next_return_targets"]) - len(numeric_targets))
        if pending_count:
            b.text(str(pending_count) + t(" program(s) remain pending for this goal. No earnings target is invented where approved policy, amount limits or annual facts are missing. Review the program statuses in the conditional scenarios section.",
                                        " programa(s) siguen pendientes para este objetivo. No se inventan objetivos cuando faltan políticas, límites o datos anuales. Revise los estados en la sección de escenarios condicionales."), 8.3, color=MUTED, gap=8)
        for target in numeric_targets:
            b.ensure(70)
            b.text(str(target.get("program_name") or target.get("program_key")), 9, True, gap=4)
            if target.get("target_earnings_min") is not None:
                b.text(t("Required qualifying annual earnings: ", "Ganancias anuales elegibles requeridas: ")
                       + money(target["target_earnings_min"]) + " - " + money(target["target_earnings_max"]), 8.7, gap=4)
            if target.get("additional_earnings_needed_min") is not None:
                b.text(t("Additional qualifying earnings versus current inputs: ", "Ganancias elegibles adicionales frente a datos actuales: ")
                       + money(target["additional_earnings_needed_min"]) + " - " + money(target["additional_earnings_needed_max"]), 8.7, gap=4)
            b.text(t("Policy ", "Política ") + str(target.get("criteria_version") or "-") + " | "
                   + t("Terms ", "Términos ") + str(target.get("terms_version") or "-"), 7.6, color=MUTED, gap=4)
            b.text(target.get("note"), 8, color=MUTED, gap=8)
    b.text(t("Bring these questions to your accountant", "Lleve estas preguntas a su contador"), 10, True, TEAL, gap=6)
    for prompt in worksheet.get("review_prompts", []):
        b.ensure(55)
        b.text(prompt.get("title"), 8.8, True, gap=3)
        b.text(prompt.get("detail"), 8.3, gap=7)
    for disclosure in worksheet.get("disclosures", []):
        b.text(disclosure, 7.8, color=MUTED, gap=5)
    return True


def render_blueprint_pdf(report: dict, contact: dict, locale: str, created_at: datetime) -> bytes:
    b = Brief(
        locale, report.get("branding"), created_at.strftime("%Y-%m-%d"), report.get("reference", "")
    )
    t = b.t
    if report.get("sample"):
        b.text(
            t("ILLUSTRATIVE SAMPLE | FICTITIOUS FIGURES", "EJEMPLO ILUSTRATIVO | CIFRAS FICTICIAS"),
            7,
            True,
            GOLD,
        )
    b.text(
        t("Your funding blueprint", "Su plan de financiamiento"), 28, True, NAVY, gap=12, serif=True
    )
    b.text(contact.get("business_name") or contact.get("name"), 15, True, NAVY, gap=5)
    b.text(
        t("Prepared for ", "Preparado para ") + str(contact.get("name") or ""),
        9,
        color=MUTED,
        gap=17,
    )
    b.text(report.get("summary"), 9.4, gap=12)
    facts = report.get("facts", {})
    b.section(1, t("Financial position at a glance", "Situación financiera resumida"))
    year = facts.get("tax_year")
    form = facts.get("tax_form")
    period = facts.get("period_months")
    source_label = " | ".join(
        str(value) for value in [year, form] if value not in (None, "", "unknown")
    )
    if period:
        source_label += " | " + str(period) + " " + t("months", "meses")
    if source_label:
        b.text(t("Return basis: ", "Base de la declaración: ") + source_label, 8, color=MUTED)
    input_requirements = [row["input_requirements"] for row in report.get("program_results", []) if row.get("input_requirements")]
    bank_only = bool(input_requirements) and all(row.get("bank_statements") and not row.get("tax_earnings") and not row.get("reported_revenue") for row in input_requirements)
    for key, label in [
        ("annual_revenue", t("Annual business revenue", "Ingresos anuales del negocio")),
        ("tax_income", t("Reported business income / loss", "Ganancia o pérdida declarada")),
        ("requested_amount", t("2027 borrowing objective", "Objetivo de financiamiento 2027")),
    ]:
        if bank_only and key in {"annual_revenue", "tax_income"} and facts.get(key) is None:
            continue
        value = money(facts.get(key))
        b.row(label, t("Pending", "Pendiente") if value == "Pending" else value)
    b.text(
        t(
            "Basis: owner-provided or confirmed extracted figures. Source documents and program treatment remain subject to review.",
            "Base: cifras del propietario o extraídas y confirmadas. Los documentos y el tratamiento de cada programa requieren revisión.",
        ),
        8,
        color=MUTED,
    )
    b.section(2, t("Program capacity scenarios", "Escenarios de capacidad por programa"))
    results = report.get("program_results", [])
    if not results:
        b.text(
            t(
                "Program-specific ranges are pending published program configuration and sufficient financial information. Your preparation actions remain available.",
                "Los rangos están pendientes de configuración publicada y datos suficientes. Sus tareas de preparación siguen disponibles.",
            )
        )
    for result in results:
        b.ensure(95)
        b.text(
            result.get("program_name") or result.get("name") or result.get("program_key"),
            11,
            True,
            NAVY,
            gap=6,
        )
        scenarios = result.get("scenarios", [])
        for key, label in [
            ("financing_amount", t("Modeled gross financing", "Financiamiento bruto estimado")),
            ("net_cash", t("Estimated net proceeds", "Efectivo neto estimado")),
            ("monthly_payment", t("Modeled monthly payment", "Pago mensual estimado")),
        ]:
            amounts = [r[key] for r in scenarios if isinstance(r.get(key), (int, float))]
            if amounts:
                b.row(label, money(min(amounts)) + " - " + money(max(amounts)))
            elif key == "financing_amount":
                b.row(label, t("Range pending", "Rango pendiente"))
        b.text(
            f"Policy {result.get('criteria_version') or '-'} | Terms {result.get('terms_version') or '-'} | {result.get('effective_date') or ''}",
            7.5,
            color=MUTED,
            gap=5,
        )
        bank = result.get("bank_metrics") or {}
        if bank.get("months"):
            b.text(t("Bank period: ", "Período bancario: ") + f"{bank.get('period_start')} - {bank.get('period_end')} ({bank['months']} " + t("months)", "meses)"), 8, color=MUTED, gap=6)
            for metric, label in [
                ("average_monthly_deposits", t("Average monthly deposits", "Depósitos mensuales promedio")),
                ("annualized_eligible_deposits", t("Annualized eligible deposits", "Depósitos elegibles anualizados")),
                ("average_monthly_withdrawals", t("Average monthly withdrawals", "Retiros mensuales promedio")),
                ("average_daily_balance", t("Average daily balance", "Saldo diario promedio")),
                ("average_ending_balance", t("Average ending balance", "Saldo final promedio")),
                ("negative_balance_days", t("Negative-balance days", "Días con saldo negativo")),
                ("nsf_or_overdraft_count", t("NSF / overdraft events", "Eventos NSF / sobregiro")),
            ]:
                if metric in bank:
                    b.row(label, str(int(bank[metric])) if metric in {"negative_balance_days", "nsf_or_overdraft_count"} else money(bank[metric]))
        for reason in (result.get("missing_information") or result.get("screening_reasons") or [])[
            :2
        ]:
            b.text(reason, 8, color=MUTED, gap=5)
    if bank_only:
        b.section(3, t("Banking preparation and next steps", "Preparación bancaria y próximos pasos"))
        b.text(t("Review the selected bank period, non-revenue exclusions and enabled bank checks with your accountant or funding team. Tax-profit changes do not change a bank-deposit sizing base.",
                 "Revise el período bancario, las exclusiones no comerciales y las verificaciones seleccionadas con su contador o equipo financiero. Los cambios en ganancias fiscales no modifican una base de depósitos bancarios."), 9)
    else:
        b.section(
            3,
            t(
                "Lending adjustments and next-return planning",
                "Ajustes crediticios y próxima declaración",
            ),
        )
        for key, label in [
            ("interest", t("Candidate interest adjustment", "Posible ajuste por intereses")),
            ("depreciation", t("Candidate depreciation adjustment", "Posible ajuste por depreciación")),
            ("amortization", t("Candidate amortization adjustment", "Posible ajuste por amortización")),
        ]:
            if facts.get(key) is not None:
                b.row(label, money(facts[key]))
        b.text(
            t(
                "Candidate adjustments require evidence and acceptance under each lender's policy. Filed results remain unchanged.",
                "Los posibles ajustes requieren evidencia y aceptación según el prestamista. Los resultados declarados se conservan.",
            ),
            8,
            color=MUTED,
        )
        b.ensure(92)
        b.text(
            str(report.get("forecast_year"))
            + " | "
            + t(
                "Prospective plan for accountant review", "Plan prospectivo para revisión del contador"
            ),
            10,
            True,
            TEAL,
        )
        for program in results:
            target = program.get("required_annual_earnings")
            if isinstance(target, dict) and target.get("within_program_amount_limits") is False:
                b.text(
                    t(
                        "The requested goal is outside this program's published amount limits. Higher earnings do not remove that limit; review other program options with your team.",
                        "El objetivo solicitado está fuera de los límites publicados de este programa. Mayores ganancias no eliminan ese límite; revise otras opciones con su equipo.",
                    )
                )
            elif isinstance(target, dict) and target.get("minimum") is not None:
                b.text(
                    str(program.get("program_name") or program.get("program_key"))
                    + ": "
                    + t("required annual earnings ", "ganancias anuales requeridas ")
                    + money(target.get("minimum"))
                    + " - "
                    + money(target.get("maximum")),
                    9,
                )
        prospective = report.get("prospective")
        if prospective:
            for program in prospective.get("program_results", []):
                amounts = [
                    r["financing_amount"]
                    for r in program.get("scenarios", [])
                    if isinstance(r.get("financing_amount"), (int, float))
                ]
                if amounts:
                    b.row(
                        t("Conditional future capacity", "Capacidad futura condicional"),
                        money(min(amounts)) + " - " + money(max(amounts)),
                    )
        else:
            b.text(
                t(
                    "Review a supportable future earnings target with your accountant to explore a conditional scenario. A projection cannot replace a required filed return.",
                    "Revise un objetivo de ganancias futuras justificable con su contador. Una proyección no sustituye una declaración presentada requerida.",
                )
            )
    has_worksheet = _accountant_worksheet(b, report.get("accountant_worksheet"), 4)
    b.section(
        5 if has_worksheet else 4,
        t("Action plan and accountant discussion", "Plan de acción y conversación con su contador"),
    )
    b.bullets(
        [a.get("label", "") if isinstance(a, dict) else str(a) for a in report.get("actions", [])]
    )
    # The personalized worksheet already contains the accountant review guide.
    if not has_worksheet:
        b.bullets(report.get("accountant_guide", []))
    _dos_donts(b, 6 if has_worksheet else 5, bank_only=bank_only)
    b.section(7 if has_worksheet else 6, t("Resources and support", "Recursos y asistencia"))
    for item in report.get("resources", []):
        b.ensure(35)
        top = b.y - 10
        b.text(item.get("label"), 9, color=TEAL, gap=4)
        if str(item.get("url", "")).startswith("https://"):
            b.page.insert_link(
                {"kind": fitz.LINK_URI, "from": fitz.Rect(44, top, 568, b.y), "uri": item["url"]}
            )
    b.text(
        t(
            "This document supports an educational funding discussion. It is not a credit decision, approval, commitment or tax-liability calculation. Financing depends on lender review, evidence, terms and availability.",
            "Este documento apoya una conversación educativa. No es decisión crediticia, aprobación, compromiso ni cálculo fiscal. El financiamiento depende de revisión, evidencia, términos y disponibilidad.",
        ),
        7.8,
        color=MUTED,
        gap=5,
    )
    return b.finish()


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
