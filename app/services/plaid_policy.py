"""Per-file Plaid product policy and Item authorization reconciliation.

The environment variable says which products this deployment may call. The
DealerBusiness/ApplicationProfile row says which products this file selected,
and /item/get says which selected products each bank has actually authorized.
Keeping those three states separate prevents both accidental billing and
incorrectly treating a file preference as client consent.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os.models import DealerBusiness, DealerPlaidItem
from app.dealer_os.services import plaid_client
from app.models.application_profile import (
    ApplicationBankConsent,
    ApplicationPlaidItem,
    ApplicationProfile,
)

PlaidItem = DealerPlaidItem | ApplicationPlaidItem
PRODUCT_ORDER = ("assets", "statements")
PRODUCT_UPDATE_REASONS = {"add_assets", "add_statements", "add_products"}
NO_BANK_ACCOUNTS = "no_bank_accounts"
SELECT_ACCOUNT_MESSAGE = (
    "Plaid returned no usable business bank history. Select a business checking "
    "account, connect another bank, or upload statements."
)


def request_account_selection(item: PlaidItem) -> None:
    if item.status != "active":
        return
    item.update_mode_reason = NO_BANK_ACCOUNTS
    item.update_mode_account_selection = True
    item.error = SELECT_ACCOUNT_MESSAGE
    if "statements" not in item_products(item) and not item.statements_refresh_state:
        item.next_refresh_at = None


class InvalidPlaidPolicy(ValueError):
    pass


class PlaidProductUnavailable(RuntimeError):
    def __init__(self, unavailable: Iterable[str], available: Iterable[str]):
        self.unavailable = sorted(set(unavailable))
        self.available = sorted(set(available))
        super().__init__("Selected Plaid product is unavailable in this deployment")


def _clean_products(values: Iterable[object] | None) -> list[str]:
    found = {str(value).strip().lower() for value in (values or [])}
    return [product for product in PRODUCT_ORDER if product in found]


@dataclass(frozen=True)
class PlaidProductPolicy:
    assets_enabled: bool
    statements_enabled: bool

    @property
    def selected_products(self) -> list[str]:
        return [
            product
            for product, selected in (
                ("assets", self.assets_enabled),
                ("statements", self.statements_enabled),
            )
            if selected
        ]

    @property
    def available_products(self) -> list[str]:
        return plaid_client.products()

    def validate(self) -> None:
        if not self.selected_products:
            raise InvalidPlaidPolicy("At least one Plaid product must remain enabled")
        unavailable = set(self.selected_products) - set(self.available_products)
        if unavailable:
            raise PlaidProductUnavailable(unavailable, self.available_products)


def deployment_products() -> list[str]:
    """What this deployment may ask Plaid for. The allowlist the account has
    been enabled for; an unreadable setting falls back to Assets, the product
    every deployment has had."""
    try:
        return list(plaid_client.products())
    except plaid_client.PlaidUnavailable:
        return ["assets"]


def preferred_products(owner: DealerBusiness | ApplicationProfile) -> list[str]:
    """What the file asks for, before the deployment allowlist is applied —
    the flags on the row, for the desk to show as the file's setting."""
    return [
        product
        for product, selected in (
            ("assets", bool(owner.plaid_assets_enabled)),
            ("statements", bool(owner.plaid_statements_enabled)),
        )
        if selected
    ]


def from_owner(
    owner: DealerBusiness | ApplicationProfile, *, available: Iterable[str] | None = None
) -> PlaidProductPolicy:
    """The products a file actually gets: what it prefers, among what this
    deployment may call.

    The preference lives on the row — statement PDFs on for every file by
    default, the owner's call, because a bank-produced statement is the
    evidence a lender reads. The allowlist (DEALER_OS_PLAID_PRODUCTS) is what
    Plaid has enabled for the account. Until Plaid turns a product on, a file
    that prefers it simply does not request it in Link, is not asked to consent
    to it, and is never nagged to authorize it; the moment the allowlist grows,
    every such file gets the product on its next Link or sync, with no second
    edit. Keeping the two apart is what lets the default flip today while the
    Plaid account is still Assets-only.
    """
    allowed = set(available if available is not None else deployment_products())
    return PlaidProductPolicy(
        assets_enabled=bool(owner.plaid_assets_enabled) and "assets" in allowed,
        statements_enabled=bool(owner.plaid_statements_enabled) and "statements" in allowed,
    )


