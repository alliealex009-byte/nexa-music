"""Small extras: /afk, /whisper and /remind."""
import asyncio
import logging
import re
import time

from pyrogram import Client, filters
from pyrogram.enums import ChatType, MessageEntityType
from pyrogram.types import CallbackQuery

from database import extras as db
from services import ui
from services.ui import b
from utils.text import esc

log = logging.getLogger("extras")

_afk: dict[int, tuple[str, int]] | None = None  # user -> (reason, since); loaded once, kept in sync
WHISPER_MAX = 190  # a Telegram pop-up fits about 200 characters
MAX_REMINDERS = 10
_started = False


def duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "a few seconds"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        n, seconds = divmod(seconds, size)
        if n:
            parts.append(f"{n}{unit}" if unit != "min" else f"{n} min")
    return " ".join(parts[:2])


_TIME = re.compile(r"(\d+)\s*([smhd])", re.I)


def parse_delay(text: str) -> tuple[int, str] | None:
    """'1h30m call mom' -> (5400, 'call mom'). None when the text doesn't start with a time."""
    text = (text or "").strip()
    pos, total = 0, 0
    while True:
        m = _TIME.match(text, pos)
        if not m:
            break
        total += int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2).lower()]
        pos = m.end()
        while pos < len(text) and text[pos] == " ":
            pos += 1
    if not total or pos == 0:
        return None
    return total, text[pos:].strip()


async def _afk_map():
    global _afk
    if _afk is None:
        _afk = await db.afk_all()
    return _afk


# ---- AFK ----------------------------------------------------------------------------------------------
@Client.on_message(filters.command(["afk"]) & filters.group)
async def afk_cmd(client, message):
    if not message.from_user:
        return
    reason = message.text.split(None, 1)[1].strip()[:200] if len(message.command) > 1 else ""
    m = await _afk_map()
    m[message.from_user.id] = (reason, int(time.time()))
    await db.afk_set(message.from_user.id, reason)
    await ui.reply(message, f"😴 <b>{esc(message.from_user.first_name)}</b> is now AFK"
                            + (f": <i>{esc(reason)}</i>" if reason else "") + "\n<i>I'll let people know, and clear it when you write again.</i>")


@Client.on_message(filters.group, group=7)
async def afk_watch(client, message):
    """Runs next to the other handlers (never blocks them): welcome people back, tell others who is away."""
    try:
        m = await _afk_map()
        if not m:
            return
        user = message.from_user
        if user and user.is_bot:
            return
        text = message.text or message.caption or ""
        if user and user.id in m and not text.lower().startswith(("/afk", "!afk")):
            reason, since = m.pop(user.id)
            await db.afk_clear(user.id)
            msg = await ui.reply(message, f"👋 Welcome back <b>{esc(user.first_name)}</b>! You were AFK for {duration_text(time.time() - since)}.")
            if msg:
                asyncio.get_event_loop().call_later(10, lambda: asyncio.ensure_future(ui.delete(message.chat.id, msg)))
        targets = set()
        if message.reply_to_message and message.reply_to_message.from_user:
            targets.add(message.reply_to_message.from_user.id)
        for ents, src in ((message.entities, message.text), (message.caption_entities, message.caption)):
            for e in ents or []:
                if e.type == MessageEntityType.TEXT_MENTION and e.user:
                    targets.add(e.user.id)
                elif e.type == MessageEntityType.MENTION and src:
                    name = src[e.offset:e.offset + e.length].lstrip("@")
                    try:
                        targets.add((await client.get_users(name)).id)
                    except Exception:
                        pass
        for uid in targets:
            if uid in m and (not user or uid != user.id):
                reason, since = m[uid]
                who = await client.get_users(uid)
                msg = await ui.reply(message, f"😴 <b>{esc(who.first_name)}</b> is AFK ({duration_text(time.time() - since)})"
                                              + (f": <i>{esc(reason)}</i>" if reason else ""))
                if msg:
                    asyncio.get_event_loop().call_later(15, lambda mid=msg: asyncio.ensure_future(ui.delete(message.chat.id, mid)))
    except Exception as e:
        log.debug("afk watch: %s", e)


