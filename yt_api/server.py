"""HTTP server of the YouTube API (standard library only).

  GET  /health
  GET  /v1/search?q=...&limit=5        -> [{id, title, duration, thumbnail}]
  GET  /v1/info?id=VIDEO_ID            -> {id, title, duration, thumbnail}
  GET  /v1/prepare?id=VIDEO_ID         -> downloads (or finds in the cache) and returns {ok, url, size}
  GET  /v1/audio?id=VIDEO_ID           -> the audio file (Range supported; play this URL in ffmpeg / a browser)
Send the key as  Authorization: Bearer KEY   (or X-API-Key, or ?key=).
  GET  /v1/me                          -> key name, limits and today's use (not charged)
Admin (header X-Admin-Token): POST/DELETE /admin/cookies (body = cookies.txt), GET/POST /admin/keys, POST /admin/keys/<id>/disable|enable, DELETE /admin/keys/<id>, GET /admin/stats
"""
import hmac
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from yt_api.engine import CONTENT_TYPES, ID_RE, Engine, EngineError
from yt_api.store import Store

log = logging.getLogger("yt_api")
PREPARE_GRACE = 600  # an /audio request this soon after /prepare is not charged again


def make_server(engine: Engine, store: Store, admin_token: str = "", host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    recent_prepare: dict[tuple[int, str], float] = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "yt-api"

        def log_message(self, fmt, *args):  # quiet
            log.debug("%s " + fmt, self.address_string(), *args)

        # ---- helpers -------------------------------------------------------------------------------
        def _json(self, status: int, body, extra: dict | None = None):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _key(self, qs) -> str:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return self.headers.get("X-API-Key") or (qs.get("key") or [""])[0]

        def _auth(self, qs):
            """Returns the key row, or None after sending the error."""
            row = store.authenticate(self._key(qs))
            if not row:
                self._json(401, {"error": "invalid or disabled API key"})
                return None
            if not store.rate_ok(row):
                self._json(429, {"error": "too many requests per minute"}, {"Retry-After": "30"})
                return None
            return row

        def _charge(self, row) -> bool:
            if store.charge(row):
                return True
            self._json(429, {"error": "daily limit reached", "daily_limit": row["daily_limit"]}, {"Retry-After": "3600"})
            return False

        def _admin_ok(self) -> bool:
            sent = self.headers.get("X-Admin-Token", "")
            if admin_token and hmac.compare_digest(sent, admin_token):
                return True
            self._json(403, {"error": "admin token required"})
            return False

        # ---- routing -------------------------------------------------------------------------------
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            try:
                if u.path == "/health":
                    return self._json(200, {"ok": True, **engine.stats()})
                if u.path.startswith("/admin/"):
                    return self._admin(u.path, qs, "GET")
                if u.path == "/v1/me":  # key check for diagnostics: not charged
                    row = self._auth(qs)
                    if not row:
                        return
                    return self._json(200, {"ok": True, "name": row["name"], "daily_limit": row["daily_limit"],
                                            "rpm": row["rpm"], "used_today": store.usage_today(row["id"]), "used_total": store.usage_total(row["id"]), **engine.stats()})
                if u.path == "/v1/search":
                    row = self._auth(qs)
                    q = (qs.get("q") or [""])[0].strip()
                    if not row:
                        return
                    if not q:
                        return self._json(400, {"error": "q is required"})
                    if not self._charge(row):
                        return
                    limit = max(1, min(int((qs.get("limit") or ["5"])[0] or 5), 10))
                    return self._json(200, {"results": engine.search(q[:200], limit)})
                if u.path == "/v1/info":
                    row = self._auth(qs)
                    vid = (qs.get("id") or [""])[0]
                    if not row:
                        return
                    if not ID_RE.match(vid):
                        return self._json(400, {"error": "bad video id"})
                    if not self._charge(row):
                        return
                    return self._json(200, engine.info(vid))
                if u.path == "/v1/prepare":
                    row = self._auth(qs)
                    vid = (qs.get("id") or [""])[0]
                    if not row:
                        return
                    if not ID_RE.match(vid):
                        return self._json(400, {"error": "bad video id"})
                    if not self._charge(row):
                        return
                    path, was_cached = engine.ensure_audio(vid)
                    recent_prepare[(row["id"], vid)] = time.time()
                    return self._json(200, {"ok": True, "id": vid, "cached": was_cached, "size": os.path.getsize(path),
                                            "ext": path.rsplit(".", 1)[-1], "url": f"/v1/audio?id={vid}"})
                if u.path == "/v1/audio":
                    return self._audio(qs)
                return self._json(404, {"error": "not found"})
            except EngineError as e:
                return self._json(e.status, {"error": e.message})
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:  # noqa: BLE001
                log.exception("request failed: %s", self.path)
                return self._json(500, {"error": "internal error"})

        def do_POST(self):
            u = urlparse(self.path)
            try:
                if u.path.startswith("/admin/"):
                    return self._admin(u.path, parse_qs(u.query), "POST")
                return self._json(404, {"error": "not found"})
            except Exception:  # noqa: BLE001
                log.exception("request failed: %s", self.path)
                return self._json(500, {"error": "internal error"})

        def do_DELETE(self):
            u = urlparse(self.path)
            try:
                if u.path.startswith("/admin/"):
                    return self._admin(u.path, parse_qs(u.query), "DELETE")
                return self._json(404, {"error": "not found"})
            except Exception:  # noqa: BLE001
                log.exception("request failed: %s", self.path)
                return self._json(500, {"error": "internal error"})

        # ---- admin ---------------------------------------------------------------------------------
        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n or n > 10_000:
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def _admin(self, path: str, qs, method: str):
            if not self._admin_ok():
                return
            parts = [p for p in path.split("/") if p]  # admin, keys, <id>, <action>
            if parts == ["admin", "cookies"] and method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if not n or n > 2_000_000:
                    return self._json(400, {"error": "send the cookies.txt text (max 2 MB)"})
                try:
                    slot = int((qs.get("slot") or ["1"])[0]) if (qs.get("slot") or ["1"])[0].isdigit() else 1
                    count = engine.save_cookies(self.rfile.read(n).decode("utf-8", "replace"), slot)
                except EngineError as e:
                    return self._json(e.status, {"error": e.message})
                return self._json(200, {"ok": True, "cookies": count})
            if parts == ["admin", "cookies"] and method == "DELETE":
                return self._json(200, {"ok": engine.remove_cookies()})
            if parts == ["admin", "stats"] and method == "GET":
                return self._json(200, {**engine.stats(), "keys": len(store.list_keys())})
            if parts == ["admin", "keys"] and method == "GET":
                return self._json(200, {"keys": store.list_keys()})
            if parts == ["admin", "keys"] and method == "POST":
                body = self._body()
                name = str(body.get("name") or (qs.get("name") or ["unnamed"])[0])
                daily = int(body.get("daily_limit") or (qs.get("daily") or [500])[0])
                rpm = int(body.get("rpm") or (qs.get("rpm") or [30])[0])
                key = store.create_key(name, daily, rpm)
                return self._json(201, {"key": key, "note": "store it now, it is not shown again", "name": name,
                                        "daily_limit": daily, "rpm": rpm})
            if len(parts) >= 3 and parts[:2] == ["admin", "keys"] and parts[2].isdigit():
                kid = int(parts[2])
                if method == "DELETE" and len(parts) == 3:
                    return self._json(200 if store.delete_key(kid) else 404, {"ok": True})
                if method == "POST" and len(parts) == 4 and parts[3] in ("disable", "enable"):
                    ok = store.set_disabled(kid, parts[3] == "disable")
                    return self._json(200 if ok else 404, {"ok": ok})
                if method == "POST" and len(parts) == 4 and parts[3] == "limits":
                    b = self._body()
                    ok = store.set_limits(kid, b.get("daily_limit"), b.get("rpm"))
                    return self._json(200 if ok else 404, {"ok": ok})
            return self._json(404, {"error": "not found"})

        # ---- audio file with Range support ---------------------------------------------------------
        def _audio(self, qs):
            row = self._auth(qs)
            vid = (qs.get("id") or [""])[0]
            if not row:
                return
            if not ID_RE.match(vid):
                return self._json(400, {"error": "bad video id"})
            rng = self.headers.get("Range", "")
            starts_at_zero = (not rng) or rng.replace(" ", "").startswith("bytes=0-")
            path = engine.cached(vid)
            if path is None:
                if not self._charge(row):  # a song that was never prepared: counts like a prepare
                    return
                path, _ = engine.ensure_audio(vid)
            elif starts_at_zero and time.time() - recent_prepare.get((row["id"], vid), 0) > PREPARE_GRACE:
                if not self._charge(row):
                    return
                recent_prepare[(row["id"], vid)] = time.time()
            size = os.path.getsize(path)
            ctype = CONTENT_TYPES.get(path.rsplit(".", 1)[-1], "application/octet-stream")
            start, end, status = 0, size - 1, 200
            if rng.startswith("bytes="):
                spec = rng[6:].split(",")[0].strip()
                try:
                    a, _, b = spec.partition("-")
                    if a == "":
                        start = max(0, size - int(b))
                    else:
                        start = int(a)
                        end = min(int(b), size - 1) if b else size - 1
                except ValueError:
                    return self._json(416, {"error": "bad range"}, {"Content-Range": f"bytes */{size}"})
                if start > end or start >= size:
                    return self._json(416, {"error": "bad range"}, {"Content-Range": f"bytes */{size}"})
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

    return ThreadingHTTPServer((host, port), Handler)


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    data = os.getenv("YTAPI_DATA", "/data")
    os.makedirs(data, exist_ok=True)
    engine = Engine(data, float(os.getenv("CACHE_MAX_GB", "5")), int(os.getenv("MAX_CONCURRENT", "3")),
                    int(os.getenv("MAX_MINUTES", "180")))
    store = Store(os.path.join(data, "keys.db"))
    token = os.getenv("ADMIN_TOKEN", "")
    if not token:
        log.warning("ADMIN_TOKEN is not set: the /admin endpoints are disabled (use the CLI: python -m yt_api.admin)")
    port = int(os.getenv("PORT", "8080"))
    log.info("YouTube API listening on :%s (data in %s)", port, data)
    make_server(engine, store, token, "0.0.0.0", port).serve_forever()


if __name__ == "__main__":
    main()
