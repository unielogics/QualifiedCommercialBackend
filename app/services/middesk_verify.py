"""A reviewed production Verify order and its informational receipt."""

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.middesk_verify import (
    ADDRESS_FIELDS,
    VerifyAddress,
    VerifyAddressDefaults,
    VerifyBlock,
    VerifyBusiness,
    VerifyIdentity,
    VerifyRead,
    VerifyRequest,
    VerifyRunRead,
)
from app.services.business_profile import of_intake, save_desk_address, sync_linked_bucket_name
from app.services.middesk_verify_client import (
    PRODUCT,
    MiddeskVerifyClient,
    VerifyPdfPending,
    VerifyProviderError,
    production_key,
)

FINAL = {"complete", "needs_review"}
ORDER_FINAL = ("completed", "approved", "rejected")
LABELS = {"name": "Business name", "address": "Business address", "registration": "Business registration"}
TASK_STATUS = {"success": "match", "warning": "review", "failure": "no_match"}
SEVERITY = {"match": 0, "review": 1, "no_match": 2}


def configuration_issue(profile_id: UUID) -> VerifyBlock | None:
    settings = get_settings()
    try:
        profile_ids = {UUID(value.strip()) for value in settings.middesk_verify_profile_ids.split(",") if value.strip()}
    except ValueError:
        profile_ids = set()
    if profile_id not in profile_ids:
        return "pilot_file_required"
    if not settings.middesk_verify_enabled:
        return "production_disabled"
    if not production_key(settings):
        return "credential_required"
    return None


async def _load_intake(
    db: AsyncSession, profile: ApplicationProfile, *, lock: bool = False,
) -> PublicUnderwritingIntake | None:
    if profile.intake_id is None:
        return None
    query = select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id == profile.intake_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


def _read_identity(intake: PublicUnderwritingIntake | None) -> VerifyIdentity | None:
    if intake is None:
        return None
    address = of_intake(intake)
    values = {}
    for field, key in ADDRESS_FIELDS.items():
        try:
            part = VerifyAddressDefaults.model_validate({field: address[key.removeprefix("business_")]})
        except ValidationError:
            continue
        values.update(part.model_dump(exclude_none=True))
    legal_name = (intake.business_name or "").strip() or None
    try:
        if len(values) == len(ADDRESS_FIELDS):
            return VerifyIdentity(legal_name=legal_name, address=VerifyAddress.model_validate(values))
        return VerifyIdentity(legal_name=legal_name, address_defaults=values or None)
    except ValidationError:
        return None


