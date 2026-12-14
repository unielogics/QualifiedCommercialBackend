"""Fixed-host transport for the narrowly scoped production Verify pilot."""

import asyncio
import json
import re
from uuid import UUID

import httpx

from app.config import Settings, get_settings
from app.schemas.middesk_verify import VerifyBusiness
from app.schemas.middesk_verify_research import PRODUCTS
from app.services.middesk_verify_evidence import provider_order_id

BASE_URL = "https://api.middesk.com/v1"
PRODUCT = "business_verification_verify"
MAX_JSON = 2_000_000
MAX_PDF = 16 * 1024 * 1024


class VerifyProviderError(Exception):
    def __init__(self, *, rejected: bool = False):
        super().__init__("Middesk Verify could not confirm the request.")
        self.rejected = rejected


class VerifyPdfPending(VerifyProviderError):
    pass


def production_key(settings: Settings) -> str | None:
    key = settings.middesk_verify_api_key
    if key is None:
        key = settings.middesk_production_key
    value = key.get_secret_value().strip() if key is not None else ""
    return value if re.fullmatch(r"mk_live_[A-Za-z0-9_-]{8,}", value) else None


class MiddeskVerifyClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        self.key = production_key(get_settings())
        if self.key is None:
            raise VerifyProviderError(rejected=True)
        self.transport = transport

    async def _fetch(
        self,
        method: str,
        path: str,
        *,
        payload: dict | None = None,
        pdf: bool = False,
    ) -> bytes:
        expected = "application/pdf" if pdf else "application/json"
        limit = MAX_PDF if pdf else MAX_JSON
        data = bytearray()
        try:
            async with asyncio.timeout(20), httpx.AsyncClient(
                timeout=15, follow_redirects=False, trust_env=False, transport=self.transport,
            ) as client, client.stream(
                method,
                BASE_URL + path,
                headers={"Authorization": f"Bearer {self.key}", "Accept": expected},
                json=payload,
            ) as response:
                status = response.status_code
                if pdf and status in {204, 404}:
                    raise VerifyPdfPending()
                if status not in ({200, 201} if method == "POST" else {200}):
                    raise VerifyProviderError(rejected=status in {400, 401, 403, 404, 422})
                media_type = response.headers.get("content-type", "").split(";", 1)[0]
                if media_type.strip().lower() != expected:
                    raise VerifyProviderError()
                length = response.headers.get("content-length", "")
                if length.isascii() and length.isdecimal() and (len(length) > 8 or int(length) > limit):
                    raise VerifyProviderError()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > limit:
                        raise VerifyProviderError()
                    data.extend(chunk)
        except (TimeoutError, httpx.HTTPError):
            raise VerifyProviderError() from None
        return bytes(data)

    async def _json_object(self, method: str, path: str, kind: str, *, payload: dict | None = None) -> dict:
        data = await self._fetch(method, path, payload=payload)
        try:
            result = json.loads(data)
        except (ValueError, RecursionError):
            raise VerifyProviderError() from None
        if not isinstance(result, dict) or result.get("object") != kind:
            raise VerifyProviderError()
        return result

    async def create(self, business: VerifyBusiness, external_id: str) -> dict:
        return await self._json_object(
            "POST",
            "/businesses",
            "business",
            payload={
                "name": business.legal_name,
                "addresses": [business.address.model_dump()],
                "external_id": external_id,
                "unique_external_id": external_id,
                "orders": [{"product": PRODUCT}],
            },
        )

    async def retrieve(self, business_id: UUID) -> dict:
        return await self._json_object("GET", f"/businesses/{business_id}", "business")

    async def connections(self, business_id: UUID) -> dict:
        response = await self._json_object("GET", f"/businesses/{business_id}/connections?per_page=50", "list")
        if not isinstance(response.get("data"), list):
            raise VerifyProviderError()
        return response

    async def add_website(self, business_id: UUID, website: str) -> dict:
        return await self._json_object(
            "PATCH", f"/businesses/{business_id}", "business", payload={"website": {"url": website}},
        )

    async def website(self, business_id: UUID) -> dict:
        result = await self._json_object("GET", f"/businesses/{business_id}/website", "website")
        if result.get("business_id") != str(business_id):
            raise VerifyProviderError()
        return result

    async def order_history(self, business_id: UUID) -> list[dict]:
        # The Business only embeds the latest order per product. Two website
        # orders may cover different subproducts. Never guess on a partial list.
        history = []
        seen = set()
        for page in range(1, 4):
            result = await self._json_object(
                "GET", f"/businesses/{business_id}/orders?per_page=50&page={page}", "list",
            )
            rows = result.get("data")
            if not isinstance(rows, list) or len(rows) > 50 or any(
                not isinstance(row, dict) or row.get("business_id") != str(business_id) for row in rows
            ):
                raise VerifyProviderError()
            for row in rows:
                identity = provider_order_id(row)
                product = row.get("product", row.get("package"))
                if not identity or identity in seen or not isinstance(product, str) or not product:
                    raise VerifyProviderError()
                seen.add(identity)
            history.extend(rows)
            if result.get("has_more") is False:
                if result.get("total_count", len(history)) != len(history):
                    raise VerifyProviderError()
                return history
            if result.get("has_more") is not True or not rows:
                raise VerifyProviderError()
        raise VerifyProviderError()

    async def request_order(self, business_id: UUID, searches: tuple[str, ...]) -> dict:
        if not searches or not set(searches).issubset(PRODUCTS):
            raise VerifyProviderError(rejected=True)
        if set(searches).issubset({"web_analysis", "industry_classification"}):
            payload = {"product": "website", "subproducts": list(searches)}
        elif len(searches) == 1:
            payload = {"product": searches[0]}
        else:
            raise VerifyProviderError(rejected=True)
        return await self._json_object(
            "POST", f"/businesses/{business_id}/orders", "order", payload=payload,
        )

    async def retrieve_pdf(self, business_id: UUID) -> bytes:
        data = await self._fetch("GET", f"/businesses/{business_id}/pdf", pdf=True)
        if not data.startswith(b"%PDF-"):
            raise VerifyProviderError()
        return data