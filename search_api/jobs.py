"""A work queue for background jobs (pre-indexing popular songs): a Redis list shared by every worker process,
with an in-memory fallback when Redis is not there."""
import asyncio
import json
import logging

from search_api.resp import RedisClient, RedisError

log = logging.getLogger("search_api.jobs")


class JobQueue:
    def __init__(self, redis_url: str = "", name: str = "nexa:jobs"):
        self.name = name
        self.push_client = RedisClient(redis_url) if redis_url else None
        self.pop_client = RedisClient(redis_url, timeout=2.0) if redis_url else None  # blocking pops get their own connection
        self.mem: asyncio.Queue = asyncio.Queue(maxsize=10000)
        self._depth = 0

    async def push(self, job: dict) -> bool:
        if self.push_client is not None:
            try:
                await self.push_client.lpush(self.name, json.dumps(job))
                return True
            except RedisError as e:
                log.info("Redis queue unavailable (%s): using memory", e)
        try:
            self.mem.put_nowait(job)
            return True
        except asyncio.QueueFull:
            return False

    async def pop(self, timeout: int = 2) -> dict | None:
        if self.pop_client is not None:
            try:
                raw = await self.pop_client.brpop(self.name, timeout)
                if raw:
                    return json.loads(raw)
            except RedisError:
                pass
            except ValueError:
                return None
        try:
            return await asyncio.wait_for(self.mem.get(), timeout if self.pop_client is None else 0.2)
        except asyncio.TimeoutError:
            return None

    async def depth(self) -> int:
        n = self.mem.qsize()
        if self.push_client is not None:
            try:
                n += await self.push_client.llen(self.name)
            except RedisError:
                pass
        self._depth = n
        return n
