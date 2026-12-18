from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import plaid_policy


def _item(**overrides):
    values = {
        "status": "active",
        "plaid_products": [],
        "plaid_unavailable_products": [],
        "plaid_products_checked_at": object(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_policy_supports_all_three_valid_modes(monkeypatch):
    monkeypatch.setattr(
        plaid_policy.plaid_client, "products", lambda: ["assets", "statements"]
    )

    for policy, expected in (
        (plaid_policy.PlaidProductPolicy(True, False), ["assets"]),
        (plaid_policy.PlaidProductPolicy(False, True), ["statements"]),
        (
            plaid_policy.PlaidProductPolicy(True, True),
            ["assets", "statements"],
        ),
    ):
        policy.validate()
        assert policy.selected_products == expected


def test_policy_refuses_disabling_both_products():
    with pytest.raises(plaid_policy.InvalidPlaidPolicy):
        plaid_policy.PlaidProductPolicy(False, False).validate()


def test_policy_refuses_a_product_outside_the_deployment_allowlist(monkeypatch):
    monkeypatch.setattr(plaid_policy.plaid_client, "products", lambda: ["assets"])

    with pytest.raises(plaid_policy.PlaidProductUnavailable) as caught:
        plaid_policy.PlaidProductPolicy(True, True).validate()

    assert caught.value.unavailable == ["statements"]
    assert caught.value.available == ["assets"]


def test_item_authorization_tracks_pending_and_fallback_products():
    policy = plaid_policy.PlaidProductPolicy(True, True)
    item = _item(plaid_products=["assets"])

    assert plaid_policy.pending_products(item, policy) == ["statements"]
    assert plaid_policy.authorization_state(item, policy) == "client_authorization_required"

    plaid_policy.mark_optional_statements_unavailable(item, policy)

    assert plaid_policy.pending_products(item, policy) == []
    assert plaid_policy.authorization_state(item, policy) == "fallback_required"


def test_statements_only_can_use_the_pdf_fallback():
    policy = plaid_policy.PlaidProductPolicy(False, True)
    item = _item()

    plaid_policy.mark_optional_statements_unavailable(item, policy)

    assert item.plaid_unavailable_products == ["statements"]
    assert plaid_policy.pending_products(item, policy) == []
    assert plaid_policy.authorization_state(item, policy) == "fallback_required"


@pytest.mark.asyncio
async def test_linked_profile_uses_dealer_policy_as_authority(monkeypatch):
    # The deployment has both products, so the dealer's preference is what shows.
    monkeypatch.setattr(plaid_policy.plaid_client, "products", lambda: ["assets", "statements"])
    dealer = SimpleNamespace(
        plaid_assets_enabled=False,
        plaid_statements_enabled=True,
    )
    profile = SimpleNamespace(
        dealer_id="dealer-1",
        plaid_assets_enabled=True,
        plaid_statements_enabled=False,
    )

    class Db:
        async def get(self, _model, key):
            assert key == "dealer-1"
            return dealer

    policy, owner = await plaid_policy.for_profile(Db(), profile)

    assert owner is dealer
    assert policy.selected_products == ["statements"]


@pytest.mark.asyncio
async def test_handoff_preserves_the_latest_explicit_policy():
    now = datetime.now(UTC)
    dealer = SimpleNamespace(
        plaid_assets_enabled=True,
        plaid_statements_enabled=False,
        plaid_policy_updated_at=now - timedelta(hours=1),
        plaid_policy_updated_by_user_id="dealer-actor",
    )
    profile = SimpleNamespace(
        plaid_assets_enabled=False,
        plaid_statements_enabled=True,
        plaid_policy_updated_at=now,
        plaid_policy_updated_by_user_id="profile-actor",
    )

    await plaid_policy.copy_latest_policy_on_handoff(dealer, profile)

    assert dealer.plaid_assets_enabled is False
    assert dealer.plaid_statements_enabled is True
    assert dealer.plaid_policy_updated_at == now
    assert dealer.plaid_policy_updated_by_user_id == "profile-actor"

@pytest.mark.asyncio
@pytest.mark.parametrize("application", [True, False], ids=["application", "dealer"])
@pytest.mark.parametrize(
    ("scope", "item_scope", "refresh_statements"),
    [
        (["assets"], ["assets", "statements"], False),
        (["assets", "statements"], ["assets"], False),
        (["assets", "statements"], ["assets", "statements"], True),
        (None, ["assets", "statements"], False),
    ],
    ids=["needs-owner-consent", "needs-item-authorization", "fully-authorized", "no-active-grant"],
)
async def test_sync_gates_each_product_without_interrupting_assets(
    monkeypatch, application, scope, item_scope, refresh_statements
):
    from app.dealer_os.models import DealerPlaidItem
    from app.dealer_os.services import bank_consent, plaid_assets, plaid_sync
    from app.models.application_profile import ApplicationPlaidItem
    from app.services import application_plaid_sync, plaid_lifecycle

    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "assets,statements")
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "sandbox")
    owner_id = uuid4()
    item_type = ApplicationPlaidItem if application else DealerPlaidItem
    owner_key = "profile_id" if application else "dealer_id"
    item = item_type(
        id=uuid4(),
        item_id="sandbox-item",
        environment="sandbox",
        status="active",
        plaid_products=item_scope,
        plaid_products_checked_at=datetime.now(UTC),
        **{owner_key: owner_id},
    )
    owner = SimpleNamespace(
        id=owner_id, primary_bucket_id=uuid4(),
        plaid_assets_enabled=True, plaid_statements_enabled=True
    )
    monkeypatch.setattr(
        plaid_policy, "for_item", AsyncMock(return_value=(plaid_policy.from_owner(owner), owner))
    )
    consent = SimpleNamespace(
        granted=True, revoked_at=None, disclosure_version=bank_consent.BANK_DISCLOSURE_VERSION, product_scope=scope
    ) if scope else None
    monkeypatch.setattr(
        bank_consent, "state", AsyncMock(return_value=bank_consent.ConsentState(
            granted=bool(scope),
            version=bank_consent.BANK_DISCLOSURE_VERSION,
            product_scope=tuple(scope or []),
        ))
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=owner), flush=AsyncMock(), commit=AsyncMock(),
        execute=AsyncMock(side_effect=[
            SimpleNamespace(scalar_one_or_none=lambda: consent),
            SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [item])),
            SimpleNamespace(scalar_one_or_none=lambda: None),
        ]),
    )
    asset_report = SimpleNamespace(status="pending")
    create_assets = AsyncMock(return_value=asset_report)
    ensure_assets = AsyncMock(return_value=(asset_report, True))
    monkeypatch.setattr(plaid_lifecycle, "create_asset_report", create_assets)
    monkeypatch.setattr(plaid_assets, "ensure_asset_report", ensure_assets)
    monkeypatch.setattr(plaid_sync, "_bookkeep", AsyncMock())
    monkeypatch.setattr(plaid_policy.plaid_client, "decrypt_token", lambda _token: "sandbox-token")
    refresh = AsyncMock()
    list_statements = AsyncMock()
    download = AsyncMock()
    monkeypatch.setattr(plaid_policy.plaid_client, "statements_refresh", refresh)
    monkeypatch.setattr(plaid_policy.plaid_client, "statements_list", list_statements)
    monkeypatch.setattr(plaid_policy.plaid_client, "statements_download", download)

    sync = application_plaid_sync if application else plaid_sync
    result = await sync.sync_item(db, item, scheduled=True)

    expected_asset_operation = create_assets if application else ensure_assets
    assert expected_asset_operation.await_count == int(bool(scope))
    assert refresh.await_count == int(refresh_statements)
    list_statements.assert_not_awaited()
    download.assert_not_awaited()
    assert result["pulled"] == int(bool(scope))
    assert result["failed"] == 0
    if scope and not refresh_statements:
        assert item.update_mode_reason == "add_statements"
        assert plaid_policy.authorization_state(
            item, plaid_policy.from_owner(owner)
        ) == "client_authorization_required"