async def for_profile(
    db: AsyncSession, profile: ApplicationProfile
) -> tuple[PlaidProductPolicy, DealerBusiness | ApplicationProfile]:
    """Resolve the authoritative policy owner for a Funding profile."""
    if profile.dealer_id is not None:
        dealer = await db.get(DealerBusiness, profile.dealer_id)
        if dealer is None:
            raise InvalidPlaidPolicy("Linked Field Desk file no longer exists")
        return from_owner(dealer), dealer
    return from_owner(profile), profile


async def for_item(
    db: AsyncSession, item: PlaidItem
) -> tuple[PlaidProductPolicy, DealerBusiness | ApplicationProfile | None]:
    if isinstance(item, DealerPlaidItem):
        owner = await db.get(DealerBusiness, item.dealer_id)
        return (from_owner(owner), owner) if owner else (PlaidProductPolicy(True, False), None)
    owner = await db.get(ApplicationProfile, item.profile_id)
    if owner is None:
        return PlaidProductPolicy(True, False), None
    return await for_profile(db, owner)


async def application_consent(db: AsyncSession, profile_id) -> ApplicationBankConsent | None:
    """A newer refusal or revocation takes priority over every earlier grant."""
    row = (
        await db.execute(
            select(ApplicationBankConsent)
            .where(ApplicationBankConsent.profile_id == profile_id)
            .order_by(ApplicationBankConsent.created_at.desc(), ApplicationBankConsent.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return row if row and row.granted and row.revoked_at is None else None


async def consented_products(db: AsyncSession, item: PlaidItem) -> list[str]:
    """Read the owner's active consent independently of the file's preferences."""
    from app.dealer_os.services import bank_consent

    if isinstance(item, DealerPlaidItem):
        consent = await bank_consent.state(db, item.dealer_id)
        if not consent.granted:
            return []
        version, scope = consent.version, consent.product_scope
    else:
        row = await application_consent(db, item.profile_id)
        if row is None:
            return []
        version, scope = row.disclosure_version, row.product_scope

    return products_for_consent(version, scope)


def products_for_consent(version: str | None, scope: Iterable[object] | None) -> list[str]:
    from app.dealer_os.services import bank_consent

    products = _clean_products(scope)
    if version in {bank_consent.BANK_DISCLOSURE_VERSION, bank_consent.MONITORING_VERSION}:
        return products
    if version == "2026-08-24-assets-v1":
        return [product for product in products if product == "assets"]
    return []


def item_products(item: PlaidItem) -> list[str]:
    return _clean_products(getattr(item, "plaid_products", None))


def record_statement_listing(item: PlaidItem) -> None:
    # New Links have no refresh webhook yet. Anchor the first scheduled
    # request to the connection date, even if the listing was delayed.
    if not item.statements_through and not item.statements_refresh_requested_at and item.created_at:
        linked = item.created_at.date()
        today = datetime.now(UTC).date()
        if today - timedelta(days=plaid_client.REFRESH_EVERY_DAYS) <= linked <= today:
            item.statements_through = linked
    item.statements_refresh_state = None
    item.statements_refresh_requested_at = None


def unavailable_products(item: PlaidItem) -> list[str]:
    return _clean_products(getattr(item, "plaid_unavailable_products", None))


def pending_products(item: PlaidItem, policy: PlaidProductPolicy) -> list[str]:
    initialized = set(item_products(item))
    unavailable = set(unavailable_products(item))
    return [
        value
        for value in policy.selected_products
        if value not in initialized and value not in unavailable
    ]


def refresh_policy(
    item: PlaidItem, policy: PlaidProductPolicy, granted: Iterable[str]
) -> PlaidProductPolicy:
    """Keep already authorized products refreshable when another is requested."""
    selected = set(policy.selected_products) - set(unavailable_products(item))
    permitted = set(granted) & set(item_products(item))
    missing = selected - permitted
    if item.update_mode_reason is None or item.update_mode_reason in PRODUCT_UPDATE_REASONS:
        item.update_mode_reason = update_reason(missing)
        if missing and item.status == "error":
            # A transient refresh failure does not retire an otherwise healthy
            # product while the owner considers an added permission.
            item.status = "active"
            item.error = None
    allowed = selected & permitted
    if item.update_mode_reason == NO_BANK_ACCOUNTS:
        allowed.discard("assets")
    return PlaidProductPolicy("assets" in allowed, "statements" in allowed)


def mark_optional_statements_unavailable(
    item: PlaidItem, policy: PlaidProductPolicy
) -> None:
    """Record the PDF-upload fallback when this institution omits Statements.

    Combined Link treats Statements as required-if-supported, while a
    Statements-only Link requests it directly. In either flow, a completed
    Link session that still omits Statements means retrying update mode would
    loop the client through an authorization the institution cannot provide.
    """
    if not policy.statements_enabled:
        return
    unavailable = set(unavailable_products(item))
    if "statements" not in item_products(item):
        unavailable.add("statements")
        item.update_mode_reason = "statements_unavailable"
    else:
        unavailable.discard("statements")
    item.plaid_unavailable_products = _clean_products(unavailable)


def authorization_state(item: PlaidItem, policy: PlaidProductPolicy) -> str:
    if item.status == "removed":
        return "removed"
    if item.status == "revoked":
        return "attention_required"
    if item.plaid_products_checked_at is None:
        return "checking"
    selected = set(policy.selected_products)
    reason = getattr(item, "update_mode_reason", None)
    if reason == NO_BANK_ACCOUNTS and policy.assets_enabled:
        return "attention_required"
    if pending_products(item, policy) or (
        (reason == "add_assets" and "assets" in selected)
        or (reason == "add_statements" and "statements" in selected)
        or (reason == "add_products" and bool(selected))
    ):
        return "client_authorization_required"
    if set(unavailable_products(item)) & set(policy.selected_products):
        return "fallback_required"
    if item.status == "error":
        return "attention_required"
    return "authorized"


def update_reason(missing: Iterable[str]) -> str | None:
    values = _clean_products(missing)
    if values == ["assets"]:
        return "add_assets"
    if values == ["statements"]:
        return "add_statements"
    if values:
        return "add_products"
    return None


async def reconcile_item(db: AsyncSession, item: PlaidItem) -> dict:
    """Persist /item/get's authoritative product and error state."""
    if item.status in {"removed", "revoked"} or item.environment != plaid_client.environment():
        raise plaid_client.PlaidUnavailable("Reconnect this bank to authorize access")
    token = plaid_client.decrypt_token(item.encrypted_access_token)
    if not token:
        item.status = "error"
        item.error = "Stored bank credentials are unavailable; reconnect this bank"
        item.update_mode_reason = "item_login_required"
        await db.flush()
        return {}
    response = await plaid_client.item_get(token)
    state = response.get("item") or {}
    item.plaid_products = _clean_products(state.get("products"))
    item.plaid_consented_products = _clean_products(state.get("consented_products"))
    item.plaid_billed_products = _clean_products(state.get("billed_products"))
    item.plaid_unavailable_products = [
        product
        for product in unavailable_products(item)
        if product not in item.plaid_products
    ]
    item.plaid_products_checked_at = datetime.now(UTC)

    error = state.get("error") or response.get("error")
    if error:
        item.status = "error"
        item.error = str(
            error.get("display_message")
            or error.get("error_message")
            or "Bank connection needs attention"
        )[:500]
        item.update_mode_reason = str(error.get("error_code") or "item_error").lower()[:32]
    elif item.update_mode_reason != NO_BANK_ACCOUNTS:
        policy, _owner = await for_item(db, item)
        missing = pending_products(item, policy)
        item.status = "active"
        item.error = None
        item.update_mode_reason = update_reason(missing)
        item.update_mode_account_selection = False
    await db.flush()
    return response


async def copy_latest_policy_on_handoff(
    dealer: DealerBusiness, profile: ApplicationProfile
) -> None:
    """Preserve the newest explicit policy when linking the two file models.

    Dealer becomes authoritative after handoff. A standalone Funding policy is
    copied only when it was explicitly changed more recently than the dealer's.
    """
    profile_time = profile.plaid_policy_updated_at
    dealer_time = dealer.plaid_policy_updated_at
    if profile_time is not None and (dealer_time is None or profile_time > dealer_time):
        dealer.plaid_assets_enabled = profile.plaid_assets_enabled
        dealer.plaid_statements_enabled = profile.plaid_statements_enabled
        dealer.plaid_policy_updated_at = profile_time
        dealer.plaid_policy_updated_by_user_id = profile.plaid_policy_updated_by_user_id
    else:
        profile.plaid_assets_enabled = dealer.plaid_assets_enabled
        profile.plaid_statements_enabled = dealer.plaid_statements_enabled
        profile.plaid_policy_updated_at = dealer_time
        profile.plaid_policy_updated_by_user_id = dealer.plaid_policy_updated_by_user_id
