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
from app.models.communication_dispatch import CommunicationDispatch
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import (
    LoanCollectionNotification,
    LoanCollectionPolicy,
    LoanLateFee,
)
from app.models.message_send import MessageSend
from app.models.payments import ServicingInstallment
from app.models.sms_message import SmsMessage
from app.models.user import User
from app.schemas.loan_collection import (
    CollectionNotificationRetry,
    CollectionPolicyWrite,
    CollectionSettings,
)
from app.services import application_profiles, communication_delivery, loan_servicing_payments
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
    facility, _ = await load_servicing_file(db, loan_id, user)
    from app.services.loan_portal_allocation import fee_credits
    paid_fees = await fee_credits(db, loan_id)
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
            "outstanding_fee_cents": max(0, fee_totals[3] - sum(paid_fees.values())),
        },
        "fees": [{"id": row.id, **installment_fields(row), "amount_cents": row.amount_cents,
                  "paid_cents": paid_fees.get(row.installment_id, 0),
                  "outstanding_cents": max(0, row.amount_cents - paid_fees.get(row.installment_id, 0)) if row.status == "assessed" else 0,
                  "basis_cents": row.basis_cents, "assessed_on": row.assessed_on, "status": row.status,
                  "waived_at": row.waived_at, "waiver_reason": row.waiver_reason,
                  "policy_revision": row.policy_revision} for row in fees],
        "fee_count": fee_totals[0],
        "notification_count": notification_count,
        "notifications": [await _notice_view(db, facility, row, user) for row in notifications],
    }


async def waive_fee(db: AsyncSession, loan_id: UUID, fee_id: UUID, reason: str, user: User) -> dict:
    _, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    fee = (await db.scalars(select(LoanLateFee).where(
        LoanLateFee.facility_id == loan_id, LoanLateFee.id == fee_id
    ).with_for_update())).one_or_none()
    if fee is None:
        raise HTTPException(404, "Late fee not found on this loan")
    from app.services.loan_portal_allocation import fee_credits
    if (await fee_credits(db, loan_id)).get(fee.installment_id):
        raise HTTPException(409, "Reconcile the payment allocated to this fee before waiving it")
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
    from app.dealer_os.models import DealerBusiness

    dealer = await db.get(DealerBusiness, profile.dealer_id) if profile.dealer_id else None
    if dealer and dealer.is_training:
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


async def _locked_notice(db, notice_id, loan_id=None, *, skip_locked=False):
    reference = await db.get(LoanCollectionNotification, notice_id)
    if reference is None or (loan_id and reference.facility_id != loan_id):
        return None, None
    # Keep the payment/fee order: facility -> notice -> installments -> ACH.
    facility = (await db.scalars(select(CoverageClosing).where(
        CoverageClosing.id == reference.facility_id).with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True))).one_or_none()
    if facility is None:
        return None, None
    notice = (await db.scalars(select(LoanCollectionNotification).where(
        LoanCollectionNotification.id == notice_id, LoanCollectionNotification.facility_id == facility.id
    ).with_for_update(skip_locked=skip_locked).execution_options(populate_existing=True))).one_or_none()
    return facility, notice


