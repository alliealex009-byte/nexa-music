import asyncio
import json
import os
import tempfile
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

from search_api.keys import KeyManager
from search_api.providers import JioSaavn, YouTubeApi
from search_api.ratelimit import RateLimiter
from search_api.app import build
from search_api.catalog import SqliteCatalog
from search_api.config import Config
from search_api.server import Server
from search_api.tests.fakes import FakeProvider


def run(c):
    return asyncio.run(c)


def test_key_manager_quota_and_exhaustion():
    f = os.path.join(tempfile.mkdtemp(), "k.json")
    km = KeyManager(["k1", "k2"], daily_units=250, state_file=f)
    assert km.remaining_units() == 500
    first = km.usable()[0]
    km.add_units(first, 100)
    assert km.usable()[0] != first and km.remaining_units() == 400  # the least used key goes first
    km.add_units(first, 100)  # 200 used of 250: no room for another 100-unit search
    assert first not in km.usable()
    km.mark_exhausted("k1"); km.mark_exhausted("k2")
    assert km.usable() == [] and km.remaining_units() == 0
    km2 = KeyManager(["k1", "k2"], daily_units=250, state_file=f)  # state survives a restart
    assert km2.usable() == []


def test_ratelimiter():
    rl = RateLimiter(60, 3)
    assert [rl.allow("a")[0] for _ in range(4)] == [True, True, True, False]
    assert rl.allow("b")[0]


class _Saavn(BaseHTTPRequestHandler):
    mode = "ok"

    def do_GET(self):
        if _Saavn.mode == "down":
            self.send_response(500); self.end_headers(); return
        body = json.dumps({"success": True, "data": {"results": [{"id": "x1", "name": "Tum Hi Ho", "duration": 250,
                           "artists": {"primary": [{"name": "Arijit"}]}, "image": []}]}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_jiosaavn_provider_against_fake_server_outage_and_recovery():
    srv = HTTPServer(("127.0.0.1", 0), _Saavn)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def go():
        p = JioSaavn([f"http://127.0.0.1:{srv.server_port}/api"], "new", base_cooldown=0.3)
        _Saavn.mode = "ok"
        r = await p.call("tum hi ho", 3)
        assert r and r[0]["title"] == "Tum Hi Ho" and r[0]["url"].startswith("saavn:")
        _Saavn.mode = "down"
        try:
            await p.call("tum hi ho", 3); assert False
        except Exception:
            pass
        assert not p.available()
        _Saavn.mode = "ok"
        await asyncio.sleep(0.4)
        assert p.available() and (await p.call("tum hi ho", 3))
    run(go())
    srv.shutdown()


def _http(port, path, method="GET", body=None, key=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_http_server_end_to_end():
    async def go():
        c = Config(); c.port = 0; c.host = "127.0.0.1"; c.api_keys = ["secret"]; c.data_dir = tempfile.mkdtemp(); c.redis_url = ""
        e = build(c, [FakeProvider("a")], SqliteCatalog(os.path.join(c.data_dir, "c.db")))
        s = Server(e, c)
        port = await s.start()
        call = lambda *a, **k: asyncio.to_thread(_http, port, *a, **k)
        assert (await call("/healthz"))[0] == 200
        assert (await call("/v1/search?q=hello"))[0] == 401
        st, body = await call("/v1/search?q=hello+world&limit=2", key="secret")
        d = json.loads(body)
        assert st == 200 and d["success"] and len(d["results"]) == 2 and d["cached"] is False
        assert json.loads((await call("/v1/search?q=hello+world&limit=2", key="secret"))[1])["cached"] is True
        assert (await call("/v1/search", key="secret"))[0] == 400
        tid = d["results"][0]["track_id"]
        assert (await call(f"/v1/track/{tid}", key="secret"))[0] == 200
        assert (await call("/v1/track/nope", key="secret"))[0] == 404
        assert (await call("/v1/prewarm", "POST", {"queries": ["a b", "c d"]}, key="secret"))[0] == 200
        assert (await call("/v1/report", "POST", {"sessions": 7}, key="secret"))[0] == 200
        st, m = await call("/metrics")
        assert st == 200 and "nexa_http_requests_total" in m and "nexa_playback_sessions 7" in m
        assert json.loads((await call("/v1/status", key="secret"))[1])["providers"]["a"]["up"] is True
        await s.stop()
    run(go())


def test_worker_prewarm_uses_free_providers_and_recovers():
    from search_api.worker import Worker

    async def go():
        paid, free = FakeProvider("yt", free=False), FakeProvider("free")
        c = Config(); c.data_dir = tempfile.mkdtemp(); c.redis_url = ""; c.providers = ["yt", "free"]
        e = build(c, [paid, free], SqliteCatalog(os.path.join(c.data_dir, "c.db")))
        assert await e.prewarm(["song one", "song two"]) == 2
        w = Worker(e, 1, pause=0.01); w.start()
        for _ in range(50):
            if w.done >= 2:
                break
            await asyncio.sleep(0.05)
        await w.stop()
        assert w.done == 2 and paid.calls == 0 and free.calls == 2
        assert (await e.search("song one", 5, free_only=True))["cached"]
    run(go())
