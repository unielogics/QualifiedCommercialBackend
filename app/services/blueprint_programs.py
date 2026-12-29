"""Published, versioned term-program capability checks and financial illustrations.

Configuration readiness is independent of a client's missing evidence. No
illustrative rate, coverage ratio, fee or lender sizing rule is supplied here.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.schemas.funding_program import (
    PRIVATE_COMMERCIAL_PROGRAM_KEYS,
    FundingProgramAnalysisConfig,
    FundingProgramReadiness,
)
from app.services.funding_resource_calculations import money, number, payment, present_value
from app.services.program_rules import ProgramRuleError, evaluate_rules, validate_rules

VERSION = "published_term_programs_v1"
CAPABILITIES = ("screening", "capacity", "payment", "future_planning")


def _value(row, key: str, default=None):
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def _config(terms) -> FundingProgramAnalysisConfig | None:
    raw = _value(terms, "analysis_config")
    if raw is None:
        return None
    return FundingProgramAnalysisConfig.model_validate(raw)


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value) if value else None
    except (ValueError, TypeError):
        return None


def program_readiness(program, *, today: date | None = None) -> FundingProgramReadiness:
    """Pure checks over published configuration, never over borrower inputs."""
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    criteria = _value(program, "published_version")
    terms = _value(program, "published_commercial_terms")
    scopes = [scope for scope in _value(program, "scopes", []) if _value(scope, "is_active", True)]
    applicable = any(_value(scope, "vertical") == "main_street" for scope in scopes)
    key = _value(program, "program_key", "")
    if (not applicable or key in PRIVATE_COMMERCIAL_PROGRAM_KEYS or key.startswith("arf_")
            or "mca" in key or key in {"merchant_cash_advance", "revenue_based_financing"}):
        return FundingProgramReadiness(status="not_applicable", capabilities=dict.fromkeys(CAPABILITIES, False))
    issues: list[dict] = []

    def issue(code: str, message: str, target: str, *caps: str):
        for capability in caps:
            issues.append({"code": code, "message": message, "target": target, "capability": capability})

    if _value(program, "status") != "active":
        issue("program_inactive", "Program is retired or unavailable for new analysis.", "Program availability", *CAPABILITIES)
    rules = _value(criteria, "rules", {})
    try:
        if not criteria or _value(criteria, "status") != "published" or not rules.get("fit"):
            raise ProgramRuleError("Publish approved eligibility checks before enabling screening.")
        validate_rules(rules, enforce_supported_fields=True)
        if rules.get("unresolved_review_items"):
            raise ProgramRuleError("Resolve imported policy review items before enabling analysis.")
    except (ProgramRuleError, AttributeError, TypeError) as exc:
        issue("criteria_unavailable", str(exc), "Eligibility checks", *CAPABILITIES)
    financial_caps = ("capacity", "payment", "future_planning")
    if terms is None or _value(terms, "status") != "published":
        issue("terms_unpublished", "Publish reviewed commercial terms before calculating a range.", "Commercial terms", *financial_caps)
    else:
        effective = _as_date(_value(terms, "effective_date"))
        if not effective or effective > today or not str(_value(terms, "source_reference", "") or "").strip():
            issue("terms_source", "Commercial terms need a policy source and an effective date valid today.", "Commercial terms", *financial_caps)
        for field in ("minimum_amount", "maximum_amount", "minimum_term_months", "maximum_term_months"):
            if _value(terms, field) is None:
                issue("terms_range", "Publish complete amount and repayment-term limits.", "Commercial terms", *financial_caps)
                break
        lo, hi = _value(terms, "minimum_term_months"), _value(terms, "maximum_term_months")
        if lo is not None and hi is not None and (lo > hi or hi < 24 or lo > 120):
            return FundingProgramReadiness(status="not_applicable", capabilities=dict.fromkeys(CAPABILITIES, False))
        minimum, maximum = _value(terms, "minimum_amount"), _value(terms, "maximum_amount")
        if minimum is not None and maximum is not None and (minimum < 0 or maximum <= 0 or minimum > maximum):
            issue("amount_range_invalid", "Correct the published financing amount limits.", "Commercial terms", *financial_caps)
    try:
        config = _config(terms)
    except ValidationError:
        config = None
        issue("analysis_invalid", "Calculation configuration is invalid; review its saved values.", "Blueprint calculation", *financial_caps)
    if config is None:
        issue("analysis_missing", "Add an approved calculation policy; generic assumptions are never substituted.", "Blueprint calculation", *financial_caps)
    else:
        if not config.policy_source or not config.policy_source.strip():
            issue("analysis_source", "Identify the approved source for this calculation policy.", "Blueprint calculation", *financial_caps)
        if config.amortization != "level_payment" or _value(terms, "pricing_basis") != "interest_rate":
            issue("payment_model", "A supported level-payment interest-rate model is required. APR and factors cannot substitute for note interest.", "Blueprint calculation", *financial_caps)
        if config.pricing_mode == "fixed":
            if _value(terms, "minimum_pricing") is None or _value(terms, "maximum_pricing") is None:
                issue("pricing_missing", "Publish both ends of the supported note-interest range.", "Commercial terms", *financial_caps)
        elif config.pricing_mode == "indexed":
            if (not config.index_name or config.index_rate_pct is None or config.minimum_margin_pct is None
                    or config.maximum_margin_pct is None or not config.index_as_of or not config.index_valid_through
                    or not config.index_as_of <= today <= config.index_valid_through):
                issue("index_unavailable", "Supply the approved index, margins and an observation/validity period covering today.", "Blueprint calculation", *financial_caps)
        else:
            issue("pricing_model", "Choose an approved fixed or indexed pricing model.", "Blueprint calculation", *financial_caps)
        if config.fee_treatment is None:
            issue("fee_missing", "Specify how all modeled fees affect principal and proceeds, including explicit no-fee treatment.", "Blueprint calculation", *financial_caps)
        elif config.fee_treatment != "none" and (config.fee_basis is None or any(value is None for value in (
                config.minimum_fee_pct, config.maximum_fee_pct, config.minimum_fixed_fee, config.maximum_fixed_fee))):
            issue("fee_incomplete", "Supply fee basis, percentage range and fixed-fee range; enter zero explicitly where appropriate.", "Blueprint calculation", *financial_caps)
        elif config.fee_treatment == "none" and (_value(terms, "qc_fee_default_percent") or 0) > 0:
            issue("fee_conflict", "The no-fee model conflicts with the configured QC fee. Include every modeled fee explicitly.", "Blueprint calculation", *financial_caps)
        sizing_caps = ("capacity", "future_planning")
        financial_limits = _value(criteria, "financial_limits")
        if _value(financial_limits, "minimum_annual_ebitda") is not None and config.earnings_basis is None:
            issue("financial_limit_basis", "Define eligible earnings before applying the published annual EBITDA minimum.", "Blueprint calculation", *sizing_caps)
        if config.sizing_method is None:
            issue("sizing_missing", "Choose an approved capacity-sizing method.", "Blueprint calculation", *sizing_caps)
        if config.sizing_method in {"dscr", "dscr_and_revenue"}:
            if config.minimum_dscr is None or config.earnings_basis is None:
                issue("earnings_model", "Specify the program's minimum coverage and eligible earnings definition.", "Blueprint calculation", *sizing_caps)
        bank_based = config.revenue_basis == "bank_deposits" and config.sizing_method in {"revenue_percentage", "dscr_and_revenue"}
        if (bank_based or config.bank_checks) and config.bank_lookback_months is None:
            issue("bank_period_missing", "Choose the approved bank-statement lookback period.", "Bank statement checks", *sizing_caps)
        if any(check.minimum is None and check.maximum is None for check in config.bank_checks):
            issue("bank_check_limits", "Set at least one approved limit for each enabled bank check; unchecked metrics are not required.", "Bank statement checks", *sizing_caps)
        if config.sizing_method in {"revenue_percentage", "dscr_and_revenue"}:
            if config.revenue_multiplier is None or config.debt_balance_treatment is None:
                issue("revenue_model", "Specify the approved annual-revenue multiplier and existing-balance treatment.", "Blueprint calculation", *sizing_caps)
    caps = {cap: not any(row["capability"] == cap for row in issues) for cap in CAPABILITIES}
    return FundingProgramReadiness(
        status="ready" if all(caps.values()) else "partial" if caps["screening"] else "blocked",
        capabilities=caps, issues=issues, criteria_version=_value(criteria, "version"),
        terms_version=_value(terms, "version"), checked_at=datetime.now(UTC),
    )


def _rates(config, terms) -> tuple[float, float]:
    if config.pricing_mode == "indexed":
        return config.index_rate_pct + config.minimum_margin_pct, config.index_rate_pct + config.maximum_margin_pct
    return float(_value(terms, "minimum_pricing")), float(_value(terms, "maximum_pricing"))


def _net(principal: float, fee: float, fixed: float, config) -> float:
    if config.fee_treatment == "none":
        return principal
    return max(0, (principal - fixed) / (1 + fee / 100) if config.fee_basis == "net_proceeds"
               else principal * (1 - fee / 100) - fixed)


def _debt(answers: dict) -> tuple[float | None, float | None]:
    debts = answers.get("debts")
    if debts is None and answers.get("no_debt") is True:
        debts = []
    if debts is None:
        return (number(answers.get("current_monthly_debt_payments")),
                number(answers.get("total_business_debt_balance")))
    if not isinstance(debts, list) or len(debts) > 50:
        return None, None
    monthly, balances = 0.0, 0.0
    payments_known, balances_known = True, True
    for row in debts:
        if not isinstance(row, dict):
            return None, None
        amount, balance = number(row.get("payment")), number(row.get("balance"))
        frequency = {"daily": 21, "weekly": 52 / 12, "monthly": 1}.get(row.get("frequency"))
        if amount is None or frequency is None:
            payments_known = False
        else:
            monthly += amount * frequency
        if balance is None:
            balances_known = False
        else:
            balances += balance
    return monthly if payments_known else None, balances if balances_known else None


def analyze_program(program, answers: dict, *, quote_only: bool = False, today: date | None = None) -> dict:
    """Model gross note principal. These are conditional illustrations, not fit decisions."""
    readiness = program_readiness(program, today=today)
    terms = _value(program, "published_commercial_terms")
    result = {"program_key": _value(program, "program_key"), "program_name": _value(program, "name"),
              "criteria_version": readiness.criteria_version, "terms_version": readiness.terms_version,
              "effective_date": str(_value(terms, "effective_date")) if _value(terms, "effective_date") else None,
              "readiness": readiness.model_dump(mode="json"), "scenarios": [], "missing_information": [],
              "required_annual_earnings": None, "rule_state": "unknown", "screening_reasons": [],
              "status": "needs_information", "disclosures": [
                  "Conditional illustration of gross note principal; lender review and evidence are required.",
                  "Bank deposits are not business earnings. Proposed add-backs remain subject to program acceptance."]}
    result["published_amount_limits"] = {
        "minimum": number(_value(terms, "minimum_amount")),
        "maximum": number(_value(terms, "maximum_amount")),
    }
    try:
        config = _config(terms)
    except ValidationError:
        config = None
    if config is not None:
        uses_earnings = config.sizing_method in {"dscr", "dscr_and_revenue"}
        uses_revenue = config.sizing_method in {"revenue_percentage", "dscr_and_revenue"}
        bank_based = uses_revenue and config.revenue_basis == "bank_deposits"
        result["input_requirements"] = {
            "tax_earnings": uses_earnings or _value(_value(_value(program, "published_version"), "financial_limits"), "minimum_annual_ebitda") is not None,
            "reported_revenue": uses_revenue and not bank_based,
            "bank_statements": bank_based or bool(config.bank_checks),
            "bank_lookback_months": config.bank_lookback_months,
            "debt_payments": uses_earnings,
            "debt_balances": uses_revenue and config.debt_balance_treatment == "subtract",
        }
        result["bank_metrics"] = {}
        result["bank_check_results"] = []
    capability = "payment" if quote_only else "future_planning" if answers.get("scenario_basis") == "prospective" else "capacity"
    if not readiness.capabilities.get(capability):
        return result
    if config.pricing_mode == "indexed":
        result["disclosures"].append("Indexed payments and total repayment assume the approved index stays unchanged; future rates and payments can change.")
    rates = _rates(config, terms)
    months = (max(24, _value(terms, "minimum_term_months")), min(120, _value(terms, "maximum_term_months")))
    minimum, maximum = float(_value(terms, "minimum_amount")), float(_value(terms, "maximum_amount"))
    requested = number(answers.get("requested_amount") or answers.get("requested_2027_amount"))
    retained, balances = _debt(answers)
    profit = number(answers.get("tax_income"), negative=True)
    period = number(answers.get("period_months"))
    annual = profit if profit is not None and period == 12 else None
    if result["input_requirements"]["tax_earnings"] and annual is not None and config.earnings_basis == "profit_plus_addbacks":
        addbacks = [number(answers.get(key), negative=False) for key in config.allowed_addbacks]
        if any(value is None for value in addbacks):
            annual = None
            result["missing_information"].append("Confirm each program-allowed add-back, including explicit zero amounts.")
        else:
            annual += sum(addbacks)
    # Educational bridge from confirmed inputs only, under this exact approved
    # policy. It does not accept a source or establish underwriting EBITDA.
    if uses_earnings:
        allowed = list(config.allowed_addbacks) if config.earnings_basis == "profit_plus_addbacks" else []
        result["earnings_bridge"] = {
            "basis": config.earnings_basis,
            "reported_profit": profit,
            "period_months": period,
            "allowed_addbacks": allowed,
            "confirmed_addbacks": {key: number(answers.get(key), negative=False) for key in allowed},
            "qualifying_annual_earnings": money(annual) if annual is not None else None,
            "continuing_monthly_debt_payments": retained,
            "source_acceptance": "owner_confirmed_assessment_only",
        }
    revenue = number(answers.get("annual_revenue"))
    sizing_revenue = revenue
    if not quote_only and (bank_based or config.bank_checks):
        from app.services.blueprint_bank_metrics import BANK_METRIC_LABELS, bank_metrics

        metrics, missing = bank_metrics(answers, config.bank_lookback_months,
            today=today or datetime.now(ZoneInfo("America/New_York")).date())
        selected_metrics = {check.metric for check in config.bank_checks} | ({"annualized_eligible_deposits"} if bank_based else set())
        result["bank_metrics"] = {key: value for key, value in metrics.items() if key in selected_metrics or key in {"months", "period_start", "period_end"}}
        result["missing_information"].extend(missing)
        if bank_based:
            sizing_revenue = metrics.get("annualized_eligible_deposits")
            result["disclosures"].append("This program sizes from confirmed eligible business deposits annualized from its selected bank period. Deposits are not tax income or EBITDA.")
            if sizing_revenue is None and not missing:
                result["missing_information"].append("Confirm eligible business deposits or explicit non-revenue exclusions for each selected month; loan proceeds and transfers must not be counted as business revenue.")
        for check in config.bank_checks:
            value = metrics.get(check.metric)
            state = "unknown" if value is None else "fail" if ((check.minimum is not None and value < check.minimum)
                or (check.maximum is not None and value > check.maximum)) else "pass"
            result["bank_check_results"].append({"metric": check.metric, "value": value,
                "minimum": check.minimum, "maximum": check.maximum, "state": state})
            if state == "unknown" and not missing:
                result["missing_information"].append(f"Confirm {BANK_METRIC_LABELS[check.metric]} for every month in the selected bank period.")
            elif state == "fail":
                result["screening_reasons"].append(f"The selected {BANK_METRIC_LABELS[check.metric]} check needs review against this program's approved limits.")
        if any(check["state"] == "fail" for check in result["bank_check_results"]):
            result["status"] = "manual_review"
            return result
    if not quote_only:
        financial_limits = _value(_value(program, "published_version"), "financial_limits")
        if _value(financial_limits, "minimum_annual_ebitda") is not None and annual is None:
            result["missing_information"].append("Provide eligible annual earnings to assess the published annual EBITDA minimum.")
        if config.sizing_method in {"dscr", "dscr_and_revenue"}:
            if annual is None:
                result["missing_information"].append("Provide eligible annual business earnings and a complete 12-month reporting period.")
            if retained is None:
                result["missing_information"].append("Complete existing debt payments or confirm there is no debt.")
        if config.sizing_method in {"revenue_percentage", "dscr_and_revenue"}:
            if not bank_based and (revenue is None or period != 12):
                result["missing_information"].append("Provide annual revenue for a complete 12-month reporting period.")
            if config.debt_balance_treatment == "subtract" and balances is None:
                result["missing_information"].append("Complete existing business debt balances or confirm there is no debt.")
    elif requested is None:
        result["missing_information"].append("Enter the gross financing amount to illustrate payments.")

    # Required earnings is available even if the owner's current profit is unknown.
    if uses_earnings and requested is not None and retained is not None and config.minimum_dscr is not None:
        financial_limits = _value(_value(program, "published_version"), "financial_limits")
        minimum_earnings = _value(financial_limits, "minimum_annual_ebitda", 0) or 0
        result["required_annual_earnings"] = {
            "minimum": money(max(minimum_earnings, (payment(requested, rates[0], months[1]) + retained) * 12 * config.minimum_dscr)),
            "maximum": money(max(minimum_earnings, (payment(requested, rates[1], months[0]) + retained) * 12 * config.minimum_dscr)),
            "requested_amount": requested, "amount_basis": "gross_principal",
            "within_program_amount_limits": minimum <= requested <= maximum,
        }
    if result["missing_information"]:
        return result
    if quote_only and not minimum <= requested <= maximum:
        result["status"] = "manual_review"
        result["screening_reasons"].append("The entered gross financing amount is outside the published amount limits.")
        return result
    # Preserve the existing rule evaluator's unknown state; absence is never a pass.
    context = {**answers, "vertical": "main_street", "annual_revenue": revenue, "revenue": revenue,
               "annual_ebitda": annual, "cash_flow": annual, "debt_burden": retained,
               "requested_amount": None}
    if answers.get("business_age_years") is None:
        context["business_age_years"] = number(answers.get("years_in_business"))
    if answers.get("credit_score") is None:
        context["credit_score"] = number(answers.get("estimated_credit_score"))
    rules = _value(_value(program, "published_version"), "rules")
    band = answers.get("business_age_band")
    from app.services.blueprint_forecast import BUSINESS_AGE_BANDS

    if isinstance(band, str) and band in BUSINESS_AGE_BANDS:
        from app.services.blueprint_forecast import evaluate_business_age_band

        evaluation, age_pending = evaluate_business_age_band(rules, context, band)
        if age_pending and not quote_only:
            result["missing_information"].append("Confirm the business start date for this program’s published age requirement.")
            return result
    else:
        evaluation = evaluate_rules(rules, context)
    result["rule_state"] = evaluation.state
    result["screening_reasons"].extend(evaluation.reasons)
    if not quote_only and answers.get("public_flow_version") == 3 and evaluation.state not in ("pass", "fail"):
        result["missing_information"].append("Confirm the remaining facts required by this program’s published criteria.")
        return result
    if not quote_only and evaluation.state == "fail":
        result["status"] = "manual_review"
        return result
    if not quote_only:
        from app.services.application_programs import _catalog_scope_match

        scope_match, reasons = _catalog_scope_match(_value(program, "scopes", []), context)
        result["screening_reasons"] = list(dict.fromkeys([*result["screening_reasons"], *reasons]))
        if scope_match is False:
            result["status"] = "manual_review"
            return result
        if scope_match is None:
            result["rule_state"] = "unknown"
            if answers.get("public_flow_version") == 3:
                result["missing_information"].append("Confirm all required facts for the published program scope.")
                return result
    financial_limits = _value(_value(program, "published_version"), "financial_limits")
    minimum_earnings = _value(financial_limits, "minimum_annual_ebitda")
    if not quote_only and minimum_earnings is not None and annual is not None and annual < minimum_earnings:
        result["status"] = "manual_review"
        result["screening_reasons"].append("Current eligible earnings need review against the program's published minimum.")
        return result
    fees = (0.0, 0.0) if config.fee_treatment == "none" else (config.minimum_fee_pct, config.maximum_fee_pct)
    fixed = (0.0, 0.0) if config.fee_treatment == "none" else (config.minimum_fixed_fee, config.maximum_fixed_fee)
    for key, rate, term, fee, fixed_fee in (("conservative", rates[1], months[0], fees[1], fixed[1]),
                                           ("upper", rates[0], months[1], fees[0], fixed[0])):
        limits = [maximum]
        if quote_only:
            principal = requested
        else:
            if config.sizing_method in {"dscr", "dscr_and_revenue"}:
                budget = max(0, annual / config.minimum_dscr / 12 - retained)
                limits.append(present_value(budget, rate, term))
            if config.sizing_method in {"revenue_percentage", "dscr_and_revenue"}:
                limits.append(max(0, sizing_revenue * config.revenue_multiplier - (balances if config.debt_balance_treatment == "subtract" else 0)))
            principal = max(0, min(limits))
        if principal < minimum or principal <= 0:
            continue
        net = _net(principal, fee, fixed_fee, config)
        monthly = payment(principal, rate, term)
        result["scenarios"].append({"key": key, "annual_rate_pct": rate, "term_months": term,
            "financing_amount": money(principal), "net_cash": money(net), "monthly_payment": money(monthly),
            "total_repayment": money(monthly * term), "fee_amount": money(principal - net),
            "funding_gap": money(max(0, requested - principal)) if requested is not None else None,
            "monthly_difference": None, "factor": None, "amount_basis": "gross_principal"})
    result["status"] = "preliminary" if result["scenarios"] else "manual_review"
    if not quote_only and answers.get("public_flow_version") == 3:
        from app.services.blueprint_forecast import loan_goal_table

        result["goal_terms"] = loan_goal_table(
            requested, minimum, maximum, months, rates[1], retained, annual,
            config.minimum_dscr if config.sizing_method in {"dscr", "dscr_and_revenue"} else None,
            config.revenue_multiplier if config.sizing_method in {"revenue_percentage", "dscr_and_revenue"} else None,
            sizing_revenue, balances, config.debt_balance_treatment, config, fees[1], fixed[1],
        )
    return result


PLAYBOOK_PROGRAM_KEYS = (
    "small_business_ez_term",
    "small_business_fast_working_capital",
    "small_business_jumbo_term",
    "sba_7a",
    "sba_504",
)


def published_playbook_programs(programs):
    """Use only named programs with a complete published capacity model."""
    by_key = {_value(program, "program_key"): program for program in programs}
    return [
        by_key[key] for key in PLAYBOOK_PROGRAM_KEYS
        if key in by_key and program_readiness(by_key[key]).capabilities["capacity"]
    ]


async def build_blueprint_program_report(db, answers: dict, *, playbook_only: bool = False) -> dict:
    from app.services import funding_programs

    programs = await funding_programs.admin_catalog(db)
    if playbook_only:
        programs = published_playbook_programs(programs)
    rows = [analyze_program(program, answers) for program in programs
            if program_readiness(program).status != "not_applicable"]
    scenarios = [{**scenario, "key": f"{row['program_key']}:{scenario['key']}",
                  "program_key": row["program_key"], "program_name": row["program_name"],
                  "criteria_version": row["criteria_version"], "terms_version": row["terms_version"]}
                 for row in rows for scenario in row["scenarios"]]
    missing = list(dict.fromkeys(message for row in rows for message in row["missing_information"]))
    issues = [{"program_key": row["program_key"], **issue}
              for row in rows for issue in row["readiness"]["issues"]]
    if not rows:
        issues.append({"code": "no_published_programs", "message": "Program configuration is pending.", "target": "Funding programs"})
    status = "preliminary" if scenarios else "needs_information"
    retained, _ = _debt(answers)
    return {"version": VERSION, "goal": "term_loan", "status": status,
            "headline": "Your conditional funding scenarios" if scenarios else "Your action plan is ready; the funding range is pending",
            "summary": "Program-linked calculations use published policy and terms versions. All figures remain subject to evidence and lender review.",
            "program_results": rows, "scenarios": scenarios, "missing_information": missing,
            "configuration_issues": issues, "readiness": [],
            "metrics": {"annual_earnings": number(answers.get("tax_income"), negative=True) if number(answers.get("period_months")) == 12 else None,
                        "retained_monthly_payments": retained, "current_monthly_payments": retained,
                        "monthly_payment_capacity": None, "payoff_total": None,
                        "average_beginning_balance": None, "average_ending_balance": None,
                        "average_monthly_deposits": None, "nsf_count": None},
            "earnings_basis": "program_specific", "assumptions": {"source": "published_program_versions"},
            "application_path": "/business-funding-intake", "disclosures": [
                "This is a planning illustration, not an offer, approval or credit decision.",
                "Missing financial inputs or program configuration leave the affected range pending.",
                "Existing debt is treated under each program's selected rules. No debt payoff or refinancing is assumed."]}


async def quote_program(db, program_key: str, requested_amount: float, annual_revenue: float | None = None) -> dict:
    from fastapi import HTTPException

    from app.services import funding_programs

    rows = await funding_programs.admin_catalog(db)
    program = next((row for row in rows if row.program_key == program_key), None)
    if program is None or program_readiness(program).status == "not_applicable":
        raise HTTPException(404, "This term program is unavailable for public illustrations.")
    return analyze_program(program, {"requested_amount": requested_amount, "annual_revenue": annual_revenue}, quote_only=True)


async def configuration_health(db) -> dict:
    """Sanitized configuration diagnostics, not a network/provider success probe."""
    from sqlalchemy import select

    from app.config import get_settings
    from app.models.app_settings import AppSettings
    from app.services import blueprint_verification, funding_programs

    settings = get_settings()
    programs = await funding_programs.admin_catalog(db)
    included = [row for row in programs if row.program_key in PLAYBOOK_PROGRAM_KEYS
                and row.blueprint_readiness and row.blueprint_readiness.status != "not_applicable"]
    checks = []

    def check(key, label, ready, detail, target, *, optional=False):
        checks.append({"key": key, "name": label, "status": "ok" if ready else "warn" if optional else "fail",
                       "detail": detail, "target": target})

    ready_count = sum(row.blueprint_readiness.capabilities.get("capacity", False) for row in included)
    check("programs", "Program calculations", bool(ready_count),
          f"{ready_count} of {len(included)} Playbook term programs have a published capacity model.", "/settings?section=funding_programs")
    if 0 < ready_count < len(included):
        checks[-1]["status"] = "warn"
    check("private_storage", "Private evidence storage", bool(settings.s3_bucket),
          "Private storage is configured." if settings.s3_bucket else "Set the document storage bucket.", "/settings?section=client_access")
    secret_ready = bool(settings.resource_token_secret or settings.clerk_secret_key or settings.provider_secrets_encryption_key)
    check("room_access", "Private room access", secret_ready,
          "Room/token protection is configured." if secret_ready else "Configure private-room token protection.", "/settings?section=client_access")
    branding_row = (await db.execute(select(AppSettings).limit(1))).scalar_one_or_none()
    checks.append(blueprint_branding_health((branding_row.data or {}).get("blueprint_branding") if branding_row else None))
    email_ready = bool(settings.ses_from_address or (settings.gmail_service_account_path and settings.gmail_delegated_user))
    check("email", "Email delivery", email_ready,
          "An email delivery provider is configured." if email_ready else "Configure transactional email for room and blueprint delivery.", "/settings?section=connections")
    sms_ready = bool((settings.sms_provider == "aws" and settings.sms_origination_number and settings.sms_production)
                     or (settings.sms_provider == "twilio" and settings.twilio_account_sid
                         and (settings.twilio_messaging_service_sid or settings.twilio_from_number)
                         and (settings.twilio_auth_token or settings.twilio_api_key_secret))
                     or (settings.sms_provider == "android" and settings.relay_sms_url))
    check("sms", "Text delivery", sms_ready,
          "A text delivery provider is configured." if sms_ready else "Text verification is unavailable until its production provider is configured.", "/settings?section=connections", optional=not settings.blueprint_mobile_enabled)
    check("extraction", "Funding AI extraction", bool(settings.bedrock_enabled),
          "AI extraction is enabled." if settings.bedrock_enabled else "Automatic tax-return analysis is unavailable; source-dependent figures stay pending until analysis is enabled or reviewed tax inputs are confirmed.", "/admin/lending-ai", optional=True)
    try:
        from app.dealer_os.services import plaid_client

        plaid_environment = plaid_client.environment()
        plaid_ready = bool(plaid_client.enabled() and plaid_client.products()
                           and (settings.provider_secrets_encryption_key or settings.clerk_secret_key))
    except Exception:
        plaid_ready = False
        plaid_environment = None
    public_banking_ready = bool(plaid_ready and plaid_environment == "production" and plaid_client.assets_enabled())
    banking_ready = public_banking_ready if settings.blueprint_mobile_enabled else plaid_ready
    check("banking", "Plaid configuration", banking_ready,
          "Production Plaid Assets is configured for mobile bank evidence." if public_banking_ready
          else "Mobile bank evidence requires production Plaid Assets. Bank PDF uploads and manually entered bank amounts are unavailable in the mobile Playbook."
          if settings.blueprint_mobile_enabled else "Bank evidence products are configured." if plaid_ready
          else "Bank connection is unavailable. Source-dependent bank figures remain pending.",
          "/settings?section=client_access", optional=not settings.blueprint_mobile_enabled)
    if plaid_ready and plaid_environment != "production" and not settings.blueprint_mobile_enabled:
        checks[-1].update(status="warn", detail="Plaid is configured in sandbox. Production access is required for live client bank evidence.")
    mobile_active = blueprint_verification.configuration(settings)["enabled"]
    if mobile_active:
        launch_detail = "The public page is serving the mobile Playbook."
    elif settings.blueprint_mobile_enabled:
        launch_detail = "The launch switch is on, but visitors still see the previous flow. Check bot protection and Plaid."
    else:
        launch_detail = "The launch switch is off. The public page is serving the previous flow."
    check("mobile_playbook", "Public mobile Playbook", mobile_active, launch_detail,
          "/settings?section=funding_programs", optional=not settings.blueprint_mobile_enabled)

    waf_origin_ready = blueprint_verification.waf_proxy_configured(settings)
    waf_script_ready = blueprint_verification.waf_script_url(settings) is not None
    bot_configured = waf_origin_ready and waf_script_ready
    check("mobile_bot_check", "Playbook bot protection", bot_configured,
          "The AWS WAF challenge and web proxy credentials are configured." if bot_configured
          else "Configure the AWS WAF challenge script and matching private web proxy credentials.",
          "/settings?section=connections#public-playbook", optional=not settings.blueprint_mobile_enabled and (waf_origin_ready or waf_script_ready))
    redirect_set = bool(settings.blueprint_plaid_redirect_uri)
    check("mobile_plaid_redirect", "Playbook Plaid return URL", redirect_set,
          "The return URL is configured. Plaid registration must be verified separately." if redirect_set
          else "Register the Funding Playbook return URL in Plaid and configure it in production.",
          "/settings?section=connections#public-playbook")
    overall = "fail" if any(row["status"] == "fail" for row in checks) else "warn" if any(row["status"] == "warn" for row in checks) else "ok"
    return {"overall": overall, "checks": checks, "checked_at": datetime.now(UTC).isoformat(),
            "scope": "configuration", "ready_program_count": ready_count,
            "program_count": len(included), "note": "Configuration checks do not guarantee provider connectivity or delivery."}


def blueprint_branding_health(raw: dict | None, *, logo_available: bool | None = None) -> dict:
    from pathlib import Path

    from app.schemas.settings import BlueprintBrandingSettings

    result = {"key": "pdf_branding", "name": "Blueprint PDF branding", "target": "/settings?section=blueprint_branding"}
    if logo_available is None:
        logo_available = (Path(__file__).resolve().parents[1] / "assets" / "qc-icon.svg").is_file()
    try:
        branding = BlueprintBrandingSettings.model_validate(raw or {})
    except ValidationError:
        return {**result, "status": "fail", "detail": "Correct the company, address and support-email fields used by blueprint PDFs."}
    if not logo_available:
        return {**result, "status": "fail", "detail": "The QC logo asset is unavailable to the PDF renderer."}
    if not branding.support_phone.strip():
        return {**result, "status": "ok", "detail": "New blueprint PDFs include the company address and support email. A phone number is optional."}
    return {**result, "status": "ok", "detail": "QC logo and company contact details are configured for new blueprint versions."}