async def _notice_context(db, facility, notice, now, *, lock=False):
    from app.dealer_os.models import DealerBusiness
    from app.routers import application_communications as communications
    from app.routers.servicing_communications import resolve_collection_recipient

    policy = await db.get(LoanCollectionPolicy, facility.id, populate_existing=True)
    settings = settings_for(policy)
    profile = await db.get(ApplicationProfile, facility.profile_id, populate_existing=True)
    sender = await db.get(User, policy.updated_by_user_id, populate_existing=True) if policy and policy.updated_by_user_id else None
    context = dict(policy=policy, settings=settings, profile=profile, sender=sender, row=None,
        recipient=None, sms_state=None, suppressed=False, blocked_reason=None, training=False, reason=None)
    if facility.status != "closed" or facility.refinanced_by_id:
        context["reason"] = "Loan is no longer active."
    elif not profile or not policy or policy.revision != notice.policy_revision or not settings.reminders_enabled:
        context["reason"] = "Collection policy changed or reminders were disabled."
    elif not (settings.email_enabled if notice.channel == "email" else settings.sms_enabled):
        context["reason"] = "Reminder channel was disabled."
    elif not sender or sender.account_status != "active":
        context["reason"] = "The configured sender no longer has active staff access."
    if context["reason"]:
        return context
    try:
        await load_servicing_file(db, facility.id, sender)
    except HTTPException:
        context["reason"] = "The configured sender no longer has access to this loan."
        return context
    if lock:
        contractual = await loan_servicing_payments._installments(db, [facility.id], lock=True)
        if contractual:
            await loan_servicing_payments._ach_rows(db, [item.id for item in contractual], lock=True)
    now = now or datetime.now(UTC)
    views, _ = await loan_servicing_payments._views(db, [facility], local_now(settings, now).date())
    row = next((item for item in views[facility.id] if item["id"] == notice.installment_id), None)
    context["row"] = row
    if row is None or notification_kind(settings, row, now) != notice.kind:
        context["reason"] = "Payment, timing or reminder eligibility changed."
        return context
    snapshot = notice.delivery_snapshot
    if snapshot and (snapshot.get("profile_id") != str(profile.id)
            or snapshot.get("remaining_cents") != row["remaining_cents"]
            or snapshot.get("due_date") != row["due_date"].isoformat()
            or snapshot.get("policy") != policy.settings
            or snapshot.get("sender_user_id") != str(sender.id)):
        context["reason"] = "The payment amount or collection instructions changed. Review the current payment before composing a new message."
        return context
    dealer = await db.get(DealerBusiness, profile.dealer_id, populate_existing=True) if profile.dealer_id else None
    context["training"] = bool(dealer and dealer.is_training)
    try:
        await communications._enforce_direct_client_contact(db, profile)
    except HTTPException as exc:
        context["suppressed"], context["blocked_reason"] = True, str(exc.detail)
    recipient = await resolve_collection_recipient(db, profile)
    if notice.channel == "sms":
        state = await communications._sms_state(db, profile)
        context["sms_state"] = state
        context["recipient"] = state.phone
        context["blocked_reason"] = context["blocked_reason"] or state.blocked_reason
    else:
        context["recipient"] = communications._email(recipient.get("email"))
    # A preference may suppress the existing delivery route, never establish
    # consent or change the recipient. This also runs after a queued retry.
    if context["recipient"] and await _portal_opt_out(db, facility.id, notice.channel, context["recipient"]):
        context["reason"] = "The recipient opted out of this loan reminder channel."
    return context


async def _portal_opt_out(db, facility_id, channel, recipient):
    from app.models.loan_portal import LoanReminderPreference as Preference

    contact = User.phone if channel == "sms" else User.email
    allowed = Preference.sms if channel == "sms" else Preference.email
    values = await db.scalars(select(contact).join(Preference, Preference.user_id == User.id).where(
        Preference.facility_id == facility_id, allowed.is_(False),
    ))
    if channel == "sms":
        from app.services.servicing_communications import normalize_phone
        return any(value and normalize_phone(value) == recipient for value in values)
    return any(value and value.strip().casefold() == recipient.strip().casefold() for value in values)


def _snapshot(facility, notice, context):
    subject, body = _reminder_body(facility, context["row"], notice.kind)
    return {"profile_id": str(context["profile"].id), "sender_user_id": str(context["sender"].id),
        "recipient": context["recipient"], "subject": subject, "body": body,
        "remaining_cents": context["row"]["remaining_cents"], "due_date": context["row"]["due_date"].isoformat(),
        "policy": context["policy"].settings}


async def _attempt_state(db, attempt):
    ledger = await db.get(MessageSend, attempt.message_send_id, populate_existing=True) if attempt.message_send_id else None
    if ledger is None and attempt.sms_message_id:
        ledger = await db.get(SmsMessage, attempt.sms_message_id, populate_existing=True)
    return (ledger.status, ledger.detail) if ledger else (attempt.status, attempt.detail)


