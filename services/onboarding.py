"""When the bot is added to a group (or later made admin): bring the assistant in, check the setup, say thanks."""
import html
import logging

import config
from services import cardimg, player, ui
from utils.text import defancy

log = logging.getLogger("onboarding")


async def _bot_rights(client, chat_id: int) -> tuple[bool, list[str]]:
    """(is admin, names of important rights that are missing)"""
    try:
        me = await client.get_me()
        m = await client.get_chat_member(chat_id, me.id)
    except Exception:
        return False, []
    if "administrator" not in str(getattr(m, "status", "")).lower() and "owner" not in str(getattr(m, "status", "")).lower():
        return False, []
    priv = getattr(m, "privileges", None)
    missing = []
    if priv is not None:
        for attr, label in (("can_invite_users", "Invite users"), ("can_delete_messages", "Delete messages"),
                            ("can_manage_video_chats", "Manage voice chats")):
            if not getattr(priv, attr, True):
                missing.append(label)
    return True, missing


async def checklist(client, chat_id: int) -> tuple[list[str], bool]:
    """Status lines for the group. Second value: everything is ready to play."""
    ok_all = True
    lines = []
    is_admin, missing = await _bot_rights(client, chat_id)
    if is_admin and not missing:
        lines.append("✅ I'm an admin")
    elif is_admin:
        ok_all = False
        lines.append(f"⚠️ I'm an admin but need: <b>{', '.join(missing)}</b>")
    else:
        ok_all = False
        lines.append("⚠️ Make me an <b>admin</b> (Invite users · Delete messages · Manage voice chats)")

    err = await player.ensure_assistant(chat_id)
    if err:
        ok_all = False
        lines.append(err if ord(err[0]) > 127 else f"⚠️ {html.escape(err)}")
    else:
        helper = player.helper_for(chat_id)
        me = await player.assistant_info(helper)
        lines.append(f"✅ Assistant @{me.username or me.id} is in the group")

    vc = await player.vc_is_on(chat_id)
    if vc is False:
        ok_all = False
        lines.append("⚠️ The voice chat is <b>not on</b> — start one (group name → ⋮ → Start voice chat)")
    elif vc:
        lines.append("✅ Voice chat is on")
    return lines, ok_all


async def welcome_group(client, chat, adder_name: str):
    """Thank-you card + checklist, sent right after the bot is added."""
    lines, ready = await checklist(client, chat.id)
    title = defancy(chat.title or "your group")
    thanks = (f"🎵 <b>Thanks for adding {html.escape(config.BOT_NAME)}!</b>\n\n" + "\n".join(lines) + "\n\n" +
              ("🎉 <b>All set — send /play song name</b>" if ready else
               "Fix the ⚠️ items above, then send <code>/play song name</code>.") +
              "\n<i>Settings: /settings · Help: /help</i>")
    banner = await cardimg.fetch(config.WELCOME_IMAGE)
    img = await cardimg.render(cardimg.render_welcome, None, title, 0, None, config.BOT_NAME, banner,
                               greeting="Thanks for adding me", line=f"by {defancy(adder_name)}",
                               tagline="Send /play to start")
    if img:
        await ui.send(chat.id, thanks, None, photo_bytes=img, sticky=True)
    else:
        await ui.send(chat.id, thanks, None, photo=config.WELCOME_IMAGE or None, sticky=True)
