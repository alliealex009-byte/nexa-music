"""Bulk catalogue: millions of official songs into the vault, by every worker together, no song twice.

Three jobs, all coordinated through Redis (services/rstore.py):

  CRAWLER   walks YouTube Music artist -> albums/singles -> tracks (ytmusicapi), keeps only OFFICIAL songs (audio tracks and
            official music videos, 1 to 30 minutes), and puts each new song into one shared queue, newest year first.
            Runs on one machine at a time (a Redis lock), slowly, so YouTube is never hammered.
  CONSUMER  every worker thread takes one song from the queue (atomic: two machines can never get the same one), downloads it
            (your AaruAPI first, then our YouTube API nodes / yt-dlp), has vault.store convert + tag + upload it to the vault
            channel, and deletes the downloaded file 5 seconds later.
  INGEST    the main bot reads the "mail-box" of stored songs from Redis into its own SQLite index, so the songs play instantly.

No repeats: every song is checked twice before it can enter the queue - by YouTube video id AND by "same title + same first
artist" - with one atomic Redis step, so the three workers, the old vault songs (see /bulk seed) and the trending collector all
share one memory of what already exists.
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import socket
import time
from datetime import datetime, timezone

import config
from services import clean, rstore

log = logging.getLogger("bulk")

P = "nx:"
SEEN, SEEN_A, QUEUE, WORK, TRIES, SEQ, STAT = P + "seen", P + "seen_a", P + "q", P + "work", P + "tries", P + "seq", P + "stat"
ARTISTS, ARTIST_SEEN, ALBUM_SEEN, CRAWL_LOCK, SEED_DONE = P + "artists", P + "artist_seen", P + "album_seen", P + "crawl:lock", P + "seeded"
MAILBOX = P + "vault"  # stream: records of songs the workers stored
MAILBOX_MAX = 400000
QUEUE_HIGH = 40000  # the crawler rests when this many songs are waiting
MIN_SECONDS = 150  # real songs: film-score snippets and clips (1-2.5 min) are not downloaded
MAX_TRIES = 3
STALE = 1800
WORKER = os.getenv("WORKER_NAME") or socket.gethostname()[:20]
status = {"stored": 0, "failed": 0, "skipped": 0, "now": "", "last_error": "", "crawled_artists": 0, "crawl_note": "", "running": []}

_OFFICIAL_TYPES = ("MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV")


# ------------------------------------------------------------------------------------------------ keys and filters
def song_hash(title: str, artist: str) -> str:
    """Same TITLE = same song (any singer, any version). One-word titles also use the first singer. See services/clean.py."""
    first = re.split(r",|&| and | x | feat\.?| ft\.?", (artist or "").lower())[0]
    return clean.title_hash(title, first)


def _seconds(it: dict) -> int:
    if it.get("duration_seconds"):
        return int(it["duration_seconds"])
    d = str(it.get("duration") or "")
    if re.fullmatch(r"\d+(:\d+){1,2}", d):
        n = 0
        for part in d.split(":"):
            n = n * 60 + int(part)
        return n
    return 0


def parse_track(it: dict, year: int | None = None, thumb: str = "", album: str = "") -> dict | None:
    """One YouTube Music result -> a compact queue record, or None when it is not an official 1-30 minute song."""
    vid = (it or {}).get("videoId") or ""
    if not re.fullmatch(r"[\w-]{11}", vid) or it.get("isAvailable") is False:
        return None
    vt = it.get("videoType")
    if vt and vt not in _OFFICIAL_TYPES:  # user uploads / podcasts / episodes are not official songs
        return None
    title = (it.get("title") or "").strip()
    artists = [a for a in (it.get("artists") or []) if a.get("name")]
    d = _seconds(it)
    if not title or not artists or not clean.is_clean(title, d, config.BULK_MAX_SECONDS, MIN_SECONDS):
        return None
    y = year or int(str(it.get("year") or 0)[:4] or 0) or 0
    th = thumb or ((it.get("thumbnails") or [{}])[-1].get("url") or "")
    return {"id": vid, "t": title[:120], "a": ", ".join(a["name"] for a in artists)[:80], "d": d, "y": y,
            "th": th[:160], "al": (((it.get("album") or {}).get("name") if isinstance(it.get("album"), dict) else None) or album or "")[:60]}


_ENQ = """
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
if redis.call('SADD', KEYS[2], ARGV[2]) == 0 then return 2 end
local s = redis.call('INCR', KEYS[4])
redis.call('ZADD', KEYS[3], tonumber(ARGV[3]) * 100000000 + s, ARGV[4])
return 1
"""
_CLAIM = """
local r = redis.call('ZPOPMIN', KEYS[1])
if #r == 0 then return false end
local id = string.match(r[1], '^{"id":"([^"]+)"')
redis.call('HSET', KEYS[2], id, ARGV[1] .. '|' .. r[1])
return r[1]
"""


def _member(rec: dict) -> str:
    out = {"id": rec["id"]}
    out.update({k: v for k, v in rec.items() if k != "id"})
    return json.dumps(out, separators=(",", ":"), ensure_ascii=False)


def _prio(rec: dict) -> int:
    """Phase first (1 Hindi/Bollywood, 2 Punjabi + Haryanvi, 3 global hits), then newest year first. Other languages are never bulk-downloaded."""
    y = int(rec.get("y") or 0)
    p = rec.get("p")
    return (3 if p is None else int(p)) * 1000 + 2100 - (y if 1900 < y <= 2100 else 1900)


async def enqueue(rec: dict) -> int:
    """1 = queued, 0 = video id already known, 2 = same song (title + artist) already known. One atomic step."""
    return int(await rstore.evalsha_cached(_ENQ, [SEEN, SEEN_A, QUEUE, SEQ],
                                           [rec["id"], song_hash(rec["t"], rec["a"]), _prio(rec), _member(rec)]))


async def claim(worker: str = WORKER) -> dict | None:
    m = await rstore.evalsha_cached(_CLAIM, [QUEUE, WORK], [f"{int(time.time())}"])
    if not m:
        return None
    return json.loads(rstore.s(m))


async def finish(rec: dict, outcome: str):
    """outcome: stored | skipped | failed (requeued up to MAX_TRIES times, then dropped)."""
    await rstore.call("HDEL", WORK, rec["id"])
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    if outcome == "later":  # not the song's fault (a helper service is down): back in the queue at the same place, no try used
        seq = int(await rstore.call("INCR", SEQ))
        await rstore.call("ZADD", QUEUE, _prio(rec) * 100000000 + seq, _member(rec))
        return
    if outcome == "failed":
        n = int(await rstore.call("HINCRBY", TRIES, rec["id"], 1))
        if n < MAX_TRIES:
            seq = int(await rstore.call("INCR", SEQ))
            await rstore.call("ZADD", QUEUE, (_prio(rec) + 1) * 100000000 + seq, _member(rec))  # behind the fresh songs
            return
        await rstore.call("HINCRBY", STAT, "gave_up", 1)
        return
    await rstore.pipeline([["HINCRBY", STAT, outcome, 1], ["HINCRBY", f"{STAT}:{day}", outcome, 1], ["HINCRBY", f"{STAT}:w:{WORKER}", outcome, 1],
                           ["EXPIRE", f"{STAT}:{day}", 40 * 86400]])


async def reap():
    """Songs a machine took but never finished (it crashed / was switched off) go back to the queue."""
    now = time.time()
    flat = await rstore.call("HGETALL", WORK) or []
    for i in range(0, len(flat), 2):
        val = rstore.s(flat[i + 1])
        ts, _, member = val.partition("|")
        if ts.isdigit() and now - int(ts) > STALE:
            rec = json.loads(member)
            seq = int(await rstore.call("INCR", SEQ))
            await rstore.pipeline([["HDEL", WORK, rec["id"]], ["ZADD", QUEUE, _prio(rec) * 100000000 + seq, member]])


async def seed_from_vault() -> int:
    """Main bot: tell Redis about every song already in the vault, so the workers never repeat them."""
    from database import vault as db

    rows = await db.all_titles()
    n = 0
    for i in range(0, len(rows), 400):
        cmds = []
        for key, title, artist in rows[i:i + 400]:
            if key.startswith("yt:"):
                cmds.append(["SADD", SEEN, key[3:]])
            cmds.append(["SADD", SEEN_A, song_hash(title, artist)])
        if cmds:
            await rstore.pipeline(cmds)
        n += len(rows[i:i + 400])
    await rstore.call("SET", SEED_DONE, str(int(time.time())))
    return n


async def mark_seen(key: str, title: str, artist: str):
    """Called for every song the vault stores (any flow), so the bulk queue never offers it again."""
    try:
        cmds = [["SADD", SEEN_A, song_hash(title, artist)]]
        if key.startswith("yt:"):
            cmds.append(["SADD", SEEN, key[3:]])
        await rstore.pipeline(cmds, timeout=8)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------------------------------------ consumer
def _delete_later(path: str, delay: float = 5.0):
    """The downloaded file is removed from this server 5 seconds after the song is safely in the vault."""
    async def _go():
        await asyncio.sleep(delay)
        try:
            if path and not path.startswith("http") and os.path.abspath(path).startswith(os.path.abspath(config.CACHE_DIR)):
                os.remove(path)
        except OSError:
            pass
    asyncio.ensure_future(_go())


TOP_PER_ARTIST = 20  # global hits phase: this many songs per international artist
ALLOWED_LANGS = {0: {"hindi", "punjabi", "haryanvi", "bhojpuri", "english"}, 1: {"hindi", "punjabi", "haryanvi", "bhojpuri"}, 2: {"punjabi", "haryanvi", "bhojpuri", "hindi"}, 3: {"english"}}


async def _language(rec: dict) -> "str | None":
    """The song's language according to JioSaavn: '' when it has no matching entry, None when JioSaavn could not be asked. Used to keep
    Odia / Kannada / Tamil ... songs of Bollywood singers out of the bulk download (they are only downloaded when a user asks)."""
    from services import audio_provider, saavn

    try:
        found, answered = await saavn.search_checked(f"{rec['t']} {rec['a'].split(',')[0]}", 5)
    except Exception:  # noqa: BLE001
        return None
    if not answered:
        return None
    for f in found:
        gap = abs(f.duration - int(rec.get("d") or 0)) if f.duration and rec.get("d") else 0
        if gap <= 25 and audio_provider._title_match(rec["t"], f.title, close_length=gap <= 8):
            return (getattr(f, "language", "") or "").strip().lower()
    return ""


async def process(rec: dict, fetch=None, store=None, lang_fn=None) -> tuple[str, str]:
    """(outcome, note). fetch / store / lang_fn are replaceable for tests."""
    from services.models import Track

    if not (MIN_SECONDS <= int(rec.get("d") or 0) <= config.BULK_MAX_SECONDS):
        return "skipped", "length outside 1-30 minutes"
    track = Track(title=f"{rec['a']} - {rec['t']}", url=f"https://www.youtube.com/watch?v={rec['id']}", duration=int(rec["d"]),
                  thumbnail=rec.get("th") or "", source="youtube")
    if lang_fn is None and fetch is None:
        lang_fn = _language
    if lang_fn:
        lang = await lang_fn(rec)
        ph = 1 if rec.get("p") is None else int(rec["p"])
        if lang is None:
            return "later", "JioSaavn is not answering, cannot check the language: put back, no try used"
        if lang and lang not in ALLOWED_LANGS.get(ph, ALLOWED_LANGS[1]):
            return "skipped", f"language {lang}: only downloaded when a user asks"
        if not lang and (ph in (1, 2) or (ph == 0 and not rec.get("g"))):
            return "skipped", "cannot confirm it is Hindi / Punjabi / Haryanvi: only downloaded when a user asks"
    track.ytdlp_only = True  # the official YouTube recording, never a JioSaavn look-alike
    try:
        track.channel = rec["a"]
    except Exception:  # noqa: BLE001
        pass
    if fetch is None:
        from services import aaru, audio_provider

        async def fetch(t):
            src = await aaru.fetch(rec["id"]) if aaru.usable() else None
            return src or await audio_provider._get_source(t)
    if store is None:
        from services import vault

        async def store(key, t, src):
            return await vault.store(key, t, src, nice=True, bulk=True)
    src = await fetch(track)
    if not src:
        return "failed", track.error or "no audio source"
    key = "yt:" + rec["id"]
    try:
        out = await store(key, track, src)
    finally:
        _delete_later(src)
    if out is None:
        return "skipped", "another machine / the index already has it"
    return "stored", f"{rec['a']} - {rec['t']}"[:60]


async def consume(idx: int = 0):
    """One download thread. Start several per machine (WORKER_THREADS)."""
    await asyncio.sleep(3 + idx * 1.5)
    last_cfg, on = 0.0, True
    while True:
        pause = 20.0
        try:
            if time.time() - last_cfg > 20:
                on, last_cfg = await rstore.cfg_get("on", "1") == "1", time.time()
            if on:
                if idx == 0 and random.random() < 0.05:
                    await reap()
                rec = await claim()
                if rec:
                    status["now"] = f"{rec['a']} - {rec['t']}"[:60]
                    outcome, note = await process(rec)
                    await finish(rec, outcome)
                    if outcome == "later":
                        status["last_error"] = note[:100]
                    else:
                        status[{"stored": "stored", "skipped": "skipped"}.get(outcome, "failed")] += 1
                        if outcome == "failed":
                            status["last_error"] = note[:100]
                    log.info("bulk %s: %s", outcome, note)
                    pause = 45.0 if outcome == "later" else float(await rstore.cfg_get("pace", "1")) * (0.7 + 0.6 * random.random())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            status["last_error"] = f"{type(e).__name__}: {str(e)[:80]}"
            log.info("bulk consumer: %s", status["last_error"])
            pause = 30
        await asyncio.sleep(pause)


# ------------------------------------------------------------------------------------------------ crawler
_KINDS = ("singer", "playback singer", "music composer", "band", "rapper", "ghazal singer", "sufi singer")
PHASES = {
    1: (),  # Hindi / Bollywood and Punjabi / Haryanvi / Bhojpuri come from the year sweep below (YouTube Music top lists, newest year first)
    2: (),
    3: ("Michael Jackson", "Queen", "The Beatles", "Ed Sheeran", "Taylor Swift", "Eminem", "Rihanna", "Coldplay", "Bruno Mars", "The Weeknd",
        "Adele", "Drake", "Justin Bieber", "Beyonce", "Lady Gaga", "Katy Perry", "Maroon 5", "Imagine Dragons", "Dua Lipa", "Billie Eilish",
        "Linkin Park", "Backstreet Boys", "Whitney Houston", "Madonna", "Elton John", "ABBA", "Shakira", "Post Malone", "Ariana Grande",
        "Charlie Puth", "Sia", "OneRepublic", "Pink Floyd", "Guns N' Roses", "Nirvana", "Oasis", "Avicii", "Calvin Harris", "David Guetta",
        "Bob Marley"),  # global all-time hits: the big international artists only
}
SEEDQ = P + "seedq"
SEED_QUERIES = tuple(q for qs in PHASES.values() for q in qs)


def artists_key(phase: int) -> str:
    return f"{ARTISTS}:{phase}"


def album_ids(artist: dict) -> list[str]:
    """Album and single browse ids of an artist page (get_artist)."""
    out = []
    for sec in ("albums", "singles"):
        for a in ((artist or {}).get(sec) or {}).get("results") or []:
            if a.get("browseId"):
                out.append(a["browseId"])
    return out


def artist_ids_of(tracks: list[dict]) -> list[str]:
    return [a["id"] for t in tracks for a in (t.get("artists") or []) if a.get("id")]


def album_records(album: dict) -> list[dict]:
    year = int(str((album or {}).get("year") or 0)[:4] or 0)
    thumb = ((album.get("thumbnails") or [{}])[-1].get("url") or "") if album else ""
    out = []
    for t in (album or {}).get("tracks") or []:
        r = parse_track(t, year=year, thumb=thumb, album=album.get("title") or "")
        if r:
            out.append(r)
    return out


async def _ytm(fn: str, *a, **kw):
    from services import music_search

    client = music_search.ytm_client()
    return await asyncio.wait_for(asyncio.to_thread(getattr(client, fn), *a, **kw), 45)


async def _next_artist() -> tuple[str, int]:
    for ph in PHASES:  # Hindi first: the next phase starts only when the one before has nothing left
        aid = rstore.s(await rstore.call("LPOP", artists_key(ph)))
        if aid:
            return aid, ph
    return "", 0


async def crawl_step(ytm=None, gap: float = 1.5) -> str:
    """One artist (or one seed search). Returns a short note. ytm(fn, *a, **kw) is replaceable for tests."""
    ytm = ytm or _ytm
    aid, phase = await _next_artist()
    if not aid:
        for ph, queries in PHASES.items():  # the first phase that still has an unused seed search
            for q in queries:
                if int(await rstore.call("SADD", SEEDQ, q)):
                    found = await ytm("search", q, filter="artists", limit=30)
                    new = 0
                    for it in found or []:
                        bid = it.get("browseId")
                        if bid and int(await rstore.call("SADD", ARTIST_SEEN, bid)):
                            await rstore.call("RPUSH", artists_key(ph), bid)
                            new += 1
                    return f"seed phase {ph} {q!r}: {new} new artists"
        return "all seed searches done; waiting for new collaborators"
    artist = await ytm("get_artist", aid)
    if phase == 3:  # global hits: only the artist's TOP songs (the search result order is YouTube Music's popularity order), not the whole catalogue
        found = await ytm("search", (artist or {}).get("name") or aid, filter="songs", limit=TOP_PER_ARTIST + 10)
        queued = dup = 0
        for it in found or []:
            if not any(x.get("id") == aid for x in it.get("artists") or []):
                continue  # a song of somebody else that only mentions the name
            rec = parse_track(it)
            if not rec:
                continue
            rec["p"] = 3
            r = await enqueue(rec)
            queued += r == 1
            dup += r != 1
            if queued + dup >= TOP_PER_ARTIST:
                break
        status["crawled_artists"] += 1
        return f"phase 3 artist {(artist or {}).get('name', aid)}: top songs {queued} queued, {dup} already known"
    albums = album_ids(artist)
    for sec in ("albums", "singles"):  # the page only shows a few: ask for the full lists
        s = (artist or {}).get(sec) or {}
        if s.get("browseId") and s.get("params"):
            try:
                albums += [a["browseId"] for a in await ytm("get_artist_albums", s["browseId"], s["params"]) if a.get("browseId")]
            except Exception:  # noqa: BLE001
                pass
    queued = dup = 0
    for bid in dict.fromkeys(albums):
        if not int(await rstore.call("SADD", ALBUM_SEEN, bid)):
            continue
        album = await ytm("get_album", bid)
        for rec in album_records(album):
            rec["p"] = phase
            r = await enqueue(rec)
            queued += r == 1
            dup += r != 1
        for a in ([] if phase == 3 else artist_ids_of((album or {}).get("tracks") or [])):  # collaborators join the same phase (not for global hits)
            if int(await rstore.call("SADD", ARTIST_SEEN, a)):
                await rstore.call("RPUSH", artists_key(phase), a)
        await asyncio.sleep(gap)
    status["crawled_artists"] += 1
    return f"phase {phase} artist {(artist or {}).get('name', aid)}: {queued} queued, {dup} already known"


# ------------------------------------------------------------------------------------------------ year sweep (the main source)
SWEEP_POS, SWEEP_FAIL = P + "sweep_pos", P + "sweep_fail"
PHASE_LANGS = {1: ("Bollywood", "Hindi"), 2: ("Punjabi", "Haryanvi", "Bhojpuri")}
SWEEP_KINDS = ("playlist", "top songs", "superhit songs", "romantic songs", "sad songs", "party songs", "new songs")


def sweep_plan(this_year: int | None = None) -> list[tuple[int, int, str, str]]:
    """(phase, year, language, kind): ALL Hindi / Bollywood years first, newest year first (2026, 2025, 2024 ... 1990), then the same for
    Punjabi / Haryanvi / Bhojpuri. Nothing outside this list is crawled (global hits come last, from the artist list)."""
    top = this_year or datetime.now(timezone.utc).year
    return [(ph, y, lang, kind) for ph, langs in PHASE_LANGS.items() for y in range(top, 1989, -1) for lang in langs for kind in SWEEP_KINDS]


async def sweep_step(ytm=None, gap: float = 1.5, plan=None) -> str | None:
    """One YouTube Music query of the plan (top-songs search / top playlist of a year). None when the whole plan is done."""
    ytm = ytm or _ytm
    plan = plan if plan is not None else sweep_plan()
    pos = int(rstore.s(await rstore.call("GET", SWEEP_POS)) or 0)
    if pos >= len(plan):
        return None
    phase, year, lang, kind = plan[pos]
    q = f"{lang} {kind if kind != 'playlist' else 'top songs'} {year}"
    new = dup = 0
    try:
        items: list = []
        if kind == "playlist":
            for pl in ((await ytm("search", q, filter="playlists", limit=4)) or [])[:2]:
                pid = (pl.get("browseId") or pl.get("playlistId") or "")
                pid = pid[2:] if pid.startswith("VL") else pid
                if pid:
                    items += ((await ytm("get_playlist", pid, limit=100)) or {}).get("tracks") or []
                    await asyncio.sleep(gap)
        else:
            items = (await ytm("search", q, filter="songs", limit=25)) or []
        for it in items:
            y = str(it.get("year") or "").strip()
            if y.isdigit() and int(y) != year:
                continue  # a '2024' search that returned a 2019 song
            rec = parse_track(it, year=year)
            if not rec:
                continue
            rec["p"] = phase
            r = await enqueue(rec)
            new += r == 1
            dup += r != 1
    except asyncio.CancelledError:
        raise
    except Exception:
        if int(await rstore.call("INCR", SWEEP_FAIL)) < 3:
            raise  # try the same query again next round
    await rstore.call("SET", SWEEP_POS, pos + 1)
    await rstore.call("DEL", SWEEP_FAIL)
    return f"sweep {pos + 1}/{len(plan)} phase {phase} {q!r}: {new} new, {dup} already known"


async def clear_queue() -> int:
    """Owner: empty the waiting list (songs from an older plan) and forget those songs, so the year sweep can queue the good ones again."""
    n = 0
    while True:
        batch = await rstore.call("ZRANGE", QUEUE, 0, 499)
        if not batch:
            return n
        for m in batch:
            raw = rstore.s(m)
            try:
                rec = json.loads(raw)
                await rstore.call("SREM", SEEN, rec["id"])
                await rstore.call("SREM", SEEN_A, song_hash(rec["t"], rec["a"]))
            except Exception:  # noqa: BLE001
                pass
            await rstore.call("ZREM", QUEUE, raw)
            n += 1


# ------------------------------------------------------------------------------------------------ YouTube Charts CSV import
def parse_chart_csv(text: str) -> list[dict]:
    """The CSV of a YouTube Charts 'Top songs' week (the download button on charts.youtube.com):
    Rank,Previous Rank,Track Name,Artist Names,Periods on Chart,Views,Growth,YouTube URL  ->  rows in chart order."""
    import csv
    import io

    out = []
    for r in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        title = (r.get("Track Name") or "").strip()
        artists = [a.strip() for a in (r.get("Artist Names") or "").split("&") if a.strip()]
        if not title or not artists:
            continue
        m = re.search(r"[?&]v=([\w-]{11})", r.get("YouTube URL") or "")
        out.append({"rank": int(str(r.get("Rank") or "0").strip() or 0), "title": title, "artists": artists, "vid": m.group(1) if m else ""})
    return out


def chart_year(name: str, explicit: int = 0) -> int:
    """2019 from 'youtube-charts-top-songs-in-weekly-20190912.csv'."""
    if 1990 <= explicit <= 2100:
        return explicit
    m = re.search(r"(19[89]\d|20[0-9]\d)(?:0[1-9]|1[0-2])[0-3]\d", name or "")
    return int(m.group(1)) if m else 0


def _pick(found: list, title: str, artists: list[str], seconds: int = 0) -> dict | None:
    """The official YouTube Music song that really is this title + singer. When the length is known it decides between equal matches."""
    from services import audio_provider

    names = [a.lower() for a in artists if a.strip()]
    ok = []
    for it in found or []:
        its = " ".join(a.get("name", "") for a in it.get("artists") or []).lower()
        if audio_provider._title_match(title, it.get("title") or "", close_length=True) and any(n.split()[0] in its for n in names if n.split()):
            ok.append(it)
    if seconds:
        close = [it for it in ok if not _seconds(it) or abs(_seconds(it) - seconds) <= 15]
        if close:
            return close[0]
    return ok[0] if ok else None


async def import_chart(rows: list[dict], year: int, ytm=None, gap: float = 1.2, progress=None) -> dict:
    """Queue the songs of one chart week, in chart order, under that year. Each row is looked up on YouTube Music (official audio version
    with its real length); rows that are already known are not looked up again."""
    from services import audio_provider

    ytm = ytm or _ytm
    res = {"rows": len(rows), "queued": 0, "known": 0, "unresolved": 0, "skipped": 0}
    for i, row in enumerate(rows):
        lead = row["artists"][0]
        if await rstore.call("SISMEMBER", SEEN_A, song_hash(row["title"], lead)):
            res["known"] += 1
            continue
        try:
            found = await ytm("search", f"{row['title']} {lead}", filter="songs", limit=6)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            res["unresolved"] += 1
            await asyncio.sleep(gap * 3)
            continue
        pick = _pick(found, row["title"], row["artists"])
        rec = parse_track(pick, year=year) if pick else None
        if not pick:
            res["unresolved"] += 1
        elif not rec:
            res["skipped"] += 1
        else:
            rec["p"] = 0
            r = await enqueue(rec)
            res["queued" if r == 1 else "known"] += 1
        if progress and i % 20 == 19:
            await progress(res)
        await asyncio.sleep(gap)
    return res


async def _chart_step() -> str | None:
    """YouTube Charts first: while any chart is missing or a week old, the crawler does only that."""
    from services import charts

    try:
        return await charts.step()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  (the chart site refuses: never hold the rest of the catalogue back)
        log.info("charts: %s", str(e)[:120])
        return None



# ------------------------------------------------------------------------------------------------ the Indian songs catalogue file
# catalog/indian_catalog.csv.gz is built from public datasets (YouTube Charts, Spotify, iTunes, Bollywood): p (0 charts, 1 Hindi, 2 Punjabi /
# Haryanvi / Bhojpuri), year, title, artists, an optional YouTube video id and length. It is sorted: charts first, then Hindi 2026 -> 1990, then
# Punjabi / Haryanvi / Bhojpuri 2026 -> 1990, most popular first. Every row is looked up on YouTube Music (official audio version) and queued.
CATALOG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "catalog", "indian_catalog.csv.gz")
SRC, SRC_VER, SRC_LOAD = P + "src", P + "src_ver", P + "src_load"
SRC_BATCH, SRC_PAR = 12, 3


_sha_cache: dict = {}


def _file_sha(path: str) -> str:
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if _sha_cache.get("k") != key:
        _sha_cache["k"], _sha_cache["v"] = key, hashlib.sha1(open(path, "rb").read()).hexdigest()[:12]
    return _sha_cache["v"]


def catalog_rows(path: str = CATALOG_FILE) -> tuple[str, list[dict]]:
    import csv
    import gzip
    import io

    raw = open(path, "rb").read()
    rows = list(csv.DictReader(io.StringIO(gzip.decompress(raw).decode("utf-8", "replace"))))
    return hashlib.sha1(raw).hexdigest()[:12], rows


async def load_catalog(path: str | None = None, force: bool = False) -> int:
    """Put the file's rows into Redis once (ZADD NX: a row that is already there, or was already used, keeps its place). Returns rows added."""
    path = path or CATALOG_FILE
    if not os.path.exists(path):
        return 0
    sha = _file_sha(path)
    if not force and rstore.s(await rstore.call("GET", SRC_VER)) == sha:
        return 0
    if not await rstore.call("SET", SRC_LOAD, "1", "NX", "EX", 600):
        return 0  # another machine is loading it
    try:
        ver, rows = await asyncio.to_thread(catalog_rows, path)
        await rstore.call("DEL", SRC)  # a new file: the waiting list is rebuilt in the file's order (songs already done are skipped again in seconds)
        added = 0
        for i in range(0, len(rows), 400):
            args = ["ZADD", SRC, "NX"]
            for j, r in enumerate(rows[i:i + 400], i):
                args += [j, json.dumps({k: r[k] for k in ("p", "y", "t", "a", "v", "d")}, ensure_ascii=False, separators=(",", ":"))]
            added += int(await rstore.call(*args))
        await rstore.call("SET", SRC_VER, ver)
        return added
    finally:
        await rstore.call("DEL", SRC_LOAD)


