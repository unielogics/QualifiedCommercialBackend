"""Read-only saved-form receipts, distinct from accepted financial figures."""

from fastapi import HTTPException
from sqlalchemy import select

from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)

KINDS = ("pfs", "debt_schedule", "p_and_l", "balance_sheet", "real_estate_schedule", "operating_plan")


def project(family, version, draft, *, kind):
    """An existing draft needs the existing form, not another document request.

    No body, private note, owner identity or review receipt is returned. This
    is presence, never completion, source acceptance or adjustment approval.
    """
    from app.services import financial_workspace as workspace

    published = bool(version is not None and version.body)
    saved = changed = False
    if draft is not None:
        body = draft.body if isinstance(draft.body, dict) else {}
        try:
            clean = workspace.validate_body(kind, body)
            if kind == "operating_plan":
                from app.services import operating_plan_schema
                if operating_plan_schema.is_v2(body):
                    from app.schemas.earnings_plan_v2 import empty_body
                    empty = empty_body()
                else:
                    empty = workspace.empty_body(kind)
            else:
                empty = workspace.empty_body(kind)
            populated = clean != workspace.validate_body(kind, empty)
            changed = not published or clean != workspace.validate_body(kind, version.body)
        except (ValueError, TypeError, HTTPException):
            # A retained malformed legacy draft belongs in its existing form
            # for correction; it cannot establish current financial authority.
            populated = bool(body)
            changed = True
        saved = bool((draft.revision or 0) > 0 or populated)
    state = "working_draft" if saved and changed else (
        "client_submitted" if published and version.status == "client_submitted" else
        "published" if published else "not_started"
    )

    def stamp(value):
        return value.isoformat() if value is not None else None

    return {"kind": kind, "state": state,
        "family_id": str(family.id) if family is not None else None,
        "draft_revision": draft.revision if draft is not None else None,
        "draft_updated_at": stamp(draft.updated_at) if draft is not None else None,
        "published_version_id": str(version.id) if published else None,
        "published_saved_at": stamp(version.created_at) if published else None,
        "has_saved_draft": saved, "has_published_version": published}


async def for_profile(db, profile_id):
    """One exact-profile batch; never materialize or seed a workspace on GET."""
    result = {kind: [] for kind in KINDS}
    if not isinstance(getattr(db, "info", None), dict):
        return result
    rows = (await db.execute(select(FinancialFormFamily, FinancialFormVersion, FinancialFormDraft)
        .outerjoin(FinancialFormVersion, FinancialFormFamily.current_version_id == FinancialFormVersion.id)
        .outerjoin(FinancialFormDraft, FinancialFormDraft.family_id == FinancialFormFamily.id)
        .where(FinancialFormFamily.profile_id == profile_id, FinancialFormFamily.kind.in_(KINDS))
        .order_by(FinancialFormFamily.created_at.desc(), FinancialFormFamily.id.desc()))).all()
    for family, version, draft in rows:
        # A corrupt cross-family pointer must not borrow another form's state.
        if version is not None and version.family_id != family.id:
            version = None
        result[family.kind].append(project(family, version, draft, kind=family.kind))
    return result
