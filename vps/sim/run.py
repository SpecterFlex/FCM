"""CrossMarket end-to-end simulator (SPEC section 14.1).

Black-box acceptance test for the deployed stack. It drives the application
exclusively through public interfaces -- the HTTP API (httpx) and read-only
SQL (psycopg) -- and simulates several independent server "players". It never
imports application code and performs no write operations against the database,
except the single foreign-key violation probe mandated by the spec (group 8).

Run inside the compose network:  python -m sim.run

Environment:
    APP_URL        base URL of the app service      (default http://app:8000)
    ADMIN_TOKEN    admin token, must match the app  (default "" as in config.py)
    ADMIN_PASSWORD web login password               (default falls back to ADMIN_TOKEN)
    DATABASE_URL   postgres DSN                     (default per docker-compose.yml)
    TEST_MODE      any value other than "0" enables the test endpoints on the app

Exit codes: 0 = all checks passed, 1 = at least one check failed,
2 = fatal error (stack unreachable, bad configuration, unexpected crash).
"""
from __future__ import annotations

import os
import re
import sys
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
from psycopg import errors as pgerrors
from psycopg.rows import dict_row

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

APP_URL = os.environ.get("APP_URL", "http://app:8000").rstrip("/")
# Default mirrors vps/app/config.py: admin_token = os.environ.get("ADMIN_TOKEN", "").
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
# The web login password falls back to the admin token, exactly like config.py.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "") or ADMIN_TOKEN
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://crossmarket:crossmarket@db:5432/crossmarket"
)

DAY_S = 86_400


class Fatal(Exception):
    """Unrecoverable problem: abort the whole run with exit code 2."""


def op() -> str:
    """A fresh unique operation id."""
    return uuid.uuid4().hex


def uid(server_id: str) -> uuid.UUID:
    """Wrap a server id string as UUID for database parameters."""
    return uuid.UUID(str(server_id))


# ---------------------------------------------------------------------------
# Result recorder
# ---------------------------------------------------------------------------


class Recorder:
    """Collects PASS/FAIL results of every check; prints them as they happen."""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    def check(self, group: str, name: str, ok: bool, detail: str = "") -> None:
        line = f"[{'PASS' if ok else 'FAIL'}] {group}: {name}"
        if detail:
            line += f" -- {detail}"
        print(line, flush=True)
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(f"{group}: {name}")

    def summary(self) -> int:
        total = self.passed + self.failed
        print(f"\nSUMMARY: {self.passed}/{total} checks passed, {self.failed} failed",
              flush=True)
        if self.failures:
            print("Failed checks:", flush=True)
            for item in self.failures:
                print(f"  - {item}", flush=True)
        return 0 if self.failed == 0 else 1


# ---------------------------------------------------------------------------
# Stack access: HTTP + read-only SQL
# ---------------------------------------------------------------------------


class Sim:
    """HTTP client, database handle and every shared helper the groups need."""

    def __init__(self, rec: Recorder) -> None:
        self.rec = rec
        self.client = httpx.Client(timeout=20.0)
        self.db: psycopg.Connection | None = None

    # -- lifecycle ----------------------------------------------------------

    def connect_db(self) -> None:
        self.db = psycopg.connect(
            DATABASE_URL, row_factory=dict_row, autocommit=True
        )

    def close(self) -> None:
        try:
            if self.db is not None:
                self.db.close()
        finally:
            self.client.close()

    # -- generic HTTP ---------------------------------------------------------

    def request(self, method: str, path: str, *, key: str | None = None,
                admin: bool = False, **kw) -> httpx.Response:
        """One API call. ``key`` adds the server Bearer token, ``admin`` the
        admin token header."""
        headers = dict(kw.pop("headers", None) or {})
        if admin:
            headers["X-Admin-Token"] = ADMIN_TOKEN
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return self.client.request(method, APP_URL + path, headers=headers, **kw)

    @staticmethod
    def json_of(resp: httpx.Response):
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            return {"_raw": resp.text[:300]}

    # -- admin endpoints ------------------------------------------------------

    def create_invite(self, note: str) -> str:
        resp = self.request("POST", "/admin/invites", admin=True, json={"note": note})
        body = self.json_of(resp)
        if resp.status_code != 200 or "code" not in body:
            raise Fatal(f"cannot create invite: {resp.status_code} {body}")
        return body["code"]

    def approve_server(self, server_id: str) -> httpx.Response:
        return self.request("POST", f"/admin/servers/{server_id}/approve",
                            admin=True, json={})

    def resume_server(self, server_id: str) -> httpx.Response:
        return self.request("POST", f"/admin/servers/{server_id}/resume", admin=True)

    def get_settings(self) -> dict:
        resp = self.request("GET", "/admin/settings", admin=True)
        body = self.json_of(resp)
        if resp.status_code != 200 or not isinstance(body, dict):
            raise Fatal(f"cannot read settings: {resp.status_code} {body}")
        return body

    def set_settings(self, **kw) -> dict:
        resp = self.request("POST", "/admin/settings", admin=True, json=dict(kw))
        body = self.json_of(resp)
        if resp.status_code != 200 or not isinstance(body, dict):
            raise Fatal(f"cannot write settings: {resp.status_code} {body}")
        return body

    def sweep(self, shift_seconds: int = 0) -> dict:
        resp = self.request("POST", "/admin/sweep", admin=True,
                            json={"shift_seconds": shift_seconds})
        body = self.json_of(resp)
        if resp.status_code != 200:
            raise Fatal(f"sweep failed: {resp.status_code} {body}")
        return body if isinstance(body, dict) else {}

    def age_server(self, server_id: str, seconds: int) -> None:
        resp = self.request("POST", "/admin/_test/age_server", admin=True,
                            json={"server_id": server_id, "seconds": seconds})
        if resp.status_code != 200:
            raise Fatal(f"age_server failed: {resp.status_code} {self.json_of(resp)}")

    def reset_limits(self) -> None:
        resp = self.request("POST", "/admin/_test/reset_limits", admin=True)
        if resp.status_code != 200:
            raise Fatal(f"reset_limits failed: {resp.status_code} {self.json_of(resp)}")

    def get_audit(self) -> dict:
        resp = self.request("GET", "/admin/audit", admin=True)
        body = self.json_of(resp)
        if resp.status_code != 200 or not isinstance(body, dict):
            raise Fatal(f"audit failed: {resp.status_code} {body}")
        return body

    def get_price_reports(self) -> list:
        resp = self.request("GET", "/admin/price_reports", admin=True)
        body = self.json_of(resp)
        if resp.status_code != 200 or not isinstance(body, list):
            raise Fatal(f"price_reports failed: {resp.status_code} {body}")
        return body

    def get_servers(self) -> list:
        resp = self.request("GET", "/admin/servers", admin=True)
        body = self.json_of(resp)
        if resp.status_code != 200 or not isinstance(body, list):
            raise Fatal(f"servers list failed: {resp.status_code} {body}")
        return body

    # -- read-only SQL ---------------------------------------------------------

    def sql(self, q: str, params=()) -> list:
        return self.db.execute(q, params).fetchall()

    def sql1(self, q: str, params=()):
        return self.db.execute(q, params).fetchone()

    def sqlval(self, q: str, params=(), default=None):
        row = self.db.execute(q, params).fetchone()
        if row is None:
            return default
        return row["v"] if "v" in row else next(iter(row.values()))


# ---------------------------------------------------------------------------
# One simulated server player
# ---------------------------------------------------------------------------


class SimAgent:
    """An independent server: key, simulated in-game money, farms, commands.

    The agent keeps a simulated balance (cents). Every delivered command is
    processed automatically: debits reduce the balance, credits increase it,
    and each command is acknowledged right away. Behaviour can be overridden
    per command (``overrides``: ok/fail/lose, applied to credits too and kept
    across redeliveries) or per order/lot for debit failures, which is how
    rejected payments, refused credits and lost acks are simulated.
    """

    def __init__(self, sim: Sim, name: str, tier: str) -> None:
        self.sim = sim
        self.name = name
        self.tier = tier
        self.server_id: str | None = None
        self.key: str | None = None
        self.invite: str | None = None
        self.save_uid = f"{name}-save"
        self.op_counter = 0
        self.balance_c = 0  # simulated in-game money, cents
        self.farms: dict[int, dict] = {}  # game_farm_id -> {name, exports}
        self.farm_ids: dict[int, int] = {}  # game_farm_id -> database id
        self.received: list[dict] = []  # every command ever delivered to us
        self.overrides: dict[int, str] = {}  # command_id -> ok|fail|lose

    # -- lifecycle -------------------------------------------------------------

    def register(self, invite: str, name: str | None = None) -> None:
        resp = self.sim.request("POST", "/v1/register", json={
            "invite": invite,
            "name": name or f"Sim{self.name}",
            "tier": self.tier,
            "save_uid": self.save_uid,
            "game_version": "1.15.0",
            "mod_version": "1.0.0",
        })
        body = self.sim.json_of(resp)
        if resp.status_code != 200:
            raise Fatal(f"register {self.name}: {resp.status_code} {body}")
        self.invite = invite
        self.server_id = body["server_id"]
        self.key = body["key"]

    def refresh_farm_ids(self) -> None:
        rows = self.sim.sql(
            "SELECT id, game_farm_id FROM farms WHERE server_id = %s",
            (uid(self.server_id),),
        )
        self.farm_ids = {r["game_farm_id"]: r["id"] for r in rows}

    # -- heartbeat ---------------------------------------------------------------

    def heartbeat(self, *, tier: str | None = None, save_uid: str | None = None,
                  op_counter: int | None = None, auto_ack: bool = True,
                  fail_debit_orders=frozenset(), fail_debit_lots=frozenset(),
                  ) -> httpx.Response:
        """Send a heartbeat and process every delivered command.

        ``auto_ack=False`` simulates a lost ack: commands are received and the
        money moves, but nothing is acknowledged. ``fail_debit_orders`` /
        ``fail_debit_lots`` acknowledge the matching debits with ok=false
        (insufficient funds / fee refusal); the money never leaves the game.
        """
        if op_counter is None:
            self.op_counter += 1
            value = self.op_counter
        else:
            value = op_counter
            self.op_counter = max(self.op_counter, value)
        payload = {
            "tier": tier or self.tier,
            "save_uid": save_uid if save_uid is not None else self.save_uid,
            "op_counter": value,
            "game_version": "1.15.0",
            "mod_version": "1.0.0",
            "farms": [
                {"game_farm_id": gfid, "name": f["name"], "exports": f["exports"]}
                for gfid, f in self.farms.items()
            ],
        }
        resp = self.sim.request("POST", "/v1/heartbeat", key=self.key, json=payload)
        if resp.status_code == 200:
            body = self.sim.json_of(resp)
            cmds = body.get("commands") or []
            if cmds:
                self._process_commands(cmds, auto_ack=auto_ack,
                                       fail_debit_orders=fail_debit_orders,
                                       fail_debit_lots=fail_debit_lots)
        return resp

    def _process_commands(self, cmds: list, *, auto_ack: bool,
                          fail_debit_orders=frozenset(),
                          fail_debit_lots=frozenset()) -> list:
        acks = []
        for c in cmds:
            self.received.append(c)
            cid = c["command_id"]
            # get (not pop): an override must survive redeliveries, so a
            # command the sim keeps refusing behaves the same way every time
            # fetch_commands re-offers it (group 18 depends on this).
            behavior = self.overrides.get(cid, "ok")
            if behavior == "ok" and c["type"] == "debit":
                if c["order_id"] in fail_debit_orders or (
                        c.get("lot_id") and c["lot_id"] in fail_debit_lots):
                    behavior = "fail"
            if c["type"] == "debit":
                if behavior == "lose":
                    # The money left the game but the ack is lost forever.
                    self.balance_c -= c["amount_c"]
                    continue
                self.balance_c -= c["amount_c"]
                ack = {"command_id": cid, "ok": behavior == "ok"}
                if behavior == "fail":
                    ack["reason"] = "insufficient_funds"
                    # In the real game the money never left in this case.
                    self.balance_c += c["amount_c"]
                acks.append(ack)
            else:  # credit
                if behavior == "lose":
                    # The payout arrived in the game but the ack is lost.
                    self.balance_c += c["amount_c"]
                    continue
                if behavior == "fail":
                    # The game refuses the payout: the money never arrives,
                    # so the balance stays untouched. fetch_commands re-offers
                    # the credit until the attempts are exhausted
                    # (MAX_CREDIT_ATTEMPTS), then the server-side compensation
                    # sinks it zero-sum (see group 18).
                    acks.append({"command_id": cid, "ok": False,
                                 "reason": "credit_refused"})
                    continue
                self.balance_c += c["amount_c"]
                acks.append({"command_id": cid, "ok": True})
        if auto_ack and acks:
            self.sim.request("POST", "/v1/acks", key=self.key, json={"acks": acks})
        return acks

    # -- events -------------------------------------------------------------------

    def _send_events(self, events: list) -> dict:
        resp = self.sim.request("POST", "/v1/events", key=self.key,
                                json={"events": events})
        body = self.sim.json_of(resp)
        if resp.status_code != 200:
            return {"ok": False, "error": "http_error",
                    "status": resp.status_code, "detail": body}
        results = body.get("results") or []
        return results[0] if results else {"ok": False, "error": "no_result"}

    def export(self, game_farm_id: int, sku: str, qty: int, price_c: int) -> dict:
        return self._send_events([{"op_id": op(), "type": "export",
                                   "game_farm_id": game_farm_id, "sku": sku,
                                   "qty": qty, "price_c": price_c}])

    def pickup(self, game_farm_id: int, sku: str, qty: int) -> dict:
        return self._send_events([{"op_id": op(), "type": "pickup",
                                   "game_farm_id": game_farm_id, "sku": sku,
                                   "qty": qty}])

    def cancel_lot(self, lot_id: int) -> dict:
        return self._send_events([{"op_id": op(), "type": "cancel_lot",
                                   "game_farm_id": 0, "lot_id": lot_id}])

    def report_prices(self, prices: list) -> dict:
        return self._send_events([{"op_id": op(), "type": "prices", "prices": prices}])

    # -- orders / acks ---------------------------------------------------------------

    def order(self, game_farm_id: int, lot_id: int, qty: int,
              op_id: str | None = None) -> httpx.Response:
        return self.sim.request("POST", "/v1/orders", key=self.key, json={
            "op_id": op_id or op(),
            "game_farm_id": game_farm_id,
            "lot_id": lot_id,
            "qty": qty,
        })

    def ack(self, command_id: int, ok: bool = True, reason: str = "") -> httpx.Response:
        return self.sim.request("POST", "/v1/acks", key=self.key, json={
            "acks": [{"command_id": command_id, "ok": ok, "reason": reason}],
        })

    def market(self) -> dict:
        resp = self.sim.request("GET", "/v1/market", key=self.key)
        body = self.sim.json_of(resp)
        return body if isinstance(body, dict) else {}

    def cell(self, game_farm_id: int, sku: str) -> int:
        return self.sim.sqlval(
            "SELECT COALESCE(SUM(qty), 0) AS v FROM pickups WHERE farm_id = %s AND sku = %s",
            (self.farm_ids[game_farm_id], sku), default=0)


