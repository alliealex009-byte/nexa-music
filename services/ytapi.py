"""Client for our own YouTube API (the yt_api service): search and audio files, with a safe fallback.

Set in the owner panel → 🌐 YT API (URL + key). When it is set, songs are asked from it first; if it is down,
slow or refuses, the bot's built-in yt-dlp path takes over, so the API can never stop the music.
Uses only the standard library (blocking calls run in a thread)."""
import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from services.models import Track

log = logging.getLogger("ytapi")

FAILS_TO_REST = 3
REST_SECONDS = 60       # first rest after repeated failures; each further rest in a row doubles (adaptive) ...
REST_MAX_SECONDS = 900  # ... up to this, and one good answer resets it
LIMIT_REST_SECONDS = 1800
_fails = 0
_streak = 0  # rests in a row without a good answer in between
_rest_until = 0.0
last_error = ""


class YtApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def configured() -> bool:
    return bool(config.YTAPI_URL and config.YTAPI_KEY)


def resting() -> bool:
    return time.time() < _rest_until


def usable() -> bool:
    return configured() and not resting()


def _base() -> str:
    return config.YTAPI_URL.rstrip("/")


def audio_url(vid: str) -> str:
    return f"{_base()}/v1/audio?{urllib.parse.urlencode({'id': vid, 'key': config.YTAPI_KEY})}"


