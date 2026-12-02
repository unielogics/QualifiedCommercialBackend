"""Prospective payment reminders and separately recorded, once-only late fees.

No policy is created by a read or migration. Claims commit before a provider
handoff, so a crash cannot automatically resend an uncertain notification.
Fees never enter a payment authorization or change a signed ACH schedule.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import (
    LoanCollectionNotification,
    LoanCollectionPolicy,
    LoanLateFee,
)
from app.models.payments import ServicingInstallment
from app.models.user import User
from app.schemas.loan_collection import CollectionPolicyWrite, CollectionSettings
from app.services import application_profiles, loan_servicing_payments
from app.services.servicing_portfolio import load_servicing_file

log = logging.getLogger(__name__)


def local_now(settings: CollectionSettings, now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(settings.timezone))


def settings_for(policy: LoanCollectionPolicy | None, today: date | None = None) -> CollectionSettings:
    return CollectionSettings.model_validate(policy.settings) if policy else CollectionSettings(
        effective_from=today or datetime.now(ZoneInfo("America/New_York")).date()
    )


def policy_view(policy: LoanCollectionPolicy | None, today: date | None = None) -> dict:
    settings = settings_for(policy, today)
    return {
        **settings.model_dump(mode="json"),
        "late_fee_percent": float(settings.late_fee_percent),
        "revision": policy.revision if policy else 0,
        "updated_at": policy.updated_at if policy else None,
        "updated_by_user_id": policy.updated_by_user_id if policy else None,
    }


async def read_policy(db: AsyncSession, loan_id: UUID, user: User) -> dict:
    await load_servicing_file(db, loan_id, user)
    return policy_view(await db.get(LoanCollectionPolicy, loan_id))


async def save_policy(db: AsyncSession, loan_id: UUID, user: User, payload: CollectionPolicyWrite) -> dict:
    facility, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    policy = await db.get(LoanCollectionPolicy, loan_id)
    current_revision = policy.revision if policy else 0
    if payload.expected_revision != current_revision:
        raise HTTPException(409, "Collection settings changed. Reload the saved policy before saving.")
    settings = CollectionSettings.model_validate(payload.model_dump(exclude={"expected_revision"}))
    if settings.effective_from < local_now(settings).date():
        raise HTTPException(422, "Choose today or a future effective date. Changes cannot backfill earlier installments.")
    if facility.refinanced_by_id and (settings.reminders_enabled or settings.late_fee_enabled):
        raise HTTPException(409, "This loan was refinanced. Keep collection automation disabled.")
    if settings.reminders_enabled or settings.late_fee_enabled:
        views, _ = await loan_servicing_payments._views(db, [facility], local_now(settings).date())
        if not any(row["remaining_cents"] > 0 for row in views[loan_id]):
            raise HTTPException(409, "This loan has no outstanding scheduled payments. Keep collection automation disabled.")
    before = {"settings": policy.settings, "revision": policy.revision} if policy else None
    if policy is None:
        policy = LoanCollectionPolicy(facility_id=loan_id, revision=1)
        db.add(policy)
    else:
        policy.revision += 1
    policy.settings = settings.model_dump(mode="json")
    policy.updated_by_user_id = user.id
    await db.flush()
    await application_profiles.log_profile_action(
        db, profile, user, "servicing.collection_policy", "Updated this loan's collection settings",
        target_type="serviced_loan", target_id=loan_id,
        metadata={"before": before, "after": policy.settings, "revision": policy.revision},
    )
    await db.commit()
    await db.refresh(policy)
    return policy_view(policy)


def apply_late_threshold(rows: list[dict], settings: CollectionSettings, today: date) -> None:
    """Mark a contractual payment late only when this loan's threshold is reached."""
    for row in rows:
        days = max(0, (today - row["due_date"]).days)
        threshold = settings.late_after_days if row["due_date"] >= settings.effective_from else 1
        row["is_late"] = bool(row["remaining_cents"] and days >= threshold)
        if row["remaining_cents"] and 0 < days < threshold:
            row["days_past_due"] = 0
            if row["status"] != "processing":
                row["status"] = "grace_period"


def fee_amount(settings: CollectionSettings, row: dict, today: date) -> int:
    if (
        not settings.late_fee_enabled
        or row["due_date"] < settings.effective_from
        or row["remaining_cents"] <= 0
        or row["status"] in {"processing", "paid", "refinanced"}
        or (today - row["due_date"]).days < settings.late_fee_grace_days
    ):
        return 0
    if settings.late_fee_type == "flat":
        return settings.late_fee_flat_cents
    return int((Decimal(row["remaining_cents"]) * settings.late_fee_percent / 100).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    ))


