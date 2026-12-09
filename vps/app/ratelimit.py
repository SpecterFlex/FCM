"""In-memory sliding-window rate limiters (spec section 8.4).

The application runs as a single process, so in-process state is enough.
Counters are kept per key (client IP or server key) and expire on their own.
The reset() hooks exist for the TEST_MODE test endpoints.
"""
import threading
import time
from collections import defaultdict, deque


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

    def allowed(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._prune(key, now)
            if len(dq) >= self.limit:
                return False
            dq.append(now)
            self._hits[key] = dq
            return True

    def blocked(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            return len(self._prune(key, now)) >= self.limit

    def record(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._prune(key, now)
            dq.append(now)
            self._hits[key] = dq

    def count(self, key: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            return len(self._prune(key, now))

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


# ---------------------------------------------------------------------------
# Global limiters. Limits come from the environment (spec section 13.3).
# ---------------------------------------------------------------------------
from .config import ENV  # noqa: E402

register_limiter = SlidingWindowLimiter(ENV.rate_register_per_hour, 3600.0, "register")
authfail_limiter = SlidingWindowLimiter(ENV.rate_authfail_per_min, 60.0, "authfail")
server_limiter = SlidingWindowLimiter(ENV.rate_server_per_min, 60.0, "server")
loginfail_limiter = SlidingWindowLimiter(ENV.rate_login_fails_per_15min, 15 * 60.0, "loginfail")

_ALL_LIMITERS = (register_limiter, authfail_limiter, server_limiter, loginfail_limiter)


def reset_all() -> None:
    for limiter in _ALL_LIMITERS:
        limiter.reset()