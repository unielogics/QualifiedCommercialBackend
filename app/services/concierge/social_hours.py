"""Optional inbound hours for the two native channels. No change to staff coverage."""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from app.config import get_settings
from app.models.ai_playbook import AIPlaybookTemplate as Playbook
from app.services.ai import working_hours
from app.services.concierge import response


async def _firm(db):
    # An empty override on a known firm row differs from a missing policy or
    # failed read. The general hours loader intentionally merges and defaults.
    rows = await db.execute(
        select(Playbook.status, Playbook.rules)
        .where(
            Playbook.owner_type == "funding",
            Playbook.playbook_type == "cadence",
            Playbook.product_key == "communication",
            Playbook.is_active.is_(True),
        )
        .limit(2)
    )
    records = rows.all()
    # is_active is the legacy soft-delete flag. Check publication after
    # counting active rows so a conflicting draft cannot be silently ignored.
    if len(records) != 1 or records[0].status != "published":
        return None
    return records[0].rules


def _allowed(rules, channel, now):
    if not isinstance(rules, dict):
        return False
    # With no firm schedule override, explicit operator approval of the social
    # switch adopts the standard inbound-only policy. Never infer approval from
    # an unrecognized, incomplete or restrictive schedule.
    hours = rules.get("working_hours", working_hours.default_working_hours())
    if not isinstance(hours, dict):
        return False
    normalized = working_hours.normalize({"working_hours": hours})
    if any(hours.get(k) != v for k, v in normalized.items()):
        return False
    if (
        any(
            not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", hours[key])
            for key in ("start_time", "end_time")
        )
        or hours["start_time"] == hours["end_time"]
    ):
        return False
    try:
        ZoneInfo(hours["timezone"])
    except (ValueError, ZoneInfoNotFoundError, OSError):
        return False
    return working_hours.evaluate(
        {"working_hours": hours}, channel=channel, is_client_initiated=True, now=now
    ).allow


async def permits(db, signal, now):
    # Only called after native signature, sender, scope and freshness checks.
    if signal.channel not in ("messenger", "instagram"):
        return False
    if not get_settings().concierge_social_inbound_after_hours:
        return await response.covered(db, now)
    return _allowed(await _firm(db), signal.channel, now)
