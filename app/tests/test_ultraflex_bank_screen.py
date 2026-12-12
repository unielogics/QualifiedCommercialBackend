from __future__ import annotations

import calendar
import copy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.services import ultraflex_bank_screen as screen

AS_OF = date(2026, 12, 12)
ACCOUNT = "example bank ••1234"
REF = screen.EvidenceRef(file_id="statement", analysis_id="analysis", content_hash="a" * 64,
    analysis_version=4, document_version=2)
MCA_REF = screen.EvidenceRef(file_id="", financial_version_id="accepted-position-v1", source_kind="accepted_debt_schedule")


def period(month=11, **changes):
    end = {9: 30, 10: 31, 11: 30}[month]
    values = dict(account_key=ACCOUNT, period_start=date(2026, month, 1), period_end=date(2026, month, end),
        complete=True, evidence_verified=True, qualifying_deposits=Decimal("30000"), qualifying_deposit_count=4,
        true_adb=Decimal("3000"), adb_basis="statement_reported", adverse_signals_verified=True, evidence=(REF,))
    return screen.OperatingAccountPeriod(**{**values, **changes})


def evaluate(periods=None, **changes):
    args = dict(selected_account_key=ACCOUNT, active_mcas=[], active_mcas_verified=True,
        mca_evidence=(MCA_REF,), as_of=AS_OF)
    return screen.evaluate_bank_screen(periods if periods is not None else [period(9), period(10), period(11)],
        **{**args, **changes})


def obligation(identity="contract-1", **changes):
    return screen.McaObligation(**{**dict(obligation_id=identity, lender_key="Funder LLC", active=True,
        verified=True, evidence=(MCA_REF,)), **changes})


def test_exact_thresholds_pass_per_period_with_current_evidence_not_an_approval():
    result = evaluate()
    assert result.status == "pass" and result.active_mca_count == 0
    assert len(result.periods) == 3 and not result.reasons
    assert not hasattr(result, "approved_amount") and not hasattr(result, "underwriting_status")
    assert any(check.evidence[0].document_version == 2 for check in result.checks if check.period_start)


@pytest.mark.parametrize("field,value", [("qualifying_deposits", "29999.99"), ("qualifying_deposit_count", 3), ("true_adb", "2999.99")])
def test_verified_miss_in_any_single_period_routes_enhanced(field, value):
    result = evaluate([period(9), period(10, **{field: value}), period(11)])
    assert result.status == "enhanced"
    assert any(check.key == field and check.status == "enhanced" and check.period_start.month == 10 for check in result.checks)


@pytest.mark.parametrize("changes", [
    {"qualifying_deposits": None}, {"qualifying_deposit_count": None}, {"true_adb": None},
    {"adb_basis": "ending_balance"}, {"complete": None}, {"complete": False},
    {"evidence_verified": False}, {"evidence": ()}, {"adverse_signals_verified": False},
    {"adb_basis": "daily_ledger", "balance_days_observed": 29},
])
def test_unknown_or_partial_evidence_routes_manual_not_pass_or_enhanced(changes):
    result = evaluate([period(9), period(10), period(11, **changes)])
    assert result.status == "manual" and result.reasons


def test_adverse_overrides_clear_miss_and_negative_adb_is_intrinsically_adverse():
    assert evaluate([period(9), period(10), period(11, qualifying_deposits="1000", adverse_signals=("NSF",))]).status == "manual"
    assert evaluate([period(9), period(10), period(11, true_adb="-1")]).status == "manual"
    assert evaluate(adverse_signals=["Unresolved returned payment"]).status == "manual"
    assert evaluate(active_mcas=[obligation(adverse_signals=("modified MCA",))]).status == "manual"


def test_daily_adb_requires_all_distinct_period_days():
    rows = [period(9, adb_basis="plaid_daily_balances", balance_days_observed=30),
        period(10, adb_basis="plaid_daily_balances", balance_days_observed=31),
        period(11, adb_basis="plaid_daily_balances", balance_days_observed=30)]
    assert evaluate(rows).status == "pass"
    assert evaluate([*rows[:2], rows[2].model_copy(update={"balance_days_observed": 31})]).status == "manual"


def test_one_selected_account_cannot_be_satisfied_by_combining_accounts():
    assert evaluate([period(9), period(10), period(11, account_key="other bank ••5678")]).status == "manual"
    assert evaluate(selected_account_key=None).status == "manual"
    assert evaluate([period(9), period(10)]).status == "manual"


