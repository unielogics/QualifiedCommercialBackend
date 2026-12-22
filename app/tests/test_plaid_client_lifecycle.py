from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.dealer_os.services import plaid_client
from app.services import plaid_lifecycle, plaid_policy


@pytest.fixture(autouse=True)
def _plaid_environment(monkeypatch):
    monkeypatch.setenv("DEALER_OS_PLAID_CLIENT_ID", "client-id")
    monkeypatch.setenv("DEALER_OS_PLAID_SECRET", "secret")
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "production")
    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "statements,assets")
    monkeypatch.setenv("DEALER_OS_PLAID_CLIENT_NAME", "Qualified Commercial")
    monkeypatch.setenv("DEALER_OS_PLAID_WEBHOOK_URL", "https://api.example.test/plaid")


@pytest.mark.asyncio
async def test_initial_link_uses_fixed_platform_name_and_selected_products(monkeypatch):
    captured = {}

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "link-production"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    token = await plaid_client.create_link_token(
        dealer_id="file-1", dealer_name="Northstar Holdings LLC"
    )

    assert token == "link-production"
    assert captured["path"] == "/link/token/create"
    assert captured["payload"]["client_name"] == "Qualified Commercial"
    assert captured["payload"]["products"] == ["assets"]
    assert captured["payload"]["required_if_supported_products"] == ["statements"]
    assert "statements" in captured["payload"]
    assert captured["payload"]["webhook"] == "https://api.example.test/plaid"


@pytest.mark.asyncio
async def test_assets_only_link_does_not_request_unentitled_statements(monkeypatch):
    captured = {}
    monkeypatch.setenv("DEALER_OS_PLAID_PRODUCTS", "assets")

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "link-assets"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    token = await plaid_client.create_link_token(
        dealer_id="file-1", dealer_name="Northstar Holdings LLC"
    )

    assert token == "link-assets"
    assert captured["payload"]["products"] == ["assets"]
    assert "statements" not in captured["payload"]
    assert plaid_client.assets_enabled() is True
    assert plaid_client.statements_enabled() is False


@pytest.mark.asyncio
async def test_statements_only_link_requests_no_assets(monkeypatch):
    captured = {}

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "link-statements"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    token = await plaid_client.create_link_token(
        dealer_id="file-1",
        dealer_name="Northstar Holdings LLC",
        requested_products=["statements"],
    )

    assert token == "link-statements"
    assert captured["payload"]["products"] == ["statements"]
    assert "required_if_supported_products" not in captured["payload"]
    assert "statements" in captured["payload"]


@pytest.mark.asyncio
async def test_initial_link_never_exposes_a_long_customer_name(monkeypatch):
    captured = {}

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "link-production"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    await plaid_client.create_link_token(
        dealer_id="file-1",
        dealer_name="Very Long Operating Company LLC",
    )

    assert captured["payload"]["client_name"] == "Qualified Commercial"


@pytest.mark.asyncio
async def test_update_link_can_request_new_account_selection(monkeypatch):
    captured = {}

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "update-production"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    token = await plaid_client.create_update_link_token(
        access_token="access-production",
        client_user_id="file-1",
        display_name="Northstar Holdings LLC",
        account_selection_enabled=True,
    )

    assert token == "update-production"
    assert captured["path"] == "/link/token/create"
    assert captured["payload"]["access_token"] == "access-production"
    assert captured["payload"]["client_name"] == "Qualified Commercial"
    assert captured["payload"]["update"] == {"account_selection_enabled": True}


