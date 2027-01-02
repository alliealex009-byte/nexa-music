"""Search and link resolution: YouTube Data API -> yt-dlp search -> JioSaavn."""
import asyncio
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import replace

import yt_dlp

import config
from services import catalog, link_resolver, relevance, saavn, searchapi, youtube_api, ytapi, ytdlp_util
from services.models import Track
from utils.text import fmt_duration  # noqa: F401  (re-exported for handlers)

log = logging.getLogger("search")
URL_RE = re.compile(r"^https?://\S+$", re.I)
YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})")


def _entry_to_track(e: dict) -> Track | None:
    vid = e.get("id")
    if not vid:
        return None
    url = e.get("url") or e.get("webpage_url") or ""
    if not url.startswith("http"):
        url = f"https://www.youtube.com/watch?v={vid}"
    return Track(
        title=e.get("title") or "Unknown",
        url=url,
        duration=int(e.get("duration") or 0),
        thumbnail=(e.get("thumbnails") or [{}])[-1].get("url", "") or e.get("thumbnail", ""),
        views=int(e.get("view_count") or 0),
    )


def _ytsearch_work(query: str, limit: int):
    def work(opts):
        o = {**opts, "extract_flat": True, "skip_download": True}
        with yt_dlp.YoutubeDL(o) as ydl:
            return ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    return work


_cache: "OrderedDict[tuple, tuple[float, list[Track]]]" = OrderedDict()
CACHE_TTL, CACHE_MAX = 24 * 3600, 1500  # popular songs are asked again and again: remembered for a day
FAIL_TTL = 180  # a search that found nothing is not repeated for 3 minutes (no hammering of every source)
_inflight: dict[tuple, asyncio.Future] = {}  # searches running right now: everyone asking the same shares ONE
_failed: dict[tuple, float] = {}


async def search(query: str, limit: int = 5, allow_keys: bool = True) -> list[Track]:
    """Best-effort search; never raises. Results are remembered in memory for a day; the vault remembers typed requests for good. allow_keys=False keeps background work (autoplay, radio) away from the YouTube API keys."""
    words = " ".join(sorted(re.findall(r"\w+", query.lower())))
    key = (words, limit)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        _cache.move_to_end(key)
        return [replace(t) for t in hit[1]]
    if time.time() - _failed.get(key, 0.0) < FAIL_TTL:
        return []
    running = _inflight.get(key)
    if running is not None:  # request de-duplication: 100 people asking for the same song cause one search
        try:
            return [replace(t) for t in await asyncio.shield(running)]
        except Exception:  # noqa: BLE001
            return []
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    _inflight[key] = fut
    found: list[Track] = []
    try:
        found = await _search_uncached(query, limit, allow_keys)
    finally:
        _inflight.pop(key, None)
        if not fut.done():
            fut.set_result([replace(t) for t in found])
    if found and relevance.score(query, found[0].title) >= 0.3:  # an answer that clearly is not it is not remembered
        _cache[key] = (time.time(), [replace(t) for t in found])
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    elif found:
        pass
    else:
        _failed[key] = time.time()
        if len(_failed) > 2000:
            _failed.pop(next(iter(_failed)))
    return found


async def _keys_search(query: str, limit: int) -> list[Track] | None:
    try:
        return await asyncio.wait_for(youtube_api.search(query, limit), 8) or None
    except Exception:  # noqa: BLE001
        return None


def _verdict(query: str, found: list[Track]) -> tuple[float, list[Track]]:
    """(best score, results best-match first). The source's own order is kept among equal matches."""
    ranked = relevance.rank(query, found)
    return (ranked[0][0] if ranked else 0.0), [t for _, t in ranked]


def _scrape_work(query: str, limit: int):
    """py-yt-search: reads YouTube's own search page, no yt-dlp and no key. Optional: missing library = skipped."""
    from py_yt import VideosSearch  # noqa: WPS433

    async def run():
        res = await VideosSearch(query, limit=limit, with_live=False).next()
        return (res or {}).get("result") or []
    return run()


def _scrape_views(v) -> int:
    t = str((v or {}).get("short") if isinstance(v, dict) else v or "").lower().replace(",", "")
    m = re.search(r"([\d.]+)\s*([kmb])?", t)
    if not m:
        return 0
    return int(float(m.group(1)) * {"k": 1e3, "m": 1e6, "b": 1e9}.get(m.group(2) or "", 1))