def _row_hash(member) -> str:
    try:
        r = json.loads(rstore.s(member))
        first = re.split(r"\s*(?:&|,| feat\.?| ft\.?| x |;)\s*", r["a"])[0]
        return song_hash(r["t"], first)
    except Exception:  # noqa: BLE001
        return "-"


async def _from_link(ytm, row: dict, title: str, artists: list[str], year: int, secs: int) -> dict | None:
    """The dataset's own YouTube link, checked before it is trusted: it must still play, be an official song upload (not a user upload,
    cover, lyric edit ...), carry this title and have about this length. Anything else -> None and the normal search is used."""
    from services import audio_provider

    vid = (row.get("v") or "").strip()
    if not re.fullmatch(r"[\w-]{11}", vid):
        return None
    try:
        info = await ytm("get_song", vid)
    except Exception:  # noqa: BLE001  (a dead / private video raises: the search below finds the song instead)
        return None
    info = info or {}
    det = info.get("videoDetails") or {}
    status = (info.get("playabilityStatus") or {}).get("status")
    if not det or (status and status != "OK") or not audio_provider._title_match(title, det.get("title") or "", close_length=True):
        return None
    rec = parse_track({"videoId": vid, "title": title, "artists": [{"name": n} for n in artists], "videoType": det.get("musicVideoType"),
                       "duration_seconds": int(det.get("lengthSeconds") or 0), "thumbnails": (det.get("thumbnail") or {}).get("thumbnails") or [{}]},
                      year=year)
    if not rec or (det.get("title") and not clean.is_clean(det["title"])):
        return None
    if secs and abs(rec["d"] - secs) > 30:
        return None  # another cut (extended / film version): the search decides
    return rec


