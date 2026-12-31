"""YouTube Music trending collector.

Asks YouTube Music (through the same ytmusicapi client the search uses) for its trending / top songs, picks songs at
random that were never collected, stores their metadata in MongoDB (collection ``youtube_music_trending``, unique
``video_id``) and posts a small dataset message for each new song to a Telegram channel. Nothing is downloaded.

* Duplicates: the unique index is the only authority. A song is "claimed" by inserting its document; a duplicate-key
  error means somebody (another worker, an earlier run) already has it. Nothing is kept in memory as the source of truth.
* Publishing is tracked per song (publication_status pending / published / failed) so a failed post is retried on the
  next cycle without collecting the song again.
* Only YouTube Music's own sections are used (Explore -> Trending and Top songs). If the installed ytmusicapi has no such
  call, the collector says so and does nothing. It never falls back to normal YouTube trending.
"""
import asyncio
import html
import logging
import os
import random
import re
import time
from datetime import datetime, timezone

import config

log = logging.getLogger("ytm_trending")

COLLECTION = "youtube_music_trending"
META = "youtube_music_trending_meta"
SOURCE = "YouTube Music Trending"
_SECTIONS = ("trending", "top_songs")  # keys of ytmusicapi get_explore() that hold songs


# ---------------------------------------------------------------- settings
def _env(name: str, default: str) -> str:
    return (os.getenv(name) or default).strip()


class Settings:
    """Defaults from .env (YTM_TRENDING_*); the owner changes them live with /trending set (kept in the database)."""
    enabled = False
    channel_id = 0          # 0 = the log chat the bot already posts to
    interval = 300
    songs_per_cycle = 10
    max_requests = 20
    timeout = 20.0
    retries = 3
    tolerance = 5
    vault_save = True       # download every collected song with yt-dlp and store it in the vault (/trending vault on|off)

    @staticmethod
    def enabled_vault_ready() -> bool:
        return bool(config.MONGO_URL)

    radio_chat = 0          # the ONE group where the collected songs are played 24/7 (set with /trending radio)

    @classmethod
    def load_env(cls):
        cls.enabled = _env("YTM_TRENDING_ENABLED", "false").lower() in ("1", "true", "yes")
        cid = _env("YTM_TRENDING_CHANNEL_ID", "")
        cls.channel_id = int(cid) if cid.lstrip("-").isdigit() else 0
        cls.interval = max(30, int(_env("YTM_TRENDING_INTERVAL", "300")))
        cls.songs_per_cycle = max(1, int(_env("YTM_TRENDING_SONGS_PER_CYCLE", "10")))
        cls.max_requests = max(1, int(_env("YTM_TRENDING_MAX_REQUESTS", "20")))
        cls.timeout = float(_env("YTM_TRENDING_TIMEOUT", "20"))
        cls.retries = max(0, int(_env("YTM_TRENDING_RETRIES", "3")))
        cls.tolerance = int(_env("YTM_DURATION_TOLERANCE", "5"))


Settings.load_env()
KV_KEYS = {"interval": "interval", "songs": "songs_per_cycle", "requests": "max_requests", "timeout": "timeout",
           "retries": "retries", "tolerance": "tolerance"}


# ---------------------------------------------------------------- duration / identity matching
def within_tolerance(a, b, tolerance: int | None = None) -> bool:
    """abs(a - b) <= tolerance seconds (exactly the tolerance still passes). Unknown durations never pass."""
    try:
        if a is None or b is None:
            return False
        return abs(int(a) - int(b)) <= (Settings.tolerance if tolerance is None else tolerance)
    except (TypeError, ValueError):
        return False


_NOISE = re.compile(r"\(.*?\)|\[.*?\]|official|video|audio|lyrics?|full song|hd|4k", re.I)


def norm(text: str) -> str:
    t = _NOISE.sub(" ", (text or "").lower())
    return " ".join(re.findall(r"\w+", t, re.U))


def same_song(a: dict, b: dict, tolerance: int | None = None) -> bool:
    """Two entries are the same song when the video id is equal, or normalized title AND artist match AND the durations are
    within the tolerance. Duration alone proves nothing."""
    if a.get("video_id") and a.get("video_id") == b.get("video_id"):
        return True
    if not norm(a.get("title")) or norm(a.get("title")) != norm(b.get("title")):
        return False
    if norm(a.get("artist")) != norm(b.get("artist")):
        return False
    return within_tolerance(a.get("duration_seconds"), b.get("duration_seconds"), tolerance)