def _scrape_duration(d) -> int:
    try:
        parts = [int(x) for x in str(d or "").split(":")]
    except ValueError:
        return 0
    n = 0
    for x in parts:
        n = n * 60 + x
    return n


_scrape_warned = False
_ytm = None
_ytm_warned = False


def ytm_client():
    """The one shared YouTube Music client (search here, trending in services/ytm_trending.py)."""
    global _ytm
    if _ytm is None:
        from ytmusicapi import YTMusic  # noqa: WPS433
        _ytm = YTMusic()
    return _ytm


def _ytm_sync(query: str, limit: int) -> list:
    return ytm_client().search(query, filter="songs", limit=limit) or []


async def _ytmusic_search(query: str, limit: int) -> list[Track]:
    """YouTube Music's "Songs" results: the official audio of the song, ordered the way YouTube Music ranks songs (the
    famous one first). Library: ytmusicapi (no key). Missing/blocked = skipped."""
    global _ytm_warned
    try:
        rows = await asyncio.wait_for(asyncio.to_thread(_ytm_sync, query, limit), 7)
    except Exception as e:  # noqa: BLE001
        if not _ytm_warned:
            _ytm_warned = True
            log.warning("ytmusicapi is not answering: %s %s", type(e).__name__, str(e)[:120])
        return []
    out = []
    for r in rows:
        try:
            vid = r.get("videoId")
            if not vid:
                continue
            artist = ", ".join(a.get("name", "") for a in (r.get("artists") or []) if a.get("name"))
            title = r.get("title") or "Unknown"
            dur = int(r.get("duration_seconds") or 0) or _scrape_duration(r.get("duration"))
            out.append(Track(
                title=f"{artist} - {title}" if artist else title,
                url=f"https://www.youtube.com/watch?v={vid}",
                duration=dur,
                thumbnail=((r.get("thumbnails") or [{}])[-1].get("url") or ""),
            ))
        except Exception:  # noqa: BLE001
            continue
    log.info("ytmusic: %d song(s) for %r", len(out), query[:40])
    return out


async def _web_search(query: str, limit: int) -> list[Track]:
    """The YouTube search page + YouTube Music songs, asked together. The page's own order comes first, exactly what the other
    bots take their first result from; the YouTube Music songs follow (official audio, a second opinion)."""
    ytm, web = await asyncio.gather(_ytmusic_search(query, limit), _scrape_search(query, limit))
    return web + [t for t in ytm if t.url.rsplit("=", 1)[-1] not in {w.url.rsplit("=", 1)[-1] for w in web}]


async def _scrape_search(query: str, limit: int) -> list[Track]:
    global _scrape_warned
    try:
        rows = await asyncio.wait_for(_scrape_work(query, limit), 6)
    except Exception as e:  # noqa: BLE001
        if not _scrape_warned:  # once, so the log shows WHY the library is not answering (missing, blocked, changed)
            _scrape_warned = True
            log.warning("scraper (py-yt-search) is not answering: %s %s", type(e).__name__, str(e)[:120])
        return []
    out = []
    for r in rows:
        try:
            vid = r.get("id")
            if not vid:
                continue
            out.append(Track(
                title=r.get("title") or "Unknown",
                url=f"https://www.youtube.com/watch?v={vid}",
                duration=_scrape_duration(r.get("duration")),
                thumbnail=((r.get("thumbnails") or [{}])[-1].get("url") or "").split("?")[0],
                views=_scrape_views(r.get("viewCount")),
            ))
        except Exception:  # noqa: BLE001
            continue
    log.info("scraper: %d result(s) for %r", len(out), query[:40]) if out else log.info("scraper: no usable result for %r (first row: %s)", query[:40], str(rows[:1])[:160])
    return out


async def _youtube_search(query: str, limit: int, mode: str) -> list[Track]:
    """YouTube first: it forgives wrong spelling and knows which upload is the popular one. Scraping library -> own API -> yt-dlp ->
    (keys, if the owner allowed) -> the search service as the last resort."""
    if mode == "first":
        got = await _keys_search(query, limit)
        if got:
            return got
    got = await _web_search(query, limit)  # primary: the scraping library (no yt-dlp, no key); the others catch a failure
    if got:
        return got
    if ytapi.usable():
        try:
            own = await asyncio.wait_for(ytapi.search(query, limit), 12)
            if own:
                return own
        except Exception:  # noqa: BLE001
            pass
    try:
        info, _ = await asyncio.wait_for(ytdlp_util.run(_ytsearch_work(query, limit)), 20)
        tracks = [t for t in (_entry_to_track(e) for e in (info.get("entries") or [])) if t]
        if tracks:
            return tracks
    except Exception:  # noqa: BLE001
        pass
    if mode == "backup":
        got = await _keys_search(query, limit)
        if got:
            return got
    if searchapi.usable():
        try:
            return await searchapi.search(query, limit, free_only=mode == "off")
        except Exception:  # noqa: BLE001
            pass
    return []