async def _row_to_record(ytm, row: dict) -> tuple[str, dict | None]:
    """('queued'|'known'|'missing', record). The dataset's YouTube link is tried FIRST (checked, see _from_link); without a usable link the
    official song is searched on YouTube Music. Raises when YouTube Music cannot be asked (the row must be tried again later)."""
    title, artists = row["t"], [x.strip() for x in re.split(r"\s*(?:&|,| feat\.?| ft\.?| x |;)\s*", row["a"]) if x.strip()] or [row["a"]]
    year, phase, secs = int(row.get("y") or 0), int(row.get("p") or 1), int(float(row.get("d") or 0))
    if await rstore.call("SISMEMBER", SEEN_A, song_hash(title, artists[0])):
        return "known", None
    if row.get("v") and await rstore.call("SISMEMBER", SEEN, row["v"]):
        return "known", None
    rec = await _from_link(ytm, row, title, artists, year, secs)
    if rec:
        rec["_link"] = 1
    else:
        found = await ytm("search", f"{title} {artists[0]}", filter="songs", limit=6)
        pick = _pick(found, title, artists, secs)
        rec = parse_track(pick, year=year) if pick else None
    if not rec:
        return "missing", None
    linked = rec.pop("_link", 0)
    rec["p"] = phase
    rec["g"] = 0
    kind = "queued" if await enqueue(rec) == 1 else "known"
    if kind == "queued" and linked:
        await rstore.call("HINCRBY", STAT, "src_link", 1)
    return kind, rec


