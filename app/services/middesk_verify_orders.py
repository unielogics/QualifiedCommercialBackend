"""Order reconciliation for one QC-linked business. Only explicit confirmation can spend."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.models.middesk_verify import MiddeskVerifyRun
from app.schemas.middesk_verify_research import PRODUCTS, SearchRead, VerifyUccRead
from app.services.middesk_verify_client import MiddeskVerifyClient, VerifyProviderError
from app.services.middesk_verify_evidence import (
    UCC_ORDER_STATUS,
    UCC_PRODUCT,
    provider_order_id,
    ucc_result,
)
from app.services.middesk_verify_products import product_results

WEB = ("web_analysis", "industry_classification")


def groups(products: list[str]) -> list[tuple[str, ...]]:
    web = tuple(item for item in WEB if item in products)
    return ([web] if web else []) + [(item,) for item in products if item not in WEB]


def _covered(order: dict) -> set[str] | None:
    """Unknown/ambiguous web scope must not silently authorize another charge."""
    product = order.get("product", order.get("package"))
    if product == "liens":
        return {"tax_liens", UCC_PRODUCT}
    if product == "website":
        items = order.get("subproducts")
        if not isinstance(items, list) or not items or not all(item in WEB for item in items):
            return None
        return set(items)
    return {product} if isinstance(product, str) else None


def _matching(data: dict, business_id: UUID, product: str) -> tuple[list[dict], bool]:
    orders = data.get("orders")
    if not isinstance(orders, list) or len(orders) > 100:
        return [], False
    certain = True
    if product in WEB:
        certain = not data.get("_history_incomplete")
        orders = orders + data.get("_web_history", [])
    matches = []
    for order in orders:
        if not isinstance(order, dict) or not isinstance(order.get("product", order.get("package")), str):
            certain = False
            continue
        coverage = _covered(order)
        if coverage is None:
            if product in WEB:
                certain = False
            continue
        if product not in coverage:
            continue
        # Business-scoped embedded orders can omit the redundant parent ID.
        if order.get("business_id", str(business_id)) != str(business_id) or not provider_order_id(order):
            certain = False
            continue
        matches.append(order)
    return matches, certain


async def enrich(client: MiddeskVerifyClient, business_id: UUID, data: dict, *, checking_web: bool = False) -> dict:
    """Supplement the latest embedded website order with prior subproducts."""
    rows = data.get("orders")
    if not isinstance(rows, list):
        return data
    if not checking_web and not any(
        isinstance(row, dict) and row.get("product", row.get("package")) == "website" for row in rows
    ):
        return data
    try:
        history = await client.order_history(business_id)
    except VerifyProviderError:
        history = []
        data = {**data, "_history_incomplete": True}
    web = [row for row in history if row.get("product", row.get("package")) == "website"]
    result = {**data, "_web_history": web}
    matches, _ = _matching(result, business_id, "web_analysis")
    if any(order.get("status") in ("completed", "approved") for order in matches):
        try:
            result["website"] = await client.website(business_id)
        except VerifyProviderError:
            pass  # The Business itself may still include a website summary.
    return result


def _status(order: dict) -> str:
    status = order.get("status")
    return UCC_ORDER_STATUS.get(status, "unavailable") if isinstance(status, str) else "unavailable"


def read_products(research: dict) -> list[SearchRead]:
    results = []
    for key, row in research.get("product_states", {}).items():
        item = SearchRead.model_validate(row)
        if item.status == "submitting":
            timestamp = research.get("order_claims", {}).get(key, {}).get("requested_at")
            if timestamp and datetime.fromisoformat(timestamp) < datetime.now(UTC) - timedelta(minutes=2):
                item.status = "submission_unconfirmed"
        results.append(item)
    return results


def claimed(run: MiddeskVerifyRun, product: str) -> bool:
    research = run.research or {}
    if product == UCC_PRODUCT and (run.ucc_requested_at or research.get("ucc_order_id")):
        return True
    return product in research.get("order_claims", {})


def observe(run: MiddeskVerifyRun, data: dict, business_id: UUID, *, ready: bool) -> dict:
    research = dict(run.research or {})
    claims = dict(research.get("order_claims", {}))
    states = dict(research.get("product_states", {}))
    for key in PRODUCTS:
        previous = states.get(key, {})
        claim = claims.get(key, {})
        bound = claim.get("order_id")
        if key == UCC_PRODUCT:
            if not claim and run.ucc_requested_at:
                stamp = run.ucc_requested_at
                stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
                claim = {"requested_at": stamp.isoformat(), "requested_by": str(run.ucc_requested_by_user_id)}
                claims[key] = claim
            bound = bound or research.get("ucc_order_id")
            previous = previous or research.get("ucc") or {}
        matches, certain = _matching(data, business_id, key)
        if bound:
            matches = [row for row in matches if provider_order_id(row) == bound]
        # The embedded latest order takes precedence over prior web orders.
        order = next(iter(matches), None)
        if order is None:
            if claimed(run, key):
                # A pending, timed out or externally observed order may be absent
                # from subsequent snapshots. Its claim must still block resubmission.
                if key not in states:
                    states[key] = SearchRead(product=key, status=previous.get("status", "submission_unconfirmed")).model_dump()
                continue
            state = "not_ordered" if certain else "unavailable"
            states[key] = SearchRead(product=key, status=state, can_request=ready and certain).model_dump()
            if key == UCC_PRODUCT:
                research["ucc"] = VerifyUccRead(status=state, can_request=ready and certain).model_dump()
            continue

        order_id = provider_order_id(order)
        claims[key] = {**claim, "order_id": order_id}
        status = _status(order)
        count, records = product_results(data, key) if status == "complete" else (None, [])
        if previous.get("status") == "complete" and (
            status not in ("complete", "failed") or (count is None and previous.get("count") is not None)
        ):
            continue
        states[key] = SearchRead(product=key, status=status, count=count, records=records).model_dump()
        if key == UCC_PRODUCT:
            research["ucc_order_id"] = order_id
            ucc = ucc_result(order, data)
            if status != "complete" or ucc["filing_count"] is not None or (research.get("ucc") or {}).get("filing_count") is None:
                research["ucc"] = ucc
    return {**research, "product_states": states, "order_claims": claims}


def reserve(run: MiddeskVerifyRun, products: list[str], user_id: UUID) -> None:
    """Called under the run row lock. Caller commits before any provider POST."""
    research = dict(run.research)
    claims = dict(research["order_claims"])
    states = dict(research["product_states"])
    now = datetime.now(UTC)
    for product in products:
        claims[product] = {"requested_at": now.isoformat(), "requested_by": str(user_id)}
        states[product] = SearchRead(product=product, status="submitting").model_dump()
        if product == UCC_PRODUCT:
            run.ucc_requested_at = now
            run.ucc_requested_by_user_id = user_id
            research["ucc"] = VerifyUccRead(status="submitting").model_dump()
    run.research = {**research, "order_claims": claims, "product_states": states, "suggested_products": []}


async def place(client: MiddeskVerifyClient, business_id: UUID, group: tuple[str, ...]) -> tuple[str | None, str]:
    try:
        order = await client.request_order(business_id, group)
        order_id = provider_order_id(order)
        if not order_id or order.get("business_id") != str(business_id) or _covered(order) != set(group):
            raise VerifyProviderError()
        return order_id, _status(order)
    except VerifyProviderError as error:
        return None, "failed" if error.rejected else "submission_unconfirmed"


def reconcile(run: MiddeskVerifyRun, receipts: dict[tuple[str, ...], tuple[str | None, str]]) -> None:
    research = dict(run.research)
    claims = dict(research["order_claims"])
    states = dict(research["product_states"])
    for group, (order_id, status) in receipts.items():
        # An immediate completion receipt has no evidence. Wait for the business GET.
        if status == "complete":
            status = "pending"
        for key in group:
            if claims[key].get("order_id"):
                continue  # A concurrent refresh already saw the order and its results.
            claims[key] = {**claims[key], "order_id": order_id}
            states[key] = SearchRead(product=key, status=status).model_dump()
            if key == UCC_PRODUCT:
                research.update(ucc_order_id=order_id, ucc=VerifyUccRead(status=status).model_dump())
    run.research = {**research, "order_claims": claims, "product_states": states}