def notification_kind(settings: CollectionSettings, row: dict, now: datetime) -> str | None:
    local = local_now(settings, now)
    if (
        not settings.reminders_enabled
        or row["due_date"] < settings.effective_from
        or row["remaining_cents"] <= 0
        or row["status"] in {"processing", "paid", "refinanced"}
        or not settings.send_hour_local <= local.hour < 21
    ):
        return None
    elapsed = (local.date() - row["due_date"]).days
    if elapsed < 0 and -elapsed in settings.reminder_days_before:
        return f"before_{-elapsed}"
    if elapsed == 0 and settings.due_day_reminder:
        return "due"
    if elapsed > 0 and elapsed in settings.overdue_reminder_days and elapsed >= settings.late_after_days:
        return f"overdue_{elapsed}"
    return None


async def activity(db: AsyncSession, loan_id: UUID, user: User, *, limit: int = 100,
                   fee_offset: int = 0, notification_offset: int = 0) -> dict:
    await load_servicing_file(db, loan_id, user)
    policy = await db.get(LoanCollectionPolicy, loan_id)
    installments = {row.id: row for row in (await db.scalars(
        select(ServicingInstallment).where(ServicingInstallment.facility_id == loan_id)
    )).all()}
    fee_totals = (await db.execute(select(
        func.count(LoanLateFee.id), func.coalesce(func.sum(LoanLateFee.amount_cents), 0),
        func.coalesce(func.sum(case((LoanLateFee.status == "waived", LoanLateFee.amount_cents), else_=0)), 0),
        func.coalesce(func.sum(case((LoanLateFee.status == "assessed", LoanLateFee.amount_cents), else_=0)), 0),
    ).where(LoanLateFee.facility_id == loan_id))).one()
    notification_count = await db.scalar(select(func.count(LoanCollectionNotification.id)).where(
        LoanCollectionNotification.facility_id == loan_id
    ))
    fees = (await db.scalars(select(LoanLateFee).where(
        LoanLateFee.facility_id == loan_id
    ).order_by(LoanLateFee.assessed_on.desc(), LoanLateFee.id).offset(fee_offset).limit(limit))).all()
    notifications = (await db.scalars(select(LoanCollectionNotification).where(
        LoanCollectionNotification.facility_id == loan_id
    ).order_by(LoanCollectionNotification.created_at.desc(), LoanCollectionNotification.id)
    .offset(notification_offset).limit(limit))).all()
    def installment_fields(row):
        installment = installments.get(row.installment_id)
        return {"installment_id": row.installment_id, "sequence": installment.sequence if installment else None,
                "due_date": installment.due_date if installment else None}
    return {
        "as_of": local_now(settings_for(policy)).date(), "policy": policy_view(policy),
        "summary": {
            "assessed_fee_cents": fee_totals[1],
            "waived_fee_cents": fee_totals[2],
            "outstanding_fee_cents": fee_totals[3],
        },
        "fees": [{"id": row.id, **installment_fields(row), "amount_cents": row.amount_cents,
                  "basis_cents": row.basis_cents, "assessed_on": row.assessed_on, "status": row.status,
                  "waived_at": row.waived_at, "waiver_reason": row.waiver_reason,
                  "policy_revision": row.policy_revision} for row in fees],
        "fee_count": fee_totals[0],
        "notification_count": notification_count,
        "notifications": [{"id": row.id, **installment_fields(row), "kind": row.kind,
                           "channel": row.channel, "scheduled_on": row.scheduled_on,
                           "status": row.status, "detail": row.detail, "created_at": row.created_at}
                          for row in notifications],
    }


async def waive_fee(db: AsyncSession, loan_id: UUID, fee_id: UUID, reason: str, user: User) -> dict:
    _, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    fee = (await db.scalars(select(LoanLateFee).where(
        LoanLateFee.facility_id == loan_id, LoanLateFee.id == fee_id
    ).with_for_update())).one_or_none()
    if fee is None:
        raise HTTPException(404, "Late fee not found on this loan")
    if fee.status != "waived":
        fee.status = "waived"
        fee.waived_at = datetime.now(UTC)
        fee.waived_by_user_id = user.id
        fee.waiver_reason = reason
        await application_profiles.log_profile_action(
            db, profile, user, "servicing.late_fee_waived", "Waived a loan late fee",
            target_type="loan_late_fee", target_id=fee.id,
            metadata={"loan_id": str(loan_id), "amount_cents": fee.amount_cents, "reason": reason},
        )
        await db.commit()
    return await activity(db, loan_id, user)


