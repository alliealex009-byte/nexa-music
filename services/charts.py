"""YouTube Charts (charts.youtube.com) fetched by the workers themselves, in the background.

Every chart row already carries the title, the artists and the YouTube video id, so the songs go straight into the bulk queue under phase 0 —
ahead of the year sweep and the artist crawl. The normal catalogue starts only when every chart in the list has been fetched.

Requests go out through your Cloudflare Workers (CF_PROXY_URLS, rotating, secret in CF_PROXY_SECRET) and fall back to a direct request.
The relay is used ONLY for these chart requests (see tools/cloudflare_relay.js): it cannot carry audio downloads.
"""
import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
from itertools import count

import aiohttp

from services import bulk, rstore

log = logging.getLogger(__name__)

# The public key the charts web page itself sends (not a secret; same for everybody). Override with YTM_CHARTS_KEY if YouTube changes it.
KEY = os.getenv("YTM_CHARTS_KEY") or "AIzaSyCzEW7JUJdSql0-2V4tHUb6laYm4iAE_dM"
VERSIONS = ("2.0", "0.2")  # client versions that were seen working; the second is tried when the first is refused


def api() -> str:
    return "https://charts.youtube.com/youtubei/v1/browse?alt=json&key=" + urllib.parse.quote(KEY, safe="")

DEFAULT_URLS = ("https://charts.youtube.com/charts/TopSongs/in/weekly/,"
                "https://charts.youtube.com/charts/TopSongs/in/,"
                "https://charts.youtube.com/charts/TopSongs/")
REFRESH = 7 * 86400
DONE = bulk.P + "charts_done"  # hash: chart key -> unix time fetched
FAILS = bulk.P + "charts_fail"
_TYPES = {"topsongs": "TRACKS", "topvideos": "VIDEOS"}
_rr = count()


def urls() -> list[str]:
    raw = os.getenv("YTM_CHARTS_URLS") or DEFAULT_URLS
    return [u.strip() for u in raw.split(",") if u.strip()]


def parse_url(url: str) -> dict | None:
    """https://charts.youtube.com/charts/TopSongs/in/weekly/20261217 -> type TRACKS, country in, period weekly. A date in the link is
    accepted but the chart that answers is the current one for that country/period (the chart API is asked for the latest week)."""
    m = re.search(r"/charts/([A-Za-z]+)(?:/([A-Za-z]{2}|global))?(?:/(weekly|daily))?", url)
    if not m or m.group(1).lower() not in _TYPES:
        return None
    return {"type": _TYPES[m.group(1).lower()], "country": (m.group(2) or "global").lower(),
            "period": (m.group(3) or "weekly").upper()}


def chart_key(c: dict) -> str:
    return f"{c['type']}:{c['country']}:{c['period']}"


def body(c: dict, version: str = "2.0") -> dict:
    """What the charts web page sends: the chart choice is a URL-style string ('query'), not separate fields."""
    gl = c["country"].upper() if c["country"] != "global" else "US"
    cid = "weekly:0:0" + (f":{c['country']}" if c["country"] != "global" else "")
    q = f"chart_params_type=WEEK&perspective=CHART&flags=viral_video_chart&selected_chart={c['type']}&chart_params_id={cid}"
    return {"context": {"client": {"clientName": "WEB_MUSIC_ANALYTICS", "clientVersion": version, "hl": "en", "gl": gl, "theme": "MUSIC"},
                        "capabilities": {}, "query": q},
            "browseId": "FEmusic_analytics_charts_home", "query": q}


def _text(v) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        if v.get("simpleText"):
            return str(v["simpleText"]).strip()
        if v.get("runs"):
            return "".join(str(r.get("text", "")) for r in v["runs"]).strip()
        return _text(v.get("text") or v.get("name") or "")
    return ""


