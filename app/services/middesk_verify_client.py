"""Fixed-host transport for the narrowly scoped production Verify pilot."""

import asyncio
import json
import re
from uuid import UUID

import httpx

from app.config import Settings, get_settings
from app.schemas.middesk_verify import VerifyBusiness
from app.services.middesk_verify_evidence import UCC_PRODUCT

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

    async def request_ucc(self, business_id: UUID) -> dict:
        return await self._json_object(
            "POST", f"/businesses/{business_id}/orders", "order", payload={"product": UCC_PRODUCT},
        )

    async def retrieve_pdf(self, business_id: UUID) -> bytes:
        data = await self._fetch("GET", f"/businesses/{business_id}/pdf", pdf=True)
        if not data.startswith(b"%PDF-"):
            raise VerifyProviderError()
        return data