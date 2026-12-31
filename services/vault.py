"""Song vault: every song played is converted to MP3 (tags + cover art embedded), posted to a private Telegram channel
and remembered by its file id. The next time anyone plays that song, in any group, it is fetched from Telegram: no
YouTube search, no yt-dlp, no quota.

Keys: "yt:<video id>" for YouTube, "sv:<id>" for JioSaavn. Settings (channel, on/off) live in the owner panel (kv).
"""
import asyncio
import html
import io
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.request

import config
from database import vault as db
from services import botapi, rstore
from services.models import Track

log = logging.getLogger("vault")
_storing: set[str] = set()
_gate = asyncio.Semaphore(1)  # one conversion at a time: ffmpeg is the heavy part on a small VPS
_fetching: dict[str, asyncio.Future] = {}
status = {"stored": 0, "served": 0, "failed": 0, "last_error": ""}
_YT = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})")


def enabled() -> bool:
    return bool(config.VAULT_ENABLED and config.VAULT_CHAT_ID and config.BOT_TOKEN and shutil.which("ffmpeg"))


def key_for(track: Track) -> str | None:
    if track.video:
        return None
    url = track.url or ""
    if url.startswith("saavn:"):
        return "sv:" + url[6:]
    m = _YT.search(url)
    if m and track.source == "youtube":
        return "yt:" + m.group(1)
    return None


def song_id(key: str) -> str:
    """The short id shown to the owner (stable, derived from the key)."""
    import hashlib
    return "RM" + hashlib.sha1(key.encode()).hexdigest()[:10].upper()


_NOISE = re.compile(r"\s*[\(\[]?\b(official|lyric|lyrics|lyrical|audio|video|hd|4k|full|song|music video)\b[^\)\]|]*[\)\]]?\s*$", re.I)


def split_title(title: str) -> tuple[str, str]:
    """(song, artist) from a YouTube / JioSaavn title; artist '' when it can't be told.
    'Fallin For You - Shrey Singhal | Official Video' -> song first (titles with | are 'Song - Artist');
    'Arijit Singh - Tum Hi Ho' -> artist first; 'Song | HD Video Song | Movie ...' -> the first part is the song."""
    t = re.sub(r"\s*[\(\[](official|lyric|lyrics|audio|video|hd|4k)[^\)\]]*[\)\]]", "", title or "", flags=re.I)
    t = re.sub(r"\s*#\S+", "", t).strip()  # '#Video #Power Star ...' hashtags are not part of the name
    piped = " | " in t or "|" in t
    head = t.split("|")[0].strip() if piped else t
    head = _NOISE.sub("", head).strip(" -|") or head
    if " - " in head:
        a, b = (x.strip() for x in head.split(" - ", 1))
        return (a, b) if piped else (b, a)
    return head or t, ""


def _safe(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)


def _path(sid: str) -> str:
    return os.path.join(config.CACHE_DIR, f"vt_{_safe(sid)}.mp3")


_ALIAS_STOP = {"the", "a", "an", "and", "of", "full", "song", "video", "official", "lyrical", "lyrics", "audio", "hd", "4k", "new", "feat", "ft"}


def alias_key(title: str) -> str | None:
    """'n:<hash>' of the song's name words, so a song stored from JioSaavn is also found when someone plays the YouTube
    upload of the same song (and the other way round). Needs 2+ significant words; the caller also checks the length."""
    import hashlib
    song, _artist = split_title(title)
    words = sorted({w for w in re.sub(r"[^\w\s]", " ", song.lower()).split() if len(w) > 1 and w not in _ALIAS_STOP})
    if len(words) < 2 and not (words and len(words[0]) >= 6):
        return None
    return "n:" + hashlib.sha1(" ".join(words).encode()).hexdigest()[:14]


async def lookup(track: Track) -> str | None:
    """Local path of this song from the vault by its own key, else by the same-song alias (length within 5 s)."""
    key = key_for(track)
    if key:
        path = await fetch(key)
        if path:
            return path
    ak = alias_key(track.title)
    if ak:
        rec = await db.get(ak)
        if rec and (not track.duration or not rec.get("duration") or abs(rec["duration"] - track.duration) <= 5):
            return await fetch(ak)
    return None


