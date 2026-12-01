from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import payments
from app.services import servicing_funding as funding


def records():
    profile = SimpleNamespace(id=uuid4())
    facility = SimpleNamespace(id=uuid4(), profile_id=profile.id, status="closed", refinanced_by_id=None,
                               creditor_name="Example Credit", closing_reference="Wire 9701", terms={"amount": "30100.25"},
                               term_kind="application_term_sheet", closing_date=date(2026, 11, 30))
    confirmation = SimpleNamespace(id=uuid4(), application_profile_id=profile.id, version=1, superseded_at=None,
                                   actual_funding_date=facility.closing_date, actual_funded_amount=Decimal("30100.25"),
                                   funding_party_name="Example Credit", funding_reference="Wire 9701", production_package_id=None)
    return profile, facility, confirmation


@pytest.mark.asyncio
async def test_funding_once_or_reuse_exact_confirmation(monkeypatch):
    profile, facility, receipt = records()
    current = AsyncMock(return_value=None)
    create = AsyncMock(return_value=receipt)
    monkeypatch.setattr(payments, "_current_confirmation", current)
    monkeypatch.setattr(payments, "confirm_actual_funding", create)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None))
    await funding.record_funding_at_close(db, profile, facility, SimpleNamespace(id=uuid4()))
    assert facility.funding_confirmation_id == receipt.id
    payload = create.await_args.kwargs["payload"]
    assert payload.funding_reference == facility.closing_reference and payload.actual_funded_amount == receipt.actual_funded_amount
    current.return_value = receipt
    await funding.record_funding_at_close(db, profile, facility, SimpleNamespace(id=uuid4()))
    create.assert_awaited_once()
    db.scalar.return_value = uuid4()
    with pytest.raises(HTTPException, match="another loan"):
        await funding.record_funding_at_close(db, profile, facility, None)


@pytest.mark.asyncio
async def test_unreconciled_prior_funding_cannot_be_overwritten(monkeypatch):
    profile, loan, prior = records()
    prior.actual_funded_amount += Decimal(".01")
    monkeypatch.setattr(payments, "_current_confirmation", AsyncMock(return_value=prior))
    create = AsyncMock()
    monkeypatch.setattr(payments, "confirm_actual_funding", create)
    with pytest.raises(HTTPException, match="Reconcile"):
        await funding.record_funding_at_close(SimpleNamespace(scalar=AsyncMock(return_value=None)), profile, loan, None)
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_independent_closings_preserve_their_own_confirmation_until_correction():
    profile, loan, receipt = records()
    loan.funding_confirmation_id = receipt.id
    db = SimpleNamespace(get=AsyncMock(return_value=receipt), execute=AsyncMock())
    assert await funding.loan_confirmation(db, profile.id, loan) is receipt
    receipt.superseded_at = datetime.now(UTC)
    db.execute.return_value = SimpleNamespace(all=lambda: [(uuid4(), uuid4())])
    assert await funding.loan_confirmation(db, profile.id, loan) is receipt
    db.execute.return_value = SimpleNamespace(all=lambda: [(uuid4(), None), (uuid4(), uuid4())])
    assert await funding.loan_confirmation(db, profile.id, loan) is None
    receipt.superseded_at = None
    loan.refinanced_by_id = uuid4()
    assert await funding.loan_confirmation(db, profile.id, loan) is None