def test_recent_complete_calendar_periods_must_be_current_and_consecutive():
    assert evaluate([period(9), period(9), period(11)]).status == "manual"
    assert evaluate([period(9), period(10), period(11, period_start=date(2026, 10, 31))]).status == "manual"
    assert evaluate([period(9), period(10), period(11)], as_of=date(2027, 2, 1)).status == "manual"
    # Incomplete current December cannot replace the last full November period.
    current = period(11, period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), complete=False)
    assert evaluate([period(9), period(10), period(11), current]).status == "pass"


def test_verified_off_calendar_monthly_periods_are_supported():
    pairs = [(date(2026, 8, 16), date(2026, 9, 15)), (date(2026, 9, 16), date(2026, 10, 15)),
        (date(2026, 10, 16), date(2026, 11, 15))]
    rows = [period(11, period_start=start, period_end=end) for start, end in pairs]
    assert evaluate(rows).status == "pass"
    assert evaluate([*rows[:2], rows[2].model_copy(update={"period_start": date(2026, 10, 17)})]).status == "manual"


def test_duplicate_pdf_and_plaid_evidence_is_not_added_and_conflicts_require_review():
    richer = period(11)
    less_complete = period(11, qualifying_deposit_count=None, adverse_signals_verified=False)
    assert evaluate([period(9), period(10), less_complete, richer]).status == "pass"
    conflict = period(11, qualifying_deposits="40000")
    assert evaluate([period(9), period(10), richer, conflict]).status == "manual"
    adverse = period(11, adverse_signals=("negative balance",))
    assert evaluate([period(9), period(10), richer, adverse]).status == "manual"


def test_compatible_current_pdf_reference_survives_authoritative_plaid_period_selection():
    plaid_ref = REF.model_copy(update={"file_id": "plaid-report", "source_kind": "plaid"})
    pdf_ref = REF.model_copy(update={"file_id": "original-statement-pdf"})
    trusted = period(11, evidence=(plaid_ref,))
    pdf = period(11, complete=None, qualifying_deposits=None, qualifying_deposit_count=None,
        evidence=(pdf_ref,), adverse_signals_verified=False)
    result = evaluate([period(9), period(10), trusted, pdf])
    assert result.status == "pass"
    selected = result.periods[-1]
    assert selected.qualifying_deposits == Decimal("30000") and selected.qualifying_deposit_count == 4
    assert {ref.file_id for ref in selected.evidence} == {"plaid-report", "original-statement-pdf"}
    for invalid in (pdf.model_copy(update={"evidence_verified": False}), pdf.model_copy(update={"complete": False})):
        result = evaluate([period(9), period(10), trusted, invalid])
        assert {ref.file_id for ref in result.periods[-1].evidence} == {"plaid-report"}
    conflict = pdf.model_copy(update={"qualifying_deposits": Decimal("40000")})
    result = evaluate([period(9), period(10), trusted, conflict])
    assert result.status == "manual" and len(result.periods[-1].evidence) == 1


def test_mcas_are_distinct_contracts_not_number_of_documents_or_funder_names():
    assert evaluate(active_mcas=[obligation(), obligation()]).active_mca_count == 1
    result = evaluate(active_mcas=[obligation("one"), obligation("two")])
    assert result.status == "enhanced" and result.active_mca_count == 2
    assert evaluate(active_mcas=[obligation("one"), obligation("two", active=False)]).status == "pass"


@pytest.mark.parametrize("options", [
    {"active_mcas": None}, {"active_mcas_verified": False}, {"mca_evidence": ()},
    {"active_mcas": [obligation(None)]}, {"active_mcas": [obligation(active=None)]},
    {"active_mcas": [obligation(verified=False)]},
    {"active_mcas": [obligation(), obligation(active=False)]},
])
def test_unknown_mca_position_never_becomes_zero(options):
    result = evaluate(**options)
    assert result.status == "manual" and result.active_mca_count is None


@pytest.mark.parametrize("config", [
    {"schema_version": 1}, {"schema_version": 3}, {"required_periods": 0}, {"required_periods": 13},
    {"required_periods": True}, {"max_active_mcas": -1}, {"min_true_adb": float("nan")},
    {"min_qualifying_deposits": float("inf")}, {"min_true_adb": True}, {"unknown_rule": 1},
])
def test_versioned_configuration_rejects_invalid_or_unrecognized_policy(config):
    with pytest.raises(ValidationError):
        evaluate(config=config)


