from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import boto3
from botocore.config import Config
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dealer_os.services import plaid_client
from app.models.application_profile import (
    ApplicationPlaidItem,
    ApplicationProfile,
    PlaidAssetReport,
)
from app.models.bucket import BucketFile, BucketFileAnalysis
from app.services import plaid_lifecycle, plaid_policy
from app.services.application_profiles import log_profile_action

logger = logging.getLogger(__name__)
MAX_STATEMENTS_PER_SYNC = 60
MAX_ITEMS_PER_TICK = 20


def _now() -> datetime:
    return datetime.now(UTC)


def _safe_filename(value: str) -> str:
    return (re.sub(r"[^A-Za-z0-9._ -]+", "_", value).strip(" .")[:180] or "statement.pdf")


def _s3_client():
    settings = get_settings()
    kwargs = {
        "region_name": settings.aws_region,
        "config": Config(signature_version="s3v4"),
    }
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
    return boto3.client("s3", **kwargs)


async def _put_pdf(key: str, raw: bytes) -> None:
    settings = get_settings()
    if not settings.s3_bucket or not settings.buckets_kms_key_id:
        raise RuntimeError("Evidence storage is not configured")
    await asyncio.to_thread(
        _s3_client().put_object,
        Bucket=settings.s3_bucket,
        Key=key,
        Body=raw,
        ContentType="application/pdf",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=settings.buckets_kms_key_id,
    )


async def bank_statement_slot(db: AsyncSession, bucket_id) -> Any:
    """The checklist row a bank statement satisfies on this file, or None.

    What an upload gets routed to after analysis (`reconcile_uploaded_file`),
    found here up front so a statement Plaid pulls lands on the same row the
    moment it is stored: the open "six months of bank statements" requirement
    first, else any open row whose name reads as bank statements. Closed and
    signature rows never qualify.
    """
    from app.models.bucket import BucketRequestedDocument
    from app.services.bucket_evidence import classifications_for_requested_doc

    rows = list(
        (
            await db.execute(
                select(BucketRequestedDocument)
                .where(
                    BucketRequestedDocument.bucket_id == bucket_id,
                    BucketRequestedDocument.requires_signature.is_(False),
                    BucketRequestedDocument.status.not_in(("closed", "not_applicable")),
                )
                .order_by(BucketRequestedDocument.created_at.asc())
            )
        ).scalars().all()
    )
    for row in rows:
        if row.requirement_key == "business_bank_statements_6_months":
            return row
    # A fallback row has to take several files: six statements on a one-file
    # row is what the upload router refuses, so it is not done here either.
    for row in rows:
        if row.allow_multiple_files and "bank_statement" in classifications_for_requested_doc(row.name, row.category):
            return row
    return None


def _month_facts(month: dict) -> dict:
    """One asset-report month in the words the statement reader uses, so the
    coverage, the cockpit and the AI read a Plaid month like a PDF month."""
    return {
        "month": month.get("month"),
        "statement_period": month.get("month"),
        "currency": month.get("currency"),
        "total_deposits_and_credits": month.get("total_deposits"),
        "number_of_deposits": month.get("number_of_deposits"),
        "total_withdrawals_and_debits": month.get("total_withdrawals"),
        "beginning_balance": month.get("beginning_balance"),
        "ending_balance": month.get("ending_balance"),
        "average_ledger_balance": month.get("average_ledger_balance"),
        "balance_days_observed": month.get("balance_days_observed"),
        "transaction_period_complete": month.get("transaction_period_complete"),
        "ending_balance_date": month.get("ending_balance_date"),
        "negative_balance_dates": month.get("negative_balance_dates"),
        "low_daily_balance": month.get("low_daily_balance"),
        "nsf_or_overdraft_count": month.get("nsf_count"),
        "returned_payment_count": month.get("returned_payment_count"),
        "qualifying_deposit_count": month.get("qualifying_deposit_count"),
        **{key: month[key] for key in ("eligible_deposits", "excluded_deposits", "unclassified_deposits",
                                      "identified_customer_receipts", "transfer_deposits", "loan_proceeds_deposits",
                                      "owner_contribution_deposits") if key in month},
    }


