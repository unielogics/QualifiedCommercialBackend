"""Scoped document manifests and durable uploads to an existing partner application.

Application creation is never repeated here. A lost upload response is uncertain,
not a retry: the partner does not document upload idempotency.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import re
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select, update

from app.db import SessionLocal
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile, BucketFileAnalysis, BucketRequestedDocument
from app.models.quidity_submission import (
    QuidityDocumentManifest,
    QuidityDocumentSendBatch,
    QuidityDocumentTransfer,
    QuiditySubmission,
)
from app.services import (
    application_programs,
    document_associations,
    financial_cockpit,
    financial_workspace,
    quidity_client,
)
from app.services.bucket_evidence import analysis_classifications, statement_months_from_analysis
from app.services.local_time import firm_today

DEFAULT_STATEMENT_MONTHS = 3
MAX_DOCUMENT_BYTES = quidity_client.MAX_DOCUMENT_BYTES
LOCKED = {"queued", "sending", "retry_pending", "received", "uncertain"}
TERMINAL_ANALYSIS = {"completed", "failed", "skipped"}
TYPES = {
    "bank_statement",
    "bank_statement_mtd",
    "drivers_license",
    "voided_check",
    "tax_return",
    "financial_statement",
    "business_license",
    "lease_agreement",
    "mortgage_statement",
    "landlord_reference",
    "payoff_letter",
    "signed_application",
}
MIME_EXTENSIONS = {
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/tiff": "tiff",
}
ISSUES = {
    "analysis_pending": "Current source analysis is not complete.",
    "not_accepted": "This exact document has not been accepted as evidence.",
    "business_unconfirmed": "Confirm this document belongs to this business in Evidence.",
    "ein_mismatch": "This document's business EIN does not match the current application.",
    "source_excluded": "This document's business association is denied or stale.",
    "unsupported_type": "A supported document subtype has not been established.",
    "certificate_not_license": "A signature or credit authorization certificate is not a driver's license.",
    "owner_unconfirmed": "This license has not been matched to one current owner.",
    "month_unknown": "A statement month could not be established.",
    "multiple_months": "Separate this packet into one statement month per file before sending.",
    "incomplete_month": "This is not a completed statement month.",
    "account_unknown": "The statement's own account last four could not be established.",
    "unsupported_format": "Quidity accepts PDF, PNG, JPEG or TIFF documents.",
    "too_large": "This document exceeds the partner's 25 MB limit.",
    "duplicate_content": "An identical document is already represented by another file.",
}


def opaque(*parts):
    return hashlib.sha256(":".join(str(part) for part in parts).encode()).hexdigest()[:32]


def expected_months(today=None):
    today = today or firm_today()
    slot = today.year * 12 + today.month - 2
    return [
        f"{(slot - offset) // 12:04d}-{(slot - offset) % 12 + 1:02d}"
        for offset in range(DEFAULT_STATEMENT_MONTHS)
    ]


def _facts(analysis):
    payload = getattr(analysis, "analysis", None) or {}
    facts = payload.get("key_facts") if isinstance(payload, dict) else {}
    return facts if isinstance(facts, dict) else {}


def complete_statement_month(facts, month, kind):
    if not month or kind != "bank_statement" or month >= firm_today().strftime("%Y-%m"):
        return False
    rows = [facts, *[row for row in facts.get("months") or [] if isinstance(row, dict)]]
    for row in rows:
        if any(
            row.get(key) is True for key in ("partial", "is_partial", "is_mtd", "month_to_date")
        ):
            return False
        if re.search(
            r"\b(?:partial|mtd|month.to.date)\b", str(row.get("statement_type") or ""), re.I
        ):
            return False
        start = next(
            (
                row.get(key)
                for key in (
                    "start_date",
                    "period_start",
                    "statement_start_date",
                    "statement_period_start",
                )
                if row.get(key)
            ),
            None,
        )
        end = next(
            (
                row.get(key)
                for key in ("end_date", "period_end", "statement_end_date", "statement_period_end")
                if row.get(key)
            ),
            None,
        )
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", str(row.get("statement_period") or ""))
        if len(dates) == 2:
            start, end = start or dates[0], end or dates[1]
        if start is not None or end is not None:

            def parsed(value):
                for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
                    try:
                        return datetime.strptime(str(value)[:10], pattern).date()
                    except (ValueError, TypeError):
                        continue
                return None

            first, last = parsed(start), parsed(end)
            year, number = map(int, month.split("-"))
            if first != date(year, number, 1) or last != date(
                year, number, calendar.monthrange(year, number)[1]
            ):
                return False
    return True


def _document_type(classes, facts, requested, file, primary=None):
    certificate = bool(
        requested
        and requested.signature_kind == "credit_authorization"
        or file.source_kind in {"generated", "esign"}
        and file.source_detail == "signed_document"
    )
    if certificate:
        return None, "certificate_not_license"
    subtype = (
        str(facts.get("document_type") or facts.get("identity_type") or "")
        .casefold()
        .replace(" ", "_")
    )
    proven = set(classes)
    if subtype in TYPES:
        proven.add(subtype)
    if "bank_statement_mtd" in proven:
        return "bank_statement_mtd", None
    if primary in TYPES:
        return primary, None
    supported = proven & TYPES
    if len(supported) == 1:
        return next(iter(supported)), None
    return None, "unsupported_type"


def _owner_license_match(profile_owners, facts):
    from app.services.quidity_prefill import person_matches, scalar

    name = scalar(facts.get("full_name") or facts.get("name") or facts.get("owner_name"))
    return (
        sum(person_matches(owner.first_name, owner.last_name, name) for owner in profile_owners)
        == 1
    )


async def discover(db, profile):
    """Current, owned/selected exact bytes; acceptance and association are separate."""
    from app.services import application_profiles, business_ein
    from app.services.financial_tax_earnings import entities_match
    from app.services.quidity_prefill import scalar

    expected = await document_associations.expected_business(db, profile)
    current_ein = await business_ein.read(db, profile)
    ein = re.sub(r"\D", "", str(current_ein.ein or "")) if not current_ein.conflict else ""

    files = await financial_workspace.filter_current_files(
        db, await financial_workspace.source_files_for_profile(db, profile)
    )
    files = [file for file in files if file.status == "uploaded" and not file.deleted_at]
    by_id = {file.id: file for file in files}
    latest = {}
    if files:
        analyses = await db.scalars(
            select(BucketFileAnalysis)
            .where(BucketFileAnalysis.bucket_file_id.in_(by_id))
            .order_by(
                BucketFileAnalysis.analysis_version.desc(),
                BucketFileAnalysis.created_at.desc(),
                BucketFileAnalysis.id.desc(),
            )
        )
        for analysis in analyses:
            file = by_id[analysis.bucket_file_id]
            if analysis.content_hash == file.content_hash and analysis.bucket_id == file.bucket_id:
                latest.setdefault(file.id, analysis)
    accepted = await application_programs.accepted_evidence_file_ids(db, profile, files, latest)
    associations = await document_associations.load_context(
        db, profile, files, latest, accepted_ids=accepted
    )
    requested_ids = {file.requested_document_id for file in files if file.requested_document_id}
    requested = (
        {
            row.id: row
            for row in await db.scalars(
                select(BucketRequestedDocument).where(BucketRequestedDocument.id.in_(requested_ids))
            )
        }
        if requested_ids
        else {}
    )
    owners = await application_profiles.owner_rows(db, profile)
    items = []
    for file in files:
        if not re.fullmatch(r"[a-fA-F0-9]{64}", file.content_hash or ""):
            continue
        analysis = latest.get(file.id)
        classes = analysis_classifications(analysis)
        facts = _facts(analysis)
        kind, type_issue = _document_type(
            classes,
            facts,
            requested.get(file.requested_document_id),
            file,
            getattr(analysis, "classification", None),
        )
        # Generic identity documents remain visible for review, never guessed as licenses.
        if kind is None and not (classes & {"identity", "bank_statement"}):
            continue
        association = associations.get(str(file.id)) or {}
        issues = []
        if analysis is None or analysis.status != "completed":
            issues.append("analysis_pending")
        if file.id not in accepted:
            issues.append("not_accepted")
        if document_associations.source_excluded(association):
            issues.append("source_excluded")
        if kind == "drivers_license":
            if not _owner_license_match(owners, facts):
                issues.append("owner_unconfirmed")
        elif association.get("automatic_status") != "matched":
            issues.append("business_unconfirmed")
        if kind != "drivers_license":
            observed_eins = {
                re.sub(r"\D", "", str(scalar(facts.get(key)) or ""))
                for key in (
                    "ein",
                    "business_ein",
                    "tax_id",
                    "merchant_ein",
                    "employer_identification_number",
                )
                if scalar(facts.get(key))
            }
            if current_ein.conflict or observed_eins and (not ein or observed_eins != {ein}):
                issues.append("ein_mismatch")
            holder = scalar(facts.get("account_holder"))
            if (
                kind in {"bank_statement", "bank_statement_mtd"}
                and holder
                and not entities_match(expected, holder)
                and "business_unconfirmed" not in issues
            ):
                issues.append("business_unconfirmed")
        if type_issue:
            issues.append(type_issue)
        months = statement_months_from_analysis(getattr(analysis, "analysis", None))
        if file.statement_period and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", file.statement_period):
            months.add(file.statement_period)
        months = sorted(months, reverse=True)
        month = months[0] if len(months) == 1 else None
        bank = kind in {"bank_statement", "bank_statement_mtd"}
        complete = bank and complete_statement_month(facts, month, kind)
        account_key, last_four = None, None
        if bank:
            raw_key, _label, digits = financial_cockpit.file_account_identity(facts)
            last_four = digits if re.fullmatch(r"\d{4}", digits or "") else None
            account_key = opaque(profile.id, "account", raw_key) if last_four else None
            if not months:
                issues.append("month_unknown")
            elif len(months) != 1:
                issues.append("multiple_months")
            elif not complete:
                issues.append("incomplete_month")
            if not last_four:
                issues.append("account_unknown")
        if file.content_type not in MIME_EXTENSIONS:
            issues.append("unsupported_format")
        if file.size_bytes <= 0 or file.size_bytes > MAX_DOCUMENT_BYTES:
            issues.append("too_large")
        items.append(
            {
                "item_id": opaque(profile.id, file.id, file.content_hash),
                "file_id": str(file.id),
                "file_name": file.file_name,
                "content_version": opaque(
                    file.content_hash,
                    file.s3_version_id or "",
                    getattr(analysis, "id", ""),
                    getattr(analysis, "analysis_version", ""),
                    association.get("association_stamp", ""),
                    account_key,
                    last_four,
                    month,
                    complete,
                ),
                "document_type": kind,
                "statement_month": month if bank else None,
                "recognized_months": months if bank else [],
                "complete": complete,
                "account_key": account_key,
                "account_last_four": last_four,
                "eligible": not issues,
                "issues": issues,
                "preview_url": f"/api/v1/application-profiles/{profile.id}/evidence/files/{file.id}/url",
                "_hash": file.content_hash,
                "_file": file,
                "_analysis_status": getattr(analysis, "status", None),
            }
        )
    items.sort(key=lambda item: (item.get("account_key") or "", item["file_id"]))
    items.sort(key=lambda item: item.get("statement_month") or "", reverse=True)
    seen = {}
    for item in sorted(items, key=lambda item: not item["eligible"]):
        if item["_hash"] in seen:
            item["eligible"] = False
            item["issues"].append("duplicate_content")
            item["duplicate_of"] = seen[item["_hash"]]
        else:
            seen[item["_hash"]] = item["item_id"]
    return items, files, latest


def default_selection(items):
    groups = {}
    for item in items:
        if item["eligible"] and item["complete"] and item["document_type"] == "bank_statement":
            groups.setdefault(item["account_key"], set()).add(item["statement_month"])
    wanted = {
        key: set(sorted(months, reverse=True)[:DEFAULT_STATEMENT_MONTHS])
        for key, months in groups.items()
    }
    picked = set()
    selected = []
    for item in items:
        identity = (item["account_key"], item["statement_month"])
        if (
            item["eligible"]
            and item["statement_month"] in wanted.get(item["account_key"], set())
            and identity not in picked
        ):
            selected.append(
                {key: item[key] for key in ("item_id", "document_type", "statement_month")}
            )
            picked.add(identity)
    return selected


async def _manifest(db, profile, *, lock=False):
    # Profile serialization also covers creating a manifest before an application exists.
    await db.execute(
        select(ApplicationProfile)
        .where(ApplicationProfile.id == profile.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    manifest = await db.scalar(
        select(QuidityDocumentManifest)
        .where(
            QuidityDocumentManifest.profile_id == profile.id,
            QuidityDocumentManifest.environment == quidity_client.environment(),
        )
        .with_for_update()
        if lock
        else select(QuidityDocumentManifest).where(
            QuidityDocumentManifest.profile_id == profile.id,
            QuidityDocumentManifest.environment == quidity_client.environment(),
        )
    )
    if manifest is None:
        manifest = QuidityDocumentManifest(
            profile_id=profile.id,
            environment=quidity_client.environment(),
            selection={"mode": "automatic"},
            revision=0,
        )
        db.add(manifest)
        await db.flush()
    return manifest


async def inventory(db, profile, *, lock=False):
    manifest = await _manifest(db, profile, lock=lock)
    items, files, analyses = await discover(db, profile)
    digest = hashlib.sha256(
        json.dumps(
            [
                {
                    key: item.get(key)
                    for key in (
                        "item_id",
                        "content_version",
                        "document_type",
                        "statement_month",
                        "account_key",
                        "account_last_four",
                        "recognized_months",
                        "complete",
                        "eligible",
                        "issues",
                    )
                }
                for item in items
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    if manifest.inventory_hash != digest:
        manifest.inventory_hash, manifest.revision = digest, manifest.revision + 1
    manifest.checked_at = datetime.now(UTC)
    return manifest, items, files, analyses


def _selection(manifest, items):
    saved = manifest.selection or {}
    return saved.get("items", []) if saved.get("mode") == "manual" else default_selection(items)


async def _transfers(db, submission):
    return (
        list(
            await db.scalars(
                select(QuidityDocumentTransfer)
                .where(QuidityDocumentTransfer.submission_id == submission.id)
                .order_by(
                    QuidityDocumentTransfer.created_at.desc(), QuidityDocumentTransfer.id.desc()
                )
            )
        )
        if submission
        else []
    )


async def target_matches(db, profile, submission):
    """Documents must belong to the business the immutable vendor request names."""
    if not submission or not submission.reference_id:
        return False
    from app.services import quidity_prefill, quidity_submissions
    from app.services.financial_tax_earnings import entities_match

    try:
        encrypted = await db.scalar(
            select(QuiditySubmission.encrypted_payload).where(QuiditySubmission.id == submission.id)
        )
        saved = await quidity_submissions.decrypt(profile.id, submission.id, encrypted)
        current = await quidity_prefill.derive(
            db,
            profile,
            await quidity_submissions.draft_for_profile(db, profile),
            canonical_only=True,
        )
        accepted = saved.get("business") or {}
        business = current.draft["business"]
        ein = re.sub(r"\D", "", str(business.get("tax_id") or ""))
        original = re.sub(r"\D", "", str(accepted.get("tax_id") or ""))
        return bool(
            len(ein) == 9
            and ein == original
            and entities_match(business.get("legal_name"), accepted.get("legal_name"))
        )
    except Exception:
        # Missing/ambiguous canonical identity or unavailable ciphertext cannot
        # authorize another business's attachments. No private values are logged.
        return False


def transfer_summary(row):
    return {
        "id": str(row.id),
        "file_id": str(row.file_id),
        "status": row.status,
        "attempts": row.attempts,
        "error": row.error,
        "request_id": row.request_id,
        "received_at": row.received_at.isoformat() if row.received_at else None,
        "first_queued_at": _iso_time(row.created_at),
        "receipt_confirmed": _receipt_confirmed(row),
        "document_type": row.document_type,
        "statement_month": row.statement_month,
        "account_key": row.account_key,
        "account_last_four": row.account_last_four,
    }


def _iso_time(value):
    if value is None:
        return None
    return (
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    ).isoformat()


def _receipt_confirmed(row):
    receipt = row.receipt or {}
    return bool(
        row.status == "received"
        and row.received_at
        and receipt.get("document_type") == row.document_type
        and receipt.get("size_bytes") == row.size_bytes
        and receipt.get("file_name")
        and receipt.get("received_at")
    )


def _matches_captured_source(item, row):
    return bool(
        row
        and all(
            item.get(key) == value
            for key, value in {
                "file_id": str(row.file_id),
                "content_version": row.source_stamp,
                "document_type": row.document_type,
                "statement_month": row.statement_month,
                "account_key": row.account_key,
                "account_last_four": row.account_last_four,
                "size_bytes": row.size_bytes,
            }.items()
        )
    )


async def submission_history(db, submission, transfers):
    rows = (
        list(
            await db.scalars(
                select(QuidityDocumentSendBatch)
                .where(QuidityDocumentSendBatch.submission_id == submission.id)
                .order_by(
                    QuidityDocumentSendBatch.queued_at.desc(), QuidityDocumentSendBatch.id.desc()
                )
            )
        )
        if submission
        else []
    )
    current = {str(row.id): row for row in transfers}
    grouped = set()
    batches = []
    for batch in rows:
        items = []
        for captured in batch.items:
            identifier = captured["transfer_id"]
            grouped.add(identifier)
            transfer = current.get(identifier)
            matches = _matches_captured_source(captured, transfer)
            items.append(
                {
                    **captured,
                    "matches_captured_source": matches,
                    "receipt_confirmed": matches and _receipt_confirmed(transfer),
                    "transfer": transfer_summary(transfer) if transfer else None,
                }
            )
        batches.append(
            {
                "id": str(batch.id),
                "authorized_at": _iso_time(batch.authorized_at),
                "queued_at": _iso_time(batch.queued_at),
                "actor_id": str(batch.actor_id) if batch.actor_id else None,
                "source": batch.source,
                "selection_revision": batch.selection_revision,
                "items": items,
            }
        )
    confirmed = [_iso_time(row.received_at) for row in transfers if _receipt_confirmed(row)]
    return {
        "batches": batches,
        "last_queued_at": _iso_time(rows[0].queued_at) if rows else None,
        "last_received_at": max(confirmed) if confirmed else None,
        "transfers": [transfer_summary(row) for row in transfers],
        "ungrouped_transfers": [
            transfer_summary(row) for row in transfers if str(row.id) not in grouped
        ],
    }


def _coverage(items, selected):
    groups = {}
    expected = expected_months()
    for item in items:
        if not item.get("account_key"):
            continue
        group = groups.setdefault(
            item["account_key"],
            {
                "account_key": item["account_key"],
                "account_last_four": item["account_last_four"],
                "expected_months": expected,
                "available_complete_months": [],
                "selected_months": [],
            },
        )
        if item["eligible"] and item["complete"]:
            group["available_complete_months"].append(item["statement_month"])
        if item["item_id"] in selected and item["complete"]:
            group["selected_months"].append(item["statement_month"])
    for group in groups.values():
        for key in ("available_complete_months", "selected_months"):
            group[key] = sorted(set(group[key]), reverse=True)
        group["missing_months"] = sorted(
            set(expected) - set(group["available_complete_months"]), reverse=True
        )
        group["stale"] = bool(group["missing_months"])
    return {
        "expected_months": expected,
        "accounts": list(groups.values()),
        "stale": any(group["stale"] for group in groups.values()),
        "default_month_count": DEFAULT_STATEMENT_MONTHS,
    }


async def state(db, profile, submission=None):
    manifest, items, _files, _analyses = await inventory(db, profile)
    transfers = await _transfers(db, submission)
    by_hash = {row.content_hash: row for row in transfers}
    selected = {item["item_id"] for item in _selection(manifest, items)}
    locked_ids = {
        opaque(profile.id, row.file_id, row.content_hash)
        for row in transfers
        if row.status in LOCKED
    }
    stale_selection = bool(selected - {item["item_id"] for item in items} - locked_ids)
    visible = []
    for item in items:
        row = by_hash.get(item["_hash"])
        locked = bool(row and row.status in LOCKED)
        matches = _matches_captured_source({**item, "size_bytes": item["_file"].size_bytes}, row)
        visible.append(
            {
                **{key: value for key, value in item.items() if not key.startswith("_")},
                "issue_messages": [ISSUES[code] for code in item["issues"]],
                "selected": item["item_id"] in selected or locked,
                "locked": locked,
                "matches_captured_source": matches,
                "receipt_confirmed": matches and _receipt_confirmed(row),
                "transfer": transfer_summary(row) if row else None,
            }
        )
    # Preserve receipts even when a source was replaced, removed, or deselected later.
    shown = {item["_hash"] for item in items}
    history = [
        transfer_summary(row)
        | {
            "file_id": str(row.file_id),
            "document_type": row.document_type,
            "statement_month": row.statement_month,
        }
        for row in transfers
        if row.content_hash not in shown
    ]
    snapshot = submission.provider_snapshot or {} if submission else {}
    received = snapshot.get("documents_received")
    target_valid = (
        await target_matches(db, profile, submission)
        if submission and submission.reference_id
        else False
    )
    return {
        **await submission_history(db, submission, transfers),
        "revision": manifest.revision,
        "mode": (manifest.selection or {}).get("mode", "automatic"),
        "selection_issue": "A previously selected source is no longer current. Review and save the selection again."
        if stale_selection
        else None,
        "items": visible,
        "history": history,
        "coverage": _coverage(items, selected),
        "internal_unique_files_count": len({item["_hash"] for item in items}),
        "provider_received_count": len(received) if isinstance(received, list) else None,
        "provider_documents_received": received if isinstance(received, list) else [],
        "provider_documents_outstanding": snapshot.get("documents_outstanding", []),
        "provider_refreshed_at": submission.provider_checked_at.isoformat()
        if submission and submission.provider_checked_at
        else None,
        "provider_last_checked_at": submission.provider_last_checked_at.isoformat()
        if submission and submission.provider_last_checked_at
        else None,
        "provider_refresh_error": submission.provider_refresh_error if submission else None,
        "target_matches": target_valid,
        "target_identity_issue": "The current business identity does not match the accepted Quidity application. Review the saved target before sending documents."
        if submission and submission.reference_id and not target_valid
        else None,
        "can_send": bool(
            submission
            and submission.status == "submitted"
            and submission.reference_id
            and submission.environment == quidity_client.environment()
            and target_valid
            and not stale_selection
            and any(
                item["selected"] and item["eligible"] and not item["locked"] for item in visible
            )
        ),
    }


async def save_selection(db, profile, payload):
    manifest, items, _files, _analyses = await inventory(db, profile, lock=True)
    if manifest.revision != payload.expected_revision:
        raise HTTPException(
            409, "Document sources changed. Refresh the manifest before saving your selection."
        )
    from app.services.quidity_submissions import latest

    submission = await latest(db, profile.id)
    locked = {
        row.content_hash: row for row in await _transfers(db, submission) if row.status in LOCKED
    }
    by_id = {item["item_id"]: item for item in items}
    chosen = []
    seen = set()
    for value in payload.items:
        item = by_id.get(value.item_id)
        if item is None or value.item_id in seen:
            raise HTTPException(
                409, "A selected document is no longer current. Refresh the manifest."
            )
        seen.add(value.item_id)
        if item["_hash"] in locked:
            continue  # Received and in-flight receipts remain immutable, even if omitted.
        if (
            not item["eligible"]
            or value.document_type != item["document_type"]
            or value.statement_month != item["statement_month"]
        ):
            raise HTTPException(
                422, "Select an eligible document with its recognized type and statement month."
            )
        chosen.append(value.model_dump())
    manifest.selection = {
        **(manifest.selection or {}),
        "mode": "manual",
        "items": chosen,
        "initial_pending": False,
    }
    manifest.revision += 1
    await db.flush()


async def queue_selected(
    db,
    profile,
    *,
    expected_revision=None,
    actor_id=None,
    source="staff_documents",
    authorized_at=None,
):
    from app.services.quidity_submissions import latest

    manifest, items, _files, _analyses = await inventory(db, profile, lock=True)
    if expected_revision is not None and manifest.revision != expected_revision:
        raise HTTPException(409, "Document selection or sources changed. Refresh before sending.")
    submission = await latest(db, profile.id)
    if not submission or submission.status != "submitted" or not submission.reference_id:
        raise HTTPException(
            409, "An accepted Quidity application is required before documents can be sent."
        )
    if submission.environment != quidity_client.environment():
        raise HTTPException(
            409, "Restore the saved application's Quidity environment before sending documents."
        )
    if not await target_matches(db, profile, submission):
        raise HTTPException(
            409,
            "The current business identity does not match the accepted Quidity application. Documents were not sent.",
        )
    previous = {row.content_hash: row for row in await _transfers(db, submission)}
    selected = {item["item_id"]: item for item in _selection(manifest, items)}
    locked_ids = {
        opaque(profile.id, row.file_id, row.content_hash)
        for row in previous.values()
        if row.status in LOCKED
    }
    if set(selected) - {item["item_id"] for item in items} - locked_ids:
        raise HTTPException(
            409,
            "A previously selected document is no longer current. Review and save the selection again.",
        )
    queued = []
    captured = []
    for item in items:
        choice = selected.get(item["item_id"])
        if not choice:
            continue
        if (
            not item["eligible"]
            or choice["document_type"] != item["document_type"]
            or choice.get("statement_month") != item["statement_month"]
        ):
            raise HTTPException(
                409, "A selected document's eligibility changed. Review the current manifest."
            )
        row = previous.get(item["_hash"])
        if row and row.status in LOCKED:
            continue
        file = item["_file"]
        if row is None:
            identifier = uuid4()
            row = QuidityDocumentTransfer(
                id=identifier,
                submission_id=submission.id,
                file_id=file.id,
                content_hash=file.content_hash,
                source_version_id=file.s3_version_id,
                source_stamp=item["content_version"],
                document_type=item["document_type"],
                statement_month=item["statement_month"],
                account_key=item["account_key"],
                account_last_four=item["account_last_four"],
                file_name=f"QC-{identifier}.{MIME_EXTENSIONS[file.content_type]}",
                content_type=file.content_type,
                size_bytes=file.size_bytes,
                attempts=0,
                receipt={},
            )
            db.add(row)
        else:
            # Only a definitive failed/unsent transfer can be rebound. Unknown,
            # in-flight and received outcomes are immutable and were skipped.
            row.file_id, row.source_version_id = file.id, file.s3_version_id
            row.source_stamp = item["content_version"]
            row.document_type, row.statement_month = item["document_type"], item["statement_month"]
            row.account_key, row.account_last_four = item["account_key"], item["account_last_four"]
            row.content_type, row.size_bytes = file.content_type, file.size_bytes
            row.file_name = f"QC-{row.id}.{MIME_EXTENSIONS[file.content_type]}"
        row.status, row.next_attempt_at, row.error, row.error_code = (
            "queued",
            datetime.now(UTC),
            None,
            None,
        )
        queued.append(row.id)
        captured.append(
            {
                "transfer_id": str(row.id),
                "file_id": str(file.id),
                "file_name": item["file_name"],
                "content_version": item["content_version"],
                "document_type": row.document_type,
                "statement_month": row.statement_month,
                "account_key": row.account_key,
                "account_last_four": row.account_last_four,
                "size_bytes": row.size_bytes,
            }
        )
    if captured:
        queued_at = datetime.now(UTC)
        db.add(
            QuidityDocumentSendBatch(
                submission_id=submission.id,
                actor_id=actor_id,
                source=source,
                selection_revision=manifest.revision,
                authorized_at=authorized_at or queued_at,
                queued_at=queued_at,
                items=captured,
            )
        )
    await db.flush()
    return queued


async def bind_initial(db, profile, submission, *, file_ids=None):
    """Authorize only files already present at this new application's capture."""
    manifest = await _manifest(db, profile, lock=True)
    if file_ids is None:
        files = await financial_workspace.source_files_for_profile(db, profile)
        file_ids = [str(file.id) for file in files]
    manifest.selection = {
        **(manifest.selection or {}),
        "initial_submission_id": str(submission.id),
        "initial_file_ids": [str(file_id) for file_id in file_ids],
        "initial_pending": bool(file_ids),
    }
    await db.flush()


