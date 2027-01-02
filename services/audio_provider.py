"""Turns a Track into something ffmpeg can read: a direct URL or a cached local file."""
import asyncio
import contextvars
import logging
import os
import re
import time

import yt_dlp

import config
from services import aaru, music_search, proxy_manager, saavn, vault, ytapi, ytdlp_util
from services.models import Track

log = logging.getLogger("audio")

# async fn(text) -> None, set by app.py: tells the owner YouTube is blocking this server
alert_hook = None
_last_alert = 0.0
ALERT_EVERY = 3600


def classify(exc: Exception) -> str:
    text = str(exc).lower()
    if "sign in to confirm" in text or "not a bot" in text or "http error 429" in text or "too many requests" in text:
        return "blocked"
    if any(k in text for k in ("signature solving failed", "n challenge solving failed", "only images are available",
                               "no supported javascript runtime", "challenge solving failed")):
        return "js"
    if any(k in text for k in ("video unavailable", "private video", "has been removed", "not available in your country",
                               "age-restricted", "members-only", "premieres in")):
        return "unavailable"
    return "failed"


async def _alert_blocked(kind: str = "blocked"):
    global _last_alert
    now = time.time()
    if alert_hook is None or now - _last_alert < ALERT_EVERY:
        return
    _last_alert = now
    try:
        if kind == "js":
            text = ("⚠️ <b>yt-dlp can't solve YouTube's JavaScript challenge.</b>\n"
                    "The Deno runtime is missing or yt-dlp is outdated. Rebuild the image "
                    "(<code>docker compose build --no-cache</code>) and run /diag.")
        else:
            text = ("⚠️ <b>YouTube is blocking this server.</b>\n"
                    "Songs can't be fetched until you add a working YouTube <b>cookie</b> or a <b>proxy</b>.\n"
                    "Open the owner panel → 🍪 Cookies (use 🔍 Test) / 🧦 Proxies. (JioSaavn keeps working as a fallback.)")
        await alert_hook(text)
    except Exception:
        log.exception("owner alert")


def _filter():
    return yt_dlp.utils.match_filter_func(f"!is_live & duration<?{config.MAX_DOWNLOAD_SECONDS}")


def _fmt(video: bool) -> str:
    if video:
        h = config.VIDEO_MAX_HEIGHT
        # a ready-made picture+sound file first (fast), then the best picture and the best sound joined by ffmpeg.
        # Never a bare "best": when YouTube hides its video formats that falls back to audio only and the call shows just the logo.
        return (f"best[height<={h}][vcodec!=none][acodec!=none][ext=mp4]/bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/"
                f"bv*[height<={h}]+ba/b[height<={h}][vcodec!=none]")
    # AAC/m4a (~128k) is the smallest good stream: fewer bytes = faster start
    # never fall back to "best": when YouTube offers no audio-only stream that is the full HD video (70+ MB).
    # The smallest stream that has sound is enough, the call ignores the picture anyway.
    return "bestaudio[ext=m4a]/bestaudio/worst[acodec!=none]/worst"


# async callback(percent, speed_bps, eta) set by the player while a track loads
progress_cb: contextvars.ContextVar = contextvars.ContextVar("progress_cb", default=None)


def _progress_hook():
    """yt-dlp progress hook that forwards to the player's callback (thread-safe, throttled)."""
    cb = progress_cb.get()
    if cb is None:
        return None
    loop = asyncio.get_running_loop()
    last = [0.0]

    def hook(d):
        if d.get("status") != "downloading":
            return
        now = time.monotonic()
        if now - last[0] < 1.5:
            return
        last[0] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        pct = int((d.get("downloaded_bytes") or 0) * 100 / total) if total else 0
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(cb(min(pct, 99), d.get("speed"), d.get("eta"))))
    return hook


