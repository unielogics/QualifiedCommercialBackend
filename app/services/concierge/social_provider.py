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

import httpx

_GRAPH = "https://graph.facebook.com/v27.0"
_ID = re.compile(r"[1-9][0-9]{0,19}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}")
_MAX_BYTES = 16_384
_DEADLINE = 6


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("ambiguous response")
    return data


async def _receipt(response: httpx.Response, actor: str) -> str:
    status = response.status_code
    if (
        status not in (200, 400, 401, 403, 404, 429)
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
    if status == 200:
        mid = data.get("message_id")
        if (
            set(data) == {"recipient_id", "message_id"}
            and data["recipient_id"] == actor
            and type(mid) is str
            and re.fullmatch(r"[!-~]{1,2048}", mid)
        ):
            return "accepted"
    elif set(data) == {"error"} and type(data["error"]) is dict:
        code = data["error"].get("code")
        if type(code) is int and code > 0 and data["error"].get("is_transient", False) is False:
            return "failed"
    return "unknown"


async def _send(client, request: httpx.Request, actor: str) -> str:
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
    client: httpx.AsyncClient | httpx.AsyncBaseTransport | None = None,
) -> str:
    """Return provider acceptance only. Never retry an uncertain outcome."""
    if (
        window_open is not True
        or free is not True
        or not all(type(v) is str for v in (channel, actor, asset, credential, text, reference))
        or channel not in ("messenger", "instagram")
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
        if len(text.encode("utf-8")) > 1000:
            return "blocked"
    except UnicodeError:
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
                return await _send(client, request, actor)
            # One direct transport call avoids URL logging, ambient proxies,
            # cookie storage, redirects and implicit client authentication.
            async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
                return await _send(transport, request, actor)
    except Exception:
        # Provider bodies and exceptions can contain message data and secrets.
        return "unknown"
