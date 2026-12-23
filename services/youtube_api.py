"""YouTube Data API v3 search with key rotation (quota-aware)."""
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import aiohttp

import config
from database import credentials as cred
from services.models import Track

log = logging.getLogger("ytapi")
BASE = "https://www.googleapis.com/youtube/v3"
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
INVALID_REASONS = {"keyInvalid", "API_KEY_INVALID", "accessNotConfigured", "ipRefererBlocked", "forbidden"}


def next_reset() -> datetime:
    """Quota resets at midnight Pacific; 08:05 UTC is safely after that all year."""
    now = datetime.now(timezone.utc)
    target = now.replace(hour=8, minute=5, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


_COST = {"search": 100}  # quota units per call; everything else we use costs 1
usage = {"reset": None, "units": 0, "searches": 0, "calls": 0}


def _count(path: str):
    """Rough count of today's quota use (all keys together), for the diagnostics. Resets with Google's quota."""
    now = datetime.now(timezone.utc)
    if usage["reset"] is None or now >= usage["reset"]:
        usage.update(reset=next_reset(), units=0, searches=0, calls=0)
    usage["units"] += _COST.get(path, 1)
    usage["calls"] += 1
    if path == "search":
        usage["searches"] += 1


def usage_text() -> str:
    _count_fresh()
    return f"~{usage['searches']} searches / ~{usage['units']} units used today (each key allows 10,000 a day; a search costs 100)"


def _count_fresh():
    now = datetime.now(timezone.utc)
    if usage["reset"] is not None and now >= usage["reset"]:
        usage.update(reset=None, units=0, searches=0, calls=0)


_cool_until = 0.0   # a temporary problem (network / 5xx) on the API side: wait instead of hammering it
_cool_streak = 0
_META_TTL = 24 * 3600
_meta: dict[str, tuple[float, object]] = {}


def _cooling() -> bool:
    return time.time() < _cool_until


def _trip():
    """Adaptive cooldown: 15 s, 30 s, 60 s ... up to 10 min while the problem lasts; one good answer resets it."""
    global _cool_until, _cool_streak
    _cool_streak += 1
    _cool_until = time.time() + min(15 * 2 ** (_cool_streak - 1), 600)


def _ok():
    global _cool_streak, _cool_until
    _cool_streak, _cool_until = 0, 0.0


async def _meta_get(vid: str, kind: str):
    hit = _meta.get(f"{kind}:{vid}")
    if hit and time.time() - hit[0] < _META_TTL:
        return hit[1]
    try:
        from database import search_cache

        val = await search_cache.get_json(f"meta:{kind}:{vid}")
    except Exception:  # noqa: BLE001
        val = None
    if val:
        _meta[f"{kind}:{vid}"] = (time.time(), val)
    return val


async def _meta_put(vid: str, kind: str, value):
    _meta[f"{kind}:{vid}"] = (time.time(), value)
    if len(_meta) > 2000:
        _meta.pop(next(iter(_meta)))
    try:
        from database import search_cache

        await search_cache.put_json(f"meta:{kind}:{vid}", value)
    except Exception:  # noqa: BLE001
        pass


def iso_seconds(value: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


class KeyProblem(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(detail)
        self.kind = kind  # quota | invalid | other


async def _get(path: str, params: dict, key: str) -> dict:
    _count(path)
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(f"{BASE}/{path}", params={**params, "key": key}) as r:
            data = await r.json(content_type=None)
            if r.status == 200:
                return data
    err = (data or {}).get("error", {})
    reasons = {e.get("reason") for e in err.get("errors", [])}
    status = (err.get("status") or "").upper()
    if reasons & QUOTA_REASONS or status == "RESOURCE_EXHAUSTED":
        raise KeyProblem("quota", err.get("message", ""))
    if reasons & INVALID_REASONS or "API key not valid" in err.get("message", ""):
        raise KeyProblem("invalid", err.get("message", ""))
    raise KeyProblem("other", err.get("message", f"HTTP {r.status}"))


async def validate_key(key: str) -> tuple[bool, str]:
    """Cheap check (1 quota unit) used when the owner adds a key."""
    try:
        await _get("videos", {"part": "id", "id": "dQw4w9WgXcQ"}, key)
        return True, "ok"
    except KeyProblem as e:
        if e.kind == "quota":
            return True, "valid but today's quota is already used up"
        return False, str(e) or e.kind
    except Exception as e:
        return False, type(e).__name__


async def _search_with(key: str, query: str, limit: int) -> list[Track]:
    data = await _get(
        "search",
        {"part": "snippet", "q": query, "type": "video", "maxResults": limit, "videoCategoryId": "10"},
        key,
    )
    ids = [i["id"]["videoId"] for i in data.get("items", []) if i.get("id", {}).get("videoId")]
    if not ids:  # (no second search without the music category: that would cost another 100 units)
        return []
    details = await _get("videos", {"part": "contentDetails,snippet,statistics", "id": ",".join(ids)}, key)
    tracks = []
    for v in details.get("items", []):
        sn = v["snippet"]
        thumbs = sn.get("thumbnails", {})
        thumb = (thumbs.get("high") or thumbs.get("default") or {}).get("url", "")
        tracks.append(
            Track(
                title=html.unescape(sn.get("title", "Unknown")),
                url=f"https://www.youtube.com/watch?v={v['id']}",
                duration=iso_seconds(v["contentDetails"].get("duration", "")),
                thumbnail=thumb,
                views=int((v.get("statistics") or {}).get("viewCount") or 0),
            )
        )
    order = {i: n for n, i in enumerate(ids)}
    tracks.sort(key=lambda t: order.get(t.url.rsplit("=", 1)[-1], 99))
    return tracks


async def search(query: str, limit: int = 5) -> list[Track] | None:
    """Search via the API. Returns None when no key could serve the request (caller falls back)."""
    if _cooling():
        return None
    keys = await cred.usable_keys()
    for key_id, key in keys:
        try:
            found = await _search_with(key, query, limit)
            _ok()
            return found
        except KeyProblem as e:
            if e.kind == "quota":
                await cred.mark_exhausted(key_id, next_reset())
                log.warning("YouTube API key #%s quota exhausted", key_id)
            elif e.kind == "invalid":
                await cred.mark_invalid(key_id)
                log.warning("YouTube API key #%s invalid", key_id)
            else:
                log.warning("YouTube API error (key #%s): %s", key_id, e)
                _trip()
                return None
        except Exception as e:
            log.warning("YouTube API request failed: %s", type(e).__name__)
            _trip()
            return None
    return None


async def video(video_id: str) -> Track | None:
    """Title/duration/thumbnail of one video through the API (no yt-dlp, so it works even when YouTube blocks us)."""
    cached = await _meta_get(video_id, "video")
    if cached:
        return Track(**cached)
    if _cooling():
        return None
    for key_id, key in await cred.usable_keys():
        try:
            data = await _get("videos", {"part": "contentDetails,snippet", "id": video_id}, key)
        except KeyProblem as e:
            if e.kind == "quota":
                await cred.mark_exhausted(key_id, next_reset())
            elif e.kind == "invalid":
                await cred.mark_invalid(key_id)
            else:
                _trip()
                return None
            continue
        except Exception:
            _trip()
            return None
        items = data.get("items") or []
        if not items:
            return None
        v = items[0]
        sn = v["snippet"]
        thumbs = sn.get("thumbnails", {})
        track = Track(
            title=html.unescape(sn.get("title", "Unknown")),
            url=f"https://www.youtube.com/watch?v={video_id}",
            duration=iso_seconds(v["contentDetails"].get("duration", "")),
            thumbnail=(thumbs.get("high") or thumbs.get("default") or {}).get("url", ""),
        )
        _ok()
        await _meta_put(video_id, "video", {"title": track.title, "url": track.url, "duration": track.duration,
                                            "thumbnail": track.thumbnail})
        return track
    return None


async def oembed(video_id: str) -> Track | None:
    """Keyless fallback: title + thumbnail from YouTube's oEmbed endpoint."""
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get("https://www.youtube.com/oembed",
                             params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"}) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
    except Exception:
        return None
    t = Track(title=html.unescape(data.get("title", "Unknown")), url=f"https://www.youtube.com/watch?v={video_id}",
              thumbnail=data.get("thumbnail_url", ""))
    t.channel = data.get("author_name", "")  # plain attribute: only the song page reads it
    return t


async def details(video_id: str) -> dict | None:
    """Everything the song page shows: title, length, views, upload time, channel, cover. API first, oEmbed as backup."""
    cached = await _meta_get(video_id, "details")
    if cached:
        return cached
    from services import vault

    try:  # a stored song needs no lookup at all
        stored = await vault.details(video_id)
    except Exception:  # noqa: BLE001
        stored = None
    if stored:
        return stored
    use_keys = config.YT_KEYS_MODE == "first"  # the song page never spends API quota unless the owner chose keys-first
    for key_id, key in ([] if (_cooling() or not use_keys) else await cred.usable_keys()):
        try:
            data = await _get("videos", {"part": "contentDetails,snippet,statistics", "id": video_id}, key)
        except KeyProblem as e:
            if e.kind == "quota":
                await cred.mark_exhausted(key_id, next_reset())
            elif e.kind == "invalid":
                await cred.mark_invalid(key_id)
            else:
                _trip()
                break
            continue
        except Exception:
            _trip()
            break
        items = data.get("items") or []
        if items:
            v = items[0]
            sn = v["snippet"]
            thumbs = sn.get("thumbnails", {})
            out = {"title": html.unescape(sn.get("title", "Unknown")), "channel": sn.get("channelTitle", ""),
                   "published": sn.get("publishedAt", ""),
                   "duration": iso_seconds(v["contentDetails"].get("duration", "")),
                   "views": int((v.get("statistics") or {}).get("viewCount") or 0),
                   "thumbnail": (thumbs.get("maxres") or thumbs.get("high") or thumbs.get("default") or {}).get("url", "")}
            _ok()
            await _meta_put(video_id, "details", out)
            return out
        break
    t = await oembed(video_id)
    if not t:
        return None
    return {"title": t.title, "channel": getattr(t, "channel", ""), "published": "", "duration": 0, "views": 0,
            "thumbnail": t.thumbnail}