def test_explicit_policy_changes_work_and_do_not_mutate_source_inputs():
    rows = [period(9), period(10), period(11)]
    original = copy.deepcopy(rows)
    assert evaluate(rows, config={"min_qualifying_deposits": "35000"}).status == "enhanced"
    assert rows == original


def source_row(*, month=11, bank="Example Bank", mask="1234", **changes):
    raw = dict(month=f"2026-{month:02d}", bank=bank, account_last4=mask, qualifying_deposits="30000",
        qualifying_deposit_count=4, average_daily_balance="3000", period_complete=True,
        adverse_signals_verified=True)
    return {"classification": "bank_statement", "accepted": True, "_identity_verified": True,
        "_source_ref": REF.model_dump(), "key_facts": {**raw, **changes}}


def test_projection_never_substitutes_gross_deposit_counts_or_ending_balances():
    row = source_row(qualifying_deposits=None, qualifying_deposit_count=None, average_daily_balance=None,
        total_deposits_and_credits=50000, number_of_deposits=10, ending_balance=10000)
    item = screen.project_statement_periods([row])[0]
    assert item.qualifying_deposits is None and item.qualifying_deposit_count is None and item.true_adb is None
    unclassified = screen.project_statement_periods([source_row(eligible_deposits=50000, unclassified_deposits=1)])[0]
    assert unclassified.qualifying_deposits is None


def test_projection_uses_same_operating_account_alias_and_bounds_metadata():
    row = source_row(period_start="2026-10-16", period_end="2026-11-15", period_complete=True)
    key = screen.project_statement_periods([row])[0].account_key
    result = screen.project_statement_periods([row], aliases={key: "canonical ••1234"})[0]
    assert result.account_key == "canonical ••1234" and result.period_start == date(2026, 10, 16)
    assert result.period_end == date(2026, 11, 15)
    assert result.evidence[0].analysis_version == 4 and result.evidence[0].document_version == 2


@pytest.mark.parametrize("classification", ["classification", "classifications"])
def test_real_cockpit_classification_and_printed_range_project_without_inventing_completeness(classification):
    row = source_row(statement_period="2026-10-16 to 2026-11-15", period_complete=None)
    row.pop("classification")
    row[classification] = ["bank_statement"] if classification == "classifications" else "bank_statement"
    item = screen.project_statement_periods([row])[0]
    assert item.period_start == date(2026, 10, 16) and item.period_end == date(2026, 11, 15)
    assert item.complete is None
    row["key_facts"].update(period_complete=True, is_partial=True)
    assert screen.project_statement_periods([row])[0].complete is False


def trusted_plaid_periods(*, extra_transactions=(), missing_balance=None):
    from app.dealer_os.services.plaid_assets import normalize_asset_report
    from app.services.application_plaid_sync import asset_report_key_facts

    transactions = [{"date": f"2026-{month:02d}-{day:02d}", "amount": -7500, "name": "Stripe payout"}
        for month in (9, 10, 11) for day in (1, 8, 15, 22)]
    transactions.extend(extra_transactions)
    balances = [{"date": f"2026-{month:02d}-{day:02d}", "current": 5000}
        for month in (9, 10, 11) for day in range(1, calendar.monthrange(2026, month)[1] + 1)
        if f"2026-{month:02d}-{day:02d}" != missing_balance]
    normalized = normalize_asset_report({"report": {"date_generated": "2026-12-12", "days_requested": 210,
        "items": [{"institution_name": "Example Bank", "accounts": [{"mask": "1234", "days_available": 210,
            "transactions": transactions, "historical_balances": balances}]}]}})
    # Match the actual Funding ingestion shape: it retains normalized months,
    # not a second copy of the raw account transaction ledger.
    accounts = [{"account": item["account"], "months": item["months"]} for item in normalized]
    row = {"classification": "bank_statement", "accepted": True, "_identity_verified": True,
        "_source_ref": REF.model_dump(), "_plaid_accounts": accounts,
        "key_facts": asset_report_key_facts(accounts, ["2026-09", "2026-10", "2026-11"])}
    return screen.project_statement_periods([row])


