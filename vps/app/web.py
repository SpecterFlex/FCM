"""Web UI (spec section 12).

Server-side rendered pages with Jinja2 templates and no client-side
framework. This module is a placeholder so the API boots before the UI
task lands; the final implementation replaces it entirely.
"""
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

router = APIRouter()


@router.get("/", response_class=PlainTextResponse)
async def index() -> str:
    return "CrossMarket VPS is running."