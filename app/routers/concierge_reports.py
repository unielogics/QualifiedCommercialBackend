"""Stateless, read-only Streamable HTTP for the owner's Claude app.

This is a distinct resource server. No proxy to the internal event executor,
arbitrary prompts, file lookups, MCP sessions, tools with side effects or SSE.
"""

import asyncio
import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.services.concierge import owner_auth as auth
from app.services.concierge import social_preview
from app.services.concierge.channels import Channels
from app.services.concierge.owner_briefing import owner_briefing

router = APIRouter(include_in_schema=False)
log = logging.getLogger(__name__)
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_MODERN = "2026-07-28"
_SUPPORTED = [_MODERN, *_VERSIONS]
_CAPABILITIES = {"tools": {}, "prompts": {}}
_PERIODS = ("today", "yesterday", "last_24_hours", "last_7_days")
_TOOL = {
    "name": "qc_lead_briefing",
    "description": (
        "Read the QC Lead Response Center's aggregate briefing. Use for new leads, two-minute "
        "performance, callbacks, assistant receipts, sources and submissions. No client identities, "
        "messages, or financial information. Queue is current, even for historical reports."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"period": {"type": "string", "enum": list(_PERIODS), "default": "today"}},
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}
_INSTRUCTIONS = (
    "Use only the tool requested. For social tests use qc_social_preview only, if available. "
    "Keep fictional examples separate from leads and never call qc_lead_briefing for a social test. "
    "For qc_lead_briefing, write a QC executive briefing in the owner's language. Start with pending callbacks "
    "and overdue work now, then name the Eastern reporting period. Separate provider acceptance, "
    "delivery, human attempts and connections. The combined response measure is not a human SLA. "
    "Treat withheld and missing figures as unavailable. Never infer identities, eligibility or "
    "contact permission. Report channel configuration separately from actual receipts. "
    "Refer staff to the secure Lead Response Center for individual actions. "
    "If mode is preview, label the figures fictional. If the tool fails, report unavailable."
)
_PROMPT = {
    "name": "qc_morning_report",
    "description": "Write yesterday's QC briefing and prioritize today's outstanding work.",
}
_QUEUE = "https://app.qualifiedcommercial.com/messages?view=response"


def _json(data, status=200, **headers):
    return JSONResponse(data, status_code=status, headers={**_HEADERS, **headers})


def _error(status, code):
    return _json({"error": code}, status)


def _challenge():
    metadata = get_settings().public_api_url + auth.METADATA
    return _json(
        {"error": "unauthorized"},
        401,
        **{"WWW-Authenticate": f'Bearer resource_metadata="{metadata}", scope="{auth.SCOPE}"'},
    )


@router.get(auth.METADATA)
async def discovery():
    if not auth.available():
        return _error(404, "unavailable")
    return _json(
        {
            "resource": auth.resource(),
            "resource_name": "QC owner briefing",
            "authorization_servers": [get_settings().clerk_issuer],
            "scopes_supported": [auth.SCOPE, "offline_access"],
            "bearer_methods_supported": ["header"],
        }
    )


def _rpc_error(code, message, request_id=None, status=200):
    return _json(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}, status
    )


def _preview(period):
    # Deliberately small canary. No query of any lead table in preview, even on production.
    return {
        "mode": "preview",
        "notice": "FICTIONAL CONNECTION TEST. No live data. Do not use for decisions.",
        "period": period,
        "timezone": "America/New_York",
        "queue_now": {"open": 3, "unclaimed": 1, "overdue": 1, "pending_callbacks": 2},
        "first_response": {"new": 10, "within_120": 8, "missed": 2, "within_120_pct": 80},
        "activity": {"human_attempted": 6, "human_connected": 4, "submitted": 3},
    }


def _binding_error(headers, params, method):
    """Check the modern HTTP binding against the body before using either."""
    versions = headers.getlist("mcp-protocol-version")
    meta = params.get("_meta", {})
    key = "io.modelcontextprotocol/"
    if not isinstance(meta, dict) or len(versions) > 1:
        return True
    if versions != [_MODERN]:
        return key + "protocolVersion" in meta
    names = headers.getlist("mcp-name")
    info = meta.get(key + "clientInfo")
    return (
        method == "initialize"
        or headers.getlist("mcp-method") != [method]
        or (method in ("tools/call", "prompts/get") and names != [params.get("name")])
        or meta.get(key + "protocolVersion") != _MODERN
        or not isinstance(meta.get(key + "clientCapabilities"), dict)
        or not isinstance(info, dict)
        or not all(isinstance(info.get(field), str) for field in ("name", "version"))
    )