async def src_step(ytm=None, batch: int = SRC_BATCH, par: int = SRC_PAR) -> str | None:
    """Take the next rows of the catalogue file and queue them for download. None = the whole file is used up."""
    ytm = ytm or _ytm
    await load_catalog()  # cheap: one Redis read unless the file changed (a new file replaces the waiting list)
    pairs, skipped = [], 0
    for _ in range(120):  # rows whose song is already known cost one Redis check, no YouTube lookup: skip them in bulk
        got = await rstore.call("ZPOPMIN", SRC, 100)
        chunk = list(zip(got[0::2], got[1::2])) if got else []
        if not chunk:
            break
        flags = await rstore.pipeline([["SISMEMBER", SEEN_A, _row_hash(m)] for m, _ in chunk])
        for (m, sc), known in zip(chunk, flags):
            if int(known):
                skipped += 1
            else:
                pairs.append((m, sc))
        if len(pairs) >= batch:
            break
    extra = pairs[batch:]
    pairs = pairs[:batch]
    for i in range(0, len(extra), 200):  # the rest goes back, in place
        args = ["ZADD", SRC, "NX"]
        for m, sc in extra[i:i + 200]:
            args += [rstore.s(sc), m]
        await rstore.call(*args)
    if not pairs:
        if skipped:
            await rstore.call("HINCRBY", STAT, "src_known", skipped)
            return f"catalogue: {skipped} songs already known (skipped) ({int(await rstore.call('ZCARD', SRC))} rows left)"
        return None
    res = {"queued": 0, "known": skipped, "missing": 0, "retry": 0}
    sem = asyncio.Semaphore(par)

    async def one(member, score):
        async with sem:
            try:
                row = json.loads(rstore.s(member))
                kind, _ = await _row_to_record(ytm, row)
                res[kind] += 1
                if kind != "known":
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                await rstore.call("ZADD", SRC, "NX", rstore.s(score), member)
                raise
            except Exception:  # noqa: BLE001
                res["retry"] += 1
                await rstore.call("ZADD", SRC, "NX", rstore.s(score), member)

    await asyncio.gather(*(one(m, sc) for m, sc in pairs))
    await rstore.pipeline([["HINCRBY", STAT, f"src_{k}", v] for k, v in res.items() if v])
    if res["retry"] > len(pairs) // 2:
        raise RuntimeError("YouTube Music search is refusing: resting")
    left = int(await rstore.call("ZCARD", SRC))
    return f"catalogue: {res['queued']} queued, {res['known']} known, {res['missing']} not found ({left} rows left)"


