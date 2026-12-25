from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services.financial_debt_actions import (
    active_debt,
    already_paid,
    apply_debt_action,
    preserve_closing_history,
)


def _body():
    return {"debts": [
        {"id": str(uuid4()), "lender": "Example", "balance": "100", "monthly_payment": "10", "status": "active", "origin": "client_form"},
        {"id": str(uuid4()), "lender": "Example LLC", "balance": "100", "monthly_payment": "10", "status": "active", "origin": "admin"},
    ]}


def test_paid_debt_and_alias_are_immutable_but_forms_can_omit_them():
    body = _body()
    first, second = body["debts"]
    first.update(status="paid_off", balance="0.00")
    second.update(status="duplicate", duplicate_of_id=first["id"])
    fresh = {"id": str(uuid4()), "lender": "New facility", "balance": "50"}
    incoming = {"debts": [fresh]}
    preserve_closing_history(incoming, body)
    assert incoming == {"debts": [fresh, first, second]}
    for row in (first, second):
        with pytest.raises(HTTPException, match="read-only"):
            apply_debt_action(body, {"op": "mark_paid_off", "row_id": row["id"]})
        with pytest.raises(HTTPException, match="read-only"):
            apply_debt_action(body, {"op": "restore", "row_id": row["id"]})
        with pytest.raises(HTTPException, match="read-only"):
            preserve_closing_history({"debts": [{**row, "balance": "1000"}]}, body)


async def test_paid_servicing_row_can_be_dismissed_and_restored_after_a_return(monkeypatch):
    from app.services import financial_workspace as workspace
    from app.services import loan_servicing_payments

    loan = SimpleNamespace(id=uuid4(), debt_id=uuid4())
    row = SimpleNamespace(id=loan.debt_id, status="active", evidence={"servicing_loan_id": str(loan.id)})
    profile = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(scalars=AsyncMock(return_value=Mock(all=lambda: [loan])))
    summary = {"installment_count": 12, "remaining_scheduled_cents": 0}
    monkeypatch.setattr(loan_servicing_payments, "servicing_summaries", AsyncMock(return_value={loan.id: summary}))
    retired = {"id": str(row.id), "status": "dismissed", "evidence": row.evidence}
    await workspace._check_serviced_exclusions(db, profile, [row], {str(row.id): retired})
    incoming = {"debts": []}
    preserve_closing_history(incoming, {"debts": [retired]})
    assert incoming == {"debts": [retired]}
    row.status = "dismissed"
    summary["remaining_scheduled_cents"] = 80000
    with pytest.raises(HTTPException, match="Restore"):
        await workspace._check_serviced_exclusions(db, profile, [row], {str(row.id): retired})
    await workspace._check_serviced_exclusions(db, profile, [row], {str(row.id): {**retired, "status": "active"}})


@pytest.mark.parametrize("operation", ["mark_paid_off", "delete", "duplicate"])
async def test_working_exclusion_checks_serviced_installments_before_preview(monkeypatch, operation):
    from app.services import financial_workspace as workspace
    from app.services import loan_servicing_payments

    profile = SimpleNamespace(id=uuid4())
    loan = SimpleNamespace(id=uuid4(), debt_id=uuid4())
    row = SimpleNamespace(id=loan.debt_id, profile_id=profile.id, status="active", evidence={"servicing_loan_id": str(loan.id)})
    existing = Mock()
    existing.scalars.return_value.all.return_value = [row]
    db = SimpleNamespace(execute=AsyncMock(return_value=existing), scalars=AsyncMock(return_value=Mock(all=lambda: [loan])))
    ledger = {loan.id: {"installment_count": 8, "remaining_scheduled_cents": 9900}}
    monkeypatch.setattr(loan_servicing_payments, "servicing_summaries", AsyncMock(return_value=ledger))
    target = str(uuid4())
    body = {"debts": [{"id": str(row.id), "status": "active"}, {"id": target, "status": "active"}]}
    updated = apply_debt_action(body, {"op": operation, "row_id": str(row.id), "target_row_id": target})
    with pytest.raises(HTTPException, match="serviced loan") as error:
        await workspace.validate_debt_scope(db, profile, updated)
    assert error.value.status_code == 409


