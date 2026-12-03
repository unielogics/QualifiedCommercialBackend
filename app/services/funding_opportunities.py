"""Saved-evidence funding signals; no approval, publication or financing writes.

Writers and workers lock profile then projection. A pending generation hides the
previous signal immediately. All arithmetic is local; evaluation runs inside a
rollback-only savepoint because legacy read helpers may seed workspace values.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.dealer_os.models import DealerBusiness
from app.enums import LoanStage
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.coverage_closing import CoverageClosing
from app.models.funding_opportunity import (
    STATES,
    FundingOpportunityEvaluation,
    FundingOpportunityState,
)
from app.models.loan import Loan
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake

log = logging.getLogger(__name__)
ALERT_QUIET = timedelta(days=28)
NEW_FOR = timedelta(days=7)
STALE_AFTER = timedelta(days=2)
RECOVERY_AFTER = timedelta(days=1)
ALERT_KIND = "funding.opportunity_improved"
_IntakeBucket = aliased(Bucket, name="funding_opportunity_intake_bucket")


def _utc(value):
    return value.replace(tzinfo=value.tzinfo or UTC) if value is not None else None


def _event_key(value):
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= 160 else f"sha256:{hashlib.sha256(value.encode()).hexdigest()}"


async def _lock_profile(db, profile_id, *, skip_locked=False):
    return (await db.execute(select(ApplicationProfile).where(ApplicationProfile.id == profile_id)
        .with_for_update(skip_locked=skip_locked).execution_options(populate_existing=True))).scalar_one_or_none()


async def _state(db, profile_id):
    return (await db.execute(select(FundingOpportunityState).where(FundingOpportunityState.profile_id == profile_id)
        .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def mark_dirty(db: AsyncSession, profile_id: UUID, *, reason: str, event_key: str | None = None):
    """Enqueue in the source transaction, without committing or external work."""
    if await _lock_profile(db, profile_id) is None:
        raise HTTPException(404, "Application file not found")
    row = await _state(db, profile_id)
    key = _event_key(event_key)
    if row is not None and key is not None and row.last_event_key == key:
        return row
    now = datetime.now(UTC)
    if row is None:
        row = FundingOpportunityState(profile_id=profile_id, revision=0,
            requested_generation=1, completed_generation=0, current_data={})
        db.add(row)
    else:
        row.requested_generation += 1
    row.state = "pending"
    row.requested_at = now
    row.pending_reason = str(reason)[:80]
    row.last_event_key = key
    row.retry_at = None
    row.failure_count = 0
    await db.flush()
    return row


async def advisory_mark_dirty(db: AsyncSession, profile_id: UUID, *, reason: str, event_key: str | None = None):
    """A projection problem must never reject the authoritative source save."""
    if not isinstance(db, AsyncSession):
        return None
    try:
        async with db.begin_nested():
            return await mark_dirty(db, profile_id, reason=reason, event_key=event_key)
    except Exception:  # noqa: BLE001
        log.exception("Funding opportunity enqueue failed profile=%s reason=%s", profile_id, reason)
        return None


async def current_policy_signature(db: AsyncSession) -> str:
    """One global dependency stamp; no file reads or policy materialization."""
    from app.models.ai_playbook import AIPlaybookTemplate as Playbook
    from app.models.funding_program import FundingProgramCatalog as Catalog
    from app.models.funding_program import FundingProgramCommercialTerms as Terms
    from app.models.funding_program import FundingProgramScope as Scope
    from app.services.financial_calculation_policy import CALCULATION_POLICY_VERSION
    from app.services.funding_opportunity_rules import RULES_VERSION

    statements = {
        "catalog": select(Catalog.id, Catalog.program_key, Catalog.status, Catalog.updated_at).order_by(Catalog.id),
        "scopes": select(Scope.id, Scope.program_id, Scope.vertical, Scope.scope_key, Scope.is_active, Scope.updated_at,
            Scope.intake_variants, Scope.intent_keys, Scope.naics_prefixes, Scope.excluded_naics_prefixes,
            Scope.industry_keys, Scope.required_fact_keys).order_by(Scope.id),
        "playbooks": select(Playbook.id, Playbook.funding_program_id, Playbook.owner_type, Playbook.version,
            Playbook.status, Playbook.is_active, Playbook.published_at, Playbook.created_at, Playbook.updated_at,
            Playbook.rules).where(Playbook.playbook_type == "loan_product", Playbook.status == "published",
                                 Playbook.is_active.is_(True), Playbook.funding_program_id.is_not(None)).order_by(Playbook.id),
        "terms": select(Terms.id, Terms.program_id, Terms.version, Terms.status, Terms.updated_at,
            Terms.minimum_amount, Terms.maximum_amount, Terms.minimum_term_months, Terms.maximum_term_months,
            Terms.pricing_basis, Terms.minimum_pricing, Terms.maximum_pricing).where(Terms.status == "published").order_by(Terms.id),
    }
    body = {"rules_version": RULES_VERSION, "calculation_policy_version": CALCULATION_POLICY_VERSION}
    for name, statement in statements.items():
        body[name] = [tuple(row) for row in (await db.execute(statement)).all()]
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _funded():
    return func.coalesce(or_(
        ApplicationProfile.underwriting_status == "closed_won",
        exists(select(CoverageClosing.id).where(CoverageClosing.profile_id == ApplicationProfile.id,
                                               CoverageClosing.status == "closed")),
        exists(select(ActualFundingConfirmation.id).where(
            ActualFundingConfirmation.application_profile_id == ApplicationProfile.id,
            ActualFundingConfirmation.superseded_at.is_(None))),
        exists(select(Loan.id).where(Loan.stage == LoanStage.FUNDED, or_(
            Loan.id == ApplicationProfile.loan_id,
            Loan.source_intake_id == ApplicationProfile.intake_id,
            Loan.id == PublicUnderwritingIntake.promoted_loan_id))),
        exists(select(DealerBusiness.id).where(DealerBusiness.status == "complete", DealerBusiness.funded_amount > 0,
            or_(DealerBusiness.handoff_intake_id == ApplicationProfile.intake_id,
                and_(DealerBusiness.handoff_intake_id.is_(None), DealerBusiness.id == ApplicationProfile.dealer_id)))),
        PublicUnderwritingIntake.foreclosure_rescue_status == "funded",
    ), False)


def _lifecycle_query():
    return select(ApplicationProfile.id, FundingOpportunityState,
        Bucket.archived_at.label("bucket_archived"), _IntakeBucket.archived_at.label("intake_bucket_archived"),
        PublicUnderwritingIntake.archived_at.label("intake_archived"),
        PublicUnderwritingIntake.delete_requested_at.label("delete_requested"), _funded().label("funded"))


def _lifecycle_joins(stmt):
    return stmt.select_from(ApplicationProfile).outerjoin(FundingOpportunityState,
        FundingOpportunityState.profile_id == ApplicationProfile.id).outerjoin(PublicUnderwritingIntake,
        PublicUnderwritingIntake.id == ApplicationProfile.intake_id).outerjoin(Bucket,
        Bucket.id == func.coalesce(ApplicationProfile.primary_bucket_id, PublicUnderwritingIntake.bucket_id)).outerjoin(
            _IntakeBucket, _IntakeBucket.id == PublicUnderwritingIntake.bucket_id)


def _inactive(record):
    if record.bucket_archived is not None or record.intake_bucket_archived is not None or record.intake_archived is not None:
        return "This file is archived."
    if record.delete_requested is not None:
        return "This file is pending removal."
    if record.funded:
        return "Funding has been recorded for this file."
    return None


def _summary(profile_id, row, *, inactive=None, now=None, policy_stale=False):
    now = now or datetime.now(UTC)
    result = {"profile_id": profile_id, "revision": row.revision if row else 0,
        "state": "unavailable", "label": "Not evaluated", "reason": "Funding opportunity has not been evaluated yet.",
        "as_of": row.evaluated_at if row else None, "is_new": False, "reviewed_at": row.reviewed_at if row else None,
        "metrics": {}, "changes": []}
    if inactive:
        return {**result, "state": "inactive", "label": "Inactive", "reason": inactive}
    if row is None:
        return result
    if policy_stale:
        return {**result, "state": "pending", "label": "Needs refresh", "reason": "Published screening criteria need to be reassessed."}
    if row.state == "error":
        return {**result, "state": "error", "label": "Unavailable", "reason": "Current funding opportunity could not be evaluated. Review the file and try again."}
    if row.requested_generation > row.completed_generation or row.evaluated_at is None:
        return {**result, "state": "pending", "label": "Updating", "reason": "Saved financial evidence is being reassessed."}
    if now - _utc(row.evaluated_at) >= STALE_AFTER:
        return {**result, "state": "pending", "label": "Needs refresh", "reason": "Current financial evidence needs to be reassessed."}
    data = row.current_data or {}
    recent = row.new_since is not None and timedelta(0) <= now - _utc(row.new_since) < NEW_FOR
    return {**result, "state": row.state, "label": data.get("label") or "Unavailable",
        "reason": data.get("reason") or "Current evidence does not establish a funding opportunity.",
        "is_new": bool(recent and row.reviewed_at is None and row.state in {"opportunity", "improving"}),
        "metrics": data.get("metrics") or {}, "changes": data.get("changes") or []}


async def bulk_summaries(db: AsyncSession, profile_ids, *, policy_signature=None) -> dict[UUID, dict]:
    ids = set(profile_ids)
    if not ids:
        return {}
    rows = (await db.execute(_lifecycle_joins(_lifecycle_query()).where(ApplicationProfile.id.in_(ids)))).all()
    if any(record.FundingOpportunityState is not None and record.FundingOpportunityState.policy_signature for record in rows):
        if policy_signature is None:
            try:
                async with db.begin_nested():
                    policy_signature = await current_policy_signature(db)
            except Exception:  # noqa: BLE001 - unavailable policy cannot preserve stale green
                log.exception("Funding opportunity policy freshness unavailable")
        return {record.id: _summary(record.id, record.FundingOpportunityState, inactive=_inactive(record),
            policy_stale=bool(record.FundingOpportunityState is not None and record.FundingOpportunityState.policy_signature
                              and record.FundingOpportunityState.policy_signature != policy_signature)) for record in rows}
    return {record.id: _summary(record.id, record.FundingOpportunityState, inactive=_inactive(record)) for record in rows}


def _receipt(row):
    data = row.evaluation or {}
    return {"id": row.id, "revision": row.revision, "state": data["state"], "label": data["label"],
        "reason": data["reason"], "evaluated_at": row.evaluated_at, "input_signature": row.input_signature,
        "metrics": data.get("metrics") or {}, "changes": data.get("changes") or [],
        "reasons": data.get("reasons") or [], "supported_programs": data.get("supported_programs") or [],
        "reviewed_at": row.reviewed_at}


async def detail(db: AsyncSession, profile_id: UUID):
    summary = (await bulk_summaries(db, [profile_id])).get(profile_id)
    if summary is None:
        raise HTTPException(404, "Application file not found")
    rows = (await db.execute(select(FundingOpportunityEvaluation).where(
        FundingOpportunityEvaluation.profile_id == profile_id).order_by(FundingOpportunityEvaluation.revision.desc()).limit(20))).scalars().all()
    receipts = [_receipt(row) for row in rows]
    # A worker may commit between the summary and history reads. Keep the
    # displayed financial context bound to the summary's exact revision.
    current = next((item for item in receipts if item["revision"] == summary["revision"]), None)
    return {"summary": summary, "current": current, "history": receipts}


async def review(db: AsyncSession, profile_id: UUID, actor_user_id: UUID, *, expected_revision: int):
    if await _lock_profile(db, profile_id) is None:
        raise HTTPException(404, "Application file not found")
    row = await _state(db, profile_id)
    lifecycle = (await db.execute(_lifecycle_joins(_lifecycle_query()).where(ApplicationProfile.id == profile_id))).one()
    policy_stale = row is not None and row.policy_signature is not None and row.policy_signature != await current_policy_signature(db)
    if (row is None or row.revision != expected_revision or row.revision < 1
            or row.requested_generation != row.completed_generation or row.state in {"pending", "error"}
            or row.evaluated_at is None or datetime.now(UTC) - _utc(row.evaluated_at) >= STALE_AFTER or _inactive(lifecycle) or policy_stale):
        raise HTTPException(409, "Funding opportunity changed; refresh before acknowledging the current revision")
    receipt = (await db.execute(select(FundingOpportunityEvaluation).where(
        FundingOpportunityEvaluation.profile_id == profile_id, FundingOpportunityEvaluation.revision == expected_revision)
        .with_for_update())).scalar_one()
    if row.reviewed_at is None:
        row.reviewed_at = receipt.reviewed_at = datetime.now(UTC)
        row.reviewed_by_user_id = receipt.reviewed_by_user_id = actor_user_id
        await db.flush()
    return row


async def _read_inputs(db, profile, previous):
    from app.services import (
        application_programs,
        capital_readiness,
        financial_cockpit,
        funding_opportunity_rules,
    )
    from app.services.financial_calculation_policy import financial_authority

    savepoint = await db.begin_nested()
    try:
        with db.no_autoflush:
            cockpit = await financial_cockpit.load_cockpit(db, profile)
            snapshot = await capital_readiness.latest_snapshot(db, profile.id)
            kwargs = {}
            if snapshot is None or not capital_readiness.snapshot_authority_matches(snapshot, financial_authority(cockpit), profile):
                # A failed advisory refresh must not combine old verified
                # margins with the newly selected current earnings period.
                kwargs = {"readiness_metric_overrides": {"gross_margin_pct": None, "net_margin_pct": None},
                    "readiness_metric_sources": {key: {"verification_status": "unknown", "source_refs": []}
                                                for key in ("gross_margin_pct", "net_margin_pct")}}
            candidates = await application_programs.published_candidates(db, profile, **kwargs)
            data = funding_opportunity_rules.evaluate(cockpit,
                [item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item) for item in candidates], previous)
            # Freeze ordinary JSON, reject NaN, and retain no live ORM objects.
            result = json.loads(json.dumps(data, allow_nan=False))
    finally:
        await savepoint.rollback()
    if result.get("state") not in set(STATES) - {"pending", "error", "inactive"}:
        raise ValueError("Invalid funding opportunity result")
    if not re.fullmatch(r"[0-9a-f]{64}", str(result.get("signature", ""))):
        raise ValueError("Invalid funding opportunity signature")
    return result


async def _notify_positive(db, profile, row, *, now, became_supported=False):
    from app.enums import Role
    from app.services import file_events, file_links, file_team
    from app.services.application_profiles import _profile_is_visible
    from app.services.notifications import notify_users, users_with_roles

    async with db.begin_nested():
        team = await file_team.team_for(db, profile)
        admins = {user.id for user in await users_with_roles(db, Role.SUPER_ADMIN) if user.account_status == "active"}
        possible = set(team.user_ids(agent=False)) | admins
        from app.models.user import User

        users = (await db.execute(select(User).where(User.id.in_(possible), User.deleted_at.is_(None),
            User.account_status == "active", User.role.in_([Role.SUPER_ADMIN, Role.LOAN_EXEC])))).scalars().all()
        recipients = {user.id for user in users if await _profile_is_visible(db, profile, user)}
        title = "Funding review opportunity" if became_supported else "Funding opportunity improved"
        event = await file_events.emit(db, profile=profile, kind=ALERT_KIND, visibility=file_events.VISIBILITY_DESK,
            title=title, body=row.current_data["reason"], actor_label="Qualified Commercial",
            target_type="funding_opportunity", target_id=row.profile_id,
            meta={"revision": row.revision, "input_signature": row.input_signature, "state": row.state,
                  "transition": "became_supported" if became_supported else "material_improvement"},
            already_notified=team.user_ids() | admins)
        await notify_users(db, recipient_ids=recipients, event_type=f"file.{ALERT_KIND}", category="file",
            title=title, body=row.current_data["reason"],
            target_type=file_events.TARGET_TYPE, target_id=str(profile.id),
            deep_link=(f"/files/{profile.intake_id}?section=financials" if profile.intake_id else file_links.for_audience(profile, file_links.AUDIENCE_DESK)),
            meta={"profile_id": str(profile.id), "revision": row.revision, "kind": ALERT_KIND,
                  **({"event_id": str(event.id)} if event else {})}, push=False, email=False)
        row.last_alerted_at = now
        row.last_alert_signature = row.input_signature


async def evaluate_profile(db: AsyncSession, profile_id: UUID, *, now=None) -> str:
    """One locally calculated generation, under a profile lock; never commits."""
    now = now or datetime.now(UTC)
    profile = await _lock_profile(db, profile_id, skip_locked=True)
    if profile is None:
        return "skipped"
    row = await _state(db, profile_id)
    if row is None or row.requested_generation <= row.completed_generation or row.retry_at and _utc(row.retry_at) > now:
        return "skipped"
    generation = row.requested_generation
    previous = dict(row.current_data or {}) or None
    lifecycle = (await db.execute(_lifecycle_joins(_lifecycle_query()).where(ApplicationProfile.id == profile_id))).one()
    inactive = _inactive(lifecycle)
    try:
        policy_before = await current_policy_signature(db)
        if inactive:
            data = {"state": "inactive", "label": "Inactive", "reason": inactive, "metrics": {}, "changes": [],
                "reasons": [inactive], "supported_programs": [], "requires_review": False, "material_positive": False,
                "signature": hashlib.sha256(f"inactive-v1:{inactive}".encode()).hexdigest()}
        else:
            data = dict(await _read_inputs(db, profile, previous))
        policy_after = await current_policy_signature(db)
    except Exception:  # noqa: BLE001 - source writes are already durable; retry the projection
        log.exception("Funding opportunity evaluation failed profile=%s", profile_id)
        row = await _state(db, profile_id)
        if row is not None and row.requested_generation == generation:
            row.state = "error"
            row.failure_count += 1
            row.retry_at = now + timedelta(minutes=min(30, 5 * row.failure_count))
            row.new_since = None
            await db.flush()
        return "failed"
    # A rollback-only read may expire a legacy helper's seeded ORM profile.
    profile = await _lock_profile(db, profile_id)
    row = await _state(db, profile_id)
    if row is None or row.requested_generation != generation or policy_before != policy_after:
        return "superseded"
    data["_policy_signature"] = policy_before
    data["signature"] = hashlib.sha256(f"{data['signature']}:{policy_before}".encode()).hexdigest()
    row.completed_generation = generation
    row.evaluated_at = now
    row.retry_at = None
    row.failure_count = 0
    row.policy_signature = policy_before
    if row.input_signature == data["signature"] and row.revision > 0:
        row.state = (row.current_data or data)["state"]
        await db.flush()
        return "unchanged"
    row.revision += 1
    row.input_signature = data["signature"]
    row.current_data = data
    row.state = data["state"]
    row.reviewed_at = row.reviewed_by_user_id = None
    became_supported = bool(previous is not None and previous.get("state") != "opportunity" and row.state == "opportunity")
    positive = bool(previous is not None and row.state in {"opportunity", "improving"}
                    and (data.get("material_positive") or became_supported))
    row.new_since = now if positive else None
    db.add(FundingOpportunityEvaluation(profile_id=profile_id, revision=row.revision, generation=generation,
        input_signature=row.input_signature, evaluated_at=now, evaluation=data))
    await db.flush()
    if positive and row.last_alert_signature != row.input_signature and (
            row.last_alerted_at is None or now - _utc(row.last_alerted_at) >= ALERT_QUIET):
        try:
            await _notify_positive(db, profile, row, now=now, became_supported=became_supported)
        except Exception:  # noqa: BLE001 - keep the evaluation if a notification cannot be delivered
            log.exception("Funding opportunity internal notice failed profile=%s", profile_id)
    return "evaluated"


async def drain_pending(*, limit=10):
    from app.db import SessionLocal

    now = datetime.now(UTC)
    async with SessionLocal() as db:
        ids = list((await db.execute(select(FundingOpportunityState.profile_id).where(
            FundingOpportunityState.state.in_(["pending", "error"]),
            FundingOpportunityState.requested_generation > FundingOpportunityState.completed_generation,
            or_(FundingOpportunityState.retry_at.is_(None), FundingOpportunityState.retry_at <= now))
            .order_by(FundingOpportunityState.requested_at, FundingOpportunityState.profile_id).limit(max(1, min(limit, 100))))).scalars())
    report = {"evaluated": 0, "unchanged": 0, "failed": 0, "skipped": 0, "superseded": 0}
    for profile_id in ids:
        async with SessionLocal() as db:
            try:
                outcome = await evaluate_profile(db, profile_id, now=now)
                await db.commit()
                report[outcome] += 1
            except Exception:  # noqa: BLE001
                await db.rollback()
                report["failed"] += 1
                log.exception("Funding opportunity worker transaction failed profile=%s", profile_id)
    return report


async def run_recovery(*, limit=100):
    """Bounded catch-up for omitted hooks, policy changes and daily paydowns."""
    from app.db import SessionLocal

    cutoff = datetime.now(UTC) - RECOVERY_AFTER
    async with SessionLocal() as db:
        signature = await current_policy_signature(db)
        query = _lifecycle_joins(select(ApplicationProfile.id)).where(or_(
            and_(FundingOpportunityState.profile_id.is_(None), Bucket.archived_at.is_(None),
                _IntakeBucket.archived_at.is_(None),
                PublicUnderwritingIntake.archived_at.is_(None), PublicUnderwritingIntake.delete_requested_at.is_(None), ~_funded()),
            and_(FundingOpportunityState.requested_generation == FundingOpportunityState.completed_generation,
                 or_(FundingOpportunityState.evaluated_at.is_(None), FundingOpportunityState.evaluated_at <= cutoff,
                     FundingOpportunityState.policy_signature.is_(None), FundingOpportunityState.policy_signature != signature))))
        query = query.order_by(FundingOpportunityState.evaluated_at.asc().nullsfirst(), ApplicationProfile.id).limit(max(1, min(limit, 500)))
        ids = list((await db.execute(query)).scalars())
    queued = 0
    for profile_id in ids:
        async with SessionLocal() as db:
            try:
                # A date-bound receipt avoids duplicate recovery enqueue on restart.
                await mark_dirty(db, profile_id, reason="daily_recovery", event_key=f"opportunity-recovery:{datetime.now(UTC).date()}:{signature}")
                await db.commit()
                queued += 1
            except Exception:  # noqa: BLE001
                await db.rollback()
                log.exception("Funding opportunity recovery failed profile=%s", profile_id)
    return {"queued": queued}
