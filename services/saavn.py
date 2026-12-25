"""JioSaavn via an unofficial API. Parsing is tolerant of the two common response styles."""
import html
import logging

import aiohttp

import config
from services.models import Track

log = logging.getLogger("saavn")
QUALITY_ORDER = ("320kbps", "160kbps", "96kbps", "48kbps", "12kbps")


def _s(v) -> str:
    return html.unescape(str(v or ""))


def _download_url(song: dict) -> str:
    links = song.get("downloadUrl") or song.get("download_url") or []
    if isinstance(links, str):
        return links
    best = {}
    for item in links:
        if isinstance(item, dict):
            q = item.get("quality") or item.get("bitrate") or ""
            best[str(q)] = item.get("url") or item.get("link") or ""
    for q in QUALITY_ORDER:
        if best.get(q):
            return best[q]
    return next((u for u in best.values() if u), "")


def _artist(song: dict) -> str:
    a = song.get("artists")
    if isinstance(a, dict):
        names = [x.get("name", "") for x in (a.get("primary") or a.get("all") or [])]
        return ", ".join(n for n in names if n)
    return _s(song.get("primary_artists") or song.get("singers") or song.get("artist"))


def _image(song: dict) -> str:
    img = song.get("image")
    if isinstance(img, list) and img:
        last = img[-1]
        return last.get("url", "") if isinstance(last, dict) else str(last)
    return str(img or "")


def to_track(song: dict) -> Track | None:
    sid = song.get("id")
    if not sid:
        return None
    artist = _artist(song)
    name = _s(song.get("name") or song.get("title") or song.get("song"))
    title = f"{artist} - {name}" if artist else name
    def _num(v) -> int:
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            return 0

    return Track(
        title=title or "Unknown",
        url=f"saavn:{sid}",
        duration=_num(song.get("duration")),
        thumbnail=_image(song),
        source="saavn",
        stream_url=_download_url(song),
        language=_s(song.get("language")).strip().lower(),
        year=_num(song.get("year")),
        plays=_num(song.get("playCount") or song.get("play_count")),
    )


_good: str | None = None  # last host that answered


def _bases() -> list[str]:
    bases = list(config.SAAVN_API_BASES)
    if _good in bases:
        bases.remove(_good)
        bases.insert(0, _good)
    return bases


def _public(base: str) -> bool:
    """True for internet hosts; a docker service name (jiosaavn-api), localhost or a private IP never uses the proxy."""
    from urllib.parse import urlparse

    host = urlparse(base).hostname or ""
    if "." not in host or host.startswith(("10.", "127.", "192.168.", "172.")):
        return False
    return True


def _connector(base: str):
    if not config.SAAVN_PROXY or not _public(base):
        return None
    try:
        from aiohttp_socks import ProxyConnector

        return ProxyConnector.from_url(config.SAAVN_PROXY, rdns=True)
    except Exception as e:
        log.info("saavn proxy unusable: %s", type(e).__name__)
        return None


async def _get(path: str, params: dict):
    """Try every configured host in turn; raise the last error if none answers."""
    global _good
    last: Exception | None = None
    timeout = aiohttp.ClientTimeout(total=15)
    for base in _bases():
        try:
            async with aiohttp.ClientSession(timeout=timeout, connector=_connector(base)) as s:
                async with s.get(f"{base}{path}", params=params) as r:
                    r.raise_for_status()
                    data = await r.json(content_type=None)
            _good = base
            return data
        except Exception as e:
            last = e
            log.info("saavn host %s failed: %s", base, type(e).__name__)
    raise last or RuntimeError("no JioSaavn API host configured")


def _results(data) -> list[dict]:
    if isinstance(data, dict):
        inner = data.get("data", data)
        if isinstance(inner, dict):
            for k in ("results", "songs"):
                if isinstance(inner.get(k), list):
                    return inner[k]
                if isinstance(inner.get(k), dict) and isinstance(inner[k].get("data"), list):
                    return inner[k]["data"]
        if isinstance(inner, list):
            return inner
    if isinstance(data, list):
        return data
    return []


async def search(query: str, limit: int = 5) -> list[Track]:
    return (await search_checked(query, limit))[0]


async def search_checked(query: str, limit: int = 5, page: int = 0) -> tuple[list[Track], bool]:
    """(tracks, answered). answered=False means no JioSaavn host replied (down/limited), as opposed to 'no such song'."""
    try:
        if config.SAAVN_API_STYLE == "legacy":
            data = await _get("/result/", {"query": query, "lyrics": "false"})
        else:
            params = {"query": query, "limit": limit}
            if page:
                params["page"] = page
            data = await _get("/search/songs", params)
    except Exception as e:
        log.info("saavn search failed: %s", type(e).__name__)
        return [], False
    out = [t for t in (to_track(s) for s in _results(data)[:limit]) if t]
    return out, True


async def suggestions(song_id: str, limit: int = 10) -> list[Track]:
    """JioSaavn's own 'songs like this' list (needs the newer API style; empty on the legacy one)."""
    if config.SAAVN_API_STYLE == "legacy" or not song_id:
        return []
    try:
        data = await _get(f"/songs/{song_id}/suggestions", {"limit": limit})
    except Exception as e:
        log.info("saavn suggestions failed: %s", type(e).__name__)
        return []
    return [t for t in (to_track(x) for x in _results(data)[:limit]) if t and t.stream_url]


async def from_link(link: str) -> Track | None:
    try:
        if config.SAAVN_API_STYLE == "legacy":
            data = await _get("/song/", {"query": link, "lyrics": "false"})
            items = _results(data) or ([data] if isinstance(data, dict) else [])
        else:
            data = await _get("/songs", {"link": link})
            items = _results(data)
    except Exception as e:
        log.info("saavn link failed: %s", type(e).__name__)
        return None
    return to_track(items[0]) if items else None


async def stream_url(track_id: str) -> str:
    """Fresh direct URL for a song id (stored URLs expire)."""
    try:
        if config.SAAVN_API_STYLE == "legacy":
            data = await _get("/song/get/", {"id": track_id})
            items = _results(data) or ([data] if isinstance(data, dict) else [])
        else:
            data = await _get(f"/songs/{track_id}", {})
            items = _results(data)
        return _download_url(items[0]) if items else ""
    except Exception as e:
        log.info("saavn stream failed: %s", type(e).__name__)
        return ""