def test_duplicate_retains_source_values_and_identity_without_changing_survivor():
    body = _body()
    before = deepcopy(body)
    first, second = [row["id"] for row in body["debts"]]
    out = apply_debt_action(body, {"op": "duplicate", "row_id": second, "target_row_id": first})
    assert body == before
    assert out["debts"][0] == before["debts"][0]
    assert out["debts"][1]["duplicate_of_id"] == first
    assert sum(float(row["balance"]) for row in out["debts"] if active_debt(row)) == 100
    restored = apply_debt_action(out, {"op": "restore", "row_id": second})
    assert active_debt(restored["debts"][1])
    assert restored["debts"][1]["origin"] == "admin"


def test_deleting_is_recoverable_and_never_removes_the_row():
    body = _body()
    row_id = body["debts"][0]["id"]
    out = apply_debt_action(body, {"op": "delete", "row_id": row_id})
    assert len(out["debts"]) == 2 and not active_debt(out["debts"][0])
    assert apply_debt_action(out, {"op": "restore", "row_id": row_id})["debts"][0]["balance"] == "100"


def test_already_paid_line_is_reversible_and_preserves_history_and_source_documents():
    from app.services.financial_version_selection import debt_schedule_monthly
    from app.services.financial_workspace import validate_body

    body = _body()
    original = body["debts"][0]
    original.update(debt_type="loc", balance="250000", monthly_payment="2500",
                    evidence={"source": "statement"}, evidence_links=[{"file_id": str(uuid4()), "role": "agreement"}])
    actor = str(uuid4())
    action = {"op": "mark_paid_off", "row_id": original["id"]}
    marked = apply_debt_action(body, action, actor_id=actor, actor_name="Test operator")
    assert debt_schedule_monthly(body) == 2510
    assert debt_schedule_monthly(marked) == 10
    row = marked["debts"][0]
    assert already_paid(row) and row["status"] == "dismissed"
    assert row["balance"] == "250000" and row["evidence_links"] == original["evidence_links"]
    assert row["evidence"]["removed"] == {
        "reason": "paid_off", "by": actor, "by_name": "Test operator", "at": marked["reconciliation_history"][0]["at"],
    }
    assert apply_debt_action(marked, action) == marked
    assert already_paid(validate_body("debt_schedule", marked)["debts"][0])
    visible = {"debts": [body["debts"][1]]}
    preserve_closing_history(visible, marked)
    assert visible["debts"][1] == row
    restored = apply_debt_action(marked, {"op": "restore", "row_id": original["id"]})
    assert restored["debts"][0]["evidence"] == original["evidence"]
    assert debt_schedule_monthly(restored) == 2510
    assert [item["op"] for item in restored["reconciliation_history"]] == ["mark_paid_off", "restore"]
    assert not already_paid(apply_debt_action(restored, {**action, "op": "delete"})["debts"][0])


def test_mark_last_line_paid_requires_a_separate_no_debt_declaration_until_restored():
    from app.services.financial_version_selection import debt_schedule_monthly

    body = _body()
    first, second = [row["id"] for row in body["debts"]]
    duplicate = apply_debt_action(body, {"op": "duplicate", "row_id": second, "target_row_id": first})
    with pytest.raises(HTTPException, match="active debt"):
        apply_debt_action(duplicate, {"op": "mark_paid_off", "row_id": second})
    removed = apply_debt_action(duplicate, {"op": "mark_paid_off", "row_id": first})
    assert not any(active_debt(row) for row in removed["debts"])
    assert debt_schedule_monthly(removed) is None
    removed["no_debt"] = True
    assert debt_schedule_monthly(removed) == 0
    restored = apply_debt_action(removed, {"op": "restore", "row_id": first})
    assert restored["no_debt"] is False and debt_schedule_monthly(restored) == 10


