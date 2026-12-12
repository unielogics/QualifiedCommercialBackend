"""UltraFlex v2 bank evidence screen. Read-only; unknown evidence stays manual.

This is a routing screen, not an approval or a new financial calculation engine.
Only explicit account/period facts with current evidence references can pass.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ScreenStatus = Literal["pass", "enhanced", "manual"]


def money(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value).replace(",", "").replace("$", "").strip())
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


class BankScreenConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[2] = 2
    min_qualifying_deposits: Decimal = Field(default=Decimal("30000"), gt=0)
    min_qualifying_deposit_count: int = Field(default=4, ge=1, strict=True)
    min_true_adb: Decimal = Field(default=Decimal("3000"), ge=0)
    required_periods: int = Field(default=3, ge=1, le=12, strict=True)
    max_active_mcas: int = Field(default=1, ge=0, strict=True)
    max_latest_period_age_days: int = Field(default=45, ge=1, le=90, strict=True)

    @field_validator("min_qualifying_deposits", "min_true_adb", mode="before")
    @classmethod
    def finite_amount(cls, value):
        result = money(value)
        if result is None:
            raise ValueError("A finite monetary threshold is required")
        return result


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    file_id: str
    analysis_id: str | None = None
    content_hash: str | None = None
    analysis_version: int | None = None
    document_version: int | None = None
    financial_version_id: str | None = None
    source_kind: str = "document"


class OperatingAccountPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    account_key: str
    period_start: date
    period_end: date
    complete: bool | None = Field(default=None, strict=True)
    evidence_verified: bool = Field(default=False, strict=True)
    qualifying_deposits: Decimal | None = None
    qualifying_deposit_count: int | None = Field(default=None, ge=0, strict=True)
    true_adb: Decimal | None = None
    adb_basis: str | None = None
    balance_days_observed: int | None = Field(default=None, ge=0, strict=True)
    adverse_signals: tuple[str, ...] = ()
    adverse_signals_verified: bool = Field(default=False, strict=True)
    evidence: tuple[EvidenceRef, ...] = ()

    @field_validator("qualifying_deposits", "true_adb", mode="before")
    @classmethod
    def finite_value(cls, value):
        if value is None:
            return None
        result = money(value)
        if result is None:
            raise ValueError("A finite source amount is required")
        return result


class McaObligation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    obligation_id: str | None = None
    lender_key: str | None = None
    active: bool | None = Field(default=None, strict=True)
    verified: bool = Field(default=False, strict=True)
    adverse_signals: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()


class BankScreenCheck(BaseModel):
    key: str
    status: ScreenStatus
    reason: str
    actual: str | int | None = None
    required: str | int | None = None
    period_start: date | None = None
    period_end: date | None = None
    evidence: tuple[EvidenceRef, ...] = ()


class BankScreenResult(BaseModel):
    schema_version: Literal[2] = 2
    status: ScreenStatus
    selected_account_key: str | None
    periods: tuple[OperatingAccountPeriod, ...] = ()
    checks: tuple[BankScreenCheck, ...]
    reasons: tuple[str, ...]
    active_mca_count: int | None = None
    account_choices: tuple[dict[str, str | int | bool], ...] = ()


def _has_reference(refs: tuple[EvidenceRef, ...]) -> bool:
    return bool(refs) and all(bool(ref.financial_version_id) or bool(ref.file_id and ref.analysis_id
        and re.fullmatch(r"[a-fA-F0-9]{64}", ref.content_hash or ""))
        for ref in refs)


def evaluate_bank_screen(
    periods: list[OperatingAccountPeriod | dict] | tuple[OperatingAccountPeriod | dict, ...], *,
    selected_account_key: str | None,
    active_mcas: list[McaObligation | dict] | tuple[McaObligation | dict, ...] | None = None,
    active_mcas_verified: bool = False,
    mca_evidence: tuple[EvidenceRef, ...] = (),
    adverse_signals: list[str] | tuple[str, ...] = (),
    config: BankScreenConfig | dict | None = None,
    as_of: date | None = None,
) -> BankScreenResult:
    """Evaluate a known position, never converting omitted information to zero.

    A complete, reviewed MCA position must be asserted separately: [] alone is
    not proof that no MCA exists. Unknown/adverse data takes priority over a
    verified threshold miss (manual > enhanced > pass).
    """
    policy = config if isinstance(config, BankScreenConfig) else BankScreenConfig.model_validate(config or {})
    today = as_of or date.today()
    rows = [row if isinstance(row, OperatingAccountPeriod) else OperatingAccountPeriod.model_validate(row) for row in periods]
    checks: list[BankScreenCheck] = []

    def add(key, status, reason, *, row=None, actual=None, required=None, evidence=()):
        checks.append(BankScreenCheck(key=key, status=status, reason=reason, actual=actual, required=required,
            period_start=row.period_start if row else None, period_end=row.period_end if row else None,
            evidence=row.evidence if row else evidence))

    if not selected_account_key:
        add("operating_account", "manual", "Select one verified operating account; account totals cannot be combined for this screen.")
    selected = [row for row in rows if row.account_key == selected_account_key and row.period_end < today]
    groups: dict[tuple[date, date], list[OperatingAccountPeriod]] = {}
    for row in selected:
        groups.setdefault((row.period_start, row.period_end), []).append(row)
    unique = []
    for _bounds, candidates in groups.items():
        reviewed = [row for row in candidates if row.evidence_verified and _has_reference(row.evidence)]
        complete = [row for row in reviewed if row.complete is True]
        pool = complete or reviewed or candidates
        row = max(pool, key=lambda item: sum(value is not None for value in
            (item.qualifying_deposits, item.qualifying_deposit_count, item.true_adb))
            + int(item.adverse_signals_verified) + int(item.adb_basis in {"statement_reported", "reported_average_daily_balance"}
                or item.balance_days_observed == (item.period_end - item.period_start).days + 1))
        comparable = [item for item in reviewed if item.complete is not False] or pool
        conflict = any(len({getattr(item, field) for item in comparable if getattr(item, field) is not None}) > 1
               for field in ("qualifying_deposits", "qualifying_deposit_count", "true_adb"))
        if conflict:
            add("conflicting_period_evidence", "manual", "Current evidence disagrees for the same operating-account period.", row=row)
        for candidate in comparable:
            if candidate is not row and candidate.adverse_signals:
                add("bank_adverse_signal", "manual", "A current source reports adverse bank activity in this period.", row=candidate)
        if row.evidence_verified and row.complete is not False and _has_reference(row.evidence) and not conflict:
            # Keep one authoritative set of metrics, while retaining compatible
            # accepted statement PDFs for delivery. No values are added or filled
            # from the duplicate, and explicit partial/invalid sources stay out.
            refs = {ref.model_dump_json(): ref for item in comparable for ref in item.evidence}
            row = row.model_copy(update={"evidence": tuple(refs.values())})
        unique.append(row)
    chosen = sorted(unique, key=lambda row: (row.period_end, row.period_start), reverse=True)[:policy.required_periods]
    chosen.sort(key=lambda row: row.period_start)
    if len(chosen) != policy.required_periods:
        add("period_count", "manual", "The required complete consecutive operating-account periods are not available.",
            actual=len(chosen), required=policy.required_periods)
    if chosen:
        latest = chosen[-1]
        latest_age = (today - latest.period_end).days
        calendar_periods = all(row.period_start.day == 1 and row.period_end.day == calendar.monthrange(row.period_end.year, row.period_end.month)[1]
            and row.period_start.month == row.period_end.month for row in chosen)
        last_calendar_end = today.replace(day=1) - timedelta(days=1)
        if latest_age > policy.max_latest_period_age_days or (calendar_periods and latest.period_end != last_calendar_end):
            add("recent_period", "manual", "The latest completed operating-account period is missing or stale.", row=latest,
                actual=latest_age, required=policy.max_latest_period_age_days)
        for previous, current in zip(chosen, chosen[1:], strict=False):
            if current.period_start != previous.period_end + timedelta(days=1):
                add("period_continuity", "manual", "Operating-account statement periods contain a gap or overlap.", row=current)
    for row in chosen:
        days = (row.period_end - row.period_start).days + 1
        if days < 28 or days > 32 or row.complete is not True:
            add("complete_period", "manual", "A complete monthly statement period has not been proven.", row=row)
        if not row.evidence_verified or not _has_reference(row.evidence):
            add("verified_evidence", "manual", "Current accepted, identity-matched source evidence is required.", row=row)
        for key, value, threshold, label in (
            ("qualifying_deposits", row.qualifying_deposits, policy.min_qualifying_deposits, "Qualifying operating deposits"),
            ("qualifying_deposit_count", row.qualifying_deposit_count, policy.min_qualifying_deposit_count, "Qualifying deposit count"),
        ):
            if value is None or value < 0:
                add(key, "manual", f"{label} is unknown or not a valid source value.", row=row, required=str(threshold))
            else:
                add(key, "pass" if value >= threshold else "enhanced", f"{label} {'meets' if value >= threshold else 'is below'} the configured threshold.",
                    row=row, actual=str(value), required=str(threshold))
        daily = row.adb_basis in {"daily_ledger", "plaid_daily_balances"} and row.balance_days_observed == days
        reported = row.adb_basis in {"statement_reported", "reported_average_daily_balance"}
        if row.true_adb is None or not (daily or reported):
            add("true_adb", "manual", "True average daily balance is unknown; ending balances and incomplete daily observations are not substitutes.",
                row=row, required=str(policy.min_true_adb))
        else:
            add("true_adb", "pass" if row.true_adb >= policy.min_true_adb else "enhanced", "True average daily balance meets the configured threshold."
                if row.true_adb >= policy.min_true_adb else "True average daily balance is below the configured threshold.",
                row=row, actual=str(row.true_adb), required=str(policy.min_true_adb))
        if not row.adverse_signals_verified:
            add("bank_risk_coverage", "manual", "NSF, returned-payment, and negative-balance coverage has not been verified.", row=row)
        for signal in row.adverse_signals:
            add("bank_adverse_signal", "manual", f"Bank evidence needs review: {signal}.", row=row)
        if row.true_adb is not None and row.true_adb < 0:
            add("bank_adverse_signal", "manual", "A negative average balance proves adverse daily-balance activity.", row=row)
    for signal in adverse_signals:
        add("adverse_signal", "manual", f"Evidence needs review: {signal}.")
    obligations = [row if isinstance(row, McaObligation) else McaObligation.model_validate(row) for row in (active_mcas or [])]
    identities = set()
    mca_evidence = tuple(ref if isinstance(ref, EvidenceRef) else EvidenceRef.model_validate(ref) for ref in mca_evidence)
    position_known = active_mcas is not None and active_mcas_verified is True and _has_reference(mca_evidence)
    active_states = {}
    for row in obligations:
        if not row.verified or row.active is None or not _has_reference(row.evidence):
            position_known = False
        if row.active is True:
            if not row.obligation_id:
                position_known = False
            else:
                identities.add((re.sub(r"[^a-z0-9]", "", (row.lender_key or "").casefold()), row.obligation_id.strip().casefold()))
        if row.obligation_id:
            identity = (re.sub(r"[^a-z0-9]", "", (row.lender_key or "").casefold()), row.obligation_id.strip().casefold())
            if identity in active_states and active_states[identity] is not row.active:
                position_known = False
            active_states[identity] = row.active
        for signal in row.adverse_signals:
            add("mca_adverse_signal", "manual", f"MCA position needs review: {signal}.", evidence=row.evidence)
    mca_count = len(identities) if position_known else None
    if mca_count is None:
        add("active_mcas", "manual", "A complete verified position with distinct MCA identities is required; missing data is not zero.",
            required=policy.max_active_mcas, evidence=mca_evidence)
    else:
        add("active_mcas", "pass" if mca_count <= policy.max_active_mcas else "enhanced", "Distinct active MCA count is within the configured maximum."
            if mca_count <= policy.max_active_mcas else "Distinct active MCA count exceeds the configured maximum.",
            actual=mca_count, required=policy.max_active_mcas, evidence=mca_evidence)
    status = "manual" if any(check.status == "manual" for check in checks) else "enhanced" if any(check.status == "enhanced" for check in checks) else "pass"
    return BankScreenResult(status=status, selected_account_key=selected_account_key, periods=tuple(chosen), checks=tuple(checks),
        reasons=tuple(dict.fromkeys(check.reason for check in checks if check.status != "pass")), active_mca_count=mca_count)


def _date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _integer(value) -> int | None:
    number = money(value)
    return int(number) if number is not None and number >= 0 and number == number.to_integral_value() else None


def _first(row, keys):
    return next((row[key] for key in keys if row.get(key) is not None), None)


def _bounds(row) -> tuple[date | None, date | None]:
    start = _date(_first(row, ("period_start", "statement_start_date", "statement_period_start", "start_date")))
    end = _date(_first(row, ("period_end", "statement_end_date", "statement_period_end", "end_date")))
    if start and end:
        return start, end
    printed = re.fullmatch(r"\s*(\d{4}-\d{2}-\d{2})\s+(?:to|through|[–—-])\s+(\d{4}-\d{2}-\d{2})\s*", str(row.get("statement_period") or ""), re.I)
    if printed:
        return start or _date(printed[1]), end or _date(printed[2])
    month = _first(row, ("month", "statement_period"))
    if isinstance(month, str) and re.fullmatch(r"\d{4}-\d{2}", month):
        try:
            start = date.fromisoformat(month + "-01")
            return start, start.replace(day=calendar.monthrange(start.year, start.month)[1])
        except ValueError:
            pass
    return None, None


def _plaid_metadata(entry: dict, row: dict) -> dict:
    """Derive a qualifying count only from a complete transaction classification."""
    start, end = _bounds(row)
    transactions = entry.get("transactions")
    if not start or not end or not isinstance(transactions, list) or row.get("transaction_period_complete") is not True:
        return {}
    credits, risk, unknown = [], [], False
    for transaction in transactions:
        if not isinstance(transaction, dict):
            unknown = True
            continue
        occurred = _date(transaction.get("date"))
        if occurred is None:
            unknown = True
            continue
        if not start <= occurred <= end:
            continue
        amount = money(transaction.get("amount"))
        label = str(transaction.get("description") or "").casefold()
        if amount is None:
            unknown = True
            continue
        if re.search(r"\bnsf\b", label) or any(term in label for term in ("insufficient funds", "overdraft", "returned payment", "returned ach", "returned item")):
            risk.append("returned/NSF/overdraft transaction")
        if amount <= 0:
            continue
        excluded = any(term in label for term in ("internal transfer", "account transfer", "transfer from ", "loan proceeds", "owner contribution", "capital contribution"))
        qualifying = any(term in label for term in ("stripe payout", "square payout", "shopify payout", "merchant settlement", "merchant card deposit"))
        if excluded:
            continue
        if qualifying:
            credits.append(amount)
        else:
            unknown = True
    result = {"_transaction_risk": tuple(dict.fromkeys(risk)), "_transactions_classified": not unknown}
    if not unknown:
        result["qualifying_deposits"] = sum(credits, Decimal(0))
        result["qualifying_deposit_count"] = len(credits)
    return result


def project_statement_periods(analyses: list[dict], *, aliases: dict[str, str] | None = None) -> list[OperatingAccountPeriod]:
    """Project normalized PDF/Plaid rows without accepting gross-deposit proxies.

    Caller adds _source_ref and verified identity/evidence flags from current
    file inventory. No provider call, extraction, correction or mutation occurs.
    """
    from app.services.financial_cockpit import file_account_identity, resolve_alias

    result = []
    for analysis in analyses:
        classifications = analysis.get("classifications") or []
        if analysis.get("ai_classification") != "bank_statement" and analysis.get("classification") != "bank_statement" and "bank_statement" not in classifications:
            continue
        facts = analysis.get("key_facts") if isinstance(analysis.get("key_facts"), dict) else {}
        entries = analysis.get("_plaid_accounts") or []
        rows = facts.get("months") if isinstance(facts.get("months"), list) else [facts]
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            row = {**{key: value for key, value in facts.items() if key not in {"months", "accounts"}}, **raw}
            account_key, _label, digits = file_account_identity(row)
            if not account_key or not digits:
                continue
            account_key = resolve_alias(account_key, aliases)
            start, end = _bounds(row)
            if not start or not end:
                continue
            plaid_meta = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                account = entry.get("account") or {}
                key, _label, mask = file_account_identity({"bank": account.get("institution"), "account_last4": account.get("mask")})
                if mask and resolve_alias(key, aliases) == account_key:
                    plaid_meta = _plaid_metadata(entry, row)
                    break
            source = {**row, **plaid_meta}
            amount = money(_first(source, ("qualifying_deposits", "eligible_deposits")))
            unclassified = money(row.get("unclassified_deposits"))
            if unclassified is not None and unclassified > 0:
                amount = None
            qualifying_count = _integer(_first(source, ("qualifying_deposit_count", "eligible_deposit_count", "number_of_qualifying_deposits")))
            # number_of_deposits is a gross count, never a qualifying-count alias.
            adb = money(_first(row, ("true_average_daily_balance", "average_daily_balance", "average_ledger_balance")))
            basis = row.get("adb_basis") or row.get("average_balance_basis")
            observed = _integer(row.get("balance_days_observed"))
            if entries and observed is not None:
                basis = "plaid_daily_balances"
            elif row.get("average_daily_balance") is not None or row.get("true_average_daily_balance") is not None:
                basis = basis or "reported_average_daily_balance"
            flags = [value[:200] for value in row.get("adverse_signals") or [] if isinstance(value, str) and value.strip()] if isinstance(row.get("adverse_signals"), (list, tuple)) else []
            flags.extend(plaid_meta.get("_transaction_risk") or [])
            nsf = _integer(_first(row, ("nsf_or_overdraft_count", "nsf_count")))
            negative = _integer(row.get("negative_balance_days"))
            if negative is None and isinstance(row.get("negative_balance_dates"), list):
                negative = len(set(str(value) for value in row["negative_balance_dates"]))
            returned = _integer(_first(row, ("returned_payment_count", "returned_checks_count")))
            if nsf:
                flags.append("NSF/overdraft items")
            if negative or (money(row.get("low_daily_balance")) is not None and money(row["low_daily_balance"]) < 0):
                flags.append("negative daily balance")
            if returned:
                flags.append("returned payments")
            risk_verified = row.get("adverse_signals_verified") is True or (
                row.get("transaction_period_complete") is True and nsf is not None and negative is not None
                and (returned is not None or plaid_meta.get("_transactions_classified") is True))
            ref = analysis.get("_source_ref")
            complete = _first(row, ("period_complete", "statement_period_complete", "transaction_period_complete"))
            if any(row.get(key) is True for key in ("partial", "is_partial", "is_mtd", "month_to_date")):
                complete = False
            result.append(OperatingAccountPeriod(account_key=account_key, period_start=start, period_end=end,
                complete=complete if isinstance(complete, bool) else None,
                evidence_verified=analysis.get("accepted") is True and analysis.get("_identity_verified") is True,
                qualifying_deposits=amount, qualifying_deposit_count=qualifying_count, true_adb=adb,
                adb_basis=basis if isinstance(basis, str) else None, balance_days_observed=observed, adverse_signals=tuple(dict.fromkeys(flags)),
                adverse_signals_verified=risk_verified, evidence=(EvidenceRef.model_validate(ref),) if ref else ()))
    return result


def _bank_mca_position(rows, selected_account_key, aliases, as_of):
    """An explicit complete classified position, not absence of MCA keywords."""
    from app.services.financial_cockpit import file_account_identity, resolve_alias

    candidates = []
    for row in rows:
        if not row.get("accepted") or not row.get("_identity_verified") or not row.get("_source_ref"):
            continue
        facts = row.get("key_facts") or {}
        position = facts.get("mca_position")
        if not isinstance(position, dict) or position.get("complete") is not True or not isinstance(position.get("obligations"), list):
            continue
        key = position.get("account_key")
        if not key:
            key, _label, digits = file_account_identity(facts)
            if not digits:
                continue
        observed = _date(position.get("as_of"))
        if resolve_alias(key, aliases) != selected_account_key or observed is None or observed > as_of:
            continue
        refs = (EvidenceRef.model_validate(row["_source_ref"]),)
        if not _has_reference(refs):
            continue
        obligations = []
        complete = True
        for raw in position["obligations"]:
            if not isinstance(raw, dict):
                complete = False
                continue
            active = raw.get("active")
            if not isinstance(active, bool):
                active = None
            identity = _first(raw, ("obligation_id", "contract_id", "advance_id"))
            identity = str(identity).strip() if identity is not None else None
            flags = tuple(value[:200] for value in raw.get("adverse_signals", []) if isinstance(value, str)) if isinstance(raw.get("adverse_signals", []), list) else ()
            if raw.get("mca_modified") is True:
                flags = (*flags, "modified MCA")
            if str(raw.get("payment_status") or "").casefold() in {"delinquent", "default", "in_default"}:
                flags = (*flags, "delinquent MCA payments")
            obligations.append(McaObligation(obligation_id=identity, lender_key=str(raw.get("lender") or ""),
                active=active, verified=True, adverse_signals=flags, evidence=refs))
        expected = _integer(position.get("active_mca_count"))
        unique = {(re.sub(r"[^a-z0-9]", "", (item.lender_key or "").casefold()), (item.obligation_id or "").strip().casefold())
            for item in obligations if item.active is True and item.obligation_id}
        if expected is not None and expected != len(unique):
            complete = False
        flags = tuple(value[:200] for value in position.get("adverse_signals", []) if isinstance(value, str)) if isinstance(position.get("adverse_signals", []), list) else ()
        candidates.append((observed, obligations, complete, refs, flags))
    if not candidates:
        return None
    latest = max(item[0] for item in candidates)
    current = [item for item in candidates if item[0] == latest]
    first = current[0]
    if any([(item.obligation_id, item.lender_key, item.active) for item in row[1]] !=
           [(item.obligation_id, item.lender_key, item.active) for item in first[1]] for row in current[1:]):
        return latest, first[1], False, first[3], ("Conflicting classified MCA positions",)
    return first


def _unresolved_mca_signals(rows, selected_account_key, aliases, bank_position):
    """A supplemental no-debt schedule cannot erase positive bank MCA hints."""
    from app.services.financial_cockpit import file_account_identity, resolve_alias

    sources = []
    for row in rows:
        facts = row.get("key_facts") or {}
        months = facts.get("months")
        if isinstance(months, list) and months:
            base = {key: value for key, value in facts.items() if key != "months"}
            sources.extend({**row, "key_facts": {**base, **month}} for month in months if isinstance(month, dict))
        else:
            sources.append(row)
    for row in sources:
        if not row.get("accepted") or not row.get("_identity_verified") or not row.get("_source_ref"):
            continue
        facts = row.get("key_facts") or {}
        position = facts.get("mca_position")
        key = position.get("account_key") if isinstance(position, dict) else None
        if not key:
            key, _label, digits = file_account_identity(facts)
            if not digits:
                continue
        if resolve_alias(key, aliases) != selected_account_key:
            continue
        if isinstance(position, dict) and position.get("complete") is not True:
            count = _integer(position.get("active_mca_count"))
            obligations = position.get("obligations")
            positive = (count is not None and count > 0) or (
                isinstance(obligations, list) and any(isinstance(item, dict) and item.get("active") is not False for item in obligations)
            )
            observed = _date(position.get("as_of"))
            if positive and (not bank_position or observed is None or observed >= bank_position[0]):
                return ("Positive MCA bank evidence is incomplete and needs reconciliation",)
        recurring = facts.get("recurring_debits")
        if not bank_position and isinstance(recurring, list):
            for item in recurring:
                if not isinstance(item, dict) or item.get("active") is False:
                    continue
                kind = re.sub(r"[^a-z]", "", str(item.get("debt_type") or item.get("kind_guess") or "").casefold())
                if item.get("is_mca") is True or kind in {"mca", "merchantcashadvance", "merchantadvance"}:
                    return ("Classified MCA bank debits need a complete verified obligation position",)
    return ()


async def evaluate_profile_bank_screen(db, profile, *, selected_account_key=None, config=None, as_of=None) -> BankScreenResult:
    """Read current normalized evidence; never connect banks or alter a file."""
    from app.services import application_programs, financial_cockpit, financial_version_selection

    policy = config if isinstance(config, BankScreenConfig) else BankScreenConfig.model_validate(config or {})
    today = as_of or date.today()
    files, latest, _classes = await application_programs._evidence_inventory(db, profile)
    accepted = await application_programs.accepted_evidence_file_ids(db, profile, files, latest)
    rows = await financial_cockpit.associated_analysis_rows(db, profile, files, latest, accepted)
    inventory = {str(file.id): file for file in files}
    for row in rows:
        file = inventory.get(row["file_id"])
        analysis = latest.get(file.id) if file else None
        association = row.get("identity_association") or {}
        current = bool(file and analysis and analysis.status == "completed" and file.content_hash
            and analysis.content_hash == file.content_hash and getattr(file, "document_version_status", "current") == "current")
        row["_identity_verified"] = current and association.get("allows_financial_use") is True
        if current:
            row["_source_ref"] = {"file_id": str(file.id), "analysis_id": str(analysis.id), "content_hash": file.content_hash,
                "analysis_version": analysis.analysis_version, "document_version": getattr(file, "document_version_number", 1),
                "source_kind": "plaid" if analysis.provider == "plaid" else "document"}
            payload = analysis.analysis if isinstance(analysis.analysis, dict) else {}
            if payload.get("source") == "plaid_assets" and payload.get("verified") is True:
                row["_plaid_accounts"] = payload.get("accounts") or []
    aliases = dict(getattr(profile, "bank_account_aliases", None) or {})
    if selected_account_key is None:
        counted = list(getattr(profile, "counted_bank_accounts", None) or [])
        if len(counted) == 1:
            selected_account_key = financial_cockpit.resolve_alias(counted[0], aliases)
    periods = project_statement_periods(rows, aliases=aliases)
    verified_keys = sorted({row.account_key for row in periods if row.evidence_verified and _has_reference(row.evidence)})
    if selected_account_key is None and len(verified_keys) == 1:
        selected_account_key = verified_keys[0]
    elif selected_account_key is not None:
        selected_account_key = financial_cockpit.resolve_alias(selected_account_key, aliases)
    bank_position = _bank_mca_position(rows, selected_account_key, aliases, today)
    snapshot = None if bank_position else await financial_version_selection.accepted_debt_schedule_snapshot(db, profile.id)
    obligations, position_verified, refs = None, False, ()
    adverse = ()
    if bank_position:
        observed, obligations, position_verified, refs, adverse = bank_position
        if (today - observed).days > policy.max_latest_period_age_days:
            position_verified = False
    if snapshot is not None:
        body = snapshot.body if isinstance(snapshot.body, dict) else {}
        refs = (EvidenceRef(file_id=str(getattr(snapshot, "source_file_id", None) or ""), financial_version_id=str(snapshot.id), source_kind="accepted_debt_schedule"),)
        obligations, position_verified = [], True
        for row in financial_version_selection.active_debt_schedule_rows(body):
            kind = re.sub(r"[^a-z]", "", str(row.get("debt_type") or "").casefold())
            if kind in {"mca", "merchantcashadvance", "merchantadvance"}:
                balance = money(row.get("balance"))
                flags = tuple(key for key in ("modified", "in_default", "restructured") if row.get(key) is True)
                if row.get("mca_modified") is True:
                    flags = (*flags, "modified MCA")
                if str(row.get("payment_status") or "").casefold() in {"delinquent", "default", "in_default"}:
                    flags = (*flags, "delinquent MCA payments")
                if balance is not None and balance > 0 and (
                    not isinstance(row.get("mca_modified"), bool) or not row.get("payment_status")
                ):
                    position_verified = False
                obligations.append(McaObligation(obligation_id=str(row.get("contract_id") or row.get("advance_id") or row.get("id") or "") or None,
                    lender_key=row.get("lender"), active=None if balance is None else balance > 0, verified=True, adverse_signals=flags, evidence=refs))
            elif kind not in {"loan", "termloan", "lineofcredit", "creditcard", "mortgage", "equipment", "equipmentloan", "sba", "floorplan"}:
                position_verified = False
        if not body.get("debts") and body.get("no_debt") is not True:
            position_verified = False
    unresolved_mca = _unresolved_mca_signals(rows, selected_account_key, aliases, bank_position)
    if unresolved_mca:
        obligations, position_verified = None, False
        adverse = (*adverse, *unresolved_mca)
    result = evaluate_bank_screen(periods, selected_account_key=selected_account_key, active_mcas=obligations,
        active_mcas_verified=position_verified, mca_evidence=refs, adverse_signals=adverse, config=policy, as_of=today)
    choices = tuple({"key": key, "label": re.sub(r"\b\d{5,}\b", "[masked]", key), "verified": key in verified_keys,
        "period_count": len({(row.period_start, row.period_end) for row in periods if row.account_key == key})}
        for key in sorted({row.account_key for row in periods}))
    return result.model_copy(update={"account_choices": choices})