async def crawl_loop():
    """Only ONE machine crawls at a time: whoever holds the Redis lock."""
    me = f"{WORKER}:{os.getpid()}"
    while True:
        pause = 30.0
        try:
            if await rstore.cfg_get("crawl", "1") == "1":
                got = await rstore.call("SET", CRAWL_LOCK, me, "NX", "EX", 120)
                if got is None and rstore.s(await rstore.call("GET", CRAWL_LOCK)) == me:
                    await rstore.call("EXPIRE", CRAWL_LOCK, 120)
                    got = "OK"
                if got:
                    if int(await rstore.call("ZCARD", QUEUE)) > QUEUE_HIGH:
                        status["crawl_note"] = "resting: enough songs are waiting"
                        pause = 60
                    else:
                        status["crawl_note"] = ((await _chart_step() if await rstore.cfg_get("charts", "1") == "1" else None)
                                                or (await src_step() if await rstore.cfg_get("catalog", "1") == "1" else None)
                                                or await sweep_step() or await crawl_step())
                        log.info("crawl: %s", status["crawl_note"])
                        pause = float(await rstore.cfg_get("crawl_pace", "3")) * (0.7 + 0.6 * random.random())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            status["crawl_note"] = f"error: {type(e).__name__}: {str(e)[:80]}"
            log.info("crawler: %s", status["crawl_note"])
            pause = 90
        await asyncio.sleep(pause)


