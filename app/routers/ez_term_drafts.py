"""Private, voluntary EZ Term worksheet access. Never echo rejected input."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.ez_term_draft import BrowserScope, ConfirmCode, RequestCode, Save, Version
from app.services import ez_term_drafts as drafts


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request):
            try:
                drafts.guard(request)
                if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
                    raise HTTPException(415, "Use the secure review form.")
                # Bound the request even if the client omitted Content-Length.
                receive = request.receive
                limit = 8192

                async def limited_receive():
                    nonlocal limit
                    message = await receive()
                    limit -= len(message.get("body", b""))
                    if limit < 0:
                        raise HTTPException(413, "The request is too large.")
                    return message

                response = await handler(Request(request.scope, receive=limited_receive))
            except RequestValidationError:
                response = JSONResponse({"detail": "Check the application fields."}, status_code=422)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Pragma"] = "no-cache"
            return response

        return guarded


router = APIRouter(prefix="/ez-draft", tags=["ez-term-draft"], route_class=PrivateRoute)
Db = Annotated[AsyncSession, Depends(get_db)]


@router.post("/code")
async def code(payload: RequestCode, request: Request, db: Db):
    return await drafts.request_code(db, request, payload)


@router.post("/confirm")
async def confirm(payload: ConfirmCode, response: Response, db: Db):
    return await drafts.confirm_code(db, payload, response)


@router.post("/restore")
async def restore(payload: BrowserScope, request: Request, db: Db):
    return drafts.read(await drafts.authenticated(db, request, payload))


@router.post("/save")
async def save(payload: Save, request: Request, db: Db):
    return await drafts.save(db, request, payload)


@router.post("/lock")
async def lock(payload: Version, request: Request, response: Response, db: Db):
    return await drafts.close(db, request, response, payload, discard=False)


@router.post("/discard")
async def discard(payload: Version, request: Request, response: Response, db: Db):
    return await drafts.close(db, request, response, payload, discard=True)
