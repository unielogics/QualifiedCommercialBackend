"""Staff-only file and funded-loan attachments, scoped to an immutable terms version."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import HTTPException, Response
from sqlalchemy import literal, select, union_all, update
from sqlalchemy.orm import load_only

from app.models.application_terms import ApplicationTermSheet
from app.models.production_package import ProductionTermSheet
from app.services import file_contacts, term_ledger_pdf

TermKind = Literal["application_term_sheet", "production_term_sheet"]
DocumentKind = Literal["collateral_schedule", "investment_closing_costs"]
MODELS = {
    "application_term_sheet": ApplicationTermSheet,
    "production_term_sheet": ProductionTermSheet,
}
SNAPSHOTS = {"collateral_schedule": "collateral", "investment_closing_costs": "deal_budget"}
SNAPSHOT_MARKERS = {"collateral_schedule": "enabled", "investment_closing_costs": "rows"}


def _data(sheet, term_kind, name):
    if term_kind == "production_term_sheet":
        return (sheet.extra or {}).get(name)
    return getattr(sheet, name, None)


def _layout(sheet, term_kind, kind, business_name=None):
    prefix = SNAPSHOTS[kind]
    snapshot = _data(sheet, term_kind, f"{prefix}_snapshot")
    if (
        not isinstance(snapshot, dict)
        or snapshot.get(SNAPSHOT_MARKERS[kind]) is None
        or _data(sheet, term_kind, f"{prefix}_revision") is None
    ):
        raise HTTPException(404, "This terms version has no recorded schedule for this document")
    return term_ledger_pdf.print_layout(
        kind,
        snapshot=snapshot,
        calculation=_data(sheet, term_kind, "deal_budget_calculation") or {},
        term_kind=term_kind,
        profile_id=sheet.profile_id,
        version=sheet.version,
        business_name=business_name,
    )


async def archive_new_sheet(db, profile, sheet, term_kind):
    """Stage both PDF attachments in the same transaction as the new version."""
    business = None
    if any(getattr(profile, key, None) for key in ("intake_id", "dealer_id", "client_id")):
        business = file_contacts.business_label(await file_contacts.load_sources(db, profile))
        if business == "your application":
            business = None
    layouts = {kind: _layout(sheet, term_kind, kind, business) for kind in SNAPSHOTS}
    for kind, content in (
        await asyncio.to_thread(term_ledger_pdf.print_documents, layouts)
    ).items():
        setattr(sheet, f"{kind}_pdf", content)


def _path(profile_id, term_kind, sheet_id):
    return f"/application-profiles/{profile_id}/terms-documents/{term_kind}/{sheet_id}"


def _filename(kind, term_kind, sheet_id, version):
    return f"{kind}-{term_kind}-{sheet_id}-v{version}.pdf"


def _metadata_query(profile_id, term_kind, kind, *, sheet_id=None, version=None):
    model = MODELS[term_kind]
    prefix = SNAPSHOTS[kind]
    marker = SNAPSHOT_MARKERS[kind]
    if term_kind == "application_term_sheet":
        revision = getattr(model, f"{prefix}_revision")
        recorded = getattr(model, f"{prefix}_snapshot")[marker].as_string()
    else:
        revision = model.extra[f"{prefix}_revision"].as_string()
        recorded = model.extra[f"{prefix}_snapshot"][marker].as_string()
    column = getattr(model, f"{kind}_pdf")
    query = select(
        literal(term_kind).label("term_kind"),
        model.id.label("term_sheet_id"),
        model.version.label("version"),
        model.created_at.label("saved_at"),
        literal(kind).label("kind"),
    ).where(
        model.profile_id == profile_id,
        column.is_not(None) | (revision.is_not(None) & recorded.is_not(None)),
    )
    if sheet_id is not None:
        query = query.where(model.id == sheet_id)
    if version is not None:
        query = query.where(model.version == version)
    return query


async def list_documents(
    db, profile_id, *, term_kind=None, sheet_id=None, version=None, loan_id=None, offset=0, limit=50
):
    terms = [term_kind] if term_kind else MODELS
    queries = [
        _metadata_query(profile_id, source, kind, sheet_id=sheet_id, version=version)
        for source in terms
        if source in MODELS
        for kind in SNAPSHOTS
    ]
    if not queries:
        return {"items": [], "has_more": False}
    docs = union_all(*queries).subquery()
    query = (
        select(docs)
        .order_by(
            docs.c.saved_at.desc(),
            docs.c.term_kind,
            docs.c.version.desc(),
            docs.c.kind,
        )
        .offset(offset)
        .limit(limit + 1)
    )
    found = (await db.execute(query)).mappings().all()
    items = []
    for entry in found[:limit]:
        doc = dict(entry)
        source, identity, kind = doc["term_kind"], doc["term_sheet_id"], doc["kind"]
        path = (
            f"/servicing/loans/{loan_id}/terms-documents"
            if loan_id
            else _path(profile_id, source, identity)
        )
        items.append(
            {
                **doc,
                "title": term_ledger_pdf.TITLES[kind],
                "filename": _filename(kind, source, identity, doc["version"]),
                "download_path": f"{path}/{kind}.pdf",
            }
        )
    return {"items": items, "has_more": len(found) > limit}


async def for_loan(db, loan):
    if loan.term_kind not in MODELS or not loan.term_sheet_id or not loan.term_sheet_version:
        return []
    result = await list_documents(
        db,
        loan.profile_id,
        term_kind=loan.term_kind,
        sheet_id=loan.term_sheet_id,
        version=loan.term_sheet_version,
        loan_id=loan.id,
    )
    return result["items"]


async def pdf_response(db, profile_id, term_kind, sheet_id, kind, *, expected_version=None):
    model = MODELS.get(term_kind)
    if model is None:
        raise HTTPException(404, "Terms document not found")
    column = getattr(model, f"{kind}_pdf")
    criteria = [model.profile_id == profile_id, model.id == sheet_id]
    if expected_version is not None:
        criteria.append(model.version == expected_version)
    row = (await db.execute(select(column, model.version).where(*criteria))).one_or_none()
    if row is None:
        raise HTTPException(404, "Terms document not found on this file")
    content, version = row
    if content is None:
        # Previous releases froze the inputs but did not print these attachments.
        # Serialize the first render and preserve the original terms save timestamp.
        columns = [model.id, model.profile_id, model.version, column]
        if term_kind == "production_term_sheet":
            columns.append(model.extra)
        else:
            columns.extend(
                [
                    model.collateral_snapshot,
                    model.collateral_revision,
                    model.deal_budget_snapshot,
                    model.deal_budget_revision,
                    model.deal_budget_calculation,
                ]
            )
        sheet = (
            await db.scalars(
                select(model)
                .where(*criteria)
                .options(load_only(*columns))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
        content = getattr(sheet, column.key)
        if content is None:
            layout = _layout(sheet, term_kind, kind)
            content = (await asyncio.to_thread(term_ledger_pdf.print_documents, {kind: layout}))[
                kind
            ]
            await db.execute(
                update(model)
                .where(*criteria, column.is_(None))
                .values(
                    {column: content, model.updated_at: model.updated_at},
                )
                .execution_options(synchronize_session=False)
            )
            content = await db.scalar(select(column).where(*criteria))
            await db.commit()
    filename = _filename(kind, term_kind, sheet_id, version)
    return Response(
        content=bytes(content),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