# ---------------------------------------------------------------- parsing (only fields ytmusicapi really returns)
def _secs(item: dict) -> int | None:
    d = item.get("duration_seconds")
    if isinstance(d, (int, float)) and d > 0:
        return int(d)
    txt = item.get("duration")
    if isinstance(txt, str) and re.fullmatch(r"\d{1,2}(:\d{2}){1,2}", txt):
        n = 0
        for part in txt.split(":"):
            n = n * 60 + int(part)
        return n or None
    return None


def _clock(secs: int | None) -> str:
    if not secs:
        return ""
    h, rem = divmod(int(secs), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_item(item: dict) -> dict | None:
    """ytmusicapi song item -> our record, or None when it is not a playable song (no video id)."""
    if not isinstance(item, dict):
        return None
    vid = item.get("videoId")
    if not isinstance(vid, str) or not re.fullmatch(r"[\w-]{11}", vid):
        return None
    title = (item.get("title") or "").strip()
    if not title:
        return None
    artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if isinstance(a, dict) and a.get("name"))
    album = item.get("album")
    album = (album.get("name") if isinstance(album, dict) else album) or ""
    secs = _secs(item)
    from services import clean

    if not clean.is_clean(title, secs, config.BULK_MAX_SECONDS, 60):  # no playlists / compilations / remixes / lofi / live: one clean song
        return None
    thumbs = item.get("thumbnails") or []
    return {
        "video_id": vid, "title": title, "artist": artists, "album": album,
        "duration": item.get("duration") if isinstance(item.get("duration"), str) else _clock(secs),
        "duration_seconds": secs,
        "thumbnail": (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else "") or "",
    }


