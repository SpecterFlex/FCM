#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CrossMarket agent.

Bridge between the FS25 CrossMarket Lua mod (file-based XML protocol) and
the CrossMarket VPS HTTPS API.  Single file, Python 3.9+ standard library
only.  See CrossMarket-SPEC.md sections 9 (file protocol) and 10 (agent).

Exchange files (inside <mod_dir>, spec 9.1):
  outbox.xml   written by the mod   (game state, events, acks)
  inbox.xml    written by the agent (status, commands, results, ackConfirmed)
  market.xml   written by the agent (catalog, lots, pickups)

Behaviour summary (spec 10.4):
  1. read outbox.xml; if missing / unparseable / older than
     game_timeout_seconds the game is not running -> do nothing (logged once).
  2. no key yet -> POST /v1/register with the invite (pauses when the invite
     is missing or rejected); success stores server_id + key in
     agent_state.json and sets status "pending".
  3. heartbeat every heartbeat_seconds; on "active" send pending events
     (batches <= 100) and orders (one by one); always send acks and clean
     state; refresh market.xml on the market_seconds timer while active.
  4. write inbox.xml when its content changed, then save the state.

All persistence is atomic (tempfile + os.replace) and idempotent: repeating
any step is safe, commands are never lost, and a crash at any point is
recoverable (spec principle 5).
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import logging
import logging.handlers
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# Constants (spec 10.3 / 9.7 / 8.2)
# --------------------------------------------------------------------------

LOG_MAX_BYTES = 1024 * 1024      # agent.log rotates at 1 MB
LOG_BACKUP_COUNT = 3             # keep 3 backups
EVENT_BATCH_LIMIT = 100          # POST /v1/events carries at most 100 events
ACK_BATCH_LIMIT = 200            # POST /v1/acks carries at most 200 acks

# VPS heartbeat validation bounds (out-of-bounds data -> 422, which would
# otherwise block every heartbeat forever).  The agent trims the payload to
# fit instead of dropping data.
HEARTBEAT_FARMS_MAX = 500        # farms per heartbeat
HEARTBEAT_FARM_NAME_MAX = 60     # farm name length (1..60 chars)
HEARTBEAT_EXPORTS_MAX = 20       # export entries per farm
HEARTBEAT_SKU_MAX = 100          # sku string length
ACK_ERROR_LIMIT = 5              # consecutive ack result="error" before the
                                 # agent stops re-acking that command
REQUEST_TIMEOUT_S = 10

PAUSE_NO_INVITE_S = 30           # spec 10.4 step 2: no invite configured
PAUSE_REGISTER_FAIL_S = 60       # spec 10.4 step 2: any rejection except 429
PAUSE_UNAUTHORIZED_S = 60        # spec 9.7: 401 -> unauthorized + 60 s pause
PAUSE_RATE_LIMIT_S = 30          # spec 9.7: 429 -> 30 s pause

# Error codes meaning "do not create a result, retry later" (spec 9.7).
TRANSIENT_ERROR_CODES = frozenset(
    ("server_not_active", "too_many_requests", "invalid_key", "missing_key",
     "farm_unknown")
)

