"""CrossMarket VPS: FastAPI application (spec section 8).

Wires the core logic (logic.py) to HTTP: agent API under /v1, admin API
under /admin, the public web UI (web.py), security headers, request limits
and the background sweep task.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated, Literal, Optional

import psycopg.errors
from fastapi import FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import logic, web
from .config import ENV
from .db import db
from .ratelimit import (
    SlidingWindowLimiter,
    authfail_limiter,
    loginfail_limiter,
    register_limiter,
    reset_all,
    server_limiter,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
logger = logging.getLogger("crossmarket")

Tier = Literal["easy", "normal", "hard"]


# ---------------------------------------------------------------------------
# Request models
#
# Every field is bounded (review F1/F6): string lengths from ENV, integer
# fields capped at the matching PostgreSQL column width (or a tighter game
# bound) so an oversized value is a clean 422/400 instead of a DB overflow.
# ---------------------------------------------------------------------------

BIGINT_MAX = 9_223_372_036_854_775_807  # PostgreSQL bigint
INT_MAX = 2_147_483_647                 # PostgreSQL integer (farms.game_farm_id)
Sku = Annotated[str, Field(max_length=ENV.max_sku_len)]


class RegisterIn(BaseModel):
    invite: str = Field(min_length=1, max_length=ENV.max_invite_len)
    name: str = Field(min_length=1, max_length=ENV.max_name_len)
    tier: Tier
    save_uid: str = Field(min_length=1, max_length=ENV.max_save_uid_len)
    game_version: str = Field(default="", max_length=ENV.max_version_len)
    mod_version: str = Field(default="", max_length=ENV.max_version_len)


class FarmIn(BaseModel):
    game_farm_id: int = Field(ge=0, le=INT_MAX)
    name: str = Field(min_length=1, max_length=ENV.max_name_len)
    exports: list[Sku] = Field(default_factory=list, max_length=ENV.max_exports_per_farm)


class HeartbeatIn(BaseModel):
    tier: Tier
    save_uid: str = Field(default="", max_length=ENV.max_save_uid_len)
    op_counter: int = Field(default=0, ge=0, le=BIGINT_MAX)
    game_version: str = Field(default="", max_length=ENV.max_version_len)
    mod_version: str = Field(default="", max_length=ENV.max_version_len)
    farms: list[FarmIn] = Field(default_factory=list, max_length=ENV.max_farms_per_heartbeat)


class PriceItemIn(BaseModel):
    sku: Sku
    price_c: int = Field(gt=0, le=BIGINT_MAX)


class EventIn(BaseModel):
    op_id: str = Field(min_length=1, max_length=ENV.op_id_max_len)
    type: str = Field(max_length=ENV.max_type_len)
    game_farm_id: int = Field(default=0, ge=0, le=INT_MAX)
    sku: str = Field(default="", max_length=ENV.max_sku_len)
    qty: int = Field(default=0, ge=0, le=BIGINT_MAX)
    price_c: int = Field(default=0, ge=0, le=BIGINT_MAX)
    lot_id: int = Field(default=0, ge=0, le=BIGINT_MAX)
    prices: list[PriceItemIn] = Field(default_factory=list, max_length=ENV.max_prices_per_event)


class EventsIn(BaseModel):
    events: list[EventIn] = Field(max_length=ENV.max_events_per_request)


class OrderIn(BaseModel):
    op_id: str = Field(min_length=1, max_length=ENV.op_id_max_len)
    game_farm_id: int = Field(ge=0, le=INT_MAX)
    lot_id: int = Field(ge=0, le=BIGINT_MAX)
    qty: int = Field(gt=0, le=BIGINT_MAX)


class AckIn(BaseModel):
    command_id: int = Field(ge=0, le=BIGINT_MAX)
    ok: bool
    reason: str = Field(default="", max_length=ENV.max_reason_len)


class AcksIn(BaseModel):
    acks: list[AckIn] = Field(max_length=ENV.max_acks_per_request)


class InviteIn(BaseModel):
    note: str = Field(default="", max_length=ENV.max_note_len)


class ApproveIn(BaseModel):
    tier: Optional[Tier] = None


class PricesIn(BaseModel):
    sku: Sku
    tier: Tier
    ref_price_c: int = Field(gt=0, le=BIGINT_MAX)   # DB CHECK (ref_price_c > 0)
    corridor_pct: int = Field(ge=1, le=100)          # DB CHECK BETWEEN 1 AND 100


class SweepIn(BaseModel):
    # Bounded so timedelta() below cannot overflow (review F6).
    shift_seconds: int = Field(default=0, ge=-316_224_000, le=316_224_000)


class AgeServerIn(BaseModel):
    server_id: str = Field(min_length=1, max_length=ENV.max_server_id_len)
    seconds: int = Field(ge=0, le=316_224_000)  # ~10 years, timedelta-safe


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def error_response(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"ok": False, "error": code, "detail": detail},
    )


def _trusted_proxy(value: str, trusted: list[str], allow_all: bool) -> bool:
    """True when `value` names a trusted proxy (exact IP or CIDR)."""
    if allow_all:
        return False
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    for entry in trusted:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue  # ignore malformed entries in FORWARDED_ALLOW_IPS
    return False


def client_ip(request: Request) -> str:
    """Client IP honouring X-Forwarded-For only from trusted proxies
    (FORWARDED_ALLOW_IPS, spec section 8.4).

    The XFF list is walked from the RIGHT (review F2): the proxy appends the
    real peer at the right end, so entries appended by trusted proxies are
    skipped and the first untrusted entry is the client. The leftmost entry
    is attacker-controlled and is never trusted. When the header is absent
    or yields nothing usable, the connection IP is the fallback.
    """
    peer = request.client.host if request.client else ""
    trusted = [part.strip() for part in ENV.forwarded_allow_ips.split(",") if part.strip()]
    allow_all = "*" in trusted  # discouraged: keeps the rightmost valid entry
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded and (allow_all or _trusted_proxy(peer, trusted, allow_all)):
        for entry in reversed(forwarded.split(",")):
            entry = entry.strip()
            if not entry or (not allow_all and _trusted_proxy(entry, trusted, allow_all)):
                continue
            try:
                return str(ipaddress.ip_address(entry))
            except ValueError:
                continue  # malformed entry: keep walking left
    return peer


def parse_server_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise logic.ApiError(404, "server_not_found", value)


async def authenticate(request: Request) -> dict:
    """Authenticate an agent request; enforces the per-IP authfail block
    and the per-server request limit (spec section 8.4)."""
    header = request.headers.get("authorization", "")
    async with db.connection() as conn:
        try:
            server = await logic.authenticate(conn, header)
        except logic.ApiError:
            authfail_limiter.record(client_ip(request))
            raise
    if not server_limiter.allowed(str(server["id"])):
        raise logic.ApiError(429, "too_many_requests", "per-server request limit")
    return server


def require_active(server: dict) -> None:
    if server["status"] != "active":
        raise logic.ApiError(403, "server_not_active", server["status"])


# Per-IP limiter for admin API auth failures (review F4). The web login has
# its own (loginfail_limiter); the API previously had neither limit nor log.
adminfail_limiter = SlidingWindowLimiter(ENV.rate_authfail_per_min, 60.0, "adminfail")


def check_admin(request: Request) -> None:
    ip = client_ip(request)
    if adminfail_limiter.blocked(ip):
        raise logic.ApiError(429, "too_many_requests", "too many admin auth failures")
    token = request.headers.get("x-admin-token", "")
    # Compare encoded bytes: header values are latin-1 and non-ASCII tokens
    # would make compare_digest raise TypeError -> 500 (review F3).
    if not ENV.admin_token or not hmac.compare_digest(
        token.encode("utf-8"), ENV.admin_token.encode("utf-8")
    ):
        adminfail_limiter.record(ip)
        # Log the failure without echoing any part of the token (review F4).
        logger.warning("admin auth failure from %s", ip)
        raise logic.ApiError(401, "admin_unauthorized")


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

class _RequestBodyTooLarge(Exception):
    """Raised by the body-size guard when a request exceeds the cap (F1)."""


class BodySizeGuard:
    """Pure-ASGI middleware capping request bodies at ENV.max_request_body_bytes
    (review F1): Content-Length is checked up front, and chunked bodies are
    counted while streaming, so an oversized request gets a 413 instead of
    being read fully into memory. The exception surfaces through Starlette's
    exception middleware, which maps it to the 413 JSON response below.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = ENV.max_request_body_bytes
        declared = None
        for key, value in scope.get("headers") or []:
            if key == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    pass  # malformed header: let the framework handle it
                break
        total = 0

        async def limited_receive():
            nonlocal total
            # All raises happen inside the app stack, so Starlette's
            # exception middleware maps _RequestBodyTooLarge to a 413.
            if declared is not None and declared > limit and total == 0:
                raise _RequestBodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body") or b"")
                if total > limit:
                    raise _RequestBodyTooLarge()
            return message

        await self.app(scope, limited_receive, send)


