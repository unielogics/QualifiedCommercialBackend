"""Synthetic SQLite proof for Claude notices. No provider, email or handset."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.enums import Role
from app.models.concierge import ClaudeCycle, Event, ResponseAlert
from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference
from app.models.notification import Notification
from app.models.user import User
from app.services import communication_events, notifications, push
from app.services.concierge import claude_alerts, claude_budget
from app.services.notification_groups import LEAD_ALERT_TARGET, recipient_scope
from app.tests.test_concierge_claude_identity import IDS
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database


def _staff(email):
    return User(
        id=uuid4(),
        email=email,
        name="Synthetic private name",
        phone="+12025550177",
        clerk_id="user_" + uuid4().hex,
        role=Role.SUPER_ADMIN,
    )


@pytest.fixture
async def case(db, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external delivery")

    for module, attr in (
        (notifications, "fire_and_forget_push"),
        (notifications, "_send_notification_email"),
        (push, "send_lead_response_alert"),
        (push, "_ensure_fcm"),
        (push, "_ensure_apns"),
        (push, "_ensure_response_apns"),
    ):
        monkeypatch.setattr(module, attr, forbidden)
    signal = Mock()
    monkeypatch.setattr(communication_events.broker, "dispatch", signal)
    owner = _staff("primary@example.test")
    colleague = _staff("colleague@example.test")
    pref = LeadAlertPreference(user_id=owner.id, new_leads=True, channel="both")
    db.add_all(
        [
            owner,
            colleague,
            pref,
            LeadAlertPreference(user_id=colleague.id, new_leads=True, channel="bell"),
        ]
    )
    await db.commit()
    cfg = get_settings()
    for name, value in {
        "concierge_enabled": True,
        "lead_response_enabled": True,
        "lead_response_push_enabled": True,
        "lead_response_duty_ids": f"{colleague.id},{owner.id}",
        "lead_response_backup_ids": str(colleague.id),
        "primary_super_admin_email": " PRIMARY@EXAMPLE.TEST ",
        "primary_super_admin_emails": colleague.email,
    }.items():
        monkeypatch.setattr(cfg, name, value)
    return SimpleNamespace(owner=owner, colleague=colleague, pref=pref, signal=signal, cfg=cfg)


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_thresholds_and_failures_are_owner_only_and_in_app(db, case, locale):
    case.owner.ui_locale = locale
    if locale == "es":
        case.pref.channel = "bell"
        case.cfg.lead_response_push_enabled = False
    await db.commit()
    reasons = ("50", "75", "80", "90", "budget", "provider", "setup", "exhausted")
    for reason in reasons:
        assert await claude_alerts.notify(db, reason) is True
    await db.commit()

    rows = list(await db.scalars(select(Notification)))
    assert len(rows) == len(reasons) == len({r.body for r in rows})
    assert not await db.scalar(select(Notification).where(recipient_scope(case.colleague)))
    for row in rows:
        assert row.recipient_user_id == case.owner.id
        assert row.event_type == "concierge_claude_alert"
        assert row.target_type == LEAD_ALERT_TARGET and row.target_id is None
        assert row.channels == ["in_app"] and not row.pushed_at and not row.emailed_at
        assert row.meta == {} and not row.batch_key
        assert row.deep_link == "/messages?view=response"
        content = row.title + row.body + row.deep_link
        assert "Claude" in content
        for private in (
            case.owner.email,
            case.owner.phone,
            case.owner.name,
            case.owner.clerk_id,
            str(case.owner.id),
            case.colleague.email,
            case.cfg.primary_super_admin_email,
        ):
            assert private not in content
    (low,) = [r for r in rows if "20%" in r.body]
    assert low.priority == "high"
    assert "Claude Max" in low.title
    assert ("QC estima" if locale == "es" else "QC estimates") in low.body
    assert ("saldo compartido" if locale == "es" else "shared balance") in low.body
    for level in ("50", "75", "90"):
        (threshold,) = [r for r in rows if f"{level}%" in r.body]
        assert ("gasto inicial" if locale == "es" else "starting spend") in threshold.body
        assert threshold.priority == ("high" if level == "90" else "medium")
    assert case.signal.call_count == len(reasons)
    for call in case.signal.call_args_list:
        signal = call.args[0]
        assert signal["type"] == "notification.created"
        assert signal["audiences"] == [f"user:{case.owner.id}"]
        assert "Claude" not in str(signal) and case.owner.email not in str(signal)
    for model in (ResponseAlert, LeadAlertDelivery, Event):
        assert not await db.scalar(select(model))
    # Historical notices retain the existing super-admin-only read boundary.
    case.owner.role = Role.LOAN_EXEC
    await db.commit()
    assert not await db.scalar(select(Notification).where(recipient_scope(case.owner)))


@pytest.mark.parametrize(
    "change",
    [
        "missing_owner",
        "unconfigured",
        "ambiguous",
        "backup_only",
        "malformed_duty",
        "no_duty",
        "deleted",
        "suspended",
        "unbound",
        "pending",
        "loan_exec",
        "client",
        "funding",
        "no_preference",
        "opt_out",
        "email_only",
        "unknown_channel",
        "center_off",
        "concierge_off",
    ],
)
async def test_no_broadcast_or_substitute_when_owner_unavailable(db, case, change, monkeypatch):
    cfg, owner = case.cfg, case.owner
    if change == "missing_owner":
        cfg.primary_super_admin_email = "unmatched@example.test"
    elif change == "unconfigured":
        cfg.primary_super_admin_email = " "
    elif change == "ambiguous":
        db.add(_staff(owner.email.upper()))
    elif change == "backup_only":
        cfg.lead_response_duty_ids = str(case.colleague.id)
        cfg.lead_response_backup_ids = str(owner.id)
    elif change == "malformed_duty":
        cfg.lead_response_duty_ids = f"{owner.id},bad"
    elif change == "no_duty":
        cfg.lead_response_duty_ids = ""
    elif change == "deleted":
        owner.deleted_at = datetime.now(UTC)
    elif change == "suspended":
        owner.account_status = "suspended"
    elif change in ("unbound", "pending"):
        owner.clerk_id = None if change == "unbound" else "pending:unverified"
    elif change in ("loan_exec", "client"):
        owner.role = Role.LOAN_EXEC if change == "loan_exec" else Role.CLIENT
    elif change == "funding":
        monkeypatch.setattr(claude_alerts, "has_product_access", lambda user, product: False)
    elif change == "no_preference":
        await db.delete(case.pref)
    elif change == "opt_out":
        # Leave a stale opt-in in the session's identity map.
        await db.execute(
            update(LeadAlertPreference)
            .where(LeadAlertPreference.user_id == owner.id)
            .values(new_leads=False)
            .execution_options(synchronize_session=False)
        )
    elif change in ("email_only", "unknown_channel"):
        case.pref.channel = "email" if change == "email_only" else "other"
    elif change == "center_off":
        cfg.lead_response_enabled = False
    elif change == "concierge_off":
        cfg.concierge_enabled = False
    await db.commit()
    assert await claude_alerts.notify(db, "exhausted") is False
    assert await claude_alerts.notify(db, "80") is False
    assert not await db.scalar(select(Notification))
    case.signal.assert_not_called()


async def test_persist_low_balance_until_primary_is_available(db, case, monkeypatch):
    now = datetime.now(UTC)
    end = now + timedelta(days=5)
    cfg = case.cfg
    for name, value in {
        "concierge_claude_expires_at": end,
        "concierge_claude_max_only_until": end,
        "concierge_claude_max_organization_id": IDS["organization_id"],
        "concierge_claude_opening_cents": 8000,
        "concierge_claude_wif_enabled": True,
        **{"concierge_claude_wif_" + k: v for k, v in IDS.items()},
    }.items():
        monkeypatch.setattr(cfg, name, value)
    case.pref.new_leads = False
    await db.commit()
    await claude_budget.maintain(db, now)
    await db.commit()
    assert not await db.scalar(select(Notification))
    assert (await db.scalar(select(ClaudeCycle))).pending == "80"
    case.signal.assert_not_called()
    case.pref.new_leads = True
    await db.commit()
    for seconds in (59, 60, 61, 120):
        await claude_budget.maintain(db, now + timedelta(seconds=seconds))
        await db.commit()
    (row,) = list(await db.scalars(select(Notification)))
    assert row.recipient_user_id == case.owner.id and "20%" in row.body
    assert row.channels == ["in_app"] and not row.pushed_at and not row.emailed_at
    assert not await db.scalar(select(Notification).where(recipient_scope(case.colleague)))
    case.signal.assert_called_once()
    assert (await db.scalar(select(ClaudeCycle))).notices == "80"


async def test_reject_unknown_input_and_no_notice_result(db, case, monkeypatch, caplog):
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr(notifications, "notify_users", mock)
    bad = "provider:private-test-payload@example.test"
    for reason in (bad, "100", "90%", " setup", "", None, []):
        assert await claude_alerts.notify(db, reason) is False
    assert bad not in caplog.text
    mock.assert_not_called()
    assert await claude_alerts.notify(db, "setup") is False
    mock.assert_awaited_once()
    assert mock.await_args.kwargs["push"] is mock.await_args.kwargs["email"] is False
    assert mock.await_args.kwargs["recipient_ids"] == {case.owner.id}
    case.signal.assert_not_called()


async def test_bell_rollback_is_owned_by_caller(db, case):
    assert await claude_alerts.notify(db, "provider") is True
    assert await db.scalar(select(Notification))
    await db.rollback()
    assert not await db.scalar(select(Notification))
