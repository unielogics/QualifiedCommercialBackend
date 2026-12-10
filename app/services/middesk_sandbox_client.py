"""Fixed-host, synthetic-input Middesk sandbox client. No production escape hatch."""

import re
from urllib.parse import quote
from uuid import UUID

import httpx

from app.config import get_settings
from app.schemas.middesk_sandbox import MiddeskBlockReason, MiddeskReviewedSearch

BASE_URL = "https://api-sandbox.middesk.com/v1"
MAX_RESPONSE = 2_000_000
MAX_PDF_BYTES = 16 * 1024 * 1024
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class MiddeskError(Exception):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


class MiddeskReportUnavailable(MiddeskError):
    """Middesk has yet to make the business PDF available."""


def business_path(business_id: str) -> str:
    if not ID_PATTERN.fullmatch(business_id):
        raise MiddeskError("Invalid Middesk sandbox business reference.")
    return "/businesses/" + quote(business_id, safe="")


def allowed_profile_ids() -> frozenset[UUID]:
    values = get_settings().middesk_sandbox_profile_ids
    try:
        return frozenset(UUID(value.strip()) for value in values.split(",") if value.strip())
    except ValueError:
        return frozenset()


def configuration_issue() -> tuple[MiddeskBlockReason, str] | None:
    settings = get_settings()
    if not settings.middesk_sandbox_enabled:
        return "sandbox_disabled", "Middesk sandbox is not enabled."
    if not allowed_profile_ids():
        return "pilot_file_required", "A synthetic Middesk sandbox file must be designated."
    key = settings.middesk_sandbox_api_key.get_secret_value()
    if not re.fullmatch(r"mk_test_[A-Za-z0-9_-]{8,}", key):
        return "test_key_required", "A Middesk test API key is required. Production keys are not accepted."
    if not settings.middesk_sandbox_webhook_secret.get_secret_value():
        return "webhook_signing_required", "The Middesk sandbox webhook signing secret is required."
    return None


def configuration_error() -> str | None:
    issue = configuration_issue()
    return issue[1] if issue else None


def fixture_payload(
    fixture: str, include_ein: bool, external_id: str, reviewed_search: MiddeskReviewedSearch
) -> dict:
    if fixture not in {"corporation", "ein_mismatch"} or not isinstance(include_ein, bool):
        raise ValueError("Unsupported sandbox fixture")
    if not re.fullmatch(r"qc-sandbox-[0-9a-f-]{36}", external_id):
        raise ValueError("Invalid sandbox correlation")
    search = MiddeskReviewedSearch.model_validate(reviewed_search)
    if include_ein != (search.ein is not None):
        raise ValueError("The reviewed EIN does not match the selected check.")
    # Only exact, reviewed catalogue values. Never read a client profile.
    payload = {
        "name": search.business_name,
        "addresses": [search.address.model_dump()],
        "external_id": external_id,
        "unique_external_id": external_id,
        "orders": [{"product": "business_verification_verify"}],
    }
    if include_ein:
        payload["tin"] = {"tin": search.ein}
    return payload


class MiddeskSandboxClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        reason = configuration_error()
        if reason:
            raise MiddeskError(reason)
        self.key = get_settings().middesk_sandbox_api_key.get_secret_value()
        self.transport = transport

    async def _request(self, method: str, path: str, *, payload: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(
                timeout=15, follow_redirects=False, trust_env=False, transport=self.transport
            ) as client:
                response = await client.request(
                    method,
                    BASE_URL + path,
                    headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"},
                    json=payload,
                )
        except (httpx.TimeoutException, httpx.TransportError):
            raise MiddeskError(
                "Middesk sandbox did not confirm the request. Refresh this run; do not submit it again.",
                uncertain=method == "POST",
            ) from None
        if response.status_code >= 500 or response.status_code in {408, 409, 429}:
            raise MiddeskError(
                "Middesk sandbox is temporarily unavailable. Refresh this run to reconcile its status.",
                uncertain=method == "POST",
            )
        if response.status_code not in {200, 201}:
            raise MiddeskError(
                "Middesk sandbox rejected the request. Check the sandbox account configuration."
            )
        if len(response.content) > MAX_RESPONSE:
            raise MiddeskError(
                "Middesk sandbox returned an oversized response.", uncertain=method == "POST"
            )
        try:
            data = response.json()
        except ValueError:
            raise MiddeskError(
                "Middesk sandbox returned an invalid response.", uncertain=method == "POST"
            ) from None
        if (
            not isinstance(data, dict)
            or data.get("object") != "business"
            or not isinstance(data.get("id"), str)
            or not ID_PATTERN.fullmatch(data["id"])
        ):
            raise MiddeskError(
                "Middesk sandbox returned an invalid business response.", uncertain=method == "POST"
            )
        return data

    async def create(
        self, fixture: str, include_ein: bool, external_id: str,
        reviewed_search: MiddeskReviewedSearch,
    ) -> dict:
        return await self._request(
            "POST", "/businesses",
            payload=fixture_payload(fixture, include_ein, external_id, reviewed_search),
        )

    async def retrieve(self, business_id: str) -> dict:
        return await self._request("GET", business_path(business_id))

    async def retrieve_pdf(self, business_id: str) -> bytes:
        url = BASE_URL + business_path(business_id) + "/pdf"
        pdf = bytearray()
        try:
            async with httpx.AsyncClient(
                timeout=20, follow_redirects=False, trust_env=False, transport=self.transport
            ) as client, client.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {self.key}", "Accept": "application/pdf"},
            ) as response:
                if response.status_code in {204, 404}:
                    raise MiddeskReportUnavailable("The Middesk PDF is not available yet.")
                if response.status_code != 200:
                    raise MiddeskError("Middesk could not provide the sandbox PDF.")
                media_type = response.headers.get("content-type", "").split(";", 1)[0]
                if media_type.strip().lower() != "application/pdf":
                    raise MiddeskError("Middesk returned an invalid PDF response.")
                length = response.headers.get("content-length", "")
                if length.isascii() and length.isdecimal():
                    if len(length) > 8 or int(length) > MAX_PDF_BYTES:
                        raise MiddeskError("The Middesk PDF exceeds the download size limit.")
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(pdf) + len(chunk) > MAX_PDF_BYTES:
                        raise MiddeskError("The Middesk PDF exceeds the download size limit.")
                    pdf.extend(chunk)
        except httpx.HTTPError:
            raise MiddeskError("Middesk could not provide the sandbox PDF.") from None
        if not pdf.startswith(b"%PDF-"):
            raise MiddeskError("Middesk returned an invalid PDF response.")
        return bytes(pdf)
