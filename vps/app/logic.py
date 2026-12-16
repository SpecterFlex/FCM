"""Core CrossMarket logic (spec sections 5-7).

Everything the VPS decides lives here: server lifecycle, events (lot
listing, pickups, cancellation), orders, acks, the command queue, the
background sweep, the price index, runtime settings and the audit.

Conventions:
- money is integer cents everywhere (bigint), quantities are integers;
- every mutation runs inside an explicit database transaction;
- the lock order is fixed: farm -> lot -> order -> command (a farm row is
  locked before the lots/orders/commands of the transaction that checks or
  mutates per-farm limits, so no path ever takes a farm lock after a
  lot/order/command lock);
- events and orders are idempotent through processed_ops.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.types.json import Json

from .config import ENV
from .db import db

TIERS = ("easy", "normal", "hard")


class ApiError(Exception):
    """An error with an HTTP status and a stable machine-readable code."""

    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail


class PreCheckFailure(ApiError):
    """A pre-check failure: returned to the agent WITHOUT being saved as a
    processed op, so the agent may retry after fixing the precondition
    (spec section 6.3, first paragraph)."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


async def _fetchone(conn, sql: str, params=()):
    cur = await conn.execute(sql, params)
    return await cur.fetchone()


async def _fetchall(conn, sql: str, params=()):
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


async def _fetchval(conn, sql: str, params=(), column: str = "v"):
    row = await _fetchone(conn, sql, params)
    return row[column] if row else None


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _json_safe(value):
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


# ---------------------------------------------------------------------------
# Settings (spec section 6.9)
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "fee_bps": 500,
    "placement_fee_bps": 0,
    "index_window_days": 7,
    "index_min_deals": 5,
    "index_band_pct": 15,
    "pending_server_ttl_days": 30,
}

SETTING_RANGES = {
    "fee_bps": (0, 3000),
    "placement_fee_bps": (0, 1000),
    "index_window_days": (1, 90),
    "index_min_deals": (1, 100),
    "index_band_pct": (1, 100),
    "pending_server_ttl_days": (1, 365),
}


async def get_settings(conn) -> dict:
    rows = await _fetchall(conn, "SELECT key, value FROM settings")
    settings = dict(DEFAULT_SETTINGS)
    for row in rows:
        if row["key"] in settings:
            try:
                settings[row["key"]] = int(row["value"])
            except (TypeError, ValueError):
                pass
    return settings


async def set_setting(conn, key: str, value) -> None:
    if key not in SETTING_RANGES:
        raise ApiError(422, "unknown_setting", key)
    # Settings are strict integers: reject booleans, floats and non-decimal
    # strings instead of silently truncating them (bool is an int subclass).
    if isinstance(value, bool):
        raise ApiError(422, "setting_out_of_range", key)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text[:1] in ("+", "-") else text
        if not digits or not digits.isascii() or not digits.isdigit():
            raise ApiError(422, "setting_out_of_range", key)
        try:
            number = int(text, 10)
        except ValueError:
            raise ApiError(422, "setting_out_of_range", key) from None
    else:
        raise ApiError(422, "setting_out_of_range", key)
    low, high = SETTING_RANGES[key]
    if number < low or number > high:
        raise ApiError(422, "setting_out_of_range", key)
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, str(number)),
    )
    await log_admin(conn, "settings", f"{key}={number}")


# ---------------------------------------------------------------------------
# Price corridor and index (spec section 6.2)
# ---------------------------------------------------------------------------

async def effective_corridor(conn, sku: str, tier: str, settings: dict | None = None) -> dict:
    """Effective [lo, hi] price bounds for a commodity in a tier, narrowing
    the hard corridor by the deal index when there are enough deals."""
    settings = settings or await get_settings(conn)
    cp = await _fetchone(
        conn,
        "SELECT ref_price_c, corridor_pct FROM commodity_prices WHERE sku = %s AND tier = %s",
        (sku, tier),
    )
    if cp is None:
        raise ApiError(422, "unknown_sku", sku)
    ref, pct = cp["ref_price_c"], cp["corridor_pct"]
    hard_lo = ref * (100 - pct) // 100
    hard_hi = ref * (100 + pct) // 100
    lo, hi = hard_lo, hard_hi
    index_price = None
    n_deals = 0
    pi = await _fetchone(
        conn,
        "SELECT index_price_c, n_deals FROM price_index WHERE sku = %s AND tier = %s",
        (sku, tier),
    )
    if pi is not None:
        index_price = pi["index_price_c"]
        n_deals = pi["n_deals"]
        if n_deals >= settings["index_min_deals"]:
            band = settings["index_band_pct"]
            idx_lo = index_price * (100 - band) // 100
            idx_hi = index_price * (100 + band) // 100
            lo = max(hard_lo, idx_lo)
            hi = min(hard_hi, idx_hi)
            if lo > hi:  # degenerate: fall back to the hard corridor
                lo, hi = hard_lo, hard_hi
    return {"lo": lo, "hi": hi, "index_price_c": index_price, "n_deals": n_deals}


async def recompute_price_index(conn, now: datetime) -> None:
    """Recompute the deal-price index for every (sku, tier) with completed
    deals inside the window; delete rows without deals."""
    settings = await get_settings(conn)
    since = now - timedelta(days=settings["index_window_days"])
    await conn.execute(
        "DELETE FROM price_index WHERE NOT EXISTS ("
        " SELECT 1 FROM orders o WHERE o.sku = price_index.sku AND o.tier = price_index.tier"
        " AND o.status = 'completed' AND o.completed_at > %s)",
        (since,),
    )
    await conn.execute(
        "INSERT INTO price_index (sku, tier, index_price_c, n_deals, updated_at)"
        " SELECT sku, tier,"
        " ROUND(percentile_disc(0.5) WITHIN GROUP (ORDER BY price_c))::bigint,"
        " count(*), %s"
        " FROM orders WHERE status = 'completed' AND completed_at > %s"
        " GROUP BY sku, tier"
        " ON CONFLICT (sku, tier) DO UPDATE SET"
        " index_price_c = EXCLUDED.index_price_c, n_deals = EXCLUDED.n_deals,"
        " updated_at = EXCLUDED.updated_at",
        (now, since),
    )


# ---------------------------------------------------------------------------
# Invites, registration and authentication (spec section 5.1)
# ---------------------------------------------------------------------------

async def create_invite(conn, note: str, now: datetime | None = None) -> tuple[str, datetime]:
    now = now or utcnow()
    code = secrets.token_urlsafe(18)
    expires_at = now + timedelta(hours=24)
    await conn.execute(
        "INSERT INTO invites (code_hash, note, created_at, expires_at)"
        " VALUES (%s, %s, %s, %s)",
        (hash_secret(code), note, now, expires_at),
    )
    await log_admin(conn, "invite", note)
    return code, expires_at


async def register_server(
    conn,
    invite_code: str,
    name: str,
    tier: str,
    save_uid: str,
    game_version: str,
    mod_version: str,
    now: datetime | None = None,
) -> dict:
    now = now or utcnow()
    if tier not in TIERS:
        raise ApiError(422, "bad_tier", tier)
    inv = await _fetchone(
        conn,
        "SELECT * FROM invites WHERE code_hash = %s FOR UPDATE",
        (hash_secret(invite_code),),
    )
    if inv is None:
        raise ApiError(404, "invite_invalid")
    if inv["used_at"] is not None:
        raise ApiError(409, "invite_used")
    if inv["expires_at"] <= now:
        raise ApiError(410, "invite_expired")

    server_id = uuid.uuid4()
    secret = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO servers"
        " (id, name, tier, status, key_hash, save_uid, game_version, mod_version,"
        "  last_heartbeat, created_at)"
        " VALUES (%s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s)",
        (server_id, name, tier, hash_secret(secret), save_uid, game_version, mod_version, now, now),
    )
    await conn.execute(
        "UPDATE invites SET used_at = %s, used_by = %s WHERE id = %s",
        (now, server_id, inv["id"]),
    )
    return {"server_id": str(server_id), "key": f"{server_id}.{secret}", "status": "pending"}


async def authenticate(conn, auth_header: str) -> dict:
    """Validate 'Authorization: Bearer <server_id>.<secret>'. Raises ApiError
    401 on any problem. Archived servers have no key hash and always fail."""
    if not auth_header or not auth_header.lower().startswith("bearer "):
        raise ApiError(401, "missing_key")
    raw = auth_header[7:].strip()
    server_id_text, _, secret = raw.partition(".")
    if not server_id_text or not secret:
        raise ApiError(401, "invalid_key")
    try:
        server_id = uuid.UUID(server_id_text)
    except ValueError:
        raise ApiError(401, "invalid_key")
    server = await _fetchone(conn, "SELECT * FROM servers WHERE id = %s", (server_id,))
    if server is None or server["key_hash"] is None:
        raise ApiError(401, "invalid_key")
    if not hmac.compare_digest(hash_secret(secret), server["key_hash"]):
        raise ApiError(401, "invalid_key")
    return dict(server)


# ---------------------------------------------------------------------------
# Heartbeat (spec sections 5.2, 5.3)
# ---------------------------------------------------------------------------