def harvest(data) -> list[dict]:
    """Walk the whole answer for track objects: anything with a YouTube video id and a name. Tolerant on purpose (the API has no public
    description). Returns [{'id','t','a': [artists]}] in the order they appear, each video once."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(x):
        if isinstance(x, dict):
            vid = x.get("encryptedVideoId") or x.get("videoId") or ""
            title = _text(x.get("name") or x.get("title") or x.get("trackName"))
            if isinstance(vid, str) and re.fullmatch(r"[\w-]{11}", vid) and title and vid not in seen:
                arts = x.get("artists") or x.get("artistNames") or []
                names = [_text(a) for a in arts] if isinstance(arts, list) else [_text(arts)]
                names = [n for n in names if n]
                if names:
                    seen.add(vid)
                    out.append({"id": vid, "t": title, "a": names})
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(data)
    return out


def relays() -> list[str]:
    return [u.strip() for u in (os.getenv("CF_PROXY_URLS") or "").split(",") if u.strip()]


async def fetch_json(c: dict, post=None) -> dict:
    """Ask one Cloudflare relay after the other (rotating start), then directly. post(url, headers, json) is replaceable for tests."""
    secret = os.getenv("CF_PROXY_SECRET", "")

    async def _post(url, headers, payload):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
            async with s.post(url, headers=headers, json=payload) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                return await r.json(content_type=None)

    post = post or _post
    hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Origin": "https://charts.youtube.com",
           "Referer": "https://charts.youtube.com/"}
    rl = relays()
    order = [(rl[(next(_rr) + i) % len(rl)], True) for i in range(len(rl))] if rl else []
    order.append((api(), False))
    errs: list[str] = []
    for n, (target, via) in enumerate(order, 1):
        for ver in VERSIONS:
            try:
                if via:
                    url = target + ("&" if "?" in target else "?") + "url=" + urllib.parse.quote(api(), safe="")
                    return await post(url, dict(hdr, **{"X-Proxy-Secret": secret}), body(c, ver))
                return await post(target, hdr, body(c, ver))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                errs.append(f"{'relay ' + str(n) if via else 'direct'} v{ver}: {str(e)[:30]}")
    raise RuntimeError("; ".join(errs) or "nothing tried")


async def step(ytm=None, post=None, gap: float = 1.0, year: int | None = None) -> str | None:
    """Fetch ONE chart that is missing or older than a week and queue its songs (phase 0). None = every chart is up to date."""
    from datetime import datetime, timezone

    ytm = ytm or bulk._ytm
    year = year or datetime.now(timezone.utc).year
    charts, seen = [], set()
    for u in urls():
        c = parse_url(u)
        if c and chart_key(c) not in seen:
            seen.add(chart_key(c))
            charts.append(c)
    now = time.time()
    for c in charts:
        key = chart_key(c)
        last = float(rstore.s(await rstore.call("HGET", DONE, key)) or 0)
        if last and now - last < REFRESH:
            continue
        try:
            rows = harvest(await fetch_json(c, post))
            if not rows:
                raise RuntimeError("the answer held no songs")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            if int(await rstore.call("INCR", FAILS + ":" + key)) < 3:
                raise RuntimeError(f"chart {key} failed ({e}), will retry")
            await rstore.call("DEL", FAILS + ":" + key)
            await rstore.call("HSET", DONE, key, str(now - REFRESH + 86400))  # give up for a day
            return f"chart {key}: gave up for today ({e}); use /chart with a CSV instead"
        new = known = bad = 0
        for i, r in enumerate(rows, 1):
            rec = None
            try:
                det = ((await ytm("get_song", r["id"])) or {}).get("videoDetails") or {}
                d = int(det.get("lengthSeconds") or 0)
                thumbs = (det.get("thumbnail") or {}).get("thumbnails") or [{}]
                rec = bulk.parse_track({"videoId": r["id"], "title": r["t"], "artists": [{"name": n} for n in r["a"]],
                                        "duration_seconds": d, "thumbnails": thumbs}, year=year)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                rec = None
            if not rec:
                bad += 1
            else:
                rec["p"] = 0
                rec["g"] = 1 if c["country"] == "global" else 0
                res = await bulk.enqueue(rec)
                new += res == 1
                known += res != 1
            await asyncio.sleep(gap)
        await rstore.call("HSET", DONE, key, str(now))
        await rstore.call("DEL", FAILS + ":" + key)
        return f"chart {key}: {len(rows)} rows -> {new} queued, {known} already known, {bad} not usable"
    return None
