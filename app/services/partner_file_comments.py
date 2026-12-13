"""A deliberately published comment is separate from chat and internal notes."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.models.partner_file_comment import PartnerFileComment
from app.models.partner_workspace import PartnerFileLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.partner_file_comments import PartnerFileCommentHistory, PartnerFileCommentRead
from app.services import partner_workspace


async def read_for_company(db, intake_id: UUID, company_id: UUID) -> list[PartnerFileCommentRead]:
    """Call only after the file and exact company are authorized for this reader."""
    records = await db.scalars(
        select(PartnerFileComment)
        .where(PartnerFileComment.intake_id == intake_id, PartnerFileComment.company_id == company_id)
        .order_by(PartnerFileComment.created_at.desc(), PartnerFileComment.id.desc())
    )
    return [PartnerFileCommentRead.model_validate(row) for row in records]


async def _audience(db, user, intake_id: UUID, *, lock: bool = False):
    if user.role not in partner_workspace.DESK or not partner_workspace.live(user):
        raise HTTPException(403, "QC underwriting access is required")
    if lock:
        # Serialize publishing against reassignment and other writes on the exact intake.
        await db.scalar(select(Intake.id).where(Intake.id == intake_id).with_for_update())
        await db.scalar(
            select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == intake_id).with_for_update()
        )

    # Use the same eligibility and company as the submitted-file detail.
    from app.services.partner_submitted_files import file_row

    audience = await file_row(db, user, intake_id)
    return audience["company_id"], audience["company_name"]


async def history(db, user, intake_id: UUID) -> PartnerFileCommentHistory:
    company_id, company_name = await _audience(db, user, intake_id)
    return PartnerFileCommentHistory(
        company_id=company_id, company_name=company_name,
        items=await read_for_company(db, intake_id, company_id),
    )


async def post(db, user, intake_id: UUID, payload) -> PartnerFileCommentRead:
    company_id, _ = await _audience(db, user, intake_id, lock=True)
    if company_id != payload.expected_company_id:
        raise HTTPException(409, "The partner firm changed. Review the current recipient before posting.")

    existing = await db.scalar(select(PartnerFileComment).where(
        PartnerFileComment.intake_id == intake_id,
        PartnerFileComment.idempotency_key == payload.idempotency_key,
    ))
    if existing is not None:
        if (existing.company_id, existing.author_user_id, existing.body) != (company_id, user.id, payload.body):
            raise HTTPException(409, "This comment request was already used. Refresh before posting again.")
        return PartnerFileCommentRead.model_validate(existing)

    comment = PartnerFileComment(
        intake_id=intake_id, company_id=company_id, author_user_id=user.id,
        author_name=user.name.strip() or "Qualified Commercial", body=payload.body,
        idempotency_key=payload.idempotency_key, created_at=partner_workspace.now(),
    )
    db.add(comment)
    await db.flush()
    return PartnerFileCommentRead.model_validate(comment)
