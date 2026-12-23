"""A small asyncio HTTP/1.1 server (standard library only).

GET  /healthz            liveness (no auth)
GET  /metrics            Prometheus text (METRICS_TOKEN if set)
GET  /v1/search?q=&limit=&provider=
GET  /v1/track/<id>
GET  /v1/status
POST /v1/prewarm         {"queries": ["..."]}
POST /v1/report          {"sessions": 12, "worker_restarts": 0}
"""
import asyncio
import hmac
import json
import logging
from urllib.parse import parse_qs, unquote, urlsplit

from search_api import VERSION
from search_api.ratelimit import RateLimiter

log = logging.getLogger("search_api.server")
_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
            413: "Payload Too Large", 429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable"}
MAX_BODY = 256 * 1024


class Server:
    def __init__(self, engine, cfg):
        self.engine, self.cfg = engine, cfg
        self.limiter = RateLimiter(cfg.rate_per_minute, cfg.rate_burst)
        self.srv = None
        self.active = 0
        engine.m.describe("nexa_http_requests_total", "HTTP requests by route and status")
        engine.m.gauge_fn("nexa_http_active", lambda: self.active, "Requests being served")

    async def start(self):
        self.srv = await asyncio.start_server(self._conn, self.cfg.host, self.cfg.port, backlog=1024)
        return self.srv.sockets[0].getsockname()[1]

    async def stop(self):
        if self.srv:
            self.srv.close()
            await self.srv.wait_closed()

    # ---- plumbing ---------------------------------------------------------------------------------
    async def _conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        try:
            while True:  # keep-alive: many requests per connection
                try:
                    line = await asyncio.wait_for(reader.readline(), 30)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                try:
                    method, target, _ = line.decode("latin-1").split(" ", 2)
                except ValueError:
                    await self._send(writer, 400, {"error": "bad request"}, close=True)
                    break
                headers = {}
                while True:
                    h = await asyncio.wait_for(reader.readline(), 10)
                    if h in (b"\r\n", b"\n", b""):
                        break
                    k, _, v = h.decode("latin-1").partition(":")
                    headers[k.strip().lower()] = v.strip()
                body = b""
                n = int(headers.get("content-length") or 0)
                if n > MAX_BODY:
                    await self._send(writer, 413, {"error": "too large"}, close=True)
                    break
                if n:
                    body = await asyncio.wait_for(reader.readexactly(n), 10)
                close = headers.get("connection", "").lower() == "close"
                self.active += 1
                try:
                    status, payload, ctype = await self._route(method.upper(), target, headers, body, peer)
                except Exception:  # noqa: BLE001
                    log.exception("request failed")
                    status, payload, ctype = 500, {"error": "internal error"}, "json"
                finally:
                    self.active -= 1
                await self._send(writer, status, payload, ctype, close)
                if close:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _send(self, writer, status, payload, ctype="json", close=False, extra=None):
        if ctype == "text":
            data, ct = payload.encode(), "text/plain; version=0.0.4; charset=utf-8"
        else:
            data, ct = json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8"
        head = [f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}", f"Content-Type: {ct}", f"Content-Length: {len(data)}",
                f"Connection: {'close' if close else 'keep-alive'}", f"Server: nexa-search/{VERSION}"]
        head += extra or []
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + data)
        await writer.drain()

    def _authed(self, headers: dict, tokens: list[str]) -> str | None:
        """The client name when allowed. No tokens configured = open (only sensible on a private network)."""
        if not tokens:
            return headers.get("x-forwarded-for", "anon")
        given = headers.get("x-api-key") or headers.get("authorization", "").removeprefix("Bearer ").strip()
        for t in tokens:
            if given and hmac.compare_digest(given.encode(), t.encode()):
                return t[:4] + "…"
        return None

    # ---- routes -----------------------------------------------------------------------------------
    async def _route(self, method, target, headers, body, peer):
        u = urlsplit(target)
        path, qs = u.path.rstrip("/") or "/", parse_qs(u.query)
        m = self.engine.m

        def done(route, status, payload, ctype="json"):
            m.inc("nexa_http_requests_total", {"route": route, "status": str(status)})
            return status, payload, ctype

        if path == "/healthz":
            return done("healthz", 200, {"ok": True, "version": VERSION})
        if path == "/metrics":
            if self.cfg.metrics_token and self._authed(headers, [self.cfg.metrics_token]) is None:
                return done("metrics", 401, {"error": "unauthorized"})
            return done("metrics", 200, m.render(), "text")
        if not path.startswith("/v1/"):
            return done("other", 404, {"error": "not found"})
        client = self._authed(headers, self.cfg.api_keys)
        if client is None:
            return done("auth", 401, {"error": "unauthorized"})
        ok, wait = self.limiter.allow(client)
        if not ok:
            return done("ratelimit", 429, {"error": "slow down", "retry_after": round(wait, 1)})

        if path == "/v1/search" and method == "GET":
            q = (qs.get("q") or [""])[0]
            if not q.strip():
                return done("search", 400, {"success": False, "error": "q is required"})
            try:
                limit = int((qs.get("limit") or [5])[0])
            except ValueError:
                limit = 5
            prov = (qs.get("provider") or [""])[0] or None
            fresh = (qs.get("free") or ["0"])[0] in ("1", "true")
            res = await self.engine.search(q, limit, prov, free_only=fresh)
            return done("search", 200, res)
        if path.startswith("/v1/track/") and method == "GET":
            rec = await self.engine.track(unquote(path[len("/v1/track/"):]))
            return done("track", 200 if rec else 404, rec or {"error": "unknown track"})
        if path == "/v1/status" and method == "GET":
            return done("status", 200, self.engine.status())
        if path == "/v1/prewarm" and method == "POST":
            data = _json(body)
            qs_ = data.get("queries") if isinstance(data, dict) else None
            if not isinstance(qs_, list):
                return done("prewarm", 400, {"error": "queries must be a list"})
            return done("prewarm", 200, {"queued": await self.engine.prewarm([str(x) for x in qs_])})
        if path == "/v1/report" and method == "POST":
            data = _json(body)
            if not isinstance(data, dict):
                return done("report", 400, {"error": "bad json"})
            for k in ("sessions", "worker_restarts"):
                if isinstance(data.get(k), (int, float)):
                    self.engine.reported[k] = int(data[k])
            return done("report", 200, {"ok": True})
        return done("other", 405 if path in ("/v1/search", "/v1/prewarm", "/v1/report", "/v1/status") else 404, {"error": "not allowed"})


def _json(body: bytes):
    try:
        return json.loads(body or b"{}")
    except ValueError:
        return None
