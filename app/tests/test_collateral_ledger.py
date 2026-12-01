from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.enums import Role
from app.schemas.investor_collateral import CollateralPatch, CollateralRead
from app.services import investor_collateral
from app.services.application_terms_pdf import _collateral_html


def asset(kind="vehicle", **values):
    return {"id": str(uuid4()), "asset_type": kind, "description": "Business asset", "currency": "USD", **values}


def test_pledge_and_value_are_independent_of_lien_capacity_and_whole_loan_ltv():
    car = asset(estimated_value="30000.00", existing_liens_total="5000.01", available_lien_amount="24000.00",
                proposed_pledge_amount="10000.00")
    bank = asset("bank_account", estimated_value="10000", existing_liens_total="15000", proposed_pledge_amount="0")
    frozen = {"enabled": True, "assets": [car, bank]}
    ledger = investor_collateral.collateral_ledger(frozen, loan_amount="35000", loan_currency="USD")
    assert ledger["rows"][car["id"]] == {"advance_pct": "33.33", "net_equity": "24999.99"}
    assert ledger["rows"][bank["id"]] == {"advance_pct": "0.00", "net_equity": "0.00"}
    assert ledger["totals"]["USD"] == {
        "row_count": 2, "advance_pct": "25.00", "estimated_value": "40000.00", "proposed_pledge_amount": "10000.00",
        "net_equity": "24999.99", "available_lien_amount": None, "existing_liens_total": "20000.01",
    }
    assert ledger["loan_to_value_pct"] == "87.50"
    assert investor_collateral.collateral_ledger({**frozen, "enabled": False},
        loan_amount=35000, loan_currency="USD")["loan_to_value_pct"] is None
    assert investor_collateral.collateral_ledger(frozen, loan_amount=35000, loan_currency="CAD")["loan_to_value_pct"] is None


def test_partial_rows_mixed_currencies_and_zero_values_do_not_imply_a_pledge_or_ltv():
    business = asset("business", estimated_value="30000", existing_liens_total="0", proposed_pledge_amount="10000")
    jewelry = asset("jewelry", estimated_value="0", currency="EUR", proposed_pledge_amount="0")
    legacy = asset(available_lien_amount="9999")
    result = investor_collateral.collateral_ledger({"enabled": True, "assets": [business, jewelry, legacy]},
        loan_amount=10000, loan_currency="USD")
    assert result["loan_to_value_pct"] is None
    assert result["rows"][legacy["id"]] == {"advance_pct": None, "net_equity": None}
    assert result["totals"]["USD"] == {
        "row_count": 2, "advance_pct": None, "estimated_value": None, "existing_liens_total": None,
        "net_equity": None, "proposed_pledge_amount": None, "available_lien_amount": None,
    }
    assert result["totals"]["EUR"]["estimated_value"] == "0.00"
    assert result["totals"]["EUR"]["advance_pct"] is None
    assert result["rows"][jewelry["id"]]["advance_pct"] is None


def test_all_supported_rows_freeze_at_full_precision_and_appear_in_shared_terms_pdf():
    chosen_type = ("business", "jewelry", "bank_account", "vehicle", "equipment", "inventory", "receivables", "cash",
                   "securities", "other")
    assets = [asset(chosen_type[i % len(chosen_type)], description=f"Asset {i}", estimated_value="999999999999.00",
                    proposed_pledge_amount="999999999998.99") for i in range(100)]
    properties = [{"id": str(uuid4()), "address": {"street":f"Property {i}", "city":"City", "state":"FL", "postal_code":"33333"},
                   "estimated_value":"1000", "proposed_pledge_amount":"123.45"} for i in range(100)]
    valid = CollateralPatch(expected_revision=1, enabled=True, properties=properties, assets=assets)
    profile = SimpleNamespace(investor_collateral={**valid.model_dump(mode="json"), "revision":2})
    frozen = investor_collateral.snapshot(profile)
    profile.investor_collateral["assets"][0]["proposed_pledge_amount"] = None
    ledger = investor_collateral.collateral_ledger(frozen)
    assert ledger["totals"]["USD"]["row_count"] == 200
    assert ledger["totals"]["USD"]["proposed_pledge_amount"] == "100000000012244.00"
    assert CollateralRead(profile_id=uuid4(), ledger=ledger).model_dump(mode="json")["ledger"] == ledger
    html = _collateral_html(SimpleNamespace(collateral_snapshot=frozen, collateral_revision=2))
    assert "Property 99" in html and "Asset 99" in html
    assert "Proposed pledge: 123.45 USD" in html and "12.35%" in html
    with pytest.raises(ValidationError):
        CollateralPatch(expected_revision=1, enabled=True, assets=[*assets, asset()])
    with pytest.raises(ValidationError):
        CollateralPatch(expected_revision=1, enabled=True, assets=[asset(proposed_pledge_amount="0.001")])


@pytest.mark.asyncio
@pytest.mark.parametrize("value_sent, expected", [({}, "25000"), ({"proposed_pledge_amount": None}, None),
                                                 ({"proposed_pledge_amount": "0.00"}, "0.00")])
async def test_cached_editor_preserves_new_field_until_explicitly_changed(value_sent, expected):
    car = asset(proposed_pledge_amount="25000")
    editable = deepcopy(car)
    del editable["proposed_pledge_amount"]
    profile = SimpleNamespace(id=uuid4(), primary_bucket_id=None,
        investor_collateral={"enabled": True, "revision": 3, "assets": [car]})
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: profile)), flush=AsyncMock())
    with patch.object(investor_collateral, "property_options", AsyncMock(return_value=[])), \
         patch("app.services.application_profiles.log_profile_action", AsyncMock()):
        response = await investor_collateral.update(db, profile, CollateralPatch(expected_revision=3, enabled=True,
            assets=[{**editable, **value_sent}]), SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC))
    assert profile.investor_collateral["assets"][0]["proposed_pledge_amount"] == expected
    assert response.revision == 4


@pytest.mark.asyncio
async def test_excluding_and_explicitly_removing_last_asset_keeps_other_evidence():
    car = asset()
    property_id = str(uuid4())
    prop = {"id": property_id, "address": {"street": "12 Main", "city": "Rome", "state": "GA", "postal_code": "30161"}}
    profile = SimpleNamespace(id=uuid4(), primary_bucket_id=None,
        investor_collateral={"enabled": True, "revision": 1, "assets": [car], "properties": [prop]})
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: profile)), flush=AsyncMock())
    with patch.object(investor_collateral, "property_options", AsyncMock(return_value=[])), \
         patch("app.services.application_profiles.log_profile_action", AsyncMock()):
        result = await investor_collateral.update(db, profile,
            CollateralPatch(expected_revision=1, enabled=False, assets=[], removed_row_ids=[car["id"]]),
            SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC))
    assert result.assets == [] and str(result.properties[0].id) == property_id and result.enabled is False
    with pytest.raises(ValidationError, match="saved and removed"):
        CollateralPatch(expected_revision=2, enabled=True, properties=[prop], removed_row_ids=[property_id])