async def heartbeat(conn, server: dict, payload: dict, now: datetime | None = None) -> dict:
    now = now or utcnow()
    status = server["status"]
    tier = payload.get("tier") or server["tier"]
    save_uid = (payload.get("save_uid") or "").strip()
    op_counter = int(payload.get("op_counter") or 0)

    # Connection bookkeeping happens for every status.
    await conn.execute(
        "UPDATE servers SET last_heartbeat = %s, game_version = %s, mod_version = %s WHERE id = %s",
        (now, payload.get("game_version") or "", payload.get("mod_version") or "", server["id"]),
    )

    result = {"status": status, "reason": server.get("suspend_reason") or "", "commands": [],
              "server_time": now.isoformat()}

    if status == "pending":
        # Farms are ignored until approval; only time and versions update.
        return result

    if status == "suspended":
        result["status"] = "suspended"
        result["reason"] = server.get("suspend_reason") or ""
        return result

    # active / inactive: run the integrity checks (spec section 5.3).
    violation = None
    if tier != server["tier"]:
        violation = "tier_changed"
    elif save_uid and server["save_uid"] and save_uid != server["save_uid"]:
        violation = "save_uid_changed"
    elif op_counter < server["op_counter"]:
        violation = "save_rollback"

    if violation:
        await conn.execute(
            "UPDATE servers SET status = 'suspended', suspend_reason = %s,"
            " reported_save_uid = %s, reported_op_counter = %s WHERE id = %s",
            (violation, save_uid or None, op_counter, server["id"]),
        )
        result["status"] = "suspended"
        result["reason"] = violation
        return result

    # Checks passed: an inactive server becomes active again.
    if status == "inactive":
        status = "active"
        await conn.execute(
            "UPDATE servers SET status = 'active', suspend_reason = NULL WHERE id = %s",
            (server["id"],),
        )
        result["status"] = "active"
        result["reason"] = ""

    await conn.execute(
        "UPDATE servers SET op_counter = GREATEST(op_counter, %s) WHERE id = %s",
        (op_counter, server["id"]),
    )

    # Farm sync: create or rename; specialization is frozen at first sight.
    farms_payload = payload.get("farms") or []
    for farm in farms_payload:
        game_farm_id = int(farm.get("game_farm_id") or 0)
        if game_farm_id <= 0:
            continue
        name = (farm.get("name") or f"farm {game_farm_id}").strip()[: ENV.max_name_len]
        exports = [str(s).strip() for s in (farm.get("exports") or []) if str(s).strip()]
        await conn.execute(
            "INSERT INTO farms (server_id, tier, game_farm_id, name, exports)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (server_id, game_farm_id)"
            " DO UPDATE SET name = EXCLUDED.name",
            (server["id"], server["tier"], game_farm_id, name, exports),
        )

    result["commands"] = await fetch_commands(conn, server["id"], now)
    return result


async def fetch_commands(conn, server_id, now: datetime) -> list[dict]:
    """Hand out pending commands (and stale 'sent' ones) to a server."""
    retry_before = now - timedelta(seconds=ENV.cmd_retry_s)
    rows = await _fetchall(
        conn,
        "SELECT c.id, c.kind, c.amount_c, c.order_id, c.lot_id, c.memo, c.attempts, f.game_farm_id"
        " FROM commands c JOIN farms f ON f.id = c.farm_id"
        " WHERE c.server_id = %s"
        "   AND (c.status = 'pending' OR (c.status = 'sent' AND c.sent_at < %s))"
        "   AND (c.expires_at IS NULL OR c.expires_at > %s)"
        # Review m3/M3: a credit that was delivered the full retry budget
        # and is still 'sent' is no longer delivered, whether the game
        # refused it (ok = FALSE: sweep step 4 compensates exactly those)
        # or never acked it (ok IS NULL: review M3). A server could keep
        # heartbeating forever without acking, so redelivery would never
        # converge. The unacked case is deliberately NOT compensated (the
        # game may have applied the payout and only the ack was lost): it
        # is surfaced by the audit counter "unacked_credit_commands" and
        # reconciled by ops. See the cleanup-step note about keeping the
        # 'sent' rows around.
        "   AND NOT (c.kind = 'credit' AND c.status = 'sent'"
        "            AND (c.ok = FALSE OR c.ok IS NULL)"
        "            AND c.attempts >= %s)"
        " ORDER BY c.id LIMIT %s"
        " FOR UPDATE OF c SKIP LOCKED",
        (server_id, retry_before, now, MAX_CREDIT_ATTEMPTS, ENV.max_commands_per_pull),
    )
    if not rows:
        return []
    ids = [row["id"] for row in rows]
    await conn.execute(
        "UPDATE commands SET status = 'sent', attempts = attempts + 1, sent_at = %s WHERE id = ANY(%s)",
        (now, ids),
    )
    commands = []
    for row in rows:
        commands.append(
            {
                "command_id": row["id"],
                "type": row["kind"],
                "game_farm_id": row["game_farm_id"],
                "amount_c": row["amount_c"],
                "order_id": row["order_id"],
                "lot_id": row["lot_id"],
                "memo": row["memo"],
                "attempt": row["attempts"] + 1,
            }
        )
    return commands


# ---------------------------------------------------------------------------
# Ledger (spec section 6.10)
# ---------------------------------------------------------------------------

async def post_entries(conn, entries: list[tuple], order_id=None) -> None:
    """Record one double-entry posting. entries: (account, amount_c, kind).
    Zero amounts are skipped; callers guarantee the sum is zero."""
    txn_id = uuid.uuid4()
    for account, amount_c, kind in entries:
        if amount_c == 0:
            continue
        await conn.execute(
            "INSERT INTO ledger (txn_id, account, amount_c, kind, order_id) VALUES (%s, %s, %s, %s, %s)",
            (txn_id, account, amount_c, kind, order_id),
        )


async def add_pickup(conn, farm_id, sku: str, qty: int) -> None:
    if qty <= 0:
        return
    await conn.execute(
        "INSERT INTO pickups (farm_id, sku, qty) VALUES (%s, %s, %s)"
        " ON CONFLICT (farm_id, sku) DO UPDATE SET qty = pickups.qty + EXCLUDED.qty",
        (farm_id, sku, qty),
    )


# ---------------------------------------------------------------------------
# Events (spec sections 6.3, 6.7)
# ---------------------------------------------------------------------------

async def _load_processed(conn, server_id, op_id: str):
    row = await _fetchone(
        conn, "SELECT result FROM processed_ops WHERE server_id = %s AND op_id = %s", (server_id, op_id)
    )
    return row["result"] if row else None


async def _store_processed(conn, server_id, op_id: str, result: dict) -> None:
    await conn.execute(
        "INSERT INTO processed_ops (server_id, op_id, result) VALUES (%s, %s, %s)",
        (server_id, op_id, Json(_json_safe(result))),
    )


async def _farm_of_server(conn, server: dict, game_farm_id: int):
    farm = await _fetchone(
        conn,
        "SELECT * FROM farms WHERE server_id = %s AND game_farm_id = %s",
        (server["id"], game_farm_id),
    )
    return dict(farm) if farm else None


async def handle_event(conn, server: dict, ev: dict, now: datetime | None = None) -> dict:
    """Process one event idempotently. Returns the result dict for the agent.

    Pre-check failures (farm_unknown, unknown_sku, missing_field) raise
    PreCheckFailure and are NOT saved. Business failures are saved together
    with their side effects (goods returned to the pickup cell).
    """
    now = now or utcnow()
    etype = ev["type"]
    op_id = ev["op_id"]

    # --- pre-checks: no side effects, not saved ---------------------------
    farm = None
    if etype in ("export", "pickup"):
        game_farm_id = int(ev.get("game_farm_id") or 0)
        sku = (ev.get("sku") or "").strip()
        qty = int(ev.get("qty") or 0)
        price_c = int(ev.get("price_c") or 0)
        if game_farm_id <= 0 or not sku or qty <= 0 or (etype == "export" and price_c <= 0):
            raise PreCheckFailure(422, "missing_field", etype)
        farm = await _farm_of_server(conn, server, game_farm_id)
        if farm is None:
            raise PreCheckFailure(404, "farm_unknown", str(game_farm_id))
        known = await _fetchone(conn, "SELECT min_lot, min_buy FROM commodities WHERE sku = %s", (sku,))
        if known is None:
            raise PreCheckFailure(422, "unknown_sku", sku)
        ev = dict(ev)
        ev["_farm"] = farm
        ev["_commodity"] = dict(known)
    elif etype == "cancel_lot":
        lot_id = int(ev.get("lot_id") or 0)
        if lot_id <= 0:
            raise PreCheckFailure(422, "missing_field", etype)
    elif etype == "prices":
        prices = ev.get("prices") or []
        if not isinstance(prices, list) or len(prices) > ENV.max_price_reports:
            raise PreCheckFailure(422, "missing_field", "prices")
        for item in prices:
            if not (item.get("sku") or "").strip() or int(item.get("price_c") or 0) <= 0:
                raise PreCheckFailure(422, "missing_field", "prices")
    else:
        raise PreCheckFailure(422, "missing_field", "type")

    # --- idempotency ------------------------------------------------------
    saved = await _load_processed(conn, server["id"], op_id)
    if saved is not None:
        result = dict(saved)
        result["duplicate"] = True
        return result

    # --- process and save (one savepoint) ---------------------------------
    # Business failures are saved together with their side effects so that a
    # retry of the same op_id returns the same answer instead of repeating
    # the side effect.
    try:
        async with conn.transaction():
            try:
                if etype == "export":
                    result = await _do_export(conn, server, ev, now)
                elif etype == "pickup":
                    result = await _do_pickup(conn, server, ev)
                elif etype == "cancel_lot":
                    result = await _do_cancel_lot(conn, server, ev)
                else:
                    result = await _do_prices(conn, server, ev, now)
            except ApiError as exc:
                result = {"op_id": op_id, "ok": False, "error": exc.code, "detail": exc.detail}
            await _store_processed(conn, server["id"], op_id, result)
        return result
    except psycopg.errors.UniqueViolation:
        # A concurrent retry of the same op_id won the race; return its result.
        saved = await _load_processed(conn, server["id"], op_id)
        result = dict(saved or {})
        result["duplicate"] = True
        return result