async def _reserve(db: AsyncSession, loan_id: UUID, now: datetime) -> list[UUID]:
    # Match the manual receipt/credit lock order. Linked ACH row locks also
    # serialize newly claimed debits while we re-read settlement and assess.
    facility = (await db.scalars(select(CoverageClosing).where(
        CoverageClosing.id == loan_id, CoverageClosing.status == "closed",
        CoverageClosing.refinanced_by_id.is_(None),
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))).one_or_none()
    if not facility:
        return []
    policy = await db.get(LoanCollectionPolicy, loan_id)
    if policy is None:
        return []
    settings = settings_for(policy)
    if not (settings.reminders_enabled or settings.late_fee_enabled):
        return []
    profile = await db.get(ApplicationProfile, facility.profile_id)
    if profile is None:
        return []
    sender = await db.get(User, policy.updated_by_user_id) if policy.updated_by_user_id else None
    if sender is None or sender.account_status != "active":
        return []
    try:
        await load_servicing_file(db, loan_id, sender)
    except HTTPException:
        return []
    today = local_now(settings, now).date()
    contractual = await loan_servicing_payments._installments(db, [loan_id], lock=True)
    if contractual:
        await loan_servicing_payments._ach_rows(db, [row.id for row in contractual], lock=True)
    views, _ = await loan_servicing_payments._views(db, [facility], today)
    existing_fees = set((await db.scalars(select(LoanLateFee.installment_id).where(
        LoanLateFee.facility_id == loan_id
    ))).all())
    existing_notices = set((await db.execute(select(
        LoanCollectionNotification.installment_id, LoanCollectionNotification.kind,
        LoanCollectionNotification.channel,
    ).where(LoanCollectionNotification.facility_id == loan_id))).all())
    claims = []
    for row in views[loan_id]:
        amount = fee_amount(settings, row, today)
        if amount and row["id"] not in existing_fees:
            fee = LoanLateFee(
                id=uuid4(), facility_id=loan_id, installment_id=row["id"], policy_revision=policy.revision,
                amount_cents=amount, basis_cents=row["remaining_cents"], assessed_on=today,
                policy_snapshot=policy.settings, status="assessed",
            )
            db.add(fee)
            await application_profiles.log_profile_action(
                db, profile, None, "servicing.late_fee_assessed", "Assessed a loan late fee",
                target_type="loan_late_fee", target_id=fee.id,
                metadata={"loan_id": str(loan_id), "installment_id": str(row["id"]),
                          "amount_cents": amount, "basis_cents": row["remaining_cents"],
                          "policy_revision": policy.revision},
            )
        kind = notification_kind(settings, row, now)
        if not kind:
            continue
        for channel, enabled in [("email", settings.email_enabled), ("sms", settings.sms_enabled)]:
            if enabled and (row["id"], kind, channel) not in existing_notices:
                notice = LoanCollectionNotification(
                    id=uuid4(), facility_id=loan_id, installment_id=row["id"],
                    policy_revision=policy.revision, kind=kind, channel=channel,
                    scheduled_on=today, status="claimed", detail="Reserved before provider handoff",
                )
                db.add(notice)
                claims.append(notice.id)
    await db.commit()
    return claims


def _reminder_body(facility: CoverageClosing, row: dict, kind: str) -> tuple[str, str]:
    label = facility.closing_reference or str(facility.id)[:8]
    amount = f"${row['remaining_cents'] / 100:,.2f}"
    if kind.startswith("before_"):
        subject, sentence = "Upcoming loan payment", "is due"
    elif kind == "due":
        subject, sentence = "Loan payment due today", "is due"
    else:
        subject, sentence = "Past-due loan payment", "was due"
    return f"{subject} · {label}", (
        f"Your loan payment of {amount} {sentence} on {row['due_date'].isoformat()}. "
        f"Loan reference: {label}. Please contact your loan team with payment questions. "
        "Payments already received or being processed may take time to post."
    )


