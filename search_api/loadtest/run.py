"""Phase 4 performance tests. Run:  python -m search_api.loadtest.run [--redis redis://127.0.0.1:6390/0] [--out report.md]

Providers are FAKES with realistic delays (JioSaavn ~150 ms, yt-dlp ~1.5 s), so the numbers measure THIS SERVICE
(HTTP, cache, dedupe, fallbacks), not YouTube. Run it on the VPS to get VPS numbers."""
import argparse
import asyncio
import json
import os
import random
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.parse

from search_api.app import build
from search_api.catalog import SqliteCatalog
from search_api.config import Config
from search_api.keys import KeyManager
from search_api.providers import YouTubeApi
from search_api.server import Server
from search_api.tests.fakes import FakeProvider


async def get(port, path):
    t = time.perf_counter()
    try:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
        await w.drain()
        raw = await asyncio.wait_for(r.read(), 30)
        w.close()
        status = int(raw.split(b" ", 2)[1])
        body = json.loads(raw.split(b"\r\n\r\n", 1)[1] or b"{}")
        return status, body, time.perf_counter() - t
    except Exception as e:  # noqa: BLE001
        return 0, {"error": type(e).__name__}, time.perf_counter() - t


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


async def burst(port, queries):
    t = time.perf_counter()
    res = await asyncio.gather(*[get(port, "/v1/search?q=" + urllib.parse.quote(q)) for q in queries])
    wall = time.perf_counter() - t
    lat = [r[2] * 1000 for r in res]
    ok = sum(1 for s, b, _ in res if s == 200 and b.get("success"))
    cached = sum(1 for s, b, _ in res if b.get("cached"))
    return {"n": len(queries), "ok": ok, "failed": len(queries) - ok, "cached": cached, "wall_s": round(wall, 2),
            "rps": round(len(queries) / wall), "p50_ms": round(pct(lat, .5)), "p95_ms": round(pct(lat, .95)),
            "p99_ms": round(pct(lat, .99)), "max_ms": round(max(lat))}


async def start(redis_url, providers, yt=None):
    c = Config()
    c.port, c.host, c.api_keys, c.redis_url = 0, "127.0.0.1", [], redis_url
    c.data_dir = tempfile.mkdtemp()
    c.rate_per_minute, c.rate_burst = 10**7, 10**7
    c.providers = [p.name for p in providers]
    e = build(c, providers, SqliteCatalog(os.path.join(c.data_dir, "c.db")))
    s = Server(e, c)
    return e, s, await s.start()


def rss_mb():
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS"):
                return int(line.split()[1]) // 1024
    return 0


