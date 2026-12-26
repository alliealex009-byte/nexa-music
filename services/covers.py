"""Song covers: every song's picture is fetched ONCE, kept on disk, and reused. YouTube's image server is the last resort.

Order: saved file -> the cover embedded in the vault MP3 -> the song's own non-YouTube picture (JioSaavn)
-> Deezer / iTunes artwork for that song -> YouTube's still (owner switch: /cover youtube on|off).
`track.cover_src` says which one was used (shown in the log channel).
"""
import asyncio
import hashlib
import logging
import os
import re

import config
from services import cardimg, relevance
from services.models import Track

log = logging.getLogger("covers")
DIR = os.path.join(config.DATA_DIR, "covers")
YOUTUBE_LAST_RESORT = True  # owner switch
MAX_FILES = 4000
_YT_HOSTS = ("ytimg.com", "ggpht.com", "googleusercontent.com", "youtube.com")
_YT_ID = re.compile(r"(?:v=|youtu\.be/|/vi/)([A-Za-z0-9_-]{11})")
_audio: dict[str, str] = {}  # track url -> local MP3 of the vault (its embedded cover is read from there)
_busy: dict[str, asyncio.Future] = {}


def key_of(track: Track) -> str:
    m = _YT_ID.search(track.url or "")
    if m:
        return "yt_" + m.group(1)
    if (track.url or "").startswith("saavn:"):
        return "sv_" + re.sub(r"\W", "", track.url[6:])
    return "u_" + hashlib.sha1((track.url or track.title).encode()).hexdigest()[:14]


def key_from_vault_key(vkey: str) -> str:
    """'yt:abc' -> 'yt_abc', 'sv:xyz' -> 'sv_xyz' (same names the cards use)."""
    return vkey.replace(":", "_", 1)


def _file(key: str) -> str:
    return os.path.join(DIR, re.sub(r"[^\w\-]", "_", key) + ".jpg")


def load(key: str) -> bytes | None:
    try:
        with open(_file(key), "rb") as f:
            data = f.read()
        return data if len(data) > 1500 else None
    except OSError:
        return None


def save(key: str, data: bytes | None) -> None:
    if not data or len(data) < 1500:
        return
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(_file(key), "wb") as f:
            f.write(data)
        names = os.listdir(DIR)
        if len(names) > MAX_FILES:  # keep the folder small: the oldest covers go first (they are fetched again if needed)
            old = sorted(names, key=lambda n: os.path.getmtime(os.path.join(DIR, n)))[:500]
            for n in old:
                os.remove(os.path.join(DIR, n))
    except OSError:
        log.debug("cover save failed", exc_info=True)


def note_audio(track: Track, path: str) -> None:
    if track.url and path:
        _audio[track.url] = path
        if len(_audio) > 200:
            _audio.pop(next(iter(_audio)))


async def from_mp3(path: str) -> bytes | None:
    """The picture embedded in an MP3 (ffmpeg, a fraction of a second)."""
    try:
        proc = await asyncio.create_subprocess_exec("ffmpeg", "-v", "error", "-i", path, "-an", "-frames:v", "1", "-f", "image2pipe",
                                                    "-vcodec", "mjpeg", "pipe:1", stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 6)
        return out if out and len(out) > 1500 else None
    except Exception:  # noqa: BLE001
        return None


def _is_youtube(url: str) -> bool:
    host = (re.match(r"https?://([^/]+)", url or "") or [None, ""])[1].lower()
    return any(host.endswith(h) for h in _YT_HOSTS)


def _label(url: str) -> str:
    host = (re.match(r"https?://([^/]+)", url or "") or [None, ""])[1].lower()
    for part, name in (("saavncdn.com", "JioSaavn"), ("dzcdn.net", "Deezer"), ("mzstatic.com", "Apple Music"), ("scdn.co", "Spotify")):
        if host.endswith(part):
            return name
    return host or "unknown"


async def _catalog_art(track: Track) -> tuple[bytes | None, str]:
    from services import catalog
    from services.vault import split_title

    title, artist = split_title(track.title)
    query = f"{catalog.main_title(title)} {artist}".strip()
    try:
        found = await asyncio.wait_for(catalog.search(query), 3)
    except Exception:  # noqa: BLE001
        return None, ""
    good = [c for c in found if c.cover and relevance.score(title, c.title, c.artist) >= relevance.GOOD]
    good.sort(key=lambda c: -catalog._fame(c, found))
    for c in good[:2]:
        data = await cardimg.fetch(c.cover)
        if data:
            return data, c.source
    return None, ""


async def _resolve(track: Track) -> tuple[bytes | None, str]:
    key = key_of(track)
    data = load(key)
    if data:
        return data, "saved"
    path = _audio.get(track.url)
    if path and os.path.exists(path):
        data = await from_mp3(path)
        if data:
            save(key, data)
            return data, "vault MP3"
    if (track.thumbnail or "").startswith("http") and not _is_youtube(track.thumbnail):
        data = await cardimg.fetch(track.thumbnail)
        if data:
            save(key, data)
            return data, _label(track.thumbnail)
    data, src = await _catalog_art(track)
    if data:
        save(key, data)
        return data, src
    if YOUTUBE_LAST_RESORT:
        m = _YT_ID.search(track.url or "")
        url = track.thumbnail if (track.thumbnail or "").startswith("http") else (f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg" if m else "")
        if url:
            data = await cardimg.fetch(url)
            if data:
                save(key, data)
                return data, "YouTube"
    return None, "none"


async def for_track(track: Track) -> bytes | None:
    """The cover picture for this song (bytes), from the best free source. Never raises."""
    key = key_of(track)
    fut = _busy.get(key)
    if fut is None:
        fut = asyncio.ensure_future(_resolve(track))
        _busy[key] = fut
        fut.add_done_callback(lambda _f, k=key: _busy.pop(k, None))
    try:
        data, src = await asyncio.shield(fut)
    except Exception:  # noqa: BLE001
        return None
    track.cover_src = src
    return data