def _fetch(path: str, params: dict, timeout: float, method: str = "GET", body: bytes | None = None,
           headers: dict | None = None) -> dict:
    url = f"{_base()}{path}?{urllib.parse.urlencode(params)}" if params else f"{_base()}{path}"
    hdrs = {"Authorization": f"Bearer {config.YTAPI_KEY}", "User-Agent": "ria-music", **(headers or {})}
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except Exception:  # noqa: BLE001
            msg = ""
        raise YtApiError(e.code, msg or f"HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise YtApiError(0, f"unreachable: {str(getattr(e, 'reason', e))[:80]}")


def _note(exc: YtApiError | None):
    """Track health: 3 real failures in a row (down / timeout / 5xx) rest the API for 5 min; a daily limit for 30 min;
    a rejected key is reported once. A song that simply does not exist (404) is not the API's fault."""
    global _fails, _rest_until, last_error, _streak
    if exc is None:
        _fails, _streak, last_error = 0, 0, ""
        return
    last_error = f"{exc.status or 'down'}: {exc.message}"[:120]
    if exc.status in (400, 404):
        return
    if exc.status == 429:
        _rest_until = time.time() + LIMIT_REST_SECONDS
        return
    if exc.status in (401, 403):
        _rest_until = time.time() + LIMIT_REST_SECONDS
        _alert("🌐 <b>The YouTube API rejected our key.</b> Check owner panel → 🌐 YT API. Songs use the built-in yt-dlp meanwhile.")
        return
    _fails += 1
    if _fails >= FAILS_TO_REST:
        _fails = 0
        _streak += 1
        secs = min(REST_SECONDS * 2 ** (_streak - 1), REST_MAX_SECONDS)
        _rest_until = time.time() + secs
        log.warning("own YouTube API failing (%s); using built-in yt-dlp for %s s", last_error, secs)
        _alert(f"🌐 <b>The YouTube API isn't answering</b> ({last_error}). Using the built-in yt-dlp for "
               f"{max(1, secs // 60)} min, then trying it again by itself.")


def _alert(text: str):
    try:
        from services import alerts
        alerts.fire(text, key="ytapi_down", every=3600)
    except Exception:  # noqa: BLE001
        pass


async def _call(path: str, params: dict, timeout: float) -> dict:
    try:
        data = await asyncio.to_thread(_fetch, path, params, timeout)
    except YtApiError as e:
        _note(e)
        raise
    _note(None)
    return data


async def prepare(vid: str, timeout: float = 150) -> str:
    """Make the API download (or find in its cache) the song, then return the URL ffmpeg can play."""
    await _call("/v1/prepare", {"id": vid}, timeout)
    return audio_url(vid)


async def search(query: str, limit: int = 5) -> list[Track]:
    data = await _call("/v1/search", {"q": query, "limit": limit}, 15)
    out = []
    for r in data.get("results") or []:
        if r.get("id"):
            out.append(Track(title=r.get("title") or "Unknown", url=f"https://www.youtube.com/watch?v={r['id']}",
                             duration=int(r.get("duration") or 0), thumbnail=r.get("thumbnail", ""),
                             views=int(r.get("views") or 0)))
    return out


async def test() -> str:
    """For the owner panel: reach the service, check the key and fetch real data."""
    if not configured():
        return "❌ Not set up yet: add the URL and the key."
    try:
        health = await asyncio.to_thread(_fetch, "/health", {}, 10)
    except YtApiError as e:
        return f"❌ Can't reach the API ({e.message})."
    try:
        t0 = time.time()
        data = await asyncio.to_thread(_fetch, "/v1/search", {"q": "believer imagine dragons", "limit": 1}, 40)
    except YtApiError as e:
        if e.status in (401, 403):
            return "❌ The API answered but rejected the key."
        return f"⚠️ The API is up but a search failed ({e.message})."
    n = len(data.get("results") or [])
    global _rest_until, _fails, _streak
    _rest_until, _fails, _streak = 0.0, 0, 0
    return (f"✅ Working — search returned {n} result(s) in {time.time() - t0:.1f}s. "
            f"Cache: {health.get('cached_files', '?')} songs, {health.get('cache_mb', '?')} MB · "
            f"cookies {('✅ ' + str(health.get('cookies')) + ' account(s)') if health.get('cookies') else '—'} · proxies {health.get('proxies', 0)}.")


def status_line() -> str:
    if not configured():
        return "not set up"
    if resting():
        return f"resting after errors ({last_error or 'limit'}) — the built-in yt-dlp is used"
    return "active — asked first for every YouTube song"


async def _admin(method: str, path: str, body: bytes | None = None) -> dict:
    if not config.YTAPI_ADMIN:
        raise YtApiError(403, "admin token not set (owner panel → 🌐 YT API → 🔐 Admin token)")
    return await asyncio.to_thread(_fetch, path, {}, 30, method, body,
                                   {"X-Admin-Token": config.YTAPI_ADMIN, "Content-Type": "text/plain"})


async def upload_cookies(text: str, slot: int = 1) -> str:
    """Send a cookies.txt to the API (its own cookies, apart from the bot's)."""
    try:
        data = await _admin("POST", f"/admin/cookies?slot={slot}", text.encode("utf-8"))
    except YtApiError as e:
        if e.status == 403 and config.YTAPI_ADMIN:
            return "❌ The API refused the admin token. Use the ADMIN_TOKEN from your docker-compose.yml."
        return f"❌ {e.message}"
    return f"✅ Saved {data.get('cookies', '?')} cookies in the API (account {slot}). It uses them from the next song."


async def remove_cookies() -> str:
    try:
        await _admin("DELETE", "/admin/cookies")
    except YtApiError as e:
        return f"❌ {e.message}"
    return "🗑 The API's cookies were removed."


async def diag() -> str:
    """One line for /diag (reaches the service, checks the key; costs no quota)."""
    if not configured():
        return "ℹ️ Own YouTube API: not set up (owner panel → 🌐 YT API)"
    try:
        t0 = time.time()
        me = await asyncio.to_thread(_fetch, "/v1/me", {}, 10)
    except YtApiError as e:
        if e.status in (401, 403):
            return "❌ Own YouTube API: the key was rejected"
        return f"❌ Own YouTube API: not reachable ({e.message}) — the built-in yt-dlp is used"
    ms = int((time.time() - t0) * 1000)
    state = f" · ⏸ resting after errors ({last_error or 'unknown'}), yt-dlp is used" if resting() else ""
    return (f"✅ Own YouTube API: reachable ({ms} ms) · {me.get('used_today', 0)} requests today (limit {me.get('daily_limit', '?')}/day) · {me.get('used_total', me.get('used_today', 0))} in total · "
            f"cookies {'✅' if me.get('cookies') else 'none'} · {me.get('cached_files', 0)} songs cached{state}")