# ---------------------------------------------------------------- MongoDB
class Store:
    """The collection wrapper. ``coll`` / ``meta`` are pymongo (async) collections; tests pass fakes."""

    def __init__(self, coll, meta, duplicate_error):
        self.coll, self.meta, self.Duplicate = coll, meta, duplicate_error

    async def ensure_indexes(self):
        await self.coll.create_index("video_id", unique=True)
        await self.coll.create_index("publication_status")
        await self.coll.create_index("title_norm")

    async def claim(self, rec: dict) -> bool:
        """Atomic: insert, and treat a duplicate-key error as 'already collected'. True = this call collected it."""
        doc = dict(rec, source=SOURCE, collected_at=datetime.now(timezone.utc), published_at=None,
                   publication_status="pending", radio_queued_at=None, vault_status=None, title_norm=norm(rec["title"]), artist_norm=norm(rec["artist"]))
        try:
            await self.coll.insert_one(doc)
        except self.Duplicate:
            return False
        return True

    async def known_version(self, rec: dict) -> bool:
        """Same normalized title + artist already collected under another video id, with a duration within tolerance."""
        cur = self.coll.find({"title_norm": norm(rec["title"]), "artist_norm": norm(rec["artist"])})
        for old in await cur.to_list(20):
            if same_song(old, rec):
                return True
        return False

    async def to_publish(self, limit: int = 20) -> list[dict]:
        cur = self.coll.find({"publication_status": {"$in": ["pending", "failed"]}}).sort("collected_at", 1).limit(limit)
        return await cur.to_list(limit)

    async def mark(self, video_id: str, ok: bool):
        upd = {"publication_status": "published", "published_at": datetime.now(timezone.utc)} if ok else {"publication_status": "failed"}
        await self.coll.update_one({"video_id": video_id}, {"$set": upd})

    async def next_for_radio(self, n: int = 1) -> list[dict]:
        """Collected songs the radio has not played yet, oldest first."""
        cur = self.coll.find({"radio_queued_at": None}).sort("collected_at", 1).limit(n)
        return await cur.to_list(n)

    async def claim_for_radio(self, video_id: str) -> bool:
        res = await self.coll.update_one({"video_id": video_id, "radio_queued_at": None},
                                         {"$set": {"radio_queued_at": datetime.now(timezone.utc)}})
        return getattr(res, "modified_count", 1) == 1

    async def replay_pool(self) -> list[dict]:
        """Songs already played by the radio (their audio is in the vault by now): used when nothing new is waiting."""
        docs = await self.coll.find({}).limit(300).to_list(300)
        return [d for d in docs if d.get("radio_queued_at")]

    async def next_for_vault(self, role: str = "main") -> list[dict]:
        """Collected songs not yet saved into the song vault, oldest first. Songs too long for the worker (marked "long") are
        left for the main bot."""
        docs = await self.coll.find({"vault_status": None}).sort("collected_at", 1).limit(6).to_list(6)
        if not docs and role == "main":
            docs = await self.coll.find({"vault_status": "main_only"}).sort("collected_at", 1).limit(6).to_list(6)
        return docs

    async def claim_for_vault(self, rec: dict) -> bool:
        """Atomic: only ONE machine (main bot or worker) gets a song. A claim older than 30 minutes (crashed machine) is free again."""
        res = await self.coll.update_one({"video_id": rec["video_id"], "vault_status": rec.get("vault_status")},
                                         {"$set": {"vault_status": "working", "vault_claimed": time.time()}})
        return getattr(res, "modified_count", 1) == 1

    async def release_stale_vault(self):
        try:
            await self.coll.update_many({"vault_status": "working", "vault_claimed": {"$lt": time.time() - 1800}},
                                        {"$set": {"vault_status": None}})
        except Exception:  # noqa: BLE001
            pass

    async def get_vault_mode(self) -> str:
        d = await self.meta.find_one({"_id": "stats"}) or {}
        return d.get("vault_mode") or "worker"  # the main server only plays for users; the workers do the saving

    async def mark_vault(self, video_id: str, status: str):
        await self.coll.update_one({"video_id": video_id}, {"$set": {"vault_status": status}})

    async def vault_try(self, video_id: str) -> int:
        await self.coll.update_one({"video_id": video_id}, {"$inc": {"vault_tries": 1}})
        d = await self.coll.find_one({"video_id": video_id}) or {}
        return int(d.get("vault_tries", 0))

    async def inc(self, **counts):
        await self.meta.update_one({"_id": "stats"}, {"$inc": counts}, upsert=True)

    async def set_meta(self, **values):
        await self.meta.update_one({"_id": "stats"}, {"$set": values}, upsert=True)

    async def stats(self) -> dict:
        m = await self.meta.find_one({"_id": "stats"}) or {}
        return {
            "collected": await self.coll.count_documents({}),
            "published": await self.coll.count_documents({"publication_status": "published"}),
            "unpublished": await self.coll.count_documents({"publication_status": {"$in": ["pending", "failed"]}}),
            "vault_stored": await self.coll.count_documents({"vault_status": "stored"}),
            "vault_waiting": await self.coll.count_documents({"vault_status": None}),
            "vault_failed": await self.coll.count_documents({"vault_status": "failed"}),
            **{k: m.get(k, 0) for k in ("api_requests", "discovered", "duplicates", "failed_publications")},
            "last_success": m.get("last_success"), "last_error": m.get("last_error", ""),
        }


_store: Store | None = None


async def store() -> Store:
    """Real store on the bot's MongoDB (MONGO_URL, the same connection settings the backups use)."""
    global _store
    if _store is None:
        from pymongo.errors import DuplicateKeyError
        from services import mongo_backup

        db = mongo_backup.runtime_client()[config.MONGO_DB]
        s = Store(db[COLLECTION], db[META], DuplicateKeyError)
        await s.ensure_indexes()
        _store = s
    return _store


# ---------------------------------------------------------------- YouTube Music
class ApiError(Exception):
    pass


async def _ytm_call(fn_name: str, *args, **kwargs):
    """One call to ytmusicapi in a thread, with timeout and exponential backoff (+ jitter). Counts every request."""
    from services import music_search

    client = music_search.ytm_client()
    fn = getattr(client, fn_name, None)
    if fn is None:
        raise ApiError(f"the installed ytmusicapi has no {fn_name}()")
    last = None
    for attempt in range(Settings.retries + 1):
        status["requests"] += 1
        try:
            return await asyncio.wait_for(asyncio.to_thread(lambda: fn(*args, **kwargs)), Settings.timeout)
        except asyncio.TimeoutError as e:
            last = e
        except Exception as e:  # noqa: BLE001 (rate limit, network, changed response ...)
            last = e
        if attempt < Settings.retries:
            await asyncio.sleep(min(2 ** attempt * 2, 60) * (0.8 + 0.4 * random.random()))
    raise ApiError(f"{fn_name} failed: {type(last).__name__} {str(last)[:100]}")


# ---------------------------------------------------------------- year-by-year sweep
SWEEP_LANGS = ("Bollywood Hindi", "Punjabi", "Haryanvi", "Bhojpuri")
SWEEP_EVERGREEN = ("evergreen Bollywood romantic", "90s evergreen Hindi", "80s old Hindi classic songs", "70s golden era Hindi songs",
                   "60s old Hindi songs", "Kishore Kumar hits", "Lata Mangeshkar hits", "Mohammed Rafi hits", "Udit Narayan Alka Yagnik hits",
                   "Kumar Sanu hits", "Punjabi evergreen hits", "Haryanvi evergreen hits", "Bhojpuri evergreen hits", "Rajasthani songs",
                   "Gujarati songs", "Marathi songs", "Bengali songs", "Tamil hits", "Telugu hits")
sweep = {"pos": 0, "fetched": False, "buf": [], "on": True}


SWEEP_VARIANTS = ("top songs", "superhit songs", "romantic songs", "sad songs", "party dance songs", "new songs", "hit songs", "best songs")


def sweep_queries(this_year: int | None = None) -> list[tuple[str, int | None, str]]:
    """(search text, year or None, kind). One year at a time, newest first (this year, then one less ... down to 1990): for each
    language a playlist search plus several song searches (top / superhit / romantic / sad / party ...), which together reach
    1000+ different songs per year. Evergreen lists come last."""
    top = this_year or datetime.now(timezone.utc).year
    out = []
    for y in range(top, 1989, -1):
        for lang in SWEEP_LANGS:
            out.append((f"{lang} top songs {y}", y, "playlist"))
        for var in SWEEP_VARIANTS:
            for lang in SWEEP_LANGS:
                out.append((f"{lang} {var} {y}", y, "songs"))
    return out + [(q, None, "songs") for q in SWEEP_EVERGREEN] + [(q, None, "playlist") for q in SWEEP_EVERGREEN]


def _year_ok(item: dict, year: int | None) -> bool:
    y = str(item.get("year") or "").strip()
    return year is None or not y.isdigit() or int(y) == year


async def _sweep_fill(st, max_requests: int, start: int):
    """Keep ``sweep['buf']`` stocked with songs not collected yet, working through the query list in order."""
    qs = sweep_queries()
    for _ in range(4):  # a few queries at most per cycle
        buf = []
        for r in sweep["buf"]:
            try:
                if not await st.known_version(r):
                    buf.append(r)
            except Exception:  # noqa: BLE001
                buf.append(r)
        sweep["buf"] = buf
        if buf or sweep["pos"] >= len(qs) or status["requests"] - start >= max_requests:
            return
        if sweep["fetched"]:
            sweep["pos"] += 1
        if sweep["pos"] >= len(qs):
            return
        sweep["fetched"] = True
        text, year, kind = qs[sweep["pos"]]
        try:
            from database import credentials as cred

            await cred.set_kv("ytm_sweep_pos", str(sweep["pos"]))
        except Exception:  # noqa: BLE001
            pass
        try:
            if kind == "playlist":  # the three best playlists of that search, up to 300 songs each
                items = []
                found = await _ytm_call("search", text, filter="playlists", limit=5, ignore_spelling=True)
                for pl in (found or [])[:3]:
                    pid = (pl or {}).get("browseId") or ""
                    pid = pid[2:] if pid.startswith("VL") else pid
                    if pid and status["requests"] - start < max_requests + 6:
                        data = await _ytm_call("get_playlist", pid, limit=300)
                        items += (data or {}).get("tracks") or []
            else:
                items = await _ytm_call("search", text, filter="songs", limit=150, ignore_spelling=True)
        except ApiError as e:
            log.warning("sweep search %r failed: %s", text, e)
            return
        recs, seen_ids = [], set()
        for it in items or []:
            if not _year_ok(it, year):
                continue
            rec = parse_item(it)
            if rec and rec["video_id"] not in seen_ids:
                seen_ids.add(rec["video_id"])
                recs.append(rec)
        status["sweep_now"] = f"{text} ({len(recs)})"
        sweep["buf"] = recs