async def _do_export(conn, server: dict, ev: dict, now: datetime) -> dict:
    farm = ev["_farm"]
    settings = await get_settings(conn)
    sku = ev["sku"].strip()
    qty = int(ev["qty"])
    price_c = int(ev["price_c"])

    async def reject(code: str) -> dict:
        # Goods are already out of the vehicle: put them back into the cell.
        await add_pickup(conn, farm["id"], sku, qty)
        return {"op_id": ev["op_id"], "ok": False, "error": code, "returned_to_pickup": qty}

    # 1. specialization
    if farm["exports"] and sku not in farm["exports"]:
        return await reject("sku_not_in_exports")
    # 2. new-farm cooldown
    age = (now - farm["created_at"]).total_seconds()
    if age < ENV.new_farm_cooldown_s:
        return await reject("farm_cooldown")
    # 3. minimum lot size
    if qty < ev["_commodity"]["min_lot"]:
        return await reject("lot_too_small")
    # 4. price corridor
    corridor = await effective_corridor(conn, sku, server["tier"], settings)
    if not (corridor["lo"] <= price_c <= corridor["hi"]):
        return await reject("price_out_of_corridor")
    # 5. too many active lots
    # Lock the farm row before counting so two concurrent exports of the same
    # farm cannot both pass the limit (lock order: farm -> lot -> order ->
    # command; the lot INSERT below only locks the new row).
    await conn.execute("SELECT id FROM farms WHERE id = %s FOR UPDATE", (farm["id"],))
    active_count = await _fetchval(
        conn,
        "SELECT count(*) AS v FROM lots WHERE seller_farm_id = %s AND status IN ('active', 'pending_fee')",
        (farm["id"],),
    )
    if active_count >= ENV.max_active_lots:
        return await reject("too_many_lots")

    placement_c = qty * price_c * settings["placement_fee_bps"] // 10000
    status = "pending_fee" if placement_c > 0 else "active"
    lot = await _fetchone(
        conn,
        "INSERT INTO lots (seller_farm_id, tier, sku, price_c, qty_total, qty_available, status, created_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (farm["id"], server["tier"], sku, price_c, qty, qty, status, now),
    )
    lot_id = lot["id"]
    result = {"op_id": ev["op_id"], "ok": True, "lot_id": lot_id}
    if placement_c > 0:
        result["pending_fee_c"] = placement_c
        await conn.execute(
            "INSERT INTO commands"
            " (server_id, farm_id, kind, amount_c, order_id, lot_id, memo, status, expires_at, created_at)"
            " VALUES (%s, %s, 'debit', %s, NULL, %s, %s, 'pending', %s, %s)",
            (
                server["id"],
                farm["id"],
                placement_c,
                lot_id,
                f"placement fee lot {lot_id}",
                now + timedelta(seconds=ENV.order_ttl_s),
                now,
            ),
        )
    return result


async def _do_pickup(conn, server: dict, ev: dict) -> dict:
    farm = ev["_farm"]
    sku = ev["sku"].strip()
    qty = int(ev["qty"])
    row = await _fetchone(
        conn,
        "UPDATE pickups SET qty = qty - %s WHERE farm_id = %s AND sku = %s AND qty >= %s RETURNING qty",
        (qty, farm["id"], sku, qty),
    )
    if row is None:
        raise ApiError(409, "not_enough_in_pickup", f"sku={sku} qty={qty}")
    return {"op_id": ev["op_id"], "ok": True, "left": row["qty"]}


async def _do_cancel_lot(conn, server: dict, ev: dict) -> dict:
    lot_id = int(ev["lot_id"])
    lot = await _fetchone(conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (lot_id,))
    if lot is None or lot["tier"] != server["tier"]:
        raise ApiError(404, "lot_not_found", str(lot_id))
    farm = await _fetchone(conn, "SELECT * FROM farms WHERE id = %s", (lot["seller_farm_id"],))
    if farm is None or farm["server_id"] != server["id"]:
        raise ApiError(404, "lot_not_found", str(lot_id))
    if lot["status"] != "active":
        raise ApiError(409, "lot_not_active", lot["status"])
    returned = lot["qty_available"]
    await conn.execute(
        "UPDATE lots SET qty_returned = qty_returned + %s, qty_available = 0, status = 'cancelled' WHERE id = %s",
        (returned, lot_id),
    )
    if returned > 0:
        await add_pickup(conn, farm["id"], lot["sku"], returned)
    return {"op_id": ev["op_id"], "ok": True, "returned_to_pickup": returned}


async def _do_prices(conn, server: dict, ev: dict, now: datetime) -> dict:
    accepted = 0
    for item in ev.get("prices") or []:
        sku = (item.get("sku") or "").strip()
        price_c = int(item.get("price_c") or 0)
        if price_c <= 0:
            continue
        known = await _fetchone(conn, "SELECT 1 AS v FROM commodities WHERE sku = %s", (sku,))
        if known is None:
            continue  # unknown skus are skipped, not an error
        await conn.execute(
            "INSERT INTO price_reports (server_id, sku, price_c, reported_at) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (server_id, sku) DO UPDATE SET price_c = EXCLUDED.price_c,"
            " reported_at = EXCLUDED.reported_at",
            (server["id"], sku, price_c, now),
        )
        accepted += 1
    return {"op_id": ev["op_id"], "ok": True, "accepted": accepted}


# ---------------------------------------------------------------------------
# Orders (spec section 6.5)
# ---------------------------------------------------------------------------

async def create_order(conn, server: dict, op_id: str, game_farm_id: int, lot_id: int,
                       qty: int, now: datetime | None = None) -> dict:
    now = now or utcnow()
    saved = await _load_processed(conn, server["id"], op_id)
    if saved is not None:
        result = dict(saved)
        result["duplicate"] = True
        return result
    try:
        async with conn.transaction():
            result = await _create_order_inner(conn, server, op_id, game_farm_id, lot_id, qty, now)
            await _store_processed(conn, server["id"], op_id, result)
        return result
    except psycopg.errors.UniqueViolation:
        saved = await _load_processed(conn, server["id"], op_id)
        result = dict(saved or {})
        result["duplicate"] = True
        return result