# ------------------------------------------------------------------------------------------------ main bot: mail-box -> SQLite
async def push_mailbox(rec: dict):
    await rstore.call("XADD", MAILBOX, "MAXLEN", "~", MAILBOX_MAX, "*", "j", json.dumps(rec, separators=(",", ":"), ensure_ascii=False))


async def ingest_once(last_id: str, put=None, limit: int = 500) -> tuple[str, int]:
    put = put or _put_local
    r = await rstore.call("XREAD", "COUNT", limit, "STREAMS", MAILBOX, last_id)
    n = 0
    for _stream, entries in r or []:
        for eid, fields in entries:
            kv = {rstore.s(fields[i]): fields[i + 1] for i in range(0, len(fields), 2)}
            try:
                await put(json.loads(rstore.s(kv.get("j"))))
            except Exception as e:  # noqa: BLE001
                log.info("mailbox record skipped: %s", type(e).__name__)
            last_id, n = rstore.s(eid), n + 1
    return last_id, n


async def _put_local(rec: dict):
    from database import vault as db

    from services import vault

    if not await db.get_local(rec["key"]):
        await db.put(rec, mirror=False)
        ak = vault.alias_key(rec.get("full_title") or rec.get("title") or "")  # the same song under another source's key
        if ak and not await db.get_local(ak):
            await db.put({**rec, "key": ak}, mirror=False)