# ---------------------------------------------------------------------------
# Readiness probes
# ---------------------------------------------------------------------------


def wait_for_ready(sim: Sim, timeout_s: float = 180.0) -> None:
    """Poll /health until the app answers, then connect to the database."""
    deadline = time.time() + timeout_s
    last_health = ""
    while time.time() < deadline:
        try:
            resp = sim.client.get(APP_URL + "/health", timeout=5.0)
            if resp.status_code == 200:
                break
            last_health = f"status={resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            last_health = str(exc)
        time.sleep(2.0)
    else:
        raise Fatal(f"app not ready at {APP_URL}/health within {timeout_s}s"
                    f" (last: {last_health})")

    deadline = time.time() + 60.0
    last_db = ""
    while time.time() < deadline:
        try:
            sim.connect_db()
            return
        except Exception as exc:  # noqa: BLE001
            last_db = str(exc)
            time.sleep(2.0)
    raise Fatal(f"database not reachable at {DATABASE_URL.split('@')[-1]}"
                f" (last: {last_db})")


def preflight(sim: Sim) -> None:
    """Fail fast on configuration problems, with an actionable message."""
    resp = sim.request("POST", "/admin/_test/reset_limits", admin=True)
    if resp.status_code == 403:
        raise Fatal("app TEST_MODE is off: /admin/_test/* returned 403. "
                    "Set TEST_MODE=1 for the app service (root .env) and restart.")
    if resp.status_code == 401:
        raise Fatal("ADMIN_TOKEN mismatch between sim and app (401 from admin endpoints).")
    if resp.status_code != 200:
        raise Fatal(f"unexpected reset_limits response: {resp.status_code} {resp.text[:200]}")
    resp = sim.request("GET", "/admin/servers", admin=True)
    if resp.status_code != 200:
        raise Fatal(f"admin endpoints unusable: {resp.status_code} {resp.text[:200]}")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def create_server(sim: Sim, agent: SimAgent) -> None:
    """Invite -> register -> approve -> first heartbeat (server becomes active)."""
    code = sim.create_invite(f"sim-{agent.name}")
    agent.register(code)
    resp = sim.approve_server(agent.server_id)
    if resp.status_code != 200:
        raise Fatal(f"approve {agent.name}: {resp.status_code} {sim.json_of(resp)}")
    hb = agent.heartbeat()
    body = sim.json_of(hb)
    if hb.status_code != 200 or body.get("status") != "active":
        raise Fatal(f"server {agent.name} not active after approve+heartbeat: "
                    f"{hb.status_code} {body}")
    agent.refresh_farm_ids()


def setup_agents(sim: Sim) -> dict:
    """Create the fixture servers used across the check groups."""
    agents: dict[str, SimAgent] = {}
    fixtures = [
        # name, tier, farms {game_farm_id: {name, exports}}
        ("A", "easy", {1: {"name": "SimAlpha", "exports": ["wheat"]},
                       2: {"name": "SimAlpha2", "exports": ["wheat", "barley"]}}),
        ("B", "easy", {1: {"name": "SimBeta", "exports": ["potato"]}}),
        ("H", "hard", {1: {"name": "SimHard", "exports": ["wheat"]}}),
        ("T", "normal", {}),  # used for the tier-change test
        ("R", "easy", {1: {"name": "SimRoll", "exports": ["wheat"]}}),  # save rollback
        ("D", "easy", {1: {"name": "SimDelta", "exports": ["barley"]}}),  # price index
    ]
    for name, tier, farms in fixtures:
        agent = SimAgent(sim, name, tier)
        agent.farms = farms
        create_server(sim, agent)
        agents[name] = agent
    return agents


def drain_all(sim: Sim, agents: dict, group: str,
              skip: frozenset = frozenset()) -> None:
    """Deliver and acknowledge every pending command of every agent.

    ``skip`` names agents the suite already knows are dead: an archived
    server answers 401 by design, so draining it is not a finding. Anything
    else that fails at the transport level or answers non-200 is recorded as
    a check instead of being swallowed -- a suspended or archived server
    whose commands would silently never deliver must not pass unnoticed
    (review N4).
    """
    for name, agent in agents.items():
        if name in skip:
            continue
        try:
            resp = agent.heartbeat()
        except Exception as exc:  # noqa: BLE001
            sim.rec.check(group, f"drain: {name} heartbeat", False, str(exc))
            continue
        if resp.status_code != 200:
            sim.rec.check(group, f"drain: {name} heartbeat", False,
                          f"status={resp.status_code} body={sim.json_of(resp)}")


# ---------------------------------------------------------------------------
# Group 1: registration & invite lifecycle
# ---------------------------------------------------------------------------

G01 = "01 registration & invite lifecycle"