async def _saavn_search(query: str, limit: int) -> list[Track]:
    if not config.SAAVN_FALLBACK:
        return []
    try:
        return await asyncio.wait_for(saavn.search(query, limit), 8)
    except Exception:  # noqa: BLE001
        return []


def _more(primary: list[Track], others: list[Track]) -> list[Track]:
    """primary first, then the other sources' songs that are not the same song again."""
    seen = {" ".join(sorted(relevance.tokens(t.title))) for t in primary}
    out = list(primary)
    for t in others:
        k = " ".join(sorted(relevance.tokens(t.title)))
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out


LOW, HINT_MIN = 0.5, 0.55  # below LOW nothing matched; a JioSaavn/catalog song scoring HINT_MIN+ is a likely "did you mean"


async def _name_upload(title: str, artist: str, mode: str) -> Track | None:
    """YouTube's own upload of the song called `title` by `artist` (first clean result that really has that name)."""
    from utils.versions import is_altered

    main = catalog.main_title(title) or title
    try:
        found = await asyncio.wait_for(_youtube_search(f"{main} {artist}".strip(), 6, mode), 15)
    except Exception:  # noqa: BLE001
        return None
    for t in found:
        if not is_altered(t.title) and not (t.duration and t.duration < SHORT_SECONDS) and relevance.score(main, t.title, artist) >= relevance.GOOD:
            t.pinned = True
            return t
    return None


_FILL = {"song", "songs", "video", "audio", "full", "official", "lyrics", "lyrical", "new"}


def _same_words(query: str, name: str) -> bool:
    """The typed words ARE the song's name (spelled the same). Not 'sounds like': "mubarika" is not "Mubarak"."""
    q = [w for w in relevance.tokens(query) if w not in _FILL]
    n = [w for w in relevance.tokens(name) if w not in _FILL]
    return bool(q) and q == n


def _named(query: str, title: str) -> bool:
    """True when the title starts with the very name that was typed, spelled alike enough ("mubarika mubarika" ~ "Mubarakaan
    Mubarakaan | Wedding Song | ..."). Words typed that belong to the rest of the title (wedding, song) are ignored."""
    import difflib

    main = catalog.main_title(title) or title
    mt = relevance.tokens(main)
    rest = set(relevance.tokens(title)) - set(mt)
    q = [w for w in relevance.tokens(query) if w not in rest and w not in ("song", "songs", "full", "video", "audio")]
    if not q or len(q) != len(mt):
        return False
    return all(a[:3] == b[:3] and (relevance._same(a, b) or difflib.SequenceMatcher(None, relevance._fold(a), relevance._fold(b)).ratio() >= 0.75) for a, b in zip(q, mt))


async def _canonical_upload(pick, mode: str) -> Track | None:
    """The YouTube upload of the song the catalogs say is meant (searched by its real name + artist)."""
    from utils.versions import is_altered

    try:
        found = await asyncio.wait_for(_youtube_search(f"{pick.title} {pick.artist}".strip(), 6, mode), 15)
    except Exception:  # noqa: BLE001
        return None
    for t in found:
        if is_altered(t.title) or (t.duration and t.duration < SHORT_SECONDS):
            continue
        if relevance.score(catalog.main_title(pick.title), t.title, pick.artist) >= relevance.GOOD:
            t.pinned = True
            return t  # searched by name + artist: YouTube's first clean answer is the song's own upload
    return None


