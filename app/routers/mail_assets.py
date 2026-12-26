"""Public fixed artwork only. The URL has no file, recipient or campaign data."""

from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response

router = APIRouter()
_DIRECTORY = Path(__file__).resolve().parents[1] / "static" / "mail" / "v1"
NAMES = frozenset({"qc", "qc-light", "instagram", "facebook", "whatsapp", "whatsapp-color"})


@lru_cache(maxsize=len(NAMES))
def _icon(name: str) -> bytes:
    return (_DIRECTORY / f"{name}.png").read_bytes()


@router.api_route(
    "/public/mail-assets/v1/{name}.png", methods=["GET", "HEAD"], include_in_schema=False
)
def mail_asset(name: str):
    if name not in NAMES:
        raise HTTPException(404)
    return Response(
        _icon(name),
        media_type="image/png",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )
