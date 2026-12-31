"""Playlist -> vault jobs. When someone plays a playlist / album link (YouTube, Spotify, Apple Music ...), every song of it is
also queued here in MongoDB (collection ``vault_jobs``). The second VPS (the vault worker) takes the jobs one by one,
downloads each song and stores it in the same vault channel, so the next play is instant and the main bot does no extra work.

* One job per song, keyed like the vault (yt:<id>, sv:<id>, or q:<words> for a Spotify/Apple title); a song queued twice is
  one job (upsert), a song already in the vault is skipped by the worker.
* The main bot only writes jobs. Only the worker (config.WORKER_MODE) processes them.
* Both machines already share one MongoDB (MONGO_URL).
"""
import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import config

log = logging.getLogger("vault_jobs")

COLLECTION = "vault_jobs"
MAX_PER_PLAYLIST = 600  # the vault gets the WHOLE playlist; only the play queue is limited (MAX_PLAYLIST_IMPORT)
MAX_TRIES = 3
PACE = 6.0  # seconds between songs on the worker
STALE_SECONDS = 1800  # a job "working" for 30 minutes was lost with a crashed worker: it goes back to pending
status = {"done": 0, "skipped": 0, "failed": 0, "now": "", "last_error": "", "running": False}
_coll = None


def _norm(text: str) -> str:
    return " ".join(re.findall(r"\w+", (text or "").lower()))[:120]


def job_key(track) -> str | None:
    url = track.url or ""
    if url.startswith("saavn:"):
        return "sv:" + url[6:]
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})", url)
    if m and track.source == "youtube":
        return "yt:" + m.group(1)
    q = _norm(url[7:] if url.startswith("search:") else track.title)
    return "q:" + q if q else None


async def coll():
    global _coll
    if _coll is None:
        from services import mongo_backup

        c = mongo_backup.runtime_client()[config.MONGO_DB][COLLECTION]
        await c.create_index("status")
        _coll = c
    return _coll


async def enqueue(tracks, c=None, limit: int = MAX_PER_PLAYLIST) -> int:
    """Queue the songs of a playlist. Returns how many were new jobs. Never raises (the playlist plays regardless)."""
    if c is None and not (config.MONGO_URL and not config.WORKER_MODE):
        return 0
    n = 0
    try:
        c = c or await coll()
        for t in list(tracks)[:limit]:
            key = job_key(t)
            if not key:
                continue
            doc = {"title": t.title, "url": t.url, "source": t.source, "duration": int(t.duration or 0), "status": "pending",
                   "tries": 0, "created": datetime.now(timezone.utc), "error": ""}
            res = await c.update_one({"_id": key}, {"$setOnInsert": doc}, upsert=True)
            if getattr(res, "upserted_id", None) is not None:
                n += 1
        if n:
            log.info("playlist: %s new song(s) queued for the vault worker", n)
    except Exception as e:  # noqa: BLE001
        log.info("could not queue playlist songs: %s", type(e).__name__)
    return n


async def full_playlist(url: str, fallback) -> list:
    """Every song of the link (not just the few that go into the play queue). Falls back to what the play queue got."""
    from services import link_resolver, music_search
    from services.models import Track

    try:
        if link_resolver.platform(url) and link_resolver.platform(url) != "saavn":
            names = await link_resolver.to_queries(url, MAX_PER_PLAYLIST)
            if len(names) > len(fallback):
                return [Track(title=q, url=f"search:{q}", source="query") for q in names]
        elif music_search._is_collection_url(url):
            info, _ = await music_search.ytdlp_util.run(music_search._url_work(url, True, MAX_PER_PLAYLIST))
            out = []
            for e in (info or {}).get("entries") or []:
                vid = (e or {}).get("id") or ""
                if re.fullmatch(r"[\w-]{11}", vid):
                    out.append(Track(title=e.get("title") or "Unknown", url=f"https://www.youtube.com/watch?v={vid}",
                                     duration=int(e.get("duration") or 0), source="youtube"))
            if len(out) > len(fallback):
                return out
    except Exception as e:  # noqa: BLE001
        log.info("full playlist not read (%s), using the play-queue part", type(e).__name__)
    return list(fallback)