LOCAL_STATUS_UNREGISTERED = "unregistered"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def atomic_write_text(path: str, text: str) -> None:
    """Write text atomically: temp file in the same dir + os.replace.

    Works on Windows (unlike os.rename over an existing file).
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".cm-tmp-",
                                    suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _int_attr(element: ET.Element, name: str, default: int = 0) -> int:
    raw = element.get(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool_attr(element: ET.Element, name: str, default: bool = False) -> bool:
    raw = element.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def parse_json_body(raw: bytes) -> Dict[str, Any]:
    """Parse a JSON response body; never raises."""
    if not raw:
        return {}
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {"ok": False, "error": "invalid_response", "detail": ""}
    if isinstance(obj, dict):
        return obj
    return {"ok": False, "error": "invalid_response", "detail": ""}


# --------------------------------------------------------------------------
# Config (spec 10.2)
# --------------------------------------------------------------------------

class ConfigError(Exception):
    """Raised when config.ini is missing, unreadable or invalid."""


class Config:
    """Parsed [agent] section of config.ini."""

    def __init__(self, vps_url: str, mod_dir: str, invite: str,
                 server_name: str, poll_seconds: int, heartbeat_seconds: int,
                 market_seconds: int, game_timeout_seconds: int,
                 ca_file: str, insecure: bool, launch_command: str,
                 source_path: Optional[str] = None) -> None:
        self.vps_url = vps_url
        self.mod_dir = mod_dir
        self.invite = invite
        self.server_name = server_name
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.market_seconds = market_seconds
        self.game_timeout_seconds = game_timeout_seconds
        self.ca_file = ca_file
        self.insecure = insecure
        self.launch_command = launch_command
        self.source_path = source_path

    @classmethod
    def load(cls, path: str) -> "Config":
        # Values may contain Windows-style %VAR% references (config.ini.example
        # has mod_dir = %ProgramData%\FS25CrossMarket); disable ConfigParser's
        # %(...) interpolation, expansion is done below with expandvars().
        parser = configparser.ConfigParser(interpolation=None)
        read = parser.read(path, encoding="utf-8")
        if not read:
            raise ConfigError("config file not found: %s" % path)
        if not parser.has_section("agent"):
            raise ConfigError("config file %s has no [agent] section" % path)
        section = parser["agent"]

        def get_str(key: str, default: str = "") -> str:
            try:
                return (section.get(key) or default).strip()
            except Exception:
                return default

        def get_int(key: str, default: int, minimum: int = 1) -> int:
            raw = section.get(key)
            if raw is None or not raw.strip():
                return default
            try:
                value = int(raw.strip())
            except ValueError:
                raise ConfigError(
                    "invalid integer for %r in %s: %r" % (key, path, raw))
            if value < minimum:
                raise ConfigError(
                    "%s must be >= %d in %s: %r" % (key, minimum, path, raw))
            return value

        vps_url = get_str("vps_url")
        mod_dir_raw = get_str("mod_dir")
        if not vps_url:
            raise ConfigError("vps_url is required in the [agent] section")
        if not vps_url.lower().startswith(("http://", "https://")):
            raise ConfigError(
                "vps_url must start with http:// or https://: %r" % vps_url)
        if not mod_dir_raw:
            raise ConfigError("mod_dir is required in the [agent] section")
        # %VAR% (and $VAR) style variables are expanded (spec 10.2).
        mod_dir = os.path.expandvars(mod_dir_raw)
        # An unset variable is left verbatim by expandvars (which expands
        # %VAR% on Windows but $VAR/${VAR} on POSIX): without a hint the
        # agent would idle as if the game were closed. Warn once, non-fatal.
        unresolved = sorted(set(re.findall(
            r"%[A-Za-z_]\w*%|\$\{?[A-Za-z_]\w*\}?", mod_dir)))
        if unresolved:
            logging.getLogger("crossmarket.agent").warning(
                "mod_dir references unset environment variable(s): %s "
                "(path left unresolved: %s)",
                ", ".join(unresolved), mod_dir)
        # ca_file is another path that may contain %VAR% references; expand
        # it the same way before it reaches ssl.load_verify_locations().
        ca_file = os.path.expandvars(get_str("ca_file"))

        try:
            insecure = section.getboolean("insecure", fallback=False)
        except ValueError:
            raise ConfigError("insecure must be a boolean in %s" % path)

        config = cls(
            vps_url=vps_url,
            mod_dir=mod_dir,
            invite=get_str("invite"),
            server_name=get_str("server_name", "FS25 server"),
            poll_seconds=get_int("poll_seconds", 2),
            heartbeat_seconds=get_int("heartbeat_seconds", 5),
            market_seconds=get_int("market_seconds", 5),
            game_timeout_seconds=get_int("game_timeout_seconds", 30),
            ca_file=ca_file,
            insecure=insecure,
            launch_command=get_str("launch_command"),
            source_path=os.path.abspath(path),
        )
        return config


# --------------------------------------------------------------------------
# Persisted state (spec 10.3)
# --------------------------------------------------------------------------

class State:
    """agent_state.json contents (spec 10.3).

    Holds server_id, key (plaintext on purpose), status, reason,
    commands (id -> description), results (opId -> result), confirmed
    (list of command ids) plus market bookkeeping.  Atomic writes.
    """

    def __init__(self, path: str, logger: Optional[logging.Logger] = None) -> None:
        self.path = path
        self.logger = logger
        self.server_id: Optional[str] = None
        self.key: Optional[str] = None
        self.status: str = LOCAL_STATUS_UNREGISTERED
        self.reason: str = ""
        self.commands: Dict[str, Dict[str, Any]] = {}
        self.results: Dict[str, Dict[str, Any]] = {}
        self.confirmed: List[str] = []
        self.market_hash: Optional[str] = None
        self.market_write_counter: int = 0
        self.market_written_second: str = ""
        self.dirty: bool = False

    # -- persistence -------------------------------------------------------

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (ValueError, OSError) as exc:
            # Corrupted state must not brick the agent: quarantine it and
            # start fresh (the invite flow then registers again).
            corrupt_path = self.path + ".corrupt"
            try:
                if os.path.exists(self.path):
                    os.replace(self.path, corrupt_path)
                if self.logger:
                    self.logger.error(
                        "state file is unreadable (%s); moved to %s",
                        exc, corrupt_path)
            except OSError:
                pass
            return
        if not isinstance(data, dict):
            return
        self.server_id = data.get("server_id") or None
        self.key = data.get("key") or None
        self.status = data.get("status") or LOCAL_STATUS_UNREGISTERED
        self.reason = data.get("reason") or ""
        commands = data.get("commands")
        if isinstance(commands, dict):
            self.commands = {str(k): v for k, v in commands.items()
                             if isinstance(v, dict)}
        results = data.get("results")
        if isinstance(results, dict):
            self.results = {str(k): v for k, v in results.items()
                            if isinstance(v, dict)}
        confirmed = data.get("confirmed")
        if isinstance(confirmed, list):
            self.confirmed = [str(c) for c in confirmed]
        self.market_hash = data.get("market_hash") or None
        try:
            self.market_write_counter = int(data.get("market_write_counter", 0))
        except (TypeError, ValueError):
            self.market_write_counter = 0
        self.market_written_second = data.get("market_written_second") or ""
        self.dirty = False

    def save(self) -> None:
        data = {
            "server_id": self.server_id,
            "key": self.key,
            "status": self.status,
            "reason": self.reason,
            "commands": self.commands,
            "results": self.results,
            "confirmed": self.confirmed,
            "market_hash": self.market_hash,
            "market_write_counter": self.market_write_counter,
            "market_written_second": self.market_written_second,
        }
        atomic_write_text(self.path, json.dumps(data, ensure_ascii=False,
                                                indent=1))
        self.dirty = False

    # -- helpers -----------------------------------------------------------

    def has_credentials(self) -> bool:
        return bool(self.server_id and self.key)

    def mark_dirty(self) -> None:
        self.dirty = True


# --------------------------------------------------------------------------
# VPS HTTP client (spec 8.2 / 9.7)
# --------------------------------------------------------------------------

class VpsNetworkError(Exception):
    """Network-level failure (DNS, refused, timeout, TLS). Transient."""


class VpsClient:
    """Minimal JSON client for the VPS agent API.

    The stored key is used verbatim as the bearer token (the VPS issues it
    in the "server_id.secret" form, spec 5.1), so the header is exactly
    "Authorization: Bearer <server_id>.<secret>".
    """

    def __init__(self, base_url: str, ca_file: str = "",
                 insecure: bool = False) -> None:
        self.base_url = base_url.rstrip("/")
        self.ca_file = ca_file
        self.insecure = insecure
        self.credentials: Optional[Tuple[str, str]] = None

    def _ssl_context(self) -> Optional[ssl.SSLContext]:
        if not self.base_url.startswith("https://"):
            return None
        context = ssl.create_default_context()
        if self.insecure:
            # Spec-sanctioned for quick local-network testing only.
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        elif self.ca_file:
            try:
                context.load_verify_locations(cafile=self.ca_file)
            except (ssl.SSLError, OSError) as exc:
                raise VpsNetworkError(
                    "cannot load ca_file %s: %s" % (self.ca_file, exc))
        return context

    def request(self, method: str, path: str,
                body: Optional[Dict[str, Any]] = None
                ) -> Tuple[int, Dict[str, Any]]:
        """Return (http_status, parsed_body). Raises VpsNetworkError."""
        url = self.base_url + path
        headers = {
            "Accept": "application/json",
            "User-Agent": "CrossMarketAgent/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.credentials is not None:
            _server_id, key = self.credentials
            # The key is stored verbatim as issued: "server_id.secret".
            headers["Authorization"] = "Bearer %s" % key
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        context = self._ssl_context()
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S,
                                        context=context) as response:
                raw = response.read()
                status = response.getcode() or 200
                return status, parse_json_body(raw)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            return exc.code, parse_json_body(raw)
        except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
            raise VpsNetworkError("%s %s: %s" % (method, path, exc))

    # -- typed endpoints ----------------------------------------------------

    def register(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/v1/register", payload)

    def heartbeat(self, payload: Dict[str, Any]
                  ) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/v1/heartbeat", payload)

    def post_events(self, payload: Dict[str, Any]
                    ) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/v1/events", payload)

    def post_orders(self, payload: Dict[str, Any]
                    ) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/v1/orders", payload)

    def post_acks(self, payload: Dict[str, Any]
                  ) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/v1/acks", payload)

    def get_market(self) -> Tuple[int, Dict[str, Any]]:
        return self.request("GET", "/v1/market")


# --------------------------------------------------------------------------
# XML building helpers (spec 9.4 / 9.5)
# --------------------------------------------------------------------------

def _serialize_xml(root: ET.Element) -> str:
    return ET.tostring(root, encoding="unicode") + "\n"


def build_inbox_xml(status: str, reason: str,
                    commands: List[Dict[str, Any]],
                    results: List[Dict[str, Any]],
                    confirmed: List[str]) -> str:
    """Render inbox.xml (spec 9.4).  Empty result attributes are omitted."""
    root = ET.Element("inbox", {"version": "1", "status": status,
                                "reason": reason or ""})
    commands_el = ET.SubElement(root, "commands")
    for command in sorted(commands,
                          key=lambda c: _int_attr_key(c.get("command_id"))):
        order_id = command.get("order_id")
        lot_id = command.get("lot_id")
        ET.SubElement(commands_el, "command", {
            "id": str(command.get("command_id", "")),
            "type": str(command.get("type", "")),
            "farmId": str(command.get("game_farm_id", "")),
            "amountC": str(command.get("amount_c", "")),
            "orderId": "" if order_id is None else str(order_id),
            "lotId": "" if lot_id is None else str(lot_id),
            "memo": str(command.get("memo", "") or ""),
        })
    results_el = ET.SubElement(root, "results")
    for result in results:
        attrs = {
            "opId": str(result.get("op_id", "")),
            "ok": "true" if result.get("ok") else "false",
        }
        if result.get("error"):
            attrs["error"] = str(result["error"])
        if result.get("lot_id") is not None:
            attrs["lotId"] = str(result["lot_id"])
        if result.get("order_id") is not None:
            attrs["orderId"] = str(result["order_id"])
        if result.get("pending_fee_c") is not None:
            attrs["pendingFeeC"] = str(result["pending_fee_c"])
        if result.get("returned_to_pickup") is not None:
            attrs["returnedToPickup"] = str(result["returned_to_pickup"])
        if result.get("left") is not None:
            attrs["left"] = str(result["left"])
        if result.get("accepted") is not None:
            attrs["accepted"] = str(result["accepted"])
        if result.get("duplicate"):
            attrs["duplicate"] = "true"
        ET.SubElement(results_el, "result", attrs)
    ack_confirmed_el = ET.SubElement(root, "ackConfirmed")
    for command_id in confirmed:
        ET.SubElement(ack_confirmed_el, "ack", {"commandId": str(command_id)})
    return _serialize_xml(root)


def _int_attr_key(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def build_market_xml(market: Dict[str, Any], written_at: str) -> str:
    """Render market.xml (spec 9.5).  Data comes from GET /v1/market 1:1."""
    root = ET.Element("market", {
        "tier": str(market.get("tier", "")),
        "feeBps": str(market.get("fee_bps", 0)),
        "placementFeeBps": str(market.get("placement_fee_bps", 0)),
        "writtenAt": written_at,
    })
    catalog_el = ET.SubElement(root, "catalog")
    for crop in market.get("catalog") or []:
        index_price = crop.get("index_price_c")
        ET.SubElement(catalog_el, "crop", {
            "sku": str(crop.get("sku", "")),
            "unit": str(crop.get("unit", "L")),
            "minLot": str(crop.get("min_lot", 0)),
            "minBuy": str(crop.get("min_buy", 0)),
            "minPriceC": str(crop.get("min_price_c", 0)),
            "maxPriceC": str(crop.get("max_price_c", 0)),
            "indexPriceC": "" if index_price is None else str(index_price),
        })
    lots_el = ET.SubElement(root, "lots")
    for lot in market.get("lots") or []:
        ET.SubElement(lots_el, "lot", {
            "id": str(lot.get("lot_id", "")),
            "sku": str(lot.get("sku", "")),
            "priceC": str(lot.get("price_c", 0)),
            "qty": str(lot.get("qty_available", 0)),
            "farm": str(lot.get("seller_farm", "")),
            "online": "true" if lot.get("seller_online") else "false",
        })
    pickups_el = ET.SubElement(root, "pickups")
    for pickup in market.get("pickups") or []:
        ET.SubElement(pickups_el, "pickup", {
            "farmId": str(pickup.get("game_farm_id", "")),
            "sku": str(pickup.get("sku", "")),
            "qty": str(pickup.get("qty", 0)),
        })
    return _serialize_xml(root)


def make_written_at(timestamp: float, counter: int) -> str:
    """writtenAt format YYYY-MM-DDTHH:MM:SS-N (spec 9.5)."""
    stamp = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%dT%H:%M:%S")
    return "%s-%d" % (stamp, counter)


# --------------------------------------------------------------------------
# Event validation / payload shaping (spec 9.3, 9.7, 10.5)
# --------------------------------------------------------------------------

def validate_event_local(event: Dict[str, Any]) -> Optional[str]:
    """Return a reason string when the VPS would certainly reject the event
    at validation (zero quantity and the like); None when it may be sent.
    Such events get an immediate invalid_event result (spec 9.7)."""
    event_type = event.get("type", "")
    farm_id = int(event.get("game_farm_id", 0) or 0)
    if event_type == "export":
        if farm_id <= 0 or not event.get("sku") or \
                int(event.get("qty", 0) or 0) <= 0 or \
                int(event.get("price_c", 0) or 0) <= 0:
            return "bad fields"
    elif event_type == "pickup":
        if farm_id <= 0 or not event.get("sku") or \
                int(event.get("qty", 0) or 0) <= 0:
            return "bad fields"
    elif event_type == "cancel_lot":
        if farm_id <= 0 or int(event.get("lot_id", 0) or 0) <= 0:
            return "bad fields"
    elif event_type == "prices":
        valid = 0
        for p in event.get("prices") or []:
            if not p.get("sku"):
                continue
            try:
                price_c = int(p.get("price_c", 0) or 0)
            except (TypeError, ValueError):
                continue
            if price_c > 0:  # the VPS rejects price_c <= 0 entries (422)
                valid += 1
        if valid == 0:
            return "no prices"
    elif event_type == "order":
        if farm_id <= 0 or int(event.get("lot_id", 0) or 0) <= 0 or \
                int(event.get("qty", 0) or 0) <= 0:
            return "bad fields"
    else:
        return "unknown event type"
    return None


def event_payload(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Build the /v1/events body for one event.

    Only fields meaningful for the type are sent: the mod writes zeros into
    unused numeric fields and the agent must not forward them, otherwise
    VPS validation would reject the whole batch (spec 9.3).
    """
    event_type = event.get("type", "")
    if event_type == "export":
        return {
            "op_id": event["op_id"], "type": "export",
            "game_farm_id": int(event.get("game_farm_id", 0)),
            "sku": event.get("sku", ""), "qty": int(event.get("qty", 0)),
            "price_c": int(event.get("price_c", 0)),
        }
    if event_type == "pickup":
        return {
            "op_id": event["op_id"], "type": "pickup",
            "game_farm_id": int(event.get("game_farm_id", 0)),
            "sku": event.get("sku", ""), "qty": int(event.get("qty", 0)),
        }
    if event_type == "cancel_lot":
        return {
            "op_id": event["op_id"], "type": "cancel_lot",
            "game_farm_id": int(event.get("game_farm_id", 0)),
            "lot_id": int(event.get("lot_id", 0)),
        }
    if event_type == "prices":
        # review m3: drop entries the VPS would reject (price_c <= 0 or
        # unparseable) so one bad price cannot 422 the whole hourly event;
        # valid entries keep flowing.
        prices = []
        for p in event.get("prices") or []:
            sku = p.get("sku", "")
            if not sku:
                continue
            try:
                price_c = int(p.get("price_c", 0))
            except (TypeError, ValueError):
                continue
            if price_c <= 0:
                continue
            prices.append({"sku": sku, "price_c": price_c})
        return {
            "op_id": event["op_id"], "type": "prices",
            "prices": prices,
        }
    return None  # orders go to /v1/orders separately


