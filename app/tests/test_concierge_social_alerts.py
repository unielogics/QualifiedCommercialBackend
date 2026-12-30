"""Exercise the real bell read boundary with the synthetic owner/colleague roster."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.enums import Role
from app.models.concierge import ResponseAlert
from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference
from app.models.notification import Notification
from app.routers.notifications import list_notifications, mark_notification_read
from app.services import notifications
from app.services.concierge import social_alerts
from app.services.notification_groups import LEAD_ALERT_TARGET
from app.tests.test_concierge_claude_alerts import _staff
from app.tests.test_concierge_claude_alerts import case as case
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database


async def _list(db, user, scope=None):
    return await list_notifications(
        user=user, db=db, status_filter="unread", limit=30, offset=0, group=None, scope=scope
    )


@pytest.mark.parametrize("locale,marker", [("en", "Do not retry"), ("es", "No reintente")])
async def test_hold_alert_no_retry_or_rerouting(db, case, locale, marker):
    case.owner.ui_locale = locale
    case.pref.channel = "bell"
    await db.commit()
    assert await social_alerts.notify(db, "instagram", hold=True)
    await db.commit()
    (item,) = (await _list(db, case.owner)).items
    assert "Instagram" in item.body and marker in item.body
    assert item.channels == ["in_app"] and not item.deep_link
    assert (await _list(db, case.colleague)).total == 0


@pytest.mark.parametrize("locale,preference", [("en", "both"), ("es", "bell")])
async def test_owner_bell_only_and_scoped_visibility(db, case, locale, preference):
    case.owner.ui_locale = locale
    case.pref.channel = preference
    await db.commit()
    for channel in ("messenger", "instagram", "whatsapp"):
        assert await social_alerts.notify(db, channel)
    await db.commit()

    visible = await _list(db, case.owner)
    assert visible.unread_count == visible.total == len(visible.items) == 3
    assert visible.unread_counts == {"sms": 0, "email": 0, "general": 3}
    assert (await _list(db, case.colleague)).total == 0
    assert (await _list(db, case.owner, "field_desk")).total == 0
    assert {row.body for row in visible.items} == (
        {
            "Review a new Messenger request in Meta Business Suite.",
            "Review a new Instagram request in Meta Business Suite.",
            "Review a new request in WhatsApp Business.",
        }
        if locale == "en"
        else {
            "Revise una nueva solicitud de Messenger en Meta Business Suite.",
            "Revise una nueva solicitud de Instagram en Meta Business Suite.",
            "Revise una nueva solicitud en WhatsApp Business.",
        }
    )
    for row in visible.items:
        assert row.title == (
            "New request to review" if locale == "en" else "Nueva solicitud para revisar"
        )
        assert row.event_type == "concierge_social_alert"
        assert row.recipient_user_id == case.owner.id
        assert row.priority == "high" and row.channels == ["in_app"]
        assert row.target_type == LEAD_ALERT_TARGET and row.target_id is None
        assert row.deep_link is None and row.meta == {} and row.batch_key is None
        assert row.pushed_at is None and row.emailed_at is None
    assert not await db.scalar(select(LeadAlertDelivery))
    assert not await db.scalar(select(ResponseAlert))
    assert case.signal.call_count == 3
    for call in case.signal.call_args_list:
        signal = call.args[0]
        assert signal["type"] == "notification.created"
        assert signal["audiences"] == [f"user:{case.owner.id}"]
        assert case.owner.email not in str(signal) and "body" not in signal

    item = visible.items[0]
    with pytest.raises(HTTPException) as denied:
        await mark_notification_read(item.id, user=case.colleague, db=db)
    assert denied.value.status_code == 404
    case.owner.role = Role.LOAN_EXEC
    await db.commit()
    assert not (await _list(db, case.owner)).items
    with pytest.raises(HTTPException) as demoted:
        await mark_notification_read(item.id, user=case.owner, db=db)
    assert demoted.value.status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        "off",
        "center_off",
        "no_owner",
        "unknown",
        "ambiguous",
        "invalid_roster",
        "backup_only",
        "suspended",
        "deleted",
        "pending",
        "unbound",
        "loan_exec",
        "no_funding",
        "no_preference",
        "email_only",
        "stale_opt_in",
    ],
)
async def test_unavailable_owner_never_falls_back_to_team(db, case, monkeypatch, change):
    owner, cfg = case.owner, case.cfg
    if change == "off":
        cfg.concierge_enabled = False
    elif change == "center_off":
        cfg.lead_response_enabled = False
    elif change == "no_owner":
        cfg.primary_super_admin_email = " "
    elif change == "unknown":
        cfg.primary_super_admin_email = "missing@example.test"
    elif change == "ambiguous":
        db.add(_staff(owner.email.upper()))
    elif change == "invalid_roster":
        cfg.lead_response_duty_ids = f"{owner.id},invalid"
    elif change == "backup_only":
        cfg.lead_response_duty_ids = str(case.colleague.id)
        cfg.lead_response_backup_ids = str(owner.id)
    elif change == "suspended":
        owner.account_status = "suspended"
    elif change == "deleted":
        owner.deleted_at = datetime.now(UTC)
    elif change == "pending":
        owner.clerk_id = "pending:fake"
    elif change == "unbound":
        owner.clerk_id = None
    elif change == "loan_exec":
        owner.role = Role.LOAN_EXEC
    elif change == "no_funding":
        monkeypatch.setattr(social_alerts, "has_product_access", lambda *_: False)
    elif change == "no_preference":
        await db.delete(case.pref)
    elif change == "email_only":
        case.pref.channel = "email"
    elif change == "stale_opt_in":
        await db.execute(
            update(LeadAlertPreference)
            .where(LeadAlertPreference.user_id == owner.id)
            .values(new_leads=False)
            .execution_options(synchronize_session=False)
        )
    await db.commit()
    assert not await social_alerts.notify(db, "instagram")
    assert not await db.scalar(select(Notification))
    case.signal.assert_not_called()


async def test_untrusted_channel_and_missing_notification(db, case, monkeypatch, caplog):
    notify = AsyncMock(return_value=[])
    monkeypatch.setattr(notifications, "notify_users", notify)
    bad = "instagram https://example.invalid/unsafe"
    for channel in (bad, "WhatsApp", "sms", "messenger ", "", [], None):
        assert not await social_alerts.notify(db, channel)
    notify.assert_not_called()
    assert bad not in caplog.text
    assert not await social_alerts.notify(db, "whatsapp")
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["email"] is notify.await_args.kwargs["push"] is False
    assert notify.await_args.kwargs["recipient_ids"] == {case.owner.id}


async def test_rollback_discards_bell(db, case):
    assert await social_alerts.notify(db, "messenger")
    assert await db.scalar(select(Notification))
    # SQLite invalidates immediately. PostgreSQL uses transactional pg_notify.
    case.signal.assert_called_once()
    await db.rollback()
    assert not await db.scalar(select(Notification))