async def _create_order_inner(conn, server: dict, op_id: str, game_farm_id: int,
                              lot_id: int, qty: int, now: datetime) -> dict:
    settings = await get_settings(conn)

    # 1. buyer farm, locked: this serialises concurrent orders from the same
    # farm against the turnover check below (lock order: farm -> lot -> order
    # -> command; the farm lock is taken here, before the lot lock).
    buyer = await _fetchone(
        conn,
        "SELECT * FROM farms WHERE server_id = %s AND game_farm_id = %s FOR UPDATE",
        (server["id"], game_farm_id),
    )
    if buyer is None:
        raise ApiError(404, "farm_unknown", str(game_farm_id))

    # 2-3. the lot, locked in tier order
    lot = await _fetchone(conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (lot_id,))
    if lot is None:
        raise ApiError(404, "lot_not_found", str(lot_id))
    if lot["tier"] != server["tier"]:
        raise ApiError(403, "tier_mismatch")

    # 4. lot status
    if lot["status"] != "active":
        raise ApiError(409, "lot_not_active", lot["status"])

    # 5. seller availability
    seller = await _fetchone(conn, "SELECT * FROM farms WHERE id = %s", (lot["seller_farm_id"],))
    seller_server = await _fetchone(conn, "SELECT * FROM servers WHERE id = %s", (seller["server_id"],))
    if seller_server["status"] != "active":
        raise ApiError(409, "seller_unavailable", seller_server["status"])

    # 6-7. same farm / same server
    if seller["id"] == buyer["id"]:
        raise ApiError(409, "own_lot")
    if not ENV.allow_same_server and seller_server["id"] == server["id"]:
        raise ApiError(409, "same_server")

    # 8. specialization of the buyer
    sku = lot["sku"]
    if buyer["exports"] and sku in buyer["exports"]:
        raise ApiError(409, "sku_blocked_by_specialization", sku)

    # 9. cooldown
    age = (now - buyer["created_at"]).total_seconds()
    if age < ENV.new_farm_cooldown_s:
        raise ApiError(409, "farm_cooldown")

    # 10. quantity
    if qty > lot["qty_available"]:
        raise ApiError(409, "insufficient_lot_quantity", f"available={lot['qty_available']}")

    # 11. minimum buy
    min_buy = await _fetchval(conn, "SELECT min_buy AS v FROM commodities WHERE sku = %s", (sku,))
    if qty < min_buy and qty != lot["qty_available"]:
        raise ApiError(422, "below_min_buy", f"min_buy={min_buy}")

    # 12. daily turnover limit
    total_c = qty * lot["price_c"]
    fee_c = total_c * settings["fee_bps"] // 10000
    day_ago = now - timedelta(hours=24)
    spent = await _fetchval(
        conn,
        "SELECT COALESCE(SUM(total_c), 0) AS v FROM orders"
        " WHERE buyer_farm_id = %s AND status IN ('reserved', 'completed') AND created_at > %s",
        (buyer["id"], day_ago),
    )
    if spent + total_c > ENV.daily_turnover_c:
        raise ApiError(429, "daily_limit", f"spent={spent} total={total_c}")

    # --- apply -------------------------------------------------------------
    await conn.execute(
        "UPDATE lots SET qty_available = qty_available - %s, qty_reserved = qty_reserved + %s WHERE id = %s",
        (qty, qty, lot_id),
    )
    expires_at = now + timedelta(seconds=ENV.order_ttl_s)
    order = await _fetchone(
        conn,
        "INSERT INTO orders"
        " (lot_id, tier, buyer_farm_id, seller_farm_id, sku, qty, price_c, total_c, fee_c,"
        "  status, created_at, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'reserved', %s, %s)"
        " RETURNING id",
        (lot_id, server["tier"], buyer["id"], seller["id"], sku, qty, lot["price_c"], total_c, fee_c,
         now, expires_at),
    )
    order_id = order["id"]
    await conn.execute(
        "INSERT INTO commands"
        " (server_id, farm_id, kind, amount_c, order_id, memo, status, expires_at, created_at)"
        " VALUES (%s, %s, 'debit', %s, %s, %s, 'pending', %s, %s)",
        (server["id"], buyer["id"], total_c, order_id, f"order {order_id}", expires_at, now),
    )
    return {
        "op_id": op_id,
        "ok": True,
        "order_id": order_id,
        "total_c": total_c,
        "fee_c": fee_c,
        "expires_at": iso(expires_at),
    }


async def get_order_for_server(conn, server: dict, order_id: int):
    row = await _fetchone(
        conn,
        "SELECT o.* FROM orders o"
        " JOIN farms b ON b.id = o.buyer_farm_id"
        " JOIN farms s ON s.id = o.seller_farm_id"
        " WHERE o.id = %s AND (b.server_id = %s OR s.server_id = %s)",
        (order_id, server["id"], server["id"]),
    )
    if row is None:
        raise ApiError(404, "order_not_found", str(order_id))
    return dict(row)


# ---------------------------------------------------------------------------
# Acks (spec section 6.6)
# ---------------------------------------------------------------------------

async def _credit_or_sink(conn, farm_id, amount_c: int, order_id, memo: str,
                          now: datetime) -> None:
    """Queue a credit for a farm, unless its server is archived.

    Archived servers have no key left, so a credit addressed to them can never
    be delivered.  The owed amount is sunk farm -> treasury immediately, using
    the same entries the archive sweep posts for queued credits.
    """
    # Review n1: same zero guard as post_entries / add_pickup. A zero (or
    # negative) amount must never queue a credit command — commands.amount_c
    # has CHECK (amount_c > 0), which would abort the whole ack transaction —
    # nor post ledger entries for it.
    if amount_c <= 0:
        return
    farm = await _fetchone(
        conn,
        "SELECT f.*, s.status AS server_status FROM farms f"
        " JOIN servers s ON s.id = f.server_id WHERE f.id = %s",
        (farm_id,),
    )
    if farm is None:
        raise ApiError(404, "farm_unknown", str(farm_id))
    if farm["server_status"] == "archived":
        if amount_c:
            await post_entries(
                conn,
                [(f"farm:{farm['id']}", -amount_c, "sink_archived"),
                 ("treasury", amount_c, "sink_archived")],
                order_id=order_id,
            )
        return
    await conn.execute(
        "INSERT INTO commands"
        " (server_id, farm_id, kind, amount_c, order_id, memo, status, created_at)"
        " VALUES (%s, %s, 'credit', %s, %s, %s, 'pending', %s)",
        (farm["server_id"], farm["id"], amount_c, order_id, memo, now),
    )


async def _lock_debit_targets(conn, cmd: dict):
    """Lock an order/lot pair in the documented lot -> order order."""
    order = None
    lot = None
    if cmd["order_id"] is not None:
        probe = await _fetchone(
            conn, "SELECT lot_id FROM orders WHERE id = %s", (cmd["order_id"],)
        )
        if probe is not None:
            lot = await _fetchone(
                conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (probe["lot_id"],)
            )
            order = await _fetchone(
                conn, "SELECT * FROM orders WHERE id = %s FOR UPDATE", (cmd["order_id"],)
            )
    elif cmd["lot_id"] is not None:
        lot = await _fetchone(
            conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (cmd["lot_id"],)
        )
    return order, lot


async def handle_ack(conn, server_id, command_id: int, ok: bool, reason: str,
                     now: datetime | None = None) -> dict:
    now = now or utcnow()
    # Resolve ownership first without locking, then take locks in the fixed
    # lot -> order -> command order shared with the sweep and order paths.
    snapshot = await _fetchone(
        conn,
        "SELECT * FROM commands WHERE id = %s AND server_id = %s",
        (command_id, server_id),
    )
    if snapshot is None:
        return {"command_id": command_id, "result": "unknown_command"}

    order = None
    lot = None
    if snapshot["kind"] == "debit":
        order, lot = await _lock_debit_targets(conn, snapshot)

    cmd = await _fetchone(
        conn,
        "SELECT * FROM commands WHERE id = %s AND server_id = %s FOR UPDATE",
        (command_id, server_id),
    )
    if cmd is None:
        return {"command_id": command_id, "result": "unknown_command"}
    if cmd["status"] in ("acked", "failed"):
        return {"command_id": command_id, "result": "duplicate"}
    if cmd["status"] not in ("sent", "expired"):
        # Only commands that were actually delivered may be acked: delivery
        # marks them 'sent' in the same transaction as the heartbeat response
        # that carries them (fetch_commands), and the sweep moves a stale
        # 'sent' command to 'expired' so a late ack can still settle it.
        # 'pending' was never delivered and 'cancelled' was withdrawn by
        # sweep/archive, so acking either would move money that never left
        # the game server. Treat them like a foreign command.
        return {"command_id": command_id, "result": "unknown_command"}

    if not ok:
        await _ack_failed(conn, cmd, reason, now, order, lot)
        return {"command_id": command_id, "result": "ok"}

    if cmd["kind"] == "credit":
        await conn.execute(
            "UPDATE commands SET status = 'acked', ok = TRUE, reason = NULL, acked_at = %s WHERE id = %s",
            (now, command_id),
        )
        return {"command_id": command_id, "result": "ok"}

    # debit
    if cmd["order_id"] is not None:
        await _ack_debit_order(conn, cmd, now, order, lot)
    elif cmd["lot_id"] is not None:
        await _ack_debit_placement(conn, cmd, now, lot)
    else:
        await conn.execute(
            "UPDATE commands SET status = 'acked', ok = TRUE, acked_at = %s WHERE id = %s",
            (now, command_id),
        )
    return {"command_id": command_id, "result": "ok"}


# A credit the game keeps refusing is retried this many times (fetch_commands
# bumps `attempts` on every delivery) before the books are compensated.
MAX_CREDIT_ATTEMPTS = 10

# Per-pass batch size for the sweep steps that process candidate rows one by
# one, so a long outage cannot turn one sweep pass into a giant locking
# transaction; the next pass (sweep_interval_s later) continues where this
# one stopped.
SWEEP_BATCH = 500


