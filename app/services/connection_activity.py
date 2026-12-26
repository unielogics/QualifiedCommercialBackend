"""Super Admin's bank activity feed and safe, shared alert presentation."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dealer_os.models import DealerBusiness, DealerPlaidItem
from app.dealer_os.services import plaid_client
from app.dealer_os.services.plaid_cadence import RefreshCadence
from app.enums import Role
from app.models.application_profile import ApplicationPlaidItem, ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.connection_event import ConnectionEvent
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.user_access import UserProductAccess
from app.services import plaid_monitoring, plaid_policy
from app.services.plaid_monitoring import _evidence_dates, _summarize, _utc
from app.services.prospect_outreach import is_suppressed, valid_email

_PAGE_SIZE = 50
_TITLES = {
    "connected": "Bank connected",
    "disconnected": "Bank disconnected",
    "reconnect_required": "Bank connection needs attention",
    "reconnected": "Bank reconnected",
    "paused": "Automatic bank refresh paused",
    "resumed": "Automatic bank refresh resumed",
    "revoked": "Bank access revoked",
}
_REASONS = {
    "user_permission_revoked": "The client withdrew bank access.",
    "user_account_revoked": "Access to a bank account was withdrawn.",
    "consent_withdrawn": "Consent was withdrawn.",
    "consent_restored": "The client restored consent.",
    "consent_expired": "Bank authorization expired.",
    "additional_consent_required": "Additional authorization is required.",
    "item_locked": "The bank login is locked.",
    "invalid_credentials": "The client needs to sign in to the bank again.",
    "invalid_access_token": "The client needs to reconnect the bank.",
    "item_not_found": "The bank link could not be found.",
    "item_login_required": "The client needs to sign in to the bank again.",
    "item_error": "The bank connection needs review.",
    "pending_expiration": "Bank authorization expires soon.",
    "pending_disconnect": "The bank will disconnect soon.",
    "no_bank_accounts": "No eligible bank accounts were selected.",
    "statements_unavailable": "Bank statements are unavailable.",
    "new_accounts_available": "New bank accounts are available.",
    "add_assets": "Asset report authorization is required.",
    "add_statements": "Statement authorization is required.",
    "add_products": "Additional authorization is required.",
}
_HEALTH = {
    "reconnect": "Review permissions and reconnect the bank.",
    "error": "Check the bank and latest report in the file.",
    "paused": "Automatic refresh is off.",
    "overdue": "The bank update is overdue.",
    "pending": "Waiting for bank data.",
    "disconnected": "Bank access ended.",
}


@dataclass(frozen=True)
class AlertContent:
    title: str
    body: str
    deep_link: str = "/#connection-activity"
    banking_url: str | None = None
    event_title: str = ""
    details: tuple[tuple[str, str], ...] = ()
    explanation: str | None = None


class _Business(BaseModel):
    owner_kind: Literal["dealer", "application"]
    owner_id: UUID
    business_name: str
    banking_url: str | None


class Connection(_Business):
    item_id: UUID | None = None
    institution_name: str | None = None
    status: Literal["active", "pending", "reconnect", "error", "overdue", "paused", "disconnected", "not_connected"]
    reason: str | None = None
    auto_refresh: bool = False
    refresh_cadence: RefreshCadence | None = None
    next_activity_at: datetime | None = None
    next_statement_at: datetime | None = None
    connected_at: datetime | None = None
    last_change_at: datetime | None = None
    last_updated_at: datetime | None = None
    last_sync_at: datetime | None = None
    last_webhook_at: datetime | None = None
    last_evidence_at: datetime | None = None
    next_refresh_at: datetime | None = None
    latest_report_status: str | None = None


class ActivityEvent(_Business):
    id: UUID
    item_id: UUID
    institution_name: str | None
    event_type: str
    reason: str | None
    occurred_at: datetime
    email_state: str
    emailed_at: datetime | None


class Activity(BaseModel):
    checked_at: datetime
    environment: str
    plaid_enabled: bool
    email_recipient: str | None
    email_ready: bool
    connections: list[Connection]
    events: list[ActivityEvent]
    has_more_events: bool


def _clean(value: str | None) -> str | None:
    # External labels appear in notification text and plain-text email headers.
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value or "")
    if re.search(r"(?i)(?:access|link|public|processor|assets?)-(?:sandbox|production|development)-|https?://|\d{9,}", text):
        return None
    return " ".join(text.split())[:180] or None


def _link(kind: str, file_id: UUID | None) -> str | None:
    if not file_id:
        return None
    s = get_settings()
    audit = kind == "dealer"
    base = (s.audit_app_url if audit else s.frontend_app_url).rstrip("/")
    origin = urlsplit(base)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.query or origin.fragment or origin.path:
        return None
    return f"{base}/dealers/{file_id}/documents#plaid" if audit else f"{base}/files/{file_id}?section=banking"


async def alert_recipients(db: AsyncSession) -> tuple[list[User], User | None]:
    users = list(await db.scalars(select(User).where(
        User.role == Role.SUPER_ADMIN, User.deleted_at.is_(None), User.account_status == "active",
        User.clerk_id.is_not(None), User.clerk_id != "", ~User.clerk_id.startswith("pending:"),
    )))
    address = get_settings().primary_super_admin_email.strip().casefold()
    matches = [u for u in users if address and (u.email or "").strip().casefold() == address]
    return users, matches[0] if len(matches) == 1 else None


def _owner_rows(kind: str, environment: str, owner_id: UUID | None = None):
    # Resolve actual grants, never match businesses by a shared email or similar name.
    audit = kind == "dealer"
    if audit:
        d = DealerBusiness
        owner, user_id, foreign, item = d.id, d.dealer_user_id, DealerPlaidItem.dealer_id, DealerPlaidItem
        name = func.coalesce(func.nullif(func.trim(d.legal_name), ""), d.name)
        query = select(owner, name, d.id.label("file_id")).where(d.archived_at.is_(None), d.is_training.is_(False))
    else:
        p, i = ApplicationProfile, PublicUnderwritingIntake
        owner, user_id, foreign, item = p.id, Client.user_id, ApplicationPlaidItem.profile_id, ApplicationPlaidItem
        name = func.coalesce(func.nullif(func.trim(i.business_name), ""), Bucket.name, Client.name)
        query = (
            select(owner, name, i.id.label("file_id")).select_from(p)
            .outerjoin(i, i.id == p.intake_id)
            .outerjoin(Client, Client.id == func.coalesce(p.client_id, i.client_id))
            .outerjoin(Bucket, Bucket.id == func.coalesce(p.primary_bucket_id, i.bucket_id))
            .where(p.dealer_id.is_(None), i.archived_at.is_(None), Bucket.archived_at.is_(None))
        )
    if owner_id is not None:
        return query.where(owner == owner_id)
    # Keep disconnected history even if a link was removed or the login was suspended.
    return query.where(or_(
        select(item.id).where(foreign == owner, item.environment == environment).exists(),
        select(ConnectionEvent.id).where(
            ConnectionEvent.owner_kind == kind, ConnectionEvent.owner_id == owner,
            ConnectionEvent.environment == environment,
        ).exists(),
        user_id.in_(select(User.id).join(UserProductAccess, UserProductAccess.user_id == User.id).where(
            User.role.in_([Role.CLIENT, Role.DEALER]), User.deleted_at.is_(None), User.account_status == "active",
            User.clerk_id.is_not(None), User.clerk_id != "", ~User.clerk_id.startswith("pending:"),
            UserProductAccess.product == ("audit" if audit else "funding"), UserProductAccess.enabled.is_(True),
        )),
    ))


def _business(kind, row) -> _Business:
    owner_id, name, file_id = row
    fallback = "Audit" if kind == "dealer" else "Funding"
    return _Business(
        owner_kind=kind, owner_id=owner_id, business_name=_clean(name) or f"{fallback} file {owner_id.hex[:8]}",
        banking_url=_link(kind, file_id),
    )


async def alert_content(db: AsyncSession, event: ConnectionEvent) -> AlertContent | None:
    if event.environment != "production" or event.event_type not in _TITLES:
        return None
    row = (await db.execute(_owner_rows(event.owner_kind, event.environment, event.owner_id))).one_or_none()
    if row is None:
        return None
    business = _business(event.owner_kind, row)
    product = "Audit" if event.owner_kind == "dealer" else "Funding"
    bank = _clean(event.institution_name) or "Linked bank"
    reason = _REASONS.get(event.reason)
    body = f"{business.business_name} · {product} · {bank}"
    if reason:
        body += f" — {reason}"
    return AlertContent(
        title=f"{_TITLES[event.event_type]} · {business.business_name}",
        body=body, banking_url=business.banking_url,
        event_title=_TITLES[event.event_type],
        details=(("Business", business.business_name), ("Workspace", product), ("Institution", bank)),
        explanation=reason,
    )



def _connection(owner, item, reports, last_change, enabled, now) -> Connection:
    attributed = [r for r in reports if str(item.id) in (r.source_item_ids or [])]
    supplied = [r for r in attributed if r.removed_at is None]
    state = _summarize([item], supplied, enabled=enabled, now=now)
    disconnected = state.status == "disconnected" or item.revoked_at is not None or item.granted is False
    status = "disconnected" if disconnected else state.status
    reason = _REASONS.get(item.update_mode_reason) or _HEALTH.get(status)
    if disconnected:
        reason = _REASONS["user_permission_revoked"] if item.status == "revoked" else _HEALTH[status]
    receipt = max(_evidence_dates(item, attributed), default=None)
    latest = state.latest_report_status or (supplied[0].status if supplied else None)
    allowed = set.intersection(*plaid_monitoring._products(item)) if not disconnected else set()
    if item.update_mode_reason == plaid_policy.NO_BANK_ACCOUNTS:
        allowed.discard("assets")
    times = [item.created_at, item.updated_at, last_change, item.last_pulled_at, item.last_webhook_at,
             item.revoked_at, receipt, *(r.updated_at for r in supplied)]
    return Connection(
        **owner.model_dump(), item_id=item.id, institution_name=_clean(item.institution_name),
        status=status, reason=reason, auto_refresh=bool(item.auto_refresh and not disconnected),
        refresh_cadence=item.refresh_cadence if "assets" in allowed else None,
        next_activity_at=_utc(item.next_activity_at) if state.next_refresh_at and "assets" in allowed else None,
        next_statement_at=_utc(item.next_statement_at) if state.next_refresh_at and "statements" in allowed else None,
        connected_at=_utc(item.created_at), last_change_at=_utc(last_change),
        last_updated_at=max(_utc(t) for t in times if t), last_sync_at=_utc(item.last_pulled_at),
        last_webhook_at=_utc(item.last_webhook_at), last_evidence_at=receipt,
        next_refresh_at=None if disconnected else state.next_refresh_at,
        latest_report_status=latest if latest in {"ingested", "ingest_error", "error", "pending", "ready"} else None,
    )


class InvalidCursor(ValueError):
    pass


async def read_activity(
    db: AsyncSession, *, before: UUID | None = None, item_id: UUID | None = None,
) -> Activity:
    now = datetime.now(UTC)
    environment = plaid_client.environment()
    enabled = plaid_client.enabled()
    owners = {}
    ids = {"application": set(), "dealer": set()}
    for kind in ids:
        for row in await db.execute(_owner_rows(kind, environment)):
            owner = _business(kind, row)
            owners[kind, owner.owner_id] = owner
            ids[kind].add(owner.owner_id)

    e = ConnectionEvent
    scope = and_(e.environment == environment, or_(*(
        and_(e.owner_kind == kind, e.owner_id.in_(values)) for kind, values in ids.items()
    )))
    keys = (e.owner_kind, e.owner_id, e.item_id)
    changes = {
        (kind, owner_id, bank): when for kind, owner_id, bank, when in await db.execute(
            select(*keys, func.max(e.created_at)).where(scope).group_by(*keys)
        )
    }
    connections = []
    linked = set()
    async for kind, owner_id, group, reports in plaid_monitoring.bank_groups(
        db, ids["application"], ids["dealer"], environment, include_retained=True,
    ):
        linked.add((kind, owner_id))
        for item in group:
            connections.append(_connection(
                owners[kind, owner_id], item, reports, changes.get((kind, owner_id, item.id)), enabled, now,
            ))
    # A deleted link can leave history but no item row. Do not mislabel it as never connected.
    missing = {}
    for (kind, owner_id, _bank), changed_at in changes.items():
        if (kind, owner_id) not in linked:
            missing[kind, owner_id] = max(missing.get((kind, owner_id), changed_at), changed_at)
    for key in owners.keys() - linked:
        changed = _utc(missing.get(key))
        connections.append(Connection(
            **owners[key].model_dump(), status="disconnected" if changed else "not_connected",
            last_change_at=changed, last_updated_at=changed,
        ))
    connections.sort(key=lambda c: (c.business_name.casefold(), c.owner_kind, str(c.owner_id), str(c.item_id)))

    if item_id:
        scope = and_(scope, e.item_id == item_id)
    if before:
        cursor = select(e.created_at).where(scope, e.id == before)
        if await db.scalar(cursor) is None:
            raise InvalidCursor
        at = cursor.correlate(None).scalar_subquery()
        scope = and_(scope, or_(e.created_at < at, and_(e.created_at == at, e.id < before)))
    rows = (await db.execute(
        select(*keys, e.id, e.institution_name, e.event_type, e.reason, e.created_at, e.email_state, e.emailed_at)
        .where(scope).order_by(e.created_at.desc(), e.id.desc()).limit(_PAGE_SIZE + 1)
    )).all()
    events = [ActivityEvent(
        **owners[row.owner_kind, row.owner_id].model_dump(), id=row.id, item_id=row.item_id,
        institution_name=_clean(row.institution_name), event_type=row.event_type, reason=_REASONS.get(row.reason),
        occurred_at=_utc(row.created_at), email_state=row.email_state, emailed_at=_utc(row.emailed_at),
    ) for row in rows[:_PAGE_SIZE]]
    _, primary = await alert_recipients(db)
    settings = get_settings()
    email = primary.email.strip() if primary else None
    ready = bool(
        environment == "production" and settings.app_env.lower() == "production"
        and settings.ses_from_address and email and valid_email(email) and not await is_suppressed(db, email)
    )
    return Activity(
        checked_at=now, environment=environment, plaid_enabled=enabled,
        email_recipient=email, email_ready=ready,
        connections=connections, events=events, has_more_events=len(rows) > _PAGE_SIZE,
    )
