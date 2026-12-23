"""Independent provider adapters. Each one turns a text query into a list of hits and manages its own health:
a failing provider is skipped for a growing time (30 s, 60 s ... 5 min) and tried again by itself; an empty answer
is not a failure."""
import asyncio
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from search_api.keys import OTHER_COST, SEARCH_COST, KeyManager
from search_api.models import split_title, track_id

log = logging.getLogger("search_api.providers")


class ProviderDown(Exception):
    """The provider cannot be used right now (no keys left, not configured...). Not counted as a failure."""


def iso_seconds(value: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def hit(provider: str, provider_id: str, title: str, artist: str = "", duration: int = 0, url: str = "",
        thumbnail: str = "", views: int = 0, source: str = "youtube") -> dict:
    a, song = split_title(title, artist)
    return {"track_id": track_id(title, artist), "title": html.unescape(title or "Unknown"), "artist": a or artist,
            "duration": int(duration or 0), "url": url, "thumbnail": thumbnail, "views": int(views or 0),
            "provider": provider, "provider_id": provider_id, "source": source,
            "full_title": html.unescape(f"{artist} - {title}" if artist and not title.lower().startswith(artist.lower().split(",")[0]) else title)}


class Provider:
    name = "provider"
    timeout = 12.0
    cost_free = True  # False for providers that spend a quota

    def __init__(self, base_cooldown: float = 30.0, max_cooldown: float = 300.0):
        self.base_cooldown, self.max_cooldown = base_cooldown, max_cooldown
        self.down_until = 0.0
        self.streak = 0
        self.requests = 0
        self.failures = 0

    def available(self) -> bool:
        return time.time() >= self.down_until

    def up(self) -> bool:
        return self.available()

    async def _search(self, q: str, limit: int) -> list[dict]:
        raise NotImplementedError

    async def call(self, q: str, limit: int) -> list[dict]:
        """Raises ProviderDown / Exception on failure (cooldown set); returns [] when it simply found nothing."""
        self.requests += 1
        started = time.time()
        try:
            res = await asyncio.wait_for(self._search(q, limit), self.timeout)
        except ProviderDown:
            raise
        except Exception:
            self.failures += 1
            if self.down_until > started:  # it was already put to rest while this call was running (a burst of
                raise                       # parallel calls failing together counts as ONE failure, not a hundred)
            self.streak += 1
            self.down_until = time.time() + min(self.base_cooldown * 2 ** (self.streak - 1), self.max_cooldown)
            raise
        self.streak = 0
        self.down_until = 0.0
        return res


def _get_json(url: str, timeout: float, headers: dict | None = None):
    req = urllib.request.Request(url, headers={"User-Agent": "nexa-search", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


class JioSaavn(Provider):
    name = "jiosaavn"

    def __init__(self, bases: list[str], style: str = "new", **kw):
        super().__init__(**kw)
        self.bases = [b.rstrip("/") for b in bases if b]
        self.style = style
        self._good: str | None = None

    @staticmethod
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
        return data if isinstance(data, list) else []

    @staticmethod
    def _artist(song: dict) -> str:
        a = song.get("artists")
        if isinstance(a, dict):
            return ", ".join(x.get("name", "") for x in (a.get("primary") or a.get("all") or []) if x.get("name"))
        return html.unescape(str(song.get("primary_artists") or song.get("singers") or song.get("artist") or ""))

    @staticmethod
    def _image(song: dict) -> str:
        img = song.get("image")
        if isinstance(img, list) and img:
            last = img[-1]
            return last.get("url", "") if isinstance(last, dict) else str(last)
        return str(img or "")

    async def _search(self, q: str, limit: int) -> list[dict]:
        if not self.bases:
            raise ProviderDown("no JioSaavn API configured")
        order = ([self._good] if self._good in self.bases else []) + [b for b in self.bases if b != self._good]
        last: Exception | None = None
        for base in order:
            url = (f"{base}/result/?{urllib.parse.urlencode({'query': q, 'lyrics': 'false'})}" if self.style == "legacy"
                   else f"{base}/search/songs?{urllib.parse.urlencode({'query': q, 'limit': limit})}")
            try:
                data = await asyncio.to_thread(_get_json, url, self.timeout - 1)
            except Exception as e:  # noqa: BLE001
                last = e
                continue
            self._good = base
            out = []
            for s in self._results(data)[:limit]:
                sid = s.get("id")
                if not sid:
                    continue
                name = html.unescape(str(s.get("name") or s.get("title") or s.get("song") or ""))
                out.append(hit("jiosaavn", str(sid), name, self._artist(s), int(s.get("duration") or 0), f"saavn:{sid}",
                               self._image(s), source="saavn"))
            return out
        raise last or RuntimeError("no JioSaavn host answered")


class YouTubeApi(Provider):
    """The official API, used under the key manager. A search is 100 quota units, so it is a controlled fallback."""
    name = "youtube"
    cost_free = False
    BASE = "https://www.googleapis.com/youtube/v3"

    def __init__(self, keys: KeyManager, base_url: str = "", **kw):
        super().__init__(**kw)
        self.keys = keys
        self.base = (base_url or self.BASE).rstrip("/")

    def available(self) -> bool:  # no usable key = quota is gone: stop calling the API until the reset
        return super().available() and bool(self.keys.usable())

    def _call(self, path: str, params: dict, key: str):
        try:
            return _get_json(f"{self.base}/{path}?{urllib.parse.urlencode({**params, 'key': key})}", self.timeout - 2)
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"{}")
            except Exception:  # noqa: BLE001
                body = {}
            err = body.get("error", {})
            reasons = {x.get("reason") for x in err.get("errors", [])}
            msg = err.get("message", "")
            if reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"} or err.get("status") == "RESOURCE_EXHAUSTED":
                raise _KeyQuota() from None
            if reasons & {"keyInvalid", "API_KEY_INVALID", "accessNotConfigured", "ipRefererBlocked"} or "API key not valid" in msg:
                raise _KeyInvalid() from None
            raise RuntimeError(f"YouTube API {e.code}: {msg[:80]}") from None

    async def _search(self, q: str, limit: int) -> list[dict]:
        keys = self.keys.usable()
        if not keys:
            raise ProviderDown("YouTube API quota is used up")
        for key in keys:
            try:
                self.keys.add_units(key, SEARCH_COST)
                data = await asyncio.to_thread(self._call, "search", {"part": "snippet", "q": q, "type": "video",
                                                                       "maxResults": limit, "videoCategoryId": "10"}, key)
                ids = [i["id"]["videoId"] for i in data.get("items", []) if i.get("id", {}).get("videoId")]
                if not ids:
                    return []
                self.keys.add_units(key, OTHER_COST)
                det = await asyncio.to_thread(self._call, "videos", {"part": "contentDetails,snippet,statistics", "id": ",".join(ids)}, key)
                by = {v["id"]: v for v in det.get("items", [])}
                out = []
                for vid in ids:
                    v = by.get(vid)
                    if not v:
                        continue
                    sn = v["snippet"]
                    th = sn.get("thumbnails", {})
                    out.append(hit("youtube", vid, html.unescape(sn.get("title", "Unknown")), "",
                                   iso_seconds(v["contentDetails"].get("duration", "")), f"https://www.youtube.com/watch?v={vid}",
                                   (th.get("high") or th.get("default") or {}).get("url", ""),
                                   int((v.get("statistics") or {}).get("viewCount") or 0)))
                return out
            except _KeyQuota:
                fresh = key in self.keys.usable()
                self.keys.mark_exhausted(key)
                if fresh:  # log the change once, not once per request that raced into it
                    log.warning("YouTube key …%s: quota exhausted", key[-4:])
            except _KeyInvalid:
                fresh = key in self.keys.usable()
                self.keys.mark_invalid(key)
                if fresh:
                    log.warning("YouTube key …%s: invalid", key[-4:])
        raise ProviderDown("YouTube API quota is used up")


class _KeyQuota(Exception):
    pass


class _KeyInvalid(Exception):
    pass


class YtDlpSearch(Provider):
    """yt-dlp search: YouTube ('ytsearch') or SoundCloud ('scsearch'). No API key and no quota."""

    def __init__(self, name: str = "yt-dlp", prefix: str = "ytsearch", extract=None, **kw):
        super().__init__(**kw)
        self.name = name
        self.prefix = prefix
        self.timeout = 25.0
        self._extract = extract or self._default_extract

    @staticmethod
    def _default_extract(query: str) -> dict:
        import yt_dlp

        with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True, "extract_flat": True, "noplaylist": True,
                               "socket_timeout": 15}) as ydl:
            return ydl.extract_info(query, download=False)

    async def _search(self, q: str, limit: int) -> list[dict]:
        info = await asyncio.to_thread(self._extract, f"{self.prefix}{limit}:{q}")
        out = []
        for e in (info or {}).get("entries") or []:
            if not e:
                continue
            vid = e.get("id") or ""
            url = e.get("webpage_url") or e.get("url") or ""
            if self.prefix == "ytsearch":
                if not re.fullmatch(r"[\w-]{11}", vid):
                    continue
                url = f"https://www.youtube.com/watch?v={vid}"
            if not url:
                continue
            thumb = e.get("thumbnail") or ((e.get("thumbnails") or [{}])[-1].get("url", "") if e.get("thumbnails") else "")
            out.append(hit(self.name, vid or url, e.get("title") or "Unknown", e.get("uploader") if self.prefix == "scsearch" else "",
                           int(e.get("duration") or 0), url, thumb or "", int(e.get("view_count") or 0)))
        return out