async def _ack_failed(conn, cmd: dict, reason: str, now: datetime,
                      order=None, lot=None) -> None:
    reason = (reason or "ack_rejected")[:200]
    if cmd["kind"] == "credit":
        await _ack_credit_failed(conn, cmd, reason, now)
        return
    if cmd["kind"] == "debit" and cmd["order_id"] is not None:
        if order is None or lot is None:
            order, lot = await _lock_debit_targets(conn, cmd)
        if order is not None and order["status"] == "reserved":
            if lot is not None:
                if lot["status"] == "active":
                    await conn.execute(
                        "UPDATE lots SET qty_available = qty_available + %s, qty_reserved = qty_reserved - %s"
                        " WHERE id = %s",
                        (order["qty"], order["qty"], lot["id"]),
                    )
                else:
                    # The lot is no longer sellable: the reservation becomes returned goods.
                    await conn.execute(
                        "UPDATE lots SET qty_returned = qty_returned + %s, qty_reserved = qty_reserved - %s"
                        " WHERE id = %s",
                        (order["qty"], order["qty"], lot["id"]),
                    )
                    await add_pickup(conn, lot["seller_farm_id"], lot["sku"], order["qty"])
            await conn.execute(
                "UPDATE orders SET status = 'rejected', reason = %s WHERE id = %s",
                (reason, order["id"]),
            )
    elif cmd["kind"] == "debit" and cmd["lot_id"] is not None:
        # Placement fee declined: cancel the lot, goods back to the seller.
        if lot is None:
            lot = await _fetchone(
                conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (cmd["lot_id"],)
            )
        if lot is not None and lot["status"] == "pending_fee":
            await conn.execute(
                "UPDATE lots SET qty_returned = qty_returned + qty_available, qty_available = 0,"
                " status = 'cancelled' WHERE id = %s",
                (lot["id"],),
            )
            await add_pickup(conn, lot["seller_farm_id"], lot["sku"], lot["qty_available"])
    await conn.execute(
        "UPDATE commands SET status = 'failed', ok = FALSE, reason = %s, acked_at = %s WHERE id = %s",
        (reason, now, cmd["id"]),
    )


async def _ack_credit_failed(conn, cmd: dict, reason: str, now: datetime) -> None:
    """A credit the game refused to apply (payout / refund / fee refund).

    Bounded retry: while `attempts` is below MAX_CREDIT_ATTEMPTS the command
    stays 'sent' with the refusal reason, so the stale-sent redelivery in
    fetch_commands re-offers it after cmd_retry_s (no backoff column needed).
    Once attempts are exhausted the credit will never reach the farm in the
    game, so its effect is reversed — the amount is sunk farm -> treasury,
    the same entries the archive path uses for credits that can no longer be
    delivered (ledger kinds are constrained, so 'sink_archived' is reused) —
    and only then is the command marked 'failed'. run_audit reports the
    remaining failed credit commands so divergence stays detectable.
    """
    if cmd["attempts"] < MAX_CREDIT_ATTEMPTS:
        await conn.execute(
            "UPDATE commands SET ok = FALSE, reason = %s WHERE id = %s",
            (reason, cmd["id"]),
        )
        return
    await post_entries(
        conn,
        [(f"farm:{cmd['farm_id']}", -cmd["amount_c"], "sink_archived"),
         ("treasury", cmd["amount_c"], "sink_archived")],
        order_id=cmd["order_id"],
    )
    await conn.execute(
        "UPDATE commands SET status = 'failed', ok = FALSE, reason = %s, acked_at = %s WHERE id = %s",
        (reason, now, cmd["id"]),
    )


async def _ack_debit_order(conn, cmd: dict, now: datetime, order=None, lot=None) -> None:
    if order is None:
        order, lot = await _lock_debit_targets(conn, cmd)
    if order is None:
        raise ApiError(404, "order_not_found", str(cmd["order_id"]))
    total_c = order["total_c"]
    fee_c = order["fee_c"]
    buyer_account = f"farm:{order['buyer_farm_id']}"
    seller_account = f"farm:{order['seller_farm_id']}"

    # The money left the buyer in the game: move it from the farm to escrow.
    await post_entries(conn, [(buyer_account, -total_c, "debit"), ("escrow", total_c, "debit")],
                       order_id=order["id"])

    if order["status"] == "reserved":
        # Normal path: finish the deal.
        if lot is None:
            lot = await _fetchone(
                conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (order["lot_id"],)
            )
        if lot is not None and lot["status"] != "active":
            # Review M-D: the lot is no longer sellable (e.g. drained by
            # the server-inactivation sweep while the order sat 'reserved').
            # Completing the sale would pay the seller for goods the lot
            # already returned. Refund the buyer and hand the reserved goods
            # back to the seller instead — same shape as the expiry path
            # for a non-active lot.
            await conn.execute(
                "UPDATE lots SET qty_returned = qty_returned + %s,"
                " qty_reserved = qty_reserved - %s WHERE id = %s",
                (order["qty"], order["qty"], lot["id"]),
            )
            await add_pickup(conn, lot["seller_farm_id"], lot["sku"], order["qty"])
            await conn.execute(
                "UPDATE orders SET status = 'refunded', reason = 'lot_not_active'"
                " WHERE id = %s",
                (order["id"],),
            )
            await post_entries(
                conn,
                [("escrow", -total_c, "refund"), (buyer_account, total_c, "refund")],
                order_id=order["id"],
            )
            await _credit_or_sink(
                conn, order["buyer_farm_id"], total_c, order["id"],
                f"refund order {order['id']}", now,
            )
        else:
            if lot is not None:
                await conn.execute(
                    "UPDATE lots SET qty_reserved = qty_reserved - %s, qty_sold = qty_sold + %s WHERE id = %s",
                    (order["qty"], order["qty"], lot["id"]),
                )
                remaining = lot["qty_available"] + lot["qty_reserved"] - order["qty"]
                if lot["status"] == "active" and remaining == 0:
                    await conn.execute("UPDATE lots SET status = 'sold' WHERE id = %s", (lot["id"],))
            await conn.execute(
                "UPDATE orders SET status = 'completed', completed_at = %s WHERE id = %s",
                (now, order["id"]),
            )
            net_c = total_c - fee_c
            await post_entries(
                conn,
                [("escrow", -total_c, "settle"), (seller_account, net_c, "settle"), ("burn", fee_c, "settle")],
                order_id=order["id"],
            )
            await add_pickup(conn, order["buyer_farm_id"], order["sku"], order["qty"])
            # Pay the seller whenever he comes online (no expiry), or sink the
            # payout if the seller's server has been archived meanwhile.
            await _credit_or_sink(
                conn, order["seller_farm_id"], net_c, order["id"],
                f"payout order {order['id']}", now,
            )
    else:
        # Late ack after expiry/rejection: refund the buyer.
        await conn.execute(
            "UPDATE orders SET status = 'refunded', reason = 'late_ack' WHERE id = %s",
            (order["id"],),
        )
        await post_entries(
            conn,
            [("escrow", -total_c, "refund"), (buyer_account, total_c, "refund")],
            order_id=order["id"],
        )
        await _credit_or_sink(
            conn, order["buyer_farm_id"], total_c, order["id"],
            f"refund order {order['id']}", now,
        )
    await conn.execute(
        "UPDATE commands SET status = 'acked', ok = TRUE, acked_at = %s WHERE id = %s",
        (now, cmd["id"]),
    )


async def _ack_debit_placement(conn, cmd: dict, now: datetime, lot=None) -> None:
    if lot is None:
        lot = await _fetchone(conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (cmd["lot_id"],))
    farm_account = f"farm:{cmd['farm_id']}"
    amount_c = cmd["amount_c"]

    if lot is not None and lot["status"] == "pending_fee":
        # Fee collected: escrow it, then burn it, then activate the lot.
        await post_entries(
            conn,
            [(farm_account, -amount_c, "fee_debit"), ("escrow", amount_c, "fee_debit")],
        )
        await conn.execute("UPDATE lots SET status = 'active' WHERE id = %s", (lot["id"],))
        await post_entries(
            conn,
            [("escrow", -amount_c, "placement_fee"), ("burn", amount_c, "placement_fee")],
        )
    else:
        # Late ack after the lot was cancelled: collect and give it right back.
        await post_entries(
            conn,
            [(farm_account, -amount_c, "fee_debit"), ("escrow", amount_c, "fee_debit")],
        )
        await post_entries(
            conn,
            [("escrow", -amount_c, "fee_refund"), (farm_account, amount_c, "fee_refund")],
        )
        await _credit_or_sink(
            conn, cmd["farm_id"], amount_c, None,
            f"refund placement fee command {cmd['id']}", now,
        )
    await conn.execute(
        "UPDATE commands SET status = 'acked', ok = TRUE, acked_at = %s WHERE id = %s",
        (now, cmd["id"]),
    )


# ---------------------------------------------------------------------------
# Background sweep (spec section 7)
# ---------------------------------------------------------------------------

