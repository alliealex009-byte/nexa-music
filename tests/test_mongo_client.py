import asyncio, sys, types
sys.path.insert(0, "/tmp")
import pre  # noqa
import config
from services import mongo_backup as mb

made = []

class FakeClient:
    def __init__(self, url, **kw): made.append(kw); self.closed = False; self.kw = kw
    def __getitem__(self, k): return self
    @property
    def admin(self): return types.SimpleNamespace(command=self._cmd)
    async def _cmd(self, c): return {"ok": 1}
    async def find_one(self, q): return None
    async def close(self): self.closed = True

sys.modules["pymongo"] = types.SimpleNamespace(AsyncMongoClient=FakeClient)
config.MONGO_URL = "mongodb+srv://user:SECRETPASS@host/"


def test_one_client_for_everything():
    mb._runtime_client = None; made.clear(); mb._stats.update(created=0, closed=0)
    from services import vault_jobs, ytm_trending
    from database import vault as dbv
    for _ in range(50):
        mb.runtime_client(); mb._client()
    asyncio.run(dbv._mongo_col()); asyncio.run(dbv._mongo_col())
    assert len(made) == 1 and mb._stats["created"] == 1
    kw = made[0]
    assert kw["maxPoolSize"] == config.MONGO_MAX_POOL and kw["minPoolSize"] == 0 and kw["maxConnecting"] == 2 and kw["maxIdleTimeMS"] == 60000

def test_diagnostics_hide_secrets_and_close_is_clean():
    d = asyncio.run(mb.diagnostics())
    assert d["ping_ok"] and d["clients_created"] == 1 and "SECRETPASS" not in repr(d) and "mongodb" not in repr(d)
    c = mb._runtime_client
    asyncio.run(mb.close_runtime_client())
    assert c.closed and mb._runtime_client is None and mb._stats["closed"] == 1
    asyncio.run(mb.close_runtime_client())  # closing twice is harmless
    mb.runtime_client(); assert len(made) == 2  # after a close a new one may be made, once

if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
