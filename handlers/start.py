import html
import logging

from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.types import Message

import config
from database import groups as groups_db
from database import users as users_db
from keyboards.inline import help_hub, main_menu
from services import helptext, player, queue_manager, ui
from utils.text import esc

log = logging.getLogger("start")


def welcome_text(name: str, proxy_active: bool = False) -> str:
    name = html.escape(name)
    bot_name = html.escape(config.BOT_NAME)
    lines = [
        f"{ui.em('music', '⚡')} <b>ʜᴇʟʟᴏ {name}!</b>",
        "",
        f"<blockquote><b>🎵 {bot_name}</b>\nᴛʜᴇ ꜰᴀsᴛᴇsᴛ ᴡᴀʏ ᴛᴏ sᴛʀᴇᴀᴍ ᴍᴜsɪᴄ ɪɴ ᴛᴇʟᴇɢʀᴀᴍ ᴠᴏɪᴄᴇ ᴄʜᴀᴛs</blockquote>",
        "",
        "🚫 <b>Always ads-free</b> · no promotion · clean UI",
        "⚡ <b>Blazing-fast</b> audio &amp; video streaming",
        "💿 <b>YouTube · Spotify · Apple Music · SoundCloud · JioSaavn</b>",
        "🎤 Lyrics · ♾ Autoplay · 🔀 Mix · 🎧 Playlists",
        "🛡 Copyright-free streaming · pauses when the voice chat is empty",
    ]
    if proxy_active:
        lines.append("🟢 <b>Proxy bypass:</b> active")
    contacts = []
    if config.SUPPORT_GROUP:
        contacts.append(f"💬 Support: @{html.escape(config.SUPPORT_GROUP)}")
    if config.UPDATES_CHANNEL:
        contacts.append(f"📢 Updates: @{html.escape(config.UPDATES_CHANNEL)}")
    if contacts:
        lines += ["", "<blockquote expandable>" + "\n".join(contacts) + "</blockquote>"]
    lines += ["", "👇 <b>Tap a button below, or add me to a group and hit</b> /play"]
    return "\n".join(lines)


async def welcome_async(name: str) -> str:
    from database import credentials as cred

    return welcome_text(name, proxy_active=bool(await cred.list_proxies()))


async def send_welcome(message: Message, name: str):
    is_owner = bool(message.from_user and message.from_user.id == config.OWNER_ID)
    await ui.reply(message, await welcome_async(name), main_menu(ui.bot_username, is_owner),
                   photo=config.WELCOME_IMAGE or None, sticky=True)


async def show_home(q):
    """Back to the welcome screen (restoring the banner if the message was converted to plain text)."""
    text = await welcome_async(q.from_user.first_name)
    rows = main_menu(ui.bot_username, q.from_user.id == config.OWNER_ID)
    chat_id, mid = q.message.chat.id, q.message.id
    if config.WELCOME_IMAGE and not getattr(q.message, "photo", None):
        await ui.delete(chat_id, mid)
        await ui.send(chat_id, text, rows, photo=config.WELCOME_IMAGE, sticky=True)
    else:
        await ui.edit_cb(q, text, rows)


@Client.on_message(filters.command("id"))
async def id_cmd(client: Client, message: Message):
    uid = message.from_user.id if message.from_user else None
    lines = [f"🆔 <b>Your ID:</b> <code>{uid}</code>", f"💬 <b>Chat ID:</b> <code>{message.chat.id}</code>"]
    if uid == config.OWNER_ID:
        lines.append("👑 You are the bot owner — try /owner in a private chat.")
    await ui.reply(message, "\n".join(lines))


@Client.on_message(filters.command("start"))
async def start_cmd(client: Client, message: Message):
    user = message.from_user
    if not user:
        return
    if message.chat.type == ChatType.PRIVATE:
        await users_db.add_user(user.id, user.first_name)
    else:
        await groups_db.add_group(message.chat.id, message.chat.title or "", groups_db.kind_of(message.chat))
    payload = message.command[1] if len(message.command) > 1 else ""
    if payload.startswith("song_") and message.chat.type == ChatType.PRIVATE:
        return await song_card(message, payload[5:])
    await send_welcome(message, user.first_name)


async def song_card(message: Message, video_id: str):
    """Opened from a song link in a player card: track information and how to play it."""
    import re as _re

    from services import youtube_api
    from services.ui import b
    from utils.text import ago, fmt_duration, short_count

    if not _re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return await send_welcome(message, message.from_user.first_name)
    d = await youtube_api.details(video_id)
    lines = [f"<blockquote>🎵 <b>{esc(d['title']) if d else 'this song'}</b></blockquote>", ""]
    if d:
        if d["duration"]:
            lines.append(f"⏱ <b>Duration:</b> {fmt_duration(d['duration'])} minutes")
        if d["views"]:
            lines.append(f"👁 <b>Views:</b> {short_count(d['views'])} views")
        when = ago(d["published"])
        if when:
            lines.append(f"📅 <b>Uploaded:</b> {when}")
        if d["channel"]:
            lines.append(f"📺 <b>Channel:</b> {esc(d['channel'])}")
        lines.append("")
    name = d["title"] if d else ""
    lines.append("In a group with me, play it with\n<code>/play " + esc(name[:80]) + "</code>" if name
                 else "In a group with me, use /play and the song name.")
    rows = [[b("➕ Add me to a group", url=f"https://t.me/{ui.bot_username}?startgroup=true", style="success")]]
    if config.SUPPORT_GROUP:
        rows.append([b("💬 Support", url=f"https://t.me/{config.SUPPORT_GROUP}")])
    await ui.send(message.chat.id, "\n".join(lines), rows,
                  photo=d["thumbnail"] if d and d["thumbnail"] else None)


