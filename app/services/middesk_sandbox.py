"""Manual, synthetic-only Middesk research with durable receipts and recovery."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from app.models.application_profile import ApplicationProfile
from app.models.middesk_sandbox import MiddeskSandboxEvent, MiddeskSandboxRun
from app.schemas.middesk_sandbox import (
    MiddeskRead,
    MiddeskRunRead,
    MiddeskRunRequest,
    sandbox_review_options,
)
from app.services.middesk_monitoring_snapshot import snapshot_for
from app.services.middesk_sandbox_client import (
    MiddeskError,
    MiddeskReportUnavailable,
    MiddeskSandboxClient,
    allowed_profile_ids,
    configuration_error,
    configuration_issue,
)

EVENT_TYPES = frozenset({"business.created", "business.updated", "order.updated", "tin.retried"})
MAX_ATTEMPTS = 8
ACTIVE_RUN_STATUSES = ("submitting", "pending")
REPORT_RUN_STATUSES = frozenset({"completed", "needs_review"})


def now() -> datetime:
    return datetime.now(UTC)


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def provider_time(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 50:
        return None
    try:
        return aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def report_business_id(run: MiddeskSandboxRun) -> str | None:
    if run.status in REPORT_RUN_STATUSES and not run.submission_uncertain:
        return run.provider_business_id or None
    return None


def read_run(run: MiddeskSandboxRun) -> MiddeskRunRead:
    return MiddeskRunRead(
        id=run.id,
        fixture=run.fixture,
        include_ein=run.include_ein,
        status=run.status,
        blocks_new_run=run.status in ACTIVE_RUN_STATUSES or run.submission_uncertain,
        report_available=report_business_id(run) is not None,
        created_at=run.created_at,
        updated_at=run.updated_at,
        findings=run.findings or [],
        error=run.error,
    )


async def read(db, profile_id: UUID) -> MiddeskRead:
    rows = list(
        (
            await db.scalars(
                select(MiddeskSandboxRun)
                .where(MiddeskSandboxRun.profile_id == profile_id)
                .order_by(MiddeskSandboxRun.created_at.desc(), MiddeskSandboxRun.id.desc())
                .limit(20)
            )
        ).all()
    )
    from app.services.middesk_monitoring import read_monitoring

    issue = configuration_issue()
    monitoring = await read_monitoring(db, profile_id) if rows else None
    return MiddeskRead(
        visible=True,
        enabled=issue is None,
        disabled_reason=issue[1] if issue else None,
        block_reason=issue[0] if issue else None,
        review_options=sandbox_review_options() if issue is None else None,
        runs=[read_run(run) for run in rows],
        monitoring=monitoring,
    )


async def read_report(db, profile_id: UUID, run_id: UUID) -> bytes:
    reason = configuration_error()
    if reason:
        raise HTTPException(503, reason)
    run = await db.scalar(
        select(MiddeskSandboxRun).where(
            MiddeskSandboxRun.profile_id == profile_id,
            MiddeskSandboxRun.id == run_id,
        )
    )
    business_id = report_business_id(run) if run is not None else None
    if business_id is None:
        raise HTTPException(404, "A Middesk PDF is not available for this sandbox run.")
    try:
        return await MiddeskSandboxClient().retrieve_pdf(business_id)
    except MiddeskReportUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except MiddeskError as error:
        raise HTTPException(502, str(error)) from None


async def locked_run(db, run_id: UUID, profile_id: UUID | None = None):
    query = select(MiddeskSandboxRun).where(MiddeskSandboxRun.id == run_id)
    if profile_id is not None:
        query = query.where(MiddeskSandboxRun.profile_id == profile_id)
    return (
        await db.execute(query.with_for_update().execution_options(populate_existing=True))
    ).scalar_one_or_none()


def _detail(value) -> str | None:
    if not isinstance(value, str):
        return None
    # Provider text is bounded plain text; identifiers do not belong in receipts.
    value = re.sub(r"\b(?:\d{2}-?\d{7}|\d{3}-\d{2}-\d{4})\b", "[tax identifier]", value)
    return value[:500]


def findings_for(data: dict, include_ein: bool) -> list[dict]:
    findings, seen, groups = [], set(), set()
    review = data.get("review") if isinstance(data.get("review"), dict) else {}
    tasks = review.get("tasks") if isinstance(review.get("tasks"), list) else []
    for task in tasks[:100]:
        if not isinstance(task, dict):
            continue
        category = str(task.get("category", "")).lower()
        key = str(task.get("key", ""))
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) or key in seen:
            continue
        group = (
            "tin"
            if category == "tin" or key.startswith("tin")
            else (
                "name"
                if category == "name" or key == "name"
                else (
                    "address"
                    if category == "address" or key.startswith("address")
                    else (
                        "registration"
                        if category in {"sos", "registration", "formation"} or key.startswith("sos")
                        else None
                    )
                )
            )
        )
        if group is None or (group == "tin" and not include_ein):
            continue
        state = {"success": "passed", "warning": "needs_review", "failure": "failed"}.get(
            str(task.get("status", "")).lower(), "pending"
        )
        sub_label = str(task.get("sub_label", "")).lower()
        if key == "tin_error" or any(
            word in sub_label for word in ("unavailable", "duplicate", "error")
        ):
            state = "needs_review"
        findings.append(
            {
                "key": key,
                "label": str(task.get("label") or key.replace("_", " "))[:160],
                "status": state,
                "detail": _detail(task.get("message")),
            }
        )
        seen.add(key)
        groups.add(group)
    if include_ein and "tin" not in groups:
        tin = data.get("tin") if isinstance(data.get("tin"), dict) else {}
        state = (
            "failed"
            if tin.get("mismatch") is True
            else "needs_review"
            if tin.get("unknown") is True
            else "passed"
            if tin.get("verified") is True
            else "pending"
        )
        findings.append(
            {
                "key": "tin",
                "label": "EIN match",
                "status": state,
                "detail": "Sandbox fixture EIN result." if tin else "EIN result has not arrived.",
            }
        )
    for group, label in (
        ("name", "Business name"),
        ("address", "Business address"),
        ("registration", "Business registration"),
    ):
        if group not in groups:
            findings.append(
                {
                    "key": group,
                    "label": label,
                    "status": "pending",
                    "detail": "This result has not arrived.",
                }
            )
    return findings[:20]


def validate_association(run: MiddeskSandboxRun, data: dict) -> None:
    unique_external_id = data.get("unique_external_id")
    if data.get("external_id") != run.external_id or (
        unique_external_id is not None and unique_external_id != run.external_id
    ):
        raise MiddeskError("The sandbox report does not match this synthetic run.")
    business_id = data.get("id")
    if run.provider_business_id and business_id != run.provider_business_id:
        raise MiddeskError("The sandbox business reference does not match this run.")



def snapshot_status(data: dict, findings: list[dict]) -> str:
    terminal = data.get("status") in {"in_review", "approved", "rejected"}
    orders = data.get("orders") if isinstance(data.get("orders"), list) else []
    if any(
        isinstance(order, dict) and order.get("status") in {"created", "pending", "audited"}
        for order in orders
    ):
        terminal = False
    if not terminal:
        return "pending"
    if data.get("status") != "rejected" and all(f["status"] == "passed" for f in findings):
        return "completed"
    return "needs_review"


def apply_snapshot(run: MiddeskSandboxRun, data: dict) -> None:
    validate_association(run, data)
    updated = provider_time(data.get("updated_at"))
    if run.provider_updated_at and (updated is None or updated < aware(run.provider_updated_at)):
        return
    findings = findings_for(data, run.include_ein)
    state = snapshot_status(data, findings)
    # An open snapshot at the same or an unknown revision cannot undo a report.
    stale = updated is None or (
        run.provider_updated_at and updated <= aware(run.provider_updated_at)
    )
    if (
        run.status in {"completed", "needs_review"}
        and state == "pending"
        and stale
        and run.refreshed_at
    ):
        return
    run.provider_business_id = data["id"]
    run.submission_uncertain = False
    run.findings = findings
    if state in REPORT_RUN_STATUSES and getattr(run, "monitoring_baseline", None) is None:
        run.monitoring_baseline = snapshot_for(findings, data)
    run.status = state
    run.error = None
    run.provider_updated_at = updated or run.provider_updated_at
    run.refreshed_at = run.updated_at = now()


async def start(db, profile, actor, payload: MiddeskRunRequest) -> MiddeskRunRead:
    reason = configuration_error()
    if reason:
        raise HTTPException(503, reason)
    # Revalidate even internal callers; no unreviewed/forged input may buy an order.
    payload = MiddeskRunRequest.model_validate(payload.model_dump())
    reviewed_digest = hashlib.sha256(
        json.dumps(payload.reviewed_search.model_dump(), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    # Serialize starts by file, including separate browser retries/workers.
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    existing = (
        await db.scalars(
            select(MiddeskSandboxRun).where(
                MiddeskSandboxRun.profile_id == profile.id,
                MiddeskSandboxRun.request_id == payload.request_id,
            )
        )
    ).first()
    if existing:
        if (
            existing.fixture != payload.fixture
            or existing.include_ein != payload.include_ein
            or existing.reviewed_search_digest != reviewed_digest
        ):
            raise HTTPException(
                409, "This request ID was already used with different sandbox options."
            )
        return read_run(existing)
    active = (
        await db.scalars(
            select(MiddeskSandboxRun).where(
                MiddeskSandboxRun.profile_id == profile.id,
                or_(
                    MiddeskSandboxRun.status.in_(ACTIVE_RUN_STATUSES),
                    MiddeskSandboxRun.submission_uncertain.is_(True),
                ),
            )
        )
    ).first()
    if active:
        raise HTTPException(
            409,
            "A sandbox run is still active or awaiting reconciliation. Refresh that run before starting another.",
        )
    run = MiddeskSandboxRun(
        id=uuid4(),
        profile_id=profile.id,
        requested_by_user_id=actor.id,
        request_id=payload.request_id,
        reviewed_search_digest=reviewed_digest,
        fixture=payload.fixture,
        include_ein=payload.include_ein,
        status="submitting",
        submission_uncertain=True,
        external_id="",
        findings=[],
        refresh_generation=0,
        created_at=now(),
        updated_at=now(),
    )
    run.external_id = f"qc-sandbox-{run.id}"
    db.add(run)
    await db.commit()  # Durable identity before the one provider POST.
    run_id = run.id
    try:
        data = await MiddeskSandboxClient().create(
            run.fixture, run.include_ein, run.external_id, payload.reviewed_search,
        )
        current = await locked_run(db, run_id)
        try:
            apply_snapshot(current, data)
        except MiddeskError as error:
            # A business may have been created even if its returned association
            # is invalid. Reconcile via webhook instead of purchasing again.
            raise MiddeskError(str(error), uncertain=True) from None
    except MiddeskError as error:
        current = await locked_run(db, run_id)
        if current.provider_business_id is None:
            current.status = "needs_review" if error.uncertain else "failed"
            current.submission_uncertain = error.uncertain
            current.error = str(error)
            current.updated_at = now()
    await db.commit()
    return read_run(current)


async def refresh(
    db, profile_id: UUID, run_id: UUID, *, business_hint: str | None = None
) -> MiddeskRunRead:
    reason = configuration_error()
    if reason:
        raise HTTPException(503, reason)
    run = await locked_run(db, run_id, profile_id)
    if run is None:
        raise HTTPException(404, "Sandbox run not found.")
    business_id = run.provider_business_id or business_hint
    if not business_id:
        if run.submission_uncertain:
            run.status = "needs_review"
            run.error = "Submission outcome is not yet confirmed. Await its matching sandbox webhook; another order will not be created."
            run.updated_at = now()
        await db.commit()
        return read_run(run)
    run.refresh_generation += 1
    generation, external_id = run.refresh_generation, run.external_id
    await db.commit()
    try:
        data = await MiddeskSandboxClient().retrieve(business_id)
        current = await locked_run(db, run_id, profile_id)
        if current.refresh_generation == generation and current.external_id == external_id:
            apply_snapshot(current, data)
    except MiddeskError as error:
        current = await locked_run(db, run_id, profile_id)
        if current.refresh_generation == generation:
            current.error = str(error)
            if current.provider_business_id is None:
                current.status = "needs_review"
            current.updated_at = now()
    await db.commit()
    return read_run(current)


async def receive_event(db, payload: dict, raw: bytes) -> None:
    obj = payload.get("data", {}).get("object") if isinstance(payload.get("data"), dict) else None
    if not isinstance(obj, dict):
        raise HTTPException(400, "Invalid Middesk event object.")
    # The identifiers-only business webhook can omit its object discriminator.
    business_id = (
        obj.get("id") if payload["type"].startswith("business.") else obj.get("business_id")
    )
    event_id = payload.get("id")
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event_id):
        raise HTTPException(400, "Invalid Middesk event reference.")
    if not isinstance(business_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", business_id):
        raise HTTPException(400, "Invalid Middesk business reference.")
    digest = hashlib.sha256(raw).hexdigest()
    existing = (
        await db.scalars(
            select(MiddeskSandboxEvent).where(MiddeskSandboxEvent.event_id == event_id)
        )
    ).first()
    if existing:
        if existing.payload_sha256 != digest:
            raise HTTPException(409, "Middesk event reference was reused with different content.")
        return
    external_id = obj.get("external_id")
    if not isinstance(external_id, str) or not re.fullmatch(
        r"qc-sandbox-[0-9a-f-]{36}", external_id
    ):
        external_id = None
    event = MiddeskSandboxEvent(
        event_id=event_id,
        event_type=payload["type"],
        provider_business_id=business_id,
        external_id=external_id,
        payload_sha256=digest,
        status="pending",
        attempts=0,
        received_at=now(),
    )
    try:
        async with db.begin_nested():
            db.add(event)
            await db.flush()
    except IntegrityError:
        existing = (
            await db.scalars(
                select(MiddeskSandboxEvent).where(MiddeskSandboxEvent.event_id == event_id)
            )
        ).first()
        if not existing or existing.payload_sha256 != digest:
            raise HTTPException(409, "Middesk event reference conflict.") from None
    await db.commit()


async def process_event(db, event_id: UUID) -> None:
    event = (
        await db.execute(
            select(MiddeskSandboxEvent)
            .where(MiddeskSandboxEvent.id == event_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (
        event is None
        or event.status in {"processed", "ignored", "failed"}
        or (event.retry_at and aware(event.retry_at) > now())
    ):
        return
    event.status = "processing"
    event.attempts += 1
    event.retry_at = now() + timedelta(seconds=60)
    query = select(MiddeskSandboxRun).with_for_update().execution_options(populate_existing=True)
    run = (
        await db.execute(
            query.where(MiddeskSandboxRun.provider_business_id == event.provider_business_id)
        )
    ).scalar_one_or_none()
    if run is None and event.external_id:
        run = (
            await db.execute(query.where(MiddeskSandboxRun.external_id == event.external_id))
        ).scalar_one_or_none()
    if run is None:
        event.status = "ignored" if event.attempts >= MAX_ATTEMPTS else "pending"
        event.error = "No matching synthetic sandbox run."
        await db.commit()
        return
    if run.profile_id not in allowed_profile_ids():
        event.status, event.error = "ignored", "Sandbox file is outside the rollout scope."
        await db.commit()
        return
    if (run.provider_business_id and run.provider_business_id != event.provider_business_id) or (
        event.external_id and run.external_id != event.external_id
    ):
        event.status, event.error = "ignored", "Sandbox business association mismatch."
        await db.commit()
        return
    event.run_id = run.id
    profile_id, run_id, inbox_id = run.profile_id, run.id, event.id
    business_hint = event.provider_business_id
    await db.commit()
    try:
        result = await refresh(db, profile_id, run_id, business_hint=business_hint)
        error = result.error
    except (MiddeskError, HTTPException):
        error = "Sandbox report could not be refreshed."
    event = (
        await db.execute(
            select(MiddeskSandboxEvent)
            .where(MiddeskSandboxEvent.id == inbox_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    event.error = error
    event.status = (
        "processed" if not error else "failed" if event.attempts >= MAX_ATTEMPTS else "pending"
    )
    event.processed_at = now() if not error else None
    event.retry_at = (
        None if not error else now() + timedelta(seconds=min(1800, 30 * 2**event.attempts))
    )
    await db.commit()


async def drain_pending(*, limit: int = 10, poll_pending: bool = True) -> None:
    if configuration_error():
        return
    from app.db import SessionLocal

    async with SessionLocal() as db:
        ids = list(
            (
                await db.scalars(
                    select(MiddeskSandboxEvent.id)
                    .where(
                        MiddeskSandboxEvent.status.in_(("pending", "processing")),
                        or_(
                            MiddeskSandboxEvent.retry_at.is_(None),
                            MiddeskSandboxEvent.retry_at <= now(),
                        ),
                    )
                    .order_by(MiddeskSandboxEvent.received_at)
                    .limit(min(max(limit, 1), 50))
                )
            ).all()
        )
    for event_id in ids:
        async with SessionLocal() as db:
            await process_event(db, event_id)
    if not poll_pending:
        return
    # GET-only catch-up if a sandbox webhook was delayed or not configured yet.
    async with SessionLocal() as db:
        rows = list(
            (
                await db.execute(
                    select(MiddeskSandboxRun.id, MiddeskSandboxRun.profile_id)
                    .where(
                        MiddeskSandboxRun.provider_business_id.is_not(None),
                        MiddeskSandboxRun.profile_id.in_(allowed_profile_ids()),
                        MiddeskSandboxRun.status == "pending",
                        MiddeskSandboxRun.created_at >= now() - timedelta(days=1),
                        or_(
                            MiddeskSandboxRun.refreshed_at.is_(None),
                            MiddeskSandboxRun.refreshed_at < now() - timedelta(minutes=1),
                        ),
                    )
                    .limit(min(max(limit, 1), 10))
                )
            ).all()
        )
    for run_id, profile_id in rows:
        async with SessionLocal() as db:
            await refresh(db, profile_id, run_id)