async def fetch_candidates(max_requests: int) -> list[dict]:
    """Songs from YouTube Music's Explore -> Trending / Top songs. Shuffled. A playlist id found there is opened too (up to
    100 songs, ytmusicapi pages through it). Stops after ``max_requests`` API calls."""
    start = status["requests"]
    explore = await _ytm_call("get_explore")
    if not isinstance(explore, dict):
        raise ApiError("get_explore() returned an unexpected answer")
    found: dict[str, dict] = {}
    sections = [explore.get(k) for k in _SECTIONS if isinstance(explore.get(k), dict)]
    random.shuffle(sections)
    for sec in sections:
        for it in sec.get("items") or []:
            rec = parse_item(it)
            if rec:
                found.setdefault(rec["video_id"], rec)
    for sec in sections:
        pid = sec.get("playlist")
        if not pid or status["requests"] - start >= max_requests:
            continue
        try:
            data = await _ytm_call("get_playlist", pid, limit=100)
        except ApiError as e:
            log.warning("trending playlist not read: %s", e)
            continue
        for it in (data or {}).get("tracks") or []:
            rec = parse_item(it)
            if rec:
                found[rec["video_id"]] = {**found.get(rec["video_id"], {}), **{k: v for k, v in rec.items() if v}}
    out = list(found.values())
    random.shuffle(out)
    if sweep["on"]:  # then the old songs, newest year first (the radio plays them in the order they were collected)
        try:
            await _sweep_fill(await store(), max_requests, start)
            seen = {r["video_id"] for r in out}
            out += [r for r in sweep["buf"] if r["video_id"] not in seen][: max(Settings.songs_per_cycle * 3, 30)]
        except Exception as e:  # noqa: BLE001
            log.warning("sweep: %s", e)
    return out


# ---------------------------------------------------------------- publishing
def format_message(rec: dict) -> str:
    when = rec.get("collected_at") or datetime.now(timezone.utc)
    when = when.strftime("%Y-%m-%d %H:%M UTC") if hasattr(when, "strftime") else str(when)
    e = html.escape
    return ("🎵 <b>NEXA MUSIC – TRENDING DATASET</b>\n\n"
            f"🎧 Song: {e(rec['title'])}\n\n👤 Artist: {e(rec.get('artist') or '—')}\n\n💿 Album: {e(rec.get('album') or '—')}\n\n"
            f"⏱ Duration: {e(rec.get('duration') or '—')}\n\n🆔 Video ID: <code>{e(rec['video_id'])}</code>\n\n"
            f"📈 Source: {SOURCE}\n\n📅 Collected: {e(when)}")


def target_chat() -> int:
    from services import logchat

    return Settings.channel_id or logchat.target()


async def _send(text: str):
    from services import botapi

    await botapi.call("sendMessage", chat_id=target_chat(), text=text, parse_mode="HTML",
                      link_preview_options={"is_disabled": True})


async def publish_pending(st: Store, send=None, limit: int = 20) -> int:
    """Post every collected-but-unpublished song (new ones and earlier failures). Never inserts or collects anything."""
    send = send or _send
    done = 0
    for rec in await st.to_publish(limit):
        try:
            await send(format_message(rec))
        except Exception as e:  # noqa: BLE001
            wait = _flood_wait(str(e))
            await st.mark(rec["video_id"], False)
            await st.inc(failed_publications=1)
            await st.set_meta(last_error=f"publish: {str(e)[:120]}")
            status["last_error"] = f"publish: {str(e)[:120]}"
            if wait:  # Telegram asked us to slow down: stop this round, the rest stays pending
                await asyncio.sleep(min(wait, 60))
                break
            continue
        await st.mark(rec["video_id"], True)
        done += 1
        await asyncio.sleep(1.2)  # gently: one message a bit more than a second
    return done


def _flood_wait(err: str) -> int:
    m = re.search(r"retry[_ ]after[^\d]*(\d+)|flood[_ ]?wait[^\d]*(\d+)", err, re.I)
    return int(next((g for g in m.groups() if g), 0)) if m else 0


# ---------------------------------------------------------------- one cycle + the worker
status = {"vault_saved": 0, "vault_error": "", "radio_chat": 0, "radio_last": "", "radio_error": "", "radio_played": 0, "running": False, "requests": 0, "cycles": 0, "last_error": "", "last_cycle": 0.0, "now": ""}
_task: asyncio.Task | None = None
_radio_task: asyncio.Task | None = None
_vault_task: asyncio.Task | None = None
_lock = asyncio.Lock()