async def process_initial(submission_id):
    """Wait for bound analyses; never discover new uploads on historical applications."""
    async with SessionLocal() as db:
        submission = await db.get(QuiditySubmission, submission_id)
        if not submission or submission.status != "submitted" or not submission.reference_id:
            return []
        profile = await db.get(ApplicationProfile, submission.profile_id)
        manifest, items, files, analyses = await inventory(db, profile, lock=True)
        saved = manifest.selection or {}
        if not saved.get("initial_pending") or saved.get("initial_submission_id") != str(
            submission.id
        ):
            return []
        bound = set(saved.get("initial_file_ids", []))
        pending = [
            file
            for file in files
            if str(file.id) in bound
            and getattr(analyses.get(file.id), "status", None) not in TERMINAL_ANALYSIS
        ]
        if pending:
            await db.commit()
            return []
        bounded_items = [item for item in items if item["file_id"] in bound]
        selected = (
            [
                choice
                for choice in saved.get("items", [])
                if choice["item_id"] in {item["item_id"] for item in bounded_items}
            ]
            if saved.get("mode") == "manual"
            else default_selection(bounded_items)
        )
        # Freeze the initial selection. Later portal arrivals are suggestions for
        # the staff picker only; they never silently expand this authorization.
        manifest.selection = {
            **saved,
            "mode": "manual",
            "items": selected,
            "initial_pending": False,
        }
        manifest.revision += 1
        from uuid import UUID

        consent = submission.consent or {}
        actor_id = UUID(consent["actor_id"]) if consent.get("actor_id") else None
        authorized_at = (
            _received_at(consent["authorized_at"]) if consent.get("authorized_at") else None
        )
        queued = await queue_selected(
            db,
            profile,
            actor_id=actor_id,
            source="initial_application",
            authorized_at=authorized_at,
        )
        await db.commit()
        return queued


