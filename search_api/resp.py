"""A small asyncio Redis client (RESP2) with just the commands the service needs.

It exists so the service has no dependency to install and can be tested against a plain redis-server. Any
connection problem raises RedisError; the cache layer turns that into "Redis is down, use memory"."""
import asyncio
from urllib.parse import unquote, urlparse


class RedisError(Exception):
    pass


def _encode(args) -> bytes:
    out = [b"*%d\r\n" % len(args)]
    for a in args:
        b = a if isinstance(a, bytes) else str(a).encode()
        out.append(b"$%d\r\n%s\r\n" % (len(b), b))
    return b"".join(out)


class RedisClient:
    def __init__(self, url: str, timeout: float = 2.0):
        u = urlparse(url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 6379
        self.password = unquote(u.password) if u.password else None
        self.db = int((u.path or "/0").lstrip("/") or 0)
        self.timeout = timeout
        self._r: asyncio.StreamReader | None = None
        self._w: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()

    async def _connect(self):
        try:
            self._r, self._w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        except (OSError, asyncio.TimeoutError) as e:
            raise RedisError(f"cannot connect: {type(e).__name__}") from e
        if self.password:
            await self._send_read(["AUTH", self.password], self.timeout)
        if self.db:
            await self._send_read(["SELECT", self.db], self.timeout)

    def _close(self):
        if self._w is not None:
            try:
                self._w.close()
            except Exception:  # noqa: BLE001
                pass
        self._r = self._w = None

    async def _read(self):
        line = await self._r.readline()
        if not line:
            raise RedisError("connection closed")
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RedisError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = await self._r.readexactly(n + 2)
            return data[:-2].decode("utf-8", "replace")
        if kind == b"*":
            n = int(rest)
            return None if n < 0 else [await self._read() for _ in range(n)]
        raise RedisError("bad reply")

    async def _send_read(self, args, read_timeout: float):
        self._w.write(_encode(args))
        await asyncio.wait_for(self._w.drain(), self.timeout)
        return await asyncio.wait_for(self._read(), read_timeout)

    async def command(self, *args, read_timeout: float | None = None):
        async with self._lock:
            try:
                if self._w is None or self._w.is_closing():
                    self._close()
                    await self._connect()
                return await self._send_read(args, read_timeout or self.timeout)
            except RedisError as e:
                self._close()
                if str(e).startswith("cannot connect") or str(e) == "connection closed":
                    raise
                raise
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError) as e:
                self._close()
                raise RedisError(type(e).__name__) from e

    # ---- the commands we use -------------------------------------------------------------------
    async def ping(self) -> bool:
        return await self.command("PING") == "PONG"

    async def get(self, key: str):
        return await self.command("GET", key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        args = ["SET", key, value]
        if ex:
            args += ["EX", int(ex)]
        if nx:
            args.append("NX")
        return await self.command(*args) == "OK"

    async def delete(self, *keys: str) -> int:
        return await self.command("DEL", *keys)

    async def incr(self, key: str) -> int:
        return await self.command("INCR", key)

    async def expire(self, key: str, seconds: int) -> int:
        return await self.command("EXPIRE", key, int(seconds))

    async def ttl(self, key: str) -> int:
        return await self.command("TTL", key)

    async def lpush(self, key: str, value: str) -> int:
        return await self.command("LPUSH", key, value)

    async def llen(self, key: str) -> int:
        return await self.command("LLEN", key)

    async def brpop(self, key: str, timeout: int = 5):
        r = await self.command("BRPOP", key, int(timeout), read_timeout=timeout + 3)
        return r[1] if r else None

    async def close(self):
        self._close()
