"""Single direct Claude ranking request. QC owns authorization, budget and wording."""

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import SecretStr

from app.services.ai import concierge_progress as program
from app.services.concierge import lead_guidance

MODEL = "claude-haiku-4-5-20251001"
_URL = "https://api.anthropic.com/v1/messages"
_MAX_TOKENS = 12
_DIALOGUE_TOKENS = 64
# Standard direct Haiku 4.5 pricing, in micro-USD per token (input 1, output 5).
# https://platform.claude.com/docs/en/about-claude/pricing
# Reserve one cent before dispatch. Even the entire ASCII wire payload is capped
# at 2 KiB, leaving ample headroom for message framing. No tools or prompt cache.
RESERVE_MICROS = 10_000
_SYSTEM = lead_guidance.INSTRUCTIONS
_INTENTS = ("next", "status", "resume", "welcome", "inactive", "missing")
_STATES = ("missing", "incomplete", "in_progress", "needs_attention", "found")
_ACTIONS = (
    "guide",
    "check",
    "resume",
    "upload",
    "verify",
    "confirm",
    "repair",
    "continue",
    "finish",
)
Status = Literal[
    "ok", "fallback", "unavailable", "exhausted", "invalid_auth", "limited", "uncertain"
]


@dataclass(frozen=True, slots=True)
class Decision:
    """Empty text means no draft. Keep the full reservation when usage is unknown."""

    text: str
    cost_micros: int | None
    status: Status


def _request(progress: program.Progress, locale: str, intent: str, *, social: bool = False):
    if type(social) is not bool:
        return None
    system = _SYSTEM
    if social:
        from app.services.concierge.social_guidance import INSTRUCTIONS

        if type(intent) is not str or intent not in ("status", "resume", "next"):
            return None
        system = INSTRUCTIONS
    if (
        type(progress) is not program.Progress
        or type(locale) is not str
        or locale not in ("en", "es")
        or type(intent) is not str
        or intent not in _INTENTS
    ):
        return None
    # Pydantic's frozen setting does not freeze the nested lists and dictionary.
    snapshot = program.Progress.model_validate(vars(progress))
    if snapshot.review or snapshot.submitted or snapshot.stage in ("review", "submitted"):
        return None
    if snapshot.next_step in ("review", "submitted"):
        return None
    actions = lead_guidance.options(snapshot, intent)
    if len(actions) != 2 or actions[0] not in _ACTIONS or actions[1] != "help":
        return None
    current = snapshot.status.get(snapshot.next_step)
    state = next((code for code in _STATES if code == current), "review_form")
    phase = (
        "paused"
        if snapshot.inactive
        else "waiting"
        if state == "in_progress"
        else "setup"
        if snapshot.stage in ("started", "verification", "pin")
        else "form"
    )
    # Never serialize a file, step names, messages, recipient, or links to Claude.
    codes = {
        "phase": phase,
        "state": state,
        "language": locale,
        "request": "status" if intent == "status" else "continue",
        "options": actions,
    }
    body = json.dumps(
        {
            "model": MODEL,
            "service_tier": "standard_only",
            "max_tokens": _MAX_TOKENS,
            "system": system,
            "messages": [{"role": "user", "content": json.dumps(codes)}],
        }
    ).encode("ascii")
    return (body, actions) if len(body) <= 1024 else None


def _cost(data: dict, *, max_tokens: int = _MAX_TOKENS) -> int | None:
    usage = data.get("usage")
    if data.get("model") != MODEL or not isinstance(usage, dict):
        return None
    inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
    if (
        type(inputs) is not int
        or inputs <= 0
        or type(outputs) is not int
        or not 1 <= outputs <= max_tokens
        or usage.get("service_tier", "standard") != "standard"
        or usage.get("speed", "standard") != "standard"
        or usage.get("cache_creation_input_tokens")
        or usage.get("cache_read_input_tokens")
        or any((usage.get("server_tool_use") or {}).values())
    ):
        return None
    total = inputs + 5 * outputs
    return total if total <= RESERVE_MICROS else None


def _decision(data: dict, locale: str, actions: tuple[str, ...]) -> Decision:
    cost = _cost(data)
    if cost is None:
        return Decision("", None, "uncertain")
    blocks = data.get("content")
    if (
        data.get("type") == "message"
        and data.get("role") == "assistant"
        and data.get("stop_reason") == "end_turn"
        and isinstance(blocks, list)
        and len(blocks) == 1
        and isinstance(blocks[0], dict)
        and blocks[0].get("type") == "text"
        and blocks[0].get("text") in actions
    ):
        return Decision(lead_guidance.render(locale, blocks[0]["text"]), cost, "ok")
    return Decision("", cost, "fallback")


