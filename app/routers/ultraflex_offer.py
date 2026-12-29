"""Write-only public visit and click receipts, and a separate staff aggregate."""

from __future__ import annotations

import json
import time
from collections import deque
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser, FundingUser
from app.enums import Role
from app.request_context import client_ip
from app.services.acquisition import (
    AcquisitionReport,
    FinancialAcquisition,
    Grain,
    Product,
    Selection,
    periods,
    read_acquisition,
)
from app.services.acquisition_spend import read_snapshot
from app.services.application_funnel import FunnelReport, read_funnel
from app.services.file_overview import reporting_period
from app.services.google_spend import GoogleReport, google_snapshot, read_google
from app.services.meta_spend import MetaReport, read_meta
from app.services.ultraflex_offer import OfferReport, read_report, record_apply_click, record_visit
from app.services.ultraflex_offer_labels import FIELDS, offer_labels, visit_key
from app.services.ultraflex_offer_spend import read_spend
from app.services.ultraflex_search import SearchReport, oldest_day, read_search
from app.services.ultraflex_search import receipt as search_receipt
from app.services.ultraflex_search import record as record_search

router = APIRouter(tags=["ultraflex-offer"])
Database = Annotated[AsyncSession, Depends(get_db)]
_NO_STORE = {"Cache-Control": "private, no-store"}
_RELAY = "https://offers.qualifiedcommercial.com"
# Bounded, per-process, ephemeral. Never persist a network address or device ID.
_recent: deque[tuple[float, int]] = deque()
_search_recent: deque[tuple[float, int]] = deque()


def _throttle(request: Request, *, search: bool = False) -> None:
    # A burst of optional stages must not consume the offer route's allowance.
    recent = _search_recent if search else _recent
    now = time.monotonic()
    while recent and recent[0][0] <= now - 60:
        recent.popleft()
    source = hash(client_ip(request))
    if len(recent) >= 1200 or sum(item == source for _, item in recent) >= 60:
        raise HTTPException(429, "Try again later.", headers={**_NO_STORE, "Retry-After": "60"})
    recent.append((now, source))


def _allowed_origin(origin: str | None) -> bool:
    settings = get_settings()
    public = urlsplit(settings.resource_marketing_url)
    production = {"https://qualifiedcommercial.com", "https://www.qualifiedcommercial.com"}
    configured = f"{public.scheme}://{public.netloc}"
    if configured in production:
        return origin in production or (origin == _RELAY and settings.ultraflex_offer_relay_enabled)
    return (
        settings.app_env in {"development", "test"}
        and public.hostname in {"localhost", "127.0.0.1"}
        and origin == configured
    )


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated field")
    return result


async def _validated_receipt(
    request: Request, *, apply_click: bool, search: bool = False
) -> tuple[UUID] | tuple[UUID, str, dict | None]:
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or not _allowed_origin(origins[0]):
        raise HTTPException(403, "Invalid origin.", headers=_NO_STORE)
    if search and (origins[0] == _RELAY or any(
        v.strip() != "0" for h in ("dnt", "sec-gpc") for v in request.headers.getlist(h)
    ) or any(h in request.headers for h in ("purpose", "sec-purpose", "x-request-id"))):
        raise HTTPException(403, "Measurement disabled.", headers=_NO_STORE)
    if search and len(request.headers.getlist("content-type")) != 1:
        raise HTTPException(415, "Use JSON.", headers=_NO_STORE)
    _throttle(request, search=search)
    if request.url.query or any(
        key in request.headers for key in ("cookie", "authorization", "referer")
    ):
        raise HTTPException(400, "Send a clean visit only.", headers=_NO_STORE)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Use JSON.", headers=_NO_STORE)

    body = await request.body()
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if search:
            return search_receipt(value)
        if not isinstance(value, dict):
            raise ValueError
        key = visit_key(value.get("visit_id"))
        if not key:
            raise ValueError
        if apply_click:
            if set(value) != {"visit_id"}:
                raise ValueError
            return (key,)
        if set(value) != {"visit_id", "locale", "campaign_attribution"}:
            raise ValueError
        locale = value["locale"]
        tags = value["campaign_attribution"]
        if locale not in ("en", "es") or not isinstance(tags, dict) or tags != offer_labels(tags):
            raise ValueError
        # Optional ad metadata on existing www routes is outside the offers
        # relay contract. Never accept identifiers on the isolated host.
        if origins[0] == _RELAY:
            if tags.keys() - set(FIELDS):
                raise ValueError
        elif tags.get("utm_campaign") == "ultraflex_search":
            # Search is direct-only outside the explicitly enabled relay.
            raise ValueError
    except (ValueError, RecursionError):
        raise HTTPException(422, "Invalid visit.", headers=_NO_STORE) from None

    return key, locale, tags


class _VisitRoute(APIRoute):
    apply_click = False
    search = False

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            # Shared financial-route dependencies can inspect JSON on any
            # "offer" path. Limit and validate this receipt before they run.
            size = 0

            async def receive():
                nonlocal size
                message = await request.receive()
                size += len(message.get("body", b""))
                if size > 1024:
                    raise HTTPException(413, "Visit too large.", headers=_NO_STORE)
                return message

            limited = Request(request.scope, receive=receive)
            limited.state.offer_receipt = await _validated_receipt(
                limited, apply_click=self.apply_click, search=self.search
            )
            return await handler(limited)

        return bounded


