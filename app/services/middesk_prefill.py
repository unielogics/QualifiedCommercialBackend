"""Project Middesk Smart Populate into reviewable business fields only."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings
from app.schemas.quidity_submission import Address, EntityType

log = logging.getLogger(__name__)

URL = "https://api.middesk.com/v1/prefill/businesses"
MAX_RESPONSE_BYTES = 128 * 1024
ENTITY_TYPES: dict[str, EntityType] = {
    "llc": "llc",
    "corporation": "corporation",
    "partnership": "partnership",
    "sole_proprietorship": "sole_proprietorship",
}
ADDRESS_RANK = {
    "operating": 3,
    "physical": 3,
    "headquarters": 3,
    "office": 2,
    "business": 2,
    "primary": 1,
}
PRIVATE_ADDRESS_LABELS = {
    "agent", "registered_agent", "registered_office", "home", "personal", "person",
    "officer", "owner", "residence", "residential",
}


class PrefillAvailability(BaseModel):
    enabled: bool


class IndustrySuggestion(BaseModel):
    description: str
    naics: str | None = None


class BusinessSuggestions(BaseModel):
    legal_name: str
    dba_name: str | None = None
    entity_type: EntityType | None = None
    address: Address | None = None
    formation_date: date | None = None
    industry: IndustrySuggestion | None = None
    website: str | None = Field(default=None, exclude_if=lambda value: value is None)


class PrefillResult(BaseModel):
    status: Literal["matched", "no_match", "unavailable"]
    suggestions: BusinessSuggestions | None = None
    lookup_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    fetched_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)


@dataclass(frozen=True, slots=True)
class CapturedPrefill:
    result: PrefillResult
    raw_body: bytes | None = field(default=None, repr=False)


def configured_key(settings: Settings) -> str | None:
    if not (settings.middesk_prefill_enabled and (
        settings.ultraflex_staged_enabled or settings.quidity_public_enabled
    )):
        return None
    return _live_key(settings)


def partner_configured_key(settings: Settings) -> str | None:
    return _live_key(settings) if settings.middesk_partner_prefill_enabled else None


def _live_key(settings: Settings) -> str | None:
    credential = settings.middesk_production_key
    if credential is None:
        credential = settings.middesk_prefill_api_key
    key = credential.get_secret_value().strip()
    return key if re.fullmatch(r"mk_live_[A-Za-z0-9_-]{8,}", key) else None


# This bounded process-local budget mirrors the public integration's limits.
# Keep authenticated partner attempts separate from anonymous public traffic.
_partner_attempts: deque[tuple[float, UUID]] = deque()


def allow_partner_lookup(user_id: UUID, daily_limit: int) -> bool:
    stamp = monotonic()
    while _partner_attempts and stamp - _partner_attempts[0][0] >= 86_400:
        _partner_attempts.popleft()
    if len(_partner_attempts) >= daily_limit:
        return False
    recent = [actor for started, actor in _partner_attempts if stamp - started < 60]
    if len(recent) >= 30 or recent.count(user_id) >= 6:
        return False
    _partner_attempts.append((stamp, user_id))
    return True


def _token(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_") if isinstance(value, str) else ""


def _text(value: object, max_length: int, min_length: int = 1, *, exact: bool = False) -> str | None:
    # Omit an incompatible suggestion instead of silently truncating a legal or address field.
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
        return None
    stripped = value.strip()
    candidate = value if exact else stripped
    return candidate if len(stripped) >= min_length and len(candidate) <= max_length else None


def _name(names: list, label: str, *, exact: bool = False) -> str | None:
    values = {}
    for item in names:
        if isinstance(item, dict) and _token(item.get("type")) == label:
            value = _text(item.get("name"), 240 if exact else 50, min_length=2 if label == "legal" else 1, exact=exact)
            if value is None:
                return None
            values.setdefault(value.casefold(), value)
    return next(iter(values.values())) if len(values) == 1 else None


def _business_address(addresses: object) -> Address | None:
    if not isinstance(addresses, list):
        return None

    candidates: dict[str, tuple[int, Address]] = {}
    for item in addresses:
        if not isinstance(item, dict) or not isinstance(item.get("labels"), list):
            continue
        labels = {_token(label) for label in item["labels"]}
        if (
            labels & PRIVATE_ADDRESS_LABELS
            or item.get("is_registered_agent") is True
            or item.get("cmra") is True
            or _token(item.get("property_type")) in PRIVATE_ADDRESS_LABELS
        ):
            continue
        rank = max((ADDRESS_RANK.get(label, 0) for label in labels), default=0)
        if rank == 0:
            continue
        raw_line2 = item.get("address_line2")
        line2 = _text(raw_line2, 100)
        if raw_line2 and line2 is None:
            continue
        try:
            address = Address(
                line1=_text(item.get("address_line1"), 100),
                line2=line2,
                city=_text(item.get("city"), 60),
                state=_text(item.get("state"), 2),
                zip=_text(item.get("postal_code"), 10),
            )
        except ValidationError:
            continue
        key = address.model_dump_json().casefold()
        if key not in candidates or rank > candidates[key][0]:
            candidates[key] = (rank, address)
    best = max((rank for rank, _ in candidates.values()), default=0)
    strongest = [address for rank, address in candidates.values() if rank == best]
    return strongest[0] if len(strongest) == 1 else None


def _formation_date(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        formed = date.fromisoformat(value)
    except ValueError:
        return None
    return formed if 1800 <= formed.year and formed <= date.today() else None


def _industry(classifications: object, *, exact: bool = False) -> IndustrySuggestion | None:
    if not isinstance(classifications, list):
        return None

    descriptions: dict[str, str] = {}
    codes: set[str] = set()
    for item in classifications:
        if not isinstance(item, dict) or _token(item.get("classification_system")) != "naics":
            continue
        description = _text(item.get("name"), 180, min_length=2, exact=exact)
        if description is None:
            continue
        descriptions.setdefault(description.casefold(), description)
        raw_codes = item.get("naics_codes")
        if isinstance(raw_codes, list):
            codes.update(
                code for raw_code in raw_codes
                if (code := _text(raw_code, 6, min_length=2 if exact else 6, exact=exact)) is not None
                and re.fullmatch(r"[0-9]{2,6}" if exact else r"[0-9]{6}", code)
            )

    if len(descriptions) != 1:
        return None
    return IndustrySuggestion(
        description=next(iter(descriptions.values())),
        naics=next(iter(codes)) if len(codes) == 1 else None,
    )


def _conflicting_tin(payload: dict, ein: str) -> bool:
    tin = payload.get("tin")
    if not isinstance(tin, dict):
        return False
    kind = _token(tin.get("tin_type"))
    if kind and kind != "ein":
        return True
    raw = tin.get("tin")
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{9}|[0-9]{2}-[0-9]{7}", raw):
        if raw.replace("-", "") != ein:
            return True
    last_four = tin.get("last_four")
    return (
        isinstance(last_four, str)
        and bool(re.fullmatch(r"[0-9]{4}", last_four))
        and not ein.endswith(last_four)
    )


def _website(value: object) -> str | None:
    url = _text(value.get("url"), 255, exact=True) if isinstance(value, dict) else None
    if url is None or any(char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in {"https", "http"} and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return None


def _project(payload: dict, ein: str, *, exact: bool = False) -> BusinessSuggestions | None:
    if _conflicting_tin(payload, ein) or not isinstance(payload.get("names"), list):
        return None
    names = payload["names"]
    legal_name = _name(names, "legal", exact=exact)
    if legal_name is None:
        return None
    formation = payload.get("formation")
    formation = formation if isinstance(formation, dict) else {}
    return BusinessSuggestions(
        legal_name=legal_name,
        dba_name=_name(names, "dba", exact=exact),
        entity_type=ENTITY_TYPES.get(_token(formation.get("entity_type"))),
        address=_business_address(payload.get("addresses")),
        formation_date=_formation_date(formation.get("formation_date")),
        industry=_industry(payload.get("industry_classifications"), exact=exact),
        website=_website(payload.get("website")) if exact else None,
    )


def _reject_json_constant(_value: str) -> None:
    raise ValueError("Nonstandard JSON number")


async def _capture(
    ein: str, key: str, *, exact: bool, transport: httpx.AsyncBaseTransport | None,
) -> CapturedPrefill:
    """Make one bounded request and retain a usable source body only for the exact archive path."""
    try:
        async with asyncio.timeout(7):
            async with httpx.AsyncClient(
                timeout=5, trust_env=False, follow_redirects=False, transport=transport
            ) as client:
                async with client.stream(
                    "POST",
                    URL,
                    headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                    json={"tin": ein},
                ) as response:
                    if response.status_code != 200:
                        log.info("Middesk Smart Populate returned HTTP %s", response.status_code)
                        return CapturedPrefill(PrefillResult(status="unavailable"))
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                            return CapturedPrefill(PrefillResult(status="unavailable"))
                        raw.extend(chunk)
            payload = json.loads(raw, parse_constant=_reject_json_constant)
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        return CapturedPrefill(PrefillResult(status="unavailable"))

    if payload is None:
        return CapturedPrefill(PrefillResult(status="no_match"), bytes(raw) if exact else None)
    if not isinstance(payload, dict) or payload.get("object") == "error" or "error" in payload or "errors" in payload:
        return CapturedPrefill(PrefillResult(status="unavailable"))
    if _conflicting_tin(payload, ein):
        return CapturedPrefill(PrefillResult(status="no_match"))
    suggestions = _project(payload, ein, exact=exact)
    if suggestions is None:
        return CapturedPrefill(PrefillResult(status="no_match"), bytes(raw) if exact else None)
    return CapturedPrefill(
        PrefillResult(status="matched", suggestions=suggestions), bytes(raw) if exact else None,
    )


async def lookup(
    ein: str, key: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> PrefillResult:
    """Project a legacy lookup without forwarding or retaining the provider body."""
    return (await _capture(ein, key, exact=False, transport=transport)).result


async def capture_source(
    ein: str, key: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> CapturedPrefill:
    """Return one permissible source body for server-side encryption."""
    return await _capture(ein, key, exact=True, transport=transport)