@pytest.mark.asyncio
async def test_update_link_adds_only_the_newly_selected_product(monkeypatch):
    captured = {}

    async def fake_post(path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return SimpleNamespace(json=lambda: {"link_token": "update-statements"})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    await plaid_client.create_update_link_token(
        access_token="access-production",
        client_user_id="file-1",
        add_products=["statements"],
    )

    assert captured["payload"]["products"] == ["statements"]
    assert "statements" in captured["payload"]


@pytest.mark.asyncio
async def test_completed_update_invalidates_cached_asset_report(monkeypatch):
    invalidated = {}
    item = SimpleNamespace(
        environment="production",
        encrypted_access_token="encrypted-token",
        accounts_label="Old operating account",
        status="error",
        error="reauthentication required",
        update_mode_reason="new_accounts_available",
        update_mode_account_selection=True,
        next_refresh_at=None,
        plaid_products=["assets"],
        plaid_unavailable_products=[],
    )
    db = object()

    monkeypatch.setattr(plaid_lifecycle, "decrypted_access_token", lambda _item: "access-token")

    async def fake_for_item(_db, _item):
        return plaid_policy.PlaidProductPolicy(True, False), object()

    async def fake_reconcile(_db, target_item):
        target_item.plaid_products = ["assets"]
        target_item.update_mode_reason = None
        return {"item": {"error": None}}

    async def fake_accounts_get(_token):
        return [
            {"name": "Operating", "mask": "4812"},
            {"name": "Payroll", "mask": "9021"},
        ]

    async def fake_remove_reports(target_db, target_item, *, strict):
        invalidated.update(db=target_db, item=target_item, strict=strict)

    monkeypatch.setattr(plaid_policy, "for_item", fake_for_item)
    async def fake_consented_products(_db, _item):
        return ["assets"]

    monkeypatch.setattr(plaid_policy, "consented_products", fake_consented_products)
    monkeypatch.setattr(plaid_policy, "reconcile_item", fake_reconcile)
    monkeypatch.setattr(plaid_client, "accounts_get", fake_accounts_get)
    monkeypatch.setattr(plaid_lifecycle, "remove_reports_for_item", fake_remove_reports)

    await plaid_lifecycle.complete_update(db, item)

    assert item.accounts_label == "Operating ··4812 · Payroll ··9021"
    assert item.status == "active"
    assert item.update_mode_reason is None
    assert item.update_mode_account_selection is False
    assert item.next_refresh_at is not None
    assert invalidated == {"db": db, "item": item, "strict": False}


@pytest.mark.asyncio
async def test_assets_and_item_removal_use_production_endpoints(monkeypatch):
    calls = []

    async def fake_post(path, payload, **_kwargs):
        calls.append((path, payload))
        if path == "/asset_report/create":
            return SimpleNamespace(
                json=lambda: {
                    "asset_report_id": "report-1",
                    "asset_report_token": "report-token-1",
                }
            )
        return SimpleNamespace(json=lambda: {})

    monkeypatch.setattr(plaid_client, "_post", fake_post)
    report_id, report_token = await plaid_client.asset_report_create(
        ["access-1", "access-2"], client_report_id="file-1", days_requested=90
    )
    await plaid_client.asset_report_remove(report_token)
    await plaid_client.item_remove("access-1")

    assert (report_id, report_token) == ("report-1", "report-token-1")
    assert calls[0][0] == "/asset_report/create"
    assert calls[0][1]["access_tokens"] == ["access-1", "access-2"]
    assert calls[0][1]["options"]["webhook"] == "https://api.example.test/plaid"
    assert calls[1] == ("/asset_report/remove", {"asset_report_token": "report-token-1"})
    assert calls[2] == ("/item/remove", {"access_token": "access-1"})


@pytest.mark.asyncio
async def test_statement_download_requires_a_pdf(monkeypatch):
    async def fake_post(_path, _payload, **_kwargs):
        return SimpleNamespace(content=b'{"error":"not a pdf"}')

    monkeypatch.setattr(plaid_client, "_post", fake_post)

    with pytest.raises(plaid_client.PlaidUnavailable, match="invalid statement PDF"):
        await plaid_client.statements_download("access-production", "statement-1")


@pytest.mark.asyncio
async def test_statements_refresh_requests_only_the_recent_refresh_window(monkeypatch):
    calls = []

    class FixedDate(plaid_client.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 9)

    async def fake_post(path, payload):
        calls.append((path, payload))

    monkeypatch.setattr(plaid_client, "date", FixedDate)
    monkeypatch.setattr(plaid_client, "_post", fake_post)

    await plaid_client.statements_refresh("access-1")

    assert calls == [(
        "/statements/refresh",
        {"access_token": "access-1", "start_date": "2026-11-09", "end_date": "2026-12-09"},
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed,expected_days", [(33, 33), (1, 1), (800, 730), (-1, 30)])
async def test_refresh_covers_delayed_extractions_without_exceeding_link_scope(
    monkeypatch, elapsed, expected_days
):
    from datetime import date, timedelta
    from unittest.mock import AsyncMock

    post = AsyncMock()
    monkeypatch.setattr(plaid_client, "_post", post)
    today = date.today()
    await plaid_client.statements_refresh("test", through=today - timedelta(days=elapsed))
    post.assert_awaited_once_with("/statements/refresh", {
        "access_token": "test",
        "start_date": (today - timedelta(days=expected_days)).isoformat(),
        "end_date": today.isoformat(),
    })


def test_production_environment_never_uses_the_sandbox_host():
    assert plaid_client.environment() == "production"
    assert plaid_client._base() == "https://production.plaid.com"
