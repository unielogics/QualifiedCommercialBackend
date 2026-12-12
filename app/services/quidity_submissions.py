"""Commit the internal file and encrypted delivery together; hand off only after commit."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.orm import undefer

from app.db import SessionLocal
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.schemas.quidity_submission import QuidityApplication, QuidityCapture
from app.schemas.quidity_submission_history import SubmittedApplicationRead
from app.services import application_profiles, quidity_client, secure_ssns

CONSENT_VERSION = "quidity-two-year-submission-v1"
CONSENT_TEXT = (
    "I authorize Qualified Commercial to submit this application and the business and owners' "
    "information, including business EIN, Social Security numbers, dates of birth and home addresses, to Quidity Direct for "
    "a two-year term loan review. I confirm that I am authorized to provide this information "
    "for each owner. Submission is not a loan approval."
)


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def application_hash(application: QuidityApplication) -> str:
    return hashlib.sha256(canonical(application.wire())).hexdigest()


async def encrypt(profile_id: UUID, submission_id: UUID, payload: dict) -> bytes:
    cipher = await asyncio.to_thread(secure_ssns._file_cipher, profile_id, create=True)
    nonce = os.urandom(12)
    context = b"qc:quidity:v1:" + profile_id.bytes + submission_id.bytes
    return nonce + cipher.encrypt(nonce, canonical(payload), context)


async def decrypt(profile_id: UUID, submission_id: UUID, encrypted: bytes) -> dict:
    cipher = await asyncio.to_thread(secure_ssns._file_cipher, profile_id, create=False)
    context = b"qc:quidity:v1:" + profile_id.bytes + submission_id.bytes
    return json.loads(cipher.decrypt(encrypted[:12], encrypted[12:], context))


def can_correct(row) -> bool:
    return bool(
        row
        and (
            row.status == "pending_completion"
            or (row.status == "needs_attention" and row.error_code == "validation_error")
        )
        and not row.reference_id
    )


def summary(row) -> dict | None:
    if row is None:
        return None
    readiness = row.readiness or {}
    return {
        "id": str(row.id),
        "status": row.status,
        "environment": row.environment,
        "reference_id": row.reference_id,
        "request_id": row.request_id,
        "provider_status": row.provider_status,
        "error": row.error,
        "attempts": row.attempts,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "missing_required": readiness.get("missing_required", []),
        "recommended": readiness.get("recommended", []),
        "vendor_missing_fields": readiness.get("vendor_missing_fields", []),
        "can_submit": readiness.get("ready") is True and row.status != "submitted",
        "can_correct": can_correct(row),
        "can_retry": not row.reference_id
        and not can_correct(row)
        and row.status in {"retry_pending", "needs_attention"},
    }


def vendor_projection(payload):
    """No internal ownership answer, reference token or credit estimate is sent to Quidity."""
    body = {key: payload.get(key) for key in ("business", "contact", "loan", "owners")}
    body["owners"] = [
        {
            key: value
            for key, value in owner.items()
            if key
            in {
                "first_name",
                "last_name",
                "ownership_percentage",
                "date_of_birth",
                "ssn",
                "email",
                "phone",
                "home_address",
            }
        }
        for owner in (body.get("owners") or [])
    ]
    try:
        application = QuidityApplication.model_validate(body)
    except ValidationError as exc:
        fields = list(
            dict.fromkeys(
                ".".join(str(part) for part in item["loc"]) or "owners" for item in exc.errors()
            )
        )
        messages = ["Quidity needs " + path.replace(".", " / ") + "." for path in fields]
        if len(body["owners"]) > 3:
            messages = [
                "Quidity accepts up to three owners. Staff must review the full ownership allocation; no owner was omitted.",
                *[text for text in messages if text != "Quidity needs owners."],
            ]
        return None, {
            "ready": False,
            "vendor_missing_fields": fields,
            "missing_required": messages,
            "recommended": [],
        }
    return {
        **application.wire(),
        "product": "two_year_term_loan",
        "external_reference_id": payload.get("external_reference_id"),
    }, {"ready": True, "vendor_missing_fields": [], "missing_required": [], "recommended": []}


async def latest(db, profile_id):
    # Keep an existing environment's lineage visible when deployment settings change.
    return await db.scalar(
        select(QuiditySubmission)
        .where(QuiditySubmission.profile_id == profile_id)
        .order_by(QuiditySubmission.created_at.desc(), QuiditySubmission.id.desc())
        .limit(1)
    )


def activity(db, profile, kind, **metadata):
    db.add(
        Activity(
            client_id=profile.client_id,
            actor_label="quidity_integration",
            kind="quidity." + kind,
            summary="Quidity application " + kind.replace("_", " "),
            payload={"profile_id": str(profile.id), **metadata},
        )
    )


async def enqueue(
    db, profile, application, *, source, actor_id=None, audit=None,
    hold_for_review=False, initial_file_ids=None,
):
    # All callers lock the canonical profile, so public/manual submits cannot race.
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    current = await latest(db, profile.id)
    if current is not None and current.environment != quidity_client.environment():
        raise HTTPException(
            409, "Restore the saved submission's Quidity environment before editing or retrying."
        )
    payload = {
        **application.wire(),
        "product": "two_year_term_loan",
        "external_reference_id": "QC-" + str(profile.id),
    }
    fingerprint = hashlib.sha256(canonical(payload)).hexdigest()
    _, readiness = vendor_projection(payload)
    if hold_for_review or (current and (current.readiness or {}).get("ultraflex_held_for_review")):
        readiness = {**readiness, "ready": False, "ultraflex_held_for_review": True}
    status = "queued" if readiness["ready"] else "pending_completion"
    same_body = current is not None and current.payload_hash == fingerprint
    if current is not None:
        if same_body and not (
            source == "underwriting_action"
            and current.status == "pending_completion"
            and current.attempts == 0
        ):
            return current
        if not same_body and not can_correct(current):
            raise HTTPException(
                409,
                "This file already has a saved Quidity application. Retry that request without changing its details.",
            )
    if source == "underwriting_action":
        from app.services import quidity_prefill

        canonical_view = await quidity_prefill.derive(
            db, profile, await draft_for_profile(db, profile), canonical_only=True
        )
        payload["_canonical_baseline"] = canonical_view.draft
    if same_body:
        # Explicitly reaffirming an unattempted working capture refreshes its
        # comparison baseline without changing the saved request or provider key.
        current.encrypted_payload = await encrypt(profile.id, current.id, payload)
        current.consent = consent_record(source, actor_id, audit)
        await db.flush()
        return current
    if current is not None:
        # A documented validation rejection is definitive. Ambiguous timeouts and
        # duplicate conflicts never unlock edits or receive a new idempotency key.
        current.encrypted_payload = await encrypt(profile.id, current.id, payload)
        current.idempotency_key = str(uuid4())
        current.payload_hash = fingerprint
        current.status, current.error_code, current.error = status, None, None
        current.readiness = readiness
        current.next_attempt_at, current.claim_token = (
            datetime.now(UTC) if readiness["ready"] else None,
            None,
        )
        current.attempts = 0
        current.consent = consent_record(source, actor_id, audit)
        activity(
            db, profile, "corrected", submission_id=str(current.id), environment=current.environment
        )
        await db.flush()
        return current
    identifier = uuid4()
    row = QuiditySubmission(
        id=identifier,
        profile_id=profile.id,
        environment=quidity_client.environment(),
        external_reference_id=payload["external_reference_id"],
        idempotency_key=str(uuid4()),
        payload_hash=fingerprint,
        encrypted_payload=await encrypt(profile.id, identifier, payload),
        consent=consent_record(source, actor_id, audit),
        status=status,
        attempts=0,
        next_attempt_at=datetime.now(UTC) if readiness["ready"] else None,
        readiness=readiness,
    )
    db.add(row)
    from app.services import quidity_documents

    if not hold_for_review:
        await quidity_documents.bind_initial(db, profile, row, file_ids=initial_file_ids)
    activity(
        db,
        profile,
        status,
        submission_id=str(row.id),
        environment=row.environment,
        consent_version=CONSENT_VERSION,
    )
    await db.flush()
    return row


def consent_record(source, actor_id=None, audit=None):
    return {
        "version": CONSENT_VERSION,
        "text": CONSENT_TEXT,
        "authorized": True,
        "source": source,
        "actor_id": str(actor_id) if actor_id else None,
        "authorized_at": datetime.now(UTC).isoformat(),
        **(audit or {}),
    }


async def retry(db, profile):
    await db.execute(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update()
    )
    row = await latest(db, profile.id)
    if row is None:
        raise HTTPException(
            422, "Complete the application and confirm authorization before submitting."
        )
    if row.status == "pending_completion":
        return row
    if can_correct(row):
        raise HTTPException(409, "Review and correct the application before submitting again.")
    if row.status in {"submitted", "sending", "queued"}:
        return row
    if row.environment != quidity_client.environment():
        raise HTTPException(
            409, "Restore the saved submission's Quidity environment before retrying."
        )
    row.status, row.next_attempt_at = "queued", datetime.now(UTC)
    row.error, row.error_code = None, None
    activity(db, profile, "retry_queued", submission_id=str(row.id), environment=row.environment)
    await db.flush()
    return row


def safe_readiness(data):
    raw = data.get("underwriting_readiness")
    raw = raw if isinstance(raw, dict) else {}

    # Only category descriptions from Quidity's documented checklist are retained.
    def categories(key):
        values = raw.get(key)
        return (
            [str(v)[:240] for v in values[:20] if isinstance(v, str)]
            if isinstance(values, list)
            else []
        )

    return {
        "ready": raw.get("ready") is True,
        "missing_required": categories("missing_required"),
        "recommended": categories("recommended"),
    }


async def dispatch(submission_id):
    """Durable lease plus a stable provider key survives a lost response/worker."""
    from app.services import quidity_delivery

    now = datetime.now(UTC)
    async with SessionLocal() as db:
        row = await db.scalar(
            select(QuiditySubmission)
            .options(undefer(QuiditySubmission.encrypted_payload))
            .where(
                QuiditySubmission.id == submission_id,
                or_(
                    (QuiditySubmission.status.in_(["queued", "retry_pending"]))
                    & (QuiditySubmission.next_attempt_at <= now),
                    (QuiditySubmission.status == "sending")
                    & (QuiditySubmission.claimed_at < now - timedelta(minutes=5)),
                ),
            )
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return
        if row.status == "sending" and row.claim_token:
            await quidity_delivery.record(
                db,
                row,
                attempt_id=row.claim_token,
                operation="create_application",
                event_type="lease_expired",
                outcome="uncertain",
                attempt_number=row.attempts,
                reason="worker_lease_expired",
            )
        token = uuid4()
        row.status, row.claimed_at, row.claim_token = "sending", now, token
        row.attempts += 1
        attempt_number = row.attempts
        await quidity_delivery.record(
            db,
            row,
            attempt_id=token,
            operation="create_application",
            event_type="started",
            outcome="started",
            attempt_number=row.attempts,
            occurred_at=now,
        )
        identifier, profile_id = row.id, row.profile_id
        encrypted, key, environment = row.encrypted_payload, row.idempotency_key, row.environment
        await db.commit()

    failure, result, completion = None, None, None
    try:
        payload = await decrypt(profile_id, identifier, encrypted)
        outbound, completion = vendor_projection(payload)
        if outbound is not None:
            result = await quidity_client.create_application(outbound, key, environment)
    except quidity_client.QuidityError as exc:
        failure = exc
    except (HTTPException, InvalidTag, ValueError, UnicodeError, KeyError):
        failure = quidity_client.QuidityError("encryption_unavailable")
    async with SessionLocal() as db:
        row = await db.scalar(
            select(QuiditySubmission)
            .where(
                QuiditySubmission.id == identifier,
            )
            .with_for_update()
        )
        if row is None:
            return
        observed = result.get("observation") if result else getattr(failure, "observation", None)
        if row.claim_token != token:
            await quidity_delivery.record(
                db,
                row,
                attempt_id=token,
                operation="create_application",
                event_type="finished",
                outcome="superseded",
                observation=observed,
                attempt_number=attempt_number,
                reason="worker_lease_expired",
            )
            await db.commit()
            return
        if failure is None and result is None:
            row.status, row.readiness, row.next_attempt_at = "pending_completion", completion, None
            row.error_code, row.error = None, None
        elif failure is None:
            data = result["data"]
            row.status, row.reference_id = "submitted", data["reference_id"]
            row.request_id = result.get("request_id")
            row.provider_status = quidity_client.safe_identifier(data.get("status"), 64)
            row.readiness, row.submitted_at = safe_readiness(data), datetime.now(UTC)
            row.error_code, row.error, row.next_attempt_at = None, None, None
        else:
            row.error_code, row.request_id = failure.code, failure.request_id
            row.error = quidity_client.ERROR_MESSAGES.get(
                failure.code,
                "Quidity requires administrator attention. Contact Quidity with the request ID.",
            )
            will_retry = failure.retryable and row.attempts < 8
            row.status = "retry_pending" if will_retry else "needs_attention"
            row.next_attempt_at = (
                datetime.now(UTC)
                + timedelta(seconds=max(failure.retry_after, min(3600, 15 * 2**row.attempts)))
                if will_retry
                else None
            )
        outcome = (
            "not_sent"
            if failure is None and result is None
            else "accepted"
            if failure is None
            else "not_sent"
            if failure.code == "encryption_unavailable"
            else "retry_scheduled"
            if row.status == "retry_pending"
            else "rejected"
        )
        await quidity_delivery.record(
            db,
            row,
            attempt_id=token,
            operation="create_application",
            event_type="finished",
            outcome=outcome,
            attempt_number=attempt_number,
            observation=observed,
            reason="pending_completion"
            if failure is None and result is None
            else "snapshot_unavailable"
            if failure and failure.code == "encryption_unavailable"
            else failure.code
            if failure
            else None,
        )
        row.claim_token, row.claimed_at = None, None
        profile = await db.get(ApplicationProfile, profile_id)
        if profile:
            activity(
                db,
                profile,
                row.status,
                submission_id=str(row.id),
                environment=row.environment,
                reference_id=row.reference_id,
                request_id=row.request_id,
                error_code=row.error_code,
            )
        await db.commit()


async def drain_pending(limit=10):
    now = datetime.now(UTC)
    async with SessionLocal() as db:
        ids = list(
            await db.scalars(
                select(QuiditySubmission.id)
                .where(
                    or_(
                        (QuiditySubmission.status.in_(["queued", "retry_pending"]))
                        & (QuiditySubmission.next_attempt_at <= now),
                        (QuiditySubmission.status == "sending")
                        & (QuiditySubmission.claimed_at < now - timedelta(minutes=5)),
                    )
                )
                .order_by(QuiditySubmission.created_at)
                .limit(limit)
            )
        )
    for identifier in ids:
        await dispatch(identifier)


async def record_public_owners(db, profile, application):
    """Populate name/contact/ownership only; identity stays in the encrypted snapshot."""
    from app.models.application_profile import ApplicationOwner

    rows = list(
        await db.scalars(
            select(ApplicationOwner).where(
                ApplicationOwner.profile_id == profile.id, ApplicationOwner.archived_at.is_(None)
            )
        )
    )
    profile.entity_type = application.business.entity_type
    for index, owner in enumerate(application.owners):
        row = rows[index] if index < len(rows) else ApplicationOwner(profile_id=profile.id)
        row.first_name, row.last_name = owner.first_name, owner.last_name
        row.email, row.phone = str(owner.email), owner.phone
        row.ownership_pct = owner.ownership_percentage
        row.is_primary, row.is_guarantor = index == 0, True
        # DOB and home address arrived under the encrypted Quidity consent.
        # Do not duplicate those values into ordinary ApplicationOwner columns.
        db.add(row)
    await db.flush()


def public_business_state(application, description=None, *, website=None):
    from app.services import business_profile

    business = application.business
    address = business.address
    payload = SimpleNamespace(
        business_street=", ".join(part for part in (address.line1, address.line2) if part),
        business_city=address.city,
        business_state=address.state,
        business_zip=address.zip,
        business_phone=business.phone,
        business_website=website,
        business_description=description
        if description and len(description) >= business_profile.MIN_DESCRIPTION
        else None,
    )
    return business_profile.state_entry(payload)


async def draft_for_profile(db, profile):
    from app.dealer_os.models import DealerBusiness
    from app.services import business_ein, business_profile

    client = await db.get(Client, profile.client_id) if profile.client_id else None
    bucket = await db.get(Bucket, profile.primary_bucket_id) if profile.primary_bucket_id else None
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    dealer = await db.get(DealerBusiness, profile.dealer_id) if profile.dealer_id else None
    ein = await business_ein.read(db, profile)
    rows = await application_profiles.owner_rows(db, profile)
    rows = sorted(rows, key=lambda owner: not bool(owner.is_primary))
    declared = business_profile.of_intake(intake) if intake else {}
    facts = ((intake.intake_state or {}).get("small_business_loan_facts") or {}) if intake else {}
    contact_name = getattr(intake, "full_name", None) or getattr(client, "name", "") or ""
    names = contact_name.split(None, 1)
    phone = getattr(intake, "phone", None) or getattr(client, "phone", "") or ""
    address = {
        "line1": declared.get("street") or getattr(dealer, "address", "") or "",
        "city": declared.get("city") or getattr(dealer, "city", "") or "",
        "state": declared.get("state") or getattr(dealer, "state", "") or facts.get("state", ""),
        "zip": declared.get("zip") or getattr(dealer, "zip", "") or "",
    }
    from app.services import funding_requests

    amount = funding_requests.current_for_profile(profile) or (
        getattr(intake, "requested_loan_amount", None) if intake else None
    )
    return {
        "_ein_conflict": bool(ein.conflict),
        "_ein_explicitly_cleared": ein.source == "manual" and ein.ein is None and not ein.conflict,
        "business": {
            "legal_name": getattr(dealer, "legal_name", None)
            or getattr(intake, "business_name", None)
            or getattr(bucket, "name", "")
            or "",
            "tax_id": ein.ein if not ein.conflict and ein.ein else "",
            "entity_type": profile.entity_type or "",
            "address": address,
            "phone": declared.get("business_phone") or getattr(dealer, "phone", None) or "",
            "email": getattr(dealer, "email", None) or "",
            "phone_type": "mobile",
        },
        "contact": {
            "first_name": names[0] if names else "",
            "last_name": names[1] if len(names) > 1 else "",
            "phone": phone,
        },
        "loan": {
            "amount_requested": float(amount) if amount else None,
            "annual_revenue": facts.get("annual_revenue"),
            "purpose": "",
        },
        "owners": [
            {
                "owner_id": str(o.id),
                "first_name": o.first_name,
                "last_name": o.last_name,
                "ownership_percentage": float(o.ownership_pct) if o.ownership_pct else None,
                "date_of_birth": o.dob.isoformat() if o.dob else "",
                "ssn": "",
                "phone": o.phone or "",
                "email": o.email or "",
                "home_address": {
                    "line1": o.street or "",
                    "city": o.city or "",
                    "state": o.state or "",
                    "zip": o.zip or "",
                },
            }
            for o in rows[:25]
        ],
        "sole_twenty_percent_owner": None,
    }


def _history_value(data, path):
    value = data
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _history_known(value):
    return (
        isinstance(value, (str, int, float, Decimal))
        and not isinstance(value, bool)
        and (bool(value.strip()) if isinstance(value, str) else math.isfinite(value))
    )


def _history_normal(value, path):
    if value is None:
        return None
    if path.endswith(("amount_requested", "annual_revenue", "ownership_percentage")):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return value
    text = " ".join(str(value).split())
    if path.endswith("phone"):
        digits = re.sub(r"\D", "", text)
        return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
    if path == "business.tax_id":
        return re.sub(r"\D", "", text)
    return text.casefold()


def _history_mask(value, *, ein=False):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 9:
        return None
    return ("**-***" if ein else "***-**-") + digits[-4:]


def _submitted_values(body):
    business = body["business"]
    return {
        "business": {
            **{
                key: business[key]
                for key in ("legal_name", "entity_type", "address", "phone", "phone_type", "email")
            },
            **{key: business.get(key) for key in ("dba_name", "start_month", "start_year")},
            "tax_id_masked": _history_mask(business["tax_id"], ein=True),
            "tax_id_provided": bool(business["tax_id"]),
        },
        "contact": {key: body["contact"][key] for key in ("first_name", "last_name", "phone")},
        "loan": {
            key: body["loan"].get(key)
            for key in (
                "amount_requested",
                "annual_revenue",
                "purpose",
                "average_daily_balance",
                "comments",
            )
        },
        "owners": [
            {
                **{
                    key: owner[key]
                    for key in ("first_name", "last_name", "ownership_percentage", "email", "phone")
                },
                "ssn_masked": _history_mask(owner.get("ssn")),
                "ssn_provided": bool(owner.get("ssn")),
                "date_of_birth_provided": bool(owner.get("date_of_birth")),
                "home_address_provided": bool(owner.get("home_address")),
            }
            for owner in body["owners"]
        ],
    }


def _submitted_comparison(body, current, conflicts, *, ein_cleared=False):
    compared, different, unavailable, review, values = [], [], [], [], {}

    def compare(path, sent, now, *, source_path=None, known=None):
        source_path = source_path or path
        conflicted = any(
            source_path == field or source_path.startswith(field + ".") for field in conflicts
        )
        if conflicted or not (_history_known(now) if known is None else known):
            unavailable.append(path)
            if conflicted:
                review.append(path)
            return
        compared.append(path)
        values[path] = (
            _history_mask(now, ein=True)
            if path == "business.tax_id"
            else float(now)
            if isinstance(now, Decimal)
            else now
        )
        if _history_normal(sent, path) != _history_normal(now, path):
            different.append(path)

    paths = [
        *[
            "business." + key
            for key in (
                "legal_name",
                "dba_name",
                "tax_id",
                "entity_type",
                "start_month",
                "start_year",
                "phone",
                "phone_type",
                "email",
            )
        ],
        *["business.address." + key for key in ("line1", "line2", "city", "state", "zip")],
        *["contact." + key for key in ("first_name", "last_name", "phone")],
        *[
            "loan." + key
            for key in (
                "amount_requested",
                "annual_revenue",
                "purpose",
                "average_daily_balance",
                "comments",
            )
        ],
    ]
    for path in paths:
        value = _history_value(current, path)
        known = None
        if path == "business.phone_type":
            # The current draft's mobile default is not a canonical phone-type fact.
            known = False
        elif path == "business.tax_id":
            known = ein_cleared or bool(_history_mask(value, ein=True))
        compare(path, _history_value(body, path), value, known=known)

    def name(owner):
        return tuple(
            " ".join(str(owner.get(key) or "").split()).casefold()
            for key in ("first_name", "last_name")
        )

    current_owners = current.get("owners") or []
    names = [name(owner) for owner in current_owners]
    sent_names = [name(owner) for owner in body["owners"]]
    roster_known = (
        isinstance(current.get("owners"), list)
        and all(all(value) for value in names)
        and len(set(names)) == len(names)
    )
    if roster_known and len(set(sent_names)) == len(sent_names) and "owners" not in conflicts:
        compared.append("owners")
        values["owners"] = ", ".join(
            " ".join((owner["first_name"], owner["last_name"])) for owner in current_owners
        )
        if sorted(names) != sorted(sent_names):
            different.append("owners")
    else:
        unavailable.append("owners")
        review.append("owners")
    for index, owner in enumerate(body["owners"]):
        matches = [position for position, value in enumerate(names) if value == name(owner)]
        matched = matches[0] if len(matches) == 1 and sent_names.count(name(owner)) == 1 else None
        for key in ("first_name", "last_name", "ownership_percentage", "email", "phone"):
            path = f"owners.{index}.{key}"
            compare(
                path,
                owner.get(key),
                current_owners[matched].get(key) if matched is not None else None,
                source_path=f"owners.{matched}.{key}" if matched is not None else path,
            )
        for key in ("ssn", "date_of_birth", "home_address"):
            # History proves inclusion; it does not disclose or compare protected identity.
            unavailable.append(f"owners.{index}.{key}")
    return {
        "different_fields": different,
        "compared_fields": compared,
        "current_values": values,
        "comparison_unavailable_fields": unavailable,
        "review_fields": review,
    }


def _redact_history_identifiers(value, body):
    """A pasted identifier in an allowed free-text field must still stay masked."""
    if isinstance(value, dict):
        return {key: _redact_history_identifiers(item, body) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_history_identifiers(item, body) for item in value]
    if isinstance(value, str):
        for owner in body["owners"]:
            digits = re.sub(r"\D", "", str(owner.get("ssn") or ""))
            if len(digits) == 9:
                value = re.sub(
                    rf"(?<!\d){digits[:3]}[ .-]?{digits[3:5]}[ .-]?{digits[5:]}(?!\d)",
                    "***-**-" + digits[-4:],
                    value,
                )
    return value


async def submitted_application_read(db, profile, row, *, conflicts=()):
    """Only the accepted vendor projection, never the encrypted internal capture."""
    if (
        row is None
        or row.profile_id != profile.id
        or row.status != "submitted"
        or not row.reference_id
    ):
        return None
    base = {
        "available": False,
        "reference_id": row.reference_id,
        "environment": row.environment,
        "submitted_at": row.submitted_at,
    }
    try:
        encrypted = await db.scalar(
            select(QuiditySubmission.encrypted_payload).where(
                QuiditySubmission.id == row.id,
                QuiditySubmission.profile_id == profile.id,
            )
        )
        saved = await decrypt(profile.id, row.id, encrypted)
        if (
            not isinstance(saved, dict)
            or not isinstance(saved.get("owners"), list)
            or not all(isinstance(owner, dict) for owner in saved["owners"])
        ):
            raise ValueError
        projected, _readiness = vendor_projection(saved)
        if projected is None:
            raise ValueError
    except (HTTPException, InvalidTag, ValueError, KeyError, TypeError, AttributeError):
        return SubmittedApplicationRead(**base).model_dump(mode="json")
    from app.services import quidity_prefill

    canonical = await draft_for_profile(db, profile)
    ein_cleared = canonical.get("_ein_explicitly_cleared") is True
    current = await quidity_prefill.derive(db, profile, canonical, canonical_only=True)
    fields = {
        item.get("field")
        for item in [*conflicts, *current.conflicts]
        if isinstance(item, dict) and isinstance(item.get("field"), str)
    }
    comparison = _submitted_comparison(projected, current.draft, fields, ein_cleared=ein_cleared)
    result = SubmittedApplicationRead(
        **{**base, "available": True}, values=_submitted_values(projected), **comparison
    ).model_dump(mode="json")
    for key in ("values", "current_values"):
        result[key] = _redact_history_identifiers(result[key], projected)
    return result


async def state(db, profile):
    from app.services import quidity_prefill

    row = await latest(db, profile.id)
    saved = None
    if (
        row is not None
        and row.environment == quidity_client.environment()
        and (row.consent or {}).get("source") != "operator_requested_sandbox_test"
    ):
        try:
            encrypted = await db.scalar(
                select(QuiditySubmission.encrypted_payload).where(QuiditySubmission.id == row.id)
            )
            saved = await decrypt(profile.id, row.id, encrypted)
        except (HTTPException, InvalidTag, ValueError, KeyError):
            pass
    result = await quidity_prefill.derive(
        db, profile, await draft_for_profile(db, profile), row=row, saved=saved
    )
    quidity_prefill.attach_references(profile, result)
    draft = result.draft
    validation = quidity_prefill.capture_fields(draft)
    try:
        capture = QuidityCapture.model_validate(validation)
        missing = []
        actual = quidity_prefill.resolve_references(profile, capture, result).wire()
    except ValidationError as exc:
        missing = [".".join(str(x) for x in e["loc"]) or "owners" for e in exc.errors()]
        actual = validation
    _, readiness = vendor_projection(actual)
    from app.services import quidity_delivery, quidity_documents

    return {
        "configured": quidity_client.configured() and secure_ssns.configured(),
        "environment": row.environment if row else quidity_client.environment(),
        "submission": summary(row),
        "submitted_application": await submitted_application_read(
            db, profile, row, conflicts=result.conflicts
        ),
        "draft": draft,
        "missing_fields": missing,
        "vendor_missing_fields": readiness["vendor_missing_fields"],
        "sources": result.sources,
        "conflicts": result.conflicts,
        "documents": await quidity_documents.state(db, profile, row),
        "status_summary": await quidity_delivery.status_summary(db, profile.id),
        "delivery_log": await quidity_delivery.log_page(db, profile.id),
    }


async def resolve_capture(db, profile, application):
    from app.services import quidity_prefill

    row = await latest(db, profile.id)
    saved = None
    if (
        row is not None
        and row.environment == quidity_client.environment()
        and (row.consent or {}).get("source") != "operator_requested_sandbox_test"
    ):
        encrypted = await db.scalar(
            select(QuiditySubmission.encrypted_payload).where(QuiditySubmission.id == row.id)
        )
        saved = await decrypt(profile.id, row.id, encrypted)
    result = await quidity_prefill.derive(
        db, profile, await draft_for_profile(db, profile), row=row, saved=saved
    )
    return quidity_prefill.resolve_references(profile, application, result)
