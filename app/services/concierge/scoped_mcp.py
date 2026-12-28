"""Private, in-process MCP tools. One authenticated event, one mutation, no network listener.

The QC host owns the session lifetime, locks, policy, destination and provider outcome.
The model, when separately enabled, only ranks allowlisted choices inside suggest().
"""

import json

from app.services.ai import concierge_progress as program

VERSION = "2025-06-18"
_DESCRIPTIONS = {
    "progress": "Read minimal step codes on the current verified application.",
    "resume": "Return the public re-verification route.",
    "send_step": "Attempt the current reserved, consented application instruction once.",
    "receive": "Record this authenticated inbound intent once.",
    "request_call": "Queue the customer's explicit callback request for staff.",
    "handoff": "Refer this request to staff without an automated reply.",
}


def resume_url(locale):
    return (
        "https://qualifiedcommercial.com"
        + ("/es" if locale == "es" else "")
        + "/ultraflex?resume=1#apply"
    )


class Session:
    """An intentionally small JSON-RPC profile of MCP over a private local transport."""

    def __init__(self, *, action, execute, progress=None, locale=None):
        if action not in {"send_step", "receive", "request_call", "handoff"}:
            raise ValueError("Unsupported action")
        self._execute = execute
        self._action = action
        self._reads = {}
        if action == "send_step":
            # Revalidate even frozen models because nested mappings can be mutated.
            snapshot = program.Progress.model_validate(progress.model_dump())
            if snapshot.review or snapshot.submitted:
                raise ValueError("Unavailable")
            self._reads = {
                "progress": {
                    "stage": snapshot.stage,
                    "step": snapshot.next_step,
                    "status": snapshot.status.get(snapshot.next_step),
                },
                "resume": {"url": resume_url(locale)},
            }
        self._phase = "new"
        self._ids = set()

    async def exchange(self, message):
        if not isinstance(message, dict):
            message = {}
        seq = message.get("id")
        result = {"jsonrpc": "2.0", "id": seq if type(seq) is int else None}

        def reject():
            return {**result, "error": {"code": -32602, "message": "Unavailable"}}

        if (
            message == {"jsonrpc": "2.0", "method": "notifications/initialized"}
            and self._phase == "init"
        ):
            self._phase = "ready"
            return None
        if (
            message.get("jsonrpc") != "2.0"
            or type(seq) is not int
            or seq in self._ids
            or len(self._ids) >= 8
            or set(message) - {"jsonrpc", "method", "params", "id"}
        ):
            return reject()
        self._ids.add(seq)
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(params, dict):
            return reject()
        if (
            method == "initialize"
            and self._phase == "new"
            and params.get("protocolVersion") == VERSION
        ):
            self._phase = "init"
            return {
                **result,
                "result": {
                    "protocolVersion": VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "qc-concierge", "version": "1.0"},
                },
            }
        if self._phase != "ready":
            return reject()
        if method == "tools/list" and not params:
            return {
                **result,
                "result": {
                    "tools": [
                        {
                            "name": key,
                            "description": _DESCRIPTIONS[key],
                            "inputSchema": {
                                "type": "object",
                                "properties": {},
                                "additionalProperties": False,
                            },
                        }
                        for key in (*self._reads, self._action)
                    ]
                },
            }
        if (
            method != "tools/call"
            or not isinstance(params.get("name"), str)
            or set(params) - {"name", "arguments"}
            or params.get("arguments", {}) != {}
        ):
            return reject()
        name = params["name"]
        if name in self._reads:
            data = self._reads[name]
        elif name == self._action:
            self._phase = "closed"  # Consume before awaiting I/O, including timeouts.
            await self._execute()
            # No provider references or customer data cross the tool boundary.
            data = {"processed": True}
        else:
            return reject()
        return {**result, "result": {"content": [{"type": "text", "text": json.dumps(data)}]}}


async def invoke(action, execute, *, progress=None, locale=None):
    session = Session(action=action, execute=execute, progress=progress, locale=locale)

    async def rpc(seq, method, params):
        response = await session.exchange(
            {"jsonrpc": "2.0", "id": seq, "method": method, "params": params}
        )
        if not response or "result" not in response:
            raise ValueError("Tool unavailable")
        return response["result"]

    await rpc(
        1,
        "initialize",
        {
            "protocolVersion": VERSION,
            "capabilities": {},
            "clientInfo": {"name": "qc-worker", "version": "1.0"},
        },
    )
    await session.exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools = await rpc(2, "tools/list", {})
    if not any(t["name"] == action for t in tools["tools"]):
        raise ValueError("Tool unavailable")
    await rpc(3, "tools/call", {"name": action, "arguments": {}})


async def incoming(intent, execute):
    # STOP is enforced by the authenticated ingress before creating a session.
    if intent == "stop":
        raise ValueError("Suppression requires the host")
    action = (
        "request_call"
        if intent == "callback"
        else "receive"
        if intent in ("status", "resume", "next")
        else "handoff"
    )
    await invoke(action, execute)