class _ApplyClickRoute(_VisitRoute):
    apply_click = True


class _SearchRoute(_VisitRoute):
    search = True


async def search_event(request: Request, db: Database) -> Response:
    try:
        await record_search(db, *request.state.offer_receipt)
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(503, "Measurement unavailable.", headers=_NO_STORE) from None
    return Response(status_code=204, headers=_NO_STORE)


router.add_api_route(
    "/public/ultraflex/search-events",
    search_event,
    methods=["POST"],
    status_code=204,
    response_class=Response,
    route_class_override=_SearchRoute,
)


@router.get("/admin/ai-underwriter-leads/ultraflex-search", response_model=SearchReport)
async def search_visits(
    user: FundingUser, db: Database, response: Response,
    date_from: date | None = None, date_to: date | None = None,
    timezone: Literal["America/New_York"] = "America/New_York",
) -> SearchReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Funding management access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    response.headers["Vary"] = "Authorization"
    period, *_ = periods(date_from, date_to, False)
    if period.date_from < oldest_day(datetime.now(UTC)):
        raise HTTPException(422, "Select a range within the last 366 days.", headers=_NO_STORE)
    try:
        return await read_search(db, period)
    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(503, "Measurement unavailable.", headers=_NO_STORE) from None


async def offer_visit(request: Request, db: Database) -> Response:
    await record_visit(db, *request.state.offer_receipt)
    return Response(status_code=204, headers=_NO_STORE)


async def offer_apply_click(request: Request, db: Database) -> Response:
    await record_apply_click(db, *request.state.offer_receipt)
    return Response(status_code=204, headers=_NO_STORE)


router.add_api_route(
    "/public/ultraflex/offer-visits",
    offer_visit,
    methods=["POST"],
    status_code=204,
    response_class=Response,
    route_class_override=_VisitRoute,
)
router.add_api_route(
    "/public/ultraflex/offer-apply-clicks",
    offer_apply_click,
    methods=["POST"],
    status_code=204,
    response_class=Response,
    route_class_override=_ApplyClickRoute,
)


@router.get("/admin/ai-underwriter-leads/ultraflex-offer", response_model=OfferReport)
async def offer_overview(
    user: CurrentUser,
    db: Database,
    response: Response,
    date_from: date | None = None,
    date_to: date | None = None,
    timezone: str = "America/New_York",
) -> OfferReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriter access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    period = reporting_period(date_from, date_to, timezone)
    spend = await run_in_threadpool(read_spend, get_settings().ultraflex_offer_spend_csv, period)
    return await read_report(db, period, spend)


@router.get("/admin/ai-underwriter-leads/application-funnel", response_model=FunnelReport)
async def application_funnel(
    user: FundingUser, db: Database, response: Response,
    date_from: date | None = None, date_to: date | None = None,
    timezone: Literal["America/New_York"] = "America/New_York",
) -> FunnelReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriter access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    return await read_funnel(db, reporting_period(date_from, date_to, timezone))


@router.get("/admin/ai-underwriter-leads/meta-spend", response_model=MetaReport)
async def meta_spend(user: FundingUser, db: Database, response: Response) -> MetaReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Funding management access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    response.headers["Vary"] = "Authorization"
    return await read_meta(db, get_settings())


@router.get("/admin/ai-underwriter-leads/google-spend", response_model=GoogleReport)
async def google_spend(user: FundingUser, db: Database, response: Response) -> GoogleReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Funding management access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    response.headers["Vary"] = "Authorization"
    return await read_google(db, configured=bool(get_settings().acquisition_spend_csv))


@router.get("/admin/ai-underwriter-leads/acquisition", response_model=FinancialAcquisition | AcquisitionReport)
async def acquisition(
    user: FundingUser, db: Database, response: Response,
    product: Product = "ultraflex", source: Selection = "all",
    date_from: date | None = None, date_to: date | None = None,
    timezone: Literal["America/New_York"] = "America/New_York",
    compare: bool = True, grain: Grain | None = None, financials: bool = False,
) -> AcquisitionReport:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriter access required", headers=_NO_STORE)
    response.headers.update(_NO_STORE)
    current, previous, combined, interval = periods(date_from, date_to, compare, grain)
    spend = {}
    snapshot = None
    if financials:
        snapshot = await run_in_threadpool(
            read_snapshot, get_settings().acquisition_spend_csv if product != "ez_term" else ""
        )
        # Never replace an existing shared import, even an invalid one. Keep the
        # Google source-specific cache out of all-source totals and offer reports.
        if product == "ultraflex" and source == "google_search" and snapshot.status == "unconfigured":
            snapshot = await google_snapshot(db)
    if product == "offer" and (snapshot is None or snapshot.status == "unconfigured"):
        spend = await run_in_threadpool(read_spend, get_settings().ultraflex_offer_spend_csv, combined)
    return await read_acquisition(db, product, source, current, previous, combined, interval, spend, snapshot)