def test_real_trusted_plaid_ingestion_retains_operating_count_complete_periods_and_true_adb():
    projected = trusted_plaid_periods(extra_transactions=[
        {"date": "2026-11-02", "amount": -100000, "name": "Loan proceeds"},
        {"date": "2026-11-03", "amount": -100000, "name": "Internal transfer"},
    ])
    result = evaluate(projected, selected_account_key=projected[-1].account_key)
    assert result.status == "pass"
    assert [(row.qualifying_deposits, row.qualifying_deposit_count) for row in result.periods] == [(Decimal("30000"), 4)] * 3
    assert all(row.true_adb == Decimal("5000") and row.complete is True and row.adverse_signals_verified for row in result.periods)


@pytest.mark.parametrize("changes,expected_check", [
    ({"extra_transactions": [{"date": "2026-11-03", "amount": -100, "name": "Unknown incoming wire"}]}, "qualifying_deposits"),
    ({"extra_transactions": [{"date": "2026-11-03", "amount": 100, "name": "Returned ACH payment"}]}, "bank_adverse_signal"),
    ({"missing_balance": "2026-11-03"}, "true_adb"),
])
def test_real_plaid_unknown_credits_returned_payments_and_daily_gaps_remain_manual(changes, expected_check):
    projected = trusted_plaid_periods(**changes)
    result = evaluate(projected, selected_account_key=projected[-1].account_key)
    assert result.status == "manual"
    assert any(check.key == expected_check and check.status == "manual" for check in result.checks)


def test_projection_rejects_unmatched_unaccepted_and_ambiguous_account_sources():
    row = source_row()
    row["_identity_verified"] = False
    assert not screen.project_statement_periods([row])[0].evidence_verified
    row["accepted"] = False
    assert not screen.project_statement_periods([row])[0].evidence_verified
    assert screen.project_statement_periods([source_row(account_last4=None)]) == []


def test_plaid_projection_derives_qualifying_counts_only_from_complete_classified_transactions():
    row = source_row(qualifying_deposit_count=None, qualifying_deposits=None, average_daily_balance=None,
        average_ledger_balance=3000, transaction_period_complete=True, balance_days_observed=30,
        nsf_or_overdraft_count=0, negative_balance_dates=[])
    row["_plaid_accounts"] = [{"account": {"institution": "Example Bank", "mask": "1234"},
        "transactions": [{"date": f"2026-11-{day:02d}", "amount": 7500, "description": "Stripe payout"} for day in (1, 8, 15, 22)]
            + [{"date": "2026-11-02", "amount": 100000, "description": "Loan proceeds"}]}]
    projected = screen.project_statement_periods([row])[0]
    assert projected.qualifying_deposits == Decimal("30000") and projected.qualifying_deposit_count == 4
    assert projected.adb_basis == "plaid_daily_balances" and projected.adverse_signals_verified
    row["_plaid_accounts"][0]["transactions"].append({"date": "2026-11-03", "amount": 5000, "description": "Unknown incoming wire"})
    projected = screen.project_statement_periods([row])[0]
    assert projected.qualifying_deposit_count is None and projected.qualifying_deposits is None


@pytest.fixture
def profile_projection(monkeypatch):
    from app.services import application_programs, financial_cockpit, financial_version_selection

    file_id, analysis_id = uuid4(), uuid4()
    file = SimpleNamespace(id=file_id, content_hash="a" * 64, document_version_status="current", document_version_number=2)
    analysis = SimpleNamespace(id=analysis_id, status="completed", content_hash="a" * 64,
        analysis_version=4, provider="document", analysis={})
    rows = [source_row(month=month) for month in (9, 10, 11)]
    for row in rows:
        row["file_id"] = str(file_id)
        row["identity_association"] = {"allows_financial_use": True}
    profile = SimpleNamespace(id=uuid4(), counted_bank_accounts=[], bank_account_aliases={})
    monkeypatch.setattr(application_programs, "_evidence_inventory", AsyncMock(return_value=([file], {file_id: analysis}, {})))
    monkeypatch.setattr(application_programs, "accepted_evidence_file_ids", AsyncMock(return_value={file_id}))
    monkeypatch.setattr(financial_cockpit, "associated_analysis_rows", AsyncMock(side_effect=lambda *_args: copy.deepcopy(rows)))
    debt = AsyncMock(return_value=None)
    monkeypatch.setattr(financial_version_selection, "accepted_debt_schedule_snapshot", debt)
    return profile, rows, file, analysis, debt