async def _sweep_loop() -> None:
    while True:
        try:
            async with db.connection() as conn:
                await logic.run_sweep(conn)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive any failure
            logger.exception("background sweep failed")
        await asyncio.sleep(ENV.sweep_interval_s)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await db.open()
    task = asyncio.create_task(_sweep_loop(), name="sweep")
    logger.info("CrossMarket VPS started (test_mode=%s)", ENV.test_mode)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await db.close()


app = FastAPI(
    title="CrossMarket",
    lifespan=lifespan,
    docs_url="/docs" if ENV.test_mode else None,
    redoc_url=None,
    openapi_url="/openapi.json" if ENV.test_mode else None,
)
# Request body cap (review F1). Pure-ASGI so chunked bodies are counted too.
app.add_middleware(BodySizeGuard)


@app.exception_handler(logic.ApiError)
async def api_error_handler(_request: Request, exc: logic.ApiError) -> JSONResponse:
    return error_response(exc.status, exc.code, exc.detail)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    from fastapi.encoders import jsonable_encoder

    return error_response(422, "validation_error", jsonable_encoder(exc.errors()))


@app.exception_handler(_RequestBodyTooLarge)
async def body_too_large_handler(_request: Request, _exc: _RequestBodyTooLarge) -> JSONResponse:
    return error_response(
        413, "payload_too_large", f"request body exceeds {ENV.max_request_body_bytes} bytes"
    )


