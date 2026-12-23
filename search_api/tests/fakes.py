import asyncio

from search_api import models
from search_api.providers import Provider, hit


class FakeProvider(Provider):
    """Answers instantly (or after `delay`), counts calls, can be switched to fail."""
    def __init__(self, name="fake", delay=0.0, free=True, **kw):
        super().__init__(**kw)
        self.name, self.delay, self.cost_free = name, delay, free
        self.fail = False
        self.empty = False
        self.calls = 0

    async def _search(self, q, limit):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("boom")
        if self.empty:
            return []
        return [hit(self.name, f"{self.name}-{abs(hash(q)) % 10000}-{i}", f"{q} song {i}", "Artist", 200, url=f"saavn:{i}")
                for i in range(limit)]