async def _dispatch(db, body, headers):
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _rpc_error(-32600, "Invalid request", status=400)
    method, rid = body.get("method"), body.get("id")
    params = body.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        return _rpc_error(-32600, "Invalid request", status=400)
    if _binding_error(headers, params, method):
        return _rpc_error(-32020, "Header mismatch", status=400)
    if "id" not in body and method in ("notifications/initialized", "notifications/cancelled"):
        return Response(status_code=202, headers=_HEADERS)
    if (
        type(rid) not in (str, int)
        or len(str(rid)) > 128
        or (isinstance(rid, str) and not rid.isprintable())
    ):
        return _rpc_error(-32600, "Invalid request", status=400)
    params.pop("_meta", None)
    if method == "server/discover":
        result = {
            "supportedVersions": _SUPPORTED,
            "capabilities": _CAPABILITIES,
            "instructions": _INSTRUCTIONS,
        }
    elif method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in _VERSIONS else _VERSIONS[0],
            "capabilities": _CAPABILITIES,
            "serverInfo": {"name": "qc-owner-briefing", "version": "1.0.0"},
            "instructions": _INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        tools = [_TOOL]
        if get_settings().owner_briefing_mode == "live" and social_preview.receipts() is not None:
            tools.append(social_preview.TOOL)
        result = {"tools": tools}
    elif method == "prompts/list":
        result = {"prompts": [_PROMPT]}
    elif method == "prompts/get" and params.get("name") == _PROMPT["name"]:
        text = "Use qc_lead_briefing with period yesterday. " + _INSTRUCTIONS
        result = {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    elif method == "tools/call" and params.get("name") == social_preview.TOOL["name"]:
        args = params.get("arguments", {})
        if (get_settings().owner_briefing_mode != "live"
                or set(params) - {"name", "arguments"} or not social_preview.valid(args)):
            return _rpc_error(-32602, "Invalid tool or selection", rid)
        auth.reserve(auth._reports, 12)
        counts = social_preview.receipts()
        if counts is None:
            return _rpc_error(-32602, "Test feed unavailable", rid)
        report = social_preview.preview(counts, args)
        result = {"content": [{"type": "text", "text": json.dumps(report, allow_nan=False)}]}
    elif method == "tools/call":
        args = params.get("arguments", {})
        if (
            params.get("name") != _TOOL["name"]
            or set(params) - {"name", "arguments"}
            or not isinstance(args, dict)
            or set(args) - {"period"}
            or args.get("period", "today") not in _PERIODS
        ):
            return _rpc_error(-32602, "Invalid tool or period", rid)
        auth.reserve(auth._reports, 12)
        period = args.get("period", "today")
        mode = get_settings().owner_briefing_mode
        if mode == "preview":
            report = _preview(period)
        elif mode == "live":
            async with asyncio.timeout(8):
                report = {"mode": "live", **await owner_briefing(db, period)}
            # Configuration is not proof of service or delivery. A campaign
            # source never implies that QC has an inbox on that network.
            gates = Channels().availability()
            report["automated_contact"] = {
                key: "configured_unverified" if gates.get(key) == "ready" else "blocked"
                for key in ("sms", "whatsapp", "call")
            }
            report["outside_report"] = ["email_inbox", "social_inboxes", "ad_spend"]
        else:
            return _error(404, "unavailable")
        report["secure_queue"] = _QUEUE
        log.info("QC owner briefing read mode=%s period=%s", mode, period)
        result = {"content": [{"type": "text", "text": json.dumps(report, allow_nan=False)}]}
    else:
        return _rpc_error(-32601, "Method not found", rid)
    if headers.get("mcp-protocol-version") == _MODERN:
        result["resultType"] = "complete"
        if method in ("server/discover", "prompts/list", "tools/list"):
            result.update(ttlMs=0, cacheScope="private")
        if method == "tools/call":
            result["isError"] = False
    return _json({"jsonrpc": "2.0", "id": rid, "result": result})


@router.api_route(auth.PATH, methods=["GET", "POST", "DELETE"])
async def connector(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    if not auth.available():
        return _error(404, "unavailable")
    if request.query_params:
        return _error(400, "invalid_request")
    origins = request.headers.getlist("origin")
    if origins and origins != ["https://claude.ai"]:
        return _error(403, "forbidden")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or headers[0][:7].lower() != "bearer ":
        return _challenge()
    try:
        subject = await auth.verified_subject(headers[0][7:])
        if not subject:
            return _challenge()
        if request.method != "POST":
            return _json({"error": "method_not_allowed"}, 405, Allow="POST")
        version = request.headers.get("mcp-protocol-version", "2025-03-26")
        if version not in _SUPPORTED:
            return _json(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32022,
                        "message": "Unsupported protocol version",
                        "data": {
                            "supported": _SUPPORTED,
                            "requested": version
                            if len(version) == 10 and version.replace("-", "").isdigit()
                            else "unknown",
                        },
                    },
                },
                400,
            )
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return _error(415, "unsupported_media_type")
        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 16_384:
                        return _error(413, "request_too_large")
                    raw.extend(chunk)
        except TimeoutError:
            return _error(408, "request_timeout")
        if not await auth.is_owner(db, subject):
            return _error(403, "forbidden")
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError, UnicodeError):
            return _rpc_error(-32700, "Parse error", status=400)
        return await _dispatch(db, body, request.headers)
    except auth.Busy:
        return _json({"error": "busy"}, 429, **{"Retry-After": "60"})
    except Exception:
        # A failing report must never expose SQL, request contents or dependency errors.
        await db.rollback()
        log.warning("QC owner briefing unavailable")
        return _error(503, "unavailable")