def asset_report_key_facts(account_rows: list[dict], observed_months: list[str]) -> dict:
    """The asset report's key facts, shaped like an analysed statement's.

    Before this the facts were bare month names, so the account counter and the
    cockpit dropped the report for lacking a bank and a last-four, and Evidence
    labelled it an upload. Each month row now carries the account's bank and
    digits and the month's figures; a single-account report also names them at
    the top the way a one-account statement does.
    """
    rows: list[dict] = []
    banks: list[str] = []
    masks: list[str] = []
    for entry in account_rows:
        account = entry.get("account") or {}
        bank = str(account.get("institution") or "").strip()
        mask = str(account.get("mask") or "").strip()
        if bank and bank not in banks:
            banks.append(bank)
        if mask and mask not in masks:
            masks.append(mask)
        for month in entry.get("months") or []:
            if not isinstance(month, dict):
                continue
            rows.append({**_month_facts(month), "bank": bank or None, "account_last4": mask or None, "account_name": account.get("name_hint")})
    facts: dict = {"months": rows or [{"month": month} for month in observed_months], "source": "plaid_assets"}
    if len(banks) == 1:
        facts["bank"] = banks[0]
    if len(masks) == 1:
        facts["account_last4"] = masks[0]
    return facts


async def attach_asset_analysis(
    db: AsyncSession, report: PlaidAssetReport, file: BucketFile, normalized: list[dict], pdf: bytes
) -> list[str]:
    """Use the same verified, per-account evidence for standalone and mirrored files."""
    from app.services import bucket_ai

    monthly_rows: list[dict] = []
    account_rows: list[dict] = []
    for account in normalized:
        months = [dict(month) for month in account.get("months") or []]
        monthly_rows.extend(months)
        account_rows.append({"account": account.get("account") or {}, "months": months})
    observed_months = sorted(
        {
            str(row.get("month"))
            for row in monthly_rows
            if re.fullmatch(r"\d{4}-\d{2}", str(row.get("month") or ""))
        }
    )
    slot = await bank_statement_slot(db, file.bucket_id)
    institutions = sorted({str((row.get("account") or {}).get("institution") or "").strip() for row in account_rows} - {""})
    file.content_hash = hashlib.sha256(pdf).hexdigest()
    file.extraction_status = "completed"
    file.source_kind = "plaid"
    file.source_detail = (" / ".join(institutions) or "Plaid Assets")[:200]
    if slot is not None:
        file.requested_document_id = slot.id
        slot.status = "uploaded"
    analysis = BucketFileAnalysis(
        bucket_file_id=file.id,
        bucket_id=file.bucket_id,
        content_hash=file.content_hash,
        analysis_version=bucket_ai.CURRENT_FILE_ANALYSIS_VERSION,
        provider="plaid",
        model="assets-json",
        status="completed",
        usability_status="usable",
        classification="bank_statement",
        confidence="high",
        summary=(
            f"Verified Plaid Asset Report covering {len(observed_months)} month(s) "
            f"across {len(account_rows)} account(s)."
        ),
        analysis={
            "source": "plaid_assets",
            "verified": True,
            "asset_report_id": report.asset_report_id,
            "key_facts": asset_report_key_facts(account_rows, observed_months),
            "accounts": account_rows,
        },
        analyzed_at=_now(),
    )
    db.add(analysis)
    report.bucket_file_id = file.id
    await db.flush()
    # Assets supply their own analysis. Replay the normal completed-analysis
    # path for all affected profiles without a second model or Plaid request.
    # Never discard the archive if a downstream projection is unavailable.
    try:
        async with db.begin_nested():
            await bucket_ai._reconcile_analysis_consumers(db, file=file, analysis=analysis)
    except Exception:  # noqa: BLE001
        logger.exception("Plaid analysis projection failed report=%s", report.id)
    return observed_months


