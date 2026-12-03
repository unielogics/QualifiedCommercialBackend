"""Cheap, exact-profile projections for staff file tables.

These reads never create a profile or run a financial calculation. The Files
directory filters the materialized summaries before counting and pagination.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProfile

OpportunityFilter = Literal[
    "all", "opportunity", "improving", "needs_review", "pending", "unavailable", "watch"
]


def matches_filter(summary: dict[str, Any] | None, value: OpportunityFilter) -> bool:
    if value == "all":
        return True
    state = (summary or {}).get("state")
    if value == "unavailable":
        return not state or state in {"unavailable", "error"}
    return state == value


async def summaries_for_intakes(
    db: AsyncSession, intake_ids: list[UUID]
) -> dict[UUID, dict[str, Any]]:
    if not intake_ids:
        return {}
    from app.services.funding_opportunities import bulk_summaries

    profiles = (
        await db.execute(
            select(ApplicationProfile.intake_id, ApplicationProfile.id).where(
                ApplicationProfile.intake_id.in_(set(intake_ids))
            )
        )
    ).all()
    summaries = await bulk_summaries(db, [profile_id for _, profile_id in profiles])
    return {
        intake_id: summaries[profile_id]
        for intake_id, profile_id in profiles
        if profile_id in summaries
    }
