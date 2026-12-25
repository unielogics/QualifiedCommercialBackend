"""Staff-only sequence preview and signed, scanner-safe recipient opt-out."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.services import pipeline_follow_up as service


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["pipeline-follow-up"], dependencies=[Depends(private)])
staff = APIRouter(dependencies=[Depends(private)])
Db = Annotated[AsyncSession, Depends(get_db)]
Token = Annotated[str, Query(max_length=160)]
PATH = "/{intake_id}/client-follow-up"
STOP = "/public/pipeline-follow-up/stop"


def require_staff(user):
    if (
        user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}
        or user.deleted_at
        or user.account_status != "active"
    ):
        raise HTTPException(403, "Active staff access required.")


@staff.get(PATH)
async def preview(intake_id: UUID, db: Db, user: CurrentUser):
    require_staff(user)
    return await service.describe(db, intake_id)


@staff.post(PATH + "/stop")
async def stop(intake_id: UUID, db: Db, user: CurrentUser):
    require_staff(user)
    return await service.describe(db, intake_id, stop_by=user)


def page(content: str):
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Qualified Commercial</title></head>"
        '<body style="background:#f2f6f8;color:#102b43;font:16px/1.5 Arial,sans-serif;padding:6% 1%">'
        '<main style="max-width:32rem;margin:auto;padding:2rem;background:white;border-top:5px solid #00685f">'
        "<strong>Qualified Commercial</strong>" + content + "</main></body></html>",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        },
    )


@router.get(STOP, response_class=HTMLResponse)
async def confirm_stop(token: Token):
    service.verify_token(token)
    return page(
        '<h1>Stop follow-up emails?</h1><p lang="es">¿Desea dejar de recibir correos de seguimiento?</p>'
        '<form method="post"><button style="cursor:pointer;background:#00685f;color:white;padding:14px 20px;'
        'border:0;border-radius:6px;font-weight:bold">Unsubscribe / Cancelar suscripción</button></form>'
    )


@router.post(STOP, response_class=HTMLResponse)
async def opt_out(token: Token, db: Db):
    await service.opt_out(db, token)
    return page(
        '<h1>Follow-up emails stopped</h1><p lang="es">Se cancelaron los correos de seguimiento.</p>'
    )