async def ingest_asset_report(
    db: AsyncSession, asset_report_id: str
) -> PlaidAssetReport:
    """Retain a standalone Funding Asset Report PDF and normalized JSON."""
    report = (
        await db.execute(
            select(PlaidAssetReport)
            .where(PlaidAssetReport.asset_report_id == asset_report_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if report is None or report.profile_id is None:
        raise ValueError("Standalone Funding Asset Report not found")
    if report.ingested_at is not None:
        return report
    profile = await db.get(ApplicationProfile, report.profile_id)
    if profile is None or profile.primary_bucket_id is None:
        raise ValueError("Asset Report is not linked to an evidence bucket")
    policy, _owner = await plaid_policy.for_profile(db, profile)
    if not policy.assets_enabled:
        await plaid_lifecycle.remove_asset_report(db, report, strict=False)
        await db.flush()
        return report
    sources = await plaid_lifecycle.authorized_report_items(db, report)
    if not sources:
        return report
    from app.dealer_os.services.plaid_assets import retrieve_asset_report

    retrieved = await retrieve_asset_report(report, sources)
    if retrieved is None:
        return report
    payload, normalized, pdf = retrieved
    file_id = uuid4()
    filename = f"Plaid Asset Report {report.created_at:%Y-%m-%d}.pdf"
    prefix = get_settings().buckets_s3_prefix.strip("/")
    key = f"{prefix}/plaid-assets/{profile.primary_bucket_id}/{file_id}-{filename}"
    await _put_pdf(key, pdf)
    file = BucketFile(
        id=file_id,
        bucket_id=profile.primary_bucket_id,
        file_name=filename,
        s3_key=key,
        content_type="application/pdf",
        size_bytes=len(pdf),
        uploaded_by_name="Plaid Assets",
        status="uploaded",
        source_kind="plaid",
    )
    db.add(file)
    plaid_lifecycle.record_asset_delivery(report, sources, payload)
    observed_months = await attach_asset_analysis(db, report, file, normalized, pdf)
    await log_profile_action(
        db,
        profile,
        None,
        "plaid.asset_report.ingested",
        "Added verified Plaid Assets evidence to the application bucket",
        target_type="file",
        target_id=file.id,
        metadata={
            "asset_report_id": report.asset_report_id,
            "months": observed_months,
            "account_count": len(normalized),
        },
    )
    await db.flush()
    return report


async def ingest_asset_report_background(asset_report_id: str) -> bool:
    """One transaction per report. The webhook and recovery job may race."""
    from app.db import SessionLocal

    outstanding = select(PlaidAssetReport).where(
        PlaidAssetReport.asset_report_id == asset_report_id,
        PlaidAssetReport.environment == plaid_client.environment(),
        PlaidAssetReport.status.in_(("pending", "ready", "ingest_error")),
        PlaidAssetReport.ingested_at.is_(None),
        PlaidAssetReport.removed_at.is_(None),
        PlaidAssetReport.provider_removal_requested_at.is_(None),
    ).with_for_update(skip_locked=True)
    async with SessionLocal() as db:
        try:
            report = (await db.execute(outstanding)).scalar_one_or_none()
            if report is None:
                return False
            if report.dealer_id is not None:
                from app.dealer_os.services.plaid_assets import ingest_asset_report as ingest_dealer

                await ingest_dealer(db, asset_report_id)
            else:
                await ingest_asset_report(db, asset_report_id)
            ingested = report.ingested_at is not None
            if not ingested and report.status not in {"removed", "error"} and not report.provider_removal_requested_at:
                report.status = "error"
                report.error = "Review bank authorization and product settings before retrieving this report."
                report.updated_at = _now()
            if ingested and report.profile_id:
                from app.dealer_os.services import application_precall

                try:
                    async with db.begin_nested():
                        profile = await db.get(ApplicationProfile, report.profile_id)
                        if profile is not None:
                            await application_precall.on_progress(db, profile, commit=False)
                except Exception:  # noqa: BLE001
                    logger.exception("Plaid precall update failed report=%s", asset_report_id)
            await db.commit()
            return ingested
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            waiting = isinstance(exc, plaid_client.PlaidUnavailable) and exc.code == "PRODUCT_NOT_READY"
            if not waiting:
                logger.exception("Plaid Asset Report ingestion failed report=%s", asset_report_id)
            # A concurrent worker may already have completed or cancelled it.
            report = (await db.execute(outstanding)).scalar_one_or_none()
            if report is not None:
                if waiting and report.status == "pending":
                    if _now() - report.created_at >= timedelta(days=1):
                        report.status = "error"
                        report.error = "Plaid did not finish this report within a day."
                elif _now() - report.created_at >= timedelta(days=1):
                    report.status = "error"
                    report.error = "Could not save the Plaid report. Review bank access and evidence storage."
                else:
                    report.status = "ingest_error"
                    report.error = "Could not save the Plaid report. Retrieval will retry."
                report.updated_at = _now()
                await db.commit()
            return False


async def recover_asset_reports(*, limit: int = MAX_ITEMS_PER_TICK) -> int:
    """Recover missed callbacks or interrupted workers. Never order a new report."""
    from app.db import SessionLocal

    if not plaid_client.enabled() or not plaid_client.assets_enabled():
        return 0
    now = _now()
    async with SessionLocal() as db:
        ids = list((await db.execute(
            select(PlaidAssetReport.asset_report_id).where(
                PlaidAssetReport.environment == plaid_client.environment(),
                PlaidAssetReport.ingested_at.is_(None),
                PlaidAssetReport.removed_at.is_(None),
                PlaidAssetReport.provider_removal_requested_at.is_(None),
                PlaidAssetReport.encrypted_asset_report_token.is_not(None),
                or_(
                    and_(PlaidAssetReport.status.in_(("ready", "pending")),
                         PlaidAssetReport.updated_at <= now - timedelta(minutes=5)),
                    and_(PlaidAssetReport.status == "ingest_error",
                         PlaidAssetReport.updated_at <= now - timedelta(hours=1)),
                ),
            ).order_by(PlaidAssetReport.updated_at, PlaidAssetReport.id).limit(limit)
        )).scalars().all())
    count = 0
    for report_id in ids:
        try:
            count += int(await ingest_asset_report_background(report_id))
        except Exception:  # noqa: BLE001
            logger.exception("Plaid report recovery failed report=%s", report_id)
    return count


async def sync_item(
    db: AsyncSession,
    item: ApplicationPlaidItem,
    *,
    scheduled: bool = False,
) -> dict[str, int]:
    if item.status in {"removed", "revoked"} or item.environment != plaid_client.environment():
        return {"pulled": 0, "skipped": 0, "failed": 0}
    profile = await db.get(ApplicationProfile, item.profile_id)
    if profile is None or profile.primary_bucket_id is None:
        item.status = "error"
        item.error = "This application does not have an evidence bucket"
        await db.flush()
        return {"pulled": 0, "skipped": 0, "failed": 1}

    policy, owner = await plaid_policy.for_item(db, item)
    if owner is None:
        return {"pulled": 0, "skipped": 0, "failed": 0}
    try:
        policy.validate()
    except (plaid_policy.InvalidPlaidPolicy, plaid_policy.PlaidProductUnavailable) as exc:
        item.status = "error"
        item.error = str(exc)[:500]
        item.next_refresh_at = _now() + timedelta(days=1)
        await db.flush()
        return {"pulled": 0, "skipped": 0, "failed": 1}
    consented = await plaid_policy.consented_products(db, item)
    if not set(consented).intersection(policy.selected_products):
        item.next_refresh_at = None
        await db.flush()
        return {"pulled": 0, "skipped": 1, "failed": 0}
    if item.plaid_products_checked_at is None:
        try:
            await plaid_policy.reconcile_item(db, item)
        except plaid_client.PlaidUnavailable as exc:
            item.status = "error"
            item.error = str(exc)[:500]
            item.next_refresh_at = _now() + timedelta(days=1)
            await db.flush()
            return {"pulled": 0, "skipped": 0, "failed": 1}
    if (
        item.status == "error"
        and item.update_mode_reason
        and item.update_mode_reason not in plaid_policy.PRODUCT_UPDATE_REASONS
    ):
        item.next_refresh_at = None
        return {"pulled": 0, "skipped": 1, "failed": 0}
    policy = plaid_policy.refresh_policy(item, policy, consented)
    statements_collectible = policy.statements_enabled
    if not policy.assets_enabled and not statements_collectible:
        # Await consent or use the fallback without scheduling a provider call.
        item.next_refresh_at = None
        await db.flush()
        skipped = int(item.update_mode_reason in plaid_policy.PRODUCT_UPDATE_REASONS)
        return {"pulled": 0, "skipped": skipped, "failed": 0}
    asset_pulled = asset_skipped = asset_failed = 0

    if policy.assets_enabled:
        # Serialise the lookup and order across simultaneous first pulls from
        # several banks so they cannot order duplicate billable reports.
        await db.get(ApplicationProfile, profile.id, with_for_update=True)
        asset_items = list(
            (
                await db.execute(
                    select(ApplicationPlaidItem).where(
                        ApplicationPlaidItem.profile_id == profile.id,
                        or_(ApplicationPlaidItem.id == item.id, ApplicationPlaidItem.auto_refresh.is_(True)),
                        or_(
                            ApplicationPlaidItem.status == "active",
                            and_(
                                ApplicationPlaidItem.status == "error",
                                ApplicationPlaidItem.update_mode_reason.is_(None),
                                ApplicationPlaidItem.encrypted_access_token.is_not(None),
                            ),
                        ),
                        ApplicationPlaidItem.environment == plaid_client.environment(),
                    )
                )
            ).scalars().all()
        )
        asset_items = [
            asset_item
            for asset_item in asset_items
            if "assets" in plaid_policy.item_products(asset_item)
            and asset_item.update_mode_reason != plaid_policy.NO_BANK_ACCOUNTS
        ]
        for asset_item in asset_items:
            if asset_item.status == "error":
                asset_item.status = "active"
                asset_item.error = None
        latest = (
            await db.execute(
                select(PlaidAssetReport)
                .where(
                    PlaidAssetReport.profile_id == profile.id,
                    PlaidAssetReport.environment == plaid_client.environment(),
                    PlaidAssetReport.removed_at.is_(None),
                    or_(PlaidAssetReport.ingested_at.is_not(None), PlaidAssetReport.provider_removal_requested_at.is_(None)),
                )
                .order_by(PlaidAssetReport.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        source_ids = sorted(str(source.id) for source in asset_items)
        current = bool(
            latest is not None
            and sorted(latest.source_item_ids or []) == source_ids
            and (
                latest.status in {"pending", "ready", "ingest_error"}
                or (
                    latest.status in {"ingested", "error"}
                    and _now() - latest.created_at
                    < timedelta(days=plaid_client.REFRESH_EVERY_DAYS)
                )
            )
        )
        try:
            if not current:
                latest = await plaid_lifecycle.create_asset_report(
                    db,
                    items=asset_items,
                    profile_id=profile.id,
                    days_requested=210,
                )
            await db.commit()
        except plaid_client.PlaidUnavailable as exc:
            asset_failed = 1
            if not statements_collectible:
                item.status = "error"
                item.error = str(exc)[:500]
                item.next_refresh_at = _now() + timedelta(days=1)
                await db.flush()
                return {"pulled": 0, "skipped": 0, "failed": 1}
        else:
            asset_pulled = 0 if current else 1
            asset_skipped = 1 if current else 0
            asset_failed = int(latest.status in {"error", "ingest_error"})
            if not statements_collectible:
                # A request or cache hit isn't new evidence. Only successful
                # ingestion stamps last_pulled_at. Manual retries must not
                # keep pushing the next monthly refresh into the future.
                anchor = latest.created_at if current else _now()
                item.next_refresh_at = anchor + timedelta(days=plaid_client.REFRESH_EVERY_DAYS)
                await db.flush()
                return {"pulled": asset_pulled, "skipped": asset_skipped, "failed": asset_failed}

    token = plaid_client.decrypt_token(item.encrypted_access_token)
    if not token:
        item.status = "error"
        item.error = "Stored bank credentials could not be read; reconnect the bank"
        item.update_mode_reason = "item_login_required"
        item.next_refresh_at = None
        await db.flush()
        return {"pulled": 0, "skipped": 0, "failed": 1}
    if scheduled and item.statements_refresh_state != "ready":
        # A completion webhook may be delivered while the HTTP request is
        # still in flight. Never overwrite its ready state after the call.
        item.statements_refresh_state = "pending"
        item.statements_refresh_requested_at = _now()
        item.next_refresh_at = _now() + timedelta(days=1)
        await db.commit()
        try:
            await plaid_client.statements_refresh(token, through=item.statements_through)
        except plaid_client.PlaidUnavailable as exc:
            await db.refresh(item, with_for_update=True)
            if item.status not in {"removed", "revoked"} and item.statements_refresh_state == "pending":
                item.status = "error"
                item.error = str(exc)[:500]
                item.statements_refresh_state = "failed"
                await db.flush()
            return {
                "pulled": asset_pulled,
                "skipped": asset_skipped,
                "failed": asset_failed + 1,
            }
        return {
            "pulled": asset_pulled,
            "skipped": asset_skipped + 1,
            "failed": asset_failed,
        }

    try:
        listing = await plaid_client.statements_list(token)
        if listing.get("institution_name") and not item.institution_name:
            item.institution_name = str(listing["institution_name"])[:160]
    except plaid_client.PlaidUnavailable as exc:
        item.status = "error"
        item.error = str(exc)[:500]
        item.next_refresh_at = _now() + timedelta(days=1)
        await db.flush()
        return {"pulled": asset_pulled, "skipped": asset_skipped, "failed": asset_failed + 1}
    if not item.accounts_label:
        try:
            accounts = await plaid_client.accounts_get(token)
            labels = [
                " ".join(part for part in (account.get("name"), f"..{account['mask']}" if account.get("mask") else None) if part)
                for account in accounts
            ]
            item.accounts_label = (" | ".join(labels))[:200] or None
        except plaid_client.PlaidUnavailable:
            pass  # The display label is optional; retain downloaded statements.
    plaid_policy.record_statement_listing(item)

    existing = set(
        (
            await db.execute(
                select(BucketFile.plaid_statement_id).where(
                    BucketFile.application_plaid_item_id == item.id,
                    BucketFile.plaid_statement_id.is_not(None),
                )
            )
        ).scalars().all()
    )
    fresh = [row for row in listing.get("statements", []) if row["statement_id"] not in existing]
    skipped = len(listing.get("statements", [])) - len(fresh)
    pulled = failed = 0
    # Every statement Plaid pulls lands on the bank-statement checklist row the
    # way an upload does, so the requirement, the coverage and Evidence see it.
    # Held by id: the per-statement rollback below expires every loaded row,
    # and a stale ORM object would have poisoned every later statement.
    slot = await bank_statement_slot(db, profile.primary_bucket_id) if fresh else None
    slot_id = slot.id if slot is not None else None
    item_id = item.id
    for statement in fresh[:MAX_STATEMENTS_PER_SYNC]:
        try:
            raw = await plaid_client.statements_download(token, statement["statement_id"])
            if not raw:
                failed += 1
                continue
            period = (
                f"{int(statement['year']):04d}-{int(statement['month']):02d}"
                if statement.get("year") and statement.get("month")
                else None
            )
            account = f" {statement['account_name']}" if statement.get("account_name") else ""
            filename = _safe_filename(
                f"{item.institution_name or 'Bank'}{account} statement {period or statement['statement_id'][:8]}.pdf"
            )
            file_id = uuid4()
            prefix = get_settings().buckets_s3_prefix.strip("/")
            key = f"{prefix}/plaid/{profile.primary_bucket_id}/{file_id}-{filename}"
            await _put_pdf(key, raw)
            file = BucketFile(
                id=file_id,
                bucket_id=profile.primary_bucket_id,
                requested_document_id=slot_id,
                application_plaid_item_id=item.id,
                plaid_statement_id=statement["statement_id"],
                statement_period=period,
                file_name=filename,
                s3_key=key,
                content_type="application/pdf",
                size_bytes=len(raw),
                uploaded_by_name="Plaid",
                status="uploaded",
                source_kind="plaid",
                source_detail=(item.institution_name or "Plaid")[:200],
            )
            db.add(file)
            await db.flush()
            if slot_id is not None:
                # A room upload flips its row to "uploaded" the moment it is
                # stored; a statement Plaid pulled is treated the same.
                from app.models.bucket import BucketRequestedDocument

                requested = await db.get(BucketRequestedDocument, slot_id)
                if requested is not None and requested.status == "requested":
                    requested.status = "uploaded"
            from app.services.bucket_ai import enqueue_file_analysis

            await enqueue_file_analysis(db, file)
            await log_profile_action(
                db,
                profile,
                None,
                "plaid.statement_ingested",
                f"Added {filename} to application evidence",
                target_type="file",
                target_id=file.id,
                metadata={"period": period, "plaid_item_id": str(item.id)},
            )
            await db.commit()
            pulled += 1
        except Exception:  # noqa: BLE001
            logger.exception("application Plaid statement sync failed item=%s", item_id)
            await db.rollback()
            item = await db.get(ApplicationPlaidItem, item_id)
            profile = await db.get(ApplicationProfile, item.profile_id) if item else None
            failed += 1
            if item is None or profile is None or item.status in {"removed", "revoked"}:
                break
    item = await db.get(ApplicationPlaidItem, item_id, with_for_update=True)
    if item is not None and item.status not in {"removed", "revoked"} and not (
        item.status == "error" and item.update_mode_reason
    ):
        # Link may finish ahead of extraction. Retry the list once, without
        # placing a second paid refresh order or waiting a whole month.
        retry_list = failed or len(fresh) > MAX_STATEMENTS_PER_SYNC or (not scheduled and not listing.get("statements"))
        retry = bool(retry_list or asset_failed)
        item.status = "error" if failed or asset_failed else "active"
        if failed or asset_failed:
            item.error = "Some bank evidence could not be collected. Review the connection."
        elif not item.update_mode_reason:
            item.error = None
        if pulled:
            item.last_pulled_at = _now()
        if retry_list:
            item.statements_refresh_state = "ready"
        item.next_refresh_at = _now() + timedelta(days=1 if retry else plaid_client.REFRESH_EVERY_DAYS)
        await db.flush()
    return {
        "pulled": pulled + asset_pulled,
        "skipped": skipped + asset_skipped,
        "failed": failed + asset_failed,
    }


async def sync_item_background(item_id, scheduled: bool = False) -> None:
    from app.db import SessionLocal

    async with SessionLocal() as db:
        item = await db.get(ApplicationPlaidItem, item_id)
        if item is None:
            return
        await sync_item(db, item, scheduled=scheduled)
        profile = await db.get(ApplicationProfile, item.profile_id)
        if profile is not None:
            from app.dealer_os.services import application_precall

            await application_precall.on_progress(db, profile, commit=False)
        await db.commit()


async def refresh_due() -> dict[str, int]:
    """Refresh due non-Dealer application banks with one session per item."""
    from app.db import SessionLocal

    if not plaid_client.enabled():
        return {"items": 0}
    async with SessionLocal() as db:
        item_ids = list(
            (
                await db.execute(
                    select(ApplicationPlaidItem.id).where(
                        ApplicationPlaidItem.status.in_(("active", "error")),
                        ApplicationPlaidItem.environment == plaid_client.environment(),
                        ApplicationPlaidItem.auto_refresh.is_(True),
                        ApplicationPlaidItem.next_refresh_at.is_not(None),
                        ApplicationPlaidItem.next_refresh_at <= _now(),
                    ).order_by(ApplicationPlaidItem.next_refresh_at).limit(MAX_ITEMS_PER_TICK)
                )
            ).scalars().all()
        )
    synced = 0
    for item_id in item_ids:
        try:
            await sync_item_background(item_id, scheduled=True)
            synced += 1
        except Exception:  # noqa: BLE001
            logger.exception("application Plaid scheduled refresh failed item=%s", item_id)
    return {"items": synced}