async def run_cycle(st: Store | None = None, fetch=None, send=None) -> dict:
    """One collection cycle. ``fetch`` / ``send`` are replaceable for tests."""
    st = st or await store()
    fetch = fetch or fetch_candidates
    result = {"new": 0, "duplicates": 0, "published": 0, "error": ""}
    async with _lock:  # a manual /trending collect never overlaps the loop
        result["published"] += await publish_pending(st, send)  # retry earlier failures first
        before = status["requests"]
        try:
            cands = await fetch(Settings.max_requests)
        except ApiError as e:
            result["error"] = str(e)
            status["last_error"] = str(e)
            await st.set_meta(last_error=str(e)[:200])
            await st.inc(api_requests=status["requests"] - before)
            return result
        await st.inc(api_requests=status["requests"] - before, discovered=len(cands))
        if not cands:
            result["error"] = "YouTube Music returned no trending songs"
            return result
        for rec in cands:  # already shuffled
            if result["new"] >= Settings.songs_per_cycle:
                break
            try:
                if await st.known_version(rec) or not await st.claim(rec):
                    result["duplicates"] += 1
                    continue
            except Exception as e:  # noqa: BLE001 (database trouble: stop the cycle, try again next time)
                result["error"] = f"database: {type(e).__name__}"
                break
            result["new"] += 1
            status["now"] = rec["title"][:60]
        if result["duplicates"]:
            await st.inc(duplicates=result["duplicates"])
        result["published"] += await publish_pending(st, send)
        if result["new"]:
            await st.set_meta(last_success=datetime.now(timezone.utc))
        status["cycles"] += 1
        status["last_cycle"] = time.time()
    return result


# ---------------------------------------------------------------- saving the collected songs into the song vault
async def vault_tick(st: Store, is_stored=None, get_src=None, store_fn=None, max_seconds: int | None = None) -> str:
    """Take ONE collected song that is not in the vault yet, download its audio from YouTube with yt-dlp (never JioSaavn) and
    store it in the song vault (the same private channel and tags as every song the bot plays). Returns what happened."""
    if not (is_stored and get_src and store_fn):  # the real bot; tests pass their own
        from services import audio_provider, vault

        if not vault.enabled():
            return "vault off"
        is_stored = is_stored or vault.already_stored
        get_src = get_src or audio_provider._get_source
        max_seconds = max_seconds or config.VAULT_MAX_SECONDS

        async def store_fn(key, track, src):
            vault._storing.add(key)
            await vault._store_safe(key, track, src)
    role = "worker" if config.WORKER_MODE else "main"
    await st.release_stale_vault()
    rec = None
    for cand in await st.next_for_vault(role):
        if await st.claim_for_vault(cand):  # the other machine may have taken it a moment ago: then try the next
            rec = cand
            break
    if not rec:
        return "idle"
    track, key = radio_track(rec), "yt:" + rec["video_id"]
    if max_seconds and track.duration and track.duration > max_seconds:
        await st.mark_vault(rec["video_id"], "main_only" if role == "worker" else "skipped")  # the main bot has a higher limit
        return "skipped (too long)" if role == "main" else "too long for the worker (left for the main bot)"
    if await is_stored(key, track):
        await st.mark_vault(rec["video_id"], "stored")
        return f"already in the vault: {rec['title'][:40]}"
    src = None
    try:
        src = await get_src(track)
        if src:
            await store_fn(key, track, src)
    except Exception as e:  # noqa: BLE001
        status["vault_error"] = f"{type(e).__name__}: {str(e)[:100]}"
    if src and await is_stored(key, track):
        await st.mark_vault(rec["video_id"], "stored")
        status["vault_saved"] += 1
        return f"stored: {rec['title'][:40]}"
    if not src and role == "worker" and rec.get("vault_status") != "main_only":
        # YouTube asked this machine to sign in (no cookies here): the main bot has the cookies, so it takes the song. No try is used up.
        await st.mark_vault(rec["video_id"], "main_only")
        return "blocked here (left for the main bot)"
    if await st.vault_try(rec["video_id"]) >= 3:  # three real tries: give up on this one, the next song goes on
        await st.mark_vault(rec["video_id"], "failed")
    else:
        await st.mark_vault(rec["video_id"], None)  # free again for the next try (any machine)
    status["vault_error"] = status["vault_error"] or f"could not store {rec['title'][:40]}"
    return "failed"


