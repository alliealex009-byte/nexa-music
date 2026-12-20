"""Short-lived "joined / left the voice chat" alerts.

A bot cannot see who is in a voice chat, but the helper account sitting in the call can. Two sources feed this:
  * py-tgcalls' participant update (instant, when the installed version sends it), and
  * the voice-chat monitor's participant list, compared with the last one (every VC_CHECK_INTERVAL seconds).
Both go through the same "who is known to be inside" set, so a person is announced once. Each join / leave is its own message, which deletes itself after ALERT_SECONDS. Shows name, user id and @username."""
import asyncio
import html
import logging
import time

from database import groups as groups_db
from services import player, ui

log = logging.getLogger("vcalerts")

ALERT_SECONDS = 10
GAP_SECONDS = 0.4
BURST_WINDOW = 10.0
BURST_LIMIT = 8

_known: dict[int, set[int]] = {}
_sent_at: dict[int, list[float]] = {}
_chain: dict[int, asyncio.Task] = {}
_names: dict[int, tuple[str, str]] = {}  # user id -> (name, username)
_tasks: set = set()  # keeps the delete timers alive


def forget(chat_id: int):
    _known.pop(chat_id, None)
    _sent_at.pop(chat_id, None)
    _chain.pop(chat_id, None)


async def _skip_ids(chat_id: int) -> set[int]:
    ids = {h.id for h in player._helpers if h.id}
    try:
        ids.add(await player.assistant_id(chat_id))
    except Exception:  # noqa: BLE001
        pass
    return ids


def _queue(chat_id: int, kind: str, uid: int):
    """One alert per person (no merging). A burst is sent one after another with a short gap, and anything
    beyond BURST_LIMIT alerts inside BURST_WINDOW seconds is dropped so a busy voice chat cannot flood the group."""
    now = time.monotonic()
    recent = [t for t in _sent_at.get(chat_id, []) if now - t < BURST_WINDOW]
    if len(recent) >= BURST_LIMIT:
        _sent_at[chat_id] = recent
        return
    recent.append(now)
    _sent_at[chat_id] = recent
    _chain[chat_id] = asyncio.get_event_loop().create_task(_send_one(chat_id, kind, uid, _chain.get(chat_id)))


async def observe(chat_id: int, user_ids: set[int]):
    """Compare the voice chat's current listeners with the last list (called by the voice-chat monitor)."""
    skip = await _skip_ids(chat_id)
    cur = {u for u in user_ids if u and u not in skip}
    old = _known.get(chat_id)
    _known[chat_id] = cur
    if old is None:
        return  # first look: the people already inside are not "new"
    if not (await groups_db.get_settings(chat_id)).get("vc_alerts"):
        return
    for uid in cur - old:
        _queue(chat_id, "joined", uid)
    for uid in old - cur:
        _queue(chat_id, "left", uid)


async def on_event(update):
    """py-tgcalls participant update. Reads defensively: the class and field names differ between versions."""
    chat_id = getattr(update, "chat_id", None)
    part = getattr(update, "participant", None)
    uid = getattr(part, "user_id", None)
    if not chat_id or not uid:
        return
    action = str(getattr(part, "action", "")).upper()
    kind = "joined" if "JOIN" in action else "left" if ("LEFT" in action or "KICK" in action) else None
    if not kind or uid in await _skip_ids(chat_id):
        return
    if not (await groups_db.get_settings(chat_id)).get("vc_alerts"):
        return
    known = _known.setdefault(chat_id, set())
    if kind == "joined":
        if uid in known:
            return
        known.add(uid)
    else:
        if uid not in known:
            return
        known.discard(uid)
    _queue(chat_id, kind, uid)


async def _who(chat_id: int, uid: int) -> tuple[str, str]:
    if uid in _names:
        return _names[uid]
    name, username = f"User {uid}", ""
    try:
        u = await player.helper_for(chat_id).client.get_users(uid)
        name = " ".join(x for x in (u.first_name, u.last_name) if x) or name
        username = u.username or ""
    except Exception:  # noqa: BLE001
        pass
    _names[uid] = (name, username)
    if len(_names) > 2000:
        _names.pop(next(iter(_names)))
    return name, username


async def _line(chat_id: int, uid: int) -> str:
    name, username = await _who(chat_id, uid)
    out = f'<a href="tg://user?id={uid}">{html.escape(name)}</a>\n🆔 <code>{uid}</code>'
    return out + (f"\n🔗 @{username}" if username else "")


async def _send_one(chat_id: int, kind: str, uid: int, after):
    if after is not None:
        try:
            await after  # keeps a burst in order, one message after another
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(GAP_SECONDS)
    title = "🎙 <b>JOINED VC</b>" if kind == "joined" else "👋 <b>LEFT VC</b>"
    mid = await ui.send(chat_id, title + "\n👤 " + await _line(chat_id, uid), None, sticky=True)
    if mid:
        t = asyncio.get_event_loop().create_task(_delete_later(chat_id, mid))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)


async def _delete_later(chat_id: int, mid: int):
    await asyncio.sleep(ALERT_SECONDS)
    try:
        await ui.delete(chat_id, mid)
    except Exception:  # noqa: BLE001
        pass