async def ingest_loop():
    from database import credentials as cred

    last = (await cred.get_kv("nx_mailbox_last")) or "0-0"
    while True:
        pause = 15.0
        try:
            while True:
                last, n = await ingest_once(last)
                if n:
                    await cred.set_kv("nx_mailbox_last", last)
                if n < 500:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("mailbox: %s", type(e).__name__)
            pause = 60
        await asyncio.sleep(pause)


# ------------------------------------------------------------------------------------------------ shared settings
async def push_nodes():
    """Main bot: the AaruAPI / YouTube-API nodes you added become known to every worker (through Redis)."""
    from services import aaru, ytapi

    await rstore.cfg_set("aaru_nodes", aaru.dump_extra())
    await rstore.cfg_set("ytapi_nodes", json.dumps(ytapi.EXTRA))


async def pull_nodes_loop():
    """Worker: pick up the shared nodes (so it can use your AaruAPI / YT API instead of being blocked by YouTube)."""
    from services import aaru, ytapi

    while True:
        try:
            aaru.load_extra(await rstore.cfg_get("aaru_nodes", "[]"))
            ytapi.load_extra(await rstore.cfg_get("ytapi_nodes", "[]"))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("shared nodes not read: %s", type(e).__name__)
        await asyncio.sleep(120)