async def _search_uncached(query: str, limit: int = 5, allow_keys: bool = True) -> list[Track]:
    """YouTube and JioSaavn are asked at the same time. YouTube's answer is used unless JioSaavn's is clearly a better
    match for the words typed (JioSaavn is strict about titles and misses many songs; YouTube forgives spelling). A
    song the vault already holds as a near-exact match is used without asking anyone. The log says what was chosen."""
    mode = config.YT_KEYS_MODE if allow_keys else "off"
    stored: list[Track] = []
    try:
        from services import vault

        stored = await vault.search(query, limit)
    except Exception:  # noqa: BLE001
        stored = []
    if stored:
        sc, ordered = _verdict(query, stored)
        # only a song whose NAME is what was typed is used without asking anyone ("teri meri" must not play the
        # stored "Teri Meri Kahaani" when the famous "Teri Meri" exists)
        if _same_words(query, ordered[0].title.split(" - ", 1)[-1]):
            log.info("search %r -> vault (match %.2f): %s", query[:60], sc, ordered[0].title[:70])
            return ordered
    yt_task = asyncio.ensure_future(_youtube_search(query, limit, mode))
    sv_task = asyncio.ensure_future(_saavn_search(query, limit))
    cat_task = asyncio.ensure_future(catalog.search(query)) if allow_keys and catalog.ENABLED else None
    try:
        yt = await yt_task
    except Exception:  # noqa: BLE001
        yt = []
    try:
        sv = await sv_task
    except Exception:  # noqa: BLE001
        sv = []
    yt_sc = relevance.score(query, yt[0].title) if yt else -1.0  # YouTube's own order is kept; the score only compares
    sv_sc, sv_ord = _verdict(query, sv) if sv else (-1.0, [])
    st_sc, st_ord = _verdict(query, stored) if stored else (-1.0, [])
    # YouTube's answer is the song (like the other bots: its first result). JioSaavn / the vault replace it only when YouTube's
    # best is a poor match (< LOW) and theirs is clearly better.
    chosen, name, score = (yt, "YouTube", yt_sc) if yt else ([], "", -1.0)
    for cand, cname, csc in ((sv_ord, "JioSaavn", sv_sc), (st_ord, "vault", st_sc)):
        if cand and csc >= relevance.GOOD and (not chosen or (score < LOW and csc > score + 0.15)):
            chosen, name, score = cand, cname, csc
    if not chosen:  # YouTube had nothing: the best of what the others have, even if it is only a rough match
        rough = sorted(((sv_sc, sv_ord, "JioSaavn"), (st_sc, st_ord, "vault")), key=lambda x: -x[0])[0]
        if not rough[1]:
            return []
        score, chosen, name = rough
    note = ""
    cat_list: list = []
    if cat_task is not None:
        pick = None
        try:
            cat_list = await cat_task
            pick = catalog.canonical(query, cat_list)
        except Exception:  # noqa: BLE001
            pick = None
        from utils.versions import is_altered as _alt

        # YouTube's own top answer already carries this very song name (e.g. "Mubarakaan Mubarakaan | Wedding Song | ...")
        # and is a normal version: that is the song, the same as the other bots would play. The catalogs stay out of it.
        yt_ok = bool(chosen and _named(query, chosen[0].title) and not _alt(chosen[0].title)
                     and not (chosen[0].duration and chosen[0].duration < SHORT_SECONDS))
        if pick and not yt_ok and not (chosen and catalog.confirmed(pick, chosen[0].title)):
            better = await _canonical_upload(pick, mode)
            if better:
                chosen, name, note = _more([better], chosen), "catalog", f" [{pick.source}: {pick.artist} - {pick.title}]"
    if score < LOW and cat_task is not None and not note:
        # Nothing matches what was typed (a misspelt title: "gamcha bichaye ke"). JioSaavn and the catalogs spell songs
        # properly and forgive typos: if one of them has a close song, search YouTube for that song's real name.
        hints = [(relevance.score(query, c.title, c.artist), c.title, c.artist, c.source) for c in cat_list]
        hints += [(relevance.score(query, t.title), t.title, "", "JioSaavn") for t in sv_ord[:3]]
        hints = [h for h in hints if h[0] >= HINT_MIN]
        if hints:
            hsc, htitle, hart, hsrc = max(hints, key=lambda h: h[0])
            fixed = await _name_upload(htitle, hart, mode)
            if fixed:
                chosen, name, note = _more([fixed], chosen), "corrected", f" [{hsrc}: {hart} {htitle}]".replace("  ", " ")
                score = hsc
    others = [x for x in (yt, sv_ord, st_ord) if x is not chosen]
    result = chosen
    for o in others:
        result = _more(result, o)
    log.info("search %r -> %s (match %.2f; YouTube %.2f, JioSaavn %.2f, vault %.2f): %s%s", query[:50], name, score, yt_sc,
             sv_sc, st_sc, chosen[0].title[:60], note)
    return result[: max(limit, 1)]


