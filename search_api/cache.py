"""Cache with two levels: a small in-memory one (fast, per process) in front of Redis (shared by every worker).

If Redis is not configured or stops answering, the service keeps working on memory alone and re-checks Redis
with a growing delay (5 s ... 60 s), so a Redis restart costs a few cache misses and nothing else."""
import json
import logging
import time
from collections import OrderedDict

from search_api.resp import RedisClient, RedisError

log = logging.getLogger("search_api.cache")


class MemoryCache:
    def __init__(self, max_items: int = 5000):
        self.max_items = max_items
        self._d: "OrderedDict[str, tuple[float, object]]" = OrderedDict()

    def get(self, key: str):
        hit = self._d.get(key)
        if not hit:
            return None
        if hit[0] < time.time():
            self._d.pop(key, None)
            return None
        self._d.move_to_end(key)
        return hit[1]

    def set(self, key: str, value, ttl: float):
        self._d[key] = (time.time() + ttl, value)
        self._d.move_to_end(key)
        while len(self._d) > self.max_items:
            self._d.popitem(last=False)

    def delete(self, key: str):
        self._d.pop(key, None)

    def __len__(self):
        return len(self._d)


class Cache:
    L1_MAX_TTL = 60  # a value kept in memory at most this long, so other workers' updates show up soon

    def __init__(self, redis_url: str = "", prefix: str = "nexa:", max_mem: int = 5000):
        self.prefix = prefix
        self.mem = MemoryCache(max_mem)
        self.redis = RedisClient(redis_url) if redis_url else None
        self.redis_up = False
        self._retry_at = 0.0
        self._backoff = 5.0
        self.hits = 0
        self.misses = 0
        self.redis_errors = 0
        self._locks: dict[str, float] = {}

    # ---- redis health ----------------------------------------------------------------------------
    def _ready(self) -> bool:
        return self.redis is not None and (self.redis_up or time.time() >= self._retry_at)

    def _failed(self, e: Exception):
        was_up = self.redis_up
        self.redis_up = False
        self.redis_errors += 1
        self._retry_at = time.time() + self._backoff
        self._backoff = min(self._backoff * 2, 60.0)
        if was_up or self.redis_errors == 1:
            log.warning("Redis unavailable (%s): using memory only, will retry", e)

    def _ok(self):
        if not self.redis_up:
            log.info("Redis is back")
        self.redis_up = True
        self._backoff = 5.0

    async def _redis(self, coro_fn):
        """Run one Redis call; None + marked down on failure."""
        if not self._ready():
            return None
        try:
            r = await coro_fn(self.redis)
            self._ok()
            return r if r is not None else ""
        except RedisError as e:
            self._failed(e)
            return None

    # ---- values (JSON) ---------------------------------------------------------------------------
    async def get(self, key: str):
        v = self.mem.get(key)
        if v is not None:
            self.hits += 1
            return v
        raw = await self._redis(lambda r: r.get(self.prefix + key))
        if raw:
            try:
                v = json.loads(raw)
            except ValueError:
                v = None
            if v is not None:
                ttl = await self._redis(lambda r: r.ttl(self.prefix + key))
                self.mem.set(key, v, min(self.L1_MAX_TTL, ttl if isinstance(ttl, int) and ttl > 0 else self.L1_MAX_TTL))
                self.hits += 1
                return v
        self.misses += 1
        return None

    async def peek(self, key: str):
        """Like get() but not counted as a hit or a miss (internal bookkeeping reads)."""
        h, m = self.hits, self.misses
        v = await self.get(key)
        self.hits, self.misses = h, m
        return v

    async def set(self, key: str, value, ttl: float):
        self.mem.set(key, value, min(ttl, self.L1_MAX_TTL))
        await self._redis(lambda r: r.set(self.prefix + key, json.dumps(value), ex=max(1, int(ttl))))

    async def delete(self, key: str):
        self.mem.delete(key)
        await self._redis(lambda r: r.delete(self.prefix + key))

    async def incr(self, key: str, ttl: int = 86400) -> int:
        """A counter shared through Redis (memory-only when Redis is down)."""
        n = await self._redis(lambda r: r.incr(self.prefix + key))
        if isinstance(n, int):
            if n == 1:
                await self._redis(lambda r: r.expire(self.prefix + key, ttl))
            return n
        cur = (self.mem.get("c:" + key) or 0) + 1
        self.mem.set("c:" + key, cur, ttl)
        return cur

    # ---- a lock so identical searches on DIFFERENT workers also run only once ---------------------
    async def lock(self, name: str, ttl: int = 30) -> bool:
        now = time.time()
        if self._ready():
            r = await self._redis(lambda c: c.set(self.prefix + "lock:" + name, "1", ex=ttl, nx=True))
            if r is not None:
                return bool(r)
        if self._locks.get(name, 0) > now:
            return False
        self._locks[name] = now + ttl
        return True

    async def unlock(self, name: str):
        self._locks.pop(name, None)
        await self._redis(lambda r: r.delete(self.prefix + "lock:" + name))

    @property
    def hit_ratio(self) -> float:
        total = self.hits + self.misses
        return self.hits / total if total else 0.0