def _download_work(url: str, video: bool, track: Track | None = None):
    hook = _progress_hook()

    def work(opts):
        os.makedirs(config.CACHE_DIR, exist_ok=True)
        o = {**opts, "format": _fmt(video), "noplaylist": True,
             "outtmpl": os.path.join(config.CACHE_DIR, ("v_" if video else "a_") + "%(id)s.%(ext)s"),
             "match_filter": _filter(), "continuedl": True,
             "concurrent_fragment_downloads": 4, "http_chunk_size": 10485760}
        if video:
            o["merge_output_format"] = "mp4"
        if hook:
            o["progress_hooks"] = [hook]
        with yt_dlp.YoutubeDL(o) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("filtered")
            _learn(track, info)
            path = ydl.prepare_filename(info)
            try:  # a merged download ends up under the requested name (.mp4), not the name of its first part
                done = (info.get("requested_downloads") or [{}])[0].get("filepath")
                if done and os.path.exists(done):
                    path = done
            except Exception:  # noqa: BLE001
                pass
            try:
                size = os.path.getsize(path) / 1048576
            except OSError:
                size = 0
            log.info("downloaded %s: format %s (%s, %s) %.1f MB", info.get("id"), info.get("format_id"),
                     info.get("acodec"), info.get("vcodec"), size)
            return path
    return work


def _learn(track: Track | None, info: dict):
    """Fill in what the search/link step could not know (duration for the progress bar, thumbnail)."""
    if track is None:
        return
    if not track.duration and info.get("duration"):
        track.duration = int(info["duration"])
    if not track.thumbnail and info.get("thumbnail"):
        track.thumbnail = info["thumbnail"]


def _extract_work(url: str, video: bool, track: Track | None = None):
    def work(opts):
        o = {**opts, "format": _fmt(video), "noplaylist": True, "skip_download": True, "match_filter": _filter()}
        with yt_dlp.YoutubeDL(o) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info or not info.get("url"):
                raise RuntimeError("no stream url")
            _learn(track, info)
            return info["url"]
    return work


STREAM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/124.0 Safari/537.36")


async def _url_playable(url: str) -> bool:
    """Cheap check (first byte only) that ffmpeg will really be able to read this stream URL."""
    import aiohttp

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as sess:
            async with sess.get(url, headers={"Range": "bytes=0-1", "User-Agent": STREAM_UA}) as r:
                return r.status in (200, 206)
    except Exception:
        return True  # can't tell: let ffmpeg try


_direct_fails = 0
_direct_fails_at = 0.0
DIRECT_RETRY_SECONDS = 900  # after this long, try streaming directly again (downloading is the slow path)

