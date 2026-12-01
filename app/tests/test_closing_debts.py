from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.services import closing_debts as debts
from app.services import financial_cockpit
from app.services import financial_workspace as workspace
from app.services.financial_version_selection import debt_schedule_monthly


def obligation(balance, payment):
    return {"id": str(uuid4()), "status": "active", "origin": "admin", "lender": "Sample lender",
            "balance": balance, "monthly_payment": payment}


def test_payoffs_pin_identity_amount_and_source():
    first, second = obligation("18000", "800"), obligation("20000", "900")
    source = {"file_id": str(uuid4()), "is_current": True, "role": "payoff", "payoff_date": "2026-10-15"}
    first.update(payoff_amount="17995.25", evidence_links=[source])
    body = {"debts": [first, second]}
    keys = ["row:" + first["id"]]
    item, = debts._snapshot(body, keys, set(), accepted=True)
    assert (item["debt_id"], item["amount"], item["payoff_file_id"]) == (first["id"], "17995.25", source["file_id"])
    for invalid in ([first["id"]], ["row:" + str(uuid4())], keys * 2):
        with pytest.raises(HTTPException):
            debts._snapshot(body, invalid, set(), accepted=True)
    with pytest.raises(HTTPException):
        debts._snapshot(body, keys, {first["id"]}, accepted=True)
    first.update(status="paid_off")
    with pytest.raises(HTTPException):
        debts._snapshot(body, keys, set(), accepted=True)


def test_payoff_of_a_serviced_loan_requires_current_amount():
    row = obligation("100000", "2500")
    row["evidence"] = {"servicing_loan_id": str(uuid4())}
    with pytest.raises(HTTPException, match="current payoff"):
        debts._snapshot({"debts": [row]}, ["row:" + row["id"]], set(), accepted=True)


@pytest.mark.asyncio
async def test_close_posts_only_selected_debt_and_preserves_unpublished_edits(monkeypatch):
    selected, retained = obligation("10000", "1000"), obligation("20000", "500")
    body = workspace.validate_body("debt_schedule", {"debts": [selected, retained]})
    working = deepcopy(body)
    working["debts"][1]["notes"] = "Unpublished review"
    facility = SimpleNamespace(id=uuid4(), term_sheet_id=uuid4(), term_sheet_version=2,
                               closing_date=date(2026, 11, 20))
    keys = ["row:" + selected["id"]]
    facility.payoffs = debts._snapshot(body, keys, set(), accepted=True)
    profile = SimpleNamespace(id=uuid4(), primary_bucket_id=uuid4(), financial_plan={"retire": keys, "terms_ref": {
        "id": str(facility.term_sheet_id), "version": 2}, "new_payment_monthly": 650, "new_loan_amount": 60000})
    family = SimpleNamespace(id=uuid4(), kind="debt_schedule")
    draft = SimpleNamespace(body=working, revision=1, base_version_id=uuid4())
    replacement = {**obligation("60000", "650"), "evidence": {"servicing_loan_id": str(facility.id)}}
    canonical = {}
    monkeypatch.setattr(debts, "_canonical", AsyncMock(return_value=(body, family.id)))
    monkeypatch.setattr(debts, "_replacement", lambda _: replacement)
    monkeypatch.setattr(debts, "superseded_payoff_debt_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(workspace, "resolve_family", AsyncMock(return_value=(family, draft)))
    monkeypatch.setattr(workspace, "validate_debt_scope", AsyncMock())

    async def publish(*args, **kwargs):
        assert kwargs["idempotency_key"] == f"closing-{facility.id}"
        canonical.update(deepcopy(draft.body))
        draft.base_version_id = uuid4()

    monkeypatch.setattr(workspace, "publish_version", publish)
    ledger = {UUID(row["id"]): SimpleNamespace(evidence={}) for row in [selected, retained, replacement]}
    db = SimpleNamespace(flush=AsyncMock(), get=AsyncMock(side_effect=lambda model, key: ledger[key]),
                         scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
    result = await debts.post_closing_debts(db, profile=profile, facility=facility, user=SimpleNamespace(id=uuid4()))
    assert result == UUID(replacement["id"])
    paid, kept, new = canonical["debts"]
    assert (paid["status"], paid["balance"]) == ("paid_off", "0.00")
    assert kept == body["debts"][1] and new["status"] == "active"
    assert debt_schedule_monthly(canonical) == 1150
    assert draft.body["debts"][1]["notes"] == "Unpublished review"
    assert profile.financial_plan["retire"] == [] and profile.financial_plan["new_payment_monthly"] is None
    assert ledger[result].balance_as_of == facility.closing_date
    assert not hasattr(ledger[UUID(retained["id"])], "balance_as_of")
    assert selected["status"] == "active"


@pytest.mark.asyncio
async def test_selected_draft_conflict_or_changed_quote_blocks_post(monkeypatch):
    selected = obligation("1000", "100")
    body = workspace.validate_body("debt_schedule", {"debts": [selected]})
    facility = SimpleNamespace(payoffs=debts._snapshot(body, ["row:" + selected["id"]], set(), accepted=True))
    draft = SimpleNamespace(body=deepcopy(body))
    draft.body["debts"][0]["balance"] = "550"
    monkeypatch.setattr(debts, "_canonical", AsyncMock(return_value=(body, uuid4())))
    monkeypatch.setattr(debts, "superseded_payoff_debt_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(workspace, "resolve_family", AsyncMock(return_value=(Mock(), draft)))
    monkeypatch.setattr(debts, "_replacement", lambda _: obligation("20000", "400"))
    stage = AsyncMock()
    monkeypatch.setattr(workspace, "stage_draft", stage)
    for message in ["working schedule", "payoff changed"]:
        with pytest.raises(HTTPException, match=message):
            await debts.post_closing_debts(Mock(), profile=SimpleNamespace(id=uuid4(), primary_bucket_id=uuid4()), facility=facility, user=Mock())
        body["debts"][0]["payoff_amount"] = "1001"
    stage.assert_not_awaited()


@pytest.mark.asyncio
async def test_previously_funded_sheet_is_excluded_from_new_proposal(monkeypatch):
    old = SimpleNamespace(id=uuid4(), version=1)
    new = SimpleNamespace(id=uuid4(), version=2)
    monkeypatch.setattr("app.services.application_terms.current_term_sheet", AsyncMock(return_value=new))
    db = SimpleNamespace(scalar=AsyncMock(side_effect=[uuid4(), uuid4()]))
    assert await financial_cockpit.recorded_terms_for_profile(db, SimpleNamespace(id=uuid4()), old) == (None, None)
    assert db.scalar.await_count == 2
