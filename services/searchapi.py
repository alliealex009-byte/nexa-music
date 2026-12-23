"""Client for the search service (search_api): one cached, de-duplicated search for the whole bot, with fallbacks.

Set with /searchapi in the bot's DM (URL + key are stored in the database, like the other panel settings). When it is
set, the bot asks it first; if it is down, slow or refuses, the bot's built-in search chain takes over, so the service
can never stop the music. Standard library only (blocking calls run in a thread)."""
import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from services.models import Track

log = logging.getLogger("searchapi")
FAILS_TO_REST = 3
REST_SECONDS = 30
REST_MAX_SECONDS = 600
_fails = 0
_streak = 0
_rest_until = 0.0
last_error = ""
stats = {"asked": 0, "answered": 0, "cached": 0, "failed": 0}


def configured() -> bool:
    return bool(config.SEARCHAPI_ENABLED and config.SEARCHAPI_URL)


def usable() -> bool:
    return configured() and time.time() >= _rest_until


def _fetch(path: str, params: dict | None = None, timeout: float = 10, body: dict | None = None):
    url = config.SEARCHAPI_URL.rstrip("/") + path + (("?" + urllib.parse.urlencode(params)) if params else "")
    headers = {"User-Agent": "ria-music"}
    if config.SEARCHAPI_KEY:
        headers["X-API-Key"] = config.SEARCHAPI_KEY
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        return json.loads(r.read() or b"{}")


def _ok():
    global _fails, _streak, last_error
    _fails = _streak = 0
    last_error = ""


def _bad(e: Exception):
    """Three failures in a row = rest; each further rest in a row doubles (30 s -> 10 min); one good answer resets."""
    global _fails, _streak, _rest_until, last_error
    last_error = f"{type(e).__name__}: {e}"[:140]
    _fails += 1
    if _fails >= FAILS_TO_REST:
        _fails = 0
        _streak += 1
        _rest_until = time.time() + min(REST_SECONDS * 2 ** (_streak - 1), REST_MAX_SECONDS)
        log.warning("search service not answering (%s): resting %ss", last_error, int(_rest_until - time.time()))


def to_track(r: dict) -> Track | None:
    url = r.get("url") or ""
    if not url or not r.get("title"):
        return None
    source = "saavn" if url.startswith("saavn:") else "youtube"
    return Track(title=r.get("full_title") or r["title"], url=url, duration=int(r.get("duration") or 0),
                 thumbnail=r.get("thumbnail") or "", source=source, views=int(r.get("views") or 0))


async def search(query: str, limit: int = 5, free_only: bool = False) -> list[Track]:
    """Tracks from the service, [] when it has nothing or is unavailable (the caller then uses its own chain)."""
    if not usable():
        return []
    stats["asked"] += 1
    params = {"q": query, "limit": limit}
    if free_only:
        params["free"] = "1"
    try:
        data = await asyncio.to_thread(_fetch, "/v1/search", params, config.SEARCHAPI_TIMEOUT)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 429):  # the service is fine, it just won't answer this one
            stats["failed"] += 1
            return []
        _bad(e)
        return []
    except Exception as e:  # noqa: BLE001
        _bad(e)
        return []
    _ok()
    tracks = [t for t in (to_track(r) for r in data.get("results") or []) if t]
    if tracks:
        stats["answered"] += 1
        stats["cached"] += 1 if data.get("cached") else 0
    else:
        stats["failed"] += 1
    return tracks


async def prewarm(queries: list[str]) -> int:
    """Ask the service to pre-index these songs in the background (free providers only, never spends YouTube quota)."""
    if not usable() or not queries:
        return 0
    try:
        d = await asyncio.to_thread(_fetch, "/v1/prewarm", None, 10, {"queries": queries[:200]})
        return int(d.get("queued", 0))
    except Exception as e:  # noqa: BLE001
        log.info("prewarm failed: %s", type(e).__name__)
        return 0


async def report(sessions: int, worker_restarts: int = 0) -> None:
    """Gauges the service shows on its Grafana board (concurrent playback sessions, audio worker restarts)."""
    if not usable():
        return
    try:
        await asyncio.to_thread(_fetch, "/v1/report", None, 5, {"sessions": sessions, "worker_restarts": worker_restarts})
    except Exception:  # noqa: BLE001
        pass


async def status_text() -> str:
    if not config.SEARCHAPI_URL:
        return "🔍 Search service: not set (/searchapi set <url> <key>)"
    head = f"🔍 Search service: {'ON' if config.SEARCHAPI_ENABLED else 'OFF'} · {config.SEARCHAPI_URL}"
    try:
        s = await asyncio.to_thread(_fetch, "/v1/status", None, 6)
    except Exception as e:  # noqa: BLE001
        return f"{head}\n❌ not reachable: {type(e).__name__}"
    prov = ", ".join(f"{n} {'✅' if p['up'] else '💤'}" for n, p in s.get("providers", {}).items())
    c = s.get("cache", {})
    yt = s.get("youtube") or {}
    return (f"{head}\nProviders: {prov or '-'}\nCache: Redis {'✅' if c.get('redis') else ('⚠️ down' if c.get('redis_configured') else 'not used')}"
            f" · hit ratio {c.get('hit_ratio', 0):.0%}\n"
            + (f"YouTube quota left today: {yt['remaining_units']} units\n" if yt else "")
            + f"Bot side: asked {stats['asked']}, answered {stats['answered']} ({stats['cached']} from cache), failed {stats['failed']}"
            + (f"\nLast error: {last_error}" if last_error else ""))


async def maintenance_loop(sessions_fn):
    """Every minute tell the service how many groups are playing; every 6 hours ask it to pre-index the popular songs."""
    from database import history

    tick = 0
    while True:
        await asyncio.sleep(60)
        tick += 1
        try:
            await report(int(sessions_fn()))
            if tick % 360 == 1:
                await prewarm(await history.top_global())
        except Exception:  # noqa: BLE001
            log.debug("searchapi maintenance", exc_info=True)
