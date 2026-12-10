"""Owner-confirmed bank/contact suggestions from current source analyses."""
from __future__ import annotations

import calendar
import hashlib
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.bucket_evidence import statement_period_month


def _number(value):
    if isinstance(value, dict):
        value = value.get("value")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _value(row, *keys):
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value.get("value") if isinstance(value, dict) else value
    return None


def bank_and_contact_suggestions(rows, answers):
    groups, contacts, contact_sources, seen = {}, {}, {}, set()
    for file, analysis in rows:
        if file.id in seen:
            continue
        seen.add(file.id)
        if (not analysis or analysis.status not in {"completed", "complete", "ready"}
                or (file.content_hash and analysis.content_hash != file.content_hash)):
            continue
        data = analysis.analysis or {}
        profile_facts = data.get("profile_facts") or {}
        for target, key in (("name", "principal_name"), ("business_name", "legal_entity_name"),
                            ("email", "email"), ("phone", "phone")):
            value = _value(profile_facts, key)
            if not isinstance(value, str) or not value.strip():
                continue
            value = value.strip()[:180]
            if target == "phone":
                from app.dealer_os.services.consent_delivery import normalize_phone
                value = normalize_phone(value)
                if not value:
                    continue
            if target == "email":
                from pydantic import EmailStr, TypeAdapter, ValidationError
                try:
                    value = str(TypeAdapter(EmailStr).validate_python(value)).casefold()
                except ValidationError:
                    continue
            if target not in contacts:
                contacts[target] = value
                contact_sources[target] = {"file_id": str(file.id), "fact_key": key, "requires_confirmation": True}
            elif contacts[target] != value:
                contact_sources[target]["conflicting"] = True
        if analysis.classification != "bank_statement":
            continue
        facts = data.get("key_facts") or {}
        month_rows = facts.get("months")
        month_rows = month_rows if isinstance(month_rows, list) else [facts]
        for raw in month_rows:
            if not isinstance(raw, dict):
                continue
            month = statement_period_month(_value(raw, "month", "statement_period", "period_end", "end_date", "period"))
            if not month:
                continue
            bank = str(_value(raw, "bank", "institution") or _value(facts, "bank", "institution") or "").strip()[:160]
            mask = str(_value(raw, "account_last4") or _value(facts, "account_last4") or "")
            known_account = bool(bank and re.fullmatch(r"[0-9]{4}", mask))
            if not known_account:
                # A multi-account file without account identity cannot establish a single account history.
                continue
            identity = bank.casefold() + ":" + mask
            key = hashlib.sha256(identity.encode()).hexdigest()[:24]
            group = groups.setdefault(key, {"key": key, "label": f"{bank or 'Source account'}" + (f" ending {mask}" if known_account else " · " + file.file_name),
                                           "source_file_ids": set(), "months": {}, "conflicts": set()})
            group["source_file_ids"].add(str(file.id))
            group.setdefault("plaid", False)
            if facts.get("source") == "plaid_assets":
                group["plaid"] = True
            entry = {"month": month,
                     "deposits": _number(_value(raw, "total_deposits_and_credits", "total_deposits", "deposits")),
                     "withdrawals": _number(_value(raw, "total_withdrawals_and_debits", "total_withdrawals", "withdrawals")),
                     **{key: raw[key] for key in ("cost_of_goods_sold_cash", "operating_expenses_cash", "unclassified_deposits", "identified_customer_receipts",
                                   "transfer_deposits", "loan_proceeds_deposits", "owner_contribution_deposits")
                        if _number(raw.get(key)) is not None},
                     "average_daily_balance": _number(_value(raw, "average_daily_balance", "average_ledger_balance")),
                     "negative_balance_days": _number(_value(raw, "negative_balance_days", "negative_days")),
                     "eligible_deposits": _number(_value(raw, "eligible_business_deposits", "eligible_deposits")),
                     "excluded_deposits": (_number(_value(raw, "excluded_deposits", "non_sales_inflows", "non_revenue_deposits"))
                                           if not _number(raw.get("unclassified_deposits")) else None),
                     "beginning_balance": _number(raw.get("beginning_balance")),
                     "ending_balance": _number(raw.get("ending_balance")),
                     "nsf_count": _number(_value(raw, "nsf_or_overdraft_count", "nsf_count"))}
            daily_complete = True
            if facts.get("source") == "plaid_assets":
                days = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
                daily_complete = _number(raw.get("balance_days_observed")) == days
                # The period gate follows transaction coverage, not optional
                # daily balances. Each balance metric needs its own evidence.
                entry["complete_month"] = raw.get("transaction_period_complete") is True
                if raw.get("ending_balance_date") != f"{month}-{days:02d}":
                    entry["ending_balance"] = None
                if not daily_complete:
                    entry["average_daily_balance"] = None
                    entry["negative_balance_days"] = None
            if entry["negative_balance_days"] is None and isinstance(raw.get("negative_balance_dates"), list) and daily_complete:
                dates = raw["negative_balance_dates"]
                if all(isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day.startswith(month + "-") for day in dates):
                    entry["negative_balance_days"] = len(set(dates))
            for key in ("withdrawals", "eligible_deposits", "excluded_deposits", "negative_balance_days"):
                if entry[key] is not None and entry[key] < 0:
                    entry[key] = None
            if entry["eligible_deposits"] is not None and entry["deposits"] is not None and entry["eligible_deposits"] > entry["deposits"]:
                entry["eligible_deposits"] = None
            if entry["deposits"] is not None and entry["deposits"] < 0:
                entry["deposits"] = None
            if entry["nsf_count"] is not None and (entry["nsf_count"] < 0 or int(entry["nsf_count"]) != entry["nsf_count"]):
                entry["nsf_count"] = None
            # The same account/month may be present in an Asset Report and an official statement.
            if month in group["months"] and group["months"][month] != entry:
                group["conflicts"].add(month)
            else:
                group["months"][month] = entry
    now_month = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m")
    accounts = [{"key": g["key"], "label": g["label"], "months_count": len(g["months"]),
                 "complete_months": sum(row.get("complete_month") is True and month < now_month and month not in g["conflicts"]
                                        for month, row in g["months"].items()),
                 "plaid": g["plaid"], "source_file_ids": sorted(g["source_file_ids"])} for g in groups.values()]
    selected = answers.get("bank_account_key")
    if not isinstance(selected, str):
        selected = None
    if not selected and len(accounts) == 1:
        selected = accounts[0]["key"]
    chosen = groups.get(selected)
    suggested, sources = {}, {}
    conflicts = [{"account_key": key, "month": month} for key, g in groups.items() for month in sorted(g["conflicts"])]
    if chosen:
        now = datetime.now(ZoneInfo("America/New_York"))
        current = f"{now.year:04d}-{now.month:02d}"
        months = [row for month, row in sorted(chosen["months"].items())
                  if month < current and month not in chosen["conflicts"]][-12:]
        if months:
            source = {"file_ids": sorted(chosen["source_file_ids"]), "bank_account_key": selected,
                      "requires_confirmation": True, "basis": "source-stated bank activity, not revenue or income"}
            suggested["bank_months"] = months
            sources["bank_months"] = source
            present = {row["month"] for row in months}
            last = now.year * 12 + now.month - 2
            coverage = 0
            while coverage < 6:
                index = last - coverage
                expected = f"{index // 12:04d}-{index % 12 + 1:02d}"
                if expected not in present:
                    break
                coverage += 1
            if coverage:
                suggested["bank_statement_months"] = coverage
                sources["bank_statement_months"] = source
            recent_six = [row for row in months if row["month"] in sorted(present)[-6:]]
            if coverage == 6 and all(row["nsf_count"] is not None for row in recent_six):
                suggested["nsf_or_overdraft_count"] = sum(row["nsf_count"] for row in recent_six)
                sources["nsf_or_overdraft_count"] = source
    return {"suggested_answers": suggested, "sources": sources, "bank_accounts": accounts,
            "selected_bank_account_key": selected if chosen else None,
            "bank_account_selection_required": bool(accounts and chosen is None), "bank_conflicts": conflicts,
            "contact_suggestions": contacts, "contact_sources": contact_sources}


STATEMENT_ANSWER_KEYS = ("bank_months", "bank_statement_months", "nsf_or_overdraft_count")


def statement_backed_answers(answers, evidence):
    """Withhold unconfirmed or changed bank figures without deleting saved answers."""
    proposed = evidence.get("suggested_answers") or {}
    rows, source_rows = answers.get("bank_months"), proposed.get("bank_months")
    selected = evidence.get("selected_bank_account_key")
    valid = bool(selected and selected == answers.get("bank_account_key") and isinstance(rows, list) and rows)
    if valid and isinstance(source_rows, list):
        # A later month may have arrived since confirmation. Previously confirmed rows
        # still count when every one exactly matches current evidence for that account.
        current = {row["month"]: row for row in source_rows}
        valid = all(isinstance(row, dict) and isinstance(row.get("month"), str)
                    and current.get(row["month"]) == row for row in rows)
        valid = valid and len({row["month"] for row in rows}) == len(rows)
    else:
        valid = False
    result = dict(answers)
    for key in STATEMENT_ANSWER_KEYS:
        if not valid or (key != "bank_months" and result.get(key) != proposed.get(key)):
            result.pop(key, None)
    return result
