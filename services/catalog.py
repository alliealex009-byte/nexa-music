"""Song catalogs (Deezer + Apple iTunes): who made the song, and how famous it is.

YouTube is good at finding an upload but does not know which of five songs called "Teri Meri" is THE one people mean.
The catalogs do: they list songs by their real name and artist, Deezer with a popularity number. A request whose words
are exactly one song's name ("teri meri") is answered with the famous song of that name, not whichever upload happened
to come first. If nothing in the catalogs is an exact name match, the catalogs say nothing and YouTube's answer stays.
Both are free public search APIs (no key). Every call has a short time limit; a failure just means "no opinion".
"""
import asyncio
import logging
import re
from dataclasses import dataclass

import aiohttp

import config
from services import relevance

log = logging.getLogger("catalog")
ENABLED = True  # owner switch: /catalog on|off
TIMEOUT = 3.5
MIN_FAME = 120_000  # Deezer "rank" below this = a small song; the catalogs then do not override YouTube


@dataclass
class Cand:
    title: str
    artist: str
    fame: int = 0  # Deezer rank (higher = more famous); 0 when the catalog gives no number
    source: str = ""
    pos: int = 0  # position in that catalog's answer
    duration: int = 0
    cover: str = ""  # picture of the album/single (Deezer cover_xl / iTunes artwork)


def main_title(title: str) -> str:
    """'Teri Meri (From "Bodyguard")' / 'Teri Meri - From Bodyguard' -> 'Teri Meri'."""
    t = re.sub(r"[\(\[].*?[\)\]]", " ", title or "")
    t = re.split(r"\s[-–—|:]\s", t)[0]
    return t.strip()


def _sig(text: str) -> list[str]:
    return [w for w in relevance.tokens(text) if w not in relevance._FILLER]


def exact(query: str, title: str, artist: str = "") -> bool:
    """True when the typed words ARE this song's name (the artist's name may also be typed). Repeats count:
    'teri meri meri teri' is not the song 'Teri Meri'."""
    q, t = _sig(query), _sig(main_title(title))
    if not q or not t:
        return False
    a = set(relevance.tokens(artist))
    for want in (q, [w for w in q if w not in a]):
        if want and len(want) == len(t) and all(relevance._same(x, y) for x, y in zip(want, t)):
            return True
    return False


async def _get(url: str, params: dict):
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}) as r:
            r.raise_for_status()
            return await r.json(content_type=None)


async def deezer(query: str, limit: int = 10) -> list[Cand]:
    try:
        data = await _get("https://api.deezer.com/search", {"q": query, "limit": limit})
    except Exception as e:  # noqa: BLE001
        log.info("deezer failed: %s", type(e).__name__)
        return []
    out = []
    for i, d in enumerate((data or {}).get("data") or []):
        try:
            out.append(Cand(d["title"], (d.get("artist") or {}).get("name", ""), int(d.get("rank") or 0), "Deezer", i,
                            int(d.get("duration") or 0), (d.get("album") or {}).get("cover_xl") or (d.get("album") or {}).get("cover_big") or ""))
        except Exception:  # noqa: BLE001
            continue
    return out


async def itunes(query: str, limit: int = 10) -> list[Cand]:
    try:
        data = await _get("https://itunes.apple.com/search", {"term": query, "entity": "song", "country": "IN", "limit": limit})
    except Exception as e:  # noqa: BLE001
        log.info("itunes failed: %s", type(e).__name__)
        return []
    out = []
    for i, d in enumerate((data or {}).get("results") or []):
        try:
            out.append(Cand(d["trackName"], d.get("artistName", ""), 0, "iTunes", i, int((d.get("trackTimeMillis") or 0) // 1000),
                            (d.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")))
        except Exception:  # noqa: BLE001
            continue
    return out


async def search(query: str) -> list[Cand]:
    """Both catalogs at once; [] when switched off or unreachable."""
    if not ENABLED or not query.strip():
        return []
    got = await asyncio.gather(deezer(query), itunes(query), return_exceptions=True)
    return [c for g in got if isinstance(g, list) for c in g]


def _fame(c: Cand, all_: list[Cand]) -> int:
    f = c.fame
    key = _sig(main_title(c.title))
    for o in all_:  # also listed near the top of the other catalog = more sure it is a real, known song
        if o is not c and o.source != c.source and _sig(main_title(o.title)) == key and o.pos < 4:
            f += 40_000 * (4 - o.pos)
    return f - c.pos * 500


def canonical(query: str, cands: list[Cand]) -> Cand | None:
    """The famous song whose NAME is exactly what was typed; None when there is no such song or it is not well known."""
    if not cands:
        return None
    exacts = [c for c in cands if exact(query, c.title, c.artist) and relevance.score(query, c.title, c.artist) >= relevance.GOOD]
    if not exacts:
        return None
    best = max(exacts, key=lambda c: _fame(c, cands))
    if best.fame < MIN_FAME and not any(o.source != best.source and exact(query, o.title, o.artist) for o in cands):
        return None  # a small song that only one catalog knows: not enough to overrule YouTube
    return best


def confirmed(c: Cand, yt_title: str, yt_channel: str = "") -> bool:
    """Is this YouTube result already that very song? (same name, or the artist is named in the title/channel)"""
    from services.vault import split_title

    song, art = split_title(yt_title)
    if _sig(main_title(song)) == _sig(main_title(c.title)) and _sig(main_title(song)):
        return True
    hay = set(relevance.tokens(f"{yt_title} {yt_channel}"))
    names = [w for w in relevance.tokens(c.artist.split(",")[0].split("&")[0]) if len(w) >= 4]
    return bool(names) and all(any(relevance._same(n, h) for h in hay) for n in names[:2])
