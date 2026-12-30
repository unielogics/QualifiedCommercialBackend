"""Signed application support events. Provider verification challenges terminate
at the private edge so the API never needs a verification token in a URL.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Request, Response
from starlette.requests import ClientDisconnect

from app.db import SessionLocal
from app.services.concierge import social_inbound as service
from app.services.concierge import social_signatures

router = APIRouter(include_in_schema=False)
BASE = "/api/v1/concierge/social/events"


def _empty(code):
    return Response(status_code=code, headers={"Cache-Control": "private, no-store"})


@router.post(BASE + "/{channel}")
async def incoming(channel: str, request: Request, tasks: BackgroundTasks):
    now = datetime.now(UTC)
    route = service.route(channel)
    if route is None:
        return _empty(404)
    name = "ycloud-signature" if channel == "whatsapp" else "x-hub-signature-256"
    signatures = request.headers.getlist(name)
    if (
        request.url.query
        or request.headers.get("content-encoding")
        or len(signatures) != 1
        or len(request.headers.getlist("content-type")) != 1
        or request.headers["content-type"].split(";")[0].strip().lower() != "application/json"
    ):
        return _empty(403)
    try:
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > 65536:
                return _empty(413)
            raw.extend(part)
        signals = social_signatures.decode(
            channel=channel,
            raw=bytes(raw),
            signature=signatures[0],
            key=route.key,
            asset=route.asset,
            secret=route.secret,
            now=now,
            own_app=route.own_app,
            discovery=service.discovery_enabled(route),
        )
    except (ValueError, ClientDisconnect):
        return _empty(403)
    try:
        # Durable before acknowledgement. Commit STOP before any other event,
        # including another event in the same batch. Never retry a network send.
        for signal in sorted(signals, key=lambda s: s.intent not in ("stop", "takeover")):
            async with SessionLocal() as db:
                pending = await service.receive(db, route, signal, now)
                await db.commit()
            if pending:
                tasks.add_task(service.dispatch, signal)
    except Exception:
        # A webhook retry is safe even after a partially committed batch.
        return _empty(503)
    return _empty(200)
