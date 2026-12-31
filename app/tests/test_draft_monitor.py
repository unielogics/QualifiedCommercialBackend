"""Protected draft, real OTP state machine with fake delivery and no external services."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.concierge import DraftSuggestion
from app.models.ultraflex_draft import UltraFlexDraft
from app.services.concierge import draft_monitor as monitor
from app.services.concierge import draft_suggestion, state
from app.tests.test_draft_details import (
    PATH,
    PHONE,
    database,  # noqa: F401
    decision,
    staged_app,  # noqa: F401
    verified_review,
)


async def _accepted(x, agree):
    _, body = await decision(x, pilot_reminder=agree)
    result = await x.client.post(PATH, json=body)
    assert result.status_code == 200 and result.json()["applied"]
    row = await x.db.scalar(select(DraftSuggestion).execution_options(populate_existing=True))
    return dict(phone_e164=PHONE, event_key=row.event_key, now=datetime.now(UTC))


@pytest.mark.parametrize("opt_in", [True, False])
async def test_owner_monitor_requires_explicit_independent_permission(staged_app, opt_in):  # noqa: F811
    async with verified_review(staged_app) as x:
        args = await _accepted(x, opt_in)
        db = x.db
        assert await monitor.project(db, **args) == "business"
        for change in ({"phone_e164": "+12025550188"}, {"event_key": "0" * 64}):
            assert not await monitor.project(db, **(args | change))
        args["now"] += timedelta(seconds=599)
        assert not await monitor.project(db, **args, operation="due")
        args["now"] += timedelta(seconds=2)
        assert await monitor.project(db, **args, operation="due") == ("business" if opt_in else None)
        assert not await monitor.project(db, **args, operation="reserve", expected="bank")
        assert await monitor.project(
            db, **args, operation="reserve", expected="business"
        ) == ("business" if opt_in else None)
        await db.commit()
        assert not await monitor.project(db, **args, operation="reserve", expected="business")
        assert await monitor.project(db, **args) == "business"
        await draft_suggestion.revoke(db, phone_e164=PHONE, now=args["now"])
        await db.commit()
        assert not await monitor.project(db, **args)


@pytest.mark.parametrize("reason", ["edit", "wrong_phone", "stop", "expired", "submitted"])
async def test_recheck_wins_over_inflight_reminder(staged_app, reason):  # noqa: F811
    async with verified_review(staged_app, locale="es") as x:
        args = await _accepted(x, True)
        db = x.db
        args["now"] += timedelta(minutes=11)
        assert await monitor.project(db, **args, operation="due") == "business"
        draft = await db.scalar(select(UltraFlexDraft))
        if reason == "edit":
            draft.updated_at = args["now"]
        elif reason == "wrong_phone":
            draft.phone = "2025550199"
        elif reason == "stop":
            await draft_suggestion.revoke(db, phone_e164=PHONE, now=args["now"])
        elif reason == "expired":
            args["now"] += timedelta(minutes=45)
        else:
            draft.submitted_at = args["now"]
        await db.commit()
        assert not await monitor.project(db, **args, operation="reserve", expected="business")
        item = await db.get(DraftSuggestion, state.key(PHONE), populate_existing=True)
        assert not item.pilot_reserved_at


def test_upload_guidance_never_equates_connection_or_processing_with_receipt():
    progress = SimpleNamespace(next_step="banking", review=False, submitted=False, status={})
    assert monitor._step(progress) == "bank"
    progress.status.update(connection="connected", banking="in_progress")
    assert monitor._step(progress) == "processing"
    progress.status.update(banking="incomplete", statements="received")
    assert monitor._step(progress) == "bank_review"
    progress.next_step = "owner_documents"
    assert monitor._step(progress) == "documents"
    progress.next_step = "submit"
    assert monitor._step(progress) == "finish"
    progress.review = True
    assert not monitor._step(progress)