@app.exception_handler(psycopg.errors.DataError)
async def data_error_handler(_request: Request, exc: psycopg.errors.DataError) -> JSONResponse:
    # Review F6: e.g. a numeric value out of range for a bigint/int4 column.
    # That is a client fault, so answer 400 instead of an unhandled 500.
    logger.warning("database data error: %s", exc.__class__.__name__)
    return error_response(400, "invalid_data", "value out of range for this field")


@app.middleware("http")
async def guards(request: Request, call_next):
    path = request.url.path
    # After too many failed authorizations, block every /v1 call from the IP.
    if path.startswith("/v1/") and authfail_limiter.blocked(client_ip(request)):
        return error_response(429, "too_many_requests", "too many failed authorizations from this ip")
    response = await call_next(request)
    # Security headers on every page except the API docs (spec section 8.5).
    if not (path.startswith("/docs") or path.startswith("/redoc") or path.startswith("/openapi")):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline';"
            " frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
    return response


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------------------
# Agent API (spec section 8.2)
# ---------------------------------------------------------------------------

@app.post("/v1/register")
async def register(request: Request, body: RegisterIn) -> dict:
    if not register_limiter.allowed(client_ip(request)):
        raise logic.ApiError(429, "too_many_requests", "register limit")
    async with db.connection() as conn:
        async with conn.transaction():
            return await logic.register_server(
                conn,
                body.invite,
                body.name,
                body.tier,
                body.save_uid,
                body.game_version,
                body.mod_version,
            )


@app.post("/v1/heartbeat")
async def heartbeat(request: Request, body: HeartbeatIn) -> dict:
    server = await authenticate(request)
    async with db.connection() as conn:
        async with conn.transaction():
            return await logic.heartbeat(conn, server, body.model_dump())


@app.post("/v1/events")
async def events(request: Request, body: EventsIn) -> dict:
    server = await authenticate(request)
    require_active(server)
    results = []
    async with db.connection() as conn:
        for event in body.events:
            try:
                results.append(await logic.handle_event(conn, server, event.model_dump()))
            except logic.PreCheckFailure as exc:
                # Not saved: the agent fixes the precondition and retries.
                results.append(
                    {"op_id": event.op_id, "ok": False, "error": exc.code, "detail": exc.detail}
                )
    return {"results": results}


@app.post("/v1/orders")
async def create_order(request: Request, body: OrderIn) -> dict:
    server = await authenticate(request)
    require_active(server)
    async with db.connection() as conn:
        return await logic.create_order(
            conn, server, body.op_id, body.game_farm_id, body.lot_id, body.qty
        )


@app.get("/v1/orders/{order_id}")
async def get_order(request: Request, order_id: int = Path(ge=1, le=BIGINT_MAX)) -> dict:
    server = await authenticate(request)
    async with db.connection() as conn:
        row = await logic.get_order_for_server(conn, server, order_id)
    return {
        "id": row["id"],
        "status": row["status"],
        "reason": row["reason"],
        "lot_id": row["lot_id"],
        "sku": row["sku"],
        "qty": row["qty"],
        "total_c": row["total_c"],
        "fee_c": row["fee_c"],
        "expires_at": logic.iso(row["expires_at"]),
    }