def _rejected(code: int, body: bytes) -> Decision:
    if code in (401, 403):
        return Decision("", 0, "invalid_auth")
    if code == 402 or (
        code in (400, 429)
        and any(
            marker in body.lower()
            for marker in (
                b"billing_error",
                b"credit balance",
                b"spend limit",
                b"spend_limit",
            )
        )
    ):
        return Decision("", 0, "exhausted")
    if code == 429:
        return Decision("", 0, "limited")
    if code in (400, 404, 413, 422):
        return Decision("", 0, "unavailable")
    return Decision("", None, "uncertain")


async def choose(
    progress: program.Progress,
    locale: str,
    intent: str,
    *,
    api_key: str = "",
    bearer: SecretStr | None = None,
    social: bool = False,
) -> Decision:
    """Rank approved local actions once. No environment credentials, redirects or retries."""
    if bearer is not None:
        if api_key != "" or not isinstance(bearer, SecretStr):
            return Decision("", 0, "invalid_auth")
        token = bearer.get_secret_value()
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}", token):
            return Decision("", 0, "invalid_auth")
        auth = {"authorization": "Bearer " + token}
    else:
        if type(api_key) is not str or not api_key:
            return Decision("", 0, "unavailable")
        if len(api_key) > 512 or not all("!" <= c <= "~" for c in api_key):
            return Decision("", 0, "invalid_auth")
        auth = {"x-api-key": api_key}
    try:
        request = _request(progress, locale, intent, social=social)
    except (TypeError, ValueError, AttributeError):
        request = None
    if request is None:
        return Decision("", 0, "fallback")
    body, actions = request
    return await _exchange(body, auth, lambda data: _decision(data, locale, actions))


async def public_reply(locale: str, intent: str, previous: str, *, bearer: SecretStr) -> Decision:
    """One bounded line of dialogue. No message, identifier, file, tool or URL in input."""
    from app.services.concierge import social_dialogue, social_guidance

    if not isinstance(bearer, SecretStr) or not re.fullmatch(
        r"[A-Za-z0-9._~+/-]{1,8192}={0,2}", bearer.get_secret_value()
    ):
        return Decision("", 0, "invalid_auth")
    if (
        any(type(v) is not str for v in (intent, locale, previous))
        or locale not in ("en", "es")
        or intent not in social_guidance.conversation_topics()
        or previous not in ("", *social_guidance.conversation_topics())
    ):
        return Decision("", 0, "fallback")
    system = social_dialogue.instruction(intent, locale)
    if not system:
        return Decision("", 0, "fallback")
    codes = {"language": locale, "topic": intent, "previous_topic": previous}
    body = json.dumps(
        {
            "model": MODEL,
            "service_tier": "standard_only",
            "max_tokens": _DIALOGUE_TOKENS,
            "system": system,
            "messages": [{"role": "user", "content": json.dumps(codes)}],
        }
    ).encode("ascii")
    if len(body) > 2048:
        return Decision("", 0, "fallback")

    def review(data):
        cost = _cost(data, max_tokens=_DIALOGUE_TOKENS)
        if cost is None:
            return Decision("", None, "uncertain")
        blocks = data.get("content")
        if (
            data.get("type") == "message"
            and data.get("role") == "assistant"
            and data.get("stop_reason") == "end_turn"
            and type(blocks) is list
            and len(blocks) == 1
            and type(blocks[0]) is dict
            and blocks[0].get("type") == "text"
            and type(blocks[0].get("text")) is str
        ):
            line = blocks[0]["text"]
            if social_dialogue.render(intent, locale, line, returning=bool(previous)):
                return Decision(line, cost, "ok")
        return Decision("", cost, "fallback")

    return await _exchange(body, {"authorization": "Bearer " + bearer.get_secret_value()}, review)


async def _exchange(body, auth, review) -> Decision:
    headers = {
        **auth,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        "accept-encoding": "identity",
    }
    try:
        async with (
            asyncio.timeout(6),
            httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client,
            client.stream("POST", _URL, content=body, headers=headers) as response,
        ):
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                return Decision("", None, "uncertain")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 16_384:
                    return Decision("", None, "uncertain")
                raw.extend(chunk)
            if response.status_code != 200:
                return _rejected(response.status_code, bytes(raw))
            return review(json.loads(raw))
    except Exception:
        # A timeout can follow a billable request. Provider errors may echo credentials.
        return Decision("", None, "uncertain")