async def enqueue_playlist(url: str, fallback) -> int:
    if not config.MONGO_URL or config.WORKER_MODE:
        return 0
    tracks = await full_playlist(url, fallback)
    return await enqueue(tracks)


async def counts(c=None) -> dict:
    c = c or await coll()
    return {s: await c.count_documents({"status": s}) for s in ("pending", "working", "done", "failed")}


async def retry_failed(c=None) -> int:
    c = c or await coll()
    res = await c.update_many({"status": "failed"}, {"$set": {"status": "pending", "tries": 0}})
    return getattr(res, "modified_count", 0)


async def _claim(c):
    from pymongo import ReturnDocument

    return await c.find_one_and_update({"status": "pending"}, {"$set": {"status": "working", "started": time.time()}},
                                       sort=[("created", 1)], return_document=ReturnDocument.AFTER)


async def process_one(c, claim=None, resolve=None, have=None, fetch=None, store=None, max_seconds: int | None = None) -> str:
    """Take one pending job and make the song appear in the vault. Pluggable pieces are for the tests."""
    job = await (claim or _claim)(c)
    if not job:
        return "idle"
    from services.models import Track

    from services import vault

    if not (resolve and have and fetch and store):
        from services import audio_provider, music_search

        async def resolve(t):
            return await music_search.materialize(t) if t.source == "query" else t

        have, fetch = vault.already_stored, audio_provider._get_source

        async def store(key, track, src):
            await vault.store(key, track, src, nice=True)

        max_seconds = max_seconds or config.VAULT_MAX_SECONDS
    key = job["_id"]
    t = Track(title=job.get("title") or "", url=job.get("url") or "", duration=int(job.get("duration") or 0), source=job.get("source") or "youtube")
    err = ""
    try:
        real = await resolve(t)
        if not real:
            err = "no match found"
        else:
            from services import vault as _v  # key of the real song (a Spotify title becomes a YouTube / JioSaavn key)

            vkey = _v.key_for(real) if hasattr(_v, "key_for") else key
            vkey = vkey or key
            if max_seconds and real.duration and real.duration > max_seconds:
                await c.update_one({"_id": key}, {"$set": {"status": "done", "error": "too long"}})
                status["skipped"] += 1
                return "skipped (too long)"
            if await have(vkey, real):
                await c.update_one({"_id": key}, {"$set": {"status": "done", "error": "already there"}})
                status["skipped"] += 1
                return f"already in the vault: {real.title[:40]}"
            src = await fetch(real)
            if not src:
                err = "no audio source"
            else:
                vault.busy_keys.discard(vkey)
                await store(vkey, real, src)
                if await have(vkey, real):
                    await c.update_one({"_id": key}, {"$set": {"status": "done", "error": ""}})
                    status["done"] += 1
                    status["now"] = real.title[:60]
                    return f"stored: {real.title[:40]}"
                if vkey in vault.busy_keys:  # another machine is storing it right now: look again later, do not count a try
                    vault.busy_keys.discard(vkey)
                    await c.update_one({"_id": key}, {"$set": {"status": "pending"}})
                    return f"busy elsewhere: {real.title[:40]}"
                err = "upload did not finish"
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:100]}"
    tries = int(job.get("tries") or 0) + 1
    await c.update_one({"_id": key}, {"$set": {"status": "failed" if tries >= MAX_TRIES else "pending", "tries": tries, "error": err}})
    status["last_error"] = err
    if tries >= MAX_TRIES:
        status["failed"] += 1
    return f"failed ({err})"


async def _requeue_stale(c):
    await c.update_many({"status": "working", "started": {"$lt": time.time() - STALE_SECONDS}}, {"$set": {"status": "pending"}})


async def run_worker():
    """Worker loop (second VPS): jobs one after another, slowly. Survives database hiccups."""
    status["running"] = True
    while True:
        pause = 20
        try:
            c = await coll()
            await _requeue_stale(c)
            r = await process_one(c)
            if r != "idle":
                log.info("vault job: %s", r)
                pause = PACE * (0.8 + 0.4 * __import__("random").random())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            status["last_error"] = f"{type(e).__name__}: {str(e)[:100]}"
            pause = 60
        await asyncio.sleep(pause)


def start():
    return asyncio.ensure_future(run_worker())
