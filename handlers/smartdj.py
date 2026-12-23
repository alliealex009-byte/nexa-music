"""Smart DJ commands and buttons: /smartdj /mood /energy /djreset /djoptout /djdelete, and the feedback buttons."""
import asyncio
import re

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery

import config
from database import dj as djdb
from database import groups as groups_db
from services import queue_manager, smartdj, ui
from services.ui import b
from utils.permissions import is_privileged

DISCOVERY_STEPS = [0.0, 0.10, 0.15, 0.25, 0.40]
ENERGY_STEPS = [("auto", None, None), ("low", 0.0, 0.4), ("mid", 0.35, 0.65), ("high", 0.65, 1.0)]
MODES = ["hybrid", "host", "group"]


def _off_text() -> str:
    return "🎧 Smart DJ is switched off on this bot. The owner can enable it with SMART_DJ_ENABLED=true."


def _rows(st: dict, autoplay: bool):
    on = bool(st.get("enabled"))
    en = next((n for n, lo, _ in ENERGY_STEPS if lo == st.get("energy_min")), "auto")
    return [
        [b("🟢 Smart DJ: ON" if on else "⚪ Smart DJ: OFF", "dj:on", style="success" if on else "danger")],
        [b(f"🎛 Mode: {st.get('mode', 'hybrid')}", "dj:mode"), b(f"♾ Autoplay: {'on' if autoplay else 'off'}", "dj:autoplay")],
        [b(f"⚡ Energy: {en}", "dj:energy"), b(f"🧭 Discovery: {int(float(st.get('discovery', config.DJ_DISCOVERY)) * 100)}%", "dj:disc")],
        [b("🎭 Clear mood", "dj:clearmood"), b("🔄 Refresh", "dj:refresh")],
        [b("✖️ Close", "close", style="danger")],
    ]


async def _panel(chat_id: int) -> tuple[str, list]:
    st = await smartdj.group(chat_id)
    settings = await groups_db.get_settings(chat_id)
    return smartdj.describe(st), _rows(st, bool(settings["autoplay"]))


@Client.on_message(filters.command(["smartdj", "dj"]) & filters.group)
async def smartdj_cmd(client, message):
    if not smartdj.enabled_globally():
        return await ui.reply(message, _off_text())
    text, rows = await _panel(message.chat.id)
    await ui.reply(message, text, rows)


@Client.on_callback_query(filters.regex(r"^dj:"))
async def dj_cb(client, q: CallbackQuery):
    chat_id, uid = q.message.chat.id, q.from_user.id
    if not smartdj.enabled_globally():
        return await q.answer("Smart DJ is switched off on this bot.", show_alert=True)
    if not await is_privileged(client, chat_id, uid):  # group-wide settings: admins / authorized members only
        return await q.answer("Only admins can change the DJ settings.", show_alert=True)
    st = dict(await smartdj.group(chat_id))
    act = q.data.split(":")[1]
    if act == "on":
        st["enabled"] = not st.get("enabled")
        if st["enabled"] and not st.get("host"):
            st["host"] = uid  # the person who switches it on is the host (their taste leads)
    elif act == "mode":
        st["mode"] = MODES[(MODES.index(st.get("mode", "hybrid")) + 1) % 3]
    elif act == "energy":
        i = next((k for k, (_, lo, _h) in enumerate(ENERGY_STEPS) if lo == st.get("energy_min")), 0)
        _, st["energy_min"], st["energy_max"] = ENERGY_STEPS[(i + 1) % len(ENERGY_STEPS)]
        st["energy_now"] = None
    elif act == "disc":
        cur = float(st.get("discovery", config.DJ_DISCOVERY))
        i = min(range(len(DISCOVERY_STEPS)), key=lambda k: abs(DISCOVERY_STEPS[k] - cur))
        st["discovery"] = DISCOVERY_STEPS[(i + 1) % len(DISCOVERY_STEPS)]
    elif act == "autoplay":
        s = await groups_db.get_settings(chat_id)
        await groups_db.set_setting(chat_id, "autoplay", 0 if s["autoplay"] else 1)
    elif act == "clearmood":
        st["mood"], st["language"], st["artist"] = [], None, None
    await smartdj.save_group(chat_id, st)
    text, rows = await _panel(chat_id)
    try:
        await ui.edit_cb(q, text, rows)
    except Exception:  # noqa: BLE001
        pass
    await q.answer()


