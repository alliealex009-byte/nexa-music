"""Token-bucket rate limiter, one bucket per client (API key or address)."""
import time


class RateLimiter:
    def __init__(self, per_minute: int, burst: int):
        self.rate = max(per_minute, 1) / 60.0
        self.burst = max(burst, 1)
        self._b: dict[str, list[float]] = {}  # client -> [tokens, last]

    def allow(self, client: str) -> tuple[bool, float]:
        """(allowed, seconds to wait when not)."""
        now = time.monotonic()
        tokens, last = self._b.get(client, [float(self.burst), now])
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1:
            self._b[client] = [tokens - 1, now]
            ok, wait = True, 0.0
        else:
            self._b[client] = [tokens, now]
            ok, wait = False, (1 - tokens) / self.rate
        if len(self._b) > 5000:  # forget clients that have been quiet long enough to be full again
            for k in [k for k, (t, ts) in self._b.items() if now - ts > 120]:
                self._b.pop(k, None)
        return ok, wait
