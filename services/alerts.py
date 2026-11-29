"""Problems the owner must know about (cookies, YouTube blocks, dead helpers, proxies, backups, disk...).

One call sends the message to the owner's bot DM *and* to the log channel (when one is set), at most once per
`every` seconds per `key` so a recurring failure cannot flood either place.
"""
import asyncio
import logging
import time

import config

log = logging.getLogger("alerts")
_last: dict[str, float] = {}


async def alert(text: str, key: str | None = None, every: int = 1800, rows=None):
    key = key or text[:80]
    now = time.time()
    if now - _last.get(key, 0) < every:
        return False
    _last[key] = now
    log.warning("ALERT: %s", text.replace("\n", " ")[:200])
    from services import logchat, ui

    sent = False
    if config.OWNER_ID:
        try:
            sent = bool(await ui.send(config.OWNER_ID, text, rows, sticky=True))
        except Exception:
            log.exception("alert DM")
    try:
        if logchat.target() != config.OWNER_ID:  # a log channel is configured: it gets every alert as well
            await logchat._send(text)
            sent = True
    except Exception as e:
        log.warning("alert to log channel failed: %s", logchat.explain(str(e)[:200]))
    return sent


def fire(text: str, key: str | None = None, every: int = 1800):
    """alert() from sync code or when we must not wait for Telegram."""
    try:
        asyncio.get_running_loop().create_task(alert(text, key, every))
    except RuntimeError:
        pass