async def run_sweep(conn, now: datetime | None = None) -> dict:
    """One pass of the background maintenance. Each object is handled in its
    own transaction. The per-item steps process at most SWEEP_BATCH candidates
    per pass so a backlog does not create one giant locking transaction; the
    next pass continues. Returns counters for the API response.

    Step 4 compensates stuck credits (review m3): commands the game refused
    MAX_CREDIT_ATTEMPTS times and never acked. fetch_commands stops delivering
    them (a server that heartbeats but never acks would otherwise be redelivered
    forever), so the sweep sinks them farm -> treasury and marks them 'failed',
    exactly like a refused ack with exhausted attempts. It runs after the
    archive step, which already cancels (and sinks) commands of archived
    servers, so no credit is ever sunk twice.
    """
    now = now or utcnow()
    counts = {
        "orders_expired": 0,
        "lots_expired": 0,
        "servers_inactive": 0,
        "servers_archived": 0,
        "credits_compensated": 0,
    }

    # 1. expired orders: release the reservation, expire the debit command.
    async with conn.transaction():
        candidates = await _fetchall(
            conn,
            "SELECT id, lot_id FROM orders"
            " WHERE status = 'reserved' AND expires_at <= %s ORDER BY id LIMIT %s",
            (now, SWEEP_BATCH),
        )
        for candidate in candidates:
            # Lock lot -> order, then re-check status: a concurrent ack or
            # sweep may have finished or already expired this order.
            lot = await _fetchone(
                conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (candidate["lot_id"],)
            )
            order = await _fetchone(
                conn, "SELECT * FROM orders WHERE id = %s FOR UPDATE", (candidate["id"],)
            )
            if order is None or order["status"] != "reserved" or order["expires_at"] > now:
                continue
            if lot is not None:
                if lot["status"] == "active":
                    await conn.execute(
                        "UPDATE lots SET qty_available = qty_available + %s, qty_reserved = qty_reserved - %s"
                        " WHERE id = %s",
                        (order["qty"], order["qty"], lot["id"]),
                    )
                else:
                    await conn.execute(
                        "UPDATE lots SET qty_returned = qty_returned + %s, qty_reserved = qty_reserved - %s"
                        " WHERE id = %s",
                        (order["qty"], order["qty"], lot["id"]),
                    )
                    await add_pickup(conn, lot["seller_farm_id"], lot["sku"], order["qty"])
            await conn.execute(
                "UPDATE orders SET status = 'expired', reason = 'ack_timeout' WHERE id = %s",
                (order["id"],),
            )
            await conn.execute(
                "UPDATE commands SET status = 'cancelled'"
                " WHERE order_id = %s AND status = 'pending'",
                (order["id"],),
            )
            # Review M2: a 'sent' debit that expires without an ack may have
            # been applied by the game already — the ledger only learns of it
            # through the ack. Record the potential loss in admin_log (same
            # transaction, so the log and the status change commit or roll
            # back together). No money is moved: on a live server a late ack
            # can still settle it; the audit counter
            # "unacked_debit_commands" tracks everything left unsettled.
            expired = await _fetchall(
                conn,
                "UPDATE commands SET status = 'expired'"
                " WHERE order_id = %s AND status = 'sent'"
                " RETURNING id, kind, amount_c, farm_id, server_id",
                (order["id"],),
            )
            for cmd in expired:
                if cmd["kind"] == "debit":
                    await log_admin(
                        conn,
                        "unacked_debit",
                        f"order debit expired without ack: command={cmd['id']} "
                        f"order={order['id']} farm={cmd['farm_id']} "
                        f"server={cmd['server_id']} amount_c={cmd['amount_c']}",
                    )
            counts["orders_expired"] += 1

    # 2. unpaid pending_fee lots whose fee command is no longer payable.
    async with conn.transaction():
        candidates = await _fetchall(
            conn,
            "SELECT id FROM lots WHERE status = 'pending_fee' ORDER BY id LIMIT %s",
            (SWEEP_BATCH,),
        )
        for candidate in candidates:
            # Lock lot -> command and re-check: a concurrent late fee ack may
            # have activated or refunded the lot since the candidate scan.
            lot = await _fetchone(
                conn, "SELECT * FROM lots WHERE id = %s FOR UPDATE", (candidate["id"],)
            )
            if lot is None or lot["status"] != "pending_fee":
                continue
            cmd = await _fetchone(
                conn,
                "SELECT * FROM commands WHERE lot_id = %s AND kind = 'debit' AND order_id IS NULL"
                " ORDER BY id DESC LIMIT 1 FOR UPDATE",
                (lot["id"],),
            )
            payable = (
                cmd is not None
                and cmd["status"] in ("pending", "sent")
                and (cmd["expires_at"] is None or cmd["expires_at"] > now)
            )
            if payable:
                continue
            if cmd is not None and cmd["status"] == "pending":
                await conn.execute("UPDATE commands SET status = 'cancelled' WHERE id = %s", (cmd["id"],))
            elif cmd is not None and cmd["status"] == "sent":
                await conn.execute("UPDATE commands SET status = 'expired' WHERE id = %s", (cmd["id"],))
            returned = lot["qty_available"]
            await conn.execute(
                "UPDATE lots SET qty_returned = qty_returned + qty_available, qty_available = 0,"
                " status = 'cancelled' WHERE id = %s",
                (lot["id"],),
            )
            if returned > 0:
                await add_pickup(conn, lot["seller_farm_id"], lot["sku"], returned)
            counts["lots_expired"] += 1

    # 3. silent servers: inactive after 7 days, archived after 30.
    # Review N2: the inactive pass used to lock every active lot of every
    # newly-inactive server in one transaction, ignoring SWEEP_BATCH. Lot
    # work is now batched like every other step. The drain query below runs
    # first and cancels up to SWEEP_BATCH active lots of servers that are
    # (or are about to become) inactive: past-cutoff servers, servers left
    # 'inactive' by earlier passes, and servers already archived while lots
    # were still active (the archive step can archive a past-cutoff 'active'
    # server directly, so 'archived' must stay in the drain predicate or its
    # lots would never return). The flip to 'inactive' runs after the drain
    # and only when no active lot of the server is left (NOT EXISTS), so a
    # partially-batched server is neither double-counted nor skipped: every
    # pass makes progress on exactly the still-'active' lots (idempotent:
    # cancelled lots no longer match), a fully-drained server flips on the
    # very same pass, and a server with a longer backlog flips on a later
    # one.
    inactive_cutoff = now - timedelta(days=ENV.inactive_after_days)
    async with conn.transaction():
        # Review M-A: two-phase locking. SELECT ... ORDER BY ... LIMIT ...
        # FOR UPDATE locks every row the sort touches before the LIMIT
        # applies, so the LIMIT does not bound the lock set. Pick the batch
        # ids first with a plain (lock-free) SELECT, then lock exactly those
        # rows and re-check 'active' under the lock.
        ids = await _fetchall(
            conn,
            "SELECT l.id, l.seller_farm_id FROM lots l"
            " JOIN farms f ON f.id = l.seller_farm_id"
            " JOIN servers s ON s.id = f.server_id"
            " WHERE l.status = 'active'"
            "   AND (s.status IN ('inactive', 'archived')"
            "        OR (s.status IN ('active', 'suspended') AND s.last_heartbeat <= %s))"
            " ORDER BY l.id LIMIT %s",
            (inactive_cutoff, SWEEP_BATCH),
        )
        lot_ids = [row["id"] for row in ids]
        lots = []
        if lot_ids:
            # Review (round 10): the pickups INSERT below takes an FK FOR
            # KEY SHARE lock on the seller farm row — a farm lock taken
            # after a lot lock, which the module lock-order invariant
            # forbids and which can deadlock with the farm->lot order of
            # order creation. Lock the batch's distinct seller farms in id
            # order before any lot lock.
            farm_ids = sorted({row["seller_farm_id"] for row in ids})
            farm_ph = ",".join(["%s"] * len(farm_ids))
            await _fetchall(
                conn,
                f"SELECT id FROM farms WHERE id IN ({farm_ph}) ORDER BY id FOR UPDATE",
                tuple(farm_ids),
            )
            placeholders = ",".join(["%s"] * len(lot_ids))
            lots = await _fetchall(
                conn,
                "SELECT * FROM lots"
                f" WHERE id IN ({placeholders}) AND status = 'active' ORDER BY id FOR UPDATE",
                tuple(lot_ids),
            )
        for lot in lots:
            returned = lot["qty_available"]
            await conn.execute(
                "UPDATE lots SET qty_returned = qty_returned + qty_available,"
                " qty_available = 0, status = 'cancelled' WHERE id = %s",
                (lot["id"],),
            )
            if returned > 0:
                await add_pickup(conn, lot["seller_farm_id"], lot["sku"], returned)
        # Review M-C: only 'active' servers flip to 'inactive'. A silent
        # 'suspended' server must not be flipped: the heartbeat path turns
        # 'inactive' servers back to 'active' and clears suspend_reason,
        # which would lift an admin/violation suspension without any admin
        # action. Suspended servers stay 'suspended' (the drain above still
        # cancels their stale lots) and the archive step ends them after
        # archive_after_days.
        rows = await _fetchall(
            conn,
            "UPDATE servers SET status = 'inactive'"
            " WHERE status = 'active' AND last_heartbeat <= %s"
            "   AND NOT EXISTS ("
            "     SELECT 1 FROM lots l JOIN farms f ON f.id = l.seller_farm_id"
            "     WHERE f.server_id = servers.id AND l.status = 'active')"
            " RETURNING id, tier",
            (inactive_cutoff,),
        )
        counts["servers_inactive"] = len(rows)

    archive_cutoff = now - timedelta(days=ENV.archive_after_days)
    settings = await get_settings(conn)
    # Pending servers are archived by created_at age (pending_server_ttl_days,
    # default 30): last_heartbeat is refreshed even while pending, so it never
    # ages out a never-approved server. key_hash is nulled like the other
    # archive path so the key stops working; a never-approved server has no
    # farms, lots or commands, so nothing else needs cleaning up.
    pending_cutoff = now - timedelta(days=settings["pending_server_ttl_days"])
    async with conn.transaction():
        rows = await _fetchall(
            conn,
            "UPDATE servers SET status = 'archived', key_hash = NULL"
            " WHERE (status IN ('active', 'suspended', 'inactive') AND last_heartbeat <= %s)"
            "    OR (status = 'pending' AND created_at <= %s)"
            " RETURNING id",
            (archive_cutoff, pending_cutoff),
        )
        counts["servers_archived"] = len(rows)
        # Cancel and sink all pending commands addressed to archived servers,
        # including any credit that was queued concurrently with a previous
        # archive pass and therefore missed by it.
        # Review M-B: delivered-but-never-acked credits (ok IS NULL) are
        # excluded — the game may have applied the payout, the same ack-lost
        # case M2/M3 refuse to compensate. They stay 'sent' forever (an
        # archived server can never fetch them again), the audit counter
        # "unacked_credit_commands" covers them, and excluding them here
        # also keeps them from crowding out the batch.
        commands = await _fetchall(
            conn,
            "SELECT c.* FROM commands c JOIN servers s ON s.id = c.server_id"
            " WHERE s.status = 'archived' AND c.status IN ('pending', 'sent')"
            "   AND NOT (c.kind = 'credit' AND c.status = 'sent' AND c.ok IS NULL)"
            " ORDER BY c.id LIMIT %s FOR UPDATE OF c",
            (SWEEP_BATCH,),
        )
        for cmd in commands:
            if cmd["kind"] == "credit":
                # Unpaid payout of a dead server sinks into the treasury.
                await post_entries(
                    conn,
                    [
                        (f"farm:{cmd['farm_id']}", -cmd["amount_c"], "sink_archived"),
                        ("treasury", cmd["amount_c"], "sink_archived"),
                    ],
                    order_id=cmd["order_id"],
                )
            # Review M2: a 'sent' debit of an archived server can never be
            # acked again (key_hash is NULL), yet the game may have applied
            # it. The money is NOT moved — blind compensation would double
            # spend in the common ack-lost case — the potential loss is
            # recorded in admin_log inside this same transaction (the
            # ledger stays zero-sum) and the audit counter
            # "unacked_debit_commands" tracks it for ops reconciliation.
            if cmd["kind"] == "debit" and cmd["status"] == "sent":
                await log_admin(
                    conn,
                    "unacked_debit",
                    f"archived server without ack: command={cmd['id']} "
                    f"order={cmd['order_id']} farm={cmd['farm_id']} "
                    f"server={cmd['server_id']} amount_c={cmd['amount_c']}",
                )
            await conn.execute(
                "UPDATE commands SET status = 'cancelled', acked_at = %s WHERE id = %s",
                (now, cmd["id"]),
            )

    # 4. stuck credits (review m3): a credit refused the full retry budget
    # (attempts >= MAX_CREDIT_ATTEMPTS, ok = FALSE) that is still 'sent'
    # because the server never acked it. fetch_commands no longer delivers
    # these (a heartbeating server that never acks would loop forever); the
    # compensation happens here: the same ledger effect _ack_credit_failed
    # applies on an exhausted refused ack: sink farm -> treasury, then
    # status = 'failed'. The SELECT ... FOR UPDATE locks the candidate rows
    # in one statement, so no stale re-check is needed. These commands lock
    # command rows only: post_entries inserts new ledger rows and takes no
    # lot/order/farm lock — so the farm -> lot -> order -> command lock order
    # is not disturbed. A concurrent ack on the same command blocks on the
    # row lock and, once this step commits, sees status 'failed' and returns
    # 'duplicate'; if the ack commits first, the filter no longer matches the
    # row. Either way the credit is compensated exactly once. Bounded by
    # SWEEP_BATCH like the other per-item steps.
    async with conn.transaction():
        commands = await _fetchall(
            conn,
            "SELECT * FROM commands"
            " WHERE kind = 'credit' AND status = 'sent' AND ok = FALSE"
            "   AND attempts >= %s"
            " ORDER BY id LIMIT %s FOR UPDATE",
            (MAX_CREDIT_ATTEMPTS, SWEEP_BATCH),
        )
        for row in commands:
            cmd = {
                "id": row["id"],
                "kind": row["kind"],
                "farm_id": row["farm_id"],
                "amount_c": row["amount_c"],
                "order_id": row["order_id"],
                "attempts": row["attempts"],
            }
            await _ack_credit_failed(conn, cmd, "credit_attempts_exhausted", now)
            counts["credits_compensated"] += 1

    # 5. price index.
    async with conn.transaction():
        await recompute_price_index(conn, now)

    # 6. old data cleanup.
    # Policy note: this also bounds the late-ack refund window. Once a command
    # row is deleted, a late ack for it returns unknown_command and no refund
    # can be posted; cleanup_after_days (default 90) is far beyond any
    # realistic command retry/redelivery delay (cmd_retry_s, order_ttl_s).
    # Review M3: note that 'sent' rows are deliberately never deleted — the
    # unacked credits that fetch_commands no longer redelivers (ok IS NULL,
    # attempts >= MAX_CREDIT_ATTEMPTS) must stay in the table so ops can
    # reconcile them via the audit counter "unacked_credit_commands".
    cleanup_cutoff = now - timedelta(days=ENV.cleanup_after_days)
    async with conn.transaction():
        await conn.execute(
            "DELETE FROM commands WHERE status IN ('acked', 'failed', 'cancelled', 'expired')"
            " AND COALESCE(acked_at, sent_at, created_at) <= %s",
            (cleanup_cutoff,),
        )
        await conn.execute("DELETE FROM processed_ops WHERE created_at <= %s", (cleanup_cutoff,))

    return counts


