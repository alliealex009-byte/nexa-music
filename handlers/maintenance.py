"""Maintenance mode: while it is on (owner panel button) only the owner can use the bot."""
import time

from pyrogram import Client, filters

import config

_last_notice: dict[int, float] = {}
TEXT = "🛠 <b>Maintenance</b>\nI'm being updated right now — please try again in a little while."


def blocked(user_id: int | None) -> bool:
    return bool(config.MAINTENANCE) and user_id != config.OWNER_ID


@Client.on_message(filters.regex(r"^[/!]\w"), group=-10)
async def block_commands(client, message):
    uid = message.from_user.id if message.from_user else None
    if not blocked(uid):
        return
    now = time.time()
    if now - _last_notice.get(message.chat.id, 0) > 60:  # one notice a minute per chat, not one per command
        _last_notice[message.chat.id] = now
        from services import ui
        sent = await ui.reply(message, TEXT)
        if sent and message.chat.type.name != "PRIVATE":
            import asyncio
            asyncio.get_event_loop().call_later(15, lambda: asyncio.ensure_future(ui.delete(message.chat.id, sent)))
    message.stop_propagation()


@Client.on_callback_query(group=-10)
async def block_buttons(client, q):
    if blocked(q.from_user.id if q.from_user else None):
        await q.answer("🛠 Maintenance — please try again in a little while.", show_alert=True)
        q.stop_propagation()
