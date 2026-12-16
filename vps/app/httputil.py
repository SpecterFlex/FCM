"""Shared request utilities (review hardening M1).

The hardened client-IP resolution lives here so main.py (agent/admin API)
and web.py (web UI) use the exact same algorithm. web.py previously had a
weaker leftmost-XFF copy: any client could spoof a fresh X-Forwarded-For
value per request and bypass the login brute-force limiter.

Deferred cleanup: main.py still carries its own copy of client_ip and
_trusted_proxy. When main.py is next editable, delete those two functions
there and add ``from .httputil import client_ip`` (its call sites are
unchanged). Until then this module is the single source of truth for new
code; both copies are behaviourally identical.
"""
from __future__ import annotations

import ipaddress

from fastapi import Request

from .config import ENV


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