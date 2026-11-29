"""Developer commands (bot owner only)."""
import asyncio
import logging
import time

from pyrogram import Client, filters
from pyrogram.enums import ChatType

import config
from services import admin_ops as ops
from services import logchat, player, queue_manager, sysinfo, ui
from utils.guards import owner_cmd
from utils.text import esc

log = logging.getLogger("dev")


@Client.on_message(filters.command("stats"))
@owner_cmd
async def stats_cmd(client, message):
    await ui.reply(message, await ops.stats_text())


@Client.on_message(filters.command(["av", "active"]))
@owner_cmd
async def av_cmd(client, message):
    await ui.reply(message, await ops.av_text(client))


@Client.on_message(filters.command("clearass"))
@owner_cmd
async def clearass_cmd(client, message):
    """Drop cached downloads and the assistant's in-memory state. Playing calls keep their files."""
    await ui.reply(message, await ops.clear_cache())


@Client.on_message(filters.command(["diag", "diagnose"]))
@owner_cmd
async def diag_cmd(client, message):
    progress = await ui.reply(message, "🔎 Running checks… (up to 30 seconds)")
    text = await ops.diagnostics()
    await (ui.edit(message.chat.id, progress, text) if progress else ui.reply(message, text))


@Client.on_message(filters.command("leaveall"))
@owner_cmd
async def leaveall_cmd(client, message):
    if len(message.command) < 2 or message.command[1].lower() != "confirm":
        return await ui.reply(message, "⚠️ This makes the assistant leave <b>every</b> group/channel without an active "
                                       "call. Send <code>/leaveall confirm</code> to proceed.")
    progress = await ui.reply(message, "🚪 Leaving chats…")
    active = set(queue_manager.active_chats())
    left = failed = 0
    reasons: dict[str, int] = {}
    try:
        for helper in player.helpers():
            async for dialog in helper.client.get_dialogs():
                chat = dialog.chat
                if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL) or chat.id in active:
                    continue
                try:
                    await helper.client.leave_chat(chat.id)
                    player._joined.discard(chat.id)
                    player._assign.pop(chat.id, None)
                    left += 1
                except Exception as e:
                    wait = getattr(e, "value", None)
                    if isinstance(wait, int) and 0 < wait < 60 and type(e).__name__ == "FloodWait":
                        await asyncio.sleep(wait + 1)  # Telegram asked us to slow down: wait and retry once
                        try:
                            await helper.client.leave_chat(chat.id)
                            player._joined.discard(chat.id)
                            player._assign.pop(chat.id, None)
                            left += 1
                            continue
                        except Exception as e2:
                            e = e2
                    failed += 1
                    why = f"#{helper.index} {type(e).__name__}"
                    if "FROZEN" in str(e).upper():
                        why = f"#{helper.index} frozen by Telegram"
                    reasons[why] = reasons.get(why, 0) + 1
                await asyncio.sleep(1.2)  # stay under flood limits
    except Exception:
        log.exception("leaveall")
    text = f"✅ Left {left} chats ({failed} failed)."
    if reasons:
        text += "\nWhy they failed: " + ", ".join(f"{esc(k)} ×{v}" for k, v in reasons.items())
    await (ui.edit(message.chat.id, progress, text) if progress else ui.reply(message, text))


@Client.on_message(filters.command("logger"))
@owner_cmd
async def logger_cmd(client, message):
    args = [a.lower() for a in message.command[1:]]
    arg = args[0] if args else ""
    note = ""
    if arg in ("on", "off"):
        await logchat.set_enabled(arg == "on")
    elif arg == "set" and len(args) > 1 and args[1].lstrip("-").isdigit():
        await logchat.set_target(int(args[1]))
        err = await logchat.test()
        note = "\n✅ Test message sent." if not err else f"\n❌ Couldn't write there: <code>{err}</code>\nMake the bot an admin with post rights."
        if not err:
            await logchat.set_enabled(True)
    elif arg == "reset":
        await logchat.set_target(0)
    elif arg == "test":
        err = await logchat.test()
        note = "\n✅ Test message sent." if not err else f"\n❌ Failed: <code>{err}</code>"
    state = "on" if logchat.enabled() else "off"
    await ui.reply(message, f"📝 Logger is <b>{state}</b> → <code>{logchat.target()}</code>{note}\n"
                            "<code>/logger on|off</code> · <code>/logger set -100123…</code> (channel id) · "
                            "<code>/logger test</code> · <code>/logger reset</code>\n"
                            "Or put <code>LOG_CHAT_ID=-100…</code> in .env. The bot must be an admin of the channel.")


@Client.on_message(filters.command("backup"))
@owner_cmd
async def backup_cmd(client, message):
    """Send a consistent copy of the database to the owner (also kept in data/backups)."""
    from services import health

    try:
        path = await asyncio.to_thread(health.backup_now)
    except Exception as e:
        return await ui.reply(message, f"❌ Backup failed: <code>{esc(type(e).__name__)}: {esc(str(e)[:150])}</code>")
    await client.send_document(message.chat.id, path, caption="💾 Database backup. To restore: reply to this file with /restore")


@Client.on_message(filters.command("restore"))
@owner_cmd
async def restore_cmd(client, message):
    """Reply to a backup .db file with /restore. It is checked, staged and swapped in at the next restart."""
    from services import health

    doc = message.reply_to_message.document if message.reply_to_message else None
    if not doc:
        return await ui.reply(message, "Reply to a backup <b>.db</b> file with /restore.")
    path = await client.download_media(doc, file_name=config.DB_PATH + ".incoming")
    problem = await asyncio.to_thread(health.valid_backup, path)
    if problem:
        import os

        os.remove(path)
        return await ui.reply(message, f"❌ That file can't be used: {esc(problem)}.")
    import os

    os.replace(path, config.DB_PATH + ".restore")
    await ui.reply(message, "✅ Backup accepted. Restarting to apply it…")
    await asyncio.sleep(1)
    os._exit(1)  # Docker (restart: unless-stopped) brings the bot back with the restored data
