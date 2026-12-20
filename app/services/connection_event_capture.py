"""Capture the committed effect of Plaid ORM writes in the same transaction.

Link, reconciliation and offboarding can each flush several intermediate
states. Keep the first database state per item and compare it once at the
outer commit. Nothing here contacts Plaid or sends a notification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import chain
from uuid import UUID, uuid4

from sqlalchemy import event, inspect, select
from sqlalchemy.engine import Connection, Row
from sqlalchemy.orm import Session

from app.db import Base
from app.models.connection_event import ConnectionEvent

_SOURCES = {
    "application": ("application_plaid_items", "application_bank_consents", "profile_id"),
    "dealer": ("dos_plaid_items", "dos_bank_consent", "dealer_id"),
}
_TABLES = {name: kind for kind, (items, grants, _) in _SOURCES.items() for name in (items, grants)}
_KEY = "plaid_connection_changes"
_TERMINAL = {"removed", "revoked"}
_WARNINGS = {"pending_disconnect", "pending_expiration"}
_REPAIR = {
    "item_login_required", "item_locked", "invalid_credentials", "invalid_access_token",
    "user_account_revoked", "no_bank_accounts", *_WARNINGS,
    "additional_consent_required", "consent_expired", "item_not_found",
}
_INFORMATIONAL = {
    "new_accounts_available", "add_assets", "add_statements", "add_products", "statements_unavailable",
}


@dataclass
class _Changes:
    items: dict[tuple[str, UUID], Row | None] = field(default_factory=dict)
    grants: dict[tuple[str, UUID], bool | None] = field(default_factory=dict)


def _repair(item: Row) -> str | None:
    reason = item.update_mode_reason
    if reason in _REPAIR:
        return reason
    # Sync failures without an update-mode reason are retried automatically.
    # Never persist a free-form provider error or an unrecognised code.
    if item.status == "error" and reason and reason not in _INFORMATIONAL:
        return "item_error"
    return None


def _transition(
    old: Row | None, new: Row | None, previous_grant: bool | None, current_grant: bool | None,
) -> tuple[str, str | None] | None:
    if new is None or new.status in _TERMINAL:
        if old is None or old.status in _TERMINAL:
            return None
        if new is not None and new.status == "revoked":
            return "revoked", "user_permission_revoked"
        return "disconnected", None
    if previous_grant is True and current_grant is False:
        return "revoked", "consent_withdrawn"
    repair = _repair(new)
    prior_repair = _repair(old) if old is not None and old.status not in _TERMINAL else None
    # A renewal warning becoming a hard failure matters, but duplicate
    # callbacks and equivalent error code changes do not warrant another alert.
    if repair and (not prior_repair or (prior_repair in _WARNINGS and repair not in _WARNINGS)):
        return "reconnect_required", repair
    if old is None:
        return "connected", None
    if not repair and new.status == "active" and new.update_mode_reason != "new_accounts_available":
        if old.status in _TERMINAL or prior_repair:
            return "reconnected", None
        if previous_grant is False and current_grant is True:
            return "reconnected", "consent_restored"
    if new.auto_refresh != old.auto_refresh:
        return ("resumed" if new.auto_refresh else "paused"), None
    return None


def _affected(session: Session):
    for obj in chain(session.new, session.dirty, session.deleted):
        name = getattr(obj, "__tablename__", None)
        if name not in _TABLES:
            continue
        kind = _TABLES[name]
        is_item = name == _SOURCES[kind][0]
        fields = ("status", "update_mode_reason", "auto_refresh") if is_item else ("granted", "revoked_at")
        state = inspect(obj)
        if state.pending or obj in session.deleted or any(state.attrs[f].history.has_changes() for f in fields):
            yield kind, is_item, obj


def _grant(conn: Connection, kind: str, owner_id: UUID) -> bool | None:
    _, table, owner = _SOURCES[kind]
    c = Base.metadata.tables[table].c
    row = conn.execute(
        select(c.granted, c.revoked_at).where(c[owner] == owner_id)
        .order_by(c.created_at.desc(), c.id.desc()).limit(1)
    ).first()
    return None if row is None else row.granted and row.revoked_at is None


def _items(kind: str):
    table, _, owner = _SOURCES[kind]
    c = Base.metadata.tables[table].c
    return select(
        c.id, c[owner].label("owner_id"), c.environment, c.status, c.update_mode_reason,
        c.auto_refresh, c.institution_name, c.item_id.label("provider_id"),
    )


@event.listens_for(Session, "before_flush")
def _remember(session, flush_context, instances):
    for kind, is_item, obj in _affected(session):
        tx = session.get_nested_transaction() or session.get_transaction()
        changes = session.info.setdefault(_KEY, {}).setdefault(tx, _Changes())
        table, _, owner = _SOURCES[kind]
        c = Base.metadata.tables[table].c
        if is_item:
            if obj in session.new:
                # SQLAlchemy normally generates this UUID during INSERT.
                obj.id = obj.id or uuid4()
                changes.items.setdefault((kind, obj.id), None)
                continue
            if (kind, obj.id) in changes.items:
                continue
            predicate = c.id == obj.id
        else:
            owner_id = getattr(obj, owner)
            if (kind, owner_id) in changes.grants:
                continue
            predicate = c[owner] == owner_id
        # Read committed values under the write lock, not potentially stale
        # ORM history. Concurrent repeats of a webhook see the first result.
        conn = session.connection()
        for row in conn.execute(_items(kind).where(predicate).order_by(c.id).with_for_update()):
            changes.items.setdefault((kind, row.id), row)
        if not is_item:
            changes.grants[kind, owner_id] = _grant(conn, kind, owner_id)


@event.listens_for(Session, "before_commit")
def _capture(session):
    if session.in_nested_transaction() or (_KEY not in session.info and not any(_affected(session))):
        return
    session.flush()
    changes = session.info.get(_KEY, {}).pop(session.get_transaction(), None)
    if not changes or not changes.items:
        return
    conn = session.connection()
    current = {}
    for kind, (table, _, _) in _SOURCES.items():
        ids = [key for source, key in changes.items if source == kind]
        if ids:
            for row in conn.execute(_items(kind).where(Base.metadata.tables[table].c.id.in_(ids))):
                current[kind, row.id] = row
    grants = {key: _grant(conn, *key) for key in changes.grants}
    # A handoff moving the same live provider Item between adapters is not
    # a disconnect followed by a connect. Provider IDs never enter the outbox.
    moved = {
        (row.environment, row.provider_id) for row in changes.items.values()
        if row is not None and row.status not in _TERMINAL
    } & {
        (row.environment, row.provider_id) for key, row in current.items()
        if changes.items[key] is None and row.status not in _TERMINAL
    }
    for key, old in changes.items.items():
        new = current.get(key)
        item = new if new is not None else old
        if item is None or (item.environment, item.provider_id) in moved:
            continue
        owner = (key[0], item.owner_id)
        change = _transition(old, new, changes.grants.get(owner), grants.get(owner))
        if change:
            # The Link label is client-supplied. Do not copy a misplaced
            # Plaid token or provider identifier into the notification log.
            label = item.institution_name or ""
            if item.provider_id in label or re.search(r"(?i)(?:access|link|public|processor|assets?)-(?:sandbox|production|development)-", label):
                label = ""
            session.add(ConnectionEvent(
                owner_kind=key[0], owner_id=item.owner_id, item_id=item.id, environment=item.environment,
                institution_name=label or None, event_type=change[0], reason=change[1],
            ))


@event.listens_for(Session, "after_commit")
def _release_savepoint(session):
    nested = session.get_nested_transaction()
    pending = session.info.get(_KEY, {})
    if nested is not None and nested in pending:
        child = pending[nested]
        parent = pending.setdefault(nested.parent, _Changes())
        parent.items = child.items | parent.items
        parent.grants = child.grants | parent.grants


@event.listens_for(Session, "after_transaction_end")
def _forget(session, transaction):
    if transaction.parent is None:
        session.info.pop(_KEY, None)
    elif transaction.nested and _KEY in session.info:
        session.info[_KEY].pop(transaction, None)
        if not session.info[_KEY]:
            session.info.pop(_KEY)
