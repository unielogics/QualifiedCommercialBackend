"""Staff-only connection health. Read persisted evidence, never call Plaid on a list read."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dealer_os.models import DealerBankConsent, DealerBusiness, DealerDocument, DealerPlaidItem
from app.dealer_os.services import plaid_cadence, plaid_client
from app.models.application_profile import (
    ApplicationBankConsent,
    ApplicationPlaidItem,
    ApplicationProfile,
    PlaidAssetReport,
)
from app.models.bucket import BucketFile
from app.schemas.operator_file import PlaidMonitoring
from app.services import plaid_policy


def _utc(value):
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def _evidence_dates(item, supplied):
    dates = [_utc(r.ingested_at) for r in supplied if r.ingested_at and r.archived and not r.has_error]
    if item.statement_at:
        dates.append(_utc(item.statement_at))
    return dates


def _products(item) -> tuple[set[str], set[str], set[str]]:
    policy = plaid_policy.from_owner(item)
    authorized = set(plaid_policy.products_for_consent(item.disclosure_version, item.product_scope)
                     if item.granted and not item.revoked_at else [])
    wanted = set(policy.selected_products) - set(item.plaid_unavailable_products or [])
    supported = set(item.plaid_products or [])
    return wanted, authorized, supported


def _summarize(items, reports, *, enabled: bool, now: datetime) -> PlaidMonitoring:
    # Reports are ordered newest first. Only credit a receipt to the connections
    # that supplied it. A later request or a failed attempt is never evidence.
    live = [item for item in items if item.status not in {"removed", "revoked"}]
    scheduled = []
    receipts = []
    states = set()
    latest = None
    for item in live:
        wanted, authorized, supported = _products(item)
        allowed = wanted & authorized & supported
        if not enabled or not wanted:
            states.add("error")
        elif ((item.update_mode_reason and item.update_mode_reason != "statements_unavailable")
              or not wanted.issubset(authorized) or not item.has_token
              or (item.plaid_products_checked_at and not wanted.issubset(supported))):
            states.add("reconnect")
        elif item.status != "active":
            states.add("error")
        elif not item.plaid_products_checked_at:
            states.add("pending")
        if not item.auto_refresh:
            states.add("paused")
        elif enabled and allowed and item.has_token and not (
            item.update_mode_reason == plaid_policy.NO_BANK_ACCOUNTS and "statements" not in allowed
        ):
            if item.next_refresh_at:
                due = _utc(item.next_refresh_at)
                scheduled.append(due)
                if due < now:
                    states.add("overdue")
            else:
                # The initial background task has not set a deadline yet.
                states.add("error" if now - _utc(item.created_at) > timedelta(hours=1) else "pending")
        supplied = [r for r in reports if str(item.id) in (r.source_item_ids or [])]
        dates = _evidence_dates(item, supplied)
        receipts.extend(dates)
        if "assets" in allowed:
            report = supplied[0] if supplied else None
            if report and (latest is None or report.created_at > latest.created_at):
                latest = report
            if not report or report.status in {"pending", "ready"}:
                requested = _utc(report.created_at if report else item.created_at)
                states.add("error" if now - requested > timedelta(days=1) else "pending")
            elif report.status != "ingested" or not report.ingested_at or not report.archived or report.has_error:
                states.add("error")
            elif item.auto_refresh and item.refresh_cadence and (
                plaid_cadence.next_activity(report.ingested_at, item.refresh_cadence)
                + timedelta(hours=1) < now
            ):
                # PDF receipts cannot stand in for stale transaction history.
                states.add("overdue")
        if item.statements_refresh_state in {"pending", "ready"}:
            states.add("pending")
        if not dates:
            states.add("error" if not supplied and now - _utc(item.created_at) > timedelta(days=1) else "pending")
        elif item.auto_refresh and max(dates) < now - timedelta(days=plaid_client.REFRESH_EVERY_DAYS + 1):
            states.add("overdue")
    if not live:
        states.add("disconnected")
    priority = ("disconnected", "reconnect", "error", "overdue", "paused", "pending")
    return PlaidMonitoring(
        status=next((s for s in priority if s in states), "active"),
        connection_count=len(live),
        auto_refresh_count=len(scheduled),
        last_evidence_at=max(receipts, default=None),
        next_refresh_at=min(scheduled, default=None),
        latest_report_status=(
            "ingest_error" if latest and latest.status == "ingested" and (
                not latest.archived or not latest.ingested_at or latest.has_error
            ) else latest.status if latest else None
        ),
    )


async def bulk_monitoring(
    db: AsyncSession, profiles: list[ApplicationProfile], dealer_ids: set[UUID],
) -> dict[tuple[str, UUID], PlaidMonitoring]:
    """Match bank_rows' authoritative owner, including dealer files awaiting handoff."""
    try:
        environment = plaid_client.environment()
    except plaid_client.PlaidUnavailable:
        return {}
    result = {}
    now = datetime.now(UTC)
    application_ids = {p.id for p in profiles if not p.dealer_id}
    dealer_ids = dealer_ids | {p.dealer_id for p in profiles if p.dealer_id}
    async for kind, owner_id, group, reports in bank_groups(db, application_ids, dealer_ids, environment):
        result[kind, owner_id] = _summarize(group, reports, enabled=plaid_client.enabled(), now=now)
    return result