async def _vault_loop():
    try:
        while True:
            pause = 30
            if Settings.enabled_vault_ready():
                try:
                    st = await store()
                    mode = await st.get_vault_mode() if Settings.vault_save or config.WORKER_MODE else "off"
                    if mode not in ("both", "worker" if config.WORKER_MODE else "main"):
                        await asyncio.sleep(60)
                        continue
                    r = await vault_tick(st)
                    if r != "idle":
                        log.info("trending -> vault: %s", r)
                        pause = 12 if r.startswith(("stored", "already", "skipped", "blocked", "too long")) else 45
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    status["vault_error"] = f"{type(e).__name__}: {str(e)[:100]}"
                    pause = 60
            await asyncio.sleep(pause)
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------- the radio: plays the collected songs in ONE group
RADIO_NAME = "Trending"
RADIO_AHEAD = 2  # songs of ours waiting in the queue; more are added as they play


def is_radio(chat_id: int) -> bool:
    """True for the one group the radio plays in 24/7 (while the collector is on): no auto-pause, no auto-leave."""
    return bool(Settings.radio_chat and chat_id == Settings.radio_chat and status["running"])


def radio_track(rec: dict):
    from services.models import Track

    t = Track(title=(f"{rec['artist']} - {rec['title']}" if rec.get("artist") else rec["title"]),
              url=f"https://www.youtube.com/watch?v={rec['video_id']}", duration=int(rec.get("duration_seconds") or 0),
              thumbnail=rec.get("thumbnail") or "", requested_by=0, requested_name=RADIO_NAME, source="youtube")
    t.ytdlp_only = True  # every song of the radio is downloaded from YouTube with yt-dlp, never from JioSaavn
    return t


async def radio_tick(st: Store, chat_id: int, play=None, upcoming=None, ensure=None) -> str:
    """Keep ~RADIO_AHEAD of our songs queued in the radio group. Returns what it did (for tests and the log)."""
    if not (play and upcoming and ensure):  # the real player; tests pass their own
        from services import player, queue_manager

        play = play or player.play_or_queue
        upcoming = upcoming or queue_manager.upcoming
        ensure = ensure or player.ensure_assistant
    ours = [t for t in upcoming(chat_id) if getattr(t, "requested_name", "") == RADIO_NAME]
    if len(ours) >= RADIO_AHEAD or len(upcoming(chat_id)) >= RADIO_AHEAD + 2:
        return "enough queued"
    err = await ensure(chat_id)
    if err:
        status["radio_error"] = str(err)[:120]
        return "assistant not in the group"
    cands = await st.next_for_radio(1)
    replay = False
    if not cands:
        pool = await st.replay_pool()
        if not pool:
            return "nothing collected yet"
        cands, replay = [random.choice(pool)], True
    rec = cands[0]
    if not replay and not await st.claim_for_radio(rec["video_id"]):
        return "taken by another worker"
    res, _pos = await play(chat_id, radio_track(rec))
    if res == "error":
        status["radio_error"] = f"could not start: {rec['title'][:40]}"
        return "error"
    status["radio_last"], status["radio_played"] = rec["title"][:60], status["radio_played"] + 1
    status["radio_error"] = ""
    return f"{res}: {rec['title'][:40]}"


async def _radio_loop():
    try:
        while True:
            chat = Settings.radio_chat
            if chat:
                try:
                    r = await radio_tick(await store(), chat)
                    if not r.startswith(("enough", "nothing")):
                        log.info("trending radio in %s: %s", chat, r)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    status["radio_error"] = f"{type(e).__name__}: {str(e)[:100]}"
                    log.warning("trending radio: %s", status["radio_error"])
            await asyncio.sleep(25)
    except asyncio.CancelledError:
        pass


async def _loop():
    status["running"] = True
    log.info("trending collector started (every %ss, %s songs per cycle)", Settings.interval, Settings.songs_per_cycle)
    try:
        while True:
            try:
                r = await run_cycle()
                log.info("trending cycle: %s new, %s duplicates, %s published%s", r["new"], r["duplicates"], r["published"],
                         f", error: {r['error']}" if r["error"] else "")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                status["last_error"] = f"{type(e).__name__}: {str(e)[:100]}"
                log.warning("trending cycle failed: %s", status["last_error"])
            await asyncio.sleep(Settings.interval * (0.9 + 0.2 * random.random()))
    except asyncio.CancelledError:
        pass
    finally:
        status["running"] = False
        log.info("trending collector stopped")


_extra_savers: list = []


def start_worker_saver(threads: int = 1):
    """A worker VPS also saves collected songs into the vault, next to the main bot and the other workers (see /trending vault).
    ``threads`` = how many songs it downloads at the same time. Every song is claimed by one machine only."""
    global _vault_task
    if not _vault_task or _vault_task.done():
        _vault_task = asyncio.ensure_future(_vault_loop())
    _extra_savers[:] = [t for t in _extra_savers if not t.done()]
    while len(_extra_savers) < max(threads, 1) - 1:
        _extra_savers.append(asyncio.ensure_future(_vault_loop()))
    return _vault_task