def digest(business: VerifyBusiness | VerifyIdentity) -> str:
    return hashlib.sha256(business.model_dump_json().encode()).hexdigest()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def read_run(
    run: MiddeskVerifyRun, *, business_address_saved: bool | None = None, business_name_saved: bool | None = None,
) -> VerifyRunRead:
    status = run.status
    # A process can stop after persisting the one order attempt and before binding
    # the response. Keep the claim and expose the uncertain outcome.
    if status == "submitting" and _aware(run.created_at) < datetime.now(UTC) - timedelta(minutes=2):
        status = "submission_unconfirmed"
    return VerifyRunRead(
        id=run.id,
        status=status,
        findings=run.findings,
        report_available=bool(run.provider_business_id and status in FINAL),
        business_address_saved=business_address_saved,
        business_name_saved=business_name_saved,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


async def read(db: AsyncSession, profile: ApplicationProfile, *, can_save_name: bool) -> VerifyRead:
    run = await db.scalar(select(MiddeskVerifyRun).where(MiddeskVerifyRun.profile_id == profile.id))
    if run is not None:
        return VerifyRead(enabled=True, run=read_run(run))
    business = _read_identity(await _load_intake(db, profile))
    if business is None or (business.legal_name is None and not can_save_name):
        return VerifyRead(enabled=False, block_reason="business_identity_required")
    return VerifyRead(enabled=True, business=business, identity_revision=digest(business))


def _association(run: MiddeskVerifyRun, data: dict) -> UUID:
    expected = f"qc-verify-{run.id}"
    try:
        business_id = UUID(data["id"])
    except (AttributeError, KeyError, TypeError, ValueError):
        raise VerifyProviderError() from None
    if data.get("external_id") != expected or data.get("unique_external_id") not in (None, expected):
        raise VerifyProviderError()
    if run.provider_business_id is not None and run.provider_business_id != business_id:
        raise VerifyProviderError()
    return business_id


def _findings(data: dict) -> list[dict]:
    review = data.get("review")
    tasks = review.get("tasks") if isinstance(review, dict) else None
    by_category = {}
    for task in tasks[:100] if isinstance(tasks, list) else []:
        if not isinstance(task, dict):
            continue
        key, category, status = (task.get(field) for field in ("key", "category", "status"))
        if not all(isinstance(value, str) for value in (key, category, status)):
            continue
        if category in {"sos", "registration", "formation"} or key.startswith("sos"):
            group = "registration"
        elif category == "name" or key == "name":
            group = "name"
        elif category == "address" or key.startswith("address"):
            group = "address"
        else:
            continue
        finding = TASK_STATUS.get(status)
        if finding and SEVERITY[finding] > SEVERITY.get(by_category.get(group), -1):
            by_category[group] = finding
    return [
        {"category": key, "status": by_category.get(key, "review"), "label": label}
        for key, label in LABELS.items()
    ]


def _provider_timestamp(data: dict) -> datetime | None:
    value = data.get("updated_at")
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def apply_result(run: MiddeskVerifyRun, data: dict) -> None:
    business_id = _association(run, data)
    previous = run.provider_updated_at
    updated = _provider_timestamp(data)
    if previous and updated and _aware(previous) > updated:
        return

    orders = data.get("orders")
    verify_orders = [
        order for order in orders[:50]
        if isinstance(order, dict)
        and order.get("product", order.get("package")) == PRODUCT
        and order.get("business_id") == str(business_id)
    ] if isinstance(orders, list) else []
    terminal = data.get("status") in ("in_review", "approved", "rejected") and bool(verify_orders)
    terminal = terminal and all(order.get("status") in ORDER_FINAL for order in verify_orders)
    if run.status in FINAL and not terminal:
        return

    run.provider_business_id = business_id
    run.provider_updated_at = updated or previous
    if not terminal:
        run.status = "pending"
        return

    run.findings = _findings(data)
    clean = (
        data.get("status") != "rejected"
        and all(order.get("status") != "rejected" for order in verify_orders)
        and all(finding["status"] == "match" for finding in run.findings)
    )
    run.status = "complete" if clean else "needs_review"


async def start(
    db: AsyncSession, profile: ApplicationProfile, user_id: UUID, payload: VerifyRequest, *, can_save_name: bool,
) -> VerifyRunRead:
    if not payload.confirmed:
        raise HTTPException(422, "Confirm the saved business name and reviewed address before requesting verification.")
    reviewed_digest = digest(payload.business)
    existing = await db.scalar(select(MiddeskVerifyRun).where(MiddeskVerifyRun.profile_id == profile.id))
    if existing:
        if existing.request_id == payload.request_id and existing.reviewed_digest == reviewed_digest:
            return read_run(existing)
        raise HTTPException(409, "This file already has a Middesk verification request.")
    intake = await _load_intake(db, profile, lock=True)
    saved = _read_identity(intake)
    if intake is None or saved is None:
        raise HTTPException(409, "The saved business details changed or are incomplete. Reopen the review.")
    if payload.identity_revision is not None and payload.identity_revision != digest(saved):
        raise HTTPException(409, "The saved business details changed. Reopen the review.")
    save_name = saved.legal_name is None
    if save_name and not can_save_name:
        raise HTTPException(403, "A Super Admin must save the legal business name before requesting verification.")
    if not save_name and saved.legal_name != payload.business.legal_name:
        raise HTTPException(409, "The saved legal business name changed. Reopen the review.")
    confirmed_address = payload.business.address.model_dump()
    saved_address = saved.address.model_dump() if saved.address is not None else saved.address_defaults or {}
    if any(confirmed_address[field] != value for field, value in saved_address.items()):
        raise HTTPException(409, "The saved business address changed. Reopen the review.")
    manual_address = {key: confirmed_address[field] for field, key in ADDRESS_FIELDS.items() if field not in saved_address}
    business = VerifyBusiness(legal_name=saved.legal_name or payload.business.legal_name, address=payload.business.address)
    run = MiddeskVerifyRun(
        id=uuid4(), profile_id=profile.id, requested_by_user_id=user_id, request_id=payload.request_id,
        reviewed_digest=reviewed_digest, status="submitting", findings=[],
    )
    try:
        async with db.begin_nested():
            if save_name:
                intake.business_name = business.legal_name
                sync_linked_bucket_name(intake, await db.get(Bucket, intake.bucket_id))
            save_desk_address(intake, manual_address)
            db.add(run)
            await db.flush()
    except IntegrityError:
        existing = await db.scalar(select(MiddeskVerifyRun).where(MiddeskVerifyRun.profile_id == profile.id))
        if existing is None:
            raise
        if existing.request_id == payload.request_id and existing.reviewed_digest == reviewed_digest:
            return read_run(existing)
        raise HTTPException(409, "This file already has a Middesk verification request.") from None
    await db.commit()
    try:
        data = await MiddeskVerifyClient().create(business, f"qc-verify-{run.id}")
        apply_result(run, data)
    except VerifyProviderError as exc:
        run.status = "failed" if exc.rejected else "submission_unconfirmed"
    await db.commit()
    await db.refresh(run)
    return read_run(run, business_address_saved=bool(manual_address), business_name_saved=save_name)


async def _load_run(
    db: AsyncSession, profile_id: UUID, run_id: UUID, *, lock: bool = False,
) -> MiddeskVerifyRun:
    query = select(MiddeskVerifyRun).where(
        MiddeskVerifyRun.id == run_id, MiddeskVerifyRun.profile_id == profile_id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    run = await db.scalar(query)
    if run is None:
        raise HTTPException(404, "Middesk verification was not found for this file.")
    return run


async def refresh(db: AsyncSession, profile_id: UUID, run_id: UUID) -> VerifyRunRead:
    run = await _load_run(db, profile_id, run_id, lock=True)
    if run.provider_business_id is None:
        return read_run(run)
    try:
        data = await MiddeskVerifyClient().retrieve(run.provider_business_id)
        apply_result(run, data)
    except VerifyProviderError:
        raise HTTPException(502, "Middesk could not refresh this verification. Try again shortly.") from None
    await db.commit()
    await db.refresh(run)
    return read_run(run)


async def report(db: AsyncSession, profile_id: UUID, run_id: UUID) -> bytes:
    run = await _load_run(db, profile_id, run_id)
    business_id = run.provider_business_id
    if business_id is None or run.status not in FINAL:
        raise HTTPException(404, "The Middesk verification PDF is still pending.")
    try:
        return await MiddeskVerifyClient().retrieve_pdf(business_id)
    except VerifyPdfPending:
        raise HTTPException(404, "The Middesk verification PDF is still pending.") from None
    except VerifyProviderError:
        raise HTTPException(502, "Middesk could not provide the verification PDF.") from None