@pytest.mark.asyncio
async def test_profile_selects_unique_verified_account_and_uses_classified_bank_position_without_debt_schedule(profile_projection):
    profile, rows, _file, _analysis, debt = profile_projection
    key = screen.project_statement_periods([rows[-1]])[0].account_key
    rows[-1]["key_facts"]["mca_position"] = {"complete": True, "as_of": "2026-11-30", "account_key": key,
        "active_mca_count": 0, "obligations": []}
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == "pass" and result.active_mca_count == 0 and result.selected_account_key == key
    assert result.account_choices == ({"key": key, "label": key, "verified": True, "period_count": 3},)
    debt.assert_not_awaited()
    assert profile.counted_bank_accounts == []  # Screen never saves its inferred choice.


@pytest.mark.asyncio
async def test_profile_unknown_mca_position_is_manual_without_forcing_a_schedule(profile_projection):
    profile, _rows, _file, _analysis, _debt = profile_projection
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == "manual" and result.active_mca_count is None
    assert all("debt schedule" not in reason.casefold() for reason in result.reasons)


@pytest.mark.asyncio
async def test_profile_stale_hash_never_counts_as_verified_and_does_not_auto_choose(profile_projection):
    profile, _rows, _file, analysis, _debt = profile_projection
    analysis.content_hash = "b" * 64
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == "manual" and result.selected_account_key is None


@pytest.mark.asyncio
async def test_profile_ambiguous_multiple_accounts_wait_for_selection(profile_projection):
    profile, rows, _file, _analysis, _debt = profile_projection
    duplicate = copy.deepcopy(rows[-1])
    duplicate["key_facts"]["account_last4"] = "5678"
    rows.append(duplicate)
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.selected_account_key is None and result.status == "manual" and len(result.account_choices) == 2


@pytest.mark.asyncio
async def test_profile_accepted_verified_debt_position_is_optional_supplement(profile_projection):
    profile, _rows, _file, _analysis, debt = profile_projection
    debt.return_value = SimpleNamespace(id=uuid4(), source_file_id=None,
        body={"no_debt": True, "debts": []})
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == "pass" and result.active_mca_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("modified,payment_status,expected", [
    (False, "current", "pass"), (True, "current", "manual"),
    (False, "delinquent", "manual"), (None, "current", "manual"), (False, None, "manual"),
])
async def test_accepted_mca_schedule_retains_canonical_modification_and_payment_evidence(profile_projection, modified, payment_status, expected):
    profile, _rows, _file, _analysis, debt = profile_projection
    debt.return_value = SimpleNamespace(id=uuid4(), source_file_id=None, body={"debts": [{
        "id": "distinct-advance-1", "lender": "Example Funder", "debt_type": "merchant_cash_advance",
        "balance": "1000", "monthly_payment": "100", "mca_modified": modified, "payment_status": payment_status,
    }]})
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", [
    {"mca_position": {"complete": False, "as_of": "2026-11-30", "active_mca_count": 1, "obligations": []}},
    {"recurring_debits": [{"is_mca": True, "active": True, "lender": "Example MCA"}]},
    {"months": [{"month": "2026-11", "recurring_debits": [{"kind_guess": "merchant_cash_advance", "payee": "Example MCA"}]}]},
])
async def test_no_debt_schedule_cannot_erase_positive_incomplete_bank_mca_evidence(profile_projection, hint):
    profile, rows, _file, _analysis, debt = profile_projection
    rows[-1]["key_facts"].update(hint)
    debt.return_value = SimpleNamespace(id=uuid4(), source_file_id=None, body={"no_debt": True, "debts": []})
    result = await screen.evaluate_profile_bank_screen(object(), profile, as_of=AS_OF)
    assert result.status == "manual" and result.active_mca_count is None
    assert any("MCA" in reason for reason in result.reasons)


def test_classified_mca_position_must_be_complete_current_and_consistent():
    row = source_row()
    key = screen.project_statement_periods([row])[0].account_key
    row["key_facts"]["mca_position"] = {"complete": True, "as_of": "2026-11-30", "account_key": key,
        "active_mca_count": 1, "obligations": []}
    position = screen._bank_mca_position([row], key, {}, AS_OF)
    assert position is not None and position[2] is False
    row["key_facts"]["mca_position"]["complete"] = False
    assert screen._bank_mca_position([row], key, {}, AS_OF) is None
