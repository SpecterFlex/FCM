"""Server-rendered web UI for CrossMarket (spec section 12).

Jinja2 templates rendered server-side only: no client-side JavaScript, no
build step, one stylesheet at /static/style.css. The public read-only market
page lives at / and the admin area at /ui/admin behind a signed-cookie session.

Session scheme (documented per the task requirements)
------------------------------------------------------
Cookie ``cm_session`` carries ``base64url(payload) + "." + base64url(sig)``:

* payload is JSON: ``{"exp": unix_ts, "csrf": token, "auth": bool}``;
* ``sig = HMAC-SHA256(secret, payload_b64)``;
* ``secret = SHA-256(b"crossmarket-web-session-v1:" + ENV.admin_password)``.

The secret is derived from the admin token so that rotating ADMIN_TOKEN /
ADMIN_PASSWORD invalidates every outstanding session without deploying an
extra secret. Sessions are valid for 8 hours; the CSRF token travels inside
the signed payload, so no server-side session store is needed. Every admin
POST must carry that token or it is rejected with 403 bad_csrf.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import fmt, logic, ratelimit
from .config import ENV
from .db import db
from .httputil import _trusted_proxy, client_ip

router = APIRouter()
logger = logging.getLogger("crossmarket.web")

_APP_DIR = Path(__file__).parent
router.mount("/static", StaticFiles(directory=str(_APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(_APP_DIR / "templates"))
templates.env.filters["money"] = fmt.money_c
templates.env.filters["qty"] = fmt.qty

TIERS = ("easy", "normal", "hard")

# ---------------------------------------------------------------------------
# Session cookies
# ---------------------------------------------------------------------------

SESSION_COOKIE = "cm_session"
SESSION_SECONDS = 8 * 3600  # 8 hours, spec section 12.2


def _session_secret() -> bytes:
    """HMAC secret derived from the admin token (see module docstring).

    Review M1: no public fallback literal. config.load_env() refuses to
    start when both admin secrets are empty, so a non-empty seed is
    guaranteed here; the raise is defence in depth.
    """
    seed = ENV.admin_password or ENV.admin_token
    if not seed:
        raise RuntimeError(
            "no admin secret configured: set ADMIN_TOKEN or ADMIN_PASSWORD"
        )
    return hashlib.sha256(b"crossmarket-web-session-v1:" + seed.encode("utf-8")).digest()


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload_b64: str) -> str:
    digest = hmac.new(_session_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64e(digest)


def _new_payload(auth: bool) -> dict:
    return {
        "exp": int(time.time()) + SESSION_SECONDS,
        "csrf": secrets.token_urlsafe(24),
        "auth": auth,
    }


def _encode_session(payload: dict) -> str:
    payload_b64 = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{payload_b64}.{_sign(payload_b64)}"


def _read_session_value(raw: str | None) -> dict | None:
    """Verify signature and expiry; return the payload dict or None."""
    if not raw or "." not in raw:
        return None
    payload_b64, _, sig = raw.partition(".")
    # A crafted non-ASCII cookie would make _sign()'s .encode("ascii") raise
    # UnicodeEncodeError and compare_digest raise TypeError -> 500 on every
    # admin page (review M3). Reject anything non-ASCII up front; anything
    # non-base64url fails below (binascii.Error is a ValueError).
    if not payload_b64 or not sig or not payload_b64.isascii() or not sig.isascii():
        return None
    if not hmac.compare_digest(sig, _sign(payload_b64)):
        return None
    try:
        payload = json.loads(_b64d(payload_b64))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        if int(payload.get("exp", 0)) < time.time():
            return None
    except (TypeError, ValueError):
        return None
    return payload


def _request_is_secure(request: Request) -> bool:
    """True when the request genuinely arrived over TLS (review m2).

    Behind the TLS proxy uvicorn always sees http, so also trust
    X-Forwarded-Proto: https when the connection peer is a trusted proxy
    (FORWARDED_ALLOW_IPS, same algorithm as httputil.client_ip). Otherwise
    keep the plain scheme check.
    """
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else ""
    trusted = [part.strip() for part in ENV.forwarded_allow_ips.split(",") if part.strip()]
    allow_all = "*" in trusted
    if allow_all or _trusted_proxy(peer, trusted, allow_all):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
        return proto == "https"
    return False


def _set_session_cookie(response: Response, request: Request, value: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        value,
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=_request_is_secure(request),
        path="/",
    )


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------
# client_ip lives in httputil.py (shared hardened implementation, review M1).


async def _form_data(request: Request) -> dict[str, str]:
    """Parse an urlencoded body manually (no python-multipart dependency)."""
    body = (await request.body()).decode("utf-8", "replace")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _csrf_ok(payload: dict | None, form: dict[str, str]) -> bool:
    if not payload or not payload.get("csrf"):
        return False
    token = form.get("csrf", "")
    # Compare encoded bytes: a non-ASCII form value would make compare_digest
    # raise TypeError -> 500 (same class of bug as review M2).
    return bool(token) and hmac.compare_digest(
        token.encode("utf-8"), str(payload["csrf"]).encode("utf-8")
    )


async def _require_admin(request: Request):
    """Guard for admin POSTs: session required, CSRF required.

    Returns ``(payload, form)`` on success, otherwise the redirect/response
    to render instead (303 to /ui/login, or a 403 bad_csrf page).
    """
    payload = _read_session_value(request.cookies.get(SESSION_COOKIE))
    if not payload or not payload.get("auth"):
        return RedirectResponse("/ui/login", status_code=303)
    form = await _form_data(request)
    if not _csrf_ok(payload, form):
        return error_page(request, 403, "bad_csrf", back_url="/ui/admin")
    return payload, form


# ---------------------------------------------------------------------------
# Error pages (Russian, spec section 12)
# ---------------------------------------------------------------------------

ERROR_TEXT = {
    "bad_csrf": (
        "Ошибка безопасности",
        "Форма отправлена с устаревшим токеном безопасности. Откройте страницу заново и повторите попытку.",
    ),
    "login_required": (
        "Требуется вход",
        "Эта страница доступна только после входа в админку.",
    ),
    "not_found": (
        "Страница не найдена",
        "Такой страницы на сервере нет.",
    ),
    "too_many_logins": (
        "Слишком много попыток",
        "Превышен лимит попыток входа. Подождите 15 минут и попробуйте снова.",
    ),
    "too_many_requests": (
        "Слишком много запросов",
        "Превышен лимит запросов к публичной странице. Подождите минуту и обновите страницу.",
    ),
    "wrong_password": (
        "Неверный пароль",
        "Введён неверный пароль администратора.",
    ),
    "admin_not_configured": (
        "Вход недоступен",
        "Пароль администратора не настроен на сервере.",
    ),
    "not_pending": (
        "Сервер не ожидает подтверждения",
        "Этот сервер уже подтверждён или его статус изменился.",
    ),
    "bad_tier": (
        "Неизвестная сложность",
        "Выбрана неизвестная сложность рынка.",
    ),
    "tier_locked": (
        "Сложность закреплена",
        "На сервере уже есть фермы, поэтому менять сложность нельзя — нужен новый сервер.",
    ),
    "server_not_found": (
        "Сервер не найден",
        "Такого сервера нет в базе.",
    ),
    "not_suspended": (
        "Сервер не приостановлен",
        "Этот сервер сейчас не приостановлен.",
    ),
    "tier_change_requires_new_server": (
        "Нужен новый сервер",
        "Сервер приостановлен из-за смены сложности: возобновить его нельзя, нужен новый сервер.",
    ),
    "unknown_setting": (
        "Неизвестная настройка",
        "Такой настройки не существует.",
    ),
    "setting_out_of_range": (
        "Недопустимое значение",
        "Значение настройки вне допустимого диапазона.",
    ),
    "price_not_found": (
        "Цена не найдена",
        "Для такой пары культура и сложность нет строки цен.",
    ),
    "unknown_sku": (
        "Культура не найдена",
        "Такой культуры нет в каталоге.",
    ),
    "bad_price": (
        "Недопустимая цена",
        "Цена должна быть больше нуля, коридор — от 1 до 100 процентов.",
    ),
    "test_mode_off": (
        "Недоступно",
        "Этот приём доступен только в тестовом режиме.",
    ),
    "bad_seconds": (
        "Недопустимое значение",
        "Старение задаётся целым числом от 0 до 316 224 000 секунд.",
    ),
    "no_game_prices": (
        "Нет данных из игры",
        "Для этой пары «культура и сложность» пока нет отчёта с медианной ценой.",
    ),
}


def error_page(request: Request, status: int, code: str, back_url: str | None = None) -> Response:
    title, message = ERROR_TEXT.get(
        code, ("Действие отклонено", f"Сервер отклонил операцию (код: {code}).")
    )
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "status": status,
            "code": code,
            "title": title,
            "message": message,
            "back_url": back_url,
        },
        status_code=status,
    )


def _api_error_page(request: Request, exc: logic.ApiError, back_url: str | None = "/ui/admin") -> Response:
    status = exc.status if exc.status in (400, 401, 403, 404, 409, 422, 429) else 500
    title, message = ERROR_TEXT.get(
        exc.code, ("Действие отклонено", f"Сервер отклонил операцию (код: {exc.code}).")
    )
    if exc.detail:
        message = f"{message} ({exc.detail})"
    return templates.TemplateResponse(
        request,
        "error.html",
        {"status": status, "code": exc.code, "title": title, "message": message, "back_url": back_url},
        status_code=status,
    )


# ---------------------------------------------------------------------------
# Public market page (spec section 12.1)
# ---------------------------------------------------------------------------


def _unit_label(unit: str) -> str:
    return "л" if unit == "L" else "шт"


def _parse_dt(value):
    """Accept datetime or ISO string (list_servers returns ISO strings).

    Unparseable strings yield None (review n3) so every caller can render a
    dash or fall back instead of 500-ing; callers already guard on None.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value