@Client.on_message(filters.command("help"))
async def help_cmd(client: Client, message: Message):
    await ui.send_rich(message.chat.id, helptext.rich_hub(bool(message.from_user and message.from_user.id == config.OWNER_ID)), help_hub(bool(message.from_user and message.from_user.id == config.OWNER_ID)), helptext.hub_text(), reply_to=message.id)


@Client.on_message(filters.left_chat_member)
async def removed(client: Client, message: Message):
    me = await client.get_me()
    if message.left_chat_member and message.left_chat_member.id == me.id:
        from services import logchat

        by = message.from_user.first_name if message.from_user else "someone"
        await logchat.event(f"➖ <b>Removed from a chat</b> by {by}: {await logchat.where(message.chat.id)}")


@Client.on_message(filters.new_chat_members)
async def joined(client: Client, message: Message):
    me = await client.get_me()
    if any(u.id == me.id for u in message.new_chat_members):
        await groups_db.add_group(message.chat.id, message.chat.title or "", groups_db.kind_of(message.chat))
        from services import logchat

        by = message.from_user.first_name if message.from_user else "someone"
        from services import grouplinks

        await logchat.event(f"➕ <b>Added to a chat</b> by {by}: {await logchat.where(message.chat.id)}"
                            + await grouplinks.log_text(client, message.chat.id))
        from services import onboarding

        try:
            await onboarding.welcome_group(client, message.chat, by)
        except Exception:
            log.exception("onboarding failed")
            await ui.send(message.chat.id, "🎵 <b>Thanks for adding me!</b>\nMake me an admin (delete messages + invite users), "
                          "start a voice chat and use /play. Settings: /settings · Help: /help", sticky=True)
        return
    settings = await groups_db.get_settings(message.chat.id)
    if not settings.get("welcome"):
        return
    from services import cardimg

    for u in message.new_chat_members:
        if u.is_bot:
            continue
        avatar = None
        try:
            if getattr(u, "photo", None):
                path = await client.download_media(u.photo.big_file_id, in_memory=True)
                avatar = bytes(path.getbuffer()) if path else None
        except Exception:
            avatar = None
        img = await cardimg.render(cardimg.render_welcome, avatar, u.first_name or "New member", u.id, u.username,
                                   message.chat.title or "", await cardimg.fetch(config.WELCOME_IMAGE))
        name = f'<a href="tg://user?id={u.id}">{esc(u.first_name or "friend")}</a>'
        text = (f"<blockquote>👋 <b>ᴡᴇʟᴄᴏᴍᴇ</b> {name}</blockquote>\n"
                f"<blockquote expandable><b>NAME:</b> {esc(u.first_name or '')}\n<b>ID:</b> <code>{u.id}</code>\n"
                f"<b>USERNAME:</b> {'@' + u.username if u.username else '—'}</blockquote>")
        await ui.send(message.chat.id, text, None, photo_bytes=img, sticky=False, spoiler=config.WELCOME_SPOILER)


async def _helper_unbanned(update, old, new):
    """The owner/admin lifted the assistant's ban: bring it back right away and continue the interrupted song."""
    was_banned = bool(old) and "banned" in str(getattr(old, "status", "")).lower()
    now_banned = "banned" in str(getattr(new, "status", "")).lower()
    if not was_banned or now_banned:
        return
    chat_id = update.chat.id
    player._joined.discard(chat_id)
    assigned = player._assign.get(chat_id)
    if assigned is not None and await player._member_state(chat_id, assigned) != "member":
        player._assign.pop(chat_id, None)  # the helper that was here is gone/banned: let the unbanned one come back
    problem = await player.ensure_assistant(chat_id)
    if problem:  # e.g. another helper is still banned here: tell them which one
        await ui.send(chat_id, problem, sticky=False)
        return
    log.info("assistant unbanned in %s: rejoined", chat_id)
    if player.last_error.get(chat_id) in ("helper_banned", "helper_left") and queue_manager.current(chat_id):
        player.last_error.pop(chat_id, None)
        if await player.restart_current(chat_id):
            await ui.send(chat_id, "✅ The assistant is back — continuing the music.", sticky=False)


@Client.on_chat_member_updated()
async def my_status_changed(client: Client, update):
    """The bot was just promoted to admin: bring the assistant in and re-check the setup (no spam when demoted)."""
    try:
        me = await client.get_me()
        new, old = update.new_chat_member, update.old_chat_member
        if new and update.chat.type != ChatType.PRIVATE and new.user.id in {h.id for h in player.helpers() if h.id}:
            await _helper_unbanned(update, old, new)
            return
        if not new or new.user.id != me.id or update.chat.type == ChatType.PRIVATE:
            return
        was_admin = bool(old) and "administrator" in str(getattr(old, "status", "")).lower()
        is_admin = "administrator" in str(getattr(new, "status", "")).lower()
        if is_admin and not was_admin:
            from services import onboarding

            from services import grouplinks, logchat

            extra = await grouplinks.log_text(client, update.chat.id)  # first time only: the link is now possible
            if extra:
                await logchat.event(f"🔗 <b>Group link</b> {await logchat.where(update.chat.id)}{extra}")
            lines, ready = await onboarding.checklist(client, update.chat.id)
            await ui.send(update.chat.id, "🛡 <b>Thanks for making me an admin!</b>\n\n" + "\n".join(lines) + "\n\n" +
                          ("🎉 <b>All set — send /play song name</b>" if ready else "Fix the ⚠️ items above, then /play."),
                          sticky=True)
    except Exception:
        log.exception("chat member update")