def _url_work(url: str, flat: bool, cap: int = 0):
    def work(opts):
        o = {**opts, "skip_download": True, "noplaylist": not flat, "extract_flat": "in_playlist" if flat else False}
        if flat:
            o["playlistend"] = cap or config.MAX_PLAYLIST_IMPORT
        with yt_dlp.YoutubeDL(o) as ydl:
            return ydl.extract_info(url, download=False)
    return work


def _single_youtube_id(url: str) -> str | None:
    if _is_collection_url(url):
        return None
    host = link_resolver.host_of(url)
    if host not in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        return None
    m = YT_ID_RE.search(url)
    return m.group(1) if m else None


def _is_collection_url(url: str) -> bool:
    return bool(re.search(r"[?&]list=|/playlist|/sets/|/album/", url)) and "watch?v=" not in url.split("list=")[0]


async def _from_url(url: str, limit: int) -> list[Track]:
    tracks = await _from_url_inner(url, limit)
    if len(tracks) > 1:  # a playlist / album: the second VPS stores all of its songs in the vault in the background
        try:
            from services import vault_jobs

            asyncio.ensure_future(vault_jobs.enqueue_playlist(url, tracks))
        except Exception:  # noqa: BLE001
            pass
    return tracks


async def _from_url_inner(url: str, limit: int) -> list[Track]:
    plat = link_resolver.platform(url)
    if plat == "saavn":
        one = await saavn.from_link(url)
        return [one] if one else []
    if plat:  # metadata-only platforms -> lazy search tracks
        queries = await link_resolver.to_queries(url, limit)
        return [Track(title=q, url=f"search:{q}", source="query") for q in queries]
    vid = _single_youtube_id(url)
    if vid:  # one video: read its details through the API / oEmbed so a blocked yt-dlp can't hide it
        track = (await youtube_api.video(vid)) or (await youtube_api.oembed(vid))
        if track:
            return [track]
        try:
            info, _ = await ytdlp_util.run(_url_work(url, flat=False))
            if info:
                return [Track(title=info.get("title") or "Unknown", url=info.get("webpage_url") or url,
                              duration=int(info.get("duration") or 0), thumbnail=info.get("thumbnail", ""))]
        except Exception:
            pass
        # still playable: the stream step reports the real reason if YouTube refuses it
        return [Track(title="YouTube video", url=f"https://www.youtube.com/watch?v={vid}")]
    try:
        info, _ = await ytdlp_util.run(_url_work(url, flat=_is_collection_url(url)))
    except Exception:
        return []
    if not info:
        return []
    if info.get("entries"):
        tracks = [t for t in (_entry_to_track(e) for e in info["entries"] if e) if t]
        return tracks[:limit]
    return [Track(
        title=info.get("title") or "Unknown",
        url=info.get("webpage_url") or url,
        duration=int(info.get("duration") or 0),
        thumbnail=info.get("thumbnail", ""),
    )]


SHORT_SECONDS = 90  # a normal request never plays a Short / reel; those only play from a direct link


def _norm(text: str) -> str:
    return " ".join(re.findall(r"\w+", (text or "").lower()))


def similarity(query: str, title: str) -> float:
    """0..1: how much the title's main part looks like what was typed ("paise paise" ~ "Paisa Paisa - Video Song")."""
    from difflib import SequenceMatcher

    q = _norm(query)
    if not q or not title:
        return 0.0
    parts = [_norm(x) for x in re.split(r"[|\-–—(\[:]", title)[:3]]
    parts = [x for x in parts if x]
    if not parts:
        return 0.0
    qt, tt = set(q.split()), set(_norm(title).split())
    cover = len(qt & tt) / len(qt)
    return max(max(SequenceMatcher(None, q, x).ratio() for x in parts), 0.9 * cover)


