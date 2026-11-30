"""The property a real-estate file is about.

A real-estate application has no operating business to describe: there are no
employees, no industry and no website to ask a property investor for. What it
has instead is a property, so that is what a new real-estate file states where
other files state a business profile (see ``business_profile.applies_to``).

The address has one home, ``intake_state["funding_review_basics"]
["target_property_address"]``, which the loan application's prefill, the
prequalification gate and the PDFs already read. The real-estate schedule
(``asset_rows``) carries the same property as a row, so a change to the address
moves that row with it and leaves every other property on the schedule alone.
"""

from __future__ import annotations

from typing import Any

MAX_ADDRESS = 320

#: Said when a new real-estate application arrives without one.
REQUIRED_MESSAGE = "Enter the property address. A real estate application starts from the property."

_SUBJECT_NOTE = "Subject property"


def clean(raw: Any) -> str | None:
    """The address as one line, or None when nothing was typed."""
    text = " ".join(str(raw or "").split())
    return text[:MAX_ADDRESS] or None


def _key(address: Any) -> str:
    return (clean(address) or "").casefold()


def _basics(intake: Any) -> dict[str, Any]:
    state = getattr(intake, "intake_state", None)
    basics = state.get("funding_review_basics") if isinstance(state, dict) else None
    return basics if isinstance(basics, dict) else {}


def of_intake(intake: Any) -> str | None:
    """The property address this file states, or None when it has none yet."""
    return clean(_basics(intake).get("target_property_address"))


def record(intake: Any, address: Any) -> bool:
    """Set (or clear) the file's property address. True when it changed.

    The schedule row for the same property follows: the row that held the old
    address, or the first row when it has no address of its own yet. A schedule
    whose first row is a different property is not touched, because that row is
    another property the client owns and not this one under an old spelling.
    """
    wanted = clean(address)
    previous = of_intake(intake)
    if wanted == previous:
        return False
    state = dict(getattr(intake, "intake_state", None) or {})
    basics = dict(_basics(intake))
    basics["target_property_address"] = wanted
    state["funding_review_basics"] = basics
    intake.intake_state = state

    rows = [dict(row) for row in (getattr(intake, "asset_rows", None) or []) if isinstance(row, dict)]
    match = next((row for row in rows if previous and _key(row.get("address")) == _key(previous)), None)
    if match is None and rows and not clean(rows[0].get("address")):
        match = rows[0]
    if match is not None:
        match["address"] = wanted
        intake.asset_rows = rows
    elif wanted and not rows:
        intake.asset_rows = [{"address": wanted, "notes": _SUBJECT_NOTE}]
    return True
