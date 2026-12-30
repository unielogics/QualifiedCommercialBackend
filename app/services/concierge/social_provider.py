"""Single-attempt replies to an inbound request already reserved by QC.

The caller binds a verified PSID/IGSID to its own Page, checks consent and
ownership, and supplies approved text. The reference stays in QC. The Graph
Send API does not provide a retry guarantee for that reference.

YCloud is deliberately absent from the send allowlist. Even for BUSINESS_LINE
ending 1951, a service window and a local free-quota estimate cannot prevent
a charge at acceptance. Never fall back to a template or another transport.
"""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx

from app.services.concierge import social_dialogue, social_guidance

_GRAPH = "https://graph.facebook.com/v27.0"
_ID = re.compile(r"[1-9][0-9]{0,19}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}")
_MAX_BYTES = 16_384
_DEADLINE = 6
_NATIVE_WINDOW = timedelta(hours=24)
_REPLY_TARGET = timedelta(seconds=120)
# Graph returns permission and throttle errors in the envelope as well as
# through HTTP status codes. Do not interpret error messages or retry hints.
_RATE_ERRORS = frozenset({4, 17, 32, 341, 613, 80001, 80002, 80006})
_ACCESS_ERRORS = frozenset({3, 10, 102, 190, 368})


@dataclass(frozen=True, slots=True)
class Permit:
    """Evidence supplied by the authenticated inbound worker, never by a sender."""

    channel: str
    received_at: datetime
    origin: Literal["inbound_message"]
    native_approved: bool
    restricted: bool
    staff_owned: bool


def _now() -> datetime:
    return datetime.now(UTC)


def _authorized(channel: str, permit: Permit | None) -> bool:
    if (
        type(permit) is not Permit
        or type(permit.channel) is not str
        or permit.channel != channel
        or type(permit.origin) is not str
        or permit.origin != "inbound_message"
        or permit.native_approved is not True
        or permit.restricted is not False
        or permit.staff_owned is not False
        or type(permit.received_at) is not datetime
    ):
        return False
    try:
        if permit.received_at.utcoffset() is None:
            return False
        age = _now() - permit.received_at.astimezone(UTC)
        return timedelta(0) <= age < _NATIVE_WINDOW and age < _REPLY_TARGET
    except (OverflowError, TypeError, ValueError):
        return False


def _approved(text: str) -> bool:
    # Compare the complete wire text. No interpolation, URL rewriting, ad
    # parameters or extra model/recipient content after local rendering.
    for locale in ("en", "es"):
        if any(
            text == social_guidance.render_public(intent, locale)
            for intent in social_guidance.PUBLIC_INTENTS
        ) or any(
            text == social_guidance.render_step(locale, action)
            for action in social_guidance.STEP_ACTIONS
        ):
            return True
    return social_dialogue.approved(text)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("ambiguous response")
    return data


async def _receipt(response: httpx.Response, actor: str) -> str:
    status = response.status_code
    # A hold applies even when a provider or edge returns an empty/non-JSON body.
    if status in (401, 403):
        return "restricted"
    if status == 429:
        return "limited"
    if (
        status not in (200, 400, 404)
        or "content-range" in response.headers
        or response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return "unknown"
    length = response.headers.get("content-length")
    if length is not None and (not re.fullmatch(r"[0-9]{1,5}", length) or int(length) > _MAX_BYTES):
        return "unknown"
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > _MAX_BYTES:
            return "unknown"
        raw.extend(chunk)
    if length is not None and len(raw) != int(length):
        return "unknown"
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if type(data) is not dict:
        return "unknown"
    error = data.get("error")
    if type(error) is dict:
        code = error.get("code")
        if type(code) is int:
            if code in _RATE_ERRORS:
                return "limited"
            if code in _ACCESS_ERRORS or 200 <= code <= 299:
                return "restricted"
            if (
                status != 200
                and set(data) == {"error"}
                and code > 0
                and error.get("is_transient", False) is False
            ):
                return "failed"
        return "unknown"
    if status == 200:
        mid = data.get("message_id")
        if (
            set(data) == {"recipient_id", "message_id"}
            and data["recipient_id"] == actor
            and type(mid) is str
            and re.fullmatch(r"[!-~]{1,2048}", mid)
        ):
            return "accepted"
    return "unknown"


async def _send(client, request: httpx.Request, actor: str, channel: str, permit: Permit) -> str:
    # Setup may consume the rest of the window. Check at the network boundary.
    if not _authorized(channel, permit):
        return "blocked"
    if isinstance(client, httpx.AsyncBaseTransport):
        response = await client.handle_async_request(request)
    else:
        response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    try:
        return await _receipt(response, actor)
    finally:
        await response.aclose()


async def reply(
    *,
    channel: str,
    actor: str,
    asset: str,
    credential: str,
    text: str,
    reference: str,
    window_open: bool,
    free: bool,
    permit: Permit | None = None,
    client: httpx.AsyncClient | httpx.AsyncBaseTransport | None = None,
) -> str:
    """Return provider acceptance only. Never retry an uncertain outcome."""
    if (
        window_open is not True
        or free is not True
        or not all(type(v) is str for v in (channel, actor, asset, credential, text, reference))
        or channel not in ("messenger", "instagram")
        or not _authorized(channel, permit)
        or not _ID.fullmatch(asset)
        or not _ID.fullmatch(actor)
        or actor == asset
        or not _TOKEN.fullmatch(credential)
        or not re.fullmatch(r"[!-~]{1,512}", reference)
        or not 0 < len(text) < 1000
        or not text.strip()
        or "\x00" in text
    ):
        return "blocked"
    try:
        if len(text.encode("utf-8")) > 1000 or not _approved(text):
            return "blocked"
    except (KeyError, TypeError, ValueError):
        return "blocked"

    # Facebook Login uses the linked Facebook Page ID for *both* channels.
    # Only the scoped recipient differs. Never substitute the IG account ID.
    payload = {"recipient": {"id": actor}, "message": {"text": text}}
    if channel == "messenger":
        payload["messaging_type"] = "RESPONSE"
    try:
        request = httpx.Request(
            "POST",
            f"{_GRAPH}/{asset}/messages",
            headers={"Authorization": f"Bearer {credential}", "Accept-Encoding": "identity"},
            json=payload,
            extensions={"timeout": httpx.Timeout(5).as_dict()},
        )
        async with asyncio.timeout(_DEADLINE):
            if client is not None:
                return await _send(client, request, actor, channel, permit)
            # One direct transport call avoids URL logging, ambient proxies,
            # cookie storage, redirects and implicit client authentication.
            async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
                return await _send(transport, request, actor, channel, permit)
    except Exception:
        # Provider bodies and exceptions can contain message data and secrets.
        return "unknown"
