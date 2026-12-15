"""In-app notices for newly completed Middesk products, in the sync transaction."""

from collections import defaultdict
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Role
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.services import application_profiles, notifications

_LABELS = {
    "verify": "Business verification",
    "web_analysis": "Web analysis",
    "industry_classification": "Industry classification",
    "tax_liens": "Federal and state tax liens",
    "ucc_liens": "UCC liens",
    "litigations": "Litigation",
    "bankruptcies": "Bankruptcy",
}


def _requester(run: MiddeskVerifyRun, key: str) -> UUID | None:
    if key == "verify":
        return run.requested_by_user_id

    # Provider-only orders can have an order ID but no local staff requester.
    claims = (run.research or {}).get("order_claims")
    claim = claims.get(key) if isinstance(claims, dict) else None
    requester = claim.get("requested_by") if isinstance(claim, dict) else None
    if requester is None and key == "ucc_liens":
        return run.ucc_requested_by_user_id
    try:
        return UUID(str(requester))
    except ValueError:
        return None


async def notify_completion(db: AsyncSession, run: MiddeskVerifyRun, *, completed: list[str]) -> None:
    """Group the sync's transitions by original requester and recheck access at delivery."""
    from app.services.middesk_verify import access_block

    by_user: dict[UUID, list[str]] = defaultdict(list)
    for key, label in _LABELS.items():
        if key in completed and (requester := _requester(run, key)):
            by_user[requester].append(label)
    if not by_user:
        return

    recipients = await db.scalars(
        select(User).where(
            User.id.in_(by_user),
            User.role.in_((Role.SUPER_ADMIN, Role.LOAN_EXEC)),
            User.account_status == "active",
            User.deleted_at.is_(None),
        ).execution_options(populate_existing=True)
    )
    for user in recipients:
        try:
            profile = await application_profiles.load_profile(db, run.profile_id, user)
        except HTTPException as exc:
            if exc.status_code in (403, 404):
                continue
            raise
        if not profile.intake_id or await access_block(db, profile, admin=user.role == Role.SUPER_ADMIN):
            continue
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        if not intake or intake.archived_at or intake.delete_requested_at:
            continue
        await notifications.notify_users(
            db,
            recipient_ids={user.id},
            event_type="middesk_research_ready",
            category="underwriting",
            title="Middesk results ready",
            body=" · ".join(by_user[user.id]) + ". Open Underwriting to review.",
            target_type="public_underwriting_intake",
            target_id=str(intake.id),
            # The Files router maps the evidence section to the Underwriting tab.
            deep_link=f"/files/{intake.id}?section=evidence",
            push=False,
            email=False,
        )