def _delivery_metadata(status, detail, notice, context, *, consumed=False):
    snapshot = notice.delivery_snapshot or {}
    state = context.get("sms_state") if context else None
    reason = context.get("reason") if context else None
    current_recipient = context.get("recipient") if context else None
    recorded = communication_delivery.delivery_state(status, detail, consumed=consumed)
    if recorded["can_retry"] and (not snapshot or reason):
        recorded.update(can_retry=False, action="none", reason=reason or
            "This earlier notification has no verified delivery snapshot. Review its original record before composing a new message.")
        return recorded
    result = communication_delivery.delivery_state(status, detail,
        consumed=consumed, can_send=not reason and (state.can_send if state else True),
        blocked_reason=(context.get("blocked_reason") or reason) if context else None,
        suppressed=bool(context and context.get("suppressed")),
        opted_out=bool(state and state.opted_out), has_phone=bool(current_recipient),
        consented=state.transactional_consented if state else True,
        provider_available=state.provider_available if state else True,
        recipient_matches=not context or bool(reason) or snapshot.get("recipient") == current_recipient)
    return result


def _ordered_attempts(notice, attempts):
    """Present causal retry history even when timestamps share a DB tick."""
    def fallback_key(attempt):
        created = attempt.created_at or datetime.min.replace(tzinfo=UTC)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return created.astimezone(UTC), str(attempt.id)

    rows = sorted(attempts, key=fallback_key)
    by_id = {attempt.id: attempt for attempt in rows}
    children = {}
    roots = []
    for attempt in rows:
        if attempt.retry_of_kind == "collection_attempt" and attempt.retry_of_id in by_id:
            children.setdefault(attempt.retry_of_id, []).append(attempt)
        else:
            roots.append(attempt)
    ordered, visited = [], set()

    def append_chain(root):
        pending = [root]
        while pending:
            attempt = pending.pop()
            if attempt.id in visited:
                continue
            visited.add(attempt.id)
            ordered.append(attempt)
            pending.extend(reversed(children.get(attempt.id, [])))

    original = next((attempt for attempt in rows if attempt.idempotency_key == notice.id), None)
    if original is not None:
        append_chain(original)
    # A missing parent or malformed legacy cycle must not hide an audit row.
    # Root-first fallback preserves any remaining valid parent/child pairs;
    # the final pass deterministically includes cycles without looping.
    for attempt in roots:
        append_chain(attempt)
    for attempt in rows:
        append_chain(attempt)
    return ordered


async def _notice_view(db, facility, notice, user, now=None):
    now = now or datetime.now(UTC)
    attempts = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.facility_id == facility.id,
        CommunicationDispatch.subject_kind == "loan_collection",
        CommunicationDispatch.subject_id == notice.id,
    ).order_by(CommunicationDispatch.created_at, CommunicationDispatch.id))).all()
    attempts = _ordered_attempts(notice, attempts)
    latest = next((attempt for attempt in attempts if attempt.idempotency_key == notice.dispatch_key), None)
    context = await _notice_context(db, facility, notice, now) if notice.delivery_snapshot else None
    attempt_reads = []
    for attempt in attempts:
        raw_status, detail = await _attempt_state(db, attempt)
        metadata = _delivery_metadata(raw_status, detail, notice, context, consumed=attempt.id != getattr(latest, "id", None))
        attempt_reads.append({"id": attempt.id, "idempotency_key": attempt.idempotency_key if attempt.actor_user_id == user.id else None,
            "created_at": attempt.created_at, "status": metadata["status"], "detail": detail,
            "provider_message_id": attempt.provider_message_id, "delivery": metadata,
            "retry_of_dispatch_id": attempt.retry_of_id, "message_send_id": attempt.message_send_id,
            "sms_message_id": attempt.sms_message_id})
    current = next((item for item in attempt_reads if item["id"] == getattr(latest, "id", None)), None)
    metadata = current["delivery"] if current else _delivery_metadata(
        "queued" if notice.status == "claimed" else notice.status, notice.detail, notice, context)
    if notice.status == "skipped" and latest is None:
        metadata = {"status": "skipped", "label": "Skipped", "reason": notice.detail, "action": "none", "can_retry": False}
    installment = await db.get(ServicingInstallment, notice.installment_id)
    snapshot = notice.delivery_snapshot or {}
    return {"id": notice.id, "installment_id": notice.installment_id,
        "sequence": installment.sequence if installment else None, "due_date": installment.due_date if installment else None,
        "kind": notice.kind, "channel": notice.channel, "scheduled_on": notice.scheduled_on,
        "status": metadata["status"], "detail": notice.detail, "created_at": notice.created_at,
        "profile_id": facility.profile_id, "recipient": snapshot.get("recipient"),
        "subject": snapshot.get("subject"), "body": snapshot.get("body"),
        "dispatch_id": latest.id if latest else None,
        "dispatch_key": latest.idempotency_key if latest and latest.actor_user_id == user.id else None,
        "delivery": metadata, "attempts": attempt_reads}


