"""Client for AaruAPI (your Rust download service: GET /v1/download?video_id=...&type=audio, Bearer key).

Used FIRST for a song that is not in our vault (fast play), and by the bulk workers; if it is down, slow or refuses, the next
source (our own YouTube API nodes, then yt-dlp) takes over, so it can never stop the music. Several AaruAPI servers can be
added: they are asked in turn and a failing one rests. Nodes are kept in the bot's settings and shared with every worker
through Redis (so you add them once, with /aaru add).
Standard library only (blocking transfers run in a thread). The key is never logged.
"""
import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

import config

log = logging.getLogger("aaru")

EXTRA: list[dict] = []  # {"name","url","key"}
REST_SECONDS, REST_MAX = 60, 900
MAX_BYTES = 90 * 1048576
_rr = 0
_state: dict[str, dict] = {}  # node name -> {"rest": ts, "streak": n, "ok": n, "err": str}
last_error = ""
_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/webm": "webm", "audio/ogg": "ogg",
        "audio/x-m4a": "m4a", "audio/flac": "flac"}


def nodes() -> list[dict]:
    out = [dict(n) for n in EXTRA if n.get("url") and n.get("key")]
    if config.AARU_URL and config.AARU_KEY and not any(n["url"] == config.AARU_URL.rstrip("/") for n in out):
        out.insert(0, {"name": "env", "url": config.AARU_URL.rstrip("/"), "key": config.AARU_KEY})
    return out


def load_extra(raw: str):
    global EXTRA
    try:
        EXTRA = [d for d in json.loads(raw or "[]") if isinstance(d, dict) and d.get("url") and d.get("key")]
    except ValueError:
        EXTRA = []


def dump_extra() -> str:
    return json.dumps(EXTRA)


def _st(name: str) -> dict:
    return _state.setdefault(name, {"rest": 0.0, "streak": 0, "ok": 0, "err": ""})


def usable() -> bool:
    return any(_st(n["name"])["rest"] < time.time() for n in nodes())


def _order() -> list[dict]:
    global _rr
    ns = [n for n in nodes() if _st(n["name"])["rest"] < time.time()]
    if not ns:
        return []
    _rr += 1
    k = _rr % len(ns)
    return ns[k:] + ns[:k]


def _ext_of(ctype: str) -> str:
    return _EXT.get((ctype or "").split(";")[0].strip().lower(), "")


class AaruError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _download(node: dict, vid: str, dest_prefix: str, timeout: float) -> str:
    """Blocking: stream the audio into <dest_prefix>.<ext>.part, then rename. Returns the final path."""
    req = urllib.request.Request(f"{node['url']}/v1/download?video_id={vid}&type=audio",
                                 headers={"Authorization": f"Bearer {node['key']}", "User-Agent": "ria-music"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ext = _ext_of(r.headers.get("Content-Type", ""))
            if not ext:
                raise AaruError(502, f"not audio ({r.headers.get('Content-Type', '?')[:30]})")
            os.makedirs(os.path.dirname(dest_prefix), exist_ok=True)
            part = f"{dest_prefix}.{ext}.part"
            size, t0 = 0, time.time()
            with open(part, "wb") as f:
                while True:
                    chunk = r.read(262144)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_BYTES or time.time() - t0 > timeout * 3:
                        raise AaruError(502, "too big / too slow")
                    f.write(chunk)
            if size < 20000:
                raise AaruError(502, "answer too small")
            final = f"{dest_prefix}.{ext}"
            os.replace(part, final)
            return final
    except urllib.error.HTTPError as e:
        raise AaruError(e.code, f"HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise AaruError(0, f"unreachable: {str(getattr(e, 'reason', e))[:60]}")


def _note(name: str, exc: AaruError | None):
    global last_error
    s = _st(name)
    if exc is None:
        s.update(streak=0, err="")
        s["ok"] += 1
        return
    s["err"] = last_error = f"{exc.status or 'down'}: {exc.message}"[:100]
    if exc.status in (400, 404):  # that song is not available: not the node's fault
        return
    if exc.status in (401, 403, 429):
        s["rest"] = time.time() + 1800
        return
    s["streak"] += 1
    if s["streak"] >= 3:
        secs = min(REST_SECONDS * 2 ** (s["streak"] - 3), REST_MAX)
        s["rest"] = time.time() + secs
        log.warning("AaruAPI node %s failing (%s); resting %s s", name, s["err"], secs)


async def fetch(vid: str, timeout: float = 60) -> str | None:
    """The song's audio as a file in the cache (named like our own downloads, so the cache logic finds and cleans it), or None."""
    if not re.fullmatch(r"[\w-]{11}", vid or ""):
        return None
    prefix = os.path.join(config.CACHE_DIR, f"a_{vid}")
    for node in _order():
        t0 = time.time()
        try:
            path = await asyncio.to_thread(_download, node, vid, prefix, timeout)
            _note(node["name"], None)
            log.info("timing: AaruAPI %s ready in %.1fs", node["name"], time.time() - t0)
            return path
        except AaruError as e:
            _note(node["name"], e)
            if e.status in (400, 404):
                return None
            log.info("AaruAPI %s failed: %s", node["name"], e.message)
    return None


def _get(node: dict, path: str, timeout: float = 10) -> dict:
    req = urllib.request.Request(f"{node['url']}{path}", headers={"Authorization": f"Bearer {node['key']}", "User-Agent": "ria-music"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(20000)
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


async def test() -> str:
    ns = nodes()
    if not ns:
        return "❌ No AaruAPI yet: /aaru add <name> <https://url> <key>"
    lines = []
    for n in ns:
        try:
            await asyncio.to_thread(_get, n, "/health")
            ready = await asyncio.to_thread(_get, n, "/ready")
            t0 = time.time()
            path = await fetch_with(n, "dQw4w9WgXcQ")  # a real download through this node
            lines.append(f"✅ {n['name']}: up{' (ready)' if ready is not None else ''} · test song {'downloaded in %.1fs' % (time.time() - t0) if path else 'NOT delivered (check the key / its cookies)'}")
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        except urllib.error.HTTPError as e:
            lines.append(f"❌ {n['name']}: answered {e.code}" + (" (the key was rejected)" if e.code in (401, 403) else ""))
        except Exception as e:  # noqa: BLE001
            lines.append(f"❌ {n['name']}: can't reach it ({type(e).__name__})")
    return "\n".join(lines)


async def fetch_with(node: dict, vid: str) -> str | None:
    try:
        return await asyncio.to_thread(_download, node, vid, os.path.join(config.CACHE_DIR, f"aarutest_{vid}"), 60)
    except AaruError:
        return None


def describe() -> str:
    ns = nodes()
    if not ns:
        return "(none yet)"
    out = []
    for n in ns:
        s = _st(n["name"])
        out.append(f"• {n['name']} — {n['url']} · {'⏸ resting' if s['rest'] > time.time() else '✅ ready'} · {s['ok']} good"
                   + (f" · last: {s['err']}" if s["err"] else ""))
    return "\n".join(out)