def order_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    """Build the /v1/orders body for one order event."""
    return {
        "op_id": event["op_id"],
        "game_farm_id": int(event.get("game_farm_id", 0)),
        "lot_id": int(event.get("lot_id", 0)),
        "qty": int(event.get("qty", 0)),
    }


# --------------------------------------------------------------------------
# File bridge (spec 9)
# --------------------------------------------------------------------------

class FileBridge:
    """Reads/writes the XML exchange files inside mod_dir."""

    def __init__(self, mod_dir: str, game_timeout_seconds: int = 30) -> None:
        self.mod_dir = mod_dir
        self.game_timeout = game_timeout_seconds
        self.outbox_path = os.path.join(mod_dir, "outbox.xml")
        self.inbox_path = os.path.join(mod_dir, "inbox.xml")
        self.market_path = os.path.join(mod_dir, "market.xml")

    def read_outbox(self, now: float
                    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Parse outbox.xml.

        Returns (data, None) on success or (None, reason) where reason is
        "missing", "stale" or "unparseable" (used for one-shot logging).
        """
        try:
            stat = os.stat(self.outbox_path)
        except OSError:
            return None, "missing"
        if now - stat.st_mtime > self.game_timeout:
            return None, "stale"
        try:
            tree = ET.parse(self.outbox_path)
        except ET.ParseError:
            return None, "unparseable"
        except OSError:
            return None, "unreadable"
        root = tree.getroot()
        if root.tag != "outbox":
            return None, "unparseable"
        data: Dict[str, Any] = {
            "save_uid": root.get("saveUid", ""),
            "tier": root.get("tier", ""),
            "op_counter": _int_attr(root, "opCounter", 0),
            "game_version": root.get("gameVersion", ""),
            "mod_version": root.get("modVersion", ""),
            "farms": [],
            "events": [],
            "acks": [],
        }
        for farms_el in root.findall("farms"):
            for farm_el in farms_el.findall("farm"):
                exports = [part.strip() for part in
                           (farm_el.get("exports") or "").split(",")
                           if part.strip()]
                data["farms"].append({
                    "game_farm_id": _int_attr(farm_el, "id", 0),
                    "name": farm_el.get("name", ""),
                    "exports": exports,
                })
        for events_el in root.findall("events"):
            for event_el in events_el.findall("event"):
                prices = []
                for price_el in event_el.findall("price"):
                    prices.append({
                        "sku": price_el.get("sku", ""),
                        "price_c": _int_attr(price_el, "priceC", 0),
                    })
                data["events"].append({
                    "op_id": event_el.get("opId", ""),
                    "type": event_el.get("type", ""),
                    "game_farm_id": _int_attr(event_el, "farmId", 0),
                    "sku": event_el.get("sku", ""),
                    "qty": _int_attr(event_el, "qty", 0),
                    "price_c": _int_attr(event_el, "priceC", 0),
                    "lot_id": _int_attr(event_el, "lotId", 0),
                    "prices": prices,
                })
        for acks_el in root.findall("acks"):
            for ack_el in acks_el.findall("ack"):
                data["acks"].append({
                    "command_id": _int_attr(ack_el, "commandId", 0),
                    "ok": _bool_attr(ack_el, "ok", False),
                    "reason": ack_el.get("reason", ""),
                })
        return data, None

    def write_inbox(self, text: str) -> None:
        atomic_write_text(self.inbox_path, text)

    def write_market(self, text: str) -> None:
        atomic_write_text(self.market_path, text)


# --------------------------------------------------------------------------
# The loop (spec 10.4 - 10.6)
# --------------------------------------------------------------------------

class AgentLoop:
    """Drives one agent tick; importable and testable without the network."""

    def __init__(self, config: Config, state_path: str,
                 logger: Optional[logging.Logger] = None,
                 bridge: Optional[FileBridge] = None,
                 vps: Optional[VpsClient] = None) -> None:
        self.config = config
        self.state = State(state_path, logger=logger)
        self.state.load()
        self.logger = logger if logger is not None else _quiet_logger()
        self.bridge = bridge if bridge is not None else FileBridge(
            config.mod_dir, config.game_timeout_seconds)
        self.vps = vps if vps is not None else VpsClient(
            config.vps_url, ca_file=config.ca_file, insecure=config.insecure)
        self._sync_credentials()
        self.last_heartbeat: float = 0.0
        self.last_market: float = 0.0
        self.next_register_at: float = 0.0
        self.pause_until: float = 0.0
        self._skip_reason: Optional[str] = None
        self._last_network_error: Optional[str] = None
        self._last_outbox: Optional[Dict[str, Any]] = None
        # Once-only warning bookkeeping (trim / op_counter anomalies) and
        # per-command consecutive ack-error counters (spec 10.5 review m2).
        self._trim_warned: set = set()
        self._op_counter_zero_warned = False
        self._ack_error_counts: Dict[str, int] = {}
        self._unknown_command_acks = 0

    # -- wiring -------------------------------------------------------------

    def _sync_credentials(self) -> None:
        if self.state.has_credentials():
            self.vps.credentials = (self.state.server_id or "",
                                    self.state.key or "")
        else:
            self.vps.credentials = None

    # -- pauses -------------------------------------------------------------

    def _set_pause(self, seconds: int, reason: str,
                   now: Optional[float] = None) -> None:
        base = time.time() if now is None else now
        self.pause_until = max(self.pause_until, base + seconds)
        self.logger.warning("%s (pausing %d s)", reason, seconds)

    # -- one tick -----------------------------------------------------------

    def tick(self, now: Optional[float] = None) -> None:
        """Run a single loop iteration.  Never raises (spec 10.6)."""
        if now is None:
            now = time.time()
        if self.pause_until and now < self.pause_until:
            return
        try:
            self._tick_inner(now)
        except Exception as exc:  # noqa: BLE001 - the loop must continue
            self.logger.exception("loop error: %s", exc)
        finally:
            if self.state.dirty:
                self._save_state()

    def _tick_inner(self, now: float) -> None:
        # Step 1: outbox health (spec 10.4.1).
        outbox, skip_reason = self.bridge.read_outbox(now)
        if outbox is None:
            if skip_reason != self._skip_reason:
                if skip_reason == "missing":
                    self.logger.info(
                        "outbox.xml not found; game is not running, skipping")
                elif skip_reason == "stale":
                    self.logger.info(
                        "outbox.xml is older than %d s; game is not running, "
                        "skipping (no heartbeat sent)",
                        self.config.game_timeout_seconds)
                else:
                    self.logger.warning(
                        "outbox.xml cannot be read (%s); skipping",
                        skip_reason)
                self._skip_reason = skip_reason
            return
        if self._skip_reason is not None:
            self.logger.info("outbox.xml is healthy again (%s)",
                             self._skip_reason)
            self._skip_reason = None
        self._last_outbox = outbox

        # Step 2: registration (spec 10.4.2).
        if not self.state.has_credentials():
            if now >= self.next_register_at:
                self._do_register(outbox, now)
            self._write_inbox_if_changed()
            return

        # Step 3: heartbeat, events/orders, acks, cleanup, market.
        heartbeat_result = self._do_heartbeat(outbox, now)
        if heartbeat_result == "unauthorized":
            # Show the mod the unauthorized status, then pause (spec 9.7).
            self._write_inbox_if_changed()
            return
        if heartbeat_result == "paused":
            return
        if heartbeat_result == "error":
            # VPS unreachable or unexpected failure: retry next cycle.
            return

        if self.state.status == "active":
            self._send_events(outbox, now)
            self._send_orders(outbox, now)

        self._send_acks(outbox, now)
        self._cleanup(outbox)

        if self.state.status == "active" and \
                now - self.last_market >= self.config.market_seconds:
            self._update_market(now)

        # Step 4: inbox + state (spec 10.4.4).
        self._write_inbox_if_changed()

    # -- registration -------------------------------------------------------

    def _do_register(self, outbox: Dict[str, Any], now: float) -> None:
        if not self.config.invite:
            self.next_register_at = now + PAUSE_NO_INVITE_S
            self.logger.info(
                "no invite configured; waiting %d s before retrying",
                PAUSE_NO_INVITE_S)
            return
        payload = {
            "invite": self.config.invite,
            "name": self.config.server_name,
            "tier": outbox.get("tier", ""),
            "save_uid": outbox.get("save_uid", ""),
            "game_version": outbox.get("game_version", ""),
            "mod_version": outbox.get("mod_version", ""),
        }
        try:
            status, data = self.vps.register(payload)
        except VpsNetworkError as exc:
            self._log_network_error("register", exc)
            self.next_register_at = now + PAUSE_REGISTER_FAIL_S
            return
        if status == 200:
            server_id = data.get("server_id")
            key = data.get("key")
            if not server_id or not key:
                self.logger.error("register response lacks server_id/key")
                self.next_register_at = now + PAUSE_REGISTER_FAIL_S
                return
            self.state.server_id = str(server_id)
            self.state.key = str(key)
            self.state.status = str(data.get("status") or "pending")
            self.state.reason = ""
            self.state.mark_dirty()
            self._sync_credentials()
            self.logger.info(
                "registered as %s; status %s; waiting for admin approval",
                self.state.server_id, self.state.status)
            return
        # Any rejection except 429 -> 60 s pause; 429 -> 30 s pause.
        error_code = str(data.get("error", "") or "http_%d" % status)
        if status == 429:
            self.next_register_at = now + PAUSE_RATE_LIMIT_S
        else:
            self.next_register_at = now + PAUSE_REGISTER_FAIL_S
        self.logger.warning("registration rejected: HTTP %d %s", status,
                            error_code)

    # -- heartbeat ----------------------------------------------------------

    def _do_heartbeat(self, outbox: Dict[str, Any], now: float,
                      force: bool = False) -> str:
        """Returns "ok", "skipped", "unauthorized", "paused" or "error"."""
        if not force and now - self.last_heartbeat < \
                self.config.heartbeat_seconds:
            return "skipped"
        op_counter = outbox.get("op_counter", 0)
        if op_counter == 0:
            if not self._op_counter_zero_warned:
                # n1: the VPS treats a decreasing op_counter as a save
                # rollback and suspends the server.  Loud, once per
                # occurrence (reset when a positive counter is seen again).
                self.logger.warning(
                    "outbox opCounter reads 0 while credentials exist; the "
                    "VPS may see this as a save rollback and suspend the "
                    "server (check that the mod writes opCounter)")
                self._op_counter_zero_warned = True
        else:
            self._op_counter_zero_warned = False
        # Truncate to the VPS validation bounds (M1): without this, one long
        # farm name / huge export list / oversized save would 422 every
        # heartbeat and silently block all traffic forever.  Trimming (not
        # dropping farms) keeps data flowing; each trim is logged once.
        farms = []
        for farm in outbox.get("farms", []):
            if len(farms) >= HEARTBEAT_FARMS_MAX:
                self._warn_trim_once("farms_cap",
                                     "heartbeat carries at most %d farms; "
                                     "skipping the remaining %d (outbox had "
                                     "more)" % (HEARTBEAT_FARMS_MAX,
                                                len(outbox.get("farms", []))
                                                - HEARTBEAT_FARMS_MAX))
                break
            farm_id = farm.get("game_farm_id")
            name = farm.get("name") or ("farm %s" % farm_id)
            if len(name) > HEARTBEAT_FARM_NAME_MAX:
                self._warn_trim_once(("farm_name", farm_id),
                                     "farm %s name longer than %d chars; "
                                     "truncated" % (farm_id,
                                                    HEARTBEAT_FARM_NAME_MAX))
                name = name[:HEARTBEAT_FARM_NAME_MAX]
            exports = []
            for sku in farm.get("exports", []):
                if len(exports) >= HEARTBEAT_EXPORTS_MAX:
                    self._warn_trim_once(("exports_cap", farm_id),
                                         "farm %s has more than %d exports; "
                                         "keeping the first %d"
                                         % (farm_id, HEARTBEAT_EXPORTS_MAX,
                                            HEARTBEAT_EXPORTS_MAX))
                    break
                if len(sku) > HEARTBEAT_SKU_MAX:
                    self._warn_trim_once(("sku", sku),
                                         "sku longer than %d chars "
                                         "(starts %r, farm %s); truncated"
                                         % (HEARTBEAT_SKU_MAX, sku[:40],
                                            farm_id))
                    sku = sku[:HEARTBEAT_SKU_MAX]
                exports.append(sku)
            farms.append({
                "game_farm_id": farm_id,
                "name": name,
                "exports": exports,
            })
        body = {
            "tier": outbox.get("tier", ""),
            "save_uid": outbox.get("save_uid", ""),
            "op_counter": op_counter,
            "game_version": outbox.get("game_version", ""),
            "mod_version": outbox.get("mod_version", ""),
            "farms": farms,
        }
        try:
            status, data = self.vps.heartbeat(body)
        except VpsNetworkError as exc:
            self._log_network_error("heartbeat", exc)
            self.last_heartbeat = now
            return "error"
        self.last_heartbeat = now
        if status == 401:
            self._handle_unauthorized(data, now)
            return "unauthorized"
        if status == 429:
            self._set_pause(PAUSE_RATE_LIMIT_S, "rate limited (429)", now)
            return "paused"
        if status != 200:
            self.logger.warning("heartbeat failed: HTTP %d %s", status,
                                data.get("error", ""))
            return "error"
        new_status = str(data.get("status") or self.state.status)
        self.state.status = new_status
        self.state.reason = str(data.get("reason") or "")
        self.state.mark_dirty()
        for command in data.get("commands", []) or []:
            self._remember_command(command)
        return "ok"

    def _remember_command(self, command: Dict[str, Any]) -> None:
        """Store a new command; known commands are never overwritten
        (the VPS may re-deliver them after CMD_RETRY_S, spec 6.8/10.5)."""
        raw_id = command.get("command_id")
        if raw_id is None:
            self.logger.warning("heartbeat command without command_id: %r",
                                command)
            return
        command_id = str(raw_id)
        if command_id in self.state.commands or command_id in \
                self.state.confirmed:
            return
        stored = {
            "command_id": raw_id,
            "type": command.get("type", ""),
            "game_farm_id": command.get("game_farm_id"),
            "amount_c": command.get("amount_c"),
            "order_id": command.get("order_id"),
            "lot_id": command.get("lot_id"),
            "memo": command.get("memo", "") or "",
            "attempt": command.get("attempt", 1),
        }
        self.state.commands[command_id] = stored
        self.state.mark_dirty()

    def _handle_unauthorized(self, data: Dict[str, Any],
                             now: Optional[float] = None) -> None:
        self.state.status = "unauthorized"
        self.state.reason = str(data.get("detail") or data.get("error") or
                                "key rejected")
        self.state.mark_dirty()
        self._set_pause(PAUSE_UNAUTHORIZED_S, "key rejected (401)", now)

    # -- events -------------------------------------------------------------

    def _pending_events(self, outbox: Dict[str, Any]
                        ) -> Tuple[List[Dict[str, Any]],
                                   List[Dict[str, Any]]]:
        pending: List[Dict[str, Any]] = []
        invalid: List[Dict[str, Any]] = []
        for event in outbox.get("events", []):
            op_id = event.get("op_id", "")
            if not op_id:
                continue  # events without opId are ignored (spec 10.5)
            if op_id in self.state.results:
                continue  # result already exists: never send twice
            reason = validate_event_local(event)
            if reason is not None:
                invalid.append(event)
                continue
            if event.get("type") == "order":
                continue  # orders are sent one by one via /v1/orders
            pending.append(event)
        return pending, invalid

    def _send_events(self, outbox: Dict[str, Any], now: float) -> None:
        pending, invalid = self._pending_events(outbox)
        # Locally invalid events get an immediate result so the mod does
        # not wait forever (spec 9.7).
        for event in invalid:
            self._create_result(event["op_id"], {
                "op_id": event["op_id"], "ok": False,
                "error": "invalid_event",
            })
        for start in range(0, len(pending), EVENT_BATCH_LIMIT):
            batch = pending[start:start + EVENT_BATCH_LIMIT]
            self._send_event_batch(batch, now)
            if self.pause_until > now or self.state.status == "unauthorized":
                return

    def _send_event_batch(self, batch: List[Dict[str, Any]],
                          now: float) -> None:
        events_payload = [event_payload(event) for event in batch]
        events_payload = [p for p in events_payload if p is not None]
        if not events_payload:
            return
        try:
            status, data = self.vps.post_events({"events": events_payload})
        except VpsNetworkError as exc:
            self._log_network_error("events", exc)
            return
        if status == 401:
            self._handle_unauthorized(data, now)
            return
        if status == 429:
            self._set_pause(PAUSE_RATE_LIMIT_S, "rate limited (429)", now)
            return
        if status == 422:
            # Batch rejected at validation: try the events one by one
            # (spec 9.7).  Stop if a pause (429) or unauthorized kicks in
            # mid-loop, like the batch loop above (review m1).
            for event in batch:
                if self.pause_until > now or self.state.status == "unauthorized":
                    return
                single = event_payload(event)
                if single is None:
                    continue
                try:
                    one_status, one_data = self.vps.post_events(
                        {"events": [single]})
                except VpsNetworkError as exc:
                    self._log_network_error("events", exc)
                    continue
                self._apply_event_response(single, one_status, one_data, now)
            return
        if status != 200:
            error_code = str(data.get("error", ""))
            if error_code in TRANSIENT_ERROR_CODES or status >= 500:
                # Transient: no result is created, retry later (spec 9.7).
                self.logger.warning(
                    "events rejected temporarily: HTTP %d %s", status,
                    error_code)
                if error_code == "farm_unknown":
                    self._force_heartbeat_and_retry(batch, now)
                return
            self.logger.warning("events failed: HTTP %d %s", status,
                                error_code)
            return
        results = data.get("results") or []
        results_by_op: Dict[str, Dict[str, Any]] = {}
        for result in results:
            if isinstance(result, dict) and result.get("op_id"):
                results_by_op[str(result["op_id"])] = result
        need_heartbeat = False
        for event in batch:
            op_id = str(event.get("op_id", ""))
            result = results_by_op.get(op_id)
            if result is None:
                # No result for this op_id: treat as transient, retry later.
                continue
            self._apply_event_result(event, result, now)
            if not result.get("ok") and \
                    str(result.get("error", "")) == "farm_unknown":
                need_heartbeat = True
        if need_heartbeat:
            self._force_heartbeat_and_retry(batch, now)

    def _apply_event_response(self, event: Dict[str, Any], status: int,
                              data: Dict[str, Any], now: float) -> None:
        """Handle a single-event /v1/events response (422 fallback path)."""
        if status == 401:
            self._handle_unauthorized(data, now)
            return
        if status == 429:
            self._set_pause(PAUSE_RATE_LIMIT_S, "rate limited (429)", now)
            return
        op_id = str(event.get("op_id", ""))
        if status == 200:
            results = data.get("results") or []
            for result in results:
                if isinstance(result, dict) and \
                        str(result.get("op_id", "")) == op_id:
                    self._apply_event_result(event, result, now)
                    return
            return
        if status == 422:
            self._create_result(op_id, {"op_id": op_id, "ok": False,
                                        "error": "invalid_event"})
            return
        error_code = str(data.get("error", ""))
        if error_code in TRANSIENT_ERROR_CODES or status >= 500:
            if error_code == "farm_unknown":
                self._force_heartbeat_and_retry([event], now)
            return
        if status in (404, 409, 403):
            code = error_code or ("http_%d" % status)
            self._create_result(op_id, {"op_id": op_id, "ok": False,
                                        "error": code})
            return
        # Unknown status: let the mod know instead of waiting forever.
        self._create_result(op_id, {"op_id": op_id, "ok": False,
                                    "error": "http_%d" % status})

    def _apply_event_result(self, event: Dict[str, Any],
                            result: Dict[str, Any], now: float) -> None:
        op_id = str(event.get("op_id", ""))
        if result.get("ok"):
            stored = {"op_id": op_id, "ok": True}
            for field in ("lot_id", "order_id", "pending_fee_c",
                          "returned_to_pickup", "left", "accepted"):
                if result.get(field) is not None:
                    stored[field] = result[field]
            if result.get("duplicate"):
                stored["duplicate"] = True
            self._create_result(op_id, stored)
            return
        error_code = str(result.get("error", "") or "")
        if error_code == "farm_unknown":
            # Transient + out-of-cycle heartbeat (spec 9.7): the farm may
            # have just appeared in the game.
            return
        if error_code in TRANSIENT_ERROR_CODES:
            return  # retry later, no result
        stored = {"op_id": op_id, "ok": False, "error": error_code}
        detail = result.get("detail")
        if detail:
            stored["detail"] = str(detail)
        for field in ("lot_id", "order_id", "pending_fee_c",
                      "returned_to_pickup", "left", "accepted"):
            if result.get(field) is not None:
                stored[field] = result[field]
        self._create_result(op_id, stored)

    def _create_result(self, op_id: str, result: Dict[str, Any]) -> None:
        """Store a result for the mod (op_id -> result).  Duplicates are
        ignored: one op_id is answered once (spec 9.2.1, 9.7)."""
        op_id = str(op_id)
        if not op_id or op_id in self.state.results:
            return
        self.state.results[op_id] = result
        self.state.mark_dirty()

    def _force_heartbeat_and_retry(self, batch: List[Dict[str, Any]],
                                   now: float) -> None:
        """farm_unknown handling: unscheduled heartbeat, then retry once
        (spec 9.7)."""
        outbox = self._last_outbox or {}
        result = self._do_heartbeat(outbox, now, force=True)
        if result not in ("ok",):
            return
        for event in batch:
            if str(event.get("op_id", "")) in self.state.results:
                continue
            single = event_payload(event)
            if single is None:
                continue
            try:
                status, data = self.vps.post_events({"events": [single]})
            except VpsNetworkError:
                continue
            if status == 200:
                for item in data.get("results") or []:
                    if isinstance(item, dict) and \
                            str(item.get("op_id", "")) == \
                            str(event.get("op_id", "")):
                        self._apply_event_result(event, item, now)
                        break

    # -- orders -------------------------------------------------------------

    def _send_orders(self, outbox: Dict[str, Any], now: float) -> None:
        for event in outbox.get("events", []):
            op_id = event.get("op_id", "")
            if not op_id or event.get("type") != "order":
                continue
            if op_id in self.state.results:
                continue
            reason = validate_event_local(event)
            if reason is not None:
                self._create_result(op_id, {
                    "op_id": op_id, "ok": False, "error": "invalid_event",
                })
                continue
            try:
                status, data = self.vps.post_orders(order_payload(event))
            except VpsNetworkError as exc:
                self._log_network_error("orders", exc)
                return
            if status == 401:
                self._handle_unauthorized(data, now)
                return
            if status == 429:
                self._set_pause(PAUSE_RATE_LIMIT_S, "rate limited (429)", now)
                return
            if status == 200:
                result = {
                    "op_id": op_id, "ok": True,
                    "order_id": data.get("order_id"),
                    "total_c": data.get("total_c"),
                    "fee_c": data.get("fee_c"),
                    "expires_at": data.get("expires_at"),
                }
                self._create_result(op_id, result)
                continue
            error_code = str(data.get("error", ""))
            if status >= 500:
                # Transient (spec 9.7): no result, retry later.
                self._log_network_error(
                    "orders", VpsNetworkError("HTTP %d" % status))
                return
            if error_code in TRANSIENT_ERROR_CODES or (
                    status == 403 and error_code != "tier_mismatch"):
                # Transient, e.g. server_not_active or farm_unknown (the farm
                # syncs on the next heartbeat): retry later without a result.
                self.logger.warning(
                    "order rejected temporarily: HTTP %d %s", status,
                    error_code)
                return
            # Final rejections: 404 (lot_not_found), 409, 403 tier_mismatch,
            # 422 and any other non-transient status (spec 9.7).
            if status == 422:
                code = "invalid_order"
            elif error_code:
                code = error_code
            else:
                code = "http_%d" % status
            self._create_result(op_id, {"op_id": op_id, "ok": False,
                                        "error": code})

    # -- acks ---------------------------------------------------------------

    def _send_acks(self, outbox: Dict[str, Any], now: float) -> None:
        confirmed = set(self.state.confirmed)
        acks = []
        seen = set()
        for ack in outbox.get("acks", []):
            command_id = str(ack.get("command_id", ""))
            if not command_id or command_id in confirmed or command_id in seen:
                continue
            seen.add(command_id)
            acks.append(ack)
        for start in range(0, len(acks), ACK_BATCH_LIMIT):
            chunk = acks[start:start + ACK_BATCH_LIMIT]
            payload = {
                "acks": [{
                    "command_id": ack.get("command_id"),
                    "ok": bool(ack.get("ok")),
                    "reason": ack.get("reason", ""),
                } for ack in chunk],
            }
            try:
                status, data = self.vps.post_acks(payload)
            except VpsNetworkError as exc:
                self._log_network_error("acks", exc)
                return
            if status == 401:
                self._handle_unauthorized(data, now)
                return
            if status == 429:
                self._set_pause(PAUSE_RATE_LIMIT_S, "rate limited (429)", now)
                return
            if status != 200:
                self.logger.warning("acks failed: HTTP %d %s", status,
                                    data.get("error", ""))
                return
            for result in data.get("results") or []:
                if not isinstance(result, dict):
                    continue
                command_id = str(result.get("command_id", ""))
                outcome = str(result.get("result", ""))
                if outcome == "error":
                    # review m2: the VPS hit an internal error for this ack;
                    # it rolled the transaction back, so the command is
                    # still pending there.  Retry a bounded number of times,
                    # then drop the ack: the server converges on its own
                    # (refused credits are compensated by the sweep, debit
                    # orders expire and their reservations release).
                    detail = str(result.get("detail", "") or "")
                    self.logger.warning(
                        "VPS ack error for command %s: %s", command_id,
                        detail or "no detail")
                    count = self._ack_error_counts.get(command_id, 0) + 1
                    if count >= ACK_ERROR_LIMIT:
                        self._ack_error_counts.pop(command_id, None)
                        self.logger.error(
                            "command %s failed with %d consecutive VPS ack "
                            "errors (last: %s); dropping the ack and "
                            "confirming it locally so the mod stops "
                            "redelivering it", command_id, count,
                            detail or "no detail")
                        if command_id in self.state.commands:
                            del self.state.commands[command_id]
                        if command_id not in self.state.confirmed:
                            self.state.confirmed.append(command_id)
                        self.state.mark_dirty()
                    else:
                        self._ack_error_counts[command_id] = count
                    continue
                # Any non-error outcome means the command settled: reset the
                # consecutive-error counter.
                self._ack_error_counts.pop(command_id, None)
                if outcome in ("ok", "duplicate", "unknown_command"):
                    if command_id in self.state.commands:
                        del self.state.commands[command_id]
                    if command_id not in self.state.confirmed:
                        self.state.confirmed.append(command_id)
                        self.state.mark_dirty()
                    if outcome == "unknown_command":
                        self._unknown_command_acks += 1
                        self.logger.warning(
                            "VPS does not know command %s (unknown_command, "
                            "occurrence #%d); treating it as confirmed",
                            command_id, self._unknown_command_acks)
                    else:
                        self.logger.info("command %s acked (%s)", command_id,
                                         outcome)
                    self.state.mark_dirty()

    # -- cleanup (spec 9.6) --------------------------------------------------

    def _cleanup(self, outbox: Dict[str, Any]) -> None:
        live_ops = set()
        for event in outbox.get("events", []):
            op_id = event.get("op_id", "")
            if op_id:
                live_ops.add(op_id)
        live_acks = set()
        for ack in outbox.get("acks", []):
            command_id = str(ack.get("command_id", ""))
            if command_id:
                live_acks.add(command_id)
        changed = False
        for op_id in list(self.state.results.keys()):
            if op_id not in live_ops:
                del self.state.results[op_id]
                changed = True
        kept_confirmed = [c for c in self.state.confirmed if c in live_acks]
        if kept_confirmed != self.state.confirmed:
            self.state.confirmed = kept_confirmed
            changed = True
        if changed:
            self.state.mark_dirty()

    # -- market -------------------------------------------------------------

    def _update_market(self, now: float) -> None:
        self.last_market = now
        try:
            status, data = self.vps.get_market()
        except VpsNetworkError as exc:
            self._log_network_error("market", exc)
            return
        if status != 200:
            # 403 while not active, 429, 5xx: transient, retry later.
            self.logger.debug("market not updated: HTTP %d %s", status,
                              data.get("error", ""))
            return
        canonical = json.dumps(data, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if digest == self.state.market_hash and \
                os.path.exists(self.bridge.market_path):
            return  # unchanged data: never rewrite (spec 9.5/10.5)
        second = datetime.fromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%S")
        if second == self.state.market_written_second:
            counter = self.state.market_write_counter + 1
        else:
            counter = 0
        written_at = make_written_at(now, counter)
        try:
            self.bridge.write_market(build_market_xml(data, written_at))
        except OSError as exc:
            self.logger.warning("cannot write market.xml: %s", exc)
            return
        self.state.market_hash = digest
        self.state.market_write_counter = counter
        self.state.market_written_second = second
        self.state.mark_dirty()
        self.logger.info("market.xml updated (writtenAt=%s)", written_at)

    # -- inbox / state ------------------------------------------------------

    def _write_inbox_if_changed(self) -> None:
        text = build_inbox_xml(
            status=self.state.status,
            reason=self.state.reason,
            commands=list(self.state.commands.values()),
            results=list(self.state.results.values()),
            confirmed=self.state.confirmed,
        )
        try:
            current: Optional[str] = None
            if os.path.exists(self.bridge.inbox_path):
                with open(self.bridge.inbox_path, "r", encoding="utf-8") as fh:
                    current = fh.read()
            if current == text:
                return
            self.bridge.write_inbox(text)
        except OSError as exc:
            # The game may hold the file: retry on the next cycle (10.6).
            self.logger.warning("cannot write inbox.xml: %s", exc)

    def _save_state(self) -> None:
        try:
            self.state.save()
        except OSError as exc:
            self.logger.error("cannot save state: %s", exc)

    # -- logging helpers ----------------------------------------------------

    def _warn_trim_once(self, key: Any, message: str) -> None:
        """Log a heartbeat trim warning at most once per key per process."""
        if key in self._trim_warned:
            return
        self._trim_warned.add(key)
        self.logger.warning("%s", message)

    def _log_network_error(self, what: str, exc: Exception) -> None:
        message = str(exc)
        # Log once per distinct error (spec 10.6: message in log once).
        if message != self._last_network_error:
            self.logger.warning("VPS unreachable (%s): %s", what, message)
            self._last_network_error = message
        else:
            self.logger.debug("VPS unreachable (%s): %s", what, message)

    # -- run -----------------------------------------------------------------

    def run(self) -> None:
        """Main loop: tick every poll_seconds until interrupted (Ctrl+C).
        If a launch_command is configured, the game server is started and
        the agent exits together with it."""
        process = None
        if self.config.launch_command:
            process = self._start_game()
        try:
            while True:
                if process is not None and process.poll() is not None:
                    self.logger.info("launched game finished; shutting down")
                    break
                started = time.time()
                self.tick(now=started)
                elapsed = time.time() - started
                delay = self.config.poll_seconds - elapsed
                if delay > 0:
                    time.sleep(delay)
        except KeyboardInterrupt:
            self.logger.info("interrupted; saving state")
        finally:
            if self.state.dirty:
                self._save_state()

    def _start_game(self) -> Optional[subprocess.Popen]:
        try:
            process = subprocess.Popen(self.config.launch_command,
                                       shell=True)
            self.logger.info("launched game process: %s",
                             self.config.launch_command)
            return process
        except OSError as exc:
            self.logger.error("cannot start launch_command: %s", exc)
            return None


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def _quiet_logger() -> logging.Logger:
    logger = logging.getLogger("crossmarket.agent")
    logger.addHandler(logging.NullHandler())
    return logger


def _program_dir() -> str:
    if getattr(sys, "frozen", False):  # PyInstaller onefile
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def setup_logging(log_path: str, verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger("crossmarket.agent")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers = []
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="CrossMarket agent: bridge between the FS25 CrossMarket "
                    "mod and the VPS.")
    parser.add_argument("--config", default=None,
                        help="path to config.ini")
    parser.add_argument("--launch", default=None,
                        help="launch command for the game server; the agent "
                             "exits together with it")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="verbose logging")
    args = parser.parse_args(argv)

    config_path = args.config or os.path.join(_program_dir(), "config.ini")
    try:
        config = Config.load(config_path)
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return 2

    # Agent files live next to the executable (spec 10.3); for script runs
    # that means next to agent.py.
    agent_dir = _program_dir()
    log_path = os.path.join(agent_dir, "agent.log")
    state_path = os.path.join(agent_dir, "agent_state.json")

    logger = setup_logging(log_path, verbose=args.verbose)
    if args.launch:
        config.launch_command = args.launch

    loop = AgentLoop(config, state_path, logger=logger)
    logger.info("CrossMarket agent started (vps_url=%s)", config.vps_url)
    try:
        loop.run()
    except KeyboardInterrupt:
        logger.info("interrupted; saving state")
    return 0


if __name__ == "__main__":
    sys.exit(main())