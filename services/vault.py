"""Song vault: every song played is converted to MP3 (tags + cover art embedded), posted to a private Telegram channel
and remembered by its file id. The next time anyone plays that song, in any group, it is fetched from Telegram: no
YouTube search, no yt-dlp, no quota.

Keys: "yt:<video id>" for YouTube, "sv:<id>" for JioSaavn. Settings (channel, on/off) live in the owner panel (kv).
"""
import asyncio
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
from services import botapi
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
    t = re.sub(r"\s*[\(\[](official|lyric|lyrics|audio|video|hd|4k)[^\)\]]*[\)\]]", "", title or "", flags=re.I).strip()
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
        await db.touch(key)
        status["served"] += 1
        return path
    running = _fetching.get(path)
    if running is not None:
        return await asyncio.shield(running)
    fut = asyncio.ensure_future(_download(key, rec, path))
    _fetching[path] = fut
    fut.add_done_callback(lambda _f, k=path: _fetching.pop(k, None))
    return await asyncio.shield(fut)


async def _download(key: str, rec: dict, path: str) -> str | None:
    try:
        info = await botapi.call("getFile", file_id=rec["file_id"])
        url = f"{config.BOT_API_BASE}/file/bot{config.BOT_TOKEN}/{info['file_path']}"
        os.makedirs(config.CACHE_DIR, exist_ok=True)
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
    await db.touch(key)
    status["served"] += 1
    return path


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
    key = key_for(track)
    if not key or key in _storing or (track.duration and track.duration > config.VAULT_MAX_SECONDS):
        return
    _storing.add(key)
    asyncio.ensure_future(_store_safe(key, track, src))


async def _store_safe(key: str, track: Track, src: str):
    try:
        if await db.get(key):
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
    cmd += ["-c:a", "libmp3lame", "-b:a", config.VAULT_BITRATE, "-ar", "44100", "-id3v2_version", "3", "-write_id3v1", "1",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-metadata", "comment=Ria Music vault", out]
    code, err = await _run(*cmd, timeout=max(120, duration // 2 + 120))
    if code != 0 or not os.path.exists(out) or os.path.getsize(out) < 1024:
        raise RuntimeError(f"ffmpeg failed ({code}): {err.strip()[-120:]}")


async def store(key: str, track: Track, src: str, nice: bool = False) -> dict | None:
    title, artist = split_title(track.title)
    if track.source == "youtube" and not artist and " - " not in track.title:
        artist = ""
    work = tempfile.mkdtemp(prefix="vault_")
    try:
        cover = None
        if track.thumbnail.startswith("http"):
            try:
                cover = _cover_jpeg(await asyncio.to_thread(_fetch_bytes, track.thumbnail), 600)
            except Exception:  # noqa: BLE001
                cover = None
        out = os.path.join(work, "song.mp3")
        await convert(src, out, title, artist or "Unknown", cover, track.duration, nice)
        size = os.path.getsize(out)
        if size > config.VAULT_MAX_MB * 1048576:
            raise RuntimeError(f"too large ({size / 1048576:.0f} MB)")
        with open(out, "rb") as f:
            audio = f.read()
        files = {"audio": (f"{re.sub(r'[^A-Za-z0-9 _.-]', '', title)[:60] or 'song'}.mp3", audio, "audio/mpeg")}
        thumb = _cover_jpeg(_raw_from(cover), 320) if cover else None
        if thumb:
            files["thumbnail"] = ("thumb.jpg", thumb, "image/jpeg")
        sid = song_id(key)
        msg = await botapi.call("sendAudio", files=files, chat_id=config.VAULT_CHAT_ID, title=title, performer=artist or "Unknown",
                                duration=int(track.duration or 0), disable_notification=True,
                                caption=f"🎵 {title}\n👤 {artist or 'Unknown'}\n🆔 {sid}\n🔑 {key}")
        au = msg.get("audio") or {}
        if not au.get("file_id"):
            raise RuntimeError("Telegram returned no file id")
        rec = {"key": key, "song_id": sid, "file_id": au["file_id"], "file_unique_id": au.get("file_unique_id", ""),
               "chat_id": config.VAULT_CHAT_ID, "message_id": msg.get("message_id", 0), "title": title,
               "artist": artist, "duration": int(track.duration or au.get("duration") or 0), "size": size,
               "source": track.source}
        await db.put(rec)
        ak = alias_key(track.title)  # the same song under another source's key
        if ak and not await db.get(ak):
            await db.put({**rec, "key": ak})
        # the converted file is also what we keep in the cache: next play on this VPS needs no download at all
        os.makedirs(config.CACHE_DIR, exist_ok=True)
        shutil.copyfile(out, _path(sid))
        status["stored"] += 1
        return rec
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _raw_from(cover: bytes | None) -> bytes:
    return cover or b""


async def describe() -> str:
    s = await db.stats()
    return (f"{'✅ ON' if enabled() else '⛔ OFF'} · channel {config.VAULT_CHAT_ID or 'not set'}\n"
            f"Songs stored: {s['songs']} · {s['bytes'] / 1048576:.0f} MB · played from vault {s['plays']}×\n"
            f"This run: stored {status['stored']}, served {status['served']}, failed {status['failed']}"
            + (f"\nLast error: {status['last_error']}" if status["last_error"] else "")
            + "\n" + __import__("services.vault_filler", fromlist=["describe"]).describe())