async def _training_gate(db, context, request, user):
    if not context["training"]:
        return
    if request is None:
        raise HTTPException(409, "Automatic delivery is disabled on Training files.")
    from app.routers.application_profiles import _require_training_live_action

    await _require_training_live_action(db, profile=context["profile"], user=user, request=request,
        action="Retry a loan payment notification", provider="SMS / Gmail / SES",
        recipient=context["recipient"], effect="Send the original payment reminder to the client")


async def _handoff(db, notice_id, dispatch, now, *, request=None, actor=None):
    from app.services import sms
    from app.services.messaging import outbox
    from app.services.sms import ledger as sms_ledger

    result = None
    email_ledger = None
    dispatch_id = dispatch.id
    try:
        # claim() committed the durable intent. Re-lock and re-check payment
        # state now, and hold payment locks until the provider result commits.
        facility, notice = await _locked_notice(db, notice_id)
        context = await _notice_context(db, facility, notice, now, lock=True)
        snapshot = notice.delivery_snapshot
        block = context["reason"] or (context["blocked_reason"] if context["suppressed"] else None)
        if not block and snapshot["recipient"] != context["recipient"]:
            block = "The original recipient differs from the current file contact."
        state = context["sms_state"]
        if not block and notice.channel == "sms" and not state.can_send:
            block = state.blocked_reason or "SMS delivery is unavailable."
        if not block and not context["recipient"]:
            block = "No valid contact address or mobile number is on this file."
        if not block:
            try:
                await _training_gate(db, context, request, actor or context["sender"])
            except HTTPException as exc:
                block = str(exc.detail)
        if notice.channel == "email":
            owner = outbox.Subject(owner_user_id=context["sender"].id if context["sender"] else None,
                profile_id=facility.profile_id, loan_id=facility.id,
                client_id=context["profile"].client_id if context["profile"] else None,
                intake_id=context["profile"].intake_id if context["profile"] else None)
            draft = outbox.Draft(to=snapshot["recipient"] or "", subject=snapshot["subject"], body_text=snapshot["body"]).with_social_footer()
            ledger = await outbox.record(db, channel="email", status="blocked" if block else "queued", draft=draft,
                context="loan_payment_reminder", template_key=notice.kind, subject=owner, detail=block or "")
            if ledger is None:
                raise RuntimeError("Payment reminder ledger is unavailable before handoff")
            email_ledger = ledger
            dispatch.message_send_id = notice.message_send_id = ledger.id
            result = outbox.SendOutcome(False, block, row=ledger) if block else await outbox.deliver_email(db, draft,
                context="loan_payment_reminder", template_key=notice.kind, subject=owner,
                sender_user_id=context["sender"].id, recorded_row=ledger)
        elif block:
            await sms_ledger.record(db, direction="outbound", phone_e164=snapshot["recipient"] or "",
                body=snapshot["body"], status="blocked", detail=block, context="loan_payment_reminder",
                profile_id=facility.profile_id, client_id=context["profile"].client_id if context["profile"] else None,
                intake_id=context["profile"].intake_id if context["profile"] else None, dispatch_id=dispatch.id)
            result = sms.SmsResult(False, "", detail=block)
        else:
            result = await sms.send_sms_checked(db, to_phone=snapshot["recipient"], body=snapshot["body"],
                require_consent_kind="transactional", client_id=context["profile"].client_id,
                profile_id=facility.profile_id, intake_id=context["profile"].intake_id,
                dispatch_id=dispatch.id, context="loan_payment_reminder")
        sms_row = await communication_delivery.sms_dispatch_message(db, dispatch.id) if notice.channel == "sms" else None
        refused = bool(block or (sms_row and sms_row.status == "blocked"))
        status = communication_delivery.delivery_state("sent" if result.ok else "blocked" if refused else "failed", result.detail)["status"]
        notice.status, notice.detail = status, str(result.detail or "")[:500]
        if email_ledger is not None:
            email_ledger.status, email_ledger.detail = status, notice.detail
        await communication_delivery.finish(db, dispatch, ok=result.ok, detail=notice.detail,
            provider_message_id=getattr(result, "message_id", None), sms_message_id=sms_row.id if sms_row else None,
            blocked=refused)
    except Exception:
        log.exception("Collection reminder handoff could not be recorded notice=%s", notice_id)
        await db.rollback()
        current = await db.get(CommunicationDispatch, dispatch_id)
        notice = await db.get(LoanCollectionNotification, notice_id)
        if current is not None:
            if result is not None:
                notice.status = "sent" if result.ok else communication_delivery.delivery_state("failed", result.detail)["status"]
                notice.detail = "sent_not_recorded" if result.ok else str(result.detail or "")[:500]
                await communication_delivery.finish(db, current, ok=result.ok, detail=notice.detail,
                    provider_message_id=getattr(result, "message_id", None))
            else:
                notice.status, notice.detail = "uncertain", "Delivery could not be confirmed. No automatic resend will occur."
                await communication_delivery.uncertain(db, dispatch_id)
                notice = await db.get(LoanCollectionNotification, notice_id)
                notice.status, notice.detail = "uncertain", "Delivery could not be confirmed. No automatic resend will occur."
                await db.commit()