def _read_source(file):
    from app.routers.buckets import _bucket_storage_config, _s3_client

    bucket, _, _ = _bucket_storage_config()
    request = {"Bucket": bucket, "Key": file.s3_key}
    if file.s3_version_id:
        request["VersionId"] = file.s3_version_id
    result = _s3_client().get_object(**request)
    stream = result["Body"]
    try:
        return stream.read(MAX_DOCUMENT_BYTES + 1)
    finally:
        stream.close()


def valid_bytes(content, mime):
    return {
        "application/pdf": content.startswith(b"%PDF-"),
        "image/png": content.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": content.startswith(b"\xff\xd8\xff"),
        "image/tiff": content.startswith((b"II*\x00", b"MM\x00*")),
    }.get(mime, False)


def _received_at(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=UTC)
    except (ValueError, TypeError, AttributeError):
        return datetime.now(UTC)


async def _record_application(db, submission, data, observed_at, request_id=None):
    from app.services.quidity_submissions import safe_readiness

    values = {
        "provider_snapshot": data,
        "provider_status": data["status"],
        "readiness": safe_readiness(data),
        "provider_checked_at": observed_at,
        "provider_refresh_error": None,
    }
    if request_id:
        values["request_id"] = request_id
    await db.execute(
        update(QuiditySubmission)
        .where(
            QuiditySubmission.id == submission.id,
            or_(
                QuiditySubmission.provider_checked_at.is_(None),
                QuiditySubmission.provider_checked_at <= observed_at,
            ),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(
        submission,
        [
            "provider_snapshot",
            "provider_status",
            "readiness",
            "provider_checked_at",
            "provider_refresh_error",
            "request_id",
        ],
    )


def _matches_receipt(row, receipt):
    return bool(
        receipt.get("file_name") == row.file_name
        and receipt.get("size_bytes") == row.size_bytes
        and receipt.get("document_type") == row.document_type
        and ("statement_month" not in receipt or receipt["statement_month"] == row.statement_month)
    )


async def begin_refresh(db, profile):
    """The router commits this read-attempt marker before the provider request."""
    from app.services import quidity_delivery
    from app.services.quidity_submissions import latest

    submission = await latest(db, profile.id)
    if not submission or not submission.reference_id:
        return None
    attempt_id = uuid4()
    await quidity_delivery.record(
        db,
        submission,
        attempt_id=attempt_id,
        operation="get_application",
        event_type="started",
        outcome="started",
    )
    return attempt_id


async def refresh_provider(db, profile, *, attempt_id=None):
    """Only a read of the existing reference; no data correction or app recreation."""
    from app.services import quidity_delivery
    from app.services.quidity_submissions import latest

    submission = await latest(db, profile.id)
    if not submission or not submission.reference_id:
        return
    if attempt_id is None:
        attempt_id = await begin_refresh(db, profile)
    observed_at = datetime.now(UTC)
    try:
        result = await quidity_client.get_application(
            submission.reference_id,
            submission.environment,
            expected_external_reference=submission.external_reference_id,
        )
    except quidity_client.QuidityError as error:
        message = quidity_client.ERROR_MESSAGES.get(
            error.code,
            "Quidity status could not be refreshed. The last confirmed snapshot is retained.",
        )
        await db.execute(
            update(QuiditySubmission)
            .where(
                QuiditySubmission.id == submission.id,
                or_(
                    QuiditySubmission.provider_last_checked_at.is_(None),
                    QuiditySubmission.provider_last_checked_at <= observed_at,
                ),
                or_(
                    QuiditySubmission.provider_checked_at.is_(None),
                    QuiditySubmission.provider_checked_at <= observed_at,
                ),
            )
            .values(provider_last_checked_at=observed_at, provider_refresh_error=message)
            .execution_options(synchronize_session=False)
        )
        await db.refresh(submission, ["provider_last_checked_at", "provider_refresh_error"])
        observation = getattr(error, "observation", None)
        await quidity_delivery.record(
            db,
            submission,
            attempt_id=attempt_id,
            operation="get_application",
            event_type="finished",
            outcome="rejected"
            if observation and observation.get("response_received")
            else "not_sent",
            observation=observation,
            reason=error.code,
        )
        return
    data = result["data"]
    await _record_application(db, submission, data, observed_at, result.get("request_id"))
    await db.execute(
        update(QuiditySubmission)
        .where(
            QuiditySubmission.id == submission.id,
            or_(
                QuiditySubmission.provider_last_checked_at.is_(None),
                QuiditySubmission.provider_last_checked_at <= observed_at,
            ),
        )
        .values(provider_last_checked_at=observed_at)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(submission, ["provider_last_checked_at"])
    for row in await _transfers(db, submission):
        if row.status != "uncertain":
            continue
        matches = [
            receipt
            for receipt in data.get("documents_received", [])
            if _matches_receipt(row, receipt)
        ]
        if len(matches) == 1:
            row.status, row.receipt = "received", matches[0]
            row.received_at = _received_at(matches[0].get("received_at"))
            row.error, row.error_code = None, None
    await quidity_delivery.record(
        db,
        submission,
        attempt_id=attempt_id,
        operation="get_application",
        event_type="finished",
        outcome="checked",
        observation=result.get("observation"),
    )
    await db.flush()


async def dispatch(transfer_id):
    """Claim once. An expired sending lease is uncertain, never an upload retry."""
    from app.services import quidity_delivery

    now = datetime.now(UTC)
    async with SessionLocal() as db:
        token = uuid4()
        submission_id = await db.scalar(
            update(QuidityDocumentTransfer)
            .where(
                QuidityDocumentTransfer.id == transfer_id,
                QuidityDocumentTransfer.status.in_(["queued", "retry_pending"]),
                QuidityDocumentTransfer.next_attempt_at <= now,
            )
            .values(
                status="sending",
                claim_token=token,
                claimed_at=now,
                attempts=QuidityDocumentTransfer.attempts + 1,
            )
            .returning(QuidityDocumentTransfer.submission_id)
        )
        if submission_id is None:
            return
        transfer = await db.get(QuidityDocumentTransfer, transfer_id)
        submission = await db.get(QuiditySubmission, submission_id)
        attempt_number = transfer.attempts
        await quidity_delivery.record(
            db,
            submission,
            attempt_id=token,
            operation="upload_document",
            event_type="started",
            outcome="started",
            attempt_number=attempt_number,
            transfer=transfer,
            occurred_at=now,
        )
        await db.commit()
    result, failure, uncertain = None, None, False
    try:
        async with SessionLocal() as db:
            row = await db.get(QuidityDocumentTransfer, transfer_id)
            submission = await db.get(QuiditySubmission, submission_id)
            profile = await db.get(ApplicationProfile, submission.profile_id)
            items, _files, _analyses = await discover(db, profile)
            item = next(
                (
                    item
                    for item in items
                    if item["file_id"] == str(row.file_id) and item["_hash"] == row.content_hash
                ),
                None,
            )
            if (
                not item
                or not item["eligible"]
                or item["document_type"] != row.document_type
                or item["statement_month"] != row.statement_month
                or item["_file"].s3_version_id != row.source_version_id
                or item["content_version"] != row.source_stamp
                or submission.status != "submitted"
                or not submission.reference_id
            ):
                raise quidity_client.QuidityError("source_changed")
            try:
                content = await asyncio.to_thread(_read_source, item["_file"])
            except Exception:
                raise quidity_client.QuidityError("document_unavailable", retryable=True) from None
            if (
                len(content) != row.size_bytes
                or len(content) > MAX_DOCUMENT_BYTES
                or hashlib.sha256(content).hexdigest() != row.content_hash
                or not valid_bytes(content, row.content_type)
            ):
                raise quidity_client.QuidityError("source_changed")
        # Reopen a fresh session after storage I/O: stale ORM identities must
        # not authorize an upload after deletion, revocation or lease expiry.
        result = await _send_current(transfer_id, token, content)
    except quidity_client.QuidityError as error:
        failure, uncertain = error, error.ambiguous
    except Exception:
        # Unknown failures may happen after the provider accepted bytes. Never
        # print exception values or requeue an unconfirmed upload.
        failure, uncertain = quidity_client.QuidityError("upload_outcome_unknown"), True
    async with SessionLocal() as db:
        row = await db.scalar(
            select(QuidityDocumentTransfer)
            .where(
                QuidityDocumentTransfer.id == transfer_id,
            )
            .with_for_update()
        )
        if row is None:
            return
        observed = result.get("observation") if result else getattr(failure, "observation", None)
        submission = await db.get(QuiditySubmission, submission_id)
        if row.claim_token != token:
            # Normal success committed the receipt and terminal event inside
            # _send_current, then cleared its own lease. That is not a stale result.
            terminal = await quidity_delivery.finished(db, token)
            if result is not None and terminal is not None and terminal.outcome == "accepted":
                return
            await quidity_delivery.record(
                db,
                submission,
                attempt_id=token,
                operation="upload_document",
                event_type="finished",
                outcome="superseded",
                attempt_number=attempt_number,
                transfer=row,
                observation=observed,
                reason="worker_lease_expired",
            )
            await db.commit()
            return
        if result is not None:
            document = result["data"]["document"]
            row.status, row.receipt = "received", document
            row.received_at = _received_at(document.get("received_at"))
            row.request_id, row.error, row.error_code = result.get("request_id"), None, None
        else:
            retry = not uncertain and failure.retryable and row.attempts < 8
            row.status = "uncertain" if uncertain else "retry_pending" if retry else "failed"
            row.error_code, row.request_id = failure.code, failure.request_id
            row.error = (
                "Quidity may have received this document. Refresh to reconcile its receipt; it will not be resent automatically."
                if uncertain
                else "The current document bytes or eligibility changed. Review the source before sending."
                if failure.code == "source_changed"
                else quidity_client.ERROR_MESSAGES.get(
                    failure.code, "This document could not be sent. Review it before retrying."
                )
            )
            row.next_attempt_at = (
                datetime.now(UTC)
                + timedelta(seconds=max(failure.retry_after, min(3600, 15 * 2**row.attempts)))
                if retry
                else None
            )
        outcome = (
            "accepted"
            if result is not None
            else "uncertain"
            if uncertain
            else "retry_scheduled"
            if row.status == "retry_pending"
            else "rejected"
            if observed and observed.get("response_received")
            else "not_sent"
        )
        await quidity_delivery.record(
            db,
            submission,
            attempt_id=token,
            operation="upload_document",
            event_type="finished",
            outcome=outcome,
            attempt_number=attempt_number,
            transfer=row,
            observation=observed,
            reason=failure.code if failure else None,
        )
        row.claim_token, row.claimed_at = None, None
        await db.commit()


async def _send_current(transfer_id, token, content):
    from app.services import quidity_delivery
    from app.services.document_version_selection import lock_document_roots

    async with SessionLocal() as db:
        row = await db.get(QuidityDocumentTransfer, transfer_id)
        if row is None:
            raise quidity_client.QuidityError("source_changed")
        file = await db.get(BucketFile, row.file_id)
        if file is None:
            raise quidity_client.QuidityError("source_changed")
        await lock_document_roots(db, [file])
        await db.refresh(file)
        submission = await db.get(QuiditySubmission, row.submission_id)
        profile = await db.scalar(
            select(ApplicationProfile)
            .where(ApplicationProfile.id == submission.profile_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = await db.scalar(
            select(QuidityDocumentTransfer)
            .where(
                QuidityDocumentTransfer.id == transfer_id,
                QuidityDocumentTransfer.status == "sending",
                QuidityDocumentTransfer.claim_token == token,
                QuidityDocumentTransfer.claimed_at >= datetime.now(UTC) - timedelta(minutes=5),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise quidity_client.QuidityError("source_changed")
        items, _files, _analyses = await discover(db, profile)
        item = next((item for item in items if item["file_id"] == str(row.file_id)), None)
        if (
            not item
            or not item["eligible"]
            or item["_hash"] != row.content_hash
            or item["content_version"] != row.source_stamp
            or item["_file"].s3_version_id != row.source_version_id
            or item["document_type"] != row.document_type
            or item["statement_month"] != row.statement_month
            or submission.status != "submitted"
            or not submission.reference_id
        ):
            raise quidity_client.QuidityError("source_changed")
        if not await target_matches(db, profile, submission):
            raise quidity_client.QuidityError("source_changed")
        # The claim was committed before storage access; exact sources and the
        # active claim are checked again immediately before the provider write.
        result = await quidity_client.upload_document(
            submission.reference_id,
            submission.environment,
            expected_external_reference=submission.external_reference_id,
            content=content,
            file_name=row.file_name,
            content_type=row.content_type,
            document_type=row.document_type,
            statement_month=row.statement_month,
        )
        try:
            # Confirmation supersedes GETs that began while bytes were in flight.
            await _record_application(
                db,
                submission,
                result["data"]["application"],
                datetime.now(UTC),
                result.get("request_id"),
            )
            # Receipt, provider observation and terminal event commit together.
            document = result["data"]["document"]
            row.status, row.receipt = "received", document
            row.received_at = _received_at(document.get("received_at"))
            row.request_id, row.error, row.error_code = result.get("request_id"), None, None
            await quidity_delivery.record(
                db,
                submission,
                attempt_id=token,
                operation="upload_document",
                event_type="finished",
                outcome="accepted",
                attempt_number=row.attempts,
                transfer=row,
                observation=result.get("observation"),
            )
            row.claim_token, row.claimed_at, row.next_attempt_at = None, None, None
            await db.commit()
        except Exception:
            # If persistence fails after HTTP acceptance, the outer finalizer
            # must retain the observed status without replaying these bytes.
            await db.rollback()
            raise quidity_client.QuidityError(
                "upload_outcome_unknown",
                request_id=result.get("request_id"),
                ambiguous=True,
                observation=result.get("observation"),
            ) from None
        return result


async def drain_pending(limit=10):
    from app.services import quidity_delivery

    now = datetime.now(UTC)
    async with SessionLocal() as db:
        expired = list(
            await db.scalars(
                select(QuidityDocumentTransfer)
                .where(
                    QuidityDocumentTransfer.status == "sending",
                    QuidityDocumentTransfer.claimed_at < now - timedelta(minutes=5),
                )
                .with_for_update(skip_locked=True)
            )
        )
        for row in expired:
            submission = await db.get(QuiditySubmission, row.submission_id)
            if row.claim_token:
                await quidity_delivery.record(
                    db,
                    submission,
                    attempt_id=row.claim_token,
                    operation="upload_document",
                    event_type="lease_expired",
                    outcome="uncertain",
                    attempt_number=row.attempts,
                    transfer=row,
                    reason="worker_lease_expired",
                )
            row.status, row.error_code = "uncertain", "upload_outcome_unknown"
            row.error = "The upload worker stopped before its receipt was confirmed. Refresh to reconcile; it will not be resent automatically."
            row.claim_token, row.claimed_at, row.next_attempt_at = None, None, None
        pending_initial = list(
            await db.scalars(
                select(QuidityDocumentManifest)
                .where(
                    QuidityDocumentManifest.selection["initial_pending"].as_boolean().is_(True),
                )
                .limit(limit)
            )
        )
        initial_ids = [
            (row.selection or {}).get("initial_submission_id") for row in pending_initial
        ]
        ids = list(
            await db.scalars(
                select(QuidityDocumentTransfer.id)
                .where(
                    QuidityDocumentTransfer.status.in_(["queued", "retry_pending"]),
                    QuidityDocumentTransfer.next_attempt_at <= now,
                )
                .order_by(QuidityDocumentTransfer.created_at)
                .limit(limit)
            )
        )
        await db.commit()
    from uuid import UUID

    for value in initial_ids:
        if value:
            ids.extend(await process_initial(UUID(value)))
    for identifier in dict.fromkeys(ids):
        await dispatch(identifier)
