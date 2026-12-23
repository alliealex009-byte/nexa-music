"""The search engine: cache -> shared in-flight request -> providers in priority order -> catalogue fallback."""
import asyncio
import logging
import time

from search_api import models
from search_api.cache import Cache
from search_api.catalog import SqliteCatalog, stale
from search_api.config import Config
from search_api.jobs import JobQueue
from search_api.metrics import Metrics
from search_api.providers import Provider, ProviderDown

log = logging.getLogger("search_api.engine")
_STOP = {"the", "a", "an", "and", "of", "song", "songs", "official", "video", "audio", "lyrics", "full", "new", "hd"}


def _relevance(query: str, hits: list[dict]) -> float:
    """Best share of the query's words found in any hit's 'artist title' (0..1). Providers answer with *something* for
    every query; this tells a real match from filler, so the next provider gets a chance."""
    words = [w for w in models.clean(query).split() if len(w) >= 2 and w not in _STOP]
    if not words:
        return 1.0
    best = 0.0
    for h in hits[:5]:
        text = models.clean(f"{h.get('artist', '')} {h.get('title', '')}")
        best = max(best, sum(1 for w in words if w in text) / len(words))
    return best


class SearchEngine:
    def __init__(self, cfg: Config, cache: Cache, providers: list[Provider], catalog, metrics: Metrics, jobs: JobQueue | None = None):
        self.cfg, self.cache, self.catalog, self.m, self.jobs = cfg, cache, catalog, metrics, jobs
        self.providers = {p.name: p for p in providers}
        self.order = [p.name for p in providers]
        self._inflight: dict[str, asyncio.Future] = {}
        self.reported = {"sessions": 0, "worker_restarts": 0}
        self._describe()

    # ---- metrics wiring ---------------------------------------------------------------------------
    def _describe(self):
        m = self.m
        m.describe("nexa_search_total", "Searches by result (hit, miss, failed, deduped, catalog)")
        m.describe("nexa_provider_requests_total", "Provider calls by outcome")
        m.describe("nexa_search_failures_total", "Searches that found nothing anywhere")
        m.gauge_fn("nexa_cache_hit_ratio", lambda: self.cache.hit_ratio, "Share of cache lookups answered from cache")
        m.gauge_fn("nexa_redis_up", lambda: 1 if self.cache.redis_up else 0, "1 when Redis answers")
        m.gauge_fn("nexa_inflight_searches", lambda: len(self._inflight), "Searches running right now")
        m.gauge_fn("nexa_queue_depth", lambda: self.jobs._depth if self.jobs else 0, "Background jobs waiting")
        m.gauge_fn("nexa_provider_up", lambda: [({"provider": n}, 1 if p.available() else 0) for n, p in self.providers.items()],
                   "1 when a provider is usable now")
        m.gauge_fn("nexa_playback_sessions", lambda: self.reported["sessions"], "Concurrent playback sessions (reported by the bot)")
        m.gauge_fn("nexa_audio_worker_restarts", lambda: self.reported["worker_restarts"], "Audio worker restarts (reported by the bot)")
        yt = self.providers.get("youtube")
        if yt is not None and hasattr(yt, "keys"):
            m.gauge_fn("nexa_youtube_quota_remaining", lambda: yt.keys.remaining_units(), "YouTube API units left today (all keys)")

    # ---- search -------------------------------------------------------------------------------------
    def _chain(self, provider: str | None, free_only: bool) -> list[Provider]:
        if provider:
            p = self.providers.get(provider)
            return [p] if p else []
        names = [n for n in self.cfg.providers if n in self.providers] or self.order
        return [self.providers[n] for n in names if not (free_only and not self.providers[n].cost_free)]

    def _key(self, q: str, limit: int, provider: str | None, free_only: bool) -> str:
        return f"s:{models.normalize_query(q)}|{limit}|{provider or ('free' if free_only else '*')}"

    async def search(self, q: str, limit: int = 5, provider: str | None = None, free_only: bool = False) -> dict:
        t0 = time.time()
        q = (q or "").strip()[:200]
        limit = max(1, min(int(limit or 5), self.cfg.max_limit))
        if not q:
            return {"success": False, "provider": "", "cached": False, "results": [], "error": "empty query"}
        key = self._key(q, limit, provider, free_only)
        # 1. a result we already have (a failed search is remembered for a short while too)
        hit = await self.cache.get(key)
        if hit:
            self.m.inc("nexa_search_total", {"result": "hit"})
            await self._popularity(key, hit)
            return self._out(hit, True, t0)
        if await self.cache.peek("f:" + key):
            self.m.inc("nexa_search_total", {"result": "failed_cached"})
            return {"success": False, "provider": "", "cached": True, "results": [], "error": "no result (recently)",
                    "took_ms": int((time.time() - t0) * 1000)}
        # 2. the same search is already running: share it
        running = self._inflight.get(key)
        if running is not None:
            self.m.inc("nexa_search_total", {"result": "deduped"})
            try:
                return self._out(await asyncio.shield(running), True, t0, deduped=True)
            except Exception:  # noqa: BLE001
                return {"success": False, "provider": "", "cached": False, "results": [], "error": "search failed"}
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._inflight[key] = fut
        got_lock = await self.cache.lock(key)
        payload = None
        try:
            if not got_lock:  # another worker process runs it: wait for its answer
                for _ in range(60):
                    await asyncio.sleep(0.15)
                    other = await self.cache.peek(key)
                    if other:
                        payload = other
                        self.m.inc("nexa_search_total", {"result": "deduped"})
                        break
            if payload is None:
                payload = await self._run(q, limit, provider, free_only, key)
        finally:
            self._inflight.pop(key, None)
            if got_lock:
                await self.cache.unlock(key)
            if not fut.done():
                fut.set_result(payload)
        if payload and payload.get("results"):
            return self._out(payload, False, t0)
        return {"success": False, "provider": "", "cached": False, "results": [], "error": "nothing found",
                "took_ms": int((time.time() - t0) * 1000)}

    def _out(self, payload: dict, cached: bool, t0: float, deduped: bool = False) -> dict:
        res = payload.get("results") or []
        out = {"success": bool(res), "provider": payload.get("provider", ""), "cached": cached, "results": res,
               "took_ms": int((time.time() - t0) * 1000)}
        if deduped:
            out["deduped"] = True
        return out

    async def _popularity(self, key: str, payload: dict):
        """A song asked for often is kept for a day, not six hours."""
        if payload.get("popular"):
            return
        n = await self.cache.incr("hits:" + key, 7 * 86400)
        if n >= self.cfg.popular_hits:
            payload = {**payload, "popular": True}
            await self.cache.set(key, payload, self.cfg.popular_ttl)

    async def _run(self, q: str, limit: int, provider: str | None, free_only: bool, key: str) -> dict | None:
        weak: tuple[Provider, list[dict]] | None = None
        for p in self._chain(provider, free_only):
            if not p.available():
                self.m.inc("nexa_provider_requests_total", {"provider": p.name, "outcome": "skipped"})
                continue
            t = time.time()
            try:
                res = await p.call(q, limit)
            except ProviderDown:
                self.m.inc("nexa_provider_requests_total", {"provider": p.name, "outcome": "unavailable"})
                continue
            except Exception as e:  # noqa: BLE001
                self.m.inc("nexa_provider_requests_total", {"provider": p.name, "outcome": "error"})
                self.m.observe("nexa_provider_latency_seconds", time.time() - t, {"provider": p.name})
                log.info("provider %s failed: %s", p.name, type(e).__name__)
                continue
            self.m.observe("nexa_provider_latency_seconds", time.time() - t, {"provider": p.name})
            if not res:
                self.m.inc("nexa_provider_requests_total", {"provider": p.name, "outcome": "empty"})
                continue
            self.m.inc("nexa_provider_requests_total", {"provider": p.name, "outcome": "ok"})
            if _relevance(q, res) >= self.cfg.relevance or provider:
                return await self._store(key, p.name, res)
            if weak is None:
                weak = (p, res)  # an answer, but not a good match: keep it unless a later provider does better
        if weak is not None:
            return await self._store(key, weak[0].name, weak[1])
        # nothing from any provider: songs we have seen before ("our own track database")
        try:
            known = await self.catalog.find(q, limit)
        except Exception:  # noqa: BLE001
            known = []
        if known:
            self.m.inc("nexa_search_total", {"result": "catalog"})
            res = [self._from_catalog(r) for r in known]
            payload = {"provider": "catalog", "results": res, "at": int(time.time())}
            await self.cache.set(key, payload, 300)  # briefly: it is a stand-in, not a fresh answer
            return payload
        self.m.inc("nexa_search_total", {"result": "failed"})
        self.m.inc("nexa_search_failures_total")
        await self.cache.set("f:" + key, 1, self.cfg.fail_ttl)
        return None

    def _from_catalog(self, r: dict) -> dict:
        prov = r.get("providers") or {}
        name = next(iter(prov), "")
        pid = prov.get(name, "")
        url = f"saavn:{pid}" if name == "jiosaavn" else (pid if str(pid).startswith("http") else (f"https://www.youtube.com/watch?v={pid}" if name in ("youtube", "yt-dlp") else str(pid)))
        return {"track_id": r["track_id"], "title": r["title"], "artist": r.get("artist", ""), "duration": r.get("duration", 0),
                "url": url, "thumbnail": r.get("thumbnail", ""), "views": 0, "provider": name, "provider_id": pid,
                "source": "saavn" if name == "jiosaavn" else "youtube",
                "full_title": f"{r['artist']} - {r['title']}" if r.get("artist") and name == "jiosaavn" else r["title"]}

    async def _store(self, key: str, provider: str, res: list[dict]) -> dict:
        self.m.inc("nexa_search_total", {"result": "miss"})
        payload = {"provider": provider, "results": res, "at": int(time.time())}
        await self.cache.set(key, payload, self.cfg.search_ttl)
        try:
            await self.catalog.upsert(res)
        except Exception:  # noqa: BLE001
            log.info("catalogue write failed", exc_info=True)
        return payload

    # ---- track records ---------------------------------------------------------------------------
    async def track(self, track_id: str) -> dict | None:
        rec = await self.catalog.get(track_id)
        if rec:
            rec["stale"] = stale(rec, self.cfg.meta_hours)
        return rec

    # ---- background work -------------------------------------------------------------------------
    async def prewarm(self, queries: list[str]) -> int:
        n = 0
        for q in queries[:500]:
            if q and await self.jobs.push({"type": "prewarm", "q": str(q)[:200]}):
                n += 1
        return n

    async def run_job(self, job: dict):
        if job.get("type") == "prewarm":
            # background work never spends YouTube API quota
            await self.search(job.get("q", ""), int(job.get("limit") or 5), free_only=True)

    def status(self) -> dict:
        yt = self.providers.get("youtube")
        return {
            "providers": {n: {"up": p.available(), "requests": p.requests, "failures": p.failures, "streak": p.streak,
                              "down_for": max(0, int(p.down_until - time.time()))} for n, p in self.providers.items()},
            "order": self.cfg.providers,
            "cache": {"redis": self.cache.redis_up, "redis_configured": self.cache.redis is not None,
                      "hit_ratio": round(self.cache.hit_ratio, 3), "memory_items": len(self.cache.mem)},
            "youtube": {"remaining_units": yt.keys.remaining_units(), "keys": yt.keys.status()} if yt is not None and hasattr(yt, "keys") else None,
            "inflight": len(self._inflight), "reported": self.reported,
        }