@Client.on_message(filters.command(["mood"]) & filters.group)
async def mood_cmd(client, message):
    if not smartdj.enabled_globally():
        return await ui.reply(message, _off_text())
    text = " ".join(message.command[1:]).strip()
    st = dict(await smartdj.group(message.chat.id))
    if not text:
        return await ui.reply(message, "🎭 Mood: <b>" + (", ".join(st.get("mood") or []) or "automatic") +
                              "</b>\nTell me, e.g. <code>/mood chill and romantic</code> or <code>/mood energetic punjabi</code>")
    if not message.from_user or not await is_privileged(client, message.chat.id, message.from_user.id):
        return await ui.reply(message, "Only admins can change the group's mood.")
    res = await smartdj.understand(text)
    if res["intent"] != "set_music_context":
        return await ui.reply(message, "I couldn't tell the mood. Try words like romantic, sad, chill, party, devotional, focus…")
    st.update(enabled=True, mood=res["mood"], energy_min=res["energy_min"], energy_max=res["energy_max"],
              language=res["language"], artist=res["artist"], energy_now=None)
    st.setdefault("host", message.from_user.id)
    await smartdj.save_group(message.chat.id, st)
    bits = ", ".join(res["mood"]) or "custom"
    extra = " · ".join(x for x in (res["language"], res["artist"]) if x)
    await ui.reply(message, f"🎭 Mood set: <b>{bits}</b>" + (f" · {extra}" if extra else "") + ". The next autoplay songs will follow it.")


@Client.on_message(filters.command(["energy"]) & filters.group)
async def energy_cmd(client, message):
    if not smartdj.enabled_globally():
        return await ui.reply(message, _off_text())
    arg = (message.command[1:2] or [""])[0].lower()
    table = {n: (lo, hi) for n, lo, hi in ENERGY_STEPS}
    if arg not in table:
        return await ui.reply(message, "⚡ Energy: /energy low · mid · high · auto")
    if not message.from_user or not await is_privileged(client, message.chat.id, message.from_user.id):
        return await ui.reply(message, "Only admins can change the energy.")
    st = dict(await smartdj.group(message.chat.id))
    st["energy_min"], st["energy_max"] = table[arg]
    st["energy_now"] = None
    st.setdefault("host", message.from_user.id)
    await smartdj.save_group(message.chat.id, st)
    await ui.reply(message, f"⚡ Energy: <b>{arg}</b>")


@Client.on_message(filters.command(["djreset"]))
async def djreset_cmd(client, message):
    if not message.from_user:
        return
    uid = message.from_user.id
    if (message.command[1:2] or [""])[0].lower() == "me" or message.chat.type.name == "PRIVATE":
        await djdb.put_profile(uid, {})
        smartdj._profile_cache.pop(uid, None)
        return await ui.reply(message, "🧹 Your DJ taste profile was reset.")
    if not await is_privileged(client, message.chat.id, uid):
        return await ui.reply(message, "Only admins can reset the group's DJ. Use /djreset me for your own profile.")
    await djdb.reset_group(message.chat.id)
    smartdj._state.pop(message.chat.id, None)
    await ui.reply(message, "🧹 This group's DJ memory and settings were reset (other groups are untouched).")


@Client.on_message(filters.command(["djoptout"]))
async def djoptout_cmd(client, message):
    if not message.from_user:
        return
    await djdb.delete_profile(message.from_user.id, keep_optout=True)
    smartdj._profile_cache.pop(message.from_user.id, None)
    await ui.reply(message, "🔒 Done. Your listening is no longer learned, and what was stored about you was deleted. /djdelete removes the opt-out too.")


@Client.on_message(filters.command(["djdelete"]))
async def djdelete_cmd(client, message):
    if not message.from_user:
        return
    await djdb.delete_profile(message.from_user.id)
    smartdj._profile_cache.pop(message.from_user.id, None)
    await ui.reply(message, "🗑 Your DJ profile and events were deleted.")


@Client.on_callback_query(filters.regex(r"^djf:"))
async def feedback_cb(client, q: CallbackQuery):
    """Like / Dislike / Replay / Similar: anyone listening can give feedback; it only teaches THEIR profile."""
    chat_id, uid = q.message.chat.id, q.from_user.id
    cur = queue_manager.current(chat_id)
    if not smartdj.enabled_globally() or not (await smartdj.group(chat_id)).get("enabled"):
        return await q.answer("Smart DJ is not on in this group (/smartdj).", show_alert=True)
    if not cur:
        return await q.answer("Nothing is playing.", show_alert=True)
    act = q.data.split(":")[1]
    if act == "like":
        ok = await smartdj.record(uid, chat_id, cur, "like")
        return await q.answer("👍 Noted. I'll play more like this." if ok else "👍 Already counted.")
    if act == "dis":
        ok = await smartdj.record(uid, chat_id, cur, "dislike")
        return await q.answer("👎 Noted. Fewer songs like this." if ok else "Already counted.")
    if act == "rep":
        from dataclasses import replace

        await smartdj.record(uid, chat_id, cur, "replay")
        t = replace(cur)
        t.requested_by, t.requested_name = uid, q.from_user.first_name or ""
        queue_manager.add_front(chat_id, t)
        return await q.answer("🔁 It will play again next.")
    if act == "sim":
        from services import autoplay

        await q.answer("🎵 Finding something similar…")
        picks = await autoplay.pick(chat_id, cur)
        if picks:
            t = picks[0]
            t.requested_by, t.requested_name = uid, q.from_user.first_name or ""
            queue_manager.add_front(chat_id, t)
            await smartdj.record(uid, chat_id, cur, "like")