# ------------------------------------------------------------------------------------------------ play from vault
async def fetch(key: str) -> str | None:
    """Local path of the stored MP3 for `key` (downloaded from Telegram if needed), or None when not stored/failed."""
    rec = await db.get(key)
    if not rec or not rec.get("file_id"):
        return None
    path = _path(rec.get("song_id") or key)
    if os.path.exists(path) and os.path.getsize(path) > 1024:
        os.utime(path)
        asyncio.ensure_future(_touch(key))
        status["served"] += 1
        return path
    running = _fetching.get(path)
    if running is not None:
        return await asyncio.shield(running)
    fut = asyncio.ensure_future(_download(key, rec, path))
    _fetching[path] = fut
    fut.add_done_callback(lambda _f, k=path: _fetching.pop(k, None))
    return await asyncio.shield(fut)


async def _touch(key: str):
    try:
        await db.touch(key)
    except Exception:  # noqa: BLE001
        pass


async def _download(key: str, rec: dict, path: str) -> str | None:
    try:
        os.makedirs(config.CACHE_DIR, exist_ok=True)
        if rec.get("bot") and rec["bot"] != BOT_ID:
            await _mtproto_download(rec, path, by_message=True)  # stored by the worker bot: read the channel post instead
        elif (rec.get("size") or 0) > BOT_API_LIMIT:
            await _mtproto_download(rec, path)  # Telegram's bot HTTP API stops at 20 MB; the bot's normal connection does not
        else:
            info = await botapi.call("getFile", file_id=rec["file_id"])
            url = f"{config.BOT_API_BASE}/file/bot{config.BOT_TOKEN}/{info['file_path']}"
            await asyncio.to_thread(_http_to_file, url, path)
    except botapi.BotApiError as e:
        if e.code in (400, 404):  # Telegram no longer has it (channel emptied / message deleted): store it again later
            await db.forget(key)
        status["last_error"] = f"getFile: {e.description}"[:120]
        return None
    except Exception as e:  # noqa: BLE001
        status["last_error"] = f"download: {type(e).__name__}"
        log.info("vault download failed for %s: %s", key, type(e).__name__)
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    if not os.path.exists(path) or os.path.getsize(path) < 1024:
        return None
    asyncio.ensure_future(_touch(key))
    status["served"] += 1
    return path


async def sync_loop():
    """Songs the worker bot stored (shared MongoDB index) become searchable here too, without waiting for a lookup."""
    from database import credentials as cred

    while True:
        await asyncio.sleep(60)
        try:
            if not config.MONGO_URL or config.WORKER_MODE:
                await asyncio.sleep(1800)
                continue
            since = int((await cred.get_kv("vault_sync")) or 0)
            while True:
                recs = await db.mongo_pull(since)
                for r in recs:
                    if not await db.get_local(r["key"]):
                        await db.put(r, mirror=False)
                    since = max(since, int(r.get("created") or 0))
                await cred.set_kv("vault_sync", str(since))
                if len(recs) < 500:
                    break
        except Exception as e:  # noqa: BLE001
            log.info("vault sync failed: %s", type(e).__name__)
        await asyncio.sleep(1800)


BOT_API_LIMIT = 19 * 1048576
BOT_ID = (config.BOT_TOKEN or "").split(":")[0]  # file ids only work for the bot that made them


async def _mtproto_download(rec: dict, path: str, by_message: bool = False) -> None:
    from services import ui

    if ui._bot is None:
        raise RuntimeError("bot connection not ready")
    target = rec["file_id"]
    if by_message:  # another bot's file id is useless here, but this bot (channel admin) can open the same post
        target = await ui._bot.get_messages(rec["chat_id"], rec["message_id"])
    got = await ui._bot.download_media(target, file_name=path + ".part")
    if not got or not os.path.exists(got):
        raise RuntimeError("download returned nothing")
    os.replace(got, path)


