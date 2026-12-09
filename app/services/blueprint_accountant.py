"""Private, deterministic accountant discussion worksheet; no tax advice or approval.

Values are owner-confirmed assessment inputs. Matching source facts add provenance,
not underwriting acceptance. No personal or account identifiers enter this payload.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def accountant_worksheet(answers, current, evidence=None, *, locale="en", today: date | None = None):
    evidence = evidence or {}
    def t(en, es):
        return es if locale == "es" else en

    def form_value(value):
        if not isinstance(value, str):
            return None
        return {"1120s": "1120s", "1120-s": "1120s", "1065": "1065", "1120": "1120", "schedule_c": "schedule_c", "schedule c": "schedule_c"}.get(value.strip().casefold())
    proposed = evidence.get("suggested_answers") or {}
    metadata = evidence.get("sources") or {}
    tax = evidence.get("tax_evidence") or {}
    sections, conflicts = [], []

    def source_for(key, reference):
        source = metadata.get(key) or {}
        if not source:
            return []
        result = {"reference": t(reference, "Fuente bancaria 1" if reference == "Bank source 1" else "Declaración fuente 1")}
        page = source.get("page")
        if isinstance(page, int) and not isinstance(page, bool) and 1 <= page <= 10000:
            result["page"] = page
        form = proposed.get("tax_form")
        form = form_value(form)
        if reference == "Return source 1" and form:
            result["form"] = {"1120s": "1120-S", "schedule_c": "Schedule C"}.get(form, form)
        # Only a tax line designator is safe to repeat; never a raw source quote.
        line = re.search(r"\b(?:line|línea)\s+(\d{1,3}[a-z]?)\b", str(source.get("line_label") or ""), re.I)
        if line:
            result["line"] = line.group(1)
        return [result]

    def fact(key, label, *, unit="currency"):
        value = _number(answers.get(key)) if unit != "text" else answers.get(key)
        if unit == "text" and key == "tax_form":
            value = form_value(value)
        if unit == "count" and value is not None and (int(value) != value or not 1 <= value <= 9999):
            value = None
        source_value = form_value(proposed.get(key)) if key == "tax_form" else proposed.get(key)
        mismatch = value is not None and source_value is not None and value != source_value
        state = "conflict" if mismatch or tax.get("status") == "conflict" else "confirmed" if value is not None else "pending"
        note = (t("Confirmed input differs from the selected return. Reconcile before relying on it.", "El dato confirmado difiere de la declaración seleccionada. Concílielo antes de usarlo.") if mismatch else
                t("Latest return sources require reconciliation; no filing figure is proposed.", "Las declaraciones más recientes requieren conciliación; no se propone una cifra fiscal.") if state == "conflict" else
                t("Owner-confirmed assessment input; source match is not lender acceptance.", "Dato confirmado por el titular; coincidir con una fuente no implica aceptación del prestamista.") if value is not None else
                t("Confirm this item from the return and supporting schedules.", "Confirme este dato con la declaración y sus anexos."))
        row = {"key": key, "label": label, "value": value, "unit": unit, "state": state, "note": note,
               "sources": source_for(key, "Return source 1") if source_value is not None else []}
        if source_value is not None:
            row["source_value"] = source_value
        if mismatch:
            conflicts.append({"key": key, "label": label, "detail": note})
        return row

    bank_rows = answers.get("bank_months")
    bank_rows = bank_rows if isinstance(bank_rows, list) else []
    bank_rows = [row for row in bank_rows if isinstance(row, dict) and isinstance(row.get("month"), str)
                 and re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", row["month"])][-12:]
    closed_before = (today or datetime.now(ZoneInfo("America/New_York")).date()).strftime("%Y-%m")
    if any(row["month"] >= closed_before for row in bank_rows):
        conflicts.append({"key": "bank_period", "label": t("Closed bank months only", "Solo meses bancarios cerrados"),
                          "detail": t("Current and future months are excluded from this worksheet and its deposit totals.", "Los meses actuales y futuros se excluyen de esta hoja y de sus totales de depósitos.")})
    bank_rows = [row for row in bank_rows if row["month"] < closed_before]
    bank_rows.sort(key=lambda row: row["month"])
    bank_sources = {row.get("month"): row for row in proposed.get("bank_months", []) if isinstance(row, dict)}
    rows = []
    unique = len({row["month"] for row in bank_rows}) == len(bank_rows)
    totals = {key: [] for key in ("deposits", "excluded_deposits", "eligible_deposits")}
    for index, row in enumerate(bank_rows):
        gross, excluded, eligible = (_number(row.get(key)) for key in ("deposits", "excluded_deposits", "eligible_deposits"))
        complete = row.get("complete_month") is not False and unique
        invalid = (not complete or any(value is not None and value < 0 for value in (gross, excluded, eligible))
                   or gross is not None and any(value is not None and value > gross for value in (excluded, eligible))
                   or all(value is not None for value in (gross, excluded, eligible)) and abs(gross - excluded - eligible) > 0.01)
        if invalid:
            conflicts.append({"key": "bank_" + row["month"], "label": row["month"],
                              "detail": t("Reconcile incomplete, duplicate or inconsistent deposit amounts.", "Concilie los depósitos incompletos, duplicados o inconsistentes.")})
        derived = eligible is None and gross is not None and excluded is not None and not invalid
        if derived:
            eligible = round(gross - excluded, 2)
        for key, value, label in (("deposits", gross, t("Gross deposits", "Depósitos brutos")),
                                  ("excluded_deposits", excluded, t("Confirmed non-sales inflows", "Entradas no comerciales confirmadas")),
                                  ("eligible_deposits", eligible, t("Eligible business deposits", "Depósitos comerciales elegibles"))):
            state = "conflict" if invalid else "pending" if value is None else "calculated" if key == "eligible_deposits" and derived else "confirmed"
            expected = _number(bank_sources.get(row["month"], {}).get(key))
            match = expected is not None and value == expected
            mismatch = expected is not None and value is not None and value != expected
            if mismatch:
                state = "conflict"
                conflicts.append({"key": "bank_" + row["month"] + "_" + key, "label": row["month"] + " | " + label,
                                  "detail": t("Confirmed bank input differs from the current selected source.", "El dato bancario confirmado difiere de la fuente seleccionada.")})
            note = (t("Confirm transfers, loan proceeds, owner contributions, refunds and other non-sales items; do not assume zero exclusions.",
                      "Confirme transferencias, préstamos, aportes del propietario, reembolsos y otras entradas no comerciales; no suponga exclusiones de cero.") if key == "excluded_deposits" else
                    t("Gross deposits less confirmed exclusions; this is not tax profit.", "Depósitos brutos menos exclusiones confirmadas; no son ganancias fiscales.") if key == "eligible_deposits" else
                    t("Selected account and reported period only; accounts are not combined.", "Solo la cuenta seleccionada y el período indicado; no se combinan cuentas."))
            rows.append({"key": row["month"] + "_" + str(index) + "_" + key, "label": row["month"] + " | " + label,
                         "value": value if not invalid else None, "unit": "currency", "state": state, "note": note,
                         "sources": source_for("bank_months", "Bank source 1") if match or mismatch else [],
                         **({"source_value": expected} if expected is not None else {})})
            totals[key].append(value if not invalid else None)
    summary_rows = []
    for key, values in totals.items():
        value = round(sum(values), 2) if values and all(value is not None for value in values) else None
        label = {"deposits": t("Gross deposits for listed months", "Depósitos brutos de los meses indicados"),
                 "excluded_deposits": t("Non-sales inflows for listed months", "Entradas no comerciales de los meses indicados"),
                 "eligible_deposits": t("Eligible deposits for listed months", "Depósitos elegibles de los meses indicados")}[key]
        summary_rows.append({"key": "total_" + key, "label": label, "value": value, "unit": "currency",
                        "state": "calculated" if value is not None else "pending",
                        "note": t("Sum of confirmed listed months, without annualizing or aggregating other accounts.", "Suma de los meses confirmados, sin anualizar ni agregar otras cuentas."), "sources": []})
    rows = summary_rows + rows
    bank_conflict = bool(evidence.get("bank_conflicts")) or bool(evidence.get("bank_account_selection_required"))
    if bank_conflict:
        conflicts.append({"key": "bank_sources", "label": t("Bank source selection", "Selección bancaria"),
                          "detail": t("Choose one account and reconcile overlapping source months before confirming amounts.", "Seleccione una cuenta y concilie los meses superpuestos antes de confirmar cifras.")})
    sections.append({"key": "bank_reconciliation", "title": t("Bank deposits reconciliation", "Conciliación de depósitos bancarios"),
                     "status": "conflict" if bank_conflict or any(row["state"] == "conflict" for row in rows) else "ready" if bank_rows and all(row["value"] is not None for row in rows) else "pending",
                     "period_label": (bank_rows[0]["month"] + " - " + bank_rows[-1]["month"]) if bank_rows else t("Bank period pending", "Período bancario pendiente"),
                     "rows": rows, "notes": [t("Deposits are cash inflows, not filed sales, profit or accepted EBITDA. Timing, receivables and non-sales items may explain differences. Compare deposits with filed receipts only after matching entity, account coverage and exact reporting dates; no unmatched-period subtraction is made.", "Los depósitos son entradas de efectivo, no ventas declaradas, ganancias ni EBITDA aceptado. Los plazos, cuentas por cobrar y entradas no comerciales pueden explicar diferencias. Compare depósitos con cobros declarados solo tras confirmar entidad, cuentas y fechas exactas; no se restan períodos distintos.")]})
    tax_rows = [fact("tax_form", t("Return form", "Formulario fiscal"), unit="text"),
                fact("tax_year", t("Filed tax year", "Año fiscal declarado"), unit="count"),
                fact("period_months", t("Reporting months", "Meses del período"), unit="count"),
                fact("annual_revenue", t("Filed business receipts / sales", "Cobros / ventas declarados")),
                fact("tax_income", t("Filed business profit measure", "Medida de ganancias declaradas")),
                fact("interest", t("Current-period interest deduction", "Deducción de intereses del período")),
                fact("depreciation", t("Current-period depreciation deduction", "Deducción de depreciación del período")),
                fact("amortization", t("Current-period amortization deduction", "Deducción de amortización del período"))]
    if tax.get("status") == "conflict" or tax.get("unresolved_sources"):
        conflicts.append({"key": "tax_sources", "label": t("Return source review", "Revisión de declaraciones"),
                          "detail": t("Review the form, entity, period and latest-year source conflicts; ambiguous figures remain unproposed.", "Revise formulario, entidad, período y conflictos del año más reciente; no se proponen cifras ambiguas.")})
    sections.append({"key": "filed_return", "title": t("Latest filed return and deduction support", "Última declaración y respaldo de deducciones"),
                     "status": "conflict" if any(row["state"] == "conflict" for row in tax_rows) else "ready" if all(row["value"] is not None for row in tax_rows[:5]) else "pending",
                     "period_label": " - ".join(str(value) for value in (tax.get("period_start"), tax.get("period_end")) if value) or t("Exact source period pending", "Período exacto pendiente"),
                     "rows": tax_rows, "notes": [t("A calendar tax year alone does not establish a full 12-month return. A lender adjustment changes only its analysis; it does not change the filed deduction or taxable income.", "El año fiscal por sí solo no demuestra un período de 12 meses. Un ajuste crediticio modifica solo el análisis del prestamista; no cambia la deducción ni el ingreso fiscal declarados.")]})
    targets = []
    for program in current.get("program_results", []):
        target, bridge = program.get("required_annual_earnings") or {}, program.get("earnings_bridge") or {}
        enabled = bool((program.get("readiness") or {}).get("capabilities", {}).get("future_planning"))
        within = target.get("within_program_amount_limits") is True
        valid = enabled and within and program.get("criteria_version") is not None and program.get("terms_version") is not None
        low, high = (_number(target.get(key)) if valid else None for key in ("minimum", "maximum"))
        baseline = _number(bridge.get("qualifying_annual_earnings"))
        source_conflict = any(item["key"] in {"tax_income", "period_months", "tax_sources", *bridge.get("allowed_addbacks", [])} for item in conflicts)
        if source_conflict:
            baseline = None
        ready = low is not None and high is not None and baseline is not None
        targets.append({"program_key": program.get("program_key"), "program_name": program.get("program_name"),
                        "criteria_version": program.get("criteria_version"), "terms_version": program.get("terms_version"),
                        "target_earnings_min": low, "target_earnings_max": high, "current_qualifying_earnings": baseline,
                        "additional_earnings_needed_min": round(max(0, low - baseline), 2) if ready else None,
                        "additional_earnings_needed_max": round(max(0, high - baseline), 2) if ready else None,
                        "allowed_addbacks": bridge.get("allowed_addbacks", []),
                        "status": "conditional" if ready else "pending",
                        "note": t("Conditional qualifying-cash-flow target under the listed policy versions, including continuing debt. Discuss supportable future operating earnings; no deduction change or tax liability is calculated.", "Objetivo condicional de flujo elegible según estas versiones, incluidas deudas vigentes. Revise ganancias operativas futuras justificables; no se calcula un cambio de deducciones ni obligación fiscal.") if ready else
                                t("Pending approved future-planning policy, an in-range goal, complete annual earnings, or source reconciliation. No rate, DSCR or tax figure is assumed.", "Pendiente de política aprobada, objetivo dentro del rango, ganancias anuales completas o conciliación. No se supone tasa, DSCR ni cifra fiscal.")})
    numeric_targets = [target for target in targets if target["target_earnings_min"] is not None]
    pending_count = len(targets) - len(numeric_targets)
    if numeric_targets:
        targets = numeric_targets
    elif targets:
        requested = _number(answers.get("requested_amount") or answers.get("requested_2027_amount"))
        amount_fit = []
        for program in current.get("program_results", []):
            limits = program.get("published_amount_limits") or {}
            low, high = _number(limits.get("minimum")), _number(limits.get("maximum"))
            if requested is not None and low is not None and high is not None and low <= requested <= high:
                amount_fit.append(program.get("program_key"))
        # A representative pending row is educational context, never program
        # selection or an inference that a stated amount will be available.
        preferred = next((key for key in amount_fit if key == "small_business_jumbo_term"), None)
        representative = next((target for target in targets if target["program_key"] == preferred), None) if preferred else None
        representative = representative or next((target for target in targets if target["program_key"] in amount_fit), None)
        targets = [representative] if representative else []
    prompts = [
        ("bank_records", t("Classify bank inflows", "Clasifique entradas bancarias"), t("Reconcile deposits to sales records by matching periods. Identify transfers, borrowed funds and owner contributions with source records, not blanket deductions from deposits.", "Concilie depósitos con ventas del mismo período. Identifique transferencias, fondos prestados y aportes con documentos, sin exclusiones generales.")),
        ("lawful_deductions", t("Review lawful deductions and records", "Revise deducciones legales y registros"), t("Ask your accountant whether each claimed expense is ordinary, necessary, correctly classified and documented. Do not omit a legitimate expense or change a filed return merely to improve financing figures.", "Consulte si cada gasto es ordinario, necesario, bien clasificado y documentado. No omita gastos legítimos ni cambie declaraciones solo para mejorar cifras financieras.")),
        ("addback_support", t("Separate lender add-backs from tax treatment", "Separe ajustes crediticios del tratamiento fiscal"), t("Bring interest schedules, depreciation schedules and amortization detail. Only adjustments explicitly allowed by each approved program can enter its conditional earnings bridge; undocumented or unknown values stay pending.", "Prepare anexos de intereses, depreciación y amortización. Solo ajustes permitidos expresamente por cada programa entran en su cálculo condicional; valores desconocidos o sin respaldo quedan pendientes.")),
        ("continuing_debt", t("Confirm continuing obligations", "Confirme obligaciones vigentes"), t("Prepare current payment and balance schedules, liens and expected continuing obligations. Do not assume debt disappears when funding arrives.", "Prepare calendarios de pagos y saldos, gravámenes y obligaciones que continuarán. No suponga que la deuda desaparece al recibir fondos.")),
        ("scope", t("Confirm the business and reporting scope", "Confirme la entidad y el alcance"), t("Identify all relevant accounts and entities, any intercompany transfers and whether consolidated statements are needed. Review each source before combining anything; this worksheet does not aggregate accounts or entities.", "Identifique cuentas y entidades, transferencias entre ellas y si se necesitan estados consolidados. Revise las fuentes antes de combinar datos; esta hoja no agrega cuentas ni entidades.")),
        ("future_operations", t("Plan supportable next-return earnings", "Planifique ganancias futuras justificables"), t("Discuss operating revenue, expense support and the next unfiled reporting period. Future adjustments require their own support; current deductions are not automatically carried into a forecast.", "Revise ingresos operativos, respaldo de gastos y el próximo período sin declarar. Los ajustes futuros requieren su propio respaldo; las deducciones actuales no se trasladan automáticamente.")),
    ]
    return {"version": 1, "title": t("Your accountant discussion worksheet", "Su hoja de conversación con el contador"),
            "summary": t("Reconcile confirmed bank activity, filed business figures and conditional program targets before planning the next return.", "Concilie actividad bancaria confirmada, cifras declaradas y objetivos condicionales antes de planificar la próxima declaración.")
                       + (t(" Programs without numeric targets remain pending; review their existing program statuses.", " Los programas sin objetivos numéricos siguen pendientes; revise sus estados.") if pending_count else ""),
            "status": "conflict" if conflicts else "ready" if all(section["status"] == "ready" for section in sections) else "pending",
            "pending_program_count": pending_count,
            "sections": sections, "next_return_targets": targets,
            "planning_note": t("Programs without numeric targets remain pending. A displayed pending example reflects published amount bounds only and does not select or recommend a product.", "Los programas sin objetivos numéricos siguen pendientes. Un ejemplo pendiente solo refleja límites publicados y no selecciona ni recomienda un producto."),
            "review_prompts": [{"key": key, "title": title, "detail": detail} for key, title, detail in prompts],
            "conflicts": conflicts,
            "disclosures": [t("Owner confirmation is not verification, accepted underwriting EBITDA, approval or an offer. Missing facts remain unknown.", "La confirmación del titular no equivale a verificación, EBITDA aceptado, aprobación ni oferta. Los datos faltantes siguen desconocidos."),
                            t("This is an educational CPA discussion guide. It does not calculate taxes or direct changes to lawful deductions or filed returns.", "Esta guía educativa apoya la conversación con su contador. No calcula impuestos ni indica cambios a deducciones legales o declaraciones presentadas.")]}