def _score(query: str, i: int, t: Track, asked_altered: bool, asked_words: set, top_views: int = 0, ref_dur: int = 0) -> float:
    from utils.versions import VERSION_WORDS, is_altered

    title = t.title or ""
    low = title.lower()
    # Once a title matches well enough, a slightly closer spelling must not beat YouTube's own order or the famous upload:
    # the match counts in full only up to 0.7, then position and popularity decide (like the other bots: the top result, unless it is wrong).
    sc = -1.0 * i + 8 * min(similarity(query, title), 0.7)
    if t.views and top_views > 1:
        sc += 3.5 * (math.log10(t.views + 1) / math.log10(top_views + 1)) ** 2  # the famous upload beats a small re-upload
    if (t.duration and t.duration < SHORT_SECONDS) or "/shorts/" in (t.url or "") or "#shorts" in low:
        sc -= 10
    if title.count("#") >= 4:  # tag spam; official Bhojpuri/Haryanvi uploads carry 2-3 hashtags ("#Video | #Pawan Singh"), so those are fine
        sc -= 3
    if ref_dur and t.duration and t.duration < 0.72 * ref_dur:
        sc -= 2.5  # much shorter than the other uploads of this same song: a clip or cut-down version, not the full song
    if is_altered(title) and not asked_altered:
        sc -= 20  # a remix/reprise/cover is never picked while a normal version is among the results
    if asked_words and any(m.group(0).lower() in asked_words for m in VERSION_WORDS.finditer(title)):
        sc += 6  # they asked for this very version (reprise, remix, lofi…)
    if any(w in low for w in ("official", "- topic", "(audio)", "full audio", "audio song")):
        sc += 0.8
    return sc


def _asked(query: str):
    from utils.versions import VERSION_WORDS, is_altered

    return is_altered(query), {m.group(0).lower() for m in VERSION_WORDS.finditer(query or "")}


def _like_others(query: str, tracks: list[Track]) -> list[Track] | None:
    """The way the other bots pick: YouTube's own first result, skipping only what is clearly wrong (a Short, a remix when none
    was asked, tag spam, a title that shares nothing with what was typed). The rest keeps YouTube's order."""
    from utils.versions import is_altered

    ask, _ = _asked(query)
    sims = [similarity(query, t.title or "") for t in tracks]
    best = max(sims, default=0)
    ref = max((t.duration for t, sm in zip(tracks, sims) if t.duration and t.duration <= 480 and sm >= best - 0.15), default=0)
    # Nothing in the results shares the typed words (a lyric line "acha chalta hu duaon mein yaad rakhna", a badly spelt
    # title): YouTube understood it, so its own order is trusted instead of throwing every result away.
    blind = best < 0.75
    for t in tracks:
        title = t.title or ""
        if t.pinned:
            return None  # the catalog named the exact upload: the normal ordering keeps it first
        if blind and t.duration and not 100 <= t.duration <= 720:
            continue  # trusting YouTube blindly: still never a clip, a reel or an hour-long mix
        if ref and t.duration and t.duration < 0.72 * ref:
            continue  # a clip / cut-down version of a song whose full upload is in the results
        if (t.duration and t.duration < SHORT_SECONDS) or "/shorts/" in (t.url or "") or "#shorts" in title.lower():
            continue
        if title.count("#") >= 4 or (is_altered(title) and not ask) or (not blind and similarity(query, title) < 0.45):
            continue
        return [t] + [x for x in tracks if x is not t]
    return None


def rerank(query: str, tracks: list[Track]) -> list[Track]:
    """Best result for a typed request: not a Short, not hashtag spam, not a remix unless asked, official copies first.
    The search engine's own order still counts, so a good top result stays on top."""
    if config.SEARCH_LIKE_OTHERS:
        like = _like_others(query, tracks)
        if like:
            return like
    ask, words = _asked(query)
    top = max((t.views for t in tracks), default=0)
    sims = [similarity(query, t.title or "") for t in tracks]
    best = max(sims, default=0)
    # length of the full song: the longest normal-length upload among the results that match the request about as well as the best
    ref = max((t.duration for t, sm in zip(tracks, sims) if t.duration and t.duration <= 480 and sm >= best - 0.15), default=0)
    out = [t for _, t in sorted(enumerate(tracks), key=lambda it: -_score(query, it[0], it[1], ask, words, top, ref))]
    pinned = [t for t in out if t.pinned]
    return pinned + [t for t in out if not t.pinned]


STRONG = 0.85  # a result this close to what was typed (and a normal version) is taken at once, without waiting for the other platform