@app.post("/v1/acks")
async def acks(request: Request, body: AcksIn) -> dict:
    # Acks are accepted from any authenticated server, including suspended,
    # so that started money operations can always be finished.
    server = await authenticate(request)
    results = []
    async with db.connection() as conn:
        for ack in body.acks:
            async with conn.transaction():
                # Review F5: one bad ack (order_not_found, DB error, ...) must
                # not abort the batch after earlier acks committed. Roll back
                # just this ack, append an error entry and keep going, so the
                # documented results-array contract always holds.
                try:
                    results.append(
                        await logic.handle_ack(
                            conn, server["id"], ack.command_id, ack.ok, ack.reason
                        )
                    )
                except logic.ApiError as exc:
                    results.append(
                        {"command_id": ack.command_id, "result": "error", "detail": str(exc)}
                    )
                except Exception:  # noqa: BLE001 - the batch must survive
                    logger.exception("ack processing failed for command_id=%s", ack.command_id)
                    results.append(
                        {"command_id": ack.command_id, "result": "error", "detail": "internal_error"}
                    )
    return {"results": results}


@app.get("/v1/market")
async def market(request: Request) -> dict:
    server = await authenticate(request)
    require_active(server)
    async with db.connection() as conn:
        return await logic.market_snapshot(conn, server)


# ---------------------------------------------------------------------------
# Admin API (spec section 8.3)
# ---------------------------------------------------------------------------

@app.post("/admin/invites")
async def admin_create_invite(request: Request, body: InviteIn) -> dict:
    check_admin(request)
    async with db.connection() as conn:
        async with conn.transaction():
            code, expires_at = await logic.create_invite(conn, body.note)
    expires_in_s = max(0, int((expires_at - logic.utcnow()).total_seconds()))
    return {"code": code, "expires_in_s": expires_in_s}


@app.get("/admin/servers")
async def admin_servers(request: Request) -> list:
    check_admin(request)
    async with db.connection() as conn:
        return await logic.list_servers(conn)


@app.post("/admin/servers/{server_id}/approve")
async def admin_approve(request: Request, server_id: str, body: ApproveIn | None = None) -> dict:
    check_admin(request)
    sid = parse_server_id(server_id)
    tier = body.tier if body else None
    async with db.connection() as conn:
        async with conn.transaction():
            return await logic.approve_server(conn, sid, tier)


@app.post("/admin/servers/{server_id}/resume")
async def admin_resume(request: Request, server_id: str) -> dict:
    check_admin(request)
    sid = parse_server_id(server_id)
    async with db.connection() as conn:
        async with conn.transaction():
            return await logic.resume_server(conn, sid)


@app.get("/admin/settings")
async def admin_get_settings(request: Request) -> dict:
    check_admin(request)
    async with db.connection() as conn:
        return await logic.get_settings(conn)


@app.post("/admin/settings")
async def admin_set_settings(request: Request) -> dict:
    check_admin(request)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise logic.ApiError(422, "validation_error", "malformed json body")
    if not isinstance(payload, dict):
        raise logic.ApiError(422, "validation_error", "expected a JSON object")
    async with db.connection() as conn:
        async with conn.transaction():
            for key, value in payload.items():
                await logic.set_setting(conn, key, value)
            return await logic.get_settings(conn)


@app.post("/admin/prices")
async def admin_set_prices(request: Request, body: PricesIn) -> dict:
    check_admin(request)
    async with db.connection() as conn:
        async with conn.transaction():
            await logic.set_price(conn, body.sku, body.tier, body.ref_price_c, body.corridor_pct)
    return {"ok": True}


@app.get("/admin/price_reports")
async def admin_price_reports(request: Request) -> list:
    check_admin(request)
    async with db.connection() as conn:
        return await logic.price_reports(conn)


@app.post("/admin/sweep")
async def admin_sweep(request: Request, body: SweepIn | None = None) -> dict:
    check_admin(request)
    shift = body.shift_seconds if body else 0
    if shift != 0 and not ENV.test_mode:
        raise logic.ApiError(403, "test_mode_off")
    now = logic.utcnow() + timedelta(seconds=shift)
    async with db.connection() as conn:
        return await logic.run_sweep(conn, now)


@app.get("/admin/audit")
async def admin_audit(request: Request) -> dict:
    check_admin(request)
    async with db.connection() as conn:
        return await logic.run_audit(conn)


# ---------------------------------------------------------------------------
# Test-only endpoints (spec sections 7 and 8.3)
# ---------------------------------------------------------------------------

@app.post("/admin/_test/age_server")
async def test_age_server(request: Request, body: AgeServerIn) -> dict:
    check_admin(request)
    if not ENV.test_mode:
        raise logic.ApiError(403, "test_mode_off")
    async with db.connection() as conn:
        async with conn.transaction():
            await logic.age_server(conn, parse_server_id(body.server_id), body.seconds)
    return {"ok": True}


@app.post("/admin/_test/reset_limits")
async def test_reset_limits(request: Request) -> dict:
    check_admin(request)
    if not ENV.test_mode:
        raise logic.ApiError(403, "test_mode_off")
    reset_all()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Web UI (spec section 12)
# ---------------------------------------------------------------------------

app.include_router(web.router)