# ---- whisper ------------------------------------------------------------------------------------------
@Client.on_message(filters.command(["whisper", "wh", "secret"]) & filters.group)
async def whisper_cmd(client, message):
    user = message.from_user
    if not user:
        return
    cid = message.chat.id
    target, text = None, ""
    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user
        text = message.text.split(None, 1)[1].strip() if len(message.command) > 1 else ""
    elif len(message.command) > 2:
        try:
            target = await client.get_users(message.command[1].lstrip("@"))
        except Exception:
            target = None
        text = message.text.split(None, 2)[2].strip()
    if not target or not text:
        return await ui.reply(message, "🤫 <b>Whisper</b>\nReply to someone with <code>/whisper your secret</code>, or use "
                                       "<code>/whisper @username your secret</code>. Only they can read it.")
    if target.is_bot or target.id == user.id:
        return await ui.reply(message, "🤫 Pick another person to whisper to.")
    if len(text) > WHISPER_MAX:
        return await ui.reply(message, f"🤫 Too long — keep whispers under {WHISPER_MAX} characters.")
    wid = await db.whisper_add(cid, user.id, user.first_name or "Someone", target.id, text)
    try:
        await message.delete()  # the secret must not stay in the chat
    except Exception:
        pass
    await ui.send(cid, f"🤫 <b>{esc(user.first_name)}</b> whispered something to <b>{esc(target.first_name)}</b>",
                  [[b("👀 Read whisper", f"wh:{wid}", style="primary")]])


@Client.on_callback_query(filters.regex(r"^wh:\d+$"))
async def whisper_read(client, q: CallbackQuery):
    row = await db.whisper_get(int(q.data.split(":")[1]))
    if not row:
        return await q.answer("This whisper is gone.", show_alert=True)
    _, from_id, from_name, to_id, text = row
    if q.from_user.id not in (to_id, from_id):
        return await q.answer("🤫 This whisper isn't for you.", show_alert=True)
    await q.answer(f"From {from_name}:\n{text}", show_alert=True)


# ---- reminders ----------------------------------------------------------------------------------------
@Client.on_message(filters.command(["remind", "remindme"]))
async def remind_cmd(client, message):
    user = message.from_user
    if not user:
        return
    rest = message.text.split(None, 1)[1] if len(message.command) > 1 else ""
    parsed = parse_delay(rest)
    if not parsed:
        return await ui.reply(message, "⏰ <b>Reminder</b>\n<code>/remind 30m call mom</code> · <code>/remind 1h30m stand up</code> · "
                                       "<code>/remind 2d pay rent</code>\n/reminders — your pending ones")
    seconds, text = parsed
    if seconds < 10 or seconds > 30 * 86400:
        return await ui.reply(message, "⏰ Choose between 10 seconds and 30 days.")
    if await db.remind_count(user.id) >= MAX_REMINDERS:
        return await ui.reply(message, f"⏰ You already have {MAX_REMINDERS} reminders waiting.")
    reply_to = message.reply_to_message.id if message.reply_to_message else message.id
    await db.remind_add(message.chat.id, user.id, reply_to, int(time.time()) + seconds, text or "⏰ Time's up!")
    _ensure_loop()
    await ui.reply(message, f"⏰ Okay, I'll remind you in <b>{duration_text(seconds)}</b>.")


@Client.on_message(filters.command(["reminders"]))
async def reminders_cmd(client, message):
    if not message.from_user:
        return
    rows = await db.remind_list(message.from_user.id)
    if not rows:
        return await ui.reply(message, "⏰ You have no pending reminders.")
    now = time.time()
    await ui.reply(message, "⏰ <b>Your reminders</b>\n" + "\n".join(
        f"• in {duration_text(due - now)} — {esc(text)}" for _, due, text in rows))


async def deliver_due():
    for rid, chat_id, user_id, reply_to, text in await db.remind_due():
        await db.remind_delete(rid)  # first: never send twice
        try:
            await ui.send(chat_id, f'⏰ <a href="tg://user?id={user_id}">Reminder</a>: {esc(text)}', reply_to=reply_to)
        except Exception as e:
            log.info("reminder not delivered: %s", e)


async def reminder_loop():
    while True:
        try:
            await deliver_due()
        except Exception as e:
            log.warning("reminder loop: %s", e)
        await asyncio.sleep(15)


def _ensure_loop():
    global _started
    if not _started:
        _started = True
        asyncio.get_event_loop().create_task(reminder_loop())

