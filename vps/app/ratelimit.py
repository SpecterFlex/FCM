"""In-memory sliding-window rate limiters (spec section 8.4).

The application runs as a single process, so in-process state is enough.
Counters are kept per key (client IP or server key) and expire on their own.
Per-key pruning only happens when a key is revisited, so a global prune runs
every PRUNE_EVERY calls (and whenever more than MAX_TRACKED_KEYS keys are
held) to keep memory bounded against unique/spoofed keys.
The reset() hooks exist for the TEST_MODE test endpoints.
"""
import threading
import time
from collections import defaultdict, deque

# Global-prune cadence and entry cap (see module docstring).
PRUNE_EVERY = 64
MAX_TRACKED_KEYS = 4096


class SlidingWindowLimiter:
    """Sliding window counter.

    - allowed(key): record a hit if the limit is not reached; True = allowed.
    - blocked(key): True when the window already holds >= limit hits.
    - count(key): current number of hits inside the window.
    """

    def __init__(self, limit: int, window_seconds: float, name: str = "") -> None:
        self.limit = max(0, limit)
        self.window = float(window_seconds)
        self.name = name
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._calls = 0

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._hits.get(key)
        if not dq:
            return deque()
        cutoff = now - self.window
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._hits.pop(key, None)
            return deque()
        return dq

    def _maybe_prune_all(self, now: float) -> None:
        """Cheap global prune: drop every entry whose newest hit is outside
        the window, every PRUNE_EVERY calls or once more than MAX_TRACKED_KEYS
        keys are held. Bounds memory when unique/spoofed keys never return
        (per-key pruning alone only fires on revisit). Caller holds the lock."""
        self._calls += 1
        if self._calls % PRUNE_EVERY and len(self._hits) <= MAX_TRACKED_KEYS:
            return
        cutoff = now - self.window
        stale = [key for key, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
        for key in stale:
            self._hits.pop(key, None)

    def allowed(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._maybe_prune_all(now)
            dq = self._prune(key, now)
            if len(dq) >= self.limit:
                return False
            dq.append(now)
            self._hits[key] = dq
            return True

    def blocked(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._maybe_prune_all(now)
            return len(self._prune(key, now)) >= self.limit

    def record(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._maybe_prune_all(now)
            dq = self._prune(key, now)
            dq.append(now)
            self._hits[key] = dq

    def count(self, key: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._maybe_prune_all(now)
            return len(self._prune(key, now))

    def clear_key(self, key: str) -> None:
        """Drop every recorded hit for a single key (review m1).

        reset() clears ALL keys; a successful login uses this instead so one
        client's success does not wipe other clients' lockout windows.
        Popping the key also drops its (possibly empty) deque, consistent
        with _prune/_maybe_prune_all. Caller holds no lock; taken here.
        """
        with self._lock:
            self._hits.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._calls = 0


# ---------------------------------------------------------------------------
# Global limiters. Limits come from the environment (spec section 13.3).
# ---------------------------------------------------------------------------
from .config import ENV  # noqa: E402

register_limiter = SlidingWindowLimiter(ENV.rate_register_per_hour, 3600.0, "register")
authfail_limiter = SlidingWindowLimiter(ENV.rate_authfail_per_min, 60.0, "authfail")
server_limiter = SlidingWindowLimiter(ENV.rate_server_per_min, 60.0, "server")
loginfail_limiter = SlidingWindowLimiter(ENV.rate_login_fails_per_15min, 15 * 60.0, "loginfail")
# Review N3: the public market page (/) is unauthenticated, so it gets a
# per-IP limit like the agent-facing endpoints.
market_limiter = SlidingWindowLimiter(ENV.rate_market_per_min, 60.0, "market")

_ALL_LIMITERS = (
    register_limiter,
    authfail_limiter,
    server_limiter,
    loginfail_limiter,
    market_limiter,
)


def reset_all() -> None:
    for limiter in _ALL_LIMITERS:
        limiter.reset()