# ---------------------------------------------------------------------------
# Audit (spec section 6.10)
# ---------------------------------------------------------------------------

async def run_audit(conn) -> dict:
    # Review n2: all five checks run inside one transaction. Under the
    # default READ COMMITTED isolation each SELECT takes its own statement
    # snapshot, so the transaction does not pin a single moment; that is
    # fine because every committed state satisfies the invariants by
    # construction (money paths post zero-sum entries atomically), so any
    # interleaving of committed statements is still a valid audit point.
    # The wrapper groups the checks and avoids autocommit surprises.
    async with conn.transaction():
        ledger_sum = await _fetchval(conn, "SELECT COALESCE(SUM(amount_c), 0) AS v FROM ledger")
        escrow_sum = await _fetchval(
            conn, "SELECT COALESCE(SUM(amount_c), 0) AS v FROM ledger WHERE account = 'escrow'"
        )
        bad_postings = await _fetchval(
            conn,
            "SELECT count(*) AS v FROM (SELECT txn_id FROM ledger GROUP BY txn_id"
            " HAVING SUM(amount_c) <> 0) t",
        )
        lot_mismatches = await _fetchall(
            conn,
            "SELECT l.id FROM lots l"
            " WHERE l.qty_sold <> (SELECT COALESCE(SUM(o.qty), 0) FROM orders o"
            "   WHERE o.lot_id = l.id AND o.status = 'completed')"
            "    OR l.qty_reserved <> (SELECT COALESCE(SUM(o.qty), 0) FROM orders o"
            "   WHERE o.lot_id = l.id AND o.status = 'reserved')",
        )
        # Failed credit commands: their money was already compensated
        # (sunk farm -> treasury by _ack_credit_failed), so they do not break
        # the zero-sum invariant and do not affect `ok`; they are reported so
        # the divergence stays visible until the cleanup sweep removes rows.
        failed_credits = await _fetchval(
            conn,
            "SELECT count(*) AS v FROM commands WHERE kind = 'credit' AND status = 'failed'",
        )
        # Review M2: debits the sweep expired without ever receiving an ack.
        # On a live server a late ack can still settle them; once the server
        # is archived (key_hash NULL) the money the game may have applied is
        # lost. Each such loss is also written to admin_log ('unacked_debit')
        # at expiry/archive time; this counter is the ops-side summary.
        unacked_debits = await _fetchval(
            conn,
            "SELECT count(*) AS v FROM commands"
            " WHERE status = 'expired' AND kind = 'debit' AND ok IS NULL",
        )
        # Review M3: credits delivered the full retry budget but never acked
        # (ok IS NULL). fetch_commands no longer redelivers them and they are
        # deliberately NOT compensated — the game may have applied the payout
        # and only the ack was lost — so they stay 'sent' forever (cleanup
        # only removes settled statuses) and ops reconciles them via this
        # counter. Review M-B: the same applies to credits left 'sent' with
        # ok IS NULL when their server was archived (the archive sweep no
        # longer sinks them); they are counted here regardless of attempts.
        # See the cleanup-step note and docs/PROTOCOL.md.
        unacked_credits = await _fetchval(
            conn,
            "SELECT count(*) AS v FROM commands c"
            " JOIN servers s ON s.id = c.server_id"
            " WHERE c.kind = 'credit' AND c.status = 'sent' AND c.ok IS NULL"
            "   AND (c.attempts >= %s OR s.status = 'archived')",
            (MAX_CREDIT_ATTEMPTS,),
        )
    ok = ledger_sum == 0 and escrow_sum == 0 and bad_postings == 0 and not lot_mismatches
    return {
        "ok": ok,
        # int(): SQL aggregates arrive as Decimal via psycopg; the API reports integers.
        "ledger_sum_c": int(ledger_sum or 0),
        "escrow_c": int(escrow_sum or 0),
        "unbalanced_postings": bad_postings,
        "lot_mismatches": [row["id"] for row in lot_mismatches],
        "failed_credit_commands": int(failed_credits or 0),
        "unacked_debit_commands": int(unacked_debits or 0),
        "unacked_credit_commands": int(unacked_credits or 0),
    }