async def _deliver(db: AsyncSession, notice_id: UUID, now: datetime | None = None) -> None:
    facility, notice = await _locked_notice(db, notice_id, skip_locked=True)
    if not notice or notice.status != "claimed":
        return
    context = await _notice_context(db, facility, notice, now, lock=True)
    if context["reason"]:
        notice.status, notice.detail = "skipped", context["reason"]
        await db.commit()
        return
    notice.delivery_snapshot = _snapshot(facility, notice, context)
    notice.status, notice.detail, notice.dispatch_key = "sending", "Provider handoff in progress", notice.id
    dispatch, created = await communication_delivery.claim(db, channel=notice.channel,
        profile_id=facility.profile_id, facility_id=facility.id, actor_user_id=context["sender"].id,
        subject_kind="loan_collection", subject_id=notice.id,
        payload={"notice_id": str(notice.id), "snapshot": notice.delivery_snapshot, "retry_of": None},
        idempotency_key=notice.dispatch_key, body_text=notice.delivery_snapshot["body"],
        to_phone=notice.delivery_snapshot["recipient"] if notice.channel == "sms" else None)
    if created:
        await _handoff(db, notice_id, dispatch, now)


async def retry_notification(db, loan_id, notice_id, payload: CollectionNotificationRetry, user, request, *, now=None):
    actor_id = user.id
    await load_servicing_file(db, loan_id, user)
    facility, notice = await _locked_notice(db, notice_id, loan_id)
    if notice is None:
        raise HTTPException(404, "Payment notification not found on this loan.")
    snapshot = notice.delivery_snapshot
    existing = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == payload.idempotency_key))).one_or_none()
    intent = {"notice_id": str(notice.id), "snapshot": snapshot, "retry_of": str(payload.expected_dispatch_id)}
    if existing:
        dispatch, _ = await communication_delivery.claim(db, channel=notice.channel,
            profile_id=facility.profile_id, facility_id=facility.id, actor_user_id=user.id,
            subject_kind="loan_collection", subject_id=notice.id, payload=intent,
            idempotency_key=payload.idempotency_key)
        return await _delivery_envelope(db, facility, notice, user, dispatch, now)
    original = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == notice.dispatch_key,
        CommunicationDispatch.subject_id == notice.id, CommunicationDispatch.facility_id == loan_id,
        CommunicationDispatch.subject_kind == "loan_collection"))).one_or_none() if notice.dispatch_key else None
    if original is None or original.id != payload.expected_dispatch_id or not snapshot:
        raise HTTPException(409, "This notification changed or has no verified original delivery. Refresh its activity before retrying.")
    context = await _notice_context(db, facility, notice, now, lock=True)
    raw_status, detail = await _attempt_state(db, original)
    children = await communication_delivery.retry_children(db, "collection_attempt", [original.id])
    metadata = _delivery_metadata(raw_status, detail, notice, context, consumed=original.id in children)
    if not metadata["can_retry"]:
        raise HTTPException(409, metadata["reason"] or "This notification cannot be retried safely. Check delivery status.")
    await _training_gate(db, context, request, user)
    notice.status, notice.detail, notice.dispatch_key = "sending", "Provider handoff in progress", payload.idempotency_key
    dispatch, created = await communication_delivery.claim(db, channel=notice.channel,
        profile_id=facility.profile_id, facility_id=facility.id, actor_user_id=user.id,
        subject_kind="loan_collection", subject_id=notice.id, payload=intent,
        idempotency_key=payload.idempotency_key, retry_of_kind="collection_attempt", retry_of_id=original.id,
        body_text=snapshot["body"], to_phone=snapshot["recipient"] if notice.channel == "sms" else None)
    attempt_id = dispatch.id
    if created:
        await _handoff(db, notice_id, dispatch, now, request=request, actor=user)
    facility = await db.get(CoverageClosing, loan_id, populate_existing=True)
    notice = await db.get(LoanCollectionNotification, notice_id, populate_existing=True)
    dispatch = await db.get(CommunicationDispatch, attempt_id, populate_existing=True)
    user = await db.get(User, actor_id, populate_existing=True)
    return await _delivery_envelope(db, facility, notice, user, dispatch, now)


