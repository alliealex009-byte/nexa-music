"""Client for our own YouTube API (the yt_api service): search and audio files, with a safe fallback.

Several servers can run the API (each has its own IP address and cookies): the main one from the panel plus extra
nodes added with /apinodes. Requests rotate over the healthy nodes and move to the next one when a node fails.

Set in the owner panel → 🌐 YT API (URL + key). When it is set, songs are asked from it first; if it is down,
slow or refuses, the bot's built-in yt-dlp path takes over, so the API can never stop the music.
Uses only the standard library (blocking calls run in a thread)."""
import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from services.models import Track

log = logging.getLogger("ytapi")

FAILS_TO_REST = 3
REST_SECONDS = 60       # first rest after repeated failures; each further rest in a row doubles (adaptive) ...
REST_MAX_SECONDS = 900  # ... up to this, and one good answer resets it
LIMIT_REST_SECONDS = 1800


class YtApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Node:
    def __init__(self, name: str, url: str, key: str, admin: str = ""):
        self.name, self.url, self.key, self.admin = name, url.rstrip("/"), key, admin
        self.fails = 0
        self.streak = 0
        self.rest_until = 0.0
        self.last_error = ""
        self.ok = 0

    def resting(self) -> bool:
        return time.time() < self.rest_until


EXTRA: list[dict] = []  # extra nodes {name,url,key,admin}, kept in the database (kv "ytapi_nodes")
_state: dict[str, Node] = {}
_rr = 0
last_error = ""


def _node(name: str, url: str, key: str, admin: str) -> Node:
    n = _state.get(url.rstrip("/"))
    if n is None:
        n = _state[url.rstrip("/")] = Node(name, url, key, admin)
    n.name, n.key, n.admin = name, key, admin
    return n


def nodes() -> list[Node]:
    out = []
    if config.YTAPI_URL and config.YTAPI_KEY:
        out.append(_node("main", config.YTAPI_URL, config.YTAPI_KEY, config.YTAPI_ADMIN))
    for e in EXTRA:
        if e.get("url") and e.get("key"):
            out.append(_node(e.get("name") or e["url"], e["url"], e["key"], e.get("admin", "")))
    return out


def load_extra(raw: str):
    global EXTRA
    try:
        data = json.loads(raw or "[]")
        EXTRA = [d for d in data if isinstance(d, dict) and d.get("url") and d.get("key")]
    except ValueError:
        EXTRA = []


def configured() -> bool:
    return bool(nodes())


def resting() -> bool:
    ns = nodes()
    return bool(ns) and all(n.resting() for n in ns)


def usable() -> bool:
    return configured() and not resting()


def _order() -> list[Node]:
    """Healthy nodes, starting at a different one each time (spreads the load and the IP addresses)."""
    global _rr
    ns = [n for n in nodes() if not n.resting()]
    if not ns:
        return []
    _rr += 1
    k = _rr % len(ns)
    return ns[k:] + ns[:k]


def audio_url(vid: str, node: Node | None = None) -> str:
    node = node or (nodes() or [None])[0]
    return f"{node.url}/v1/audio?{urllib.parse.urlencode({'id': vid, 'key': node.key})}"


