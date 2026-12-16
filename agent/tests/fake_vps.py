# -*- coding: utf-8 -*-
"""In-memory fake CrossMarket VPS for the agent end-to-end tests.

Standard library only (http.server + threading).  It mirrors the response
shapes, HTTP status codes and error codes of the real VPS API
(vps/app/logic.py + vps/app/main.py) closely enough to exercise agent.py,
and adds test-only hooks that are plain Python methods, NOT HTTP
endpoints:

    add_invite(code=None)    issue an invite code
    approve(server_id)       admin approves a pending server
    revoke(server_id)        drop the key so authentication always fails
    force(path, status, ...) return a canned error response for a path
    clear_force(path=None)   remove forced responses
    advance(seconds)         move the fake's internal clock
    force_ack_error          {command_id: n} -> the next n acks of that
                             command return {"result": "error"}
    events_fail_after        int -> POST /v1/events returns 401 after that
                             many posts (for testing the 422 fallback loop)

Usage:

    fake = FakeVps()
    fake.start()                # listens on 127.0.0.1, ephemeral port
    ...
    fake.stop()

Or use it as a context manager.  Every request is served in a worker
thread; the state is guarded by a lock.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

# Tiers accepted by the real register endpoint.
TIERS = ("easy", "normal", "hard")

# Catalog fixture mirroring vps/migrations/sql/0001_initial.sql (a few
# commodities are enough for the tests).
CATALOG: Dict[str, Dict[str, Any]] = {
    "wheat": {"name": "Wheat", "unit": "L", "min_lot": 500, "min_buy": 100,
              "ref_price_c": 40, "corridor_pct": 30},
    "barley": {"name": "Barley", "unit": "L", "min_lot": 500, "min_buy": 100,
               "ref_price_c": 38, "corridor_pct": 30},
    "potato": {"name": "Potato", "unit": "L", "min_lot": 500, "min_buy": 100,
               "ref_price_c": 30, "corridor_pct": 30},
}

MAX_NAME_LEN = 60
# Mirrors logic.py MAX_CREDIT_ATTEMPTS: a refused credit stays 'sent' with
# ok=FALSE until its delivery attempts are exhausted, then fails for good.
MAX_CREDIT_ATTEMPTS = 10


def _error(code: str, detail: str = "") -> Dict[str, Any]:
    """The VPS error envelope (spec 8.2)."""
    return {"ok": False, "error": code, "detail": detail}


def _send_json(handler: BaseHTTPRequestHandler, status: int,
               payload: Dict[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


class FakeVps:
    """Stateful fake VPS; one instance per test."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # -- data (mirrors the VPS tables) ---------------------------------
        self.invites: Dict[str, Dict[str, Any]] = {}
        self.servers: Dict[str, Dict[str, Any]] = {}
        self.farms: Dict[int, Dict[str, Any]] = {}
        self.lots: Dict[int, Dict[str, Any]] = {}
        self.orders: Dict[int, Dict[str, Any]] = {}
        self.commands: Dict[int, Dict[str, Any]] = {}
        self.processed_ops: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.pickups: Dict[Tuple[int, str], int] = {}
        self.price_reports: Dict[Tuple[str, str], int] = {}
        self._next_farm_id = 1
        self._next_lot_id = 1
        self._next_order_id = 1
        self._next_command_id = 1
        # -- settings (vps/app/config.py defaults) --------------------------
        self.fee_bps = 500
        self.placement_fee_bps = 0
        self.order_ttl_s = 120
        self.cmd_retry_s = 30
        self.new_farm_cooldown_s = 0
        self.allow_same_server = False
        self.online_window_s = 120
        self.max_commands_per_pull = 100
        self.max_price_reports = 50
        # Request-size caps (mirrors the pydantic bounds of the real API):
        # an oversized payload must be a clean 422, never a silent truncation.
        self.max_events_per_request = 100
        self.max_acks_per_request = 200
        self.max_farms_per_heartbeat = 500
        self.max_exports_per_farm = 20
        self.max_sku_len = 100
        self.max_name_len = MAX_NAME_LEN
        # Deal price index (mirrors logic.py recompute_price_index defaults).
        self.index_window_days = 7
        self.index_min_deals = 5
        self.index_band_pct = 15
        # -- test hooks ------------------------------------------------------
        self.forced: Dict[str, Tuple[int, Dict[str, Any]]] = {}
        self.force_ack_error: Dict[int, int] = {}
        self.events_fail_after: Optional[int] = None
        self._clock_offset = 0.0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        # -- counters (for assertions) --------------------------------------
        self.register_attempts = 0
        self.heartbeat_calls = 0
        self.events_posts = 0
        self.orders_posts = 0
        self.acks_posts = 0
        self.market_calls = 0
        # Event batch sizes, in the order the server saw them (the agent
        # chunks at 100 and falls back to per-event posts on 422).
        self.events_batch_sizes = []

    # -- clock ---------------------------------------------------------------

    def now(self) -> float:
        return time.time() + self._clock_offset

    def advance(self, seconds: float) -> None:
        self._clock_offset += seconds

    # -- lifecycle -----------------------------------------------------------

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("FakeVps is not started")
        host, port = self._server.server_address[:2]
        return "http://%s:%d" % (host, port)

    def start(self) -> str:
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "FakeVps":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- test-only admin hooks ----------------------------------------------

    def add_invite(self, code: Optional[str] = None,
                   expires_in_s: float = 86400) -> str:
        code = code or secrets.token_urlsafe(12)
        with self._lock:
            self.invites[code] = {"used_by": None,
                                  "expires_at": self.now() + expires_in_s}
        return code

    def approve(self, server_id: str) -> None:
        with self._lock:
            server = self.servers.get(server_id)
            if server is None:
                raise KeyError(server_id)
            server["status"] = "active"
            server["suspend_reason"] = ""

    def revoke(self, server_id: str) -> None:
        """Like an archived server: the key is dropped, auth always fails."""
        with self._lock:
            server = self.servers.get(server_id)
            if server is None:
                raise KeyError(server_id)
            server["key"] = None

    def force(self, path: str, status: int, error: str = "",
              detail: str = "") -> None:
        self.forced[path] = (status, _error(error, detail))

    def clear_force(self, path: Optional[str] = None) -> None:
        if path is None:
            self.forced.clear()
        else:
            self.forced.pop(path, None)

    # -- HTTP plumbing --------------------------------------------------------

    def _authenticate(self, handler: BaseHTTPRequestHandler
                      ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        header = handler.headers.get("Authorization", "")
        if not header or not header.lower().startswith("bearer "):
            return None, "missing_key"
        raw = header[7:].strip()
        if not raw or "." not in raw:
            return None, "invalid_key"
        with self._lock:
            for server in self.servers.values():
                key = server.get("key")
                if key and hmac.compare_digest(raw, key):
                    return server, None
        return None, "invalid_key"

    def _read_json(self, handler: BaseHTTPRequestHandler
                   ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "malformed content length"
        raw = handler.rfile.read(length) if length > 0 else b""
        if not raw:
            return None, "empty body"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None, "malformed json body"
        if not isinstance(obj, dict):
            return None, "expected a JSON object"
        return obj, None

    def handle_get(self, handler: BaseHTTPRequestHandler) -> None:
        try:
            forced = self.forced.get(handler.path)
            if forced:
                return _send_json(handler, forced[0], forced[1])
            if handler.path == "/v1/market":
                server, err = self._authenticate(handler)
                if server is None:
                    return _send_json(handler, 401, _error(err or ""))
                self.market_calls += 1
                if server["status"] != "active":
                    return _send_json(handler, 403,
                                      _error("server_not_active",
                                             server["status"]))
                return _send_json(handler, 200, self.market_snapshot(server))
            return _send_json(handler, 404, _error("not_found",
                                                   handler.path))
        except Exception as exc:  # safety net: never hang the client
            _send_json(handler, 500, _error("internal_error", str(exc)))

    def handle_post(self, handler: BaseHTTPRequestHandler) -> None:
        try:
            path = handler.path
            # Count every POST attempt to a known endpoint, even when a
            # forced error or an authentication failure short-circuits the
            # handler: tests assert on the number of attempts the agent
            # actually made.
            self._count_post(path)
            forced = self.forced.get(path)
            if forced:
                return _send_json(handler, forced[0], forced[1])
            body, err = self._read_json(handler)
            if err is not None:
                return _send_json(handler, 422,
                                  _error("validation_error", err))
            status: int
            payload: Dict[str, Any]
            if path == "/v1/register":
                status, payload = self.handle_register(body)
            elif path in ("/v1/heartbeat", "/v1/events", "/v1/orders",
                          "/v1/acks"):
                server, err = self._authenticate(handler)
                if server is None:
                    status, payload = 401, _error(err or "")
                elif path == "/v1/heartbeat":
                    status, payload = self.handle_heartbeat(server, body)
                elif path == "/v1/events":
                    status, payload = self.handle_events(server, body)
                elif path == "/v1/orders":
                    status, payload = self.handle_order(server, body)
                else:
                    status, payload = self.handle_acks(server, body)
            else:
                status, payload = 404, _error("not_found", path)
            _send_json(handler, status, payload)
        except Exception as exc:  # safety net: never hang the client
            _send_json(handler, 500, _error("internal_error", str(exc)))

    def _count_post(self, path: str) -> None:
        if path == "/v1/heartbeat":
            self.heartbeat_calls += 1
        elif path == "/v1/events":
            self.events_posts += 1
        elif path == "/v1/orders":
            self.orders_posts += 1
        elif path == "/v1/acks":
            self.acks_posts += 1

    # -- /v1/register ----------------------------------------------------------

    def handle_register(self, body: Dict[str, Any]
                        ) -> Tuple[int, Dict[str, Any]]:
        self.register_attempts += 1
        tier = body.get("tier") or ""
        if tier not in TIERS:
            return 422, _error("bad_tier", str(tier))
        invite = body.get("invite") or ""
        with self._lock:
            inv = self.invites.get(invite)
            if inv is None:
                return 404, _error("invite_invalid")
            if inv["used_by"] is not None:
                return 409, _error("invite_used")
            if inv["expires_at"] <= self.now():
                return 410, _error("invite_expired")
        server_id = str(uuid.uuid4())
        key = "%s.%s" % (server_id, secrets.token_urlsafe(32))
        now = self.now()
        with self._lock:
            self.servers[server_id] = {
                "id": server_id,
                "key": key,
                "name": body.get("name") or "",
                "tier": tier,
                "status": "pending",
                "suspend_reason": "",
                "save_uid": body.get("save_uid") or "",
                "game_version": body.get("game_version") or "",
                "mod_version": body.get("mod_version") or "",
                "op_counter": 0,
                "last_heartbeat": now,
                "created_at": now,
            }
            inv["used_by"] = server_id
        return 200, {"server_id": server_id, "key": key,
                     "status": "pending"}

    # -- /v1/heartbeat ---------------------------------------------------------

    def handle_heartbeat(self, server: Dict[str, Any], body: Dict[str, Any]
                         ) -> Tuple[int, Dict[str, Any]]:
        # Body-size caps, checked before any mutation: the real API rejects
        # an oversized HeartbeatIn/FarmIn with a pydantic 422 validation
        # error instead of silently truncating it.
        farms = body.get("farms") or []
        if len(farms) > self.max_farms_per_heartbeat:
            return 422, _error("validation_error", "too many farms")
        for farm in farms:
            if not isinstance(farm, dict):
                continue
            name = farm.get("name")
            if name is not None and len(str(name)) > self.max_name_len:
                return 422, _error("validation_error", "farm name too long")
            exports = farm.get("exports") or []
            if len(exports) > self.max_exports_per_farm:
                return 422, _error("validation_error", "too many exports")
            for sku in exports:
                if len(str(sku)) > self.max_sku_len:
                    return 422, _error("validation_error", "sku too long")
        now = self.now()
        with self._lock:
            server["last_heartbeat"] = now
            server["game_version"] = body.get("game_version") or ""
            server["mod_version"] = body.get("mod_version") or ""
            status = server["status"]
            result: Dict[str, Any] = {
                "status": status,
                "reason": server.get("suspend_reason") or "",
                "commands": [],
                # The real server returns an ISO-8601 string (logic.py:
                # now.isoformat()), not a float epoch.
                "server_time": datetime.fromtimestamp(
                    now, timezone.utc).isoformat(),
            }
            if status == "pending":
                # Farms are ignored until approval (spec 5.2).
                return 200, result
            if status == "suspended":
                return 200, result
            # active / inactive: integrity checks (spec 5.3).
            tier = body.get("tier") or server["tier"]
            save_uid = (body.get("save_uid") or "").strip()
            op_counter = int(body.get("op_counter") or 0)
            violation = None
            if tier != server["tier"]:
                violation = "tier_changed"
            elif save_uid and server["save_uid"] and \
                    save_uid != server["save_uid"]:
                violation = "save_uid_changed"
            elif op_counter < server["op_counter"]:
                violation = "save_rollback"
            if violation:
                server["status"] = "suspended"
                server["suspend_reason"] = violation
                result["status"] = "suspended"
                result["reason"] = violation
                return 200, result
            server["op_counter"] = max(server["op_counter"], op_counter)
            # Farm sync: create or rename; specialization is frozen at the
            # first report (spec 5.3).
            for farm in body.get("farms") or []:
                game_farm_id = int(farm.get("game_farm_id") or 0)
                if game_farm_id <= 0:
                    continue
                # No truncation: the cap checks above already reject an
                # over-long name with 422 (the real API never truncates).
                name = (farm.get("name") or
                        ("farm %d" % game_farm_id)).strip()
                existing = self._farm_of_server(server, game_farm_id)
                if existing is None:
                    farm_id = self._next_farm_id
                    self._next_farm_id += 1
                    self.farms[farm_id] = {
                        "id": farm_id,
                        "server_id": server["id"],
                        "tier": server["tier"],
                        "game_farm_id": game_farm_id,
                        "name": name,
                        "exports": [str(e) for e in
                                    (farm.get("exports") or [])],
                        "created_at": now,
                    }
                else:
                    existing["name"] = name
            result["commands"] = self.fetch_commands(server["id"], now)
        return 200, result

    def fetch_commands(self, server_id: str, now: float
                       ) -> list:
        retry_before = now - self.cmd_retry_s
        commands = []
        for command_id in sorted(self.commands):
            cmd = self.commands[command_id]
            if cmd["server_id"] != server_id:
                continue
            deliverable = (cmd["status"] == "pending" or
                           (cmd["status"] == "sent" and
                            (cmd["sent_at"] or 0) < retry_before))
            if not deliverable:
                continue
            if cmd["expires_at"] is not None and cmd["expires_at"] <= now:
                continue
            if (cmd["kind"] == "credit" and cmd["status"] == "sent" and
                    cmd["ok"] is False and
                    cmd["attempts"] >= MAX_CREDIT_ATTEMPTS):
                # Mirrors the real fetch_commands SQL: a refused credit
                # whose attempt budget is exhausted is never re-delivered
                # (the archive/sweep path compensates it instead).
                continue
            cmd["status"] = "sent"
            cmd["attempts"] += 1
            cmd["sent_at"] = now
            farm = self.farms.get(cmd["farm_id"]) or {}
            commands.append({
                "command_id": command_id,
                "type": cmd["kind"],
                "game_farm_id": farm.get("game_farm_id", 0),
                "amount_c": cmd["amount_c"],
                "order_id": cmd["order_id"],
                "lot_id": cmd["lot_id"],
                "memo": cmd["memo"],
                "attempt": cmd["attempts"],
            })
            if len(commands) >= self.max_commands_per_pull:
                break
        return commands

    # -- /v1/events -------------------------------------------------------------

    def handle_events(self, server: Dict[str, Any], body: Dict[str, Any]
                      ) -> Tuple[int, Dict[str, Any]]:
        events = body.get("events") or []
        self.events_batch_sizes.append(len(events))
        # Mirrors the real API: EventsIn is validated before the handler,
        # so an oversized batch is a clean 422 validation error and the
        # agent falls back to per-event posts.
        if len(events) > self.max_events_per_request:
            return 422, _error("validation_error", "too many events")
        if self.events_fail_after is not None and \
                self.events_posts > self.events_fail_after:
            # Test hook: fail the (n+1)-th events POST with 401 so tests
            # can exercise the 422 fallback loop breaking into a pause.
            return 401, _error("invalid_key", "forced unauthorized")
        if server["status"] != "active":
            return 403, _error("server_not_active", server["status"])
        results = [self.handle_one_event(server, ev) for ev in events]
        return 200, {"results": results}

    def handle_one_event(self, server: Dict[str, Any], ev: Dict[str, Any]
                         ) -> Dict[str, Any]:
        now = self.now()
        etype = ev.get("type") or ""
        op_id = str(ev.get("op_id") or "")
        # -- pre-checks: no side effects, not saved (spec 6.3) ---------------
        farm = None
        commodity = None
        if etype in ("export", "pickup"):
            game_farm_id = int(ev.get("game_farm_id") or 0)
            sku = (ev.get("sku") or "").strip()
            qty = int(ev.get("qty") or 0)
            price_c = int(ev.get("price_c") or 0)
            if game_farm_id <= 0 or not sku or qty <= 0 or \
                    (etype == "export" and price_c <= 0):
                return {"op_id": op_id, "ok": False,
                        "error": "missing_field", "detail": etype}
            farm = self._farm_of_server(server, game_farm_id)
            if farm is None:
                # Pre-check failure: NOT saved, the agent may retry after a
                # heartbeat brings the farm (spec 6.3 / 9.7).
                return {"op_id": op_id, "ok": False,
                        "error": "farm_unknown",
                        "detail": str(game_farm_id)}
            commodity = CATALOG.get(sku)
            if commodity is None:
                return {"op_id": op_id, "ok": False,
                        "error": "unknown_sku", "detail": sku}
        elif etype == "cancel_lot":
            if int(ev.get("lot_id") or 0) <= 0:
                return {"op_id": op_id, "ok": False,
                        "error": "missing_field", "detail": etype}
        elif etype == "prices":
            prices = ev.get("prices") or []
            if not isinstance(prices, list) or \
                    len(prices) > self.max_price_reports:
                return {"op_id": op_id, "ok": False,
                        "error": "missing_field", "detail": "prices"}
            for item in prices:
                if not (item.get("sku") or "").strip() or \
                        int(item.get("price_c") or 0) <= 0:
                    return {"op_id": op_id, "ok": False,
                            "error": "missing_field", "detail": "prices"}
        else:
            return {"op_id": op_id, "ok": False,
                    "error": "missing_field", "detail": "type"}
        # -- idempotency + processing -----------------------------------------
        with self._lock:
            key = (server["id"], op_id)
            if key in self.processed_ops:
                result = dict(self.processed_ops[key])
                result["duplicate"] = True
                return result
            if etype == "export":
                result = self._do_export(server, farm, commodity, ev, now)
            elif etype == "pickup":
                result = self._do_pickup(farm, ev)
            elif etype == "cancel_lot":
                result = self._do_cancel_lot(server, ev)
            else:
                result = self._do_prices(server, ev)
            self.processed_ops[key] = result
            return result

    def _do_export(self, server: Dict[str, Any], farm: Dict[str, Any],
                   commodity: Dict[str, Any], ev: Dict[str, Any],
                   now: float) -> Dict[str, Any]:
        op_id = str(ev.get("op_id") or "")
        sku = (ev.get("sku") or "").strip()
        qty = int(ev.get("qty") or 0)
        price_c = int(ev.get("price_c") or 0)

        def reject(code: str) -> Dict[str, Any]:
            self._add_pickup(farm["id"], sku, qty)
            return {"op_id": op_id, "ok": False, "error": code,
                    "returned_to_pickup": qty}

        if farm["exports"] and sku not in farm["exports"]:
            return reject("sku_not_in_exports")
        if now - farm["created_at"] < self.new_farm_cooldown_s:
            return reject("farm_cooldown")
        if qty < commodity["min_lot"]:
            return reject("lot_too_small")
        lo = commodity["ref_price_c"] * (100 - commodity["corridor_pct"]) \
            // 100
        hi = commodity["ref_price_c"] * (100 + commodity["corridor_pct"]) \
            // 100
        if not (lo <= price_c <= hi):
            return reject("price_out_of_corridor")
        placement_c = qty * price_c * self.placement_fee_bps // 10000
        lot_status = "pending_fee" if placement_c > 0 else "active"
        lot_id = self._next_lot_id
        self._next_lot_id += 1
        self.lots[lot_id] = {
            "id": lot_id,
            "seller_farm_id": farm["id"],
            "tier": server["tier"],
            "sku": sku,
            "price_c": price_c,
            "qty_total": qty,
            "qty_available": qty,
            "qty_reserved": 0,
            "qty_sold": 0,
            "qty_returned": 0,
            "status": lot_status,
            "created_at": now,
        }
        result: Dict[str, Any] = {"op_id": op_id, "ok": True,
                                  "lot_id": lot_id}
        if placement_c > 0:
            result["pending_fee_c"] = placement_c
            command_id = self._next_command_id
            self._next_command_id += 1
            self.commands[command_id] = {
                "id": command_id,
                "server_id": server["id"],
                "farm_id": farm["id"],
                "kind": "debit",
                "amount_c": placement_c,
                "order_id": None,
                "lot_id": lot_id,
                "memo": "placement fee lot %d" % lot_id,
                "status": "pending",
                "attempts": 0,
                "sent_at": None,
                "expires_at": None,
                "ok": None,
                "reason": "",
                "created_at": now,
                "acked_at": None,
            }
        return result

    def _do_pickup(self, farm: Dict[str, Any], ev: Dict[str, Any]
                   ) -> Dict[str, Any]:
        op_id = str(ev.get("op_id") or "")
        sku = (ev.get("sku") or "").strip()
        qty = int(ev.get("qty") or 0)
        key = (farm["id"], sku)
        available = self.pickups.get(key, 0)
        if available < qty:
            return {"op_id": op_id, "ok": False,
                    "error": "not_enough_in_pickup",
                    "detail": "sku=%s qty=%d" % (sku, qty)}
        self.pickups[key] = available - qty
        return {"op_id": op_id, "ok": True, "left": self.pickups[key]}

    def _do_cancel_lot(self, server: Dict[str, Any], ev: Dict[str, Any]
                       ) -> Dict[str, Any]:
        op_id = str(ev.get("op_id") or "")
        lot_id = int(ev.get("lot_id") or 0)
        lot = self.lots.get(lot_id)
        if lot is None or lot["tier"] != server["tier"]:
            return {"op_id": op_id, "ok": False, "error": "lot_not_found",
                    "detail": str(lot_id)}
        farm = self.farms.get(lot["seller_farm_id"])
        if farm is None or farm["server_id"] != server["id"]:
            return {"op_id": op_id, "ok": False, "error": "lot_not_found",
                    "detail": str(lot_id)}
        if lot["status"] != "active":
            return {"op_id": op_id, "ok": False, "error": "lot_not_active",
                    "detail": lot["status"]}
        returned = lot["qty_available"]
        lot["qty_returned"] += returned
        lot["qty_available"] = 0
        lot["status"] = "cancelled"
        self._add_pickup(farm["id"], lot["sku"], returned)
        return {"op_id": op_id, "ok": True, "returned_to_pickup": returned}

    def _do_prices(self, server: Dict[str, Any], ev: Dict[str, Any]
                   ) -> Dict[str, Any]:
        op_id = str(ev.get("op_id") or "")
        accepted = 0
        for item in ev.get("prices") or []:
            sku = (item.get("sku") or "").strip()
            price_c = int(item.get("price_c") or 0)
            if price_c <= 0 or sku not in CATALOG:
                continue  # unknown skus are skipped, not an error
            self.price_reports[(server["id"], sku)] = price_c
            accepted += 1
        return {"op_id": op_id, "ok": True, "accepted": accepted}

    # -- /v1/orders --------------------------------------------------------------

    def handle_order(self, server: Dict[str, Any], body: Dict[str, Any]
                     ) -> Tuple[int, Dict[str, Any]]:
        if server["status"] != "active":
            return 403, _error("server_not_active", server["status"])
        op_id = str(body.get("op_id") or "")
        with self._lock:
            key = (server["id"], op_id)
            if key in self.processed_ops:
                result = dict(self.processed_ops[key])
                result["duplicate"] = True
                return 200, result
            status, result = self._create_order(
                server, op_id,
                int(body.get("game_farm_id") or 0),
                int(body.get("lot_id") or 0),
                int(body.get("qty") or 0),
                self.now())
            if status == 200:
                # Only successful orders are saved (idempotency).
                self.processed_ops[key] = result
            return status, result

    def _create_order(self, server: Dict[str, Any], op_id: str,
                      game_farm_id: int, lot_id: int, qty: int,
                      now: float) -> Tuple[int, Dict[str, Any]]:
        buyer = self._farm_of_server(server, game_farm_id)
        if buyer is None:
            return 404, _error("farm_unknown", str(game_farm_id))
        lot = self.lots.get(lot_id)
        if lot is None:
            return 404, _error("lot_not_found", str(lot_id))
        if lot["tier"] != server["tier"]:
            return 403, _error("tier_mismatch")
        if lot["status"] != "active":
            return 409, _error("lot_not_active", lot["status"])
        seller = self.farms.get(lot["seller_farm_id"])
        if seller is None:
            return 404, _error("lot_not_found", str(lot_id))
        seller_server = self.servers.get(seller["server_id"])
        if seller_server is None or seller_server["status"] != "active":
            return 409, _error("seller_unavailable",
                               seller_server["status"] if seller_server
                               else "unknown")
        if seller["id"] == buyer["id"]:
            return 409, _error("own_lot")
        if not self.allow_same_server and \
                seller_server["id"] == server["id"]:
            return 409, _error("same_server")
        sku = lot["sku"]
        if buyer["exports"] and sku in buyer["exports"]:
            return 409, _error("sku_blocked_by_specialization", sku)
        if now - buyer["created_at"] < self.new_farm_cooldown_s:
            return 409, _error("farm_cooldown")
        if qty > lot["qty_available"]:
            return 409, _error("insufficient_lot_quantity",
                               "available=%d" % lot["qty_available"])
        min_buy = CATALOG.get(sku, {}).get("min_buy", 0)
        if qty < min_buy and qty != lot["qty_available"]:
            return 422, _error("below_min_buy", "min_buy=%d" % min_buy)
        total_c = qty * lot["price_c"]
        fee_c = total_c * self.fee_bps // 10000
        lot["qty_available"] -= qty
        lot["qty_reserved"] += qty
        expires_at = now + self.order_ttl_s
        order_id = self._next_order_id
        self._next_order_id += 1
        self.orders[order_id] = {
            "id": order_id,
            "lot_id": lot_id,
            "tier": lot["tier"],
            "buyer_farm_id": buyer["id"],
            "seller_farm_id": seller["id"],
            "sku": sku,
            "qty": qty,
            "price_c": lot["price_c"],
            "total_c": total_c,
            "fee_c": fee_c,
            "status": "reserved",
            "reason": "",
            "created_at": now,
            "expires_at": expires_at,
            "completed_at": None,
        }
        command_id = self._next_command_id
        self._next_command_id += 1
        self.commands[command_id] = {
            "id": command_id,
            "server_id": server["id"],
            "farm_id": buyer["id"],
            "kind": "debit",
            "amount_c": total_c,
            "order_id": order_id,
            "lot_id": None,
            "memo": "order %d" % order_id,
            "status": "pending",
            "attempts": 0,
            "sent_at": None,
            "expires_at": expires_at,
            "ok": None,
            "reason": "",
            "created_at": now,
            "acked_at": None,
        }
        return 200, {"op_id": op_id, "ok": True, "order_id": order_id,
                     "total_c": total_c, "fee_c": fee_c,
                     "expires_at": now + self.order_ttl_s}

    # -- /v1/acks ----------------------------------------------------------------

    def handle_acks(self, server: Dict[str, Any], body: Dict[str, Any]
                    ) -> Tuple[int, Dict[str, Any]]:
        acks = body.get("acks") or []
        # Mirrors the real API: an oversized AckBatchIn is a 422 validation
        # error (the agent chunks acks at 200 to stay under it).
        if len(acks) > self.max_acks_per_request:
            return 422, _error("validation_error", "too many acks")
        # Acks are accepted from any authenticated server, including
        # suspended ones (spec 8.2).
        results = [self.handle_one_ack(server, ack) for ack in acks]
        return 200, {"results": results}

    def handle_one_ack(self, server: Dict[str, Any],
                       ack: Dict[str, Any]) -> Dict[str, Any]:
        command_id = int(ack.get("command_id") or 0)
        ok = bool(ack.get("ok"))
        reason = str(ack.get("reason") or "")
        now = self.now()
        with self._lock:
            cmd = self.commands.get(command_id)
            if cmd is None:
                return {"command_id": command_id, "result":
                        "unknown_command"}
            if cmd["server_id"] != server["id"]:
                # Mirrors the real handler's ownership check
                # (WHERE id = %s AND server_id = %s): a command is only
                # ackable by the server it was delivered to.
                return {"command_id": command_id, "result":
                        "unknown_command"}
            forced = self.force_ack_error.get(command_id, 0)
            if forced > 0:
                # Test hook (M1): simulate a bounded run of server-side ack
                # errors with the exact envelope main.py produces on an
                # exception: {"command_id", "result": "error", "detail"}.
                self.force_ack_error[command_id] = forced - 1
                return {"command_id": command_id, "result": "error",
                        "detail": "forced"}
            if cmd["status"] in ("acked", "failed"):
                return {"command_id": command_id, "result": "duplicate"}
            if cmd["status"] not in ("sent", "expired"):
                # Mirror the real handler: only delivered commands may be
                # acked ('sent' at delivery time; 'expired' still accepts a
                # late ack).  'pending' was never delivered.
                return {"command_id": command_id, "result":
                        "unknown_command"}
            if not ok:
                self._ack_failed(cmd, reason, now)
                return {"command_id": command_id, "result": "ok"}
            if cmd["kind"] == "credit":
                cmd["status"] = "acked"
                cmd["ok"] = True
                cmd["acked_at"] = now
            elif cmd["order_id"] is not None:
                self._ack_debit_order(cmd, now)
            elif cmd["lot_id"] is not None:
                self._ack_debit_placement(cmd, now)
            return {"command_id": command_id, "result": "ok"}

    def _ack_failed(self, cmd: Dict[str, Any], reason: str,
                    now: float) -> None:
        reason = (reason or "ack_rejected")[:200]
        if cmd["kind"] == "credit":
            # Mirrors logic.py _ack_credit_failed: while the attempt budget
            # is not exhausted the credit stays 'sent' with ok=FALSE and the
            # refusal reason, so fetch_commands re-offers it after
            # cmd_retry_s; only an exhausted budget ends the command.
            if cmd["attempts"] < MAX_CREDIT_ATTEMPTS:
                cmd["ok"] = False
                cmd["reason"] = reason
                return
            # Budget exhausted: the fake keeps no ledger, so marking the
            # command failed is the whole compensation (the real server
            # sinks the amount farm -> treasury before failing it).
        elif cmd["kind"] == "debit" and cmd["order_id"] is not None:
            order = self.orders.get(cmd["order_id"])
            if order is not None and order["status"] == "reserved":
                lot = self.lots.get(order["lot_id"])
                if lot is not None and lot["status"] == "active":
                    lot["qty_available"] += order["qty"]
                    lot["qty_reserved"] -= order["qty"]
                order["status"] = "rejected"
                order["reason"] = reason
        elif cmd["kind"] == "debit" and cmd["lot_id"] is not None:
            lot = self.lots.get(cmd["lot_id"])
            if lot is not None and lot["status"] == "pending_fee":
                returned = lot["qty_available"]
                lot["qty_returned"] += returned
                lot["qty_available"] = 0
                lot["status"] = "cancelled"
                self._add_pickup(lot["seller_farm_id"], lot["sku"],
                                 returned)
        cmd["status"] = "failed"
        cmd["ok"] = False
        cmd["reason"] = reason
        cmd["acked_at"] = now

    def _ack_debit_order(self, cmd: Dict[str, Any], now: float) -> None:
        # Divergence note (review round 10): the fake has no background
        # sweep, so a lot can never be drained to a non-active status while
        # its order is still 'reserved'; the real server's non-active-lot
        # refund guard (review M-D) has no counterpart here.
        order = self.orders.get(cmd["order_id"])
        if order is None:
            cmd["status"] = "acked"
            cmd["ok"] = True
            cmd["acked_at"] = now
            return
        if order["status"] == "reserved":
            lot = self.lots.get(order["lot_id"])
            if lot is not None:
                lot["qty_reserved"] -= order["qty"]
                lot["qty_sold"] += order["qty"]
                remaining = (lot["qty_available"] + lot["qty_reserved"]
                             - order["qty"])
                if lot["status"] == "active" and remaining == 0:
                    lot["status"] = "sold"
            order["status"] = "completed"
            order["completed_at"] = now
            self._add_pickup(order["buyer_farm_id"], order["sku"],
                             order["qty"])
            # Pay the seller whenever he comes online (no expiry).
            seller = self.farms.get(order["seller_farm_id"])
            if seller is not None:
                command_id = self._next_command_id
                self._next_command_id += 1
                self.commands[command_id] = {
                    "id": command_id,
                    "server_id": seller["server_id"],
                    "farm_id": seller["id"],
                    "kind": "credit",
                    "amount_c": order["total_c"] - order["fee_c"],
                    "order_id": order["id"],
                    "lot_id": None,
                    "memo": "payout order %d" % order["id"],
                    "status": "pending",
                    "attempts": 0,
                    "sent_at": None,
                    "expires_at": None,
                    "ok": None,
                    "reason": "",
                    "created_at": now,
                    "acked_at": None,
                }
        else:
            # Late ack after expiry/rejection: refund the buyer.
            order["status"] = "refunded"
            order["reason"] = "late_ack"
        cmd["status"] = "acked"
        cmd["ok"] = True
        cmd["acked_at"] = now

    def _ack_debit_placement(self, cmd: Dict[str, Any], now: float) -> None:
        lot = self.lots.get(cmd["lot_id"])
        if lot is not None and lot["status"] == "pending_fee":
            amount_c = cmd["amount_c"]
            lot["status"] = "active"
            if amount_c > 0:
                # Simplified ledger: the fee is burned.
                pass
        else:
            # Late ack after cancellation: refund via a new credit command.
            farm = self.farms.get(cmd["farm_id"])
            if farm is not None:
                command_id = self._next_command_id
                self._next_command_id += 1
                self.commands[command_id] = {
                    "id": command_id,
                    "server_id": farm["server_id"],
                    "farm_id": farm["id"],
                    "kind": "credit",
                    "amount_c": cmd["amount_c"],
                    "order_id": None,
                    "lot_id": None,
                    "memo": "refund placement fee command %d" % cmd["id"],
                    "status": "pending",
                    "attempts": 0,
                    "sent_at": None,
                    "expires_at": None,
                    "ok": None,
                    "reason": "",
                    "created_at": now,
                    "acked_at": None,
                }
        cmd["status"] = "acked"
        cmd["ok"] = True
        cmd["acked_at"] = now

    # -- /v1/market -----------------------------------------------------------------

    def market_snapshot(self, server: Dict[str, Any]) -> Dict[str, Any]:
        now = self.now()
        tier = server["tier"]
        online_cutoff = now - self.online_window_s
        with self._lock:
            lots = []
            for lot_id in sorted(self.lots):
                lot = self.lots[lot_id]
                if lot["tier"] != tier or lot["status"] != "active" or \
                        lot["qty_available"] <= 0:
                    continue
                farm = self.farms.get(lot["seller_farm_id"])
                if farm is None:
                    continue
                srv = self.servers.get(farm["server_id"])
                if srv is None or srv["status"] != "active":
                    continue
                lots.append({
                    "lot_id": lot_id,
                    "sku": lot["sku"],
                    "price_c": lot["price_c"],
                    "qty_available": lot["qty_available"],
                    "seller_farm": farm["name"],
                    "seller_server": srv["name"],
                    "seller_online": (srv["status"] == "active" and
                                      srv["last_heartbeat"] >
                                      online_cutoff),
                })
            pickups = []
            for (farm_id, sku), qty in self.pickups.items():
                farm = self.farms.get(farm_id)
                if farm is None or farm["server_id"] != server["id"] or \
                        qty <= 0:
                    continue
                pickups.append({
                    "game_farm_id": farm["game_farm_id"],
                    "sku": sku,
                    "qty": qty,
                })
            pickups.sort(key=lambda p: (p["game_farm_id"], p["sku"]))
            # Deal price index (mirrors logic.py recompute_price_index):
            # median price_c of COMPLETED orders per (sku, tier) inside the
            # window; when enough deals exist the corridor is narrowed by
            # the band percentage (percentile_disc(0.5) is the lower
            # median: the first value with cumulative distribution >= 0.5).
            since = now - self.index_window_days * 86400
            deals: Dict[Tuple[str, str], list] = {}
            for order_id in sorted(self.orders):
                order = self.orders[order_id]
                if order["status"] == "completed" and \
                        (order["completed_at"] or 0) > since:
                    deals.setdefault(
                        (order["sku"], order["tier"]),
                        []).append(order["price_c"])
            catalog = []
            for sku in sorted(CATALOG):
                commodity = CATALOG[sku]
                lo = commodity["ref_price_c"] * \
                    (100 - commodity["corridor_pct"]) // 100
                hi = commodity["ref_price_c"] * \
                    (100 + commodity["corridor_pct"]) // 100
                index_price_c = None
                index_deals = 0
                prices = deals.get((sku, tier))
                if prices:
                    prices.sort()
                    index_price_c = prices[(len(prices) + 1) // 2 - 1]
                    index_deals = len(prices)
                    if index_deals >= self.index_min_deals:
                        band_lo = index_price_c * \
                            (100 - self.index_band_pct) // 100
                        band_hi = index_price_c * \
                            (100 + self.index_band_pct) // 100
                        new_lo = max(lo, band_lo)
                        new_hi = min(hi, band_hi)
                        if new_lo <= new_hi:
                            lo, hi = new_lo, new_hi
                catalog.append({
                    "sku": sku,
                    "name": commodity["name"],
                    "unit": commodity["unit"],
                    "min_lot": commodity["min_lot"],
                    "min_buy": commodity["min_buy"],
                    "ref_price_c": commodity["ref_price_c"],
                    "corridor_pct": commodity["corridor_pct"],
                    "min_price_c": lo,
                    "max_price_c": hi,
                    "index_price_c": index_price_c,
                    "index_deals": index_deals,
                })
        return {
            "tier": tier,
            "lots": lots,
            "pickups": pickups,
            "catalog": catalog,
            "fee_bps": self.fee_bps,
            "placement_fee_bps": self.placement_fee_bps,
        }

    # -- small helpers ----------------------------------------------------------

    def _farm_of_server(self, server: Dict[str, Any], game_farm_id: int
                        ) -> Optional[Dict[str, Any]]:
        for farm in self.farms.values():
            if farm["server_id"] == server["id"] and \
                    farm["game_farm_id"] == game_farm_id:
                return farm
        return None

    def _add_pickup(self, farm_id: int, sku: str, qty: int) -> None:
        if qty <= 0:
            return
        key = (farm_id, sku)
        self.pickups[key] = self.pickups.get(key, 0) + qty


def _make_handler(fake: FakeVps):
    """Build the request handler class bound to one FakeVps instance."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeVps/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass  # keep the test output clean

        def do_GET(self) -> None:
            fake.handle_get(self)

        def do_POST(self) -> None:
            fake.handle_post(self)

    return Handler