"""Plaid bank-evidence sync.

Assets is the primary machine-readable source and is normalized into the same
account, period, event, recurrence, and snapshot pipeline as uploaded evidence.
When the separately entitled Statements product is configured, its exact PDFs
are also fetched through the legacy statement-id-deduplicated path below.

Plaid-pulled documents extract IMMEDIATELY regardless of who connected the
bank: the content comes from the bank, not the uploader, so the dealer
pending_review quarantine deliberately does not apply.

Flushes; callers own the commit. refresh_due() is the scheduler entrypoint
and manages its own sessions (one per item — one bank's failure never poisons
the sweep).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import plaid_policy

from ..models import DealerBusiness, DealerDocument, DealerPlaidItem
from . import bank_consent, plaid_cadence, plaid_client
from .audit import log_action
from .extract import extract_document, store_document_bytes

logger = logging.getLogger(__name__)

# Bound per sweep tick so one giant backlog can't monopolize a worker.
MAX_ITEMS_PER_TICK = 20
# Bound per item per sync — first pulls can reach ~24 statements x N accounts.
MAX_STATEMENTS_PER_SYNC = 60


def _now() -> datetime:
    return datetime.now(UTC)


async def _bookkeep(
    db: AsyncSession, item_pk, *, error: str | None, retry_days: int,
    pulled: bool = False, retry_download: bool = False,
    product: str | None = None, activity_anchor: datetime | None = None,
) -> None:
    """Stamp the item's sync outcome in its OWN short transaction, immune to
    whatever state the sync loop left the session in."""
    await db.rollback()  # clear any in-flight state first
    item = (
        await db.execute(select(DealerPlaidItem).where(DealerPlaidItem.id == item_pk).with_for_update())
    ).scalar_one_or_none()
    if item is None or item.status in {"removed", "revoked"}:
        return
    if item.update_mode_reason == plaid_policy.NO_BANK_ACCOUNTS and "statements" not in plaid_policy.item_products(item):
        return
    if item.status == "error" and item.update_mode_reason:
        return
    if pulled:
        item.last_pulled_at = _now()
    if retry_download:
        item.statements_refresh_state = "ready"
    retry_at = _now() + timedelta(days=retry_days)
    if product == "assets":
        item.next_activity_at = (
            plaid_cadence.next_activity(activity_anchor, item.refresh_cadence)
            if activity_anchor else retry_at
        )
        if plaid_cadence.utc(item.next_activity_at) <= _now():
            # An older in-flight report is still handled by the recovery job.
            item.next_activity_at = _now() + timedelta(days=1)
        plaid_cadence.update_deadline(item)
    elif product == "statements":
        item.next_statement_at = retry_at
        plaid_cadence.update_deadline(item)
    else:
        item.next_refresh_at = retry_at
    item.status = "error" if error else "active"
    if error or not item.update_mode_reason:
        item.error = (error or None) and error[:500]
    await log_action(
        db,
        item.dealer_id,
        None,
        "plaid.sync",
        "plaid_item",
        entity_id=item.id,
        after={
            "status": item.status, "error": item.error, "product": product,
            "next_refresh_at": item.next_refresh_at, "refresh_cadence": item.refresh_cadence,
        },
    )
    await db.commit()


async def sync_item(
    db: AsyncSession,
    item: DealerPlaidItem,
    *,
    scheduled: bool = False,
    automatic: bool = False,
) -> dict:
    """Refresh configured bank evidence for one connected bank.

    Each statement is COMMITTED individually — one bad PDF (or a unique-index
    race with a concurrent sync) never discards the others' work or poisons
    the session, and extract_document's internal failure rollback can only
    affect the statement being processed. Returns {pulled, skipped, failed}.
    The activity interval and the statement PDF interval are independent.
    The next sweep only processes products that are due and still authorized.
    """
    if item.status in {"removed", "revoked"} or item.environment != plaid_client.environment():
        return {"pulled": 0, "skipped": 0, "failed": 0}
    item_pk = item.id
    dealer_id = item.dealer_id
    item_label = item.item_id[:12]

    policy, owner = await plaid_policy.for_item(db, item)
    if owner is None:
        return {"pulled": 0, "skipped": 0, "failed": 0}
    try:
        policy.validate()
    except (plaid_policy.InvalidPlaidPolicy, plaid_policy.PlaidProductUnavailable) as exc:
        await _bookkeep(db, item_pk, error=str(exc), retry_days=1)
        return {"pulled": 0, "skipped": 0, "failed": 1}
    grant = await bank_consent.state(db, dealer_id)
    consented = plaid_policy.products_for_consent(grant.version, grant.product_scope) if grant.granted else []
    if not set(consented).intersection(policy.selected_products):
        item.next_activity_at = item.next_statement_at = None
        item.next_refresh_at = None
        await db.flush()
        return {"pulled": 0, "skipped": 1, "failed": 0}

    if item.plaid_products_checked_at is None:
        try:
            await plaid_policy.reconcile_item(db, item)
        except plaid_client.PlaidUnavailable as exc:
            await _bookkeep(db, item_pk, error=str(exc), retry_days=1)
            return {"pulled": 0, "skipped": 0, "failed": 1}
    if (
        item.status == "error"
        and item.update_mode_reason
        and item.update_mode_reason not in plaid_policy.PRODUCT_UPDATE_REASONS
    ):
        item.next_refresh_at = None
        return {"pulled": 0, "skipped": 1, "failed": 0}
    policy = plaid_policy.refresh_policy(item, policy, consented)
    now = _now()
    if item.refresh_cadence not in (None, "monthly") and not grant.monitoring_authorized:
        plaid_cadence.change_cadence(item, "monthly", now)
    if not policy.assets_enabled:
        item.next_activity_at = None
    if not policy.statements_enabled:
        item.next_statement_at = None
    if not policy.assets_enabled and not policy.statements_enabled:
        # Await consent or use the fallback without scheduling a provider call.
        item.next_refresh_at = None
        await db.flush()
        skipped = int(item.update_mode_reason in plaid_policy.PRODUCT_UPDATE_REASONS)
        return {"pulled": 0, "skipped": skipped, "failed": 0}
    asset_pulled = asset_skipped = asset_failed = 0

    statements_collectible = policy.statements_enabled and (
        not scheduled or item.next_statement_at is None
        or plaid_cadence.utc(item.next_statement_at) <= now
    )
    activity_due = policy.assets_enabled and (
        not scheduled or item.next_activity_at is None or plaid_cadence.utc(item.next_activity_at) <= now
    )
    if not activity_due and not statements_collectible:
        plaid_cadence.update_deadline(item)
        return {"pulled": 0, "skipped": 1, "failed": 0}
    if activity_due:
        from . import plaid_assets

        # If this process exits after ordering, the statement request is
        # still due. Report recovery does not advance the PDF deadline.
        if statements_collectible and not item.next_statement_at:
            item.next_statement_at = now
        await db.commit()
        try:
            report, created = await plaid_assets.ensure_asset_report(
                db,
                dealer_id=dealer_id,
                trigger_id=item_pk,
                automatic=automatic,
            )
            await db.commit()
            if report.status in {"ready", "ingest_error"}:
                report = await plaid_assets.ingest_asset_report(db, report.asset_report_id)
                await db.commit()
            report_status = report.status
        except Exception as exc:
            logger.exception(
                "dealer-os plaid: asset report refresh failed for item %s", item_label
            )
            asset_failed = 1
            await _bookkeep(db, item_pk, error=str(exc), retry_days=1, product="assets")
        else:
            asset_pulled = int(created)
            asset_skipped = 0 if created else 1
            asset_failed = int(report_status in {"error", "ingest_error"})
            anchor = getattr(report, "ingested_at", None) or getattr(report, "created_at", None) or now
            await _bookkeep(
                db, item_pk, error=report.error if report_status == "error" else None,
                retry_days=1, product="assets", activity_anchor=anchor,
            )
        if not statements_collectible:
            return {"pulled": asset_pulled, "skipped": asset_skipped, "failed": asset_failed}
        if (
            item.status in {"revoked", "removed"} or (item.status == "error" and item.update_mode_reason)
            or (automatic and not item.auto_refresh)
        ):
            return {"pulled": asset_pulled, "skipped": asset_skipped + 1, "failed": asset_failed}

    token = plaid_client.decrypt_token(item.encrypted_access_token)
    if not token:
        await _bookkeep(
            db, item_pk,
            error="Stored bank credentials could not be read — reconnect the bank.",
            retry_days=1, product="statements",
        )
        return {"pulled": 0, "skipped": 0, "failed": 1}

    if scheduled and item.statements_refresh_state != "ready":
        # A fast completion webhook can arrive during the provider request.
        # Persist pending first so a later response cannot overwrite "ready".
        item.statements_refresh_state = "pending"
        item.statements_refresh_requested_at = _now()
        item.next_statement_at = _now() + timedelta(days=1)
        plaid_cadence.update_deadline(item)
        await db.commit()
        try:
            await plaid_client.statements_refresh(token, through=item.statements_through)
        except plaid_client.PlaidUnavailable as exc:
            await _bookkeep(db, item_pk, error=str(exc), retry_days=1, product="statements")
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
    except plaid_client.PlaidUnavailable as exc:
        await _bookkeep(db, item_pk, error=str(exc), retry_days=1, product="statements")
        return {"pulled": 0, "skipped": 0, "failed": 1}
    item.statements_refresh_state = None
    item.statements_refresh_requested_at = None

    institution = listing.get("institution_name")
    if institution and not item.institution_name:
        item.institution_name = str(institution)[:160]
    if not item.accounts_label:
        try:
            accts = await plaid_client.accounts_get(token)
            parts = [
                " ".join(x for x in (a.get("name"), "··" + a["mask"] if a.get("mask") else None) if x)
                for a in accts
                if a.get("name") or a.get("mask")
            ]
            if parts:
                item.accounts_label = (" · ".join(parts))[:200]
        except plaid_client.PlaidUnavailable:
            pass  # label is cosmetic — never fail a sync over it
    await db.commit()
    label = item.institution_name or "Bank"

    existing = set(
        (
            await db.execute(
                select(DealerDocument.plaid_statement_id).where(
                    DealerDocument.dealer_id == dealer_id,
                    DealerDocument.plaid_statement_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )

    # Dedupe FIRST, cap the not-yet-ingested remainder — already-pulled
    # statements must never consume cap slots or the tail past the cap
    # would stay unreachable forever.
    fresh = [st for st in listing["statements"] if st["statement_id"] not in existing]
    skipped = len(listing["statements"]) - len(fresh)
    capped = fresh[:MAX_STATEMENTS_PER_SYNC]
    if len(fresh) > len(capped):
        logger.info(
            "dealer-os plaid: item %s capping sync at %d of %d new statements (rest next run)",
            item_label, len(capped), len(fresh),
        )

    pulled = failed = 0
    for st in capped:
        sid = st["statement_id"]
        try:
            raw = await plaid_client.statements_download(token, sid)
            if not raw:
                failed += 1
                continue
            period = (
                f"{st['year']}-{int(st['month']):02d}"
                if st.get("year") and st.get("month")
                else sid[:8]
            )
            acct = f" {st['account_name']}" if st.get("account_name") else ""
            doc = await store_document_bytes(
                db,
                dealer_id,
                raw,
                f"{label}{acct} statement {period}.pdf",
                "application/pdf",
                kind="statement",
                plaid_statement_id=sid,
                plaid_item_id=item_pk,
            )
            await extract_document(db, doc, raw)
            note = f"Pulled from Plaid · {label} · statement period {period}"
            if isinstance(doc.extracted, dict):
                notes = list(doc.extracted.get("notes") or [])
                doc.extracted = {**doc.extracted, "notes": ([note] + notes)[:50]}
            await db.commit()  # each statement durable on its own
            pulled += 1
        except Exception:
            logger.exception(
                "dealer-os plaid: statement %s failed for item %s", sid[:12], item_label
            )
            await db.rollback()  # reset for the next statement
            failed += 1

    # Link can complete before its first listing is populated. Recheck the
    # listing once without making another metered statement refresh request.
    first_empty = not scheduled and not listing["statements"]
    retry_download = bool(first_empty or failed or len(fresh) > len(capped))
    await _bookkeep(
        db, item_pk,
        error="Some bank evidence could not be collected. Review the connection." if failed or asset_failed else None,
        retry_days=1 if retry_download else plaid_client.REFRESH_EVERY_DAYS,
        product="statements",
        pulled=bool(pulled), retry_download=retry_download,
    )
    logger.info(
        "dealer-os plaid: item %s pulled=%d skipped=%d failed=%d",
        item_label, pulled, skipped, failed,
    )
    return {
        "pulled": pulled + asset_pulled,
        "skipped": skipped + asset_skipped,
        "failed": failed + asset_failed,
    }


def _available(now: datetime, *, automatic: bool):
    filters = [
        DealerPlaidItem.status.in_(("active", "error")),
        DealerPlaidItem.environment == plaid_client.environment(),
        DealerPlaidItem.encrypted_access_token.is_not(None),
        or_(DealerPlaidItem.sync_claim_until.is_(None), DealerPlaidItem.sync_claim_until <= now),
    ]
    if automatic:
        filters.extend([
            DealerPlaidItem.auto_refresh.is_(True),
            DealerPlaidItem.next_refresh_at <= now,
            DealerPlaidItem.dealer_id.in_(
                select(DealerBusiness.id).where(
                    DealerBusiness.archived_at.is_(None), DealerBusiness.is_training.is_(False)
                )
            ),
        ])
    return filters


async def run_item(db: AsyncSession, item_id: UUID, *, scheduled: bool, automatic: bool = False) -> bool:
    """Atomically claim one Item across commits, manual jobs and concurrent sweeps.

    A stopped worker's lease expires without advancing either collection clock.
    Compare the lease when releasing so an older worker cannot free a new claim.
    """
    now = _now()
    lease = now + timedelta(hours=2)
    claim = update(DealerPlaidItem).where(
        DealerPlaidItem.id == item_id, *_available(now, automatic=automatic)
    ).values(sync_claim_until=lease).returning(DealerPlaidItem.id)
    if await db.scalar(claim) is None:
        await db.rollback()
        return False
    await db.commit()
    try:
        item = await db.get(DealerPlaidItem, item_id, populate_existing=True)
        if item is None or (automatic and not item.auto_refresh):
            return False
        await sync_item(db, item, scheduled=scheduled, automatic=automatic)
        await db.commit()
        return True
    finally:
        await db.rollback()
        await db.execute(update(DealerPlaidItem).where(
            DealerPlaidItem.id == item_id, DealerPlaidItem.sync_claim_until == lease
        ).values(sync_claim_until=None))
        await db.commit()


async def refresh_due() -> dict:
    """One session and atomic claim per due Item. Never order for a paused bank."""
    from app.db import SessionLocal  # local import: scheduler runs at app scope

    if not plaid_client.enabled():
        return {"items": 0}
    async with SessionLocal() as db:
        due_ids = (
            (
                await db.execute(
                    select(DealerPlaidItem.id)
                    .where(*_available(_now(), automatic=True))
                    .order_by(DealerPlaidItem.next_refresh_at)
                    .limit(MAX_ITEMS_PER_TICK)
                )
            )
            .scalars()
            .all()
        )
    synced = 0
    for item_id in due_ids:
        try:
            async with SessionLocal() as db:
                synced += int(await run_item(db, item_id, scheduled=True, automatic=True))
        except Exception:
            logger.exception("dealer-os plaid: refresh failed for item %s", item_id)
    return {"items": synced}