# ---- media cache: a song already on disk is never downloaded again -------------------------------------
_VID = re.compile(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([\w-]{11})")
_TEMP = (".part", ".ytdl", ".temp", ".tmp")
in_use_fn = lambda: set()  # noqa: E731  (app.py points this at player.sources_in_use)


# How often a cached file was played again: a song people keep asking for stays longer than one played once.
_hits: dict[str, int] = {}
_hits_dirty = False


def _hits_path() -> str:
    return os.path.join(config.DATA_DIR, "cache_hits.json")


def _hits_load():
    import json

    try:
        with open(_hits_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _hits.update({str(k): int(v) for k, v in data.items()})
    except (OSError, ValueError):
        pass


def _note_use(name: str):
    global _hits_dirty
    _hits[name] = _hits.get(name, 0) + 1
    _hits_dirty = True


def _hits_save(existing: set[str] | None = None):
    """Write the counters (forgetting files that are gone). Called from the 10-minute cache maintenance."""
    global _hits_dirty
    import json

    if existing is not None:
        for k in [k for k in _hits if k not in existing]:
            _hits.pop(k, None)
            _hits_dirty = True
    if not _hits_dirty:
        return
    try:
        tmp = _hits_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_hits, f)
        os.replace(tmp, _hits_path())
        _hits_dirty = False
    except OSError:
        pass


def keep_until(name: str, last_used: float) -> float:
    """When a cached file is due for cleaning: 45 days after it was last played, plus a few days for every replay."""
    extra = min(max(_hits.get(name, 1) - 1, 0), 20) * config.CACHE_REPLAY_DAYS * 86400
    return last_used + config.CACHE_MAX_AGE + extra


def video_id(url: str) -> str | None:
    m = _VID.search(url or "")
    return m.group(1) if m else None


async def has_picture(path: str) -> bool:
    """Does this file contain a video stream? (ffprobe, a fraction of a second). Unknown = assume yes, never block playback."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 15)
        return b"video" in out
    except Exception:  # noqa: BLE001
        return True


def cached_path(url: str, video: bool) -> str | None:
    """The finished file for this YouTube video if we already downloaded it (and refresh its 'last used' time)."""
    vid = video_id(url)
    if not vid or not os.path.isdir(config.CACHE_DIR):
        return None
    prefix = ("v_" if video else "a_") + vid + "."
    try:
        for entry in os.scandir(config.CACHE_DIR):
            if entry.name.startswith(prefix) and not entry.name.endswith(_TEMP) and entry.is_file() \
                    and entry.stat().st_size > 1024:
                os.utime(entry.path)  # LRU: used now, evicted last
                _note_use(entry.name)
                return entry.path
    except OSError:
        pass
    return None


async def _youtube_source(track: Track, retry: bool = False) -> str | None:
    global _direct_fails, _direct_fails_at
    if _direct_fails and time.time() - _direct_fails_at > DIRECT_RETRY_SECONDS:
        _direct_fails = 0  # a temporary problem must not slow every song until the next restart
    # stream URLs are locked to the IP that requested them, so with proxies in use the file is
    # downloaded through the proxy and played from disk. Without proxies, stream the URL directly.
    hit = cached_path(track.url, track.video)
    if hit and track.video and not await has_picture(hit):
        log.info("cached video %s has no picture: downloading it again", os.path.basename(hit))
        try:
            os.remove(hit)
        except OSError:
            pass
        hit = None
    if hit:
        log.info("cache hit: %s (%.1f MB)", os.path.basename(hit), os.path.getsize(hit) / 1048576)
        return hit
    if not track.video and aaru.usable():  # our AaruAPI first: the fast path for a song that is not in the vault yet
        vid = music_search.youtube_id(track.url)
        if vid:
            path = await aaru.fetch(vid)
            if path:
                track.via = "AaruAPI"
                return path
    if not track.video and ytapi.usable():
        vid = music_search.youtube_id(track.url)
        if vid:
            t0 = time.time()
            try:
                src = await ytapi.prepare(vid)
                log.info("timing: own YouTube API ready in %.1fs", time.time() - t0)
                track.via = "YouTube API"
                return src
            except Exception as e:  # noqa: BLE001  (never let the API stop the music: fall through to yt-dlp)
                log.info("own YouTube API failed (%s); using yt-dlp", str(e)[:120])
    use_proxy = ytdlp_util.proxy_mode_active() and bool(await proxy_manager.pick())
    try:
        t0 = time.time()
        if use_proxy or track.video or _direct_fails >= 2:
            path, _ = await ytdlp_util.run(_download_work(track.url, track.video, track))
            log.info("timing: download path took %.1fs", time.time() - t0)
            _after_download()
            if track.video and os.path.exists(path) and not await has_picture(path):
                log.warning("video download of %s has no picture stream (YouTube gave audio only)", track.url)
                track.note = "audio_only"
            return path if os.path.exists(path) else None
        url, _ = await ytdlp_util.run(_extract_work(track.url, False, track), use_proxy=False)
        if url and not await _url_playable(url):
            # a stream URL that answers 403/404 gives a silent call ("assistant joined, no sound"): download instead
            _direct_fails += 1
            _direct_fails_at = time.time()  # after 2 misses go straight to download (saves a wasted extraction)
            log.info("direct stream URL not playable; downloading %s", track.url)
            path, _ = await ytdlp_util.run(_download_work(track.url, False, track))
            _after_download()
            return path if os.path.exists(path) else None
        _direct_fails = 0
        log.info("timing: direct stream ready in %.1fs", time.time() - t0)
        return url
    except Exception as e:
        track.error = classify(e)
        if track.error == "blocked" and not use_proxy and not retry and await proxy_manager.pick():
            ytdlp_util.enter_proxy_mode(str(e))  # direct IP blocked: download through a proxy instead
            return await _youtube_source(track, retry=True)
        log.info("youtube source failed (%s): %s", track.error, str(e)[:160])
        if track.error in ("blocked", "js"):
            await _alert_blocked(track.error)
        return None


def _clean_title(title: str) -> str:
    title = re.sub(r"\(.*?\)|\[.*?\]|\|.*$", "", title)
    title = re.sub(r"\b(official|video|audio|lyrics?|lyrical|hd|4k|full song)\b", "", title, flags=re.I)
    return re.sub(r"\s+", " ", title).strip(" -")


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()


def _overlap(a: str, b: str) -> tuple[float, float]:
    """(share of the shorter title's words found in the other, character similarity) of two normalised titles."""
    from difflib import SequenceMatcher

    ta, tb = {w for w in a.split() if len(w) > 1}, {w for w in b.split() if len(w) > 1}
    return len(ta & tb) / max(1, min(len(ta), len(tb))), SequenceMatcher(None, a, b).ratio()


def _title_match(wanted: str, found: str, close_length: bool = False) -> bool:
    """Is the JioSaavn result really the song that was asked for? Compares the cleaned titles (word overlap + similarity).
    When the length is almost identical too (close_length) a weaker title match is enough.
    'Singer A, Singer B - Song' on BOTH sides: only the song part is compared (shared singers made different songs match)."""
    def parts(t: str) -> list[str]:
        return [x for x in (t.split(" - ", 1) if " - " in t and "|" not in t else [t])]

    pw, pf = parts(wanted), parts(found)
    if len(pw) == 2 and len(pf) == 2:
        pairs = [(pw[1], pf[1])]
    else:
        pairs = [(x, y) for x in (pw if len(pw) == 1 else pw + [wanted]) for y in (pf if len(pf) == 1 else pf + [found])]
    return any(_title_match_one(x, y, close_length) for x, y in pairs)


def _title_match_one(wanted: str, found: str, close_length: bool = False) -> bool:
    a, b = _norm(_clean_title(wanted)), _norm(_clean_title(found))
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    contain, ratio = _overlap(a, b)
    if close_length:
        return contain >= 0.5 or ratio >= 0.65
    return contain >= 0.75 or ratio >= 0.8


from utils.versions import is_altered as _is_altered  # noqa: E402


def _pick_saavn(track: Track, found: list) -> "Track | None":
    for f in found:
        if not f.stream_url:
            continue
        if _is_altered(f.title) and not _is_altered(track.title):
            continue  # they asked for the normal song: never swap in a remix / DJ / mix version
        gap = abs(f.duration - track.duration) if track.duration and f.duration else None
        if gap is not None and gap > 20:
            continue
        if not config.SAAVN_STRICT_MATCH or _title_match(track.title, f.title, close_length=gap is not None and gap <= 8):
            return f
    return None


def _fuller_query(title: str) -> str:
    """Second search when the short one finds nothing: keep the first two '|' parts (song + film), drop brackets/noise."""
    parts = [x.strip() for x in title.split("|")[:2]]
    return _clean_title(" ".join(re.sub(r"\(.*?\)|\[.*?\]", " ", x) for x in parts))


async def _saavn_lookup(track: Track):
    """(match or None, answered). One search normally; a second, fuller one only when the first found nothing usable."""
    q1 = _clean_title(track.title)
    found, answered = await saavn.search_checked(q1, 5)
    hit = _pick_saavn(track, found)
    if hit or not answered:
        return hit, answered
    q2 = _fuller_query(track.title)
    if q2 and _norm(q2) != _norm(q1):
        found, answered2 = await saavn.search_checked(q2, 5)
        hit = _pick_saavn(track, found)
        answered = answered or answered2
    return hit, answered


async def _saavn_fallback(track: Track) -> str | None:
    if not config.SAAVN_FALLBACK or track.video:
        return None
    f, _ = await _saavn_lookup(track)
    if f:
        log.info("using JioSaavn fallback for %s -> %s", track.title, f.title)
        return f.stream_url
    return None


_saavn_misses = 0
_saavn_off_until = 0.0


async def _saavn_first(track: Track) -> str | None:
    """Owner option: JioSaavn first (no YouTube bandwidth, no cookies). Pauses itself for 30 min after 5 misses in a row."""
    global _saavn_misses, _saavn_off_until
    if not config.SAAVN_FIRST or track.video or track.ytdlp_only or time.time() < _saavn_off_until:
        return None
    f, answered = await _saavn_lookup(track)
    if f:
        _saavn_misses = 0
        log.info("JioSaavn-first hit for %s -> %s", track.title, f.title)
        return f.stream_url
    if answered:
        _saavn_misses = 0  # JioSaavn works, it just doesn't have this song (English/Punjabi/remix...): not a fault
        return None
    _saavn_misses += 1
    if _saavn_misses >= 5:
        _saavn_misses = 0
        _saavn_off_until = time.time() + 1800
        if alert_hook:
            await alert_hook("🎼 <b>JioSaavn-first paused for 30 min</b> — JioSaavn didn't answer 5 times in a row "
                             "(it is limiting this server or is down). Songs use YouTube meanwhile.")
    return None


_warm: dict[str, tuple] = {}  # track key -> (when, source, via) resolved ahead of time


def _wkey(track: Track) -> str:
    """Audio and video of the same song are different files: a picture-less warm audio file must never answer /vplay."""
    return (track.url or "") + ("#v" if track.video else "")


def is_warm(track: Track) -> bool:
    hit = _warm.get(_wkey(track))
    return bool(hit and time.time() - hit[0] < 1800 and (hit[1].startswith("http") or os.path.exists(hit[1])))
_warming: set[str] = set()


async def prefetch(track: Track):
    """Resolve the next track's audio while the current one plays, so Skip / auto-advance start instantly."""
    key = _wkey(track)
    if not track.url or key in _warm or key in _warming:
        return
    if track.source not in ("youtube",) and not (vault.enabled() and track.source == "saavn"):
        return
    _warming.add(key)
    try:
        src = await get_source(track)
        if src:
            _warm[key] = (time.time(), src, track.via)
            for k in [k for k, (t, _) in _warm.items() if time.time() - t > 1800]:
                _warm.pop(k, None)
    except Exception:
        pass
    finally:
        _warming.discard(key)


async def get_source(track: Track) -> str | None:
    """Returns a URL or local path for ffmpeg, or None if the track can't be played.
    Song vault first (a tagged MP3 kept in the private channel), then the normal sources; a song that had to be
    fetched the normal way is stored in the vault in the background."""
    if vault.enabled() and not track.video:
        path = await vault.lookup(track)
        if path:
            track.via = "Song vault"
            try:
                from services import covers

                covers.note_audio(track, path)  # its embedded cover is the card picture: no image download at all
            except Exception:  # noqa: BLE001
                pass
            return path
    src = await _get_source(track)
    if src and vault.enabled():
        vault.schedule(track, src)
    return src


async def _get_source(track: Track) -> str | None:
    hit = _warm.pop(_wkey(track), None) if track.url else None
    if hit and time.time() - hit[0] < 1800 and (hit[1].startswith("http") or os.path.exists(hit[1])):
        track.via = hit[2] if len(hit) > 2 else track.via
        return hit[1]
    if track.source == "file":
        track.via = "Telegram file"
        return track.stream_url if os.path.exists(track.stream_url) else None
    if track.source == "saavn":
        track.via = "JioSaavn"
        sid = track.url.removeprefix("saavn:")
        src = await saavn.stream_url(sid) or track.stream_url or None
        if src:
            return src
        # JioSaavn couldn't give the audio: play the same song from YouTube instead
        track.url, track.source, track.stream_url = f"search:{track.title.split(' - ', 1)[-1]}", "query", ""
        return await get_source(track)
    if track.source == "query":
        real = await music_search.materialize(track)
        if not real:
            return None
        track.url, track.source, track.duration, track.thumbnail = real.url, real.source, real.duration, real.thumbnail
        track.stream_url = real.stream_url
        return await get_source(track)
    track.error = ""
    src = await _saavn_first(track)
    if src:
        track.via = "JioSaavn"
        return src
    # one resolution per video at a time: a prefetch and a real play of the same song share the download
    key = (track.url, bool(track.video))
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_resolve_youtube(track))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
    src, err = await asyncio.shield(task)
    track.error = err
    if src:
        track.error = ""
        track.via = "YouTube (cached file)" if not src.startswith("http") else "YouTube"
        return src
    src = await _saavn_fallback(track)
    track.error = "" if src else (err or "failed")
    if src:
        track.via = "JioSaavn (YouTube failed)"
    return src


_inflight: dict = {}


async def _resolve_youtube(track: Track) -> tuple[str | None, str]:
    t0 = time.monotonic()
    track.error = ""
    src = await _youtube_source(track)
    log.info("source ready in %.1fs (%s)", time.monotonic() - t0, "file" if src and not src.startswith("http") else
             "stream url" if src else "failed")
    return src, ("" if src else track.error)


def _files(directory: str):
    """(path, size, last_used) of finished cache files; cookie jars, partial downloads and subfolders are skipped."""
    out = []
    try:
        for e in os.scandir(directory):
            if not e.is_file() or e.name.startswith("ck_") or e.name.endswith(_TEMP):
                continue
            st = e.stat()
            out.append((e.path, st.st_size, st.st_mtime))
    except OSError:
        pass
    return out


def cache_size() -> int:
    return sum(sz for _, sz, _ in _files(config.CACHE_DIR))


def purge_cache(max_age: int | None = None, keep: set[str] | None = None) -> int:
    """Delete cached files not used for max_age seconds (0 = everything). Returns count removed."""
    custom = max_age is not None  # an explicit age (the owner's "clear now") ignores replay credit
    max_age = config.CACHE_MAX_AGE if max_age is None else max_age
    removed, now = 0, time.time()
    for path, _, used in _files(config.CACHE_DIR):
        if keep and path in keep:
            continue
        due = now - used > max_age if custom else now > keep_until(os.path.basename(path), used)
        if max_age == 0 or due:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    # Telegram uploads (not re-downloadable) live in a subfolder and only go after a day
    tg = os.path.join(config.CACHE_DIR, "tg")
    for path, _, used in _files(tg):
        if (keep and path in keep) or now - used < 86400:
            continue
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def enforce_limits(keep: set[str] | None = None) -> int:
    """Keep the cache useful but bounded: drop stale files, then evict least-recently-used ones while the cache
    is over CACHE_MAX_MB or the disk has less than CACHE_MIN_FREE_PCT free. Cheap: one directory scan."""
    import shutil

    removed = purge_cache(keep=keep)
    # least played first: a song's "last used" time is moved forward by its replays, so one-time songs go before favourites
    files = sorted(_files(config.CACHE_DIR), key=lambda f: keep_until(os.path.basename(f[0]), f[2]))
    total = sum(sz for _, sz, _ in files)
    cap = config.CACHE_MAX_MB * 1048576
    protect = keep or set()
    recent = time.time() - 300  # never touch what was just fetched
    try:
        usage = shutil.disk_usage(config.CACHE_DIR)
        low_disk = usage.free * 100 / usage.total < config.CACHE_MIN_FREE_PCT
    except OSError:
        low_disk = False
    for path, size, used in files:
        if total <= cap and not low_disk:
            break
        if path in protect or used > recent:
            continue
        try:
            os.remove(path)
            total -= size
            removed += 1
            if low_disk:
                usage = shutil.disk_usage(config.CACHE_DIR)
                low_disk = usage.free * 100 / usage.total < config.CACHE_MIN_FREE_PCT
        except OSError:
            pass
    _hits_save({os.path.basename(p) for p, _, _ in _files(config.CACHE_DIR)})
    return removed


def _after_download():
    try:
        asyncio.get_running_loop().create_task(asyncio.to_thread(enforce_limits, in_use_fn()))
    except RuntimeError:
        pass


async def purge_loop(in_use):
    """Every 10 minutes: age + size + free-disk limits (a directory scan in a thread, negligible CPU)."""
    while True:
        await asyncio.sleep(600)
        try:
            n = await asyncio.to_thread(enforce_limits, in_use())
            if n:
                log.info("cache maintenance: removed %s files, now %.0f MB", n, cache_size() / 1048576)
        except Exception:
            log.exception("cache maintenance")
