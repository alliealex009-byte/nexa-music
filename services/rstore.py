"""Redis client for the shared work of ALL servers (main bot + every worker): the song queue, the 'already seen' lists that stop
any song being downloaded twice, the index mail-box the main bot reads, and a few shared settings.

Why Redis and not the free Atlas MongoDB: 2,000,000 songs do not fit in its 512 MB, and Redis does queue / claim / de-duplicate
jobs in one fast atomic step. SQLite stays the real song index on the main bot.

No extra Python package: a small RESP client (the Redis wire protocol) on asyncio, one connection per process, reconnects by itself.
Set  REDIS_URL=redis://:PASSWORD@HOST:6379/0  in .env (main bot AND every worker, the same value).
"""
import asyncio
import logging
import ssl
import time
from urllib.parse import unquote, urlparse

import config

log = logging.getLogger("rstore")

_stats = {"connects": 0, "errors": 0, "last_error": "", "commands": 0}
_conn = None
_lock = None


def enabled() -> bool:
    return bool(getattr(config, "REDIS_URL", ""))


class RedisError(Exception):
    pass


def _encode(args) -> bytes:
    out = [b"*%d\r\n" % len(args)]
    for a in args:
        b = a if isinstance(a, bytes) else str(a).encode()
        out.append(b"$%d\r\n%s\r\n" % (len(b), b))
    return b"".join(out)


async def _read_reply(r: asyncio.StreamReader):
    line = await r.readline()
    if not line:
        raise ConnectionError("connection closed")
    t, rest = line[:1], line[1:-2]
    if t == b"+":
        return rest.decode()
    if t == b"-":
        return RedisError(rest.decode())  # returned, raised by the caller (a pipeline must still read every reply)
    if t == b":":
        return int(rest)
    if t == b"$":
        n = int(rest)
        if n < 0:
            return None
        data = await r.readexactly(n + 2)
        return data[:-2]
    if t == b"*":
        n = int(rest)
        if n < 0:
            return None
        return [await _read_reply(r) for _ in range(n)]
    raise ConnectionError(f"bad reply {line[:20]!r}")


class _Conn:
    def __init__(self):
        self.r = self.w = None

    async def open(self):
        u = urlparse(config.REDIS_URL)
        ctx = ssl.create_default_context() if u.scheme == "rediss" else None
        self.r, self.w = await asyncio.wait_for(asyncio.open_connection(u.hostname or "127.0.0.1", u.port or 6379, ssl=ctx), 10)
        _stats["connects"] += 1
        if u.password:
            await self._raw([["AUTH", unquote(u.username), unquote(u.password)] if u.username else ["AUTH", unquote(u.password)]])
        db = (u.path or "/0").lstrip("/")
        if db.isdigit() and db != "0":
            await self._raw([["SELECT", db]])

    async def _raw(self, cmds):
        self.w.write(b"".join(_encode(c) for c in cmds))
        await self.w.drain()
        return [await _read_reply(self.r) for _ in cmds]

    def close(self):
        try:
            if self.w:
                self.w.close()
        except Exception:  # noqa: BLE001
            pass
        self.r = self.w = None


_loop = None


def _get_lock():
    """One lock + one connection per event loop (a process has one loop; tests start several)."""
    global _lock, _conn, _loop
    loop = asyncio.get_running_loop()
    if _lock is None or _loop is not loop:
        _lock, _loop = asyncio.Lock(), loop
        if _conn is not None:
            _conn.close()
        _conn = None
    return _lock


async def pipeline(cmds: list[list], timeout: float = 30) -> list:
    """Send several commands in one round trip; returns the replies in order (a failed command raises RedisError)."""
    global _conn
    if not enabled():
        raise RedisError("REDIS_URL is not set")
    async with _get_lock():
        for attempt in (0, 1):
            try:
                if _conn is None or _conn.w is None:
                    _conn = _Conn()
                    await _conn.open()
                replies = await asyncio.wait_for(_conn._raw(cmds), timeout)
                _stats["commands"] += len(cmds)
                break
            except RedisError:
                raise
            except (OSError, ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
                if _conn:
                    _conn.close()
                _conn = None
                _stats["errors"] += 1
                _stats["last_error"] = f"{type(e).__name__}: {str(e)[:60]}"
                if attempt:
                    raise RedisError(f"Redis not reachable ({type(e).__name__})") from e
    for rp in replies:
        if isinstance(rp, RedisError):
            raise rp
    return replies


async def call(*args):
    return (await pipeline([list(args)]))[0]


def s(v) -> str:
    return v.decode() if isinstance(v, bytes) else ("" if v is None else str(v))


async def close():
    global _conn
    if _conn:
        _conn.close()
    _conn = None


async def evalsha_cached(script: str, keys: list, args: list):
    return await call("EVAL", script, len(keys), *keys, *args)


# ------------------------------------------------------------------ shared settings (one hash for every machine)
CFG = "nx:cfg"


async def cfg_get(name: str, default: str = "") -> str:
    v = await call("HGET", CFG, name)
    return s(v) if v is not None else default


async def cfg_set(name: str, value: str):
    await call("HSET", CFG, name, value)


async def diagnostics() -> dict:
    out = {"configured": enabled(), "connects": _stats["connects"], "errors": _stats["errors"], "last_error": _stats["last_error"],
           "commands": _stats["commands"]}
    if not enabled():
        return out
    t0 = time.perf_counter()
    try:
        await call("PING")
        out["ping_ms"] = round((time.perf_counter() - t0) * 1000)
        info = s(await call("INFO", "memory"))
        for line in info.splitlines():
            if line.startswith("used_memory_human:"):
                out["memory"] = line.split(":", 1)[1].strip()
        out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"{type(e).__name__}: {str(e)[:80]}")
    return out
