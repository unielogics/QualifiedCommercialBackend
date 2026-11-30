"""A file held for the desk still shows its own numbers.

An MCA refinance outside the automatic program is reviewed by a person: no AI
review runs on it, by rule. Live intelligence took three of its figures
(deposits, debt burden, tax revenue) from that review, so on such a file they
read "Needs evidence" even with a year of statements on file. They now come
from the same read model as the Financials tab
(``financial_metric_reporting.current_figures_projection``), for the desk and
the partner only. Nothing is screened or decided, and the client's room is
unchanged. Every figure here is made up.
"""

from __future__ import annotations

import inspect
from copy import deepcopy

from app.routers import dealer_ai_intake as core
from app.services.financial_metric_reporting import (
    DESK_HELD_BASIS,
    current_figures_projection,
    current_review_projection,
)
from app.tests.test_financial_metric_review import build, file, pnl, tax


def _statements(months=(1, 2, 3), deposits=10000):
    return [
        file(
            "bank_statement",
            {"bank": "Bank", "account_last4": "1234", "statement_period": f"2026-{month:02d}",
             "total_deposits_and_credits": deposits, "total_withdrawals_and_debits": 8000},
            key=f"bank-{month}",
        )
        for month in months
    ]


def test_the_three_figures_a_review_would_have_filled_come_from_the_current_documents() -> None:
    cockpit = build([*_statements(), tax(gross_receipts=640000, tax_form="1120-S")])

    result = current_figures_projection({}, cockpit)
    metrics = result["key_metrics"]

    # Exactly what the Financials tab shows.
    assert metrics["annualized_adjusted_deposits"] == cockpit["bank"]["summary"]["annualized_deposits"] == 120000
    assert metrics["estimated_debt_burden"] == cockpit["debt"]["service"]["annual"] == 12000
    assert metrics["debt_service_source"] == cockpit["debt"]["service"]["source"]
    assert metrics["ytd_annualized_revenue"] == 640000 and metrics["revenue_source"] == "tax_return"
    assert metrics["estimated_dscr"] == cockpit["dscr"]["headline"]["value"]
    assert metrics["financial_metrics_basis"] == DESK_HELD_BASIS
    assert metrics["financial_metrics_source"] == "current_financial_cockpit"


def test_a_figure_the_documents_do_not_support_stays_empty() -> None:
    # Two months of statements are not enough to annualize, and there is no return.
    metrics = current_figures_projection({}, build([*_statements(months=(1, 2)), pnl()]))["key_metrics"]
    assert metrics["annualized_adjusted_deposits"] is None
    assert metrics["ytd_annualized_revenue"] is None and metrics["revenue_source"] is None
    # Bank deposits are never promoted into revenue.
    only_bank = current_figures_projection({}, build(_statements()))["key_metrics"]
    assert only_bank["annualized_adjusted_deposits"] == 120000
    assert only_bank["ytd_annualized_revenue"] is None


def test_old_numbers_on_the_file_are_replaced_and_its_words_are_left_alone() -> None:
    stored = {
        "probability_status": "Promising but needs one clarification",
        "strengths": ["Steady deposits"],
        "key_metrics": {"annualized_adjusted_deposits": 999999, "estimated_debt_burden": 1, "ytd_annualized_revenue": 5, "estimated_dscr": 99},
    }
    before = deepcopy(stored)

    result = current_figures_projection(stored, build(_statements()))

    assert result["key_metrics"]["annualized_adjusted_deposits"] == 120000
    assert result["key_metrics"]["estimated_debt_burden"] == 12000
    assert result["key_metrics"]["ytd_annualized_revenue"] is None
    assert result["key_metrics"]["estimated_dscr"] != 99
    assert result["strengths"] == ["Steady deposits"]
    assert stored == before  # the stored result is never rewritten


def test_when_the_current_figures_cannot_be_loaded_nothing_cached_is_shown() -> None:
    stored = {"key_metrics": {"annualized_adjusted_deposits": 999999, "estimated_debt_burden": 1, "ytd_annualized_revenue": 5}}
    metrics = current_figures_projection(stored, None)["key_metrics"]
    assert metrics["annualized_adjusted_deposits"] is None
    assert metrics["estimated_debt_burden"] is None and metrics["debt_service_source"] is None
    assert metrics["ytd_annualized_revenue"] is None
    assert metrics["financial_metrics_source"] == "current_financial_evidence_unavailable"


def test_a_reviewed_file_keeps_the_figures_its_review_worked_out() -> None:
    # The ordinary projection is unchanged: only a desk-held file takes the three figures from the cockpit.
    reviewed = {"key_metrics": {"annualized_adjusted_deposits": 131000, "estimated_debt_burden": 14000}}
    metrics = current_review_projection(reviewed, build(_statements()))["key_metrics"]
    assert metrics["annualized_adjusted_deposits"] == 131000 and metrics["estimated_debt_burden"] == 14000
    assert "financial_metrics_basis" not in metrics


def test_only_the_desk_and_the_partner_get_the_figures_and_the_routing_verdict_is_untouched() -> None:
    source = inspect.getsource(core._response)
    held = source.index("current_figures_projection(_latest_result_for_intake(intake), current_cockpit)")
    branch = source.rindex("elif readiness_profile is not None and (include_management or admin_thread):", 0, held)
    # Inside the desk / partner branch, under the hold, and without replacing the verdict the rest of the response reads.
    assert 'if mca_policy is not None and not mca_policy["auto_underwriting_allowed"]:' in source[branch:held]
    assert "latest_result = current_result_projection" not in source[source.rindex("if mca_policy", 0, held):held]
    # The AI review of a held file is still never shown.
    assert "review = None  # Historical AI screening is not a current eligibility decision." in source