def pick_best(query: str, yt: list[Track], sv: list[Track]) -> Track | None:
    """Best song across YouTube and JioSaavn candidates. JioSaavn gets a bonus: direct audio, no YouTube limits."""
    ask, words = _asked(query)
    top = max((t.views for t in yt), default=0)
    scored = [(_score(query, i, t, ask, words, top), t) for i, t in enumerate(yt)]
    scored += [(_score(query, i, t, ask, words, top) + 3.5, t) for i, t in enumerate(sv) if t.stream_url]
    return max(scored, key=lambda x: x[0])[1] if scored else None


def _strong(query: str, tracks: list[Track]) -> bool:
    from utils.versions import is_altered

    ask, _ = _asked(query)
    return any(similarity(query, t.title) >= STRONG and (ask or not is_altered(t.title))
               and not (t.duration and t.duration < SHORT_SECONDS) for t in tracks)


async def _search_both(query: str) -> list[Track]:
    """YouTube and JioSaavn at the same time; the first one with a clearly right song wins, else the best of both."""
    yt_task = asyncio.ensure_future(search(query, 8))
    sv_task = asyncio.ensure_future(asyncio.wait_for(saavn.search(query, 6), 8))
    first_for = {yt_task: "yt", sv_task: "sv"}
    results: dict[str, list[Track]] = {}
    pending = set(first_for)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED, timeout=20)
            if not done:
                break
            for d in done:
                try:
                    results[first_for[d]] = d.result() or []
                except Exception:  # noqa: BLE001
                    results[first_for[d]] = []
            got = results.get("yt", []) + results.get("sv", [])
            if got and _strong(query, got):
                break
    finally:
        for t in pending:
            t.cancel()
    best = pick_best(query, results.get("yt", []), results.get("sv", []))
    return [best] if best else []


async def _remember(query: str, track: Track) -> None:
    if relevance.score(query, track.title) < 0.9:  # a rough pick is not remembered: it would come back wrong every time
        return
    try:
        from services import vault

        await vault.note_query(query, track)
    except Exception:  # noqa: BLE001
        pass


async def _from_memory(query: str) -> Track | None:
    try:
        from services import vault

        return await vault.by_query(query)
    except Exception:  # noqa: BLE001
        return None


async def resolve_many(query: str, limit: int = 1, allow_saavn: bool = True) -> list[Track]:
    """Text or link -> tracks. Collections (playlists/albums) return up to `limit` tracks."""
    query = query.strip()
    if URL_RE.match(query):
        return await _from_url(query, max(limit, 1))
    # The "JioSaavn first" switch only decides where the AUDIO comes from (audio_provider). What song is meant is always
    # decided by the YouTube-first search with JioSaavn, catalogs and vault as helpers (so a strict JioSaavn title can't win).
    known = await _from_memory(query)  # the same request was answered before: straight from the vault, no search
    if known:
        return [known]
    found = rerank(query, await search(query, 8))
    if found:
        await _remember(query, found[0])
    return found[:1]


async def resolve(query: str) -> Track | None:
    tracks = await resolve_many(query, 1)
    return tracks[0] if tracks else None


async def materialize(track: Track) -> Track | None:
    """Turn a lazy 'search:' track into a playable one (keeps requester info)."""
    if track.source != "query":
        return track
    query = track.url.removeprefix("search:")
    known = await _from_memory(query)
    found = [known] if known else rerank(query, await search(query, 8))
    if not found:
        return None
    real = found[0]
    if not known:
        await _remember(query, real)
    real.requested_by, real.requested_name, real.video = track.requested_by, track.requested_name, track.video
    if " - " in track.title:  # keep the nicer "Artist - Title" from the source platform
        real.title = track.title
    return real


def youtube_id(url: str) -> str | None:
    m = YT_ID_RE.search(url or "")
    return m.group(1) if m else None


async def related(track: Track, limit: int) -> list[Track]:
    """Tracks similar to `track` (YouTube radio mix, else a text search)."""
    vid = youtube_id(track.url)
    if vid:
        try:
            info, _ = await ytdlp_util.run(_url_work(f"https://www.youtube.com/watch?v={vid}&list=RD{vid}", flat=True))
            tracks = [t for t in (_entry_to_track(e) for e in (info or {}).get("entries") or [] if e) if t]
            tracks = [t for t in tracks if youtube_id(t.url) != vid]
            if tracks:
                return tracks[:limit]
        except Exception:
            pass
    base = re.sub(r"\(.*?\)|\[.*?\]", "", track.title).strip()
    found = await search(f"{base} similar songs", limit + 1, allow_keys=False)
    return [t for t in found if t.url != track.url][:limit]