def _deals_word(n: int) -> str:
    """Russian plural for 'индекс по N сделк...' captions."""
    if n % 10 == 1 and n % 100 != 11:
        return "сделке"
    return "сделкам"


def corridor_geometry(row: dict, settings: dict) -> dict:
    """Mirror logic.effective_corridor and add SVG bar geometry.

    The bar uses viewBox '0 0 300 14': the whole rectangle is the hard
    corridor [hard_lo, hard_hi], the highlighted part is the effective
    corridor, the vertical marker is the index price (or the base price).
    """
    ref = row["ref_price_c"]
    pct = row["corridor_pct"]
    hard_lo = ref * (100 - pct) // 100
    hard_hi = ref * (100 + pct) // 100
    index_price = row["index_price_c"]
    n_deals = row["n_deals"] or 0
    index_used = index_price is not None and n_deals >= settings["index_min_deals"]

    lo, hi = hard_lo, hard_hi
    if index_used:
        band = settings["index_band_pct"]
        lo = max(hard_lo, index_price * (100 - band) // 100)
        hi = min(hard_hi, index_price * (100 + band) // 100)
        if lo > hi:  # degenerate: fall back to the hard corridor
            lo, hi = hard_lo, hard_hi

    span = hard_hi - hard_lo
    if span <= 0:
        lo_x, active_w, marker_x = 0.0, 300.0, 150.0
    else:
        lo_x = round((lo - hard_lo) / span * 300.0, 2)
        hi_x = min((hi - hard_lo) / span * 300.0, 300.0)
        active_w = round(max(hi_x - lo_x, 2.0), 2)
        marker = index_price if index_used else ref
        marker_x = round(min(max((marker - hard_lo) / span * 300.0, 0.0), 300.0), 2)

    caption = f"индекс по {n_deals} {_deals_word(n_deals)}" if index_used else "базовая цена игры"
    return {
        "sku": row["sku"],
        "name": fmt.crop_name(row["sku"]),
        "lo": lo,
        "hi": hi,
        "lo_x": lo_x,
        "active_w": active_w,
        "marker_x": marker_x,
        "caption": caption,
        "index_price_c": index_price,
        "n_deals": n_deals,
        "ref_price_c": ref,
        "corridor_pct": pct,
    }


def shape_lot_row(row: dict) -> dict:
    return {
        "id": row["id"],
        "sku_name": fmt.crop_name(row["sku"]),
        "price_c": row["price_c"],
        "qty_available": row["qty_available"],
        "unit_label": _unit_label(row["unit"]),
        "seller_farm": row["seller_farm"],
        "seller_server": row["seller_server"],
        "seller_online": bool(row["seller_online"]),
    }


def shape_pickup_row(row: dict) -> dict:
    return {
        "farm_name": row["farm_name"],
        "sku_name": fmt.crop_name(row["sku"]),
        "qty": row["qty"],
        "unit_label": _unit_label(row["unit"]),
    }


SUSPEND_REASONS_RU = {
    "tier_changed": "смена сложности",
    "save_uid_changed": "изменился UID сейва",
    "save_rollback": "откат сейва",
    "inactive": "нет связи",
}

FARM_STATUS = {
    "active": ("работает", "on"),
    "suspended": ("приостановлена", "warn"),
    "inactive": ("неактивна", "off"),
}


def shape_farm_row(row: dict, now: datetime) -> dict:
    server_status = row["server_status"]
    if server_status == "active":
        heartbeat = _parse_dt(row["last_heartbeat"])
        online = heartbeat is not None and heartbeat >= now - timedelta(seconds=ENV.online_window_s)
        if online:
            status_label, status_class = "онлайн", "on"
        else:
            ago = fmt.ago(heartbeat, now) if heartbeat else "давно"
            status_label, status_class = f"не в сети, {ago}", "off"
    else:
        status_label, status_class = FARM_STATUS.get(server_status, (server_status, "muted"))
    exports = row["exports"] or []
    return {
        "name": row["name"],
        "server_name": row["server_name"],
        "exports": ", ".join(exports) if exports else "—",
        "status_label": status_label,
        "status_class": status_class,
        "lot_count": row["lot_count"],
    }


def shape_deal_row(row: dict, now: datetime) -> dict:
    completed = _parse_dt(row["completed_at"])
    return {
        "buyer_farm": row["buyer_farm"],
        "seller_farm": row["seller_farm"],
        "sku_name": fmt.crop_name(row["sku"]),
        "qty": row["qty"],
        "unit_label": _unit_label(row["unit"]),
        "price_c": row["price_c"],
        "total_c": row["total_c"],
        "ago": fmt.ago(completed, now) if completed else "",
    }


def assemble_market_context(
    tier: str,
    *,
    summary_row: dict,
    deals_row: dict,
    lots: list[dict],
    catalog: list[dict],
    pickups: list[dict],
    farms: list[dict],
    deals: list[dict],
    settings: dict,
    now: datetime,
) -> dict:
    """Pure shaping of raw SQL rows into the market.html context."""
    fee_pct = f"{settings['fee_bps'] / 100:.2f}".replace(".", ",") + " %"
    placement_fee_pct = f"{settings['placement_fee_bps'] / 100:.2f}".replace(".", ",") + " %"
    return {
        "auto_refresh": True,
        "tier": tier,
        "tiers": [{"key": t, "label": fmt.tier_name(t)} for t in TIERS],
        "summary": {
            "farms_online": summary_row["online"],
            "farms_total": summary_row["total"],
            "lots_active": summary_row["lots_active"],
            "deals_24h": deals_row["n"],
            "turnover_24h_c": deals_row["turnover"],
        },
        "lots": [shape_lot_row(row) for row in lots],
        "catalog": [corridor_geometry(row, settings) for row in catalog],
        "pickups": [shape_pickup_row(row) for row in pickups],
        "farms": [shape_farm_row(row, now) for row in farms],
        "recent_deals": [shape_deal_row(row, now) for row in deals],
        "fee_pct": fee_pct,
        "placement_fee_pct": placement_fee_pct,
    }


@router.get("/", name="market")
async def market(request: Request, tier: str | None = None):
    # Review N3: the public page is unauthenticated, so limit it per IP the
    # same way the agent endpoints are limited (docs/PROTOCOL.md section
    # 2.4). Every list query in this handler also carries a LIMIT.
    if not ratelimit.market_limiter.allowed(client_ip(request)):
        return error_page(request, 429, "too_many_requests")
    if tier not in TIERS:
        tier = "easy"
    now = logic.utcnow()
    online_since = now - timedelta(seconds=ENV.online_window_s)
    day_ago = now - timedelta(hours=24)
    async with db.connection() as conn:
        settings = await logic.get_settings(conn)
        summary_row = await (
            await conn.execute(
                "SELECT count(*) AS total,"
                " count(*) FILTER (WHERE s.last_heartbeat >= %s) AS online,"
                " (SELECT count(*) FROM lots l"
                "   JOIN farms sf ON sf.id = l.seller_farm_id"
                "   JOIN servers srv ON srv.id = sf.server_id"
                "   WHERE l.tier = %s AND l.status = 'active' AND l.qty_available > 0"
                "     AND srv.status = 'active') AS lots_active"
                " FROM farms f JOIN servers s ON s.id = f.server_id"
                " WHERE f.tier = %s AND s.status IN ('active', 'suspended', 'inactive')",
                (online_since, tier, tier),
            )
        ).fetchone()
        deals_row = await (
            await conn.execute(
                "SELECT count(*) AS n, coalesce(sum(total_c), 0) AS turnover"
                " FROM orders WHERE tier = %s AND status = 'completed' AND completed_at >= %s",
                (tier, day_ago),
            )
        ).fetchone()
        lots = await (
            await conn.execute(
                "SELECT l.id, l.sku, l.price_c, l.qty_available, c.unit,"
                " sf.name AS seller_farm, srv.name AS seller_server,"
                " srv.last_heartbeat >= %s AS seller_online"
                " FROM lots l"
                " JOIN farms sf ON sf.id = l.seller_farm_id"
                " JOIN servers srv ON srv.id = sf.server_id"
                " JOIN commodities c ON c.sku = l.sku"
                " WHERE l.tier = %s AND l.status = 'active' AND l.qty_available > 0"
                "   AND srv.status = 'active'"
                " ORDER BY l.id DESC LIMIT 200",
                (online_since, tier),
            )
        ).fetchall()
        catalog = await (
            await conn.execute(
                "SELECT cp.sku, cp.ref_price_c, cp.corridor_pct,"
                " pi.index_price_c, pi.n_deals"
                " FROM commodity_prices cp"
                " LEFT JOIN price_index pi ON pi.sku = cp.sku AND pi.tier = cp.tier"
                " WHERE cp.tier = %s ORDER BY cp.sku",
                (tier,),
            )
        ).fetchall()
        pickups = await (
            await conn.execute(
                "SELECT f.name AS farm_name, p.sku, p.qty, c.unit"
                " FROM pickups p"
                " JOIN farms f ON f.id = p.farm_id"
                " JOIN servers s ON s.id = f.server_id"
                " JOIN commodities c ON c.sku = p.sku"
                " WHERE p.qty > 0 AND f.tier = %s"
                "   AND s.status IN ('active', 'suspended', 'inactive')"
                " ORDER BY f.name, p.sku LIMIT 200",
                (tier,),
            )
        ).fetchall()
        farms = await (
            await conn.execute(
                "SELECT f.name, f.exports, s.name AS server_name, s.status AS server_status,"
                " s.last_heartbeat,"
                " (SELECT count(*) FROM lots l"
                "   WHERE l.seller_farm_id = f.id AND l.tier = %s AND l.status = 'active'"
                "     AND l.qty_available > 0) AS lot_count"
                " FROM farms f JOIN servers s ON s.id = f.server_id"
                " WHERE f.tier = %s AND s.status IN ('active', 'suspended', 'inactive')"
                # Review N3: bound the farm list (lots/pickups above are
                # already capped at LIMIT 200).
                " ORDER BY f.name LIMIT 500",
                (tier, tier),
            )
        ).fetchall()
        deals = await (
            await conn.execute(
                "SELECT bf.name AS buyer_farm, sf.name AS seller_farm, o.sku, o.qty,"
                " o.price_c, o.total_c, o.completed_at, c.unit"
                " FROM orders o"
                " JOIN farms bf ON bf.id = o.buyer_farm_id"
                " JOIN farms sf ON sf.id = o.seller_farm_id"
                " JOIN commodities c ON c.sku = o.sku"
                " WHERE o.tier = %s AND o.status = 'completed'"
                " ORDER BY o.completed_at DESC LIMIT 12",
                (tier,),
            )
        ).fetchall()
    context = assemble_market_context(
        tier,
        summary_row=summary_row,
        deals_row=deals_row,
        lots=[dict(row) for row in lots],
        catalog=[dict(row) for row in catalog],
        pickups=[dict(row) for row in pickups],
        farms=[dict(row) for row in farms],
        deals=[dict(row) for row in deals],
        settings=settings,
        now=now,
    )
    return templates.TemplateResponse(request, "market.html", context)


# ---------------------------------------------------------------------------
# Login / logout (spec section 12.2)
# ---------------------------------------------------------------------------


@router.get("/ui/login", name="login_page")
async def login_page(request: Request):
    raw = request.cookies.get(SESSION_COOKIE)
    payload = _read_session_value(raw)
    fresh = payload is None
    if fresh:
        payload = _new_payload(auth=False)
    if payload.get("auth"):
        return RedirectResponse("/ui/admin", status_code=303)
    response = templates.TemplateResponse(
        request,
        "login.html",
        {
            "csrf": payload["csrf"],
            "wrong_password": False,
            "locked": ratelimit.loginfail_limiter.blocked(client_ip(request)),
        },
    )
    if fresh:
        _set_session_cookie(response, request, _encode_session(payload))
    return response


@router.post("/ui/login", name="login")
async def login(request: Request):
    form = await _form_data(request)
    payload = _read_session_value(request.cookies.get(SESSION_COOKIE))
    if not _csrf_ok(payload, form):
        return error_page(request, 403, "bad_csrf", back_url="/ui/login")
    ip = client_ip(request)
    if ratelimit.loginfail_limiter.blocked(ip):
        return error_page(request, 429, "too_many_logins", back_url="/ui/login")
    expected = ENV.admin_password  # falls back to ENV.admin_token in config.py
    if not expected:
        return error_page(request, 500, "admin_not_configured")
    # Compare encoded bytes: a non-ASCII password would make compare_digest
    # raise TypeError -> 500 and the attempt would escape the limiter
    # (review M2). Same fix as main.py's admin token comparison.
    if not hmac.compare_digest(
        form.get("password", "").encode("utf-8"), expected.encode("utf-8")
    ):
        ratelimit.loginfail_limiter.record(ip)
        # Log the failure with the client IP only, never the password
        # (review n2, matching main.py's admin auth failure logging).
        logger.warning("web login failure from %s", ip)
        return error_page(request, 401, "wrong_password", back_url="/ui/login")
    # Clear only this client's window (review m1): reset() would wipe the
    # lockouts of every other IP as well.
    ratelimit.loginfail_limiter.clear_key(ip)
    response = RedirectResponse("/ui/admin", status_code=303)
    _set_session_cookie(response, request, _encode_session(_new_payload(auth=True)))
    return response


@router.post("/ui/logout", name="logout")
async def logout(request: Request):
    payload = _read_session_value(request.cookies.get(SESSION_COOKIE))
    form = await _form_data(request)
    if payload and not _csrf_ok(payload, form):
        return error_page(request, 403, "bad_csrf", back_url="/ui/admin")
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# Admin area (spec section 12.2)
# ---------------------------------------------------------------------------

ADMIN_TABS = [
    ("servers", "Серверы"),
    ("invites", "Инвайты"),
    ("settings", "Настройки"),
    ("prices", "Цены"),
    ("reports", "Отчёты цен"),
    ("sweep", "Обслуживание"),
    ("audit", "Учёт"),
    ("log", "Журнал действий"),
]

SETTINGS_FIELDS = [
    ("fee_bps", "Комиссия рынка, б.п.", "0–3000 базисных пунктов; 500 = 5,00 % от суммы сделки."),
    ("placement_fee_bps", "Сбор за размещение лота, б.п.", "0–1000 базисных пунктов; берётся при выставлении лота."),
    ("index_window_days", "Окно индекса цен, дней", "1–90 дней completed-сделок."),
    ("index_min_deals", "Минимум сделок для индекса", "1–100 сделок."),
    ("index_band_pct", "Ширина полосы индекса, %", "1–100 % от индекса цены."),
    ("pending_server_ttl_days", "Срок подтверждения сервера, дней", "1–365 дней; неподтверждённые серверы архивируются проходом."),
]

SERVER_STATUS_RU = {
    "pending": ("ожидает подтверждения", "warn"),
    "active": ("работает", "on"),
    "suspended": ("приостановлен", "warn"),
    "inactive": ("неактивен", "off"),
    "archived": ("архивирован", "muted"),
}

ACTION_LABELS = {
    "approve": "Подтверждение сервера",
    "resume": "Возобновление сервера",
    "invite": "Создание инвайта",
    "settings": "Изменение настроек",
    "price": "Изменение цены",
    # Review M2: a 'sent' debit expired/archived without ever being acked.
    "unacked_debit": "Списание без подтверждения",
}


def _admin_tabs() -> list[tuple[str, str]]:
    tabs = list(ADMIN_TABS)
    if ENV.test_mode:
        tabs.append(("test", "Тест"))
    return tabs


def _base_admin_ctx(request: Request, payload: dict, *, tab: str, msg: str) -> dict:
    return {
        "request": request,
        "csrf": payload.get("csrf", ""),
        "tab": tab,
        "tabs": [{"key": key, "label": label} for key, label in _admin_tabs()],
        "msg": msg,
        "test_mode": ENV.test_mode,
    }


def shape_admin_server(server: dict, now: datetime) -> dict:
    """Add Russian labels and readiness flags to a logic.list_servers row."""
    status, status_class = SERVER_STATUS_RU.get(server["status"], (server["status"], "muted"))
    reason = server.get("suspend_reason")
    last_heartbeat = _parse_dt(server.get("last_heartbeat"))
    created = _parse_dt(server.get("created_at"))
    return {
        **server,
        "tier_label": fmt.tier_name(server["tier"]),
        "status_label": status,
        "status_class": status_class,
        "suspend_reason_ru": SUSPEND_REASONS_RU.get(reason, reason or ""),
        "last_ago": fmt.ago(last_heartbeat, now) if last_heartbeat else None,
        "created_ago": fmt.ago(created, now) if created else "",
        "can_resume": server["status"] == "suspended" and reason != "tier_changed",
    }


def shape_price_rows(rows: list[dict], report_map: dict) -> list[dict]:
    tier_order = {tier: index for index, tier in enumerate(TIERS)}
    shaped = []
    for row in sorted(rows, key=lambda r: (tier_order.get(r["tier"], 9), r["sku"])):
        report = report_map.get((row["sku"], row["tier"]))
        shaped.append(
            {
                "sku": row["sku"],
                "sku_name": fmt.crop_name(row["sku"]),
                "tier": row["tier"],
                "tier_label": fmt.tier_name(row["tier"]),
                "ref_price_c": row["ref_price_c"],
                "corridor_pct": row["corridor_pct"],
                "index_price_c": row["index_price_c"],
                "n_deals": row["n_deals"] or 0,
                "game_price_c": report["price_c"] if report else None,
                "game_n": report["n"] if report else 0,
            }
        )
    return shaped


def shape_report_rows(reports: list[dict]) -> list[dict]:
    tier_order = {tier: index for index, tier in enumerate(TIERS)}
    return [
        {
            "sku_name": fmt.crop_name(row["sku"]),
            "tier_label": fmt.tier_name(row["tier"]),
            "price_c": row["price_c"],
            "n": row["n"],
        }
        for row in sorted(reports, key=lambda r: (tier_order.get(r["tier"], 9), r["sku"]))
    ]


@router.get("/ui/admin", name="admin")
async def admin(request: Request, tab: str | None = None, msg: str | None = None):
    payload = _read_session_value(request.cookies.get(SESSION_COOKIE))
    if not payload or not payload.get("auth"):
        return RedirectResponse("/ui/login", status_code=303)
    tabs = _admin_tabs()
    tab_keys = [key for key, _ in tabs]
    if tab not in tab_keys:
        tab = "servers"
    now = logic.utcnow()
    context = _base_admin_ctx(request, payload, tab=tab, msg=msg or "")
    async with db.connection() as conn:
        servers_raw = await logic.list_servers(conn, now=now)
        context["servers"] = [shape_admin_server(server, now) for server in servers_raw]
        if tab == "settings":
            settings = await logic.get_settings(conn)
            context["settings_fields"] = [
                {
                    "key": key,
                    "label": label,
                    "hint": hint,
                    "low": logic.SETTING_RANGES[key][0],
                    "high": logic.SETTING_RANGES[key][1],
                    "value": settings[key],
                }
                for key, label, hint in SETTINGS_FIELDS
            ]
        elif tab == "prices":
            rows = await (
                await conn.execute(
                    "SELECT cp.sku, cp.tier, cp.ref_price_c, cp.corridor_pct,"
                    " pi.index_price_c, pi.n_deals"
                    " FROM commodity_prices cp"
                    " LEFT JOIN price_index pi ON pi.sku = cp.sku AND pi.tier = cp.tier"
                )
            ).fetchall()
            reports = await logic.price_reports(conn)
            report_map = {(row["sku"], row["tier"]): row for row in reports}
            context["price_rows"] = shape_price_rows([dict(row) for row in rows], report_map)
        elif tab == "reports":
            reports = await logic.price_reports(conn)
            context["reports"] = shape_report_rows(reports)
        elif tab == "log":
            log_rows = await (
                await conn.execute(
                    "SELECT at, action, detail FROM admin_log ORDER BY id DESC LIMIT 15"
                )
            ).fetchall()
            log_shaped = []
            for row in log_rows:
                at_dt = _parse_dt(row["at"])
                # Unparseable timestamps render as a dash, not a 500 (n3).
                at_text = fmt.datetime_russian(at_dt) + " UTC" if at_dt is not None else "—"
                log_shaped.append(
                    {
                        "at_text": at_text,
                        "action_label": ACTION_LABELS.get(row["action"], row["action"]),
                        "detail": row["detail"],
                    }
                )
            context["log_rows"] = log_shaped
    return templates.TemplateResponse(request, "admin.html", context)


@router.post("/ui/admin/servers/{server_id}/approve", name="admin_approve_server")
async def admin_approve_server(request: Request, server_id: str):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, form = guard
    tier = form.get("tier", "")
    try:
        sid = uuid.UUID(server_id)
    except ValueError:
        # Raw path strings that are not UUIDs would hit the uuid column and
        # raise DataError -> uncaught 500 (review m5); answer like main.py.
        return _api_error_page(request, logic.ApiError(404, "server_not_found", server_id))
    try:
        async with db.connection() as conn:
            # approve_server takes SELECT ... FOR UPDATE row locks, which are
            # meaningless on an autocommit connection: run it inside a
            # transaction, like main.py's /admin approve endpoint (m5).
            async with conn.transaction():
                await logic.approve_server(conn, sid, tier)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    msg = quote(f"Сервер подтверждён, сложность: {fmt.tier_name(tier)}")
    return RedirectResponse(f"/ui/admin?tab=servers&msg={msg}", status_code=303)


@router.post("/ui/admin/servers/{server_id}/resume", name="admin_resume_server")
async def admin_resume_server(request: Request, server_id: str):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, _form = guard
    try:
        sid = uuid.UUID(server_id)
    except ValueError:
        return _api_error_page(request, logic.ApiError(404, "server_not_found", server_id))
    try:
        async with db.connection() as conn:
            # Same transaction discipline as the approve handler (review m5):
            # resume_server's FOR UPDATE locks need a real transaction.
            async with conn.transaction():
                await logic.resume_server(conn, sid)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    msg = quote("Сервер возобновлён")
    return RedirectResponse(f"/ui/admin?tab=servers&msg={msg}", status_code=303)


@router.post("/ui/admin/invites", name="admin_create_invite")
async def admin_create_invite(request: Request):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    payload, form = guard
    note = (form.get("note") or "").strip()
    try:
        async with db.connection() as conn:
            code, expires_at = await logic.create_invite(conn, note)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    # The code is shown exactly once, directly in the POST response: no redirect.
    context = _base_admin_ctx(request, payload, tab="invites", msg="")
    context["new_invite"] = {"code": code, "expires_text": fmt.datetime_russian(expires_at)}
    return templates.TemplateResponse(request, "admin.html", context)


@router.post("/ui/admin/settings", name="admin_settings")
async def admin_settings(request: Request):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, form = guard
    applied = 0
    try:
        async with db.transaction() as conn:
            for key, _label, _hint in SETTINGS_FIELDS:
                if key not in form:  # partial submit: only present keys are saved
                    continue
                try:
                    value = int(form[key].strip())
                except ValueError:
                    raise logic.ApiError(422, "setting_out_of_range", key) from None
                await logic.set_setting(conn, key, value)
                applied += 1
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    msg = quote(f"Настройки сохранены ({applied} шт.)")
    return RedirectResponse(f"/ui/admin?tab=settings&msg={msg}", status_code=303)


@router.post("/ui/admin/prices", name="admin_prices")
async def admin_prices(request: Request):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, form = guard
    sku = form.get("sku", "")
    tier = form.get("tier", "")
    action = form.get("action", "save")
    try:
        corridor_pct = int(form.get("corridor_pct", "0"))
    except ValueError:
        return _api_error_page(request, logic.ApiError(422, "bad_price", "corridor"))
    try:
        async with db.connection() as conn:
            if action == "take":
                reports = await logic.price_reports(conn)
                report = next(
                    (row for row in reports if row["sku"] == sku and row["tier"] == tier), None
                )
                if report is None:
                    raise logic.ApiError(404, "no_game_prices", f"{sku}/{tier}")
                ref_price_c = int(report["price_c"])
            else:
                ref_price_c = int(form.get("ref_price_c", "0"))
            await logic.set_price(conn, sku, tier, ref_price_c, corridor_pct)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    except ValueError:
        return _api_error_page(request, logic.ApiError(422, "bad_price", "ref"))
    msg = quote(f"Цена «{fmt.crop_name(sku)}» ({fmt.tier_name(tier)}) обновлена")
    return RedirectResponse(f"/ui/admin?tab=prices&msg={msg}", status_code=303)


@router.post("/ui/admin/sweep", name="admin_sweep")
async def admin_sweep(request: Request):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, form = guard
    try:
        shift_seconds = int(form.get("shift_seconds") or 0)
    except ValueError:
        shift_seconds = 0
    if shift_seconds != 0 and not ENV.test_mode:
        return error_page(request, 403, "test_mode_off", back_url="/ui/admin?tab=sweep")
    now = logic.utcnow() + timedelta(seconds=shift_seconds)
    try:
        async with db.connection() as conn:
            result = await logic.run_sweep(conn, now=now)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    msg = quote(
        "Проход завершён: заказов — {orders}, лотов — {lots},"
        " помечено неактивными — {inactive}, заархивировано — {archived}".format(
            orders=result["orders_expired"],
            lots=result["lots_expired"],
            inactive=result["servers_inactive"],
            archived=result["servers_archived"],
        )
    )
    return RedirectResponse(f"/ui/admin?tab=sweep&msg={msg}", status_code=303)


@router.post("/ui/admin/audit", name="admin_audit")
async def admin_audit(request: Request):
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    payload, _form = guard
    try:
        async with db.connection() as conn:
            result = await logic.run_audit(conn)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    context = _base_admin_ctx(request, payload, tab="audit", msg="")
    context["audit_result"] = result
    return templates.TemplateResponse(request, "admin.html", context)


# ---------------------------------------------------------------------------
# Test tools (ENV.test_mode only)
# ---------------------------------------------------------------------------


@router.post("/ui/admin/_test/age_server", name="admin_test_age_server")
async def admin_test_age_server(request: Request):
    if not ENV.test_mode:
        return error_page(request, 403, "test_mode_off", back_url="/ui/admin")
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    _payload, form = guard
    server_id = form.get("server_id", "")
    try:
        seconds = int(form.get("seconds", "0"))
    except ValueError:
        seconds = 0
    # Reject out-of-range values instead of moving last_heartbeat into the
    # future or overflowing timedelta (review m6, same bounds as main.py's
    # AgeServerIn).
    if seconds < 0 or seconds > 316_224_000:
        return error_page(request, 422, "bad_seconds", back_url="/ui/admin?tab=test")
    try:
        sid = uuid.UUID(server_id)
    except ValueError:
        return _api_error_page(request, logic.ApiError(404, "server_not_found", server_id))
    try:
        async with db.connection() as conn:
            await logic.age_server(conn, sid, seconds)
    except logic.ApiError as exc:
        return _api_error_page(request, exc)
    msg = quote(f"Сервер постарен на {seconds} с")
    return RedirectResponse(f"/ui/admin?tab=test&msg={msg}", status_code=303)


@router.post("/ui/admin/_test/reset_limits", name="admin_test_reset_limits")
async def admin_test_reset_limits(request: Request):
    if not ENV.test_mode:
        return error_page(request, 403, "test_mode_off", back_url="/ui/admin")
    guard = await _require_admin(request)
    if not isinstance(guard, tuple):
        return guard
    ratelimit.reset_all()
    msg = quote("Лимиты сброшены")
    return RedirectResponse(f"/ui/admin?tab=test&msg={msg}", status_code=303)


# ---------------------------------------------------------------------------
# Catch-all 404 (registered last so every real route wins)
# ---------------------------------------------------------------------------


@router.get("/{full_path:path}", name="not_found_page")
async def not_found_page(request: Request, full_path: str):
    return error_page(request, 404, "not_found", back_url="/")