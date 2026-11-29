"""Tiny sliding-window rate limiter (in memory)."""
import time
from collections import defaultdict, deque

_hits: dict = defaultdict(deque)


def wait_time(key, limit: int, window: float) -> int:
    """Record one use. Returns 0 if allowed, else the seconds until the user may try again."""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return max(1, int(window - (now - q[0])) + 1)
    q.append(now)
    if len(_hits) > 5000:  # forget idle keys
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
            _hits.pop(k, None)
    return 0