def _http_to_file(url: str, path: str):
    tmp = path + ".part"
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:  # noqa: S310
        shutil.copyfileobj(r, f)
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------------ store
def schedule(track: Track, src: str):
    """Fire and forget: after a song starts playing, convert + upload it in the background."""
    if not enabled() or not src:
        return
    if not getattr(track, "requested_by", 0):  # autoplay / radio / trending: nobody asked for it, the main server does not store it
        return
    key = key_for(track)
    if not key or key in _storing or (track.duration and track.duration > config.VAULT_MAX_SECONDS):
        return
    _storing.add(key)
    asyncio.ensure_future(_store_safe(key, track, src))


async def already_stored(key: str, track: Track) -> bool:
    """Same key, or the same song (same words + length within 5 s) already stored under another source's key."""
    if await db.get(key):
        return True
    ak = alias_key(track.title)
    if ak:
        rec = await db.get(ak)
        if rec and (not track.duration or not rec.get("duration") or abs(rec["duration"] - track.duration) <= 5):
            return True
    return False


async def _store_safe(key: str, track: Track, src: str):
    try:
        if await already_stored(key, track):
            return
        async with _gate:
            await store(key, track, src)
    except Exception as e:  # noqa: BLE001
        status["failed"] += 1
        status["last_error"] = f"store: {type(e).__name__}: {e}"[:160]
        log.info("vault store failed for %s: %s", key, status["last_error"])
    finally:
        _storing.discard(key)


def _fetch_bytes(url: str, limit: int = 3_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310
        return r.read(limit)


def _cover_jpeg(raw: bytes, size: int) -> bytes | None:
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        s = min(w, h)  # centre square crop
        im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s)).resize((size, size))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception:  # noqa: BLE001
        return None


async def _run(*args: str, timeout: int = 180) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "timeout"
    return p.returncode or 0, (err or b"").decode(errors="replace")[-300:]