# ------------------------------------------------------------------------------------------------ owner report
async def report() -> str:
    d = await rstore.diagnostics()
    if not d.get("ok"):
        return f"❌ Redis not reachable: {d.get('error', 'not configured (REDIS_URL)')}"
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    arts = sum([int(await rstore.call("LLEN", artists_key(ph))) for ph in PHASES])
    q, seen, work, albs, mail = [int(await rstore.call(c, k)) for c, k in (("ZCARD", QUEUE), ("SCARD", SEEN), ("HLEN", WORK), ("SCARD", ALBUM_SEEN),
                                                                           ("XLEN", MAILBOX))]
    phase = 0
    for ph in PHASES:
        if int(await rstore.call("LLEN", artists_key(ph))):
            phase = ph
            break
    st = {rstore.s(k): rstore.s(v) for k, v in zip(*[iter(await rstore.call("HGETALL", STAT) or [])] * 2)}
    td = {rstore.s(k): rstore.s(v) for k, v in zip(*[iter(await rstore.call("HGETALL", f"{STAT}:{day}") or [])] * 2)}
    on, crawl = await rstore.cfg_get("on", "1") == "1", await rstore.cfg_get("crawl", "1") == "1"
    return (f"📚 BULK CATALOGUE (goal 2,000,000 official songs)\n"
            f"Downloading: {'ON' if on else 'OFF'} · crawler: {'ON' if crawl else 'OFF'}\n"
            f"Stored: {st.get('stored', '0')} (today {td.get('stored', '0')}) · gave up: {st.get('gave_up', '0')} · skipped: {st.get('skipped', '0')}\n"
            f"Waiting in the queue: {q} · being downloaded now: {work}\n"
            f"Songs known (never repeated): {seen}\n"
            f"Song list file (charts, Hindi, Punjabi/Haryanvi/Bhojpuri, global hits; YouTube links first): {int(await rstore.call('ZCARD', SRC))} rows waiting"
            f" \u00b7 queued {st.get('src_queued', '0')} (by the dataset's own link: {st.get('src_link', '0')}) \u00b7 already known {st.get('src_known', '0')} \u00b7 not found {st.get('src_missing', '0')}\n"
            f"Year sweep (YouTube Music top lists, 2026 → 1990, Hindi first): step {int(rstore.s(await rstore.call('GET', SWEEP_POS)) or 0)} of {len(sweep_plan())}\n"
            f"Crawler: {arts} artists waiting · {albs} albums read · now working on phase {phase or 'seeding'} "
            f"(1 Hindi/Bollywood → 2 Punjabi+Haryanvi+Bhojpuri → 3 global all-time hits; other languages only when a user asks)\n"
            f"Mail-box for the main bot: {mail} · Redis memory {d.get('memory', '?')} · {d.get('ping_ms', '?')} ms")


def start_worker(threads: int = 1):
    """Worker machine: download threads, plus a crawler (only one machine holds the crawl lock at a time)."""
    tasks = [asyncio.ensure_future(consume(i)) for i in range(max(1, threads))]
    tasks.append(asyncio.ensure_future(crawl_loop()))
    tasks.append(asyncio.ensure_future(pull_nodes_loop()))
    return tasks