async def test_outstanding_serviced_loan_cannot_be_marked_already_paid_in_a_draft(monkeypatch):
    from app.services import financial_workspace as workspace
    from app.services import loan_servicing_payments

    profile = SimpleNamespace(id=uuid4())
    loan = SimpleNamespace(id=uuid4(), debt_id=uuid4())
    row = SimpleNamespace(id=loan.debt_id, status="active", profile_id=profile.id,
                          evidence={"servicing_loan_id": str(loan.id)})
    db = SimpleNamespace(execute=AsyncMock(return_value=Mock(scalars=lambda: Mock(all=lambda: [row]))),
                         scalars=AsyncMock(return_value=Mock(all=lambda: [loan])))
    ledger = {loan.id: {"installment_count": 12, "remaining_scheduled_cents": 100}}
    monkeypatch.setattr(loan_servicing_payments, "servicing_summaries", AsyncMock(return_value=ledger))
    body = {"debts": [{"id": str(row.id), "evidence": row.evidence}]}
    marked = apply_debt_action(body, {"op": "mark_paid_off", "row_id": str(row.id)})
    with pytest.raises(HTTPException, match="unpaid installments"):
        await workspace.validate_debt_scope(db, profile, marked)


@pytest.mark.parametrize("target", ["self", "missing", "inactive"])
def test_duplicate_rejects_invalid_targets(target):
    body = _body()
    row_id = body["debts"][0]["id"]
    target_id = row_id if target == "self" else str(uuid4()) if target == "missing" else body["debts"][1]["id"]
    if target == "inactive":
        body["debts"][1]["status"] = "dismissed"
    with pytest.raises(HTTPException) as exc:
        apply_debt_action(body, {"op": "duplicate", "row_id": row_id, "target_row_id": target_id})
    assert exc.value.status_code == 422


def test_payoff_attachment_is_separate_from_contract_and_explicitly_selected():
    body = _body()
    row_id, file_id, old_file = body["debts"][0]["id"], str(uuid4()), str(uuid4())
    body["debts"][0]["document_id"] = str(uuid4())
    body["debts"][0]["evidence_links"] = [{"file_id": old_file, "role": "payoff", "is_current": True}]
    out = apply_debt_action(body, {"op": "link_document", "row_id": row_id, "file_id": file_id, "role": "payoff", "payoff_amount": "95.00"})
    assert "payoff_amount" not in out["debts"][0]
    out = apply_debt_action(out, {"op": "select_payoff", "row_id": row_id, "file_id": file_id, "payoff_date": "2026-11-05"})
    row = out["debts"][0]
    assert row["document_id"] == body["debts"][0]["document_id"]
    assert row["payoff_amount"] == "95.00"
    assert sum(bool(link["is_current"]) for link in row["evidence_links"]) == 1
    assert row["payoff_date"] == "2026-11-05"
    cleared = apply_debt_action(out, {"op": "select_payoff", "row_id": row_id, "file_id": file_id, "payoff_amount": None})
    assert cleared["debts"][0]["payoff_amount"] is None
    assert cleared["debts"][0]["payoff_date"] == "2026-11-05"


def test_duplicate_aliases_retarget_directly_without_chains():
    body = _body()
    third = {"id": str(uuid4()), "lender": "Other", "status": "active"}
    body["debts"].append(third)
    first, second = [row["id"] for row in body["debts"][:2]]
    out = apply_debt_action(body, {"op": "duplicate", "row_id": first, "target_row_id": second})
    out = apply_debt_action(out, {"op": "duplicate", "row_id": second, "target_row_id": third["id"]})
    assert out["debts"][0]["duplicate_of_id"] == third["id"]
    assert out["debts"][1]["duplicate_of_id"] == third["id"]


def test_deleting_survivor_keeps_duplicate_alias_group_recoverable():
    body = _body()
    first, second = [row["id"] for row in body["debts"]]
    duplicate = apply_debt_action(body, {"op": "duplicate", "row_id": second, "target_row_id": first})
    removed = apply_debt_action(duplicate, {"op": "delete", "row_id": first})
    assert all(row["status"] == "dismissed" for row in removed["debts"])
    assert removed["debts"][1]["previous_duplicate_of_id"] == first
    assert removed["debts"][1]["duplicate_of_id"] is None