async def convert(src: str, out: str, title: str, artist: str, cover: bytes | None, duration: int = 0, nice: bool = False) -> None:
    """src (file or URL) -> MP3 with ID3 title/artist/comment and the cover embedded."""
    cover_path = ""
    work = os.path.dirname(out)
    if cover:
        cover_path = os.path.join(work, "cover.jpg")
        with open(cover_path, "wb") as f:
            f.write(cover)
    cmd = (["nice", "-n", "15"] if nice and shutil.which("nice") else []) + ["ffmpeg", "-y", "-v", "error", "-i", src]
    if cover_path:
        cmd += ["-i", cover_path, "-map", "0:a:0", "-map", "1:v:0", "-c:v", "mjpeg",
                "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)", "-disposition:v", "attached_pic"]
    else:
        cmd += ["-map", "0:a:0", "-vn"]
    if config.VAULT_FADE:  # soft start and soft ending: each song fades out as the next one fades in
        fade = "afade=t=in:st=0:d=0.8"
        if duration and duration > 20:
            fade += f",afade=t=out:st={max(duration - 3.5, 0):.2f}:d=3.5"
        cmd += ["-af", fade]
    cmd += ["-c:a", "libmp3lame", "-b:a", _bitrate(duration), "-ar", "44100", "-id3v2_version", "3", "-write_id3v1", "1",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-metadata", "comment=Ria Music vault", out]
    code, err = await _run(*cmd, timeout=max(120, duration // 2 + 120))
    if code != 0 or not os.path.exists(out) or os.path.getsize(out) < 1024:
        raise RuntimeError(f"ffmpeg failed ({code}): {err.strip()[-120:]}")


def _yt_id(key: str) -> str:
    return key[3:] if key.startswith("yt:") else ""


async def _cover_for(track: Track, key: str) -> tuple[bytes | None, str]:
    """(cover image, its URL): the track's own thumbnail, else the YouTube picture for that video id (free, no API)."""
    from services import covers

    saved = covers.load(covers.key_from_vault_key(key))  # fetched once for the card already: no second download
    if saved:
        jpg = _cover_jpeg(saved, 600)
        if jpg:
            return jpg, track.thumbnail or ""
    urls = [track.thumbnail] if (track.thumbnail or "").startswith("http") else []
    vid = _yt_id(key)
    if vid:
        urls += [f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg", f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"]
    for u in urls:
        try:
            raw = await asyncio.to_thread(_fetch_bytes, u)
        except Exception:  # noqa: BLE001
            continue
        jpg = _cover_jpeg(raw, 600) if len(raw) > 2000 else None
        if jpg:
            covers.save(covers.key_from_vault_key(key), jpg)
            return jpg, u
    return None, ""


_LABEL_NOISE = re.compile(r"\s*(- topic|vevo|official( channel)?)\s*$", re.I)


async def _channel_name(vid: str) -> str:
    """The uploader's channel name from YouTube's oEmbed (free, no API key); '' when unknown."""
    from services import youtube_api

    try:
        t = await asyncio.wait_for(youtube_api.oembed(vid), 8)
    except Exception:  # noqa: BLE001
        return ""
    return _LABEL_NOISE.sub("", getattr(t, "channel", "") or "").strip() if t else ""


def _caption(title: str, artist: str, full_title: str, channel: str, views: int, duration: int, sid: str, key: str) -> str:
    """The channel post: song, singer, the full original title, uploader, views, length, id and key (under Telegram's 1024 limit)."""
    lines = [f"🎵 {title}", f"👤 {artist or 'Unknown'}"]
    if full_title and full_title.strip().lower() != title.strip().lower():
        lines.append(f"📝 {full_title}")
    info = []
    if channel:
        info.append(f"📺 {channel}")
    if views:
        info.append(f"👁 {views:,} views")
    if duration:
        info.append(f"⏱ {int(duration) // 60}:{int(duration) % 60:02d}")
    if info:
        lines.append(" · ".join(info))
    lines += [f"🆔 {sid}", f"🔑 {key}"]
    return "\n".join(lines)[:1000]


def _bitrate(seconds: int) -> str:
    """Long recordings get a lower bitrate so a 90-minute mix stays a sensible size."""
    rate = config.VAULT_BITRATE if seconds <= 900 else ("128k" if seconds <= 2400 else "96k")
    if config.WORKER_MODE and seconds > 0:  # a worker's upload must stay under the 19 MB the bot HTTP API takes: a 30-minute song gets ~80 kbps
        fit = int(18.5 * 1048576 * 8 / seconds / 1000)
        rate = f"{min(int(rate[:-1]), max(48, fit))}k"
    return rate


async def _store_inner(key: str, track: Track, src: str, nice: bool = False, bulk: bool = False) -> dict | None:
    full_title = html.unescape(track.title or "")
    title, artist = split_title(full_title)
    artist = html.unescape(artist)
    channel = getattr(track, "channel", "") or ""
    if _yt_id(key) and not (artist and channel):
        channel = channel or await _channel_name(_yt_id(key))
        artist = artist or channel
    work = tempfile.mkdtemp(prefix="vault_")
    try:
        cover, cover_url = await _cover_for(track, key)
        out = os.path.join(work, "song.mp3")
        await convert(src, out, title, artist or "Unknown", cover, track.duration, nice)
        size = os.path.getsize(out)
        sid = song_id(key)
        views = int(track.views or 0)
        caption = _caption(title, artist, full_title, channel, views, int(track.duration or 0), sid, key)
        thumb = _cover_jpeg(cover, 320) if cover else None
        if size <= BOT_API_LIMIT:
            with open(out, "rb") as f:
                audio = f.read()
            files = {"audio": (f"{re.sub(r'[^A-Za-z0-9 _.-]', '', title)[:60] or 'song'}.mp3", audio, "audio/mpeg")}
            if thumb:
                files["thumbnail"] = ("thumb.jpg", thumb, "image/jpeg")
            msg = await botapi.call("sendAudio", files=files, chat_id=config.VAULT_CHAT_ID, title=title, performer=artist or "Unknown",
                                    duration=int(track.duration or 0), disable_notification=True, caption=caption)
            au = msg.get("audio") or {}
            file_id, uid, mid = au.get("file_id"), au.get("file_unique_id", ""), msg.get("message_id", 0)
        else:  # over 19 MB: the bot HTTP API can't fetch it back, so it travels over the bot's normal connection
            file_id, uid, mid = await _mtproto_upload(out, title, artist, track.duration, caption, thumb, work)
        if not file_id:
            raise RuntimeError("Telegram returned no file id")
        rec = {"key": key, "song_id": sid, "file_id": file_id, "file_unique_id": uid,
               "chat_id": config.VAULT_CHAT_ID, "message_id": mid, "title": title,
               "artist": artist, "duration": int(track.duration or 0), "size": size,
               "source": track.source, "thumb": cover_url or track.thumbnail or "", "bot": BOT_ID,
               "full_title": full_title[:300], "channel": channel[:120], "views": views}
        if bulk and rstore.enabled():  # millions of songs: NOT into Atlas; the main bot reads them from the Redis mail-box
            await db.put(rec, mirror=False)
            from services import bulk as _bulk

            await _bulk.push_mailbox(rec)
        else:
            await db.put(rec)
        for q in _pending_q.pop(key, ()):  # typed requests that were answered with this song: next time, no search
            try:
                await db.query_put(q, key)
            except Exception:  # noqa: BLE001
                pass
        ak = alias_key(track.title)  # the same song under another source's key
        if ak and not await db.get(ak):
            await db.put({**rec, "key": ak}, mirror=not (bulk and rstore.enabled()))
        if rstore.enabled():  # every flow tells the shared "already have it" list
            from services import bulk as _bulk

            asyncio.ensure_future(_bulk.mark_seen(key, title, artist))
        if not config.WORKER_MODE:  # a worker keeps nothing: the song is in the channel, the file leaves this server
            # the converted file is also what we keep in the cache: next play on this VPS needs no download at all
            os.makedirs(config.CACHE_DIR, exist_ok=True)
            shutil.copyfile(out, _path(sid))
        status["stored"] += 1
        return rec
    finally:
        shutil.rmtree(work, ignore_errors=True)


_locks: dict[str, asyncio.Lock] = {}
busy_keys: set[str] = set()  # songs another machine was storing when we asked (not a failure)
LOCK_STALE = 1200  # a claim older than 20 minutes belongs to a machine that died


async def _claim(name: str) -> bool:
    """One machine at a time per song: the main bot and every worker share MongoDB, so a unique id there is the lock."""
    if rstore.enabled():  # Redis does this in one atomic step and keeps Atlas free
        try:
            return (await rstore.call("SET", "nx:lock:" + name, BOT_ID, "NX", "EX", LOCK_STALE)) is not None
        except Exception:  # noqa: BLE001
            return True
    if not config.MONGO_URL:
        return True
    try:
        from services import mongo_backup

        col = mongo_backup.runtime_client()[config.MONGO_DB]["vault_locks"]
        try:
            await col.insert_one({"_id": name, "t": time.time(), "bot": BOT_ID})
            return True
        except Exception as e:  # noqa: BLE001 (duplicate id = somebody else has it)
            if "duplicate" not in str(e).lower() and "E11000" not in str(e):
                return True  # database trouble: do not block storing
            res = await col.update_one({"_id": name, "t": {"$lt": time.time() - LOCK_STALE}}, {"$set": {"t": time.time(), "bot": BOT_ID}})
            return getattr(res, "modified_count", 0) == 1
    except Exception:  # noqa: BLE001
        return True


async def _release(name: str):
    if rstore.enabled():
        try:
            await rstore.call("DEL", "nx:lock:" + name)
        except Exception:  # noqa: BLE001
            pass
        return
    if not config.MONGO_URL:
        return
    try:
        from services import mongo_backup

        await mongo_backup.runtime_client()[config.MONGO_DB]["vault_locks"].delete_one({"_id": name})
    except Exception:  # noqa: BLE001
        pass


async def store(key: str, track: Track, src: str, nice: bool = False, bulk: bool = False) -> dict | None:
    """Store a song once. Two tasks here, or two machines, can never upload the same song at the same moment (that made the
    duplicates in the vault channel): a lock per song name, then a second look at the index inside it."""
    name = alias_key(track.title) or key
    lock = _locks.setdefault(name, asyncio.Lock())
    try:
        async with lock:
            if await already_stored(key, track):
                return await db.get(key)
            if not await _claim(name):
                log.info("vault: %s is being stored by another machine", key)
                busy_keys.add(key)
                return None
            try:
                return await _store_inner(key, track, src, nice, bulk)
            finally:
                await _release(name)
    finally:  # only AFTER the lock is released, and only if nobody waits on it (popping inside let a second lock appear)
        if not lock.locked() and not getattr(lock, "_waiters", None) and _locks.get(name) is lock:
            _locks.pop(name, None)


async def _mtproto_upload(path: str, title: str, artist: str, duration: int, caption: str, thumb: bytes | None, work: str):
    from services import ui

    if ui._bot is None:
        raise RuntimeError("bot connection not ready")
    kw = {}
    if thumb:
        tp = os.path.join(work, "thumb.jpg")
        with open(tp, "wb") as f:
            f.write(thumb)
        kw["thumb"] = tp
    m = await ui._bot.send_audio(config.VAULT_CHAT_ID, path, caption=caption, duration=int(duration or 0), performer=artist or "Unknown",
                                 title=title, disable_notification=True, **kw)
    return m.audio.file_id, m.audio.file_unique_id, m.id


def _raw_from(cover: bytes | None) -> bytes:
    return cover or b""


def _track_of(rec: dict) -> Track:
    key = rec["key"]
    url = f"saavn:{key[3:]}" if key.startswith("sv:") else f"https://www.youtube.com/watch?v={key[3:]}"
    thumb = rec.get("thumb") or (f"https://i.ytimg.com/vi/{key[3:]}/hqdefault.jpg" if key.startswith("yt:") else "")
    title = f"{rec['artist']} - {rec['title']}" if rec.get("artist") and rec["artist"] != "Unknown" else rec["title"]
    return Track(title=title, url=url, duration=int(rec.get("duration") or 0), thumbnail=thumb,
                 source="saavn" if key.startswith("sv:") else "youtube",
                 views=int(rec.get("views") or 0), plays=int(rec.get("plays") or 0))


def _fame(rec: dict) -> int:
    return int(rec.get("views") or 0) + 1000 * int(rec.get("plays") or 0)


_pending_q: dict[str, set] = {}  # song key -> typed requests waiting for that song to be stored


def _qkey(query: str) -> str:
    return " ".join(sorted(re.findall(r"\w+", (query or "").lower())))[:120]


async def find_songs(words: list[str]) -> list[dict]:
    """Stored songs whose title / artist contain ALL the words (any order), best known first."""
    out = []
    for key, title, artist in await db.all_titles():
        hay = f"{title} {artist}".lower()
        if all(w in hay for w in words):
            rec = await db.get_local(key)
            if rec:
                out.append(rec)
    out.sort(key=lambda r: (int(r.get("plays") or 0), int(r.get("views") or 0), int(r.get("created") or 0)), reverse=True)
    return out


async def remove_songs(recs: list[dict]) -> dict:
    """Delete songs completely: the post in the vault channel, the saved file on this server, the list entry here and in MongoDB
    (so the other servers stop finding it), and the memory of typed requests that pointed at it. Returns counts."""
    posts = 0
    for r in recs:
        if r.get("message_id") and r.get("chat_id"):
            try:
                await botapi.call("deleteMessage", chat_id=r["chat_id"], message_id=r["message_id"])
                posts += 1
            except Exception as e:  # noqa: BLE001 (already gone / no right to delete)
                log.info("vault post %s not deleted: %s", r.get("message_id"), type(e).__name__)
        try:
            os.remove(_path(r["song_id"]))
        except (OSError, KeyError, TypeError):
            pass
    keys = [r["key"] for r in recs]
    await db.forget_many(keys)
    for k in keys:
        try:
            await db.query_forget_key(k)
        except Exception:  # noqa: BLE001
            pass
    if config.MONGO_URL:  # trending songs deleted from the vault may be downloaded again (fresh, correct)
        try:
            from services import ytm_trending

            c = (await ytm_trending.store()).coll
            for k in keys:
                if k.startswith("yt:"):
                    await c.update_one({"video_id": k[3:]}, {"$set": {"vault_status": None, "vault_tries": 0}})
        except Exception:  # noqa: BLE001
            pass
    return {"songs": len(keys), "posts": posts}


async def forget_query(query: str) -> int:
    """Forget what this typed request was answered with (the next play searches again)."""
    return await db.query_delete(_qkey(query))


async def note_query(query: str, track: Track) -> None:
    """Remember that this typed request was answered with this song, so asking again skips the search."""
    key = key_for(track)
    q = _qkey(query)
    if not key or not q or not enabled():
        return
    if await db.get_local(key):
        await db.query_put(q, key)
    elif len(_pending_q) < 500:
        _pending_q.setdefault(key, set()).add(q)


async def by_query(query: str) -> Track | None:
    """The song a same request got last time, straight from the vault. None when unknown."""
    if not enabled():
        return None
    q = _qkey(query)
    if not q:
        return None
    try:
        key = await db.query_get(q)
        rec = await db.get_local(key) if key else None
    except Exception:  # noqa: BLE001
        return None
    if not rec or not rec.get("file_id"):
        return None
    t = _track_of(rec)
    t.plays = max(t.plays, 5)
    return t


async def search(query: str, limit: int = 5) -> list[Track]:
    """Songs already in the vault that match every word of the query. Searching here costs no API call at all."""
    if not (enabled() and config.VAULT_SEARCH):
        return []
    words = [w for w in re.findall(r"\w+", query.lower()) if w not in _ALIAS_STOP]
    if not words or len(words) > 8 or query.strip().startswith(("http://", "https://")):
        return []
    try:
        rows = await db.search(words, max(limit * 6, 30))
    except Exception:  # noqa: BLE001
        return []
    from services import relevance

    ranked = relevance.rank(query, rows, key=lambda r: (r.get("title") or "", r.get("artist") or ""))
    good = [(sc, r) for sc, r in ranked if sc >= relevance.GOOD]
    if good:  # among the songs that match about equally well, the famous one (most views / most plays) goes first
        top = good[0][0]
        near = sorted((x for x in good if x[0] >= top - 0.1), key=lambda x: -_fame(x[1]))
        good = near + [x for x in good if x not in near]
    return [_track_of(r) for _sc, r in good][:limit]  # fame only decides between real matches


async def details(video_id: str) -> dict | None:
    """What the song page needs for a YouTube id, from the vault. None when the song is not stored."""
    rec = await db.get("yt:" + video_id)
    if not rec:
        return None
    return {"title": rec["title"], "channel": rec.get("channel") or rec.get("artist") or "", "published": "",
            "duration": int(rec.get("duration") or 0), "views": int(rec.get("views") or 0), "thumbnail": rec.get("thumb") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"}


async def describe() -> str:
    s = await db.stats()
    return (f"{'✅ ON' if enabled() else '⛔ OFF'} · channel {config.VAULT_CHAT_ID or 'not set'}\n"
            f"Songs stored: {s['songs']} · {s['bytes'] / 1048576:.0f} MB · played from vault {s['plays']}×\n"
            f"This run: stored {status['stored']}, served {status['served']}, failed {status['failed']}"
            + (f"\nLast error: {status['last_error']}" if status["last_error"] else "")
            + "\n" + __import__("services.vault_filler", fromlist=["describe"]).describe())