def _fetch(node: Node, path: str, params: dict, timeout: float, method: str = "GET", body: bytes | None = None,
           headers: dict | None = None) -> dict:
    url = f"{node.url}{path}?{urllib.parse.urlencode(params)}" if params else f"{node.url}{path}"
    hdrs = {"Authorization": f"Bearer {node.key}", "User-Agent": "ria-music", **(headers or {})}
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except Exception:  # noqa: BLE001
            msg = ""
        raise YtApiError(e.code, msg or f"HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise YtApiError(0, f"unreachable: {str(getattr(e, 'reason', e))[:80]}")


def _note(node: Node, exc: YtApiError | None):
    """Track one node's health: 3 real failures in a row (down / timeout / 5xx) rest it for a while; a daily limit for
    30 min; a rejected key is reported once. A song that does not exist (404) is not the node's fault."""
    global last_error
    if exc is None:
        node.fails, node.streak, node.last_error = 0, 0, ""
        node.ok += 1
        return
    node.last_error = last_error = f"{exc.status or 'down'}: {exc.message}"[:120]
    if exc.status in (400, 404):
        return
    if exc.status == 429:
        node.rest_until = time.time() + LIMIT_REST_SECONDS
        return
    if exc.status in (401, 403):
        node.rest_until = time.time() + LIMIT_REST_SECONDS
        _alert(f"🌐 <b>The YouTube API node “{node.name}” rejected our key.</b> Check owner panel → 🌐 YT API (or /apinodes).", f"ytapi_key_{node.name}")
        return
    node.fails += 1
    if node.fails >= FAILS_TO_REST:
        node.fails = 0
        node.streak += 1
        secs = min(REST_SECONDS * 2 ** (node.streak - 1), REST_MAX_SECONDS)
        node.rest_until = time.time() + secs
        log.warning("YouTube API node %s failing (%s); resting %s s", node.name, node.last_error, secs)
        _alert(f"🌐 <b>YouTube API node “{node.name}” isn't answering</b> ({node.last_error}). Using the others"
               f"{' (or the built-in yt-dlp)' if len(nodes()) == 1 else ''} for {max(1, secs // 60)} min, then trying it again by itself.",
               f"ytapi_down_{node.name}")


def _alert(text: str, key: str = "ytapi_down"):
    try:
        from services import alerts
        alerts.fire(text, key=key, every=3600)
    except Exception:  # noqa: BLE001
        pass


async def _call(path: str, params: dict, timeout: float) -> tuple[dict, Node]:
    """Ask the nodes one after the other (healthy ones first) until one answers. A 404/400 is final."""
    err: YtApiError | None = None
    for node in _order():
        try:
            data = await asyncio.to_thread(_fetch, node, path, params, timeout)
        except YtApiError as e:
            _note(node, e)
            if e.status in (400, 404):
                raise
            err = e
            continue
        _note(node, None)
        return data, node
    raise err or YtApiError(0, "no YouTube API node is available")


async def prepare(vid: str, timeout: float = 150) -> str:
    """Make a node download (or find in its cache) the song, then return the URL ffmpeg can play."""
    _, node = await _call("/v1/prepare", {"id": vid}, timeout)
    return audio_url(vid, node)


async def search(query: str, limit: int = 5) -> list[Track]:
    data, _ = await _call("/v1/search", {"q": query, "limit": limit}, 15)
    out = []
    for r in data.get("results") or []:
        if r.get("id"):
            out.append(Track(title=r.get("title") or "Unknown", url=f"https://www.youtube.com/watch?v={r['id']}",
                             duration=int(r.get("duration") or 0), thumbnail=r.get("thumbnail", ""),
                             views=int(r.get("views") or 0)))
    return out


async def _test_node(node: Node) -> str:
    try:
        health = await asyncio.to_thread(_fetch, node, "/health", {}, 10)
    except YtApiError as e:
        return f"❌ {node.name}: can't reach it ({e.message})."
    try:
        t0 = time.time()
        data = await asyncio.to_thread(_fetch, node, "/v1/search", {"q": "believer imagine dragons", "limit": 1}, 40)
    except YtApiError as e:
        if e.status in (401, 403):
            return f"❌ {node.name}: it answered but rejected the key."
        return f"⚠️ {node.name}: up, but a search failed ({e.message})."
    node.rest_until, node.fails, node.streak = 0.0, 0, 0
    return (f"✅ {node.name}: search returned {len(data.get('results') or [])} result(s) in {time.time() - t0:.1f}s · "
            f"cache {health.get('cached_files', '?')} songs, {health.get('cache_mb', '?')} MB · "
            f"cookies {('✅ ' + str(health.get('cookies')) + ' account(s)') if health.get('cookies') else '—'} · proxies {health.get('proxies', 0)}")


async def test() -> str:
    """For the owner panel: reach every node, check the key and fetch real data."""
    ns = nodes()
    if not ns:
        return "❌ Not set up yet: add the URL and the key."
    return "\n".join(await asyncio.gather(*[_test_node(n) for n in ns]))


def status_line() -> str:
    ns = nodes()
    if not ns:
        return "not set up"
    live = [n for n in ns if not n.resting()]
    if not live:
        return f"all {len(ns)} node(s) resting after errors ({last_error or 'limit'}) — the built-in yt-dlp is used"
    return f"active — {len(live)} of {len(ns)} node(s) healthy, asked first for every YouTube song"


async def _admin_node(node: Node, method: str, path: str, body: bytes | None = None) -> dict:
    if not node.admin:
        raise YtApiError(403, f"admin token not set for {node.name}")
    return await asyncio.to_thread(_fetch, node, path, {}, 30, method, body,
                                   {"X-Admin-Token": node.admin, "Content-Type": "text/plain"})


async def upload_cookies(text: str, slot: int = 1) -> str:
    """Send a cookies.txt to every node that has an admin token (each node keeps its own cookies)."""
    ns = nodes()
    if not ns or not any(n.admin for n in ns):
        return "❌ admin token not set (owner panel → 🌐 YT API → 🔐 Admin token)"
    out = []
    for n in ns:
        if not n.admin:
            out.append(f"⚠️ {n.name}: no admin token, skipped.")
            continue
        try:
            data = await _admin_node(n, "POST", f"/admin/cookies?slot={slot}", text.encode("utf-8"))
        except YtApiError as e:
            out.append(f"❌ {n.name}: " + ("the API refused the admin token." if e.status == 403 else e.message))
            continue
        out.append(f"✅ {n.name}: saved {data.get('cookies', '?')} cookies (account {slot}).")
    return "\n".join(out)


async def remove_cookies() -> str:
    out = []
    for n in nodes():
        if not n.admin:
            continue
        try:
            await _admin_node(n, "DELETE", "/admin/cookies")
            out.append(f"🗑 {n.name}: cookies removed.")
        except YtApiError as e:
            out.append(f"❌ {n.name}: {e.message}")
    return "\n".join(out) or "❌ admin token not set."


async def diag() -> str:
    """Lines for /diag (reach every node, check the key; costs no quota)."""
    ns = nodes()
    if not ns:
        return "ℹ️ Own YouTube API: not set up (owner panel → 🌐 YT API)"
    lines = []
    for n in ns:
        try:
            t0 = time.time()
            me = await asyncio.to_thread(_fetch, n, "/v1/me", {}, 10)
        except YtApiError as e:
            lines.append(f"❌ YouTube API “{n.name}”: " + ("the key was rejected" if e.status in (401, 403) else f"not reachable ({e.message})"))
            continue
        ms = int((time.time() - t0) * 1000)
        state = f" · ⏸ resting ({n.last_error or 'unknown'})" if n.resting() else ""
        lines.append(f"✅ YouTube API “{n.name}”: reachable ({ms} ms) · {me.get('used_today', 0)} requests today (limit {me.get('daily_limit', '?')}/day) · "
                     f"cookies {('✅ ' + str(me.get('cookies')) + ' acct') if me.get('cookies') else 'none'} · {me.get('cached_files', 0)} songs cached{state}")
    return "\n".join(lines)
