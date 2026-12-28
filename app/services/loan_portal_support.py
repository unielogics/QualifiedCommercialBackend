"""One human conversation per borrower and facility, with a shared staff queue."""

import logging
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_portal import LoanSupportMessage as Message
from app.models.user import User
from app.models.user_access import UserLoanAccess, UserProductAccess
from app.schemas.communication import UnifiedCommunicationMessage, UnifiedCommunicationThread
from app.services import file_events, file_team, loan_portal_access, notifications
from app.services.loan_portal_records import identities
from app.services.servicing_portfolio import _facilities, load_servicing_file


def _scope(facility_id, customer_id):
    return (Message.facility_id == facility_id, Message.customer_id == customer_id)


async def customer_threads(db, user, loans):
    items = await identities(db, loans)
    unread = dict(
        (
            await db.execute(
                select(Message.facility_id, func.count())
                .where(
                    Message.customer_id == user.id,
                    Message.sender_id != user.id,
                    Message.seen_at.is_(None),
                    Message.facility_id.in_([loan.id for loan in loans]),
                )
                .group_by(Message.facility_id)
            )
        ).all()
    )
    return {"items": [{**i, "unread_count": unread.get(i["id"], 0)} for i in items]}


async def _rows(db, facility_id, customer_id):
    return (
        await db.scalars(
            select(Message)
            .where(*_scope(facility_id, customer_id))
            .order_by(Message.sent_at, Message.id)
        )
    ).all()


async def customer_messages(db, facility_id, customer_id):
    return {
        "items": [
            dict(
                id=r.id,
                body=r.body,
                sent_at=r.sent_at,
                mine=r.sender_id == customer_id,
                seen=r.seen_at is not None,
            )
            for r in await _rows(db, facility_id, customer_id)
        ]
    }


async def send(db, facility, customer_id, user, body):
    if not body.strip():
        raise HTTPException(422, "Enter a message.")
    message = Message(
        facility_id=facility.id,
        customer_id=customer_id,
        sender_id=user.id,
        body=body.strip(),
        sent_at=datetime.now(UTC),
    )
    db.add(message)
    await db.flush()
    profile = await db.get(ApplicationProfile, facility.profile_id)
    # Let the existing event service notify the team. The private text stays
    # in the customer's thread, never in profile-wide notifications or AI.
    await file_events.emit(
        db,
        profile=profile,
        kind="message.sent",
        visibility=file_events.VISIBILITY_TEAM,
        title="Loan servicing support message"
        if customer_id == user.id
        else "Loan servicing support reply",
        actor=user,
        target_type="loan_support_message",
        target_id=message.id,
    )
    if customer_id != user.id:
        # Notify only this thread's borrower. A profile can have several contacts.
        try:
            async with db.begin_nested():
                await notifications.notify_users(
                    db,
                    recipient_ids={customer_id},
                    actor_user_id=user.id,
                    event_type="message_received",
                    category="messages",
                    title="Loan support replied",
                    body="Open your loan conversation to read the reply.",
                    target_type="loan_support_message",
                    target_id=str(message.id),
                    deep_link=f"/messages?loan={facility.id}",
                    push=False,
                    email=False,
                )
        except Exception:
            logging.getLogger(__name__).warning(
                "Could not create loan support notification", exc_info=True
            )


async def mark_seen(db, facility_id, customer_id, ids, *, staff):
    if not ids:
        return
    await db.execute(
        update(Message)
        .where(
            *_scope(facility_id, customer_id),
            Message.id.in_(ids),
            Message.sender_id == customer_id if staff else Message.sender_id != customer_id,
            Message.seen_at.is_(None),
        )
        .values(seen_at=datetime.now(UTC))
    )


async def staff_threads(db, user):
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        return []
    # Include every unresolved conversation, including files without a team.
    visible = (
        _facilities(user)
        .with_only_columns(CoverageClosing.id, maintain_column_froms=True)
        .order_by(None)
    )
    window = {"partition_by": (Message.facility_id, Message.customer_id)}
    latest = (
        select(
            Message.id.label("mid"),
            func.row_number()
            .over(**window, order_by=(Message.sent_at.desc(), Message.id.desc()))
            .label("n"),
            func.count().over(**window).label("total"),
            func.count()
            .filter(Message.sender_id == Message.customer_id, Message.seen_at.is_(None))
            .over(**window)
            .label("unread"),
        )
        .where(Message.facility_id.in_(visible))
        .subquery()
    )
    query = (
        select(
            Message,
            CoverageClosing,
            User,
            latest.c.total,
            latest.c.unread,
            UserLoanAccess.enabled & UserProductAccess.enabled,
        )
        .join(latest, latest.c.mid == Message.id)
        .join(CoverageClosing, CoverageClosing.id == Message.facility_id)
        .join(User, User.id == Message.customer_id)
        .outerjoin(
            UserProductAccess,
            (UserProductAccess.user_id == Message.customer_id)
            & (UserProductAccess.product == "loans"),
        )
        .outerjoin(
            UserLoanAccess,
            (UserLoanAccess.facility_id == Message.facility_id)
            & (UserLoanAccess.user_id == Message.customer_id),
        )
        .where(latest.c.n == 1)
    )
    threads = []
    for last, facility, customer, count, unread, enabled in (await db.execute(query)).all():
        label = facility.closing_reference or str(facility.id)[:8]
        team = await file_team.team_for(db, await db.get(ApplicationProfile, facility.profile_id))
        desk = "Loan team" if team.user_ids() else "Unassigned"
        threads.append(
            UnifiedCommunicationThread(
                id=f"servicing:{facility.id}:{customer.id}",
                title=f"Loan support · {label} · {desk}",
                participant_name=customer.name,
                participant_email=customer.email,
                participant_type="client",
                source_kind="servicing",
                source_id=str(facility.id),
                source_ref=label,
                source_label=f"Loan {label} · {desk}",
                channel="client",
                transport="portal",
                assigned_desk=desk,
                latest_at=last.sent_at,
                latest_snippet=last.body[:160],
                message_count=count,
                unread_count=unread,
                href=f"/loans/servicing/{facility.id}",
                can_reply=bool(
                    enabled
                    and customer.account_status == "active"
                    and not customer.deleted_at
                    and loan_portal_access.get_settings().loan_portal_enabled
                ),
            )
        )
    return threads


async def staff_messages(db, user, thread_id, facility_id, customer_id):
    await load_servicing_file(db, facility_id, user)
    return [
        UnifiedCommunicationMessage(
            id=str(m.id),
            thread_id=thread_id,
            body=m.body,
            sender_type="client" if m.sender_id == customer_id else "staff",
            direction="inbound" if m.sender_id == customer_id else "outbound",
            channel="client",
            transport="portal",
            created_at=m.sent_at,
            seen=m.seen_at is not None,
        )
        for m in await _rows(db, facility_id, customer_id)
    ]


async def reply(db, user, facility_id, customer_id, body):
    from app.services.loan_portal_access import require_loan_access

    facility, _ = await load_servicing_file(db, facility_id, user)
    customer = await db.get(User, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found.")
    await require_loan_access(db, customer, facility_id)
    await send(db, facility, customer_id, user, body)