# ---------------------------------------------------------------------------
# Admin operations (spec section 8.3)
# ---------------------------------------------------------------------------

async def log_admin(conn, action: str, detail: str = "") -> None:
    await conn.execute(
        "INSERT INTO admin_log (at, action, detail) VALUES (%s, %s, %s)",
        (utcnow(), action, detail[:500]),
    )


async def list_servers(conn, now: datetime | None = None) -> list[dict]:
    now = now or utcnow()
    rows = await _fetchall(
        conn,
        "SELECT s.*, (SELECT count(*) FROM farms f WHERE f.server_id = s.id) AS farm_count,"
        " (SELECT count(*) FROM lots l JOIN farms f ON f.id = l.seller_farm_id"
        "   WHERE f.server_id = s.id AND l.status = 'active') AS active_lot_count"
        " FROM servers s ORDER BY s.created_at",
    )
    online_cutoff = now - timedelta(seconds=ENV.online_window_s)
    servers = []
    for row in rows:
        servers.append(
            {
                "id": str(row["id"]),
                "name": row["name"],
                "tier": row["tier"],
                "status": row["status"],
                "suspend_reason": row["suspend_reason"],
                "last_heartbeat": iso(row["last_heartbeat"]),
                "created_at": iso(row["created_at"]),
                "online": row["status"] == "active" and row["last_heartbeat"] > online_cutoff,
                "farms": row["farm_count"],
                "active_lots": row["active_lot_count"],
            }
        )
    return servers


async def approve_server(conn, server_id, new_tier: str | None, now: datetime | None = None) -> dict:
    now = now or utcnow()
    server = await _fetchone(conn, "SELECT * FROM servers WHERE id = %s FOR UPDATE", (server_id,))
    if server is None:
        raise ApiError(404, "server_not_found", str(server_id))
    if server["status"] != "pending":
        raise ApiError(409, "not_pending", server["status"])
    tier = server["tier"]
    if new_tier:
        if new_tier not in TIERS:
            raise ApiError(422, "bad_tier", new_tier)
        farms_count = await _fetchval(
            conn, "SELECT count(*) AS v FROM farms WHERE server_id = %s", (server["id"],)
        )
        if farms_count > 0 and new_tier != server["tier"]:
            raise ApiError(409, "tier_locked", "the server already has farms")
        tier = new_tier
    await conn.execute(
        "UPDATE servers SET status = 'active', approved_at = %s, tier = %s WHERE id = %s",
        (now, tier, server["id"]),
    )
    await log_admin(conn, "approve", f"server {server_id} tier={tier}")
    return {"id": str(server_id), "status": "active", "tier": tier}


async def resume_server(conn, server_id, now: datetime | None = None) -> dict:
    now = now or utcnow()
    server = await _fetchone(conn, "SELECT * FROM servers WHERE id = %s FOR UPDATE", (server_id,))
    if server is None:
        raise ApiError(404, "server_not_found", str(server_id))
    if server["status"] != "suspended":
        raise ApiError(409, "not_suspended", server["status"])
    if server["suspend_reason"] == "tier_changed":
        raise ApiError(409, "tier_change_requires_new_server")
    # Accept the values reported by the mod as the new truth.
    await conn.execute(
        "UPDATE servers SET status = 'active', suspend_reason = NULL,"
        " save_uid = COALESCE(reported_save_uid, save_uid),"
        " op_counter = COALESCE(reported_op_counter, op_counter)"
        " WHERE id = %s",
        (server["id"],),
    )
    await log_admin(conn, "resume", f"server {server_id}")
    return {"id": str(server_id), "status": "active"}


async def set_price(conn, sku: str, tier: str, ref_price_c: int, corridor_pct: int) -> None:
    known = await _fetchone(
        conn, "SELECT 1 AS v FROM commodity_prices WHERE sku = %s AND tier = %s", (sku, tier)
    )
    if known is None:
        raise ApiError(404, "price_not_found", f"{sku}/{tier}")
    if ref_price_c <= 0 or not (1 <= corridor_pct <= 100):
        raise ApiError(422, "bad_price", f"{sku}/{tier}")
    await conn.execute(
        "UPDATE commodity_prices SET ref_price_c = %s, corridor_pct = %s WHERE sku = %s AND tier = %s",
        (ref_price_c, corridor_pct, sku, tier),
    )
    await log_admin(conn, "price", f"{sku}/{tier} ref={ref_price_c} corridor={corridor_pct}")


async def price_reports(conn) -> list[dict]:
    rows = await _fetchall(
        conn,
        "SELECT r.sku, s.tier,"
        " ROUND(percentile_disc(0.5) WITHIN GROUP (ORDER BY r.price_c))::bigint AS price_c,"
        " count(*) AS n"
        " FROM price_reports r JOIN servers s ON s.id = r.server_id"
        " GROUP BY r.sku, s.tier ORDER BY r.sku, s.tier",
    )
    return [dict(row) for row in rows]


async def age_server(conn, server_id, seconds: int) -> None:
    """TEST_MODE only: make a server look silent for the given number of days."""
    await conn.execute(
        "UPDATE servers SET last_heartbeat = %s WHERE id = %s",
        (utcnow() - timedelta(seconds=seconds), server_id),
    )


# ---------------------------------------------------------------------------
# Market snapshot for agents (spec section 8.2, GET /v1/market)
# ---------------------------------------------------------------------------

async def market_snapshot(conn, server: dict, now: datetime | None = None) -> dict:
    now = now or utcnow()
    settings = await get_settings(conn)
    tier = server["tier"]
    online_cutoff = now - timedelta(seconds=ENV.online_window_s)

    lots = await _fetchall(
        conn,
        "SELECT l.id AS lot_id, l.sku, l.price_c, l.qty_available, f.name AS seller_farm,"
        " s.name AS seller_server,"
        " (s.status = 'active' AND s.last_heartbeat > %s) AS seller_online"
        " FROM lots l JOIN farms f ON f.id = l.seller_farm_id JOIN servers s ON s.id = f.server_id"
        " WHERE l.tier = %s AND l.status = 'active' AND l.qty_available > 0 AND s.status = 'active'"
        " ORDER BY l.id",
        (online_cutoff, tier),
    )

    pickups = await _fetchall(
        conn,
        "SELECT f.game_farm_id, p.sku, p.qty FROM pickups p JOIN farms f ON f.id = p.farm_id"
        " WHERE f.server_id = %s AND p.qty > 0 ORDER BY f.game_farm_id, p.sku",
        (server["id"],),
    )

    catalog_rows = await _fetchall(
        conn,
        "SELECT c.sku, c.name, c.unit, c.min_lot, c.min_buy, cp.ref_price_c, cp.corridor_pct,"
        " pi.index_price_c, pi.n_deals"
        " FROM commodities c"
        " JOIN commodity_prices cp ON cp.sku = c.sku AND cp.tier = %s"
        " LEFT JOIN price_index pi ON pi.sku = c.sku AND pi.tier = %s"
        " ORDER BY c.sku",
        (tier, tier),
    )
    catalog = []
    for row in catalog_rows:
        ref, pct = row["ref_price_c"], row["corridor_pct"]
        hard_lo = ref * (100 - pct) // 100
        hard_hi = ref * (100 + pct) // 100
        lo, hi = hard_lo, hard_hi
        index_price = row["index_price_c"]
        n_deals = row["n_deals"] or 0
        if index_price is not None and n_deals >= settings["index_min_deals"]:
            band = settings["index_band_pct"]
            lo = max(hard_lo, index_price * (100 - band) // 100)
            hi = min(hard_hi, index_price * (100 + band) // 100)
            if lo > hi:
                lo, hi = hard_lo, hard_hi
        catalog.append(
            {
                "sku": row["sku"],
                "name": row["name"],
                "unit": row["unit"],
                "min_lot": row["min_lot"],
                "min_buy": row["min_buy"],
                "ref_price_c": ref,
                "corridor_pct": pct,
                "min_price_c": lo,
                "max_price_c": hi,
                "index_price_c": index_price,
                "index_deals": n_deals,
            }
        )

    return {
        "tier": tier,
        "lots": [dict(row) for row in lots],
        "pickups": [dict(row) for row in pickups],
        "catalog": catalog,
        "fee_bps": settings["fee_bps"],
        "placement_fee_bps": settings["placement_fee_bps"],
    }
