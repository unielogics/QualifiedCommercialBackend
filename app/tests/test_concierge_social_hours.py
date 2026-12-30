"""Synthetic native inbound turns only. No external requests."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.ai import working_hours
from app.services.concierge import social_hours as hours
from app.services.concierge import social_inbound as svc
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import system as system

WEEKEND = datetime(2026, 12, 27, 7, 0, tzinfo=UTC)


@pytest.mark.parametrize("channel", ["messenger", "instagram"])
def test_explicit_response_hours_keep_firm_overrides(channel):
    assert not working_hours.is_within_window({}, WEEKEND)
    assert hours._allowed({}, channel, WEEKEND)
    for policy in ("portal_replies_only", "block_all"):
        schedule = working_hours.default_working_hours()
        schedule["after_hours_rule"] = policy
        config = {"working_hours": schedule}
        assert not hours._allowed(config, channel, WEEKEND)
        assert hours._allowed(config, channel, WEEKEND + timedelta(hours=31))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {"working_hours": None},
        {"working_hours": {}},
        *[
            {"working_hours": {**working_hours.default_working_hours(), key: value}}
            for key, value in (
                ("timezone", "incorrect"),
                ("start_time", "29:30"),
                ("end_time", "09:00"),
                ("working_days", ["Mon", 5]),
                ("after_hours_rule", "all"),
            )
        ],
    ],
)
def test_unknown_or_damaged_hours_block(bad):
    assert not hours._allowed(bad, "instagram", WEEKEND)


@pytest.mark.parametrize("rows", [[], [{}, {}]])
async def test_missing_or_ambiguous_firm_cannot_authorize(rows):
    db = AsyncMock()
    db.scalars.return_value = Mock(all=Mock(return_value=rows))
    assert await hours._firm(db) is None


@pytest.fixture
def offhours(system, monkeypatch):
    monkeypatch.setattr(system.cfg, "concierge_social_inbound_after_hours", True)
    svc.response.covered.return_value = False
    monkeypatch.setattr(hours, "_firm", AsyncMock(return_value={}))
    return system


@pytest.mark.parametrize(
    "channel,language,question", [("messenger", "en", "next"), ("instagram", "es", "siguiente")]
)
async def test_after_hours_file_reply_offers_no_outbound_permission(
    offhours, channel, language, question
):
    x = offhours
    await x.connect(channel, language)
    for _ in range(2):
        assert await x.incoming(question, channel=channel) == 200
    x.model.assert_awaited_once()
    x.send.assert_awaited_once()
    assert x.send.await_args.kwargs["channel"] == channel
    assert not await svc.response.covered(None, WEEKEND)
    assert not x.cfg.concierge_automation


@pytest.mark.parametrize("text", ["call me", "HUMAN", "STOP", "income $1234", "approved?", ""])
async def test_no_night_reply_to_unsafe_turn(offhours, text):
    x = offhours
    await x.incoming(text, channel="instagram")
    x.model.assert_not_awaited()
    x.send.assert_not_awaited()


@pytest.mark.parametrize("block", ["hours", "switch", "account", "staff"])
async def test_authority_rechecked_after_inference(offhours, block):
    x = offhours
    await x.connect()

    async def change(progress, locale, intent):
        if block == "hours":
            hours._firm.return_value = None
        elif block == "switch":
            x.cfg.concierge_social_inbound_after_hours = False
        elif block == "account":
            x.cfg.concierge_social_messenger_cleared_until = None
        else:
            await x.incoming("staff", "echo", echo=True)
        return await x.answer(progress, locale, intent)

    x.model.side_effect = change
    assert await x.incoming() == 200
    x.model.assert_awaited_once()
    x.send.assert_not_awaited()


async def test_unverified_or_expired_never_reaches_night_policy(offhours):
    x = offhours
    assert await x.incoming("PLAYBOOK", invalid=True) == 403
    x.cfg.concierge_social_instagram_cleared_until = None
    await x.incoming("GUÍA", channel="instagram")
    hours._firm.assert_not_awaited()
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