async def main(redis_url, out):
    rep = {}
    tag = f"{random.randrange(10**6)}"
    songs = [f"song{i} {tag}" for i in range(2000)]

    # 1+2: simultaneous unique searches (all miss: every one needs a provider call)
    e, s, port = await start(redis_url, [FakeProvider("jiosaavn", delay=0.15)])
    rep["100 simultaneous searches (all new)"] = await burst(port, songs[:100])
    rep["500 simultaneous searches (all new)"] = await burst(port, songs[100:600])
    # 3: 1,000 repeated requests for 20 popular songs
    rep["1,000 repeated requests (20 popular songs)"] = await burst(port, [random.choice(songs[:20]) for _ in range(1000)])
    prov = e.providers["jiosaavn"]
    rep["_provider_calls_total"] = prov.calls
    rep["_cache_hit_ratio"] = round(e.cache.hit_ratio, 3)
    # same song 500 times at once (dedupe)
    prov.calls = 0
    r = await burst(port, [f"brand new {tag}"] * 500)
    r["provider_calls"] = prov.calls
    rep["500 identical simultaneous searches (dedupe)"] = r
    await s.stop()

    # 4: provider outage: the main provider dies, the second takes over, then the first recovers
    a, b = FakeProvider("jiosaavn", delay=0.15, base_cooldown=1.0), FakeProvider("yt-dlp", delay=0.4)
    e, s, port = await start(redis_url, [a, b])
    a.fail = True
    r = await burst(port, songs[600:700])
    r["served_by_fallback"] = b.calls
    r["main_failed_calls"] = a.calls
    rep["Provider outage (100 searches, main down)"] = r
    a.fail = False
    await asyncio.sleep(1.2)
    r2 = await burst(port, songs[700:730])
    r2["main_provider_back"] = a.calls > r["main_failed_calls"]
    rep["After the provider recovers (30 searches)"] = r2
    # everything down: catalogue + negative cache
    a.fail = b.fail = True
    a.down_until = b.down_until = 0
    r3 = await burst(port, [songs[0]] + songs[1000:1020])
    rep["All providers down (21 searches)"] = r3
    await s.stop()

    # 5: Redis restart in the middle of traffic
    if redis_url and shutil.which("redis-server"):
        port_r = urllib.parse.urlparse(redis_url).port
        e, s, port = await start(redis_url, [FakeProvider("jiosaavn", delay=0.1)])
        await burst(port, songs[1100:1150])
        subprocess.run(["redis-cli", "-p", str(port_r), "shutdown", "nosave"], capture_output=True)
        await asyncio.sleep(0.3)
        down = await burst(port, songs[1100:1150] + songs[1150:1200])   # half cached in memory, half new
        down["redis_up_during"] = e.cache.redis_up
        subprocess.Popen(["redis-server", "--port", str(port_r), "--save", "", "--appendonly", "no", "--daemonize", "yes"],
                         stdout=subprocess.DEVNULL)
        await asyncio.sleep(7)  # the cache retries on a 5 s backoff
        after = await burst(port, songs[1200:1250])
        after["redis_up_after"] = None
        await e.cache.get("probe")
        after["redis_up_after"] = e.cache.redis_up
        rep["Redis restart: while Redis is down (100 searches)"] = down
        rep["Redis restart: after it is back (50 searches)"] = after
        await s.stop()

    # 6: YouTube quota exhaustion, with the real key manager and a fake YouTube that answers quotaExceeded
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Y(BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self):
            Y.hits += 1
            if Y.hits > 3:  # after 3 calls every key is "over quota"
                body = json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}], "message": "quota"}}).encode()
                self.send_response(403)
            elif "/search" in self.path:
                body = json.dumps({"items": [{"id": {"videoId": "abcdefghijk"}}]}).encode()
                self.send_response(200)
            else:
                body = json.dumps({"items": [{"id": "abcdefghijk", "snippet": {"title": "Quota Song"}, "contentDetails": {"duration": "PT3M"},
                                               "statistics": {}}]}).encode()
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    ys = HTTPServer(("127.0.0.1", 0), Y)
    threading.Thread(target=ys.serve_forever, daemon=True).start()
    km = KeyManager(["K1", "K2"], 10000, os.path.join(tempfile.mkdtemp(), "k.json"))
    yt = YouTubeApi(km, f"http://127.0.0.1:{ys.server_port}", base_cooldown=1)
    fallback = FakeProvider("jiosaavn", delay=0.1)
    e, s, port = await start(redis_url, [yt, fallback])
    r = await burst(port, songs[1300:1400])
    r["youtube_calls_made"] = Y.hits
    r["keys_exhausted"] = km.remaining_units() == 0
    r["served_by_fallback"] = fallback.calls
    rep["YouTube quota exhaustion (100 searches)"] = r
    ys.shutdown()
    await s.stop()

    rep["_service_memory_mb"] = rss_mb()
    return rep


def write_report(rep, out, redis_url):
    L = ["# Search service performance report", "",
         "**What this is:** measured with the real service code (HTTP server, Redis cache, dedupe, fallbacks, key manager) on the sandbox machine,",
         "against FAKE providers with realistic delays (JioSaavn 150 ms, yt-dlp 400 ms). It shows how the *service* behaves; it says nothing about",
         "YouTube/JioSaavn speed. Run `python -m search_api.loadtest.run` on your VPS to get your own numbers.", "",
         f"Redis: {'real redis-server 7' if redis_url else 'none (memory only)'}. Clients, server and fake providers share one Python process, so these numbers are conservative.", ""]
    cols = ["n", "ok", "failed", "cached", "wall_s", "rps", "p50_ms", "p95_ms", "p99_ms", "max_ms"]
    L += ["| Scenario | " + " | ".join(cols) + " | notes |", "|---|" + "---|" * (len(cols) + 1)]
    for k, v in rep.items():
        if k.startswith("_"):
            continue
        notes = ", ".join(f"{a}={b}" for a, b in v.items() if a not in cols)
        L.append(f"| {k} | " + " | ".join(str(v.get(c, "")) for c in cols) + f" | {notes} |")
    L += ["", f"Overall: provider calls for the 1,600-request run = {rep['_provider_calls_total']}, cache hit ratio = {rep['_cache_hit_ratio']}, "
          f"service memory ≈ {rep['_service_memory_mb']} MB.", ""]
    open(out, "w").write("\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis", default="redis://127.0.0.1:6390/0")
    ap.add_argument("--out", default="PERFORMANCE_REPORT.md")
    a = ap.parse_args()
    result = asyncio.run(main(a.redis, a.out))
    write_report(result, a.out, a.redis)
    print(open(a.out).read())