async def _deliver(db: AsyncSession, notice_id: UUID, now: datetime) -> None:
    notice = (await db.scalars(select(LoanCollectionNotification).where(
        LoanCollectionNotification.id == notice_id
    ).with_for_update(skip_locked=True))).one_or_none()
    if not notice or notice.status != "claimed":
        return
    policy = await db.get(LoanCollectionPolicy, notice.facility_id)
    facility = await db.get(CoverageClosing, notice.facility_id, populate_existing=True)
    settings = settings_for(policy)
    reason = None
    sender = await db.get(User, policy.updated_by_user_id) if policy and policy.updated_by_user_id else None
    if not facility or facility.status != "closed" or facility.refinanced_by_id:
        reason = "Loan is no longer active"
    elif not policy or policy.revision != notice.policy_revision or not settings.reminders_enabled:
        reason = "Collection policy changed or reminders were disabled"
    elif not (settings.email_enabled if notice.channel == "email" else settings.sms_enabled):
        reason = "Reminder channel was disabled"
    elif not sender or sender.account_status != "active":
        reason = "The configured sender no longer has active staff access"
    if reason:
        notice.status, notice.detail = "skipped", reason
        await db.commit()
        return
    try:
        # Revalidate sender scope and the current payment state immediately
        # before sending; claims are never a frozen permission to contact.
        _, profile = await load_servicing_file(db, facility.id, sender)
        views, _ = await loan_servicing_payments._views(db, [facility], local_now(settings, now).date())
        row = next((item for item in views[facility.id] if item["id"] == notice.installment_id), None)
        if row is None or notification_kind(settings, row, now) != notice.kind:
            notice.status, notice.detail = "skipped", "Payment, timing or reminder eligibility changed"
            await db.commit()
            return
        from app.routers.application_communications import _enforce_direct_client_contact
        from app.routers.servicing_communications import resolve_collection_recipient

        await _enforce_direct_client_contact(db, profile)
        recipient = await resolve_collection_recipient(db, profile)
        subject, body = _reminder_body(facility, row, notice.kind)
        # A durable handoff state prevents a second worker, timeout or restart
        # from automatically duplicating a possibly accepted provider request.
        notice.status, notice.detail = "sending", "Provider handoff in progress"
        await db.commit()
        if notice.channel == "email":
            from app.services.messaging import outbox

            result = await outbox.deliver_email(
                db, outbox.Draft(to=recipient.get("email") or "", subject=subject, body_text=body),
                context="loan_payment_reminder", template_key=notice.kind,
                subject=outbox.Subject(owner_user_id=sender.id, profile_id=profile.id,
                                      client_id=profile.client_id, intake_id=profile.intake_id),
                sender_user_id=sender.id, durable_handoff=True,
            )
            notice.message_send_id = result.row.id if result.row else None
        else:
            from app.services.sms import send_sms_checked

            result = await send_sms_checked(
                db, to_phone=recipient.get("phone"), body=body,
                require_consent_kind="transactional", client_id=profile.client_id,
                profile_id=profile.id, intake_id=profile.intake_id, context="loan_payment_reminder",
            )
        delivery_status = getattr(getattr(result, "row", None), "status", None)
        notice.status = "sent" if result.ok else delivery_status if delivery_status in {"blocked", "uncertain"} else "failed"
        notice.detail = (result.detail or "")[:500]
        await db.commit()
    except HTTPException as exc:
        notice.status, notice.detail = "blocked", str(exc.detail)[:500]
        await db.commit()
    except Exception:
        log.exception("Collection reminder handoff failed notice=%s", notice_id)
        await db.rollback()
        current = await db.get(LoanCollectionNotification, notice_id)
        if current:
            current.status = "uncertain"
            current.detail = "Delivery could not be confirmed. No automatic resend will occur."
            await db.commit()


async def run_collection_jobs(*, now: datetime | None = None, session_factory=None) -> dict:
    from app.db import SessionLocal

    session_factory = session_factory or SessionLocal
    now = now or datetime.now(UTC)
    async with session_factory() as db:
        # Scan only explicitly saved policies; migration and reads never
        # activate a previously unconfigured loan.
        ids = list((await db.scalars(select(LoanCollectionPolicy.facility_id))).all())
    results = {"loans_checked": 0, "notifications_claimed": 0}
    for loan_id in ids:
        try:
            async with session_factory() as db:
                claims = await _reserve(db, loan_id, now)
                # A crash between reservation and handoff leaves a safe,
                # never-sent claim. Recover it; sending/uncertain records are
                # deliberately excluded from automatic retries.
                pending = (await db.scalars(select(LoanCollectionNotification.id).where(
                    LoanCollectionNotification.facility_id == loan_id,
                    LoanCollectionNotification.status == "claimed",
                ).limit(1000))).all()
            results["loans_checked"] += 1
            results["notifications_claimed"] += len(claims)
            for notice_id in pending:
                async with session_factory() as db:
                    await _deliver(db, notice_id, now)
        except Exception:
            log.exception("Collection policy evaluation failed loan=%s", loan_id)
    return results
