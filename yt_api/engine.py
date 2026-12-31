"""The yt-dlp side of the API: search, info and cached audio files. Uses its own cookies and proxies."""
import glob
import random
import logging
import os
import re
import shutil
import tempfile
import threading
import time

log = logging.getLogger("yt_api")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
AUDIO_EXTS = ("m4a", "webm", "mp3", "opus", "ogg", "mp4")
CONTENT_TYPES = {"m4a": "audio/mp4", "mp4": "audio/mp4", "webm": "audio/webm", "opus": "audio/ogg", "ogg": "audio/ogg", "mp3": "audio/mpeg"}


class EngineError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def classify(exc: Exception) -> str:
    text = str(exc).lower()
    if "sign in to confirm" in text or "not a bot" in text or "http error 429" in text or "too many requests" in text:
        return "blocked"
    if any(k in text for k in ("video unavailable", "private video", "has been removed", "not available in your country",
                               "age-restricted", "members-only", "premieres in")):
        return "unavailable"
    return "failed"


class Engine:
    def __init__(self, data_dir: str, cache_max_gb: float = 5.0, max_concurrent: int = 3, max_minutes: int = 180):
        self.data_dir = data_dir
        self.cache_dir = os.path.join(data_dir, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.cookies_file = os.path.join(data_dir, "cookies.txt")
        self.proxies_file = os.path.join(data_dir, "proxies.txt")
        self.cache_max = int(cache_max_gb * 1024 ** 3)
        self.max_seconds = max_minutes * 60
        self._slots = threading.Semaphore(max_concurrent)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._proxy_i = 0
        self._cookie_i = 0
        self._cookie_cooldown: dict[str, float] = {}
        self._blocked_until = 0.0
        self._hide_vps_ip = os.getenv("HIDE_VPS_IP", "true").strip().lower() not in ("0", "false", "no", "off")

    def cookie_files(self) -> list[str]:
        return sorted(glob.glob(os.path.join(self.data_dir, "cookies*.txt")))

    def _slot_path(self, slot: int) -> str:
        return self.cookies_file if slot <= 1 else os.path.join(self.data_dir, f"cookies{slot}.txt")

    # ---- plumbing ----------------------------------------------------------------------------------
    def _proxies(self) -> list[str]:
        try:
            with open(self.proxies_file) as f:
                return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError:
            return []

    def _opts(self, proxy: str | None, jar: str | None) -> dict:
        opts = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 20, "retries": 2,
                "remote_components": ["ejs:github"], "cachedir": os.path.join(self.data_dir, "ytdlp-cache")}
        if shutil.which("deno"):
            opts["js_runtimes"] = {"deno": {}}
        if os.getenv("POT_BASE_URL"):  # optional PO-token provider
            opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [os.getenv("POT_BASE_URL")]}}
        if proxy:
            opts["proxy"] = proxy
        if jar:
            opts["cookiefile"] = jar
        return opts

    def _rotated_cookies(self) -> list[str | None]:
        files = self.cookie_files()
        if not files:
            return [None]
        with self._guard:
            start = self._cookie_i % len(files)
            self._cookie_i += 1
        ordered = files[start:] + files[:start]
        now = time.time()
        ready = [f for f in ordered if self._cookie_cooldown.get(f, 0.0) <= now]
        cooling = [f for f in ordered if self._cookie_cooldown.get(f, 0.0) > now]
        return ready + cooling + [None]

    def _rotated_proxies(self) -> list[str | None]:
        proxies = self._proxies()
        if not proxies:
            return [None]
        with self._guard:
            start = self._proxy_i % len(proxies)
            self._proxy_i += 1
        ordered = proxies[start:] + proxies[:start]
        if self._hide_vps_ip:
            return ordered  # Never leak direct VPS IP when proxies are configured
        if time.time() < self._blocked_until:
            return ordered + [None]
        return [None] + ordered

    def _with_retries(self, work):
        """Rotate across multiple cookie files AND multiple proxies (hiding direct VPS IP when proxies exist)."""
        import yt_dlp  # noqa: F401  (imported here so the module loads without it for tests)
        last: Exception | None = None
        for ck_path in self._rotated_cookies():
            jar = None
            if ck_path:
                fd, jar = tempfile.mkstemp(suffix=".txt")
                os.close(fd)
                shutil.copyfile(ck_path, jar)
            try:
                plan = self._rotated_proxies()
                for proxy in plan:
                    try:
                        res = work(self._opts(proxy, jar))
                        if ck_path:
                            self._cookie_cooldown.pop(ck_path, None)
                        return res
                    except Exception as e:  # noqa: BLE001
                        last = e
                        kind = classify(e)
                        if kind == "blocked" and proxy is None:
                            self._blocked_until = time.time() + 1800
                        if kind == "unavailable":
                            raise
                if ck_path and last is not None and classify(last) == "blocked":
                    self._cookie_cooldown[ck_path] = time.time() + 1800
                    continue
                if last is not None:
                    raise last
            finally:
                if jar:
                    try:
                        os.remove(jar)
                    except OSError:
                        pass
        raise last  # type: ignore[misc]

    # ---- search / info -----------------------------------------------------------------------------
    def search(self, query: str, limit: int = 5) -> list[dict]:
        import yt_dlp

        def work(opts):
            with yt_dlp.YoutubeDL({**opts, "extract_flat": True, "skip_download": True}) as ydl:
                return ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        try:
            info = self._with_retries(work)
        except Exception as e:  # noqa: BLE001
            raise EngineError(502, f"search failed: {str(e)[:160]}")
        out = []
        for e in (info or {}).get("entries") or []:
            if e and e.get("id"):
                out.append({"id": e["id"], "title": e.get("title") or "Unknown", "duration": int(e.get("duration") or 0),
                            "thumbnail": (e.get("thumbnails") or [{}])[-1].get("url", "") or e.get("thumbnail", ""),
                            "views": int(e.get("view_count") or 0)})
        return out

    def info(self, vid: str) -> dict:
        import yt_dlp

        def work(opts):
            with yt_dlp.YoutubeDL({**opts, "skip_download": True}) as ydl:
                return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        try:
            i = self._with_retries(work)
        except Exception as e:  # noqa: BLE001
            raise EngineError(404 if classify(e) == "unavailable" else 502, f"info failed: {str(e)[:160]}")
        return {"id": vid, "title": i.get("title") or "Unknown", "duration": int(i.get("duration") or 0),
                "thumbnail": i.get("thumbnail", ""), "is_live": bool(i.get("is_live"))}

    # ---- audio files -------------------------------------------------------------------------------
    def cached(self, vid: str) -> str | None:
        for ext in AUDIO_EXTS:
            path = os.path.join(self.cache_dir, f"{vid}.{ext}")
            if os.path.exists(path) and os.path.getsize(path) > 10_000:
                return path
        return None

    def ensure_audio(self, vid: str) -> tuple[str, bool]:
        """(path, was_cached). Downloads once; parallel requests for the same song share the download."""
        if not ID_RE.match(vid or ""):
            raise EngineError(400, "bad video id")
        hit = self.cached(vid)
        if hit:
            os.utime(hit, None)
            return hit, True
        with self._guard:
            lock = self._locks.setdefault(vid, threading.Lock())
        with lock:
            hit = self.cached(vid)
            if hit:
                return hit, True
            with self._slots:
                path = self._download(vid)
            self._prune()
            return path, False

    def _download(self, vid: str) -> str:
        import yt_dlp
        out = os.path.join(self.cache_dir, f"{vid}.%(ext)s")

        def work(opts):
            o = {**opts, "format": "bestaudio[ext=m4a]/bestaudio/best", "outtmpl": out, "noplaylist": True,
                 "concurrent_fragment_downloads": 4, "match_filter": self._filter}
            with yt_dlp.YoutubeDL(o) as ydl:
                return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
        try:
            self._with_retries(work)
        except Exception as e:  # noqa: BLE001
            for part in glob.glob(os.path.join(self.cache_dir, f"{vid}.*")):
                try:
                    os.remove(part)
                except OSError:
                    pass
            kind = classify(e)
            raise EngineError(404 if kind == "unavailable" else 429 if kind == "blocked" else 502, f"download failed ({kind})")
        path = self.cached(vid)
        if not path:
            raise EngineError(502, "download produced no file")
        return path

    def _filter(self, info, *, incomplete=False):
        if info.get("is_live"):
            return "live streams are not supported"
        if (info.get("duration") or 0) > self.max_seconds:
            return "too long"
        return None

    def _prune(self):
        files = [(os.path.getmtime(p), os.path.getsize(p), p) for p in glob.glob(os.path.join(self.cache_dir, "*"))
                 if not p.endswith(".part")]
        total = sum(s for _, s, _ in files)
        for _, size, path in sorted(files):
            if total <= self.cache_max:
                break
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass

    def save_cookies(self, text: str, slot: int = 1) -> int:
        """Store a Netscape cookies.txt. Returns how many YouTube/Google cookies it has; raises EngineError if none."""
        lines = [ln for ln in text.replace("\r\n", "\n").split("\n")]
        count = sum(1 for ln in lines if ln.strip() and not ln.startswith("#") and ln.count("\t") >= 6
                    and ("youtube.com" in ln or "google.com" in ln))
        if not count:
            raise EngineError(400, "no YouTube/Google cookies found: send the Netscape cookies.txt export")
        if not text.lstrip().startswith("# Netscape") and not text.lstrip().startswith("# HTTP Cookie"):
            text = "# Netscape HTTP Cookie File\n" + text
        target = self._slot_path(max(1, min(slot, 9)))
        tmp = target + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        self._blocked_until = 0.0
        return count

    def remove_cookies(self) -> bool:
        done = False
        for path in self.cookie_files():
            try:
                os.remove(path)
                done = True
            except OSError:
                pass
        return done

    def stats(self) -> dict:
        files = glob.glob(os.path.join(self.cache_dir, "*"))
        return {"cached_files": len(files), "cache_mb": round(sum(os.path.getsize(p) for p in files) / 1048576, 1),
                "cookies": len(self.cookie_files()), "proxies": len(self._proxies())}
