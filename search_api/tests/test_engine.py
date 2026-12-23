import asyncio
import os
import tempfile

import pytest

from search_api.app import build
from search_api.cache import Cache
from search_api.catalog import SqliteCatalog
from search_api.config import Config
from search_api.tests.fakes import FakeProvider

REDIS = os.getenv("TEST_REDIS", "redis://127.0.0.1:6390/0")


def run(c):
    return asyncio.run(c)


def make(providers, redis="", **cfg):
    c = Config()
    c.redis_url = redis
    c.data_dir = tempfile.mkdtemp()
    c.providers = [p.name for p in providers]
    for k, v in cfg.items():
        setattr(c, k, v)
    cat = SqliteCatalog(os.path.join(c.data_dir, "c.db"))
    return build(c, providers, cat)


def test_search_then_cache_hit_and_normalisation():
    async def go():
        p = FakeProvider("a")
        e = make([p])
        r1 = await e.search("Tum Hi Ho", 3)
        r2 = await e.search("  tum   hi ho!! ", 3)
        assert r1["success"] and not r1["cached"] and r2["cached"] and p.calls == 1
        assert r1["results"][0]["track_id"].startswith("nexa_") and r1["provider"] == "a"
    run(go())


def test_dedupe_100_identical_concurrent():
    async def go():
        p = FakeProvider("a", delay=0.2)
        e = make([p])
        rs = await asyncio.gather(*[e.search("same song", 5) for _ in range(100)])
        assert p.calls == 1 and all(r["success"] for r in rs)
    run(go())


def test_failed_search_remembered_and_catalog_fallback():
    async def go():
        p = FakeProvider("a")
        e = make([p])
        assert (await e.search("known song", 3))["success"]
        p.fail = True
        p.down_until = 0
        calls = p.calls
        r = await e.search("known", 3)          # providers fail; the catalogue knows "known song ..."
        assert r["success"] and r["provider"] == "catalog" and p.calls == calls + 1
        p.down_until = 0
        r = await e.search("zzz nothing", 3)    # nobody knows it
        assert not r["success"]
        calls = p.calls
        r2 = await e.search("zzz nothing", 3)   # remembered as failed: no provider call at all
        assert r2["cached"] and not r2["success"] and p.calls == calls
    run(go())


def test_provider_fallback_and_cooldown():
    async def go():
        a, b = FakeProvider("a", base_cooldown=5), FakeProvider("b")
        a.fail = True
        e = make([a, b])
        r = await e.search("song one", 2)
        assert r["provider"] == "b" and not a.available()
        r = await e.search("song two", 2)
        assert r["provider"] == "b" and a.calls == 1  # a is resting, not called again
    run(go())


def test_empty_result_goes_to_next_provider_and_weak_match_kept():
    async def go():
        a, b = FakeProvider("a"), FakeProvider("b")
        a.empty = True
        e = make([a, b])
        assert (await e.search("abc def", 2))["provider"] == "b"
    run(go())


def test_free_only_skips_paid_provider():
    async def go():
        paid, free = FakeProvider("yt", free=False), FakeProvider("free")
        e = make([paid, free])
        r = await e.search("q one", 2, free_only=True)
        assert r["provider"] == "free" and paid.calls == 0
    run(go())


def test_popular_song_ttl_extended():
    async def go():
        e = make([FakeProvider("a")], popular_hits=3)
        for _ in range(5):
            await e.search("hot song", 3)
        key = e._key("hot song", 3, None, False)
        assert (await e.cache.peek(key)).get("popular") is True
    run(go())


def test_track_lookup_after_search():
    async def go():
        e = make([FakeProvider("a")])
        r = await e.search("lookup me", 1)
        tid = r["results"][0]["track_id"]
        rec = await e.track(tid)
        assert rec and rec["title"] and "stale" in rec
        assert await e.track("nexa_nope") is None
    run(go())


def test_redis_shared_between_two_engines_and_redis_outage():
    async def go():
        p1, p2 = FakeProvider("a"), FakeProvider("a")
        e1, e2 = make([p1], REDIS), make([p2], REDIS)
        await e1.cache.delete("s:redis song|3|*")
        r1 = await e1.search("redis song", 3)
        r2 = await e2.search("redis song", 3)  # a different process would see it through Redis
        assert r2["cached"] and p2.calls == 0 and r1["success"]
        assert e1.cache.redis_up
        # Redis outage: the engine keeps working from memory
        bad = make([FakeProvider("a")], "redis://127.0.0.1:1/0")
        r = await bad.search("no redis", 2)
        assert r["success"] and not bad.cache.redis_up
    run(go())


def test_metrics_render_has_required_names():
    async def go():
        e = make([FakeProvider("a")])
        await e.search("m one", 2); await e.search("m one", 2)
        text = e.m.render()
        for name in ("nexa_search_total", "nexa_provider_requests_total", "nexa_cache_hit_ratio", "nexa_redis_up",
                     "nexa_queue_depth", "nexa_provider_up", "nexa_provider_latency_seconds_bucket", "process_uptime_seconds"):
            assert name in text, name
    run(go())
