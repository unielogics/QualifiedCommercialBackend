"""A reviewed production Verify order and its informational receipt."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dealer_os.models import DealerBusiness
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.middesk_sandbox import MiddeskSandboxRun
from app.models.middesk_verify import MiddeskVerifyAccess, MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.middesk_verify import (
    ADDRESS_FIELDS,
    VerifyActivation,
    VerifyAddress,
    VerifyAddressDefaults,
    VerifyBlock,
    VerifyBusiness,
    VerifyIdentity,
    VerifyRead,
    VerifyRequest,
    VerifyRestriction,
    VerifyRunRead,
)
from app.schemas.middesk_verify_research import VerifyOrdersRequest
from app.services import middesk_verify_evidence as evidence
from app.services import middesk_verify_orders as orders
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


def _profile_ids(value: str) -> set[UUID] | None:
    try:
        return {UUID(item.strip()) for item in value.split(",") if item.strip()}
    except ValueError:
        return None


def configuration_issue(profile_id: UUID, *, granted: bool = False) -> VerifyBlock | None:
    settings = get_settings()
    listed = _profile_ids(settings.middesk_verify_profile_ids)
    sandbox = _profile_ids(settings.middesk_sandbox_profile_ids)
    if listed is None or sandbox is None or profile_id in sandbox:
        return "pilot_file_required"
    if not settings.middesk_verify_enabled:
        return "production_disabled"
    if not production_key(settings):
        return "credential_required"
    if not granted and profile_id not in listed:
        return "pilot_file_required"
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


def _restricted(reason: VerifyRestriction) -> VerifyRead:
    return VerifyRead(block_reason="pilot_file_required", activation=VerifyActivation(state="restricted", reason=reason))


async def access_block(
    db: AsyncSession, profile: ApplicationProfile, *, admin: bool, lock: bool = False,
) -> VerifyRead | None:
    """Apply the same master, file and lineage checks to reads and every order path."""
    sandbox = _profile_ids(get_settings().middesk_sandbox_profile_ids)
    if sandbox and profile.id in sandbox:
        # The dashboard uses the unadorned pilot block to load the sandbox panel.
        return VerifyRead(block_reason="pilot_file_required")
    issue = configuration_issue(profile.id)
    if issue in {"production_disabled", "credential_required"}:
        return VerifyRead(block_reason=issue)
    if issue and configuration_issue(profile.id, granted=True):
        return _restricted("configuration")  # Malformed configuration can never be overridden.
    if lock and issue and profile.intake_id is not None:
        # A relink or second admin must wait until the grant or order claim is durable.
        await db.refresh(profile, with_for_update=True)
    if profile.dealer_id is not None:
        active = select(DealerBusiness.id).where(
            DealerBusiness.id == profile.dealer_id, DealerBusiness.is_training.is_(False),
            DealerBusiness.archived_at.is_(None),
        )
        if await db.scalar(active.with_for_update() if lock else active) is None:
            return _restricted("dealer")
    if issue and profile.intake_id is not None:
        # Legacy handoffs can predate the profile's direct dealer link.
        handoff = select(DealerBusiness.id).where(
            DealerBusiness.handoff_intake_id == profile.intake_id,
            or_(DealerBusiness.is_training.is_(True), DealerBusiness.archived_at.is_not(None)),
        )
        if await db.scalar(handoff) is not None:
            return _restricted("dealer")
    if await db.scalar(select(MiddeskSandboxRun.id).where(MiddeskSandboxRun.profile_id == profile.id).limit(1)):
        return _restricted("sandbox_history")
    grants = (await db.scalars(select(MiddeskVerifyAccess).where(or_(
        MiddeskVerifyAccess.profile_id == profile.id, MiddeskVerifyAccess.intake_id == profile.intake_id,
    )))).all()
    if any(row.profile_id != profile.id or row.intake_id != profile.intake_id for row in grants):
        return _restricted("relinked")
    if not issue:
        # Operator-configured files retain access to historical receipts.
        return None
    intake = await _load_intake(db, profile, lock=lock)
    if intake is None:
        return VerifyRead(block_reason=issue, activation=VerifyActivation(state="intake_required"))
    if intake.archived_at is not None or intake.delete_requested_at is not None:
        return _restricted("archived")
    if grants:
        return None
    return VerifyRead(
        block_reason=issue,
        activation=VerifyActivation(state="can_enable" if admin else "admin_required", intake_id=intake.id),
        business=_read_identity(intake),
    )


async def enable_access(
    db: AsyncSession, profile: ApplicationProfile, user_id: UUID, intake_id: UUID,
) -> VerifyRead:
    """Grant only the reviewed profile/intake pair. Never place an order or save identity data."""
    block = await access_block(db, profile, admin=True, lock=True)
    if profile.intake_id != intake_id:
        raise HTTPException(409, "The linked intake changed. Reopen this file.")
    if block:
        if block.block_reason in {"production_disabled", "credential_required"}:
            raise HTTPException(503, "Live Middesk verification is unavailable.")
        if not block.activation or block.activation.state != "can_enable":
            raise HTTPException(409, "Live Middesk verification cannot be enabled for this file.")
        # PostgreSQL serializes requests on the profile lock. The unique constraints
        # are a second guard against a concurrent claim through either side.
        try:
            async with db.begin_nested():
                db.add(MiddeskVerifyAccess(profile_id=profile.id, intake_id=intake_id, enabled_by_user_id=user_id))
                await db.flush()
        except IntegrityError:
            grant = await db.get(MiddeskVerifyAccess, profile.id)
            if grant is None or grant.intake_id != intake_id:
                raise HTTPException(409, "The file access changed. Reopen this file.") from None
    return await read(db, profile, can_save_name=True)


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
    research = run.research or {}
    ucc = research.get("ucc")
    if ucc and ucc["status"] == "submitting" and run.ucc_requested_at:
        if _aware(run.ucc_requested_at) < datetime.now(UTC) - timedelta(minutes=2):
            ucc = {**ucc, "status": "submission_unconfirmed"}
    return VerifyRunRead(
        id=run.id,
        provider_business_id=run.provider_business_id,
        details=research.get("details"),
        ucc=ucc,
        products=orders.read_products(research),
        suggested_products=research.get("suggested_products", []),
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
        return VerifyRead(enabled=True, products_enabled=True, run=read_run(run))
    intake = await _load_intake(db, profile)
    if intake is None:
        return VerifyRead(block_reason="business_identity_required", activation=VerifyActivation(state="intake_required"))
    business = _read_identity(intake)
    if business is None or (business.legal_name is None and not can_save_name):
        return VerifyRead(block_reason="business_identity_required", business=business, intake_id=intake.id)
    return VerifyRead(
        enabled=True, products_enabled=True, business=business, identity_revision=digest(business), intake_id=intake.id,
    )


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


def _verify_order_status(data: dict, business_id: UUID) -> tuple[bool, bool]:
    orders = data.get("orders")
    verify_orders = [
        order for order in orders[:50]
        if isinstance(order, dict)
        and order.get("product", order.get("package")) == PRODUCT
        and order.get("business_id", str(business_id)) == str(business_id)
    ] if isinstance(orders, list) else []
    terminal = data.get("status") in ("in_review", "approved", "rejected") and bool(verify_orders)
    terminal = terminal and all(order.get("status") in ORDER_FINAL for order in verify_orders)
    verified = terminal and data.get("status") != "rejected" and all(order.get("status") != "rejected" for order in verify_orders)
    return terminal, verified


def apply_result(run: MiddeskVerifyRun, data: dict) -> None:
    business_id = _association(run, data)
    previous = run.provider_updated_at
    updated = _provider_timestamp(data)
    if previous and updated and _aware(previous) > updated:
        return

    terminal, verified = _verify_order_status(data, business_id)
    if run.status in FINAL and not terminal:
        # A separate Middesk order can make the business temporarily pending
        # without undoing Verify or preventing us from observing the UCC order.
        run.research = orders.observe(run, data, business_id, ready=False)
        return

    run.provider_business_id = business_id
    run.provider_updated_at = updated or previous
    if not terminal:
        run.status = "pending"
        return

    run.findings = _findings(data)
    clean = verified and all(finding["status"] == "match" for finding in run.findings)
    run.status = "complete" if clean else "needs_review"
    previous_details = (run.research or {}).get("details", {})
    details = evidence.details_for(data)
    for field in ("connections", "connections_count"):
        if field in previous_details:
            details[field] = previous_details[field]
    run.research = {**orders.observe(run, data, business_id, ready=verified), "details": details}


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
        research={"suggested_products": payload.products},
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
        client = MiddeskVerifyClient()
        data = await client.retrieve(run.provider_business_id)
        _association(run, data)
        data = await orders.enrich(client, run.provider_business_id, data)
        apply_result(run, data)
    except VerifyProviderError:
        raise HTTPException(502, "Middesk could not refresh this verification. Try again shortly.") from None
    research = run.research or {}
    if run.status in FINAL and research.get("details") is not None:
        try:
            connections = await client.connections(run.provider_business_id)
        except VerifyProviderError:
            # Account permissions or a provider error can limit connections independently of Verify.
            pass
        else:
            run.research = {
                **research, "details": {**research["details"], **evidence.connections_for(connections)},
            }
    await db.commit()
    await db.refresh(run)
    return read_run(run)


async def start_orders(
    db: AsyncSession, profile_id: UUID, run_id: UUID, user_id: UUID, payload: VerifyOrdersRequest,
) -> VerifyRunRead:
    if not payload.confirmed:
        raise HTTPException(422, "Confirm the additional searches and possible fees before placing an order.")
    run = await _load_run(db, profile_id, run_id, lock=True)
    if run.provider_business_id is None or run.status not in FINAL:
        raise HTTPException(409, "Finish Middesk business verification before ordering additional searches.")
    business_id = run.provider_business_id
    prior_website = ((run.research or {}).get("details") or {}).get("website")
    requested = [key for key in payload.products if not orders.claimed(run, key)]
    if not requested:
        return read_run(run)

    try:
        client = MiddeskVerifyClient()
        data = await client.retrieve(business_id)
        _association(run, data)
        updated = _provider_timestamp(data)
        if run.provider_updated_at and updated and _aware(run.provider_updated_at) > updated:
            raise VerifyProviderError()
        data = await orders.enrich(client, business_id, data, checking_web=any(key in orders.WEB for key in requested))
        apply_result(run, data)
    except VerifyProviderError:
        raise HTTPException(502, "Middesk could not confirm the current orders. Refresh and try again.") from None

    terminal, verified = _verify_order_status(data, business_id)
    if not terminal:
        raise HTTPException(409, "Middesk is still processing this business. Refresh before ordering searches.")
    states = run.research["product_states"]
    eligible = [key for key in requested if verified and states[key]["can_request"] and not orders.claimed(run, key)]
    if "web_analysis" in eligible:
        website = evidence.website_host(data)
        if website:
            if website != prior_website or (payload.website and payload.website[8:] != website):
                raise HTTPException(409, "The website changed. Refresh before ordering Web Analysis.")
        else:
            if not payload.website:
                raise HTTPException(422, "Enter the business website to request Web Analysis.")
            # Existing businesses require a submitted website for Web Analysis.
            # Never overwrite a different website or silently order an extra report.
            submitted = data.get("submitted") or {}
            if prior_website or not isinstance(submitted, dict) or submitted.get("website") or data.get("website"):
                raise HTTPException(409, "Review the existing website in Middesk before ordering Web Analysis.")
            try:
                updated_data = await client.add_website(business_id, payload.website)
                _association(run, updated_data)
                if evidence.website_host(updated_data) != payload.website[8:]:
                    raise VerifyProviderError()
                updated_data = await orders.enrich(client, business_id, updated_data, checking_web=True)
                if not _verify_order_status(updated_data, business_id)[1]:
                    raise VerifyProviderError()
                timestamp = _provider_timestamp(updated_data)
                if run.provider_updated_at and timestamp and _aware(run.provider_updated_at) > timestamp:
                    raise VerifyProviderError()
                apply_result(run, updated_data)
                # A provider-side rule might have created an order on update.
                states = run.research["product_states"]
                eligible = [key for key in eligible if states[key]["can_request"] and not orders.claimed(run, key)]
            except VerifyProviderError:
                raise HTTPException(502, "Could not confirm the website update. Refresh before ordering.") from None
    if not eligible:
        await db.commit()
        await db.refresh(run)
        return read_run(run)

    # Serialize all order paths on the same PostgreSQL row. Persist the entire
    # selection before dispatch so even a lost response cannot repeat a charge.
    orders.reserve(run, eligible, user_id)
    await db.commit()
    groups = orders.groups(eligible)
    results = await asyncio.gather(*(orders.place(client, business_id, group) for group in groups))
    run = await _load_run(db, profile_id, run_id, lock=True)
    orders.reconcile(run, dict(zip(groups, results, strict=True)))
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