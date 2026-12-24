"""Minimal raw Telegram Bot API client.

Used for messages that need newer Bot API features than the MTProto library knows about
(coloured buttons via `style`, premium-emoji icons via `icon_custom_emoji_id`).
"""
import asyncio
import json
import logging
import re
import socket

import aiohttp

import config

log = logging.getLogger("botapi")
_session: aiohttp.ClientSession | None = None
RETRIES = 2  # extra tries when the connection to Telegram drops (reset / refused / closed by the other side)
# aiohttp's connection errors, plus the OS ones (the stub used in tests has none of aiohttp's)
_NET_ERRORS = tuple(c for c in (getattr(aiohttp, "ClientConnectionError", None), getattr(aiohttp, "ClientOSError", None),
                                ConnectionError) if c)


class BotApiError(Exception):
    def __init__(self, code: int, description: str):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        connector = None
        if hasattr(aiohttp, "TCPConnector"):
            # Short keep-alive: routers/NAT on cloud VPSs silently drop idle connections, and re-using such a dead
            # one is what shows up as "Connection reset by peer". IPv4 only: a half-working IPv6 route to Telegram
            # fails the same way. Both are switchable (BOT_API_IPV4=0).
            connector = aiohttp.TCPConnector(family=socket.AF_INET if config.BOT_API_IPV4 else 0, keepalive_timeout=8,
                                             ttl_dns_cache=300, enable_cleanup_closed=True)
        _session = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30))
    return _session


async def _once(url: str, params: dict, files: dict | None):
    if files:
        form = aiohttp.FormData()
        for key, value in params.items():
            form.add_field(key, value if isinstance(value, str) else json.dumps(value))
        for key, (name, data, ctype) in files.items():
            form.add_field(key, data, filename=name, content_type=ctype)
        request = _get_session().post(url, data=form, timeout=aiohttp.ClientTimeout(total=180))  # uploads take longer
    else:
        request = _get_session().post(url, json=params)
    async with request as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            raise BotApiError(r.status, "bad response")
        status = r.status
    if not data.get("ok"):
        raise BotApiError(data.get("error_code", status), data.get("description", ""))
    return data["result"]


async def call(method: str, files: dict | None = None, **params):
    """files: {field: (filename, bytes, content_type)} switches to a multipart upload.
    A dropped connection is retried (a request that never reached Telegram is safe to send again)."""
    url = f"{config.BOT_API_BASE}/bot{config.BOT_TOKEN}/{method}"
    for attempt in range(RETRIES + 1):
        try:
            return await _once(url, params, files)
        except BotApiError as e:
            # Telegram's own rate limit: wait as long as it says and try again (a few times), instead of failing the song
            if e.code != 429 or attempt >= RETRIES + 2:
                raise
            m = re.search(r"retry after (\d+)", e.description or "")
            wait = min(int(m.group(1)) if m else 10, 120) + 1
            log.info("Telegram asked to slow down; waiting %ss", wait)
            await asyncio.sleep(wait)
        except _NET_ERRORS as e:
            if attempt >= RETRIES:
                raise
            log.info("Telegram connection dropped (%s); retry %d/%d", type(e).__name__, attempt + 1, RETRIES)
            await asyncio.sleep(0.5 * (attempt + 1))


async def close():
    if _session and not _session.closed:
        await _session.close()