def g01_registration(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    # Unknown invite code -> 404 invite_invalid.
    resp = sim.request("POST", "/v1/register", json={
        "invite": "not-a-real-invite-code", "name": "SimGhost", "tier": "easy",
        "save_uid": "ghost-save", "game_version": "1.15.0", "mod_version": "1.0.0"})
    body = sim.json_of(resp)
    rec.check(G01, "unknown invite -> 404 invite_invalid",
              resp.status_code == 404 and body.get("error") == "invite_invalid",
              f"status={resp.status_code} body={body}")
    # Invite reuse -> 409 invite_used (reuse the invite of fixture server A).
    resp = sim.request("POST", "/v1/register", json={
        "invite": agents["A"].invite, "name": "SimReuser", "tier": "easy",
        "save_uid": "reuser-save", "game_version": "1.15.0", "mod_version": "1.0.0"})
    body = sim.json_of(resp)
    rec.check(G01, "invite reuse -> 409 invite_used",
              resp.status_code == 409 and body.get("error") == "invite_used",
              f"status={resp.status_code} body={body}")
    # Fresh pending server for the lifecycle checks.
    P = SimAgent(sim, "Pending", "easy")
    P.farms = {1: {"name": "SimPendingFarm", "exports": ["corn"]}}
    code = sim.create_invite("sim-pending")
    P.register(code)
    rec.check(G01, "registration -> pending + key",
              P.server_id is not None and bool(P.key), f"server_id={P.server_id}")
    if not (P.server_id and P.key):
        return
    # Pending heartbeat: farms ignored, no commands.
    hb = P.heartbeat()
    body = sim.json_of(hb)
    rec.check(G01, "pending heartbeat -> status pending, no commands",
              hb.status_code == 200 and body.get("status") == "pending"
              and body.get("commands") == [],
              f"status={hb.status_code} body={body}")
    n_farms = sim.sqlval(
        "SELECT count(*) AS v FROM farms WHERE server_id = %s", (uid(P.server_id),))
    rec.check(G01, "pending: farms not created", n_farms == 0, f"farms={n_farms}")
    # Data endpoints -> 403 server_not_active.
    probes = [
        ("GET", "/v1/market", {}),
        ("POST", "/v1/events", {"json": {"events": []}}),
        ("POST", "/v1/orders", {"json": {"op_id": op(), "game_farm_id": 1,
                                         "lot_id": 1, "qty": 1}}),
    ]
    for method, path, kw in probes:
        resp = sim.request(method, path, key=P.key, **kw)
        body = sim.json_of(resp)
        rec.check(G01, f"pending: {path} -> 403 server_not_active",
                  resp.status_code == 403 and body.get("error") == "server_not_active",
                  f"status={resp.status_code} body={body}")
    # Wrong key -> 401 invalid_key.
    resp = sim.request("POST", "/v1/heartbeat", key=f"{P.server_id}.deadbeef", json={
        "tier": "easy", "save_uid": "x", "op_counter": 1,
        "game_version": "1", "mod_version": "1", "farms": []})
    body = sim.json_of(resp)
    rec.check(G01, "wrong key -> 401 invalid_key",
              resp.status_code == 401 and body.get("error") == "invalid_key",
              f"status={resp.status_code} body={body}")
    # Approve -> active.
    resp = sim.approve_server(P.server_id)
    body = sim.json_of(resp)
    rec.check(G01, "approve -> active",
              resp.status_code == 200 and body.get("status") == "active",
              f"status={resp.status_code} body={body}")
    hb = P.heartbeat()
    body = sim.json_of(hb)
    rec.check(G01, "after approve: heartbeat active",
              hb.status_code == 200 and body.get("status") == "active",
              f"status={hb.status_code} body={body}")
    resp = sim.request("GET", "/v1/market", key=P.key)
    rec.check(G01, "after approve: market 200", resp.status_code == 200,
              f"status={resp.status_code}")
    P.refresh_farm_ids()
    agents["P"] = P


# ---------------------------------------------------------------------------
# Group 2: tier change & save rollback
# ---------------------------------------------------------------------------

G02 = "02 tier change & save rollback"


def g02_tier_and_rollback(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    T, R = agents["T"], agents["R"]
    # Tier change -> suspended(tier_changed); resume forbidden forever.
    hb = T.heartbeat(tier="easy")  # T was registered on "normal"
    body = sim.json_of(hb)
    rec.check(G02, "tier change -> suspended tier_changed",
              hb.status_code == 200 and body.get("status") == "suspended"
              and body.get("reason") == "tier_changed",
              f"status={hb.status_code} body={body}")
    row = sim.sql1(
        "SELECT status, suspend_reason, reported_save_uid, reported_op_counter"
        " FROM servers WHERE id = %s", (uid(T.server_id),))
    rec.check(G02, "DB: suspended + reason stored",
              row["status"] == "suspended" and row["suspend_reason"] == "tier_changed",
              f"row={row}")
    resp = sim.resume_server(T.server_id)
    body = sim.json_of(resp)
    rec.check(G02, "resume after tier change -> 409 tier_change_requires_new_server",
              resp.status_code == 409
              and body.get("error") == "tier_change_requires_new_server",
              f"status={resp.status_code} body={body}")
    # Suspended heartbeat: still suspended, no commands.
    hb = T.heartbeat(tier="easy")
    body = sim.json_of(hb)
    rec.check(G02, "suspended heartbeat -> suspended, no commands",
              body.get("status") == "suspended" and body.get("commands") == [],
              f"body={body}")
    # Acks are still accepted from a suspended server (spec section 6.6).
    resp = sim.request("POST", "/v1/acks", key=T.key,
                       json={"acks": [{"command_id": 999999, "ok": True}]})
    body = sim.json_of(resp)
    results = body.get("results") or [{}]
    rec.check(G02, "acks accepted from suspended server",
              resp.status_code == 200 and results[0].get("result") == "unknown_command",
              f"status={resp.status_code} body={body}")
    # save_uid change -> suspended(save_uid_changed); resume accepts the new value.
    hb = R.heartbeat(save_uid="Rsave1")
    body = sim.json_of(hb)
    rec.check(G02, "save_uid change -> suspended save_uid_changed",
              body.get("status") == "suspended" and body.get("reason") == "save_uid_changed",
              f"body={body}")
    resp = sim.resume_server(R.server_id)
    body = sim.json_of(resp)
    rec.check(G02, "resume accepts reported save_uid",
              resp.status_code == 200 and body.get("status") == "active",
              f"status={resp.status_code} body={body}")
    row = sim.sql1("SELECT save_uid FROM servers WHERE id = %s", (uid(R.server_id),))
    rec.check(G02, "DB: save_uid updated to reported value",
              row["save_uid"] == "Rsave1", f"row={row}")
    R.save_uid = "Rsave1"
    # op_counter rollback -> suspended(save_rollback); resume accepts reported values.
    hb = R.heartbeat(op_counter=10)
    rec.check(G02, "heartbeat op_counter=10 ok",
              hb.status_code == 200 and sim.json_of(hb).get("status") == "active",
              f"status={hb.status_code}")
    hb = R.heartbeat(op_counter=5)
    body = sim.json_of(hb)
    rec.check(G02, "op_counter decrease -> suspended save_rollback",
              body.get("status") == "suspended" and body.get("reason") == "save_rollback",
              f"body={body}")
    resp = sim.resume_server(R.server_id)
    body = sim.json_of(resp)
    rec.check(G02, "resume accepts reported op_counter",
              resp.status_code == 200 and body.get("status") == "active",
              f"status={resp.status_code} body={body}")
    row = sim.sql1(
        "SELECT status, op_counter, reported_op_counter, suspend_reason"
        " FROM servers WHERE id = %s", (uid(R.server_id),))
    rec.check(G02, "DB: active, op_counter=5, reason cleared",
              row["status"] == "active" and row["op_counter"] == 5
              and row["suspend_reason"] is None, f"row={row}")
    R.op_counter = 6
    hb = R.heartbeat()
    rec.check(G02, "heartbeat after resume -> active",
              sim.json_of(hb).get("status") == "active", f"body={sim.json_of(hb)}")


# ---------------------------------------------------------------------------
# Group 3: partial purchase
# ---------------------------------------------------------------------------

G03 = "03 partial purchase"


def g03_partial_purchase(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B = agents["A"], agents["B"]
    fee_bps = sim.get_settings()["fee_bps"]
    # A exports 5000 wheat @ 42.
    res = A.export(1, "wheat", 5000, 42)
    rec.check(G03, "export lot 5000 wheat @42",
              res.get("ok") is True and res.get("lot_id"), f"result={res}")
    if not res.get("lot_id"):
        return
    lot_id = res["lot_id"]
    lot = sim.sql1("SELECT qty_total, qty_available, status FROM lots WHERE id = %s",
                   (lot_id,))
    rec.check(G03, "lot created: total=5000 available=5000 active",
              lot["qty_total"] == 5000 and lot["qty_available"] == 5000
              and lot["status"] == "active", f"row={lot}")
    # B buys 2000 of them.
    resp = B.order(1, lot_id, 2000)
    body = sim.json_of(resp)
    total = 2000 * 42
    fee = total * fee_bps // 10000
    rec.check(G03, "order 2000: totals and fee correct",
              resp.status_code == 200 and body.get("ok") is True
              and body.get("total_c") == total and body.get("fee_c") == fee,
              f"status={resp.status_code} body={body}")
    order_id = body["order_id"]
    lot = sim.sql1("SELECT qty_available, qty_reserved FROM lots WHERE id = %s",
                   (lot_id,))
    rec.check(G03, "reservation: available=3000 reserved=2000",
              lot["qty_available"] == 3000 and lot["qty_reserved"] == 2000,
              f"row={lot}")
    # B's heartbeat delivers the debit; the agent applies it and acks it.
    hb = B.heartbeat()
    cmds = sim.json_of(hb).get("commands") or []
    debit = [c for c in cmds if c["order_id"] == order_id and c["type"] == "debit"]
    rec.check(G03, "debit command delivered with the full total",
              len(debit) == 1 and debit[0]["amount_c"] == total, f"cmds={cmds}")
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (order_id,))
    rec.check(G03, "order completed after ack", row["status"] == "completed",
              f"row={row}")
    lot = sim.sql1("SELECT qty_sold, qty_available, qty_reserved FROM lots WHERE id = %s",
                   (lot_id,))
    rec.check(G03, "lot: sold=2000 available=3000 reserved=0",
              lot["qty_sold"] == 2000 and lot["qty_available"] == 3000
              and lot["qty_reserved"] == 0, f"row={lot}")
    rows = sim.sql("SELECT account, amount_c, kind FROM ledger WHERE order_id = %s",
                   (order_id,))
    rec.check(G03, "ledger: order postings balanced",
              len(rows) >= 4 and sum(r["amount_c"] for r in rows) == 0,
              f"rows={rows}")
    # The buyer's cell holds the goods; partial pickup, then too much.
    cell = B.cell(1, "wheat")
    rec.check(G03, "buyer cell has 2000 wheat", cell == 2000, f"cell={cell}")
    res = B.pickup(1, "wheat", 2000)
    rec.check(G03, "pickup 2000 ok, left=0",
              res.get("ok") is True and res.get("left") == 0, f"result={res}")
    res = B.pickup(1, "wheat", 1)
    rec.check(G03, "pickup 1 more -> not_enough_in_pickup",
              res.get("ok") is not True and res.get("error") == "not_enough_in_pickup",
              f"result={res}")
    # The remainder is bought out; the lot becomes sold.
    resp = B.order(1, lot_id, 3000)
    body = sim.json_of(resp)
    rec.check(G03, "order remainder 3000",
              resp.status_code == 200 and body.get("ok") is True,
              f"status={resp.status_code} body={body}")
    B.heartbeat()  # delivers and acks the second debit
    lot = sim.sql1("SELECT qty_sold, qty_available, qty_reserved, status"
                   " FROM lots WHERE id = %s", (lot_id,))
    rec.check(G03, "lot sold after full purchase",
              lot["status"] == "sold" and lot["qty_sold"] == 5000
              and lot["qty_available"] == 0 and lot["qty_reserved"] == 0,
              f"row={lot}")
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (body["order_id"],))
    rec.check(G03, "second order completed", row["status"] == "completed",
              f"row={row}")
    # Seller ledger account: both payouts landed (net of fee).
    net1 = total - fee
    total2 = 3000 * 42
    net2 = total2 - total2 * fee_bps // 10000
    s = sim.sqlval("SELECT COALESCE(SUM(amount_c), 0) AS v FROM ledger"
                   " WHERE account = %s", (f"farm:{A.farm_ids[1]}",))
    rec.check(G03, "seller ledger account = net1 + net2", s == net1 + net2,
              f"sum={s} expected={net1 + net2}")
    # Drain the seller's payout credit.
    A.heartbeat()


# ---------------------------------------------------------------------------
# Group 4: race for the last quantity
# ---------------------------------------------------------------------------

G04 = "04 race for the last quantity"


def g04_race(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B, D = agents["A"], agents["B"], agents["D"]
    res = A.export(1, "wheat", 500, 40)
    rec.check(G04, "lot 500 wheat @40 created", res.get("ok") is True and res.get("lot_id"),
              f"result={res}")
    if not res.get("lot_id"):
        return
    lot_id = res["lot_id"]

    def place(agent: SimAgent):
        resp = agent.order(1, lot_id, 500)
        return resp.status_code, sim.json_of(resp)

    # Two independent players race for the same 500 units.
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_b = pool.submit(place, B)
        fut_d = pool.submit(place, D)
        r_b, r_d = fut_b.result(), fut_d.result()
    oks = [r for r in (r_b, r_d) if r[0] == 200 and r[1].get("ok") is True]
    fails = [r for r in (r_b, r_d)
             if r[0] == 409 and r[1].get("error") == "insufficient_lot_quantity"]
    rec.check(G04, "exactly one 200 and one 409 insufficient_lot_quantity",
              len(oks) == 1 and len(fails) == 1, f"B={r_b} D={r_d}")
    # Ack the winner's debit and check the lot was sold exactly once.
    winner = B if (r_b[0] == 200 and r_b[1].get("ok") is True) else D
    winner.heartbeat()
    B.heartbeat()
    D.heartbeat()
    lot = sim.sql1("SELECT qty_sold, status FROM lots WHERE id = %s", (lot_id,))
    rec.check(G04, "lot sold exactly once",
              lot["qty_sold"] == 500 and lot["status"] == "sold", f"row={lot}")
    n = sim.sqlval("SELECT count(*) AS v FROM orders"
                   " WHERE lot_id = %s AND status = 'completed'", (lot_id,))
    rec.check(G04, "exactly one completed order for the lot", n == 1, f"count={n}")


# ---------------------------------------------------------------------------
# Group 5: no-ack expiry & lost-ack refund
# ---------------------------------------------------------------------------

G05 = "05 no-ack expiry & lost-ack refund"


def g05_no_ack(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B = agents["A"], agents["B"]
    drain_all(sim, agents, G05)
    fee_bps = sim.get_settings()["fee_bps"]
    # Part 1: an order nobody acks expires; the reservation is released and no
    # command is ever issued for it afterwards.
    res = A.export(1, "wheat", 5000, 42)
    lot_id = res["lot_id"]
    resp = B.order(1, lot_id, 1000)
    body = sim.json_of(resp)
    order_id = body["order_id"]
    sim.sweep(shift_seconds=200)  # time travel past the order TTL
    row = sim.sql1("SELECT status, reason FROM orders WHERE id = %s", (order_id,))
    rec.check(G05, "unacked order expired by sweep",
              row["status"] == "expired", f"row={row}")
    cmd = sim.sql1("SELECT status FROM commands"
                   " WHERE order_id = %s AND kind = 'debit'", (order_id,))
    rec.check(G05, "pending debit cancelled by sweep",
              cmd is not None and cmd["status"] == "cancelled", f"row={cmd}")
    lot = sim.sql1("SELECT qty_available, qty_reserved FROM lots WHERE id = %s",
                   (lot_id,))
    rec.check(G05, "reservation released",
              lot["qty_available"] == 5000 and lot["qty_reserved"] == 0, f"row={lot}")
    hb = B.heartbeat()
    cmds = sim.json_of(hb).get("commands") or []
    rec.check(G05, "no command issued for the expired order",
              not [c for c in cmds if c["order_id"] == order_id], f"cmds={cmds}")
    # Part 2: lost ack -- the debit is delivered (money leaves the game) but the
    # ack never arrives; the order expires; the late ack triggers a refund.
    res = A.export(1, "wheat", 5000, 42)
    lot_id2 = res["lot_id"]
    resp = B.order(1, lot_id2, 1000)
    body = sim.json_of(resp)
    order_id2 = body["order_id"]
    total2 = 1000 * 42
    bal_before = B.balance_c
    hb = B.heartbeat(auto_ack=False)  # delivered, applied, ack lost
    cmds = sim.json_of(hb).get("commands") or []
    rec.check(G05, "debit delivered for the late-ack scenario",
              any(c["order_id"] == order_id2 for c in cmds), f"cmds={cmds}")
    rec.check(G05, "buyer balance decreased by the total",
              B.balance_c == bal_before - total2,
              f"balance={B.balance_c} before={bal_before}")
    sim.sweep(shift_seconds=200)
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (order_id2,))
    rec.check(G05, "order expired after sweep", row["status"] == "expired",
              f"row={row}")
    cmd = sim.sql1("SELECT id, status FROM commands"
                   " WHERE order_id = %s AND kind = 'debit'", (order_id2,))
    rec.check(G05, "sent debit expired (not acked in time)",
              cmd is not None and cmd["status"] == "expired", f"row={cmd}")
    resp = B.ack(cmd["id"], ok=True)
    body = sim.json_of(resp)
    results = body.get("results") or [{}]
    rec.check(G05, "late ack processed",
              resp.status_code == 200 and results[0].get("result") == "ok",
              f"status={resp.status_code} body={body}")
    row = sim.sql1("SELECT status, reason FROM orders WHERE id = %s", (order_id2,))
    rec.check(G05, "order refunded with reason late_ack",
              row["status"] == "refunded" and row["reason"] == "late_ack",
              f"row={row}")
    hb = B.heartbeat()
    refund = [c for c in sim.json_of(hb).get("commands", [])
              if c["order_id"] == order_id2 and c["type"] == "credit"]
    rec.check(G05, "refund credit delivered",
              len(refund) == 1 and refund[0]["amount_c"] == total2, f"refund={refund}")
    rec.check(G05, "buyer balance restored", B.balance_c == bal_before,
              f"balance={B.balance_c} before={bal_before}")


# ---------------------------------------------------------------------------
# Group 6: idempotency
# ---------------------------------------------------------------------------

G06 = "06 idempotency"


def g06_idempotency(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B = agents["A"], agents["B"]
    # A repeated export op_id returns the stored result with duplicate=true.
    op_id = f"sim-exp-{uuid.uuid4().hex[:12]}"
    ev = {"op_id": op_id, "type": "export", "game_farm_id": 1,
          "sku": "wheat", "qty": 1000, "price_c": 42}
    res1 = A._send_events([dict(ev)])
    lot_id = res1.get("lot_id")
    res2 = A._send_events([dict(ev)])
    rec.check(G06, "repeat export op_id -> duplicate, same lot",
              res1.get("ok") is True and res2.get("duplicate") is True
              and res2.get("lot_id") == lot_id,
              f"res1={res1} res2={res2}")
    n_lots = sim.sqlval("SELECT count(*) AS v FROM lots WHERE id = %s", (lot_id,))
    n_ops = sim.sqlval(
        "SELECT count(*) AS v FROM processed_ops"
        " WHERE server_id = %s AND op_id = %s", (uid(A.server_id), op_id))
    rec.check(G06, "single processed_ops row, single lot",
              n_lots == 1 and n_ops == 1, f"lots={n_lots} ops={n_ops}")
    # A repeated order op_id returns the same order_id and reserves once.
    op_id2 = f"sim-ord-{uuid.uuid4().hex[:12]}"
    payload = {"op_id": op_id2, "game_farm_id": 1, "lot_id": lot_id, "qty": 1000}
    resp1 = sim.request("POST", "/v1/orders", key=B.key, json=payload)
    body1 = sim.json_of(resp1)
    order_id = body1.get("order_id")
    resp2 = sim.request("POST", "/v1/orders", key=B.key, json=payload)
    body2 = sim.json_of(resp2)
    rec.check(G06, "repeat order op_id -> duplicate, same order_id",
              resp2.status_code == 200 and body2.get("duplicate") is True
              and body2.get("order_id") == order_id,
              f"body1={body1} body2={body2}")
    lot = sim.sql1("SELECT qty_reserved FROM lots WHERE id = %s", (lot_id,))
    rec.check(G06, "reservation counted once", lot["qty_reserved"] == 1000,
              f"row={lot}")
    n_orders = sim.sqlval("SELECT count(*) AS v FROM orders WHERE id = %s", (order_id,))
    rec.check(G06, "single order row", n_orders == 1, f"count={n_orders}")
    # Ack the debit twice: the second ack is a duplicate, the ledger unchanged.
    hb = B.heartbeat()
    cmds = sim.json_of(hb).get("commands") or []
    debit = [c for c in cmds if c["order_id"] == order_id and c["type"] == "debit"]
    rec.check(G06, "debit delivered", len(debit) == 1, f"cmds={cmds}")
    if not debit:
        return
    before = sim.sqlval("SELECT count(*) AS v FROM ledger", ())
    resp = B.ack(debit[0]["command_id"], ok=True)
    body = sim.json_of(resp)
    results = body.get("results") or [{}]
    after = sim.sqlval("SELECT count(*) AS v FROM ledger", ())
    rec.check(G06, "repeat ack -> duplicate, ledger unchanged",
              resp.status_code == 200 and results[0].get("result") == "duplicate"
              and before == after,
              f"status={resp.status_code} result={results[0].get('result')}"
              f" ledger {before}->{after}")
    n = sim.sqlval("SELECT count(*) AS v FROM commands WHERE order_id = %s", (order_id,))
    rec.check(G06, "order has exactly 2 commands (debit + payout)", n == 2,
              f"count={n}")


# ---------------------------------------------------------------------------
# Group 7: seller offline, payout delivered exactly once
# ---------------------------------------------------------------------------

G07 = "07 seller offline payout once"


def g07_seller_offline(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B = agents["A"], agents["B"]
    drain_all(sim, agents, G07)
    fee_bps = sim.get_settings()["fee_bps"]
    res = A.export(1, "wheat", 1000, 41)
    lot_id = res["lot_id"]
    resp = B.order(1, lot_id, 1000)
    body = sim.json_of(resp)
    order_id = body["order_id"]
    total = 1000 * 41
    net = total - total * fee_bps // 10000
    B.heartbeat()  # buyer acks the debit; the seller stays offline
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (order_id,))
    rec.check(G07, "order completed", row["status"] == "completed", f"row={row}")
    cmd = sim.sql1("SELECT id, status, amount_c FROM commands"
                   " WHERE order_id = %s AND kind = 'credit'", (order_id,))
    rec.check(G07, "payout credit pending while seller offline",
              cmd is not None and cmd["status"] == "pending"
              and cmd["amount_c"] == net, f"row={cmd}")
    # The seller comes back: the payout is delivered exactly once.
    bal_before = A.balance_c
    hb = A.heartbeat()
    got = [c for c in sim.json_of(hb).get("commands", [])
           if c["order_id"] == order_id]
    rec.check(G07, "payout delivered exactly once with the net amount",
              len(got) == 1 and got[0]["amount_c"] == net and got[0]["type"] == "credit",
              f"cmds={got}")
    rec.check(G07, "seller balance credited", A.balance_c == bal_before + net,
              f"balance={A.balance_c} before={bal_before}")
    row = sim.sql1("SELECT status FROM commands WHERE id = %s", (cmd["id"],))
    rec.check(G07, "credit acked after delivery", row["status"] == "acked",
              f"row={row}")
    resp = A.ack(cmd["id"], ok=True)
    body = sim.json_of(resp)
    results = body.get("results") or [{}]
    rec.check(G07, "repeat credit ack -> duplicate",
              results[0].get("result") == "duplicate", f"body={body}")
    hb = A.heartbeat()
    rec.check(G07, "no repeat delivery on the next heartbeat",
              not [c for c in sim.json_of(hb).get("commands", [])
                   if c["order_id"] == order_id],
              f"cmds={sim.json_of(hb).get('commands')}")


# ---------------------------------------------------------------------------
# Group 8: tier isolation (incl. the direct DB foreign-key probe)
# ---------------------------------------------------------------------------

G08 = "08 tier isolation"


def g08_tier_isolation(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B, H, D = agents["A"], agents["B"], agents["H"], agents["D"]
    # A hard server exports a lot.
    res = H.export(1, "wheat", 500, 40)
    lot_hard = res["lot_id"]
    rec.check(G08, "hard lot created", res.get("ok") is True and lot_hard,
              f"result={res}")
    # An easy buyer cannot buy it.
    resp = B.order(1, lot_hard, 100)
    body = sim.json_of(resp)
    rec.check(G08, "easy buyer -> hard lot: 403 tier_mismatch",
              resp.status_code == 403 and body.get("error") == "tier_mismatch",
              f"status={resp.status_code} body={body}")
    # A hard buyer cannot buy an easy lot either.
    res = A.export(1, "wheat", 500, 42)
    lot_easy = res["lot_id"]
    resp = H.order(1, lot_easy, 100)
    body = sim.json_of(resp)
    rec.check(G08, "hard buyer -> easy lot: 403 tier_mismatch",
              resp.status_code == 403 and body.get("error") == "tier_mismatch",
              f"status={resp.status_code} body={body}")
    # Lots are invisible on the other tier's market.
    hm = sim.json_of(sim.request("GET", "/v1/market", key=H.key))
    bm = sim.json_of(sim.request("GET", "/v1/market", key=B.key))
    hm_ids = [l["lot_id"] for l in hm.get("lots", [])]
    bm_ids = [l["lot_id"] for l in bm.get("lots", [])]
    rec.check(G08, "easy lot visible on the hard... no: absent from hard market",
              lot_easy not in hm_ids, f"hm_ids={hm_ids}")
    rec.check(G08, "hard lot absent from easy market",
              lot_hard not in bm_ids, f"bm_ids={bm_ids}")
    rec.check(G08, "hard market carries only hard lots",
              lot_hard in hm_ids, f"hm_ids={hm_ids}")
    # Direct DB insert with a mismatched tier must violate a foreign key.
    before = sim.sqlval("SELECT count(*) AS v FROM orders", ())
    try:
        with sim.db.transaction():
            sim.db.execute(
                "INSERT INTO orders (lot_id, tier, buyer_farm_id, seller_farm_id,"
                " sku, qty, price_c, total_c, fee_c, status)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'reserved')",
                (lot_easy, "hard", B.farm_ids[1], D.farm_ids[1],
                 "wheat", 100, 40, 4000, 200))
        rec.check(G08, "cross-tier order insert rejected by FK", False,
                  "insert unexpectedly succeeded")
    except pgerrors.ForeignKeyViolation as exc:
        constraint = exc.diag.constraint_name if exc.diag else "?"
        rec.check(G08, "cross-tier order insert rejected by FK", True,
                  f"FK violation: {constraint}")
    after = sim.sqlval("SELECT count(*) AS v FROM orders", ())
    rec.check(G08, "no trace left in orders", after == before,
              f"{before} -> {after}")


# ---------------------------------------------------------------------------
# Group 9: export rejections (corridor, min_lot, specialization)
# ---------------------------------------------------------------------------

G09 = "09 export rejections"


def g09_export_rejections(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A = agents["A"]
    cat = {c["sku"]: c for c in A.market().get("catalog", [])}
    w = cat["wheat"]
    ref, pct = w["ref_price_c"], w["corridor_pct"]
    hard_lo = ref * (100 - pct) // 100
    cell_before = A.cell(1, "wheat")
    barley_before = A.cell(1, "barley")
    # Price ten times the reference -> far above the corridor.
    res = A.export(1, "wheat", 500, ref * 10)
    rec.check(G09, "price 10x above -> price_out_of_corridor, goods returned",
              res.get("ok") is not True and res.get("error") == "price_out_of_corridor"
              and res.get("returned_to_pickup") == 500,
              f"ref={ref} result={res}")
    # Price ten times below the reference -> below the hard lower bound.
    res = A.export(1, "wheat", 500, max(1, ref // 10))
    rec.check(G09, "price 10x below -> price_out_of_corridor, goods returned",
              res.get("ok") is not True and res.get("error") == "price_out_of_corridor"
              and res.get("returned_to_pickup") == 500,
              f"hard_lo={hard_lo} result={res}")
    # A lot below min_lot is refused.
    res = A.export(1, "wheat", w["min_lot"] - 1, ref)
    rec.check(G09, f"qty {w['min_lot'] - 1} < min_lot {w['min_lot']} -> lot_too_small",
              res.get("ok") is not True and res.get("error") == "lot_too_small"
              and res.get("returned_to_pickup") == w["min_lot"] - 1,
              f"result={res}")
    # Specialization: farm 1 exports wheat only, so barley must be refused.
    res = A.export(1, "barley", 500, 38)
    exports_recorded = sim.sqlval(
        "SELECT COALESCE(array_length(exports, 1), 0) > 0 AS v FROM farms WHERE id = %s",
        (A.farm_ids[1],))
    if exports_recorded:
        rec.check(G09, "sku not in exports -> sku_not_in_exports",
                  res.get("ok") is not True
                  and res.get("error") == "sku_not_in_exports",
                  f"result={res}")
    else:
        # Known application gap: the heartbeat farm sync never writes the
        # exports column (SPEC 5.3 requires it at the first farm report), so
        # the specialization check can never fire. Report it as a failure.
        rec.check(G09, "sku not in exports -> sku_not_in_exports", False,
                  "farm exports empty: heartbeat did not record specialization "
                  "(app gap: farms.exports never written; SPEC 5.3)")
    # Everything refused went back into the pickup cells; goods return to the
    # cell of their own SKU, so the barley rejection is not in the wheat cell.
    expected_wheat = 500 + 500 + (w["min_lot"] - 1)
    expected_barley = 500 if exports_recorded else 0
    cell_after = A.cell(1, "wheat")
    barley_after = A.cell(1, "barley")
    rec.check(G09, "all refused goods back in the cell",
              cell_after - cell_before == expected_wheat
              and barley_after - barley_before == expected_barley,
              f"wheat {cell_before} -> {cell_after} (+{expected_wheat}), "
              f"barley {barley_before} -> {barley_after} (+{expected_barley})")


# ---------------------------------------------------------------------------
# Group 10: who can buy what
# ---------------------------------------------------------------------------

G10 = "10 who can buy what"


def g10_who_can_buy(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B, D = agents["A"], agents["B"], agents["D"]
    # Buying one's own lot is refused.
    res = A.export(1, "wheat", 600, 42)
    lot_own = res["lot_id"]
    resp = A.order(1, lot_own, 100)
    body = sim.json_of(resp)
    rec.check(G10, "own lot -> 409 own_lot",
              resp.status_code == 409 and body.get("error") == "own_lot",
              f"status={resp.status_code} body={body}")
    # Buying from another farm of the same server is refused.
    res = A.export(2, "barley", 600, 38)
    lot_same = res["lot_id"]
    resp = A.order(1, lot_same, 100)
    body = sim.json_of(resp)
    rec.check(G10, "same server -> 409 same_server",
              resp.status_code == 409 and body.get("error") == "same_server",
              f"status={resp.status_code} body={body}")
    # A buyer whose specialization includes the sku cannot buy that sku.
    res = D.export(1, "barley", 600, 38)
    lot_spec = res["lot_id"]
    resp = A.order(2, lot_spec, 100)
    body = sim.json_of(resp)
    exports_recorded = sim.sqlval(
        "SELECT COALESCE(array_length(exports, 1), 0) > 0 AS v FROM farms WHERE id = %s",
        (A.farm_ids[2],))
    if exports_recorded:
        rec.check(G10, "buyer specialization blocks the sku -> 409",
                  resp.status_code == 409
                  and body.get("error") == "sku_blocked_by_specialization",
                  f"status={resp.status_code} body={body}")
    else:
        rec.check(G10, "buyer specialization blocks the sku -> 409", False,
                  "farm exports empty: heartbeat did not record specialization "
                  "(app gap: farms.exports never written; SPEC 5.3)")
    # Ordering more than the lot holds is refused with the available amount.
    resp = B.order(1, lot_own, 601)
    body = sim.json_of(resp)
    rec.check(G10, "qty > available -> 409 insufficient_lot_quantity",
              resp.status_code == 409
              and body.get("error") == "insufficient_lot_quantity"
              and "available=600" in str(body.get("detail", "")),
              f"status={resp.status_code} body={body}")
    # Ordering below min_buy (and not the whole lot) is refused.
    cat = {c["sku"]: c for c in B.market().get("catalog", [])}
    min_buy = cat["wheat"]["min_buy"]
    resp = B.order(1, lot_own, min_buy - 1)
    body = sim.json_of(resp)
    rec.check(G10, f"qty {min_buy - 1} < min_buy {min_buy} -> 422 below_min_buy",
              resp.status_code == 422 and body.get("error") == "below_min_buy",
              f"status={resp.status_code} body={body}")
    # Insufficient funds: the buyer acknowledges the debit with ok=false.
    # The buyer must not be a barley specialist (D exports barley, and a
    # buyer whose exports include the sku is blocked before the funds check);
    # B exports potato, so buying barley is allowed.
    res = A.export(2, "barley", 600, 38)
    lot_funds = res["lot_id"]
    resp = B.order(1, lot_funds, 600)
    body = sim.json_of(resp)
    order_id = body["order_id"]
    hb = B.heartbeat(fail_debit_orders={order_id})  # debit acked with ok=false
    row = sim.sql1("SELECT status, reason FROM orders WHERE id = %s", (order_id,))
    rec.check(G10, "ack ok=false -> order rejected (insufficient_funds)",
              row["status"] == "rejected" and row["reason"] == "insufficient_funds",
              f"row={row}")
    lot = sim.sql1("SELECT qty_available, qty_reserved FROM lots WHERE id = %s",
                   (lot_funds,))
    rec.check(G10, "reservation released after rejection",
              lot["qty_available"] == 600 and lot["qty_reserved"] == 0, f"row={lot}")
    # Daily turnover limit (review N1): size the orders against the buyer's
    # current 24h spend instead of assuming a fresh database, so the group
    # stays re-runnable. The "fits" order is the largest multiple of the
    # price that stays within daily_turnover_c minus what A already spent in
    # the last 24h; the next order goes one unit over that budget. The price
    # is clamped into the live corridor so a narrowed index from an earlier
    # run cannot turn the export into a price rejection.
    turnover_c = 50_000_000  # config.py default of ENV.daily_turnover_c
    spent_c = int(sim.sqlval(
        "SELECT COALESCE(SUM(total_c), 0) AS v FROM orders"
        " WHERE buyer_farm_id = %s AND status IN ('reserved', 'completed')"
        "   AND created_at > now() - interval '24 hours'",
        (A.farm_ids[1],), default=0) or 0)
    room_c = turnover_c - spent_c
    barley = cat["barley"]
    price_c = min(max(40, barley["min_price_c"]), barley["max_price_c"])
    fits_qty = room_c // price_c
    if fits_qty >= max(barley["min_buy"], barley["min_lot"]):
        res = D.export(1, "barley", fits_qty, price_c)
        lot_daily = res["lot_id"]
        resp = A.order(1, lot_daily, fits_qty)
        body = sim.json_of(resp)
        rec.check(G10, "large order within the daily limit accepted",
                  resp.status_code == 200 and body.get("ok") is True,
                  f"status={resp.status_code} body={body} room={room_c}")
        over_qty = fits_qty + 1
    else:
        # The 24h budget is (nearly) exhausted by earlier runs: only the
        # refusal path is testable -- any listable lot (at least min_lot
        # units) exceeds what is left of the budget.
        over_qty = max(barley["min_buy"], barley["min_lot"])
    res = D.export(1, "barley", over_qty, price_c)
    lot_daily2 = res["lot_id"]
    resp = A.order(1, lot_daily2, over_qty)
    body = sim.json_of(resp)
    rec.check(G10, "over the daily limit -> 429 daily_limit",
              resp.status_code == 429 and body.get("error") == "daily_limit",
              f"status={resp.status_code} body={body} spent={spent_c} room={room_c}")
    # Cancelling one's own active lot returns the goods.
    res = A.cancel_lot(lot_own)
    rec.check(G10, "cancel_lot returns the goods",
              res.get("ok") is True and res.get("returned_to_pickup") == 600,
              f"result={res}")
    row = sim.sql1("SELECT status FROM lots WHERE id = %s", (lot_own,))
    rec.check(G10, "lot cancelled", row["status"] == "cancelled", f"row={row}")


# ---------------------------------------------------------------------------
# Group 11: inactive & archived servers
# ---------------------------------------------------------------------------

G11 = "11 inactive & archived servers"


def g11_inactive_archived(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    R, B = agents["R"], agents["B"]
    drain_all(sim, agents, G11)
    fee_bps = sim.get_settings()["fee_bps"]
    hb = R.heartbeat(op_counter=R.op_counter + 1)
    rec.check(G11, "R heartbeat active",
              hb.status_code == 200 and sim.json_of(hb).get("status") == "active",
              f"status={hb.status_code}")
    R.refresh_farm_ids()
    # An active server's lots are visible on the market.
    res = R.export(1, "wheat", 500, 40)
    lot_r = res["lot_id"]
    bm = B.market()
    rec.check(G11, "lot visible while the server is active",
              any(l["lot_id"] == lot_r for l in bm.get("lots", [])),
              f"result={res}")
    # Eight days of silence -> inactive: lots cancelled, goods to the cell.
    sim.age_server(R.server_id, 8 * DAY_S)
    sim.sweep(0)
    row = sim.sql1("SELECT status FROM servers WHERE id = %s", (uid(R.server_id),))
    rec.check(G11, "8 days of silence -> inactive", row["status"] == "inactive",
              f"row={row}")
    row = sim.sql1("SELECT status, qty_returned, qty_available FROM lots WHERE id = %s",
                   (lot_r,))
    rec.check(G11, "active lot cancelled, goods returned",
              row["status"] == "cancelled" and row["qty_returned"] == 500
              and row["qty_available"] == 0, f"row={row}")
    cell = R.cell(1, "wheat")
    rec.check(G11, "goods in the inactive server's cell", cell == 500, f"cell={cell}")
    bm = B.market()
    rec.check(G11, "lot gone from the market",
              not any(l["lot_id"] == lot_r for l in bm.get("lots", [])),
              f"lots={[l['lot_id'] for l in bm.get('lots', [])]}")
    # A heartbeat brings the server back.
    hb = R.heartbeat(op_counter=R.op_counter + 1)
    rec.check(G11, "heartbeat returns inactive -> active",
              sim.json_of(hb).get("status") == "active", f"body={sim.json_of(hb)}")
    # Second lot, partially bought; the payout stays unpaid.
    res = R.export(1, "wheat", 500, 40)
    lot_r2 = res["lot_id"]
    resp = B.order(1, lot_r2, 200)
    body = sim.json_of(resp)
    order_id = body["order_id"]
    total = 200 * 40
    net = total - total * fee_bps // 10000
    B.heartbeat()  # buyer acks the debit
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (order_id,))
    rec.check(G11, "partial order completed", row["status"] == "completed",
              f"row={row}")
    cmd = sim.sql1("SELECT id, status, amount_c FROM commands"
                   " WHERE order_id = %s AND kind = 'credit'", (order_id,))
    rec.check(G11, "unpaid payout credit pending",
              cmd is not None and cmd["status"] == "pending"
              and cmd["amount_c"] == net, f"row={cmd}")
    # Thirty-one days of silence -> archived: key gone, credit sunk to treasury.
    sim.age_server(R.server_id, 31 * DAY_S)
    sim.sweep(0)
    row = sim.sql1("SELECT status, key_hash FROM servers WHERE id = %s",
                   (uid(R.server_id),))
    rec.check(G11, "31 days of silence -> archived, key cleared",
              row["status"] == "archived" and row["key_hash"] is None, f"row={row}")
    row = sim.sql1("SELECT status FROM commands WHERE id = %s", (cmd["id"],))
    rec.check(G11, "unpaid credit cancelled on archive", row["status"] == "cancelled",
              f"row={row}")
    sink = sim.sql("SELECT account, amount_c FROM ledger"
                   " WHERE kind = 'sink_archived' AND order_id = %s", (order_id,))
    rec.check(G11, "credit sunk to treasury (double entry)",
              len(sink) == 2 and sum(r["amount_c"] for r in sink) == 0
              and any(r["account"] == "treasury" and r["amount_c"] == net for r in sink)
              and any(r["amount_c"] == -net for r in sink),
              f"sink={sink}")
    # The archived server's key no longer works.
    resp = sim.request("POST", "/v1/heartbeat", key=R.key, json={
        "tier": "easy", "save_uid": R.save_uid, "op_counter": R.op_counter + 1,
        "game_version": "1", "mod_version": "1", "farms": []})
    body = sim.json_of(resp)
    rec.check(G11, "archived key -> 401 invalid_key",
              resp.status_code == 401 and body.get("error") == "invalid_key",
              f"status={resp.status_code} body={body}")


# ---------------------------------------------------------------------------
# Group 12: placement fee
# ---------------------------------------------------------------------------

G12 = "12 placement fee"


def g12_placement_fee(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    F = SimAgent(sim, "Fee", "easy")
    F.farms = {1: {"name": "SimFeeFarm", "exports": ["wheat"]}}
    create_server(sim, F)
    agents["F"] = F
    sim.set_settings(placement_fee_bps=100)
    settings = sim.get_settings()
    rec.check(G12, "placement_fee_bps set to 100",
              settings.get("placement_fee_bps") == 100, f"settings={settings}")
    placement = 1000 * 40 * 100 // 10000  # 400 cents for a 1000x40 lot
    # Listing a lot reports a pending fee; the lot stays hidden until it is paid.
    res = F.export(1, "wheat", 1000, 40)
    rec.check(G12, "export -> pending_fee_c reported",
              res.get("ok") is True and res.get("pending_fee_c") == placement,
              f"result={res}")
    lot_id = res["lot_id"]
    row = sim.sql1("SELECT status FROM lots WHERE id = %s", (lot_id,))
    rec.check(G12, "lot pending_fee", row["status"] == "pending_fee", f"row={row}")
    fm = F.market()
    bm = agents["B"].market()
    visible = [l["lot_id"] for l in fm.get("lots", []) + bm.get("lots", [])]
    rec.check(G12, "pending_fee lot not on any market", lot_id not in visible,
              f"visible={visible}")
    resp = agents["B"].order(1, lot_id, 100)
    body = sim.json_of(resp)
    rec.check(G12, "order on a pending_fee lot -> 409 lot_not_active",
              resp.status_code == 409 and body.get("error") == "lot_not_active",
              f"status={resp.status_code} body={body}")
    # The fee command arrives with the heartbeat; paying it activates the lot.
    hb = F.heartbeat()
    cmds = sim.json_of(hb).get("commands") or []
    fee_cmd = [c for c in cmds if c.get("lot_id") == lot_id and c["type"] == "debit"]
    rec.check(G12, "placement fee debit delivered",
              len(fee_cmd) == 1 and fee_cmd[0]["amount_c"] == placement
              and fee_cmd[0]["order_id"] is None,
              f"cmds={cmds}")
    row = sim.sql1("SELECT status FROM lots WHERE id = %s", (lot_id,))
    rec.check(G12, "lot active after the fee ack", row["status"] == "active",
              f"row={row}")
    kinds = {r["kind"] for r in sim.sql("SELECT kind FROM ledger")}
    rec.check(G12, "ledger: fee_debit and placement_fee postings exist",
              {"fee_debit", "placement_fee"} <= kinds, f"kinds={kinds}")
    # Refusal: acking the fee with ok=false cancels the lot and returns goods.
    res = F.export(1, "wheat", 1000, 40)
    lot2 = res["lot_id"]
    cell_before = F.cell(1, "wheat")
    hb = F.heartbeat(fail_debit_lots={lot2})  # fee acked with ok=false
    row = sim.sql1("SELECT status, qty_returned FROM lots WHERE id = %s", (lot2,))
    rec.check(G12, "fee refusal -> lot cancelled",
              row["status"] == "cancelled", f"row={row}")
    rec.check(G12, "refused goods back in the cell",
              F.cell(1, "wheat") - cell_before == 1000,
              f"cell {cell_before} -> {F.cell(1, 'wheat')}")
    # Lost ack: the fee command expires, the lot is cancelled, the late ack is
    # refunded (collected and given right back).
    res = F.export(1, "wheat", 1000, 40)
    lot3 = res["lot_id"]
    bal_before = F.balance_c
    hb = F.heartbeat(auto_ack=False)  # fee delivered, ack lost
    cmds = sim.json_of(hb).get("commands") or []
    fee_cmd3 = [c for c in cmds if c.get("lot_id") == lot3]
    rec.check(G12, "fee debit received (ack will be lost)", len(fee_cmd3) == 1,
              f"cmds={cmds}")
    sim.sweep(200)
    row = sim.sql1("SELECT status FROM lots WHERE id = %s", (lot3,))
    rec.check(G12, "fee command expiry -> lot cancelled",
              row["status"] == "cancelled", f"row={row}")
    resp = F.ack(fee_cmd3[0]["command_id"], ok=True)
    body = sim.json_of(resp)
    results = body.get("results") or [{}]
    rec.check(G12, "late fee ack processed",
              resp.status_code == 200 and results[0].get("result") == "ok",
              f"status={resp.status_code} body={body}")
    hb = F.heartbeat()
    refund = [c for c in sim.json_of(hb).get("commands", [])
              if c["type"] == "credit"
              and "refund placement fee" in (c.get("memo") or "")]
    rec.check(G12, "placement fee refunded via credit",
              len(refund) == 1 and refund[0]["amount_c"] == placement,
              f"refund={refund}")
    rec.check(G12, "fee balance restored", F.balance_c == bal_before,
              f"balance={F.balance_c} before={bal_before}")
    sim.set_settings(placement_fee_bps=0)


# ---------------------------------------------------------------------------
# Group 13: price index
# ---------------------------------------------------------------------------

G13 = "13 price index"


def g13_price_index(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    D, B = agents["D"], agents["B"]
    # R was archived by group 11 and answers 401 by design -- skip it so the
    # drain only reports real anomalies.
    drain_all(sim, agents, G13, skip=frozenset({"R"}))
    cat = {c["sku"]: c for c in B.market().get("catalog", [])}
    b = cat["barley"]
    ref, pct = b["ref_price_c"], b["corridor_pct"]
    hard_lo = ref * (100 - pct) // 100
    top = ref * (100 + pct) // 100  # six deals at the very top of the corridor
    # Baseline: earlier groups may have left a completed barley-easy deal
    # (the daily-limit lot from group 10), so compare against the previous
    # index row instead of expecting an empty table.
    pi0 = sim.sql1("SELECT index_price_c, n_deals FROM price_index"
                   " WHERE sku = 'barley' AND tier = 'easy'")
    n0 = (pi0 or {}).get("n_deals") or 0
    # D lists 3000 barley at the top price; B buys 500 six times.
    res = D.export(1, "barley", 3000, top)
    rec.check(G13, "lot at the top price created", res.get("ok") is True,
              f"top={top} result={res}")
    if not res.get("lot_id"):
        return
    lot_id = res["lot_id"]
    order_ids = []
    for i in range(6):
        resp = B.order(1, lot_id, 500)
        body = sim.json_of(resp)
        if resp.status_code != 200 or body.get("ok") is not True:
            rec.check(G13, f"deal {i + 1} created", False,
                      f"status={resp.status_code} body={body}")
            return
        order_ids.append(body["order_id"])
    hb = B.heartbeat()  # six debits delivered, applied and acked
    cmds = sim.json_of(hb).get("commands") or []
    rec.check(G13, "6 debit commands delivered",
              len([c for c in cmds if c["order_id"] in order_ids]) == 6,
              f"cmds={len(cmds)}")
    row = sim.sql1("SELECT qty_sold, status FROM lots WHERE id = %s", (lot_id,))
    rec.check(G13, "lot fully sold", row["qty_sold"] == 3000
              and row["status"] == "sold", f"row={row}")
    sim.sweep(0)  # recomputes the price index
    pi = sim.sql1("SELECT index_price_c, n_deals FROM price_index"
                  " WHERE sku = 'barley' AND tier = 'easy'")
    rec.check(G13, "index == top price with the 6 new deals",
              pi is not None and pi["index_price_c"] == top and pi["n_deals"] == n0 + 6,
              f"row={pi} before={pi0}")
    # The catalog corridor is narrowed by the index band; the old lower bound
    # is now outside the corridor.
    cat = {c["sku"]: c for c in B.market().get("catalog", [])}
    b = cat["barley"]
    band_lo = top * (100 - sim.get_settings()["index_band_pct"]) // 100
    expected_lo = max(hard_lo, band_lo)
    rec.check(G13, "catalog index fields",
              b["index_price_c"] == top and b["index_deals"] >= 5,
              f"index_price_c={b.get('index_price_c')} index_deals={b.get('index_deals')}")
    rec.check(G13, "corridor narrowed: new lower bound above the old one",
              b["min_price_c"] == expected_lo and expected_lo > hard_lo,
              f"lo={b['min_price_c']} expected={expected_lo} old_lo={hard_lo}")
    # A price that used to sit inside the corridor is now rejected.
    res = D.export(1, "barley", 500, ref)
    rec.check(G13, "old in-corridor price now rejected",
              res.get("ok") is not True and res.get("error") == "price_out_of_corridor",
              f"ref={ref} result={res}")
    D.heartbeat()  # drain the seller's credits


# ---------------------------------------------------------------------------
# Group 14: in-game price reports
# ---------------------------------------------------------------------------

G14 = "14 in-game price reports"


def g14_price_reports(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A = agents["A"]
    res = A.report_prices([
        {"sku": "wheat", "price_c": 45},
        {"sku": "definitely_not_a_sku", "price_c": 99},
    ])
    rec.check(G14, "prices event accepted (unknown sku skipped)",
              res.get("ok") is True and res.get("accepted") == 1, f"result={res}")
    row = sim.sql1("SELECT price_c FROM price_reports"
                   " WHERE sku = 'wheat' AND server_id = %s", (uid(A.server_id),))
    rec.check(G14, "wheat price stored in price_reports",
              row is not None and row["price_c"] == 45, f"row={row}")
    n = sim.sqlval("SELECT count(*) AS v FROM price_reports"
                   " WHERE sku = 'definitely_not_a_sku'", ())
    rec.check(G14, "unknown sku not stored", n == 0, f"count={n}")
    reports = sim.get_price_reports()
    wheat = [r for r in reports if r.get("sku") == "wheat"]
    rec.check(G14, "admin price reports include the wheat median",
              bool(wheat) and any(r.get("price_c") == 45 for r in wheat),
              f"wheat={wheat}")


# ---------------------------------------------------------------------------
# Group 15: web UI
# ---------------------------------------------------------------------------

G15 = "15 web UI"


def g15_web(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    # A private client so the cookie jar never leaks into the API checks.
    wclient = httpx.Client(timeout=15.0)
    try:
        # The public page lists farms of every tier.
        resp = wclient.get(APP_URL + "/")
        text = resp.text
        rec.check(G15, "public page lists farms",
                  resp.status_code == 200 and "SimAlpha" in text
                  and "SimBeta" in text,
                  f"status={resp.status_code}")
        # Tier tabs render even for an unknown tier.
        for q in ("easy", "hard", "nonexistent"):
            resp = wclient.get(APP_URL + "/", params={"tier": q})
            rec.check(G15, f"tier tab {q} -> 200", resp.status_code == 200,
                      f"status={resp.status_code}")
        # The admin panel requires a session.
        resp = wclient.get(APP_URL + "/ui/admin", follow_redirects=False)
        rec.check(G15, "/ui/admin without session -> 303", resp.status_code == 303,
                  f"status={resp.status_code}")
        # The login page hands out a CSRF token; every POST must carry it.
        def csrf_of(html: str) -> str:
            m = re.search(r"<input\b[^>]*name=[\"']csrf[\"'][^>]*value=[\"']([^\"']*)[\"']",
                          html)
            return m.group(1) if m else ""

        resp = wclient.get(APP_URL + "/ui/login")
        login_csrf = csrf_of(resp.text)
        rec.check(G15, "login page provides a csrf token",
                  resp.status_code == 200 and bool(login_csrf),
                  f"status={resp.status_code}")
        # Wrong password -> 401.
        resp = wclient.post(APP_URL + "/ui/login",
                            data={"password": "definitely-wrong-password",
                                  "csrf": login_csrf},
                            follow_redirects=False)
        rec.check(G15, "wrong password -> 401", resp.status_code == 401,
                  f"status={resp.status_code}")
        # Correct password -> 303 + cm_session cookie.
        resp = wclient.post(APP_URL + "/ui/login",
                            data={"password": ADMIN_PASSWORD, "csrf": login_csrf},
                            follow_redirects=False)
        session = resp.cookies.get("cm_session")
        rec.check(G15, "correct password -> 303 + session cookie",
                  resp.status_code == 303 and bool(session),
                  f"status={resp.status_code} cookie={bool(session)}")
        if not session:
            rec.check(G15, "/ui/admin with session -> 200", False, "skipped: no session")
            rec.check(G15, "invite form found on the admin page", False, "skipped: no session")
            rec.check(G15, "invite form POST without csrf -> 403", False, "skipped: no session")
            rec.check(G15, "invite created via the web form", False, "skipped: no session")
            rec.check(G15, "logout invalidates the session", False, "skipped: no session")
            return
        cookie = {"Cookie": f"cm_session={session}"}
        resp = wclient.get(APP_URL + "/ui/admin?tab=invites", headers=cookie)
        rec.check(G15, "/ui/admin with session -> 200", resp.status_code == 200,
                  f"status={resp.status_code}")
        html = resp.text
        # Find the invite form: a form containing an input whose name has "note".
        invite_action, invite_csrf = None, ""
        for m in re.finditer(r"<form\b([^>]*)>(.*?)</form>", html, re.S | re.I):
            attrs, inner = m.group(1), m.group(2)
            if not re.search(r"name=[\"'][^\"']*note[^\"']*[\"']", inner):
                continue
            am = re.search(r"action=[\"']([^\"']*)[\"']", attrs)
            invite_action = am.group(1) if am else "/ui/admin"
            invite_csrf = csrf_of(inner)
            break
        rec.check(G15, "invite form found on the admin page",
                  invite_action is not None, "no form with a *note* input")
        if invite_action is None:
            rec.check(G15, "invite form POST without csrf -> 403", False, "skipped: no form")
            rec.check(G15, "invite created via the web form", False, "skipped: no form")
            rec.check(G15, "logout invalidates the session", False, "skipped: no form")
            return
        # CSRF protection: a POST without the csrf field is rejected.
        n_before = sim.sqlval("SELECT count(*) AS v FROM invites", ())
        resp = wclient.post(APP_URL + invite_action, data={"note": "sim-no-csrf"},
                            headers=cookie, follow_redirects=False)
        rec.check(G15, "invite form POST without csrf -> 403", resp.status_code == 403,
                  f"status={resp.status_code}")
        # A valid POST creates an invite. The code is rendered directly into
        # the admin page (no redirect); the proof is the database row.
        resp = wclient.post(APP_URL + invite_action,
                            data={"note": "sim-web-invite", "csrf": invite_csrf},
                            headers=cookie, follow_redirects=False)
        n_after = sim.sqlval("SELECT count(*) AS v FROM invites", ())
        rec.check(G15, "invite created via the web form",
                  resp.status_code == 200 and n_after == n_before + 1,
                  f"status={resp.status_code} invites {n_before} -> {n_after}")
        # Logout invalidates the session: the delete-cookie response empties
        # the client jar, so the admin page must redirect again (no manual
        # cookie header here — resending the old token would bypass logout).
        resp = wclient.post(APP_URL + "/ui/logout", data={"csrf": invite_csrf},
                            headers=cookie, follow_redirects=False)
        rec.check(G15, "logout accepted", resp.status_code in (200, 303),
                  f"status={resp.status_code}")
        resp = wclient.get(APP_URL + "/ui/admin", follow_redirects=False)
        rec.check(G15, "session invalid after logout", resp.status_code == 303,
                  f"status={resp.status_code}")
    finally:
        wclient.close()


# ---------------------------------------------------------------------------
# Group 16: rate limits
# ---------------------------------------------------------------------------

G16 = "16 rate limits"


def g16_rate_limits(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    sim.reset_limits()
    # Registration burst: bogus invites burn the per-IP quota, then 429.
    hit = False
    body: dict = {}
    attempts = 0
    for i in range(200):
        attempts += 1
        resp = sim.request("POST", "/v1/register", json={
            "invite": "bogus-code", "name": f"Burst{i}", "tier": "easy",
            "save_uid": f"burst-save-{i}", "game_version": "1", "mod_version": "1"})
        if resp.status_code == 429:
            hit = True
            body = sim.json_of(resp)
            break
    rec.check(G16, "registration burst -> 429 too_many_requests",
              hit and body.get("error") == "too_many_requests",
              f"attempts={attempts} body={body}")
    # Web login brute force -> 429 as well. The login POST requires the csrf
    # token issued by the login page, otherwise it is rejected with 403
    # before the rate limiter ever sees the attempt.
    wclient = httpx.Client(timeout=15.0)
    hit2 = False
    last_status = None
    try:
        resp = wclient.get(APP_URL + "/ui/login")
        m = re.search(r"<input\b[^>]*name=[\"']csrf[\"'][^>]*value=[\"']([^\"']*)[\"']",
                      resp.text)
        csrf = m.group(1) if m else ""
        for i in range(40):
            resp = wclient.post(APP_URL + "/ui/login",
                                data={"password": f"wrong-password-{i}", "csrf": csrf},
                                follow_redirects=False)
            last_status = resp.status_code
            if resp.status_code == 429:
                hit2 = True
                break
    finally:
        wclient.close()
    rec.check(G16, "login brute force -> 429 too_many_logins", hit2,
              f"last_status={last_status}")
    # reset_limits restores normal service.
    sim.reset_limits()
    resp = sim.request("POST", "/v1/register", json={
        "invite": "bogus-code", "name": "AfterReset", "tier": "easy",
        "save_uid": "after-reset", "game_version": "1", "mod_version": "1"})
    body = sim.json_of(resp)
    rec.check(G16, "reset_limits clears the limiter",
              resp.status_code == 404 and body.get("error") == "invite_invalid",
              f"status={resp.status_code} body={body} (404 invite_invalid proves reset)")
    sim.reset_limits()  # leave a clean state for later groups


# ---------------------------------------------------------------------------
# Group 17: audit & ledger invariants
# ---------------------------------------------------------------------------

G17 = "17 audit & ledger invariants"


def g17_audit(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    # Drain every live server first (R is archived by now and has nothing).
    # Soft checks instead of silence (review N4): a transport failure or a
    # non-200 answer here means a command would never deliver.
    for name in ("A", "B", "H", "P", "D"):
        try:
            resp = agents[name].heartbeat()
        except Exception as exc:  # noqa: BLE001
            rec.check(G17, f"drain: {name} heartbeat", False, str(exc))
            continue
        if resp.status_code != 200:
            rec.check(G17, f"drain: {name} heartbeat", False,
                      f"status={resp.status_code} body={sim.json_of(resp)}")
    audit = sim.get_audit()
    rec.check(G17, "/admin/audit reports ok", audit.get("ok") is True,
              f"audit={audit}")
    rec.check(G17, "ledger_sum_c == 0", audit.get("ledger_sum_c") == 0,
              f"ledger_sum_c={audit.get('ledger_sum_c')}")
    rec.check(G17, "escrow_c == 0", audit.get("escrow_c") == 0,
              f"escrow_c={audit.get('escrow_c')}")
    rec.check(G17, "unbalanced_postings == 0",
              audit.get("unbalanced_postings") == 0,
              f"unbalanced_postings={audit.get('unbalanced_postings')}")
    rec.check(G17, "lot_mismatches empty", audit.get("lot_mismatches") == [],
              f"lot_mismatches={audit.get('lot_mismatches')}")
    # Group 18's refused-then-compensated credit must still be visible to the
    # audit (it runs before this group; on a re-run its state persists).
    rec.check(G17, "audit counts the compensated credit commands",
              (audit.get("failed_credit_commands") or 0) >= 1,
              f"failed_credit_commands={audit.get('failed_credit_commands')}")
    # Direct database invariants (read-only).
    total = sim.sqlval("SELECT COALESCE(SUM(amount_c), 0) AS v FROM ledger", ())
    rec.check(G17, "DB: ledger sum == 0", total == 0, f"sum={total}")
    bad = sim.sql("SELECT txn_id, SUM(amount_c) AS v FROM ledger"
                  " GROUP BY txn_id HAVING SUM(amount_c) <> 0")
    rec.check(G17, "DB: every posting (txn) sums to zero", bad == [], f"bad={bad}")
    bad = sim.sql("SELECT id FROM lots"
                  " WHERE qty_total <> qty_available + qty_reserved + qty_sold + qty_returned")
    rec.check(G17, "DB: lot counters consistent", bad == [], f"bad={bad}")
    n = sim.sqlval("SELECT count(*) AS v FROM processed_ops", ())
    rec.check(G17, "DB: processed_ops recorded", n > 0, f"count={n}")
    bad = sim.sql("SELECT id, status FROM commands"
                  " WHERE status NOT IN ('pending','sent','acked','failed','expired','cancelled')")
    rec.check(G17, "DB: command statuses valid", bad == [], f"bad={bad}")
    bad = sim.sql("SELECT farm_id, sku FROM pickups WHERE qty < 0")
    rec.check(G17, "DB: no negative pickup quantities", bad == [], f"bad={bad}")
    servers = sim.get_servers()
    # Compare against the known fixture names instead of a bare count: a
    # stray leftover from an earlier run must not satisfy the check by
    # accident (review nit).
    expected_names = {"SimA", "SimB", "SimH", "SimT", "SimR", "SimD",
                      "SimPending", "SimFee"}
    names = {s.get("name") for s in servers}
    rec.check(G17, "admin servers list contains every fixture server",
              expected_names <= names,
              f"missing={sorted(expected_names - names)} count={len(servers)}")


# ---------------------------------------------------------------------------
# Group 18: refused credit -- bounded retry, then compensation
# ---------------------------------------------------------------------------

G18 = "18 refused credit: retry & compensation"

# logic.py keeps the credit retry budget as a module constant (not a runtime
# setting); the sim assumes the documented default and mirrors it here.
MAX_CREDIT_ATTEMPTS = 10
# config.py default of CMD_RETRY_S. The sim cannot read the app's env; the
# polling in the retry loop below absorbs a deployment that configured a
# larger value (the wait is computed from the command's own sent_at).
CMD_RETRY_S = 30


def _wait_for_credit_redelivery(sim: Sim, command_id: int) -> None:
    """Sleep until a stale 'sent' credit becomes eligible for re-delivery.

    There is no admin API to age a command's ``sent_at`` (``age_server``
    only moves ``last_heartbeat``) and the sweep's ``shift_seconds`` moves
    only that one sweep's view of time, never the heartbeat's, so real time
    is the only black-box lever: ``fetch_commands`` re-offers a ``sent``
    command once ``sent_at`` is older than ``ENV.cmd_retry_s``. The remaining
    wait is computed from ``sent_at`` via read-only SQL and slept out.
    """
    wait_s = sim.sqlval(
        "SELECT GREATEST(0.0, EXTRACT(EPOCH FROM"
        " (sent_at + make_interval(secs => %s) - now())) AS v"
        " FROM commands WHERE id = %s",
        (CMD_RETRY_S, command_id), default=0.0)
    if wait_s is not None and float(wait_s) > 0:
        time.sleep(float(wait_s) + 1.0)


def g18_refused_credit(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    A, B = agents["A"], agents["B"]
    drain_all(sim, agents, G18, skip=frozenset({"R"}))
    fee_bps = sim.get_settings()["fee_bps"]
    # (a) An ordinary completed order, so a payout credit exists -- the same
    # shape groups 3, 7 and 10 use. The price is clamped into the live
    # corridor so the export stays valid even when earlier deals (or an
    # earlier run) narrowed it.
    cat = {c["sku"]: c for c in B.market().get("catalog", [])}
    w = cat["wheat"]
    price_c = min(max(w["ref_price_c"], w["min_price_c"]), w["max_price_c"])
    res = A.export(1, "wheat", 1000, price_c)
    rec.check(G18, "export 1000 wheat inside the corridor",
              res.get("ok") is True and res.get("lot_id"), f"result={res}")
    if not res.get("lot_id"):
        return
    lot_id = res["lot_id"]
    total_c = 1000 * price_c
    resp = B.order(1, lot_id, 1000)
    body = sim.json_of(resp)
    order_id = body.get("order_id")
    rec.check(G18, "buyer order accepted",
              resp.status_code == 200 and order_id is not None,
              f"status={resp.status_code} body={body}")
    if not order_id:
        return
    # The buyer acks the debit, the order completes and the payout credit
    # becomes pending for the seller. The credit is the net of the fee
    # (floor division, same as logic.py).
    B.heartbeat()
    row = sim.sql1("SELECT status FROM orders WHERE id = %s", (order_id,))
    rec.check(G18, "order completed after the debit ack",
              row is not None and row["status"] == "completed", f"row={row}")
    net_c = total_c - total_c * fee_bps // 10000
    cmd = sim.sql1("SELECT id, amount_c, status, attempts FROM commands"
                   " WHERE order_id = %s AND kind = 'credit'", (order_id,))
    rec.check(G18, "payout credit pending with the net amount",
              cmd is not None and cmd["status"] == "pending"
              and cmd["amount_c"] == net_c and cmd["attempts"] == 0,
              f"row={cmd} net={net_c}")
    if cmd is None or cmd["status"] != "pending":
        return
    credit_id = cmd["id"]
    # (b) Refuse every delivery of the credit. The override persists across
    # redeliveries (see _process_commands), so each re-offered delivery is
    # acked ok=false and the money never arrives: the seller balance must not
    # move while the server keeps retrying.
    A.overrides[credit_id] = "fail"
    bal_before = A.balance_c
    for attempt in range(1, MAX_CREDIT_ATTEMPTS + 1):
        if attempt > 1:
            _wait_for_credit_redelivery(sim, credit_id)
        got = []
        # Poll until the command is actually re-offered: the wait computed
        # above should make the very next heartbeat deliver, and the polling
        # also absorbs a deployment whose CMD_RETRY_S is larger than assumed.
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            hb = A.heartbeat()
            got = [c for c in (sim.json_of(hb).get("commands") or [])
                   if c.get("command_id") == credit_id]
            if got:
                break
            time.sleep(2.0)
        rec.check(G18, f"attempt {attempt}: credit re-offered",
                  bool(got) and got[0].get("attempt") == attempt,
                  f"delivered={got}")
        if not got:
            return  # without a delivery there is nothing left to assert
        row = sim.sql1("SELECT status, ok, attempts FROM commands WHERE id = %s",
                       (credit_id,))
        rec.check(G18, f"attempt {attempt}: still 'sent', ok=false",
                  row is not None and row["status"] == "sent"
                  and row["ok"] is False and row["attempts"] == attempt,
                  f"row={row}")
    rec.check(G18, "seller balance unchanged while refusing",
              A.balance_c == bal_before,
              f"balance={A.balance_c} before={bal_before}")
    # (c) The refusal at the last attempt compensates the credit: the command
    # becomes 'failed' and the ledger gains a zero-sum sink.
    row = sim.sql1("SELECT status, ok FROM commands WHERE id = %s", (credit_id,))
    rec.check(G18, "10th refusal -> command 'failed'",
              row is not None and row["status"] == "failed" and row["ok"] is False,
              f"row={row}")
    sink = sim.sql("SELECT account, amount_c FROM ledger"
                   " WHERE order_id = %s AND kind = 'sink_archived'"
                   " ORDER BY account", (order_id,))
    farm_account = f"farm:{A.farm_ids[1]}"
    rec.check(G18, "zero-sum sink posted for the compensated credit",
              len(sink) == 2
              and {r["account"] for r in sink} == {farm_account, "treasury"}
              and sum(r["amount_c"] for r in sink) == 0
              and next(r["amount_c"] for r in sink
                       if r["account"] == "treasury") == net_c,
              f"sink={sink} net={net_c}")
    audit = sim.get_audit()
    rec.check(G18, "audit still holds after compensation",
              audit.get("ok") is True and audit.get("ledger_sum_c") == 0
              and audit.get("unbalanced_postings") == 0,
              f"audit={audit}")
    rec.check(G18, "audit counts the failed credit",
              (audit.get("failed_credit_commands") or 0) >= 1,
              f"failed_credit_commands={audit.get('failed_credit_commands')}")
    # Once compensated nothing is delivered again.
    hb = A.heartbeat()
    got = [c for c in (sim.json_of(hb).get("commands") or [])
           if c.get("order_id") == order_id]
    rec.check(G18, "no command delivered after compensation", got == [],
              f"cmds={got}")


# ---------------------------------------------------------------------------
# Group 19: pending-server TTL archival
# ---------------------------------------------------------------------------

G19 = "19 pending server TTL archival"


def g19_pending_ttl(sim: Sim, agents: dict) -> None:
    rec = sim.rec
    # Every fixture server is approved immediately, so the pending-archival
    # branch of the sweep (pending servers older than pending_server_ttl_days)
    # is only reachable with a server that is deliberately left unapproved
    # (review M2). This group runs LAST: its +TTL sweep also archives every
    # active server, which no later group may depend on.
    ttl_days = sim.get_settings()["pending_server_ttl_days"]
    p = SimAgent(sim, "PendTTL", "easy")
    code = sim.create_invite("sim-pending-ttl")
    p.register(code)  # registered but never approved -> stays 'pending'
    rec.check(G19, "server registered",
              p.server_id is not None and bool(p.key), f"server_id={p.server_id}")
    if not (p.server_id and p.key):
        return
    row = sim.sql1("SELECT status FROM servers WHERE id = %s", (uid(p.server_id),))
    rec.check(G19, "pending before the sweep",
              row is not None and row["status"] == "pending", f"row={row}")
    # Age the pending server past the TTL: the sweep's shift moves the
    # maintenance clock and pending archival compares created_at against it.
    counts = sim.sweep(shift_seconds=ttl_days * DAY_S)
    rec.check(G19, "sweep reports archived servers",
              counts.get("servers_archived", 0) >= 1, f"counts={counts}")
    row = sim.sql1("SELECT status, key_hash FROM servers WHERE id = %s",
                   (uid(p.server_id),))
    rec.check(G19, "archived with the key revoked",
              row is not None and row["status"] == "archived"
              and row["key_hash"] is None,
              f"row={row}")
    # The revoked key must not work any more: archived servers have no key
    # hash, so authentication fails closed (same observation as group 11).
    resp = sim.request("POST", "/v1/heartbeat", key=p.key, json={
        "tier": "easy", "save_uid": p.save_uid, "op_counter": 1,
        "game_version": "1", "mod_version": "1", "farms": []})
    body = sim.json_of(resp)
    rec.check(G19, "heartbeat with the old key -> 401 invalid_key",
              resp.status_code == 401 and body.get("error") == "invalid_key",
              f"status={resp.status_code} body={body}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

GROUPS = [
    (G01, g01_registration),
    (G02, g02_tier_and_rollback),
    (G03, g03_partial_purchase),
    (G04, g04_race),
    (G05, g05_no_ack),
    (G06, g06_idempotency),
    (G07, g07_seller_offline),
    (G08, g08_tier_isolation),
    (G09, g09_export_rejections),
    (G10, g10_who_can_buy),
    (G11, g11_inactive_archived),
    (G12, g12_placement_fee),
    (G13, g13_price_index),
    (G14, g14_price_reports),
    (G15, g15_web),
    (G16, g16_rate_limits),
    # 18 runs before 17 on purpose: 17 audits the ledger state 18 creates.
    # 19 stays last: its +TTL sweep archives every server (review M2), which
    # no later group may depend on.
    (G18, g18_refused_credit),
    (G17, g17_audit),
    (G19, g19_pending_ttl),
]


def main() -> int:
    rec = Recorder()
    sim = Sim(rec)
    try:
        wait_for_ready(sim)
        preflight(sim)
        agents = setup_agents(sim)
        for name, fn in GROUPS:
            try:
                fn(sim, agents)
            except Fatal:
                raise
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                rec.check(name, "group completed without internal error", False,
                          "unexpected exception, see the traceback above")
        return rec.summary()
    except Fatal as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 2
    finally:
        sim.close()


if __name__ == "__main__":
    sys.exit(main())