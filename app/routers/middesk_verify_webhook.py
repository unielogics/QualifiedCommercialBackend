"""Signed production notifications only schedule a read of an existing Middesk record."""

import hmac
import json
import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.services import middesk_verify_sync
from app.services.middesk_verify_client import production_key

router = APIRouter(prefix="/webhooks/middesk", tags=["middesk-verify"])
MAX_WEBHOOK_BODY = 2_000_000
EVENT_TYPES = {"business.created", "business.updated", "order.created", "order.updated"}


async def _verified_event(request: Request) -> dict:
    settings = get_settings()
    secret = settings.middesk_production_webhook_secret.get_secret_value()
    if (
        settings.app_env.lower() != "production"
        or not settings.middesk_verify_enabled
        or not production_key(settings)
        or not secret.strip()
        or secret.strip().startswith(("mk_test_", "mk_live_"))
        or secret.strip() == settings.middesk_sandbox_webhook_secret.get_secret_value().strip()
    ):
        raise HTTPException(503, "Production Middesk webhook is unavailable.")

    signatures = request.headers.getlist("X-Middesk-Signature-256")
    if len(signatures) != 1 or not re.fullmatch(r"[0-9a-fA-F]{64}", signatures[0]):
        raise HTTPException(403, "Invalid Middesk signature.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_WEBHOOK_BODY:
            raise HTTPException(413, "Middesk event body is too large.")
        raw.extend(chunk)
    expected = hmac.digest(secret.encode(), raw, "sha256")
    if not hmac.compare_digest(bytes.fromhex(signatures[0]), expected):
        raise HTTPException(403, "Invalid Middesk signature.")

    try:
        event = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid Middesk event JSON.") from None
    if (
        not isinstance(event, dict)
        or event.get("object") != "event"
        or not isinstance(event.get("type"), str)
        or not isinstance(event.get("id"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event["id"])
    ):
        raise HTTPException(400, "Invalid Middesk event.")
    return event


def _business_id(event: dict) -> UUID:
    kind = event["type"].split(".", 1)[0]
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if isinstance(obj, dict) and obj.get("object", kind) == kind:
        # An order's own id is unrelated to the id of the business to fetch.
        identifier = obj.get("business_id" if kind == "order" else "id")
        if isinstance(identifier, str):
            try:
                return UUID(identifier)
            except ValueError:
                pass
    raise HTTPException(400, "Invalid Middesk event business.")


@router.post("/production")
async def receive_middesk_verify(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)], response: Response
):
    response.headers["Cache-Control"] = "no-store"
    event = await _verified_event(request)
    if event["type"] in EVENT_TYPES:
        # Deliveries may arrive late, out of order or more than once. The queue
        # deduplicates event IDs. Never apply findings or statuses from a webhook.
        await middesk_verify_sync.queue_webhook(
            db, business_id=_business_id(event), event_id=event["id"]
        )
        await db.commit()  # Acknowledge only after the work is durable.
    return {"received": True}