async def bank_groups(
    db: AsyncSession, application_ids: set[UUID], dealer_ids: set[UUID], environment: str,
    *, include_retained: bool = False,
):
    """Share the same consent, current evidence and environment scope with the admin monitor."""
    for kind, ids in (("application", application_ids), ("dealer", dealer_ids)):
        if not ids:
            continue
        if kind == "dealer":
            item, owner, consent = DealerPlaidItem, DealerBusiness, DealerBankConsent
            foreign, grant_owner, report_owner = item.dealer_id, consent.dealer_id, PlaidAssetReport.dealer_id
            statement = select(func.max(DealerDocument.created_at)).where(
                DealerDocument.plaid_item_id == item.id,
                DealerDocument.dealer_id == foreign,
                DealerDocument.status == "extracted",
                DealerDocument.is_current_document_version.is_(True),
            )
        else:
            item, owner, consent = ApplicationPlaidItem, ApplicationProfile, ApplicationBankConsent
            foreign, grant_owner, report_owner = item.profile_id, consent.profile_id, PlaidAssetReport.profile_id
            statement = select(func.max(BucketFile.created_at)).where(
                BucketFile.application_plaid_item_id == item.id,
                BucketFile.bucket_id == owner.primary_bucket_id,
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
            )
        grant = (select(consent.id).where(grant_owner == foreign)
                 .order_by(consent.created_at.desc(), consent.id.desc()).limit(1).correlate(item))
        rows = (await db.execute(
            select(
                foreign.label("owner_id"), item.id, item.status, item.created_at, item.auto_refresh,
                item.institution_name, item.updated_at, item.last_pulled_at, item.last_webhook_at,
                item.next_refresh_at, item.update_mode_reason, item.statements_refresh_state,
                item.refresh_cadence if kind == "dealer" else literal(None).label("refresh_cadence"),
                item.next_activity_at if kind == "dealer" else literal(None).label("next_activity_at"),
                item.next_statement_at if kind == "dealer" else literal(None).label("next_statement_at"),
                item.plaid_products, item.plaid_products_checked_at, item.plaid_unavailable_products,
                item.encrypted_access_token.is_not(None).label("has_token"),
                owner.plaid_assets_enabled, owner.plaid_statements_enabled,
                consent.granted, consent.revoked_at, consent.disclosure_version, consent.product_scope,
                statement.correlate(item, owner).scalar_subquery().label("statement_at"),
            ).select_from(item).join(owner, owner.id == foreign)
            .outerjoin(consent, consent.id == grant.scalar_subquery())
            .where(foreign.in_(ids), item.environment == environment)
        )).all()
        items = defaultdict(list)
        for row in rows:
            items[row.owner_id].append(row)
        if not items:
            continue
        report = PlaidAssetReport
        reports = defaultdict(list)
        archived = report.document_id.is_not(None) | report.bucket_file_id.is_not(None)
        visible = report.removed_at.is_(None)
        if include_retained:
            # A provider disconnect can leave an ingested PDF in the local archive.
            visible |= archived & report.ingested_at.is_not(None) & report.error.is_(None)
        for row in (await db.execute(
            select(report_owner.label("owner_id"), report.source_item_ids, report.status,
                   report.created_at, report.updated_at, report.ingested_at, report.error.is_not(None).label("has_error"),
                   archived.label("archived"), report.removed_at)
            .where(report_owner.in_(items.keys()), report.environment == environment, visible)
            .order_by(report.created_at.desc(), report.id.desc())
        )).all():
            reports[row.owner_id].append(row)
        for owner_id, group in items.items():
            yield kind, owner_id, group, reports[owner_id]
