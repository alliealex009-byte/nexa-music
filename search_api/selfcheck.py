"""python -m search_api.selfcheck [query]   Checks Redis, the catalogue (MongoDB or SQLite) and every provider, then runs one search."""
import asyncio
import sys
import time

from search_api.app import build
from search_api.config import Config


async def main(q: str):
    cfg = Config()
    e = build(cfg)
    ok = True
    print("Redis:", end=" ")
    if not cfg.redis_url:
        print("not configured (memory cache only)")
    else:
        try:
            await e.cache.redis.ping()
            print("OK")
        except Exception as ex:  # noqa: BLE001
            ok = False
            print("FAILED:", type(ex).__name__, ex)
    print("Catalogue:", type(e.catalog).__name__, end=" ")
    try:
        print("OK,", await e.catalog.count(), "tracks")
    except Exception as ex:  # noqa: BLE001
        ok = False
        print("FAILED:", type(ex).__name__, ex)
    print("Providers:", ", ".join(e.order) or "NONE")
    for name, p in e.providers.items():
        t = time.time()
        try:
            r = await p.call(q, 2)
            print(f"  {name}: OK {len(r)} results in {time.time() - t:.1f}s")
        except Exception as ex:  # noqa: BLE001
            ok = False
            print(f"  {name}: FAILED {type(ex).__name__} {str(ex)[:80]}")
    print("Full search:", await e.search(q, 3))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "arijit singh tum hi ho"))