async def _delivery_envelope(db, facility, notice, user, dispatch, now=None):
    notification = await _notice_view(db, facility, notice, user, now)
    requested = next((attempt for attempt in notification["attempts"] if attempt["id"] == dispatch.id), None)
    return {"notification": notification, "dispatch_id": dispatch.id,
        "delivery": requested["delivery"] if requested else notification["delivery"]}


async def delivery_status(db, loan_id, idempotency_key, user, *, now=None):
    facility, profile = await load_servicing_file(db, loan_id, user)
    dispatch = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == idempotency_key,
        CommunicationDispatch.facility_id == loan_id, CommunicationDispatch.profile_id == profile.id,
        CommunicationDispatch.actor_user_id == user.id, CommunicationDispatch.subject_kind == "loan_collection"
    ))).one_or_none()
    if dispatch is None:
        raise HTTPException(404, "No delivery was recorded for this reference. Keep checking the original request.")
    notice = await db.get(LoanCollectionNotification, dispatch.subject_id)
    if notice is None or notice.facility_id != loan_id:
        raise HTTPException(404, "Payment notification not found on this loan.")
    return await _delivery_envelope(db, facility, notice, user, dispatch, now)


async def run_collection_jobs(*, now: datetime | None = None, session_factory=None) -> dict:
    from app.db import SessionLocal

    session_factory = session_factory or SessionLocal
    fixed_now = now
    async with session_factory() as db:
        # Scan only explicitly saved policies; migration and reads never
        # activate a previously unconfigured loan.
        ids = list((await db.scalars(select(LoanCollectionPolicy.facility_id))).all())
    results = {"loans_checked": 0, "notifications_claimed": 0}
    for loan_id in ids:
        try:
            async with session_factory() as db:
                claims = await _reserve(db, loan_id, fixed_now or datetime.now(UTC))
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
                    await _deliver(db, notice_id, fixed_now)
        except Exception:
            log.exception("Collection policy evaluation failed loan=%s", loan_id)
    return results