def start() -> bool:
    """False when already running (never two workers)."""
    global _task, _radio_task, _vault_task
    if _task and not _task.done():
        return False
    _task = asyncio.ensure_future(_loop())
    if not _vault_task or _vault_task.done():
        _vault_task = asyncio.ensure_future(_vault_loop())
    if not _radio_task or _radio_task.done():
        _radio_task = asyncio.ensure_future(_radio_loop())
    return True


async def stop() -> bool:
    global _task, _radio_task, _vault_task
    if not _task or _task.done():
        return False
    for t in (_task, _radio_task, _vault_task):
        if t and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
    _task = _radio_task = _vault_task = None
    return True


async def load_settings():
    """Owner overrides from the database (kv), then auto-start when enabled."""
    from database import credentials as cred

    for name, attr in KV_KEYS.items():
        raw = await cred.get_kv(f"ytm_{name}", "")
        if raw:
            setattr(Settings, attr, type(getattr(Settings, attr))(float(raw)) if isinstance(getattr(Settings, attr), (int, float)) else raw)
    rc = await cred.get_kv("ytm_radio_chat", "")
    Settings.radio_chat = int(rc) if rc.lstrip("-").isdigit() else 0
    Settings.vault_save = (await cred.get_kv("ytm_vault", "1")) != "0"
    sweep["on"] = (await cred.get_kv("ytm_sweep", "1")) != "0"
    sp = await cred.get_kv("ytm_sweep_pos", "")
    sweep["pos"] = int(sp) if sp.isdigit() else 0
    ch = await cred.get_kv("ytm_channel", "")
    if ch.lstrip("-").isdigit() and int(ch):
        Settings.channel_id = int(ch)
    on = await cred.get_kv("ytm_on", "")
    Settings.enabled = (on == "1") if on else Settings.enabled
    if Settings.enabled and config.MONGO_URL:
        start()


async def describe() -> str:
    s = status
    head = f"YOUTUBE MUSIC COLLECTOR\n\nStatus: {'RUNNING' if s['running'] else 'STOPPED'}\n"
    if not config.MONGO_URL:
        return head + "\nMongoDB is not configured (set MONGO_URL in .env)."
    try:
        st = await asyncio.wait_for(store(), 15)
        t = await asyncio.wait_for(st.stats(), 15)
    except Exception as e:  # noqa: BLE001
        return head + f"\nMongoDB not reachable: {type(e).__name__}"
    last = t["last_success"].strftime("%Y-%m-%d %H:%M UTC") if hasattr(t["last_success"], "strftime") else "never"
    return (head + f"\nAPI Requests: {t['api_requests']}\nSongs Discovered: {t['discovered']}\nUnique Songs Collected: {t['collected']}\n"
            f"Duplicates Skipped: {t['duplicates']}\nPublished: {t['published']}\nWaiting to publish: {t['unpublished']}\n"
            f"Failed Publications: {t['failed_publications']}\n"
            f"Saved in the vault: {t['vault_stored']} · waiting {t['vault_waiting']} · gave up {t['vault_failed']}"
            f"{' · ⚠️ ' + s['vault_error'] if s['vault_error'] else ''}{'' if Settings.vault_save else ' · (saving is OFF)'}\nLast successful collection: {last}\n"
            f"Last API error: {t['last_error'] or s['last_error'] or '—'}\n\n"
            f"Every {Settings.interval}s · {Settings.songs_per_cycle} songs per cycle · max {Settings.max_requests} requests · "
            f"duration tolerance {Settings.tolerance}s · channel {target_chat()}\n\n"
            f"HISTORY SWEEP (2026 → 1990, then evergreen): {'ON' if sweep['on'] else 'OFF'} · step {sweep['pos'] + 1}/{len(sweep_queries())}"
            f" · now: {status.get('sweep_now') or '—'}\n\n"
            f"RADIO (plays them 24/7): " + (f"group {Settings.radio_chat} · played {s['radio_played']} · last: {s['radio_last'] or '—'}"
                                          + (f" · ⚠️ {s['radio_error']}" if s["radio_error"] else "") if Settings.radio_chat else "off — /trending radio <group id>"))
