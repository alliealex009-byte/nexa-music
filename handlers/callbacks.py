import asyncio
import logging

import config
from utils.text import err_html
from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery

from database import groups as groups_db
from database import playlists as pl_db
from handlers.lyrics import send_lyrics
from handlers.play import SEARCH_CACHE, controls_for, enqueue_tracks, now_playing_text, queued_text
from handlers.playlists import load_into_queue, playlist_text
from handlers.premium import premium_text
from handlers.queue import queue_text
from handlers.start import show_home
from keyboards import inline as kb
from keyboards import settings as skb
from services import helptext, nowplaying, player, queue_manager, ui
from utils.permissions import can_control_uid, can_play_uid, is_admin

log = logging.getLogger("callbacks")


async def _edit(q: CallbackQuery, text: str, rows=None):
    await ui.edit_cb(q, text, rows)


@Client.on_callback_query(filters.regex(r"^noop$"))
async def noop_cb(client, q):
    await q.answer()


# ------------------------------------------------------------------ main menu
@Client.on_callback_query(filters.regex(r"^menu:"))
async def menu_cb(client: Client, q: CallbackQuery):
    action = q.data.split(":")[1]
    chat_id = q.message.chat.id
    if action == "home":
        await show_home(q)
    elif action == "play":
        await _edit(q, "🎵 <b>Play music</b>\nIn a group use:\n<code>/play song name or link</code>\n"
                       "Also: /mix · /vplay · /fplay · /lyrics", kb.play_menu())
    elif action == "search":
        await _edit(q, "🔎 <b>Search</b>\nIn a group use:\n<code>/search song name</code>", kb.back_button())
    elif action == "queue":
        await _edit(q, queue_text(chat_id), kb.back_button())
    elif action == "playlists":
        items = await pl_db.list_for(q.from_user.id)
        text = "🎧 <b>Your playlists</b>" if items else "No playlists yet. Use <code>/createplaylist name</code>."
        await _edit(q, text, kb.playlists_panel(items))
    elif action == "settings":
        if q.message.chat.type == ChatType.PRIVATE:
            await _edit(q, "⚙️ Use /settings inside a group.", kb.back_button())
        elif not await is_admin(client, chat_id, q.from_user.id):
            return await q.answer("Admins only.", show_alert=True)
        else:
            text, rows = skb.page("home", await groups_db.get_settings(chat_id))
            await _edit(q, text, rows)
    elif action == "premium":
        await _edit(q, await premium_text(q.from_user.id), kb.back_button())
    await q.answer()


@Client.on_callback_query(filters.regex(r"^help:"))
async def help_cb(client, q):
    page = q.data.split(":")[1]
    owner = q.from_user.id == config.OWNER_ID
    if page == "home":
        await ui.edit_cb_rich(q, helptext.rich_hub(owner), helptext.hub_text(), kb.help_hub(owner))
    elif page in helptext.PAGES and page in helptext.pages(owner):
        await ui.edit_cb_rich(q, helptext.rich_page(page), helptext.PAGES[page], kb.help_page(page, owner))
    await q.answer()


# ------------------------------------------------------------------ player buttons
@Client.on_callback_query(filters.regex(r"^qnow:\d+$"))
async def queue_play_now_cb(client: Client, q: CallbackQuery):
    chat_id = q.message.chat.id
    settings = await groups_db.get_settings(chat_id)
    if not await can_control_uid(client, chat_id, q.from_user.id, settings):
        return await q.answer("Only admins or authorized users can do this.", show_alert=True)
    track = queue_manager.remove_at(chat_id, int(q.data.split(":")[1]))
    if track is None:
        return await q.answer("That track already started or was removed.", show_alert=True)
    await q.answer("Starting…")
    await ui.delete(chat_id, q.message.id)
    status, _ = await player.play_now(chat_id, [track])
    cur = queue_manager.current(chat_id)
    if status == "playing" and cur is not None:
        # play_now doesn't announce by itself: without this the old card vanished and no new one appeared
        from services import nowplaying

        await nowplaying.post(chat_id, cur, settings)


async def _safe_answer(q, *args, **kw):
    """Button answers expire after a few seconds; a late or repeated answer must never raise."""
    try:
        return await q.answer(*args, **kw)
    except Exception as e:
        log.info("callback answer skipped: %s", type(e).__name__)


@Client.on_callback_query(filters.regex(r"^ctl:"))
async def control_cb(client: Client, q: CallbackQuery):
    chat_id = q.message.chat.id
    action = q.data.split(":")[1]
    settings = await groups_db.get_settings(chat_id)
    msg_id = q.message.id

    if action == "queue":
        return await _safe_answer(q, _short(queue_text(chat_id)), show_alert=True)
    if action == "lyrics":
        cur = queue_manager.current(chat_id)
        if not cur:
            return await _safe_answer(q, "Nothing is playing.", show_alert=True)
        if not settings["lyrics"]:
            return await _safe_answer(q, "Lyrics are turned off in this group. An admin can enable them in /settings.",
                                  show_alert=True)
        await _safe_answer(q, "Fetching lyrics…")
        return await send_lyrics(chat_id, cur.title)
    if action == "fav":  # anyone can save the song to their own favourites
        from handlers.social import save_favorite

        cur = queue_manager.current(chat_id)
        res = await save_favorite(q.from_user.id, cur) if cur else "none"
        if res == "saved":
            from services import smartdj

            asyncio.ensure_future(smartdj.record(q.from_user.id, chat_id, cur, "favourite"))
        return await _safe_answer(q, {"saved": f"❤️ Saved to your favorites: {cur.title[:60] if cur else ''}",
                                      "exists": "❤️ Already in your favorites.",
                                      "none": "Nothing is playing."}[res], show_alert=res != "saved")
    if action == "vote":  # anyone in the group can vote, even when playback controls are admin-only
        from handlers.social import cast_vote

        state, n, need = await cast_vote(chat_id, q.from_user.id)
        return await _safe_answer(q, {"none": "Nothing is playing.", "skipped": "⏭ Skipping…",
                                      "voted": f"🗳 Vote counted: {n}/{need}"}[state], show_alert=state == "none")
    if action in ("more", "back"):
        asyncio.ensure_future(_safe_answer(q))  # stop the button's spinner first, then switch the page
        return await _rerender(q, settings, more=action == "more", image=False)

    if not await can_control_uid(client, chat_id, q.from_user.id, settings):
        return await _safe_answer(q, "Only admins or authorized users can do this.", show_alert=True)
    cur = queue_manager.current(chat_id)
    if cur is None and action != "stop":
        return await _safe_answer(q, "Nothing is playing.", show_alert=True)
    try:
        # Every button is answered FIRST (the spinner stops at once); the slow part (voice chat call, card redraw) follows.
        if action == "pause":
            await _safe_answer(q, "Paused")
            if not await player.pause(chat_id):
                await _tell(client, chat_id, "Couldn't pause — try /skip or /play again")
            else:
                await _rerender(q, settings, image=False)  # buttons flip at once; the picture follows from the state hook
        elif action == "resume":
            await _safe_answer(q, "Resumed")
            if not await player.resume(chat_id):
                await _tell(client, chat_id, "Couldn't resume — try /skip or /play again")
            else:
                await _rerender(q, settings, image=False)
        elif action == "skip":
            await _safe_answer(q, "⏭ Skipping…")  # answer first: a slow download would make the button id expire
            await player.skip(chat_id)
        elif action == "stop":
            await _safe_answer(q, "Stopped")
            await player.stop(chat_id)
        elif action in ("seekb", "seekf"):
            await _safe_answer(q, "⏪ -10s" if action == "seekb" else "⏩ +10s")
            await player.seek(chat_id, -10 if action == "seekb" else 10)
        elif action in ("mute", "unmute"):
            await _safe_answer(q, "Muted" if action == "mute" else "Unmuted")
            ok = await (player.mute if action == "mute" else player.unmute)(chat_id)
            if ok:
                await _rerender(q, settings, image=False)
            else:
                await _tell(client, chat_id, "Couldn't do that")
        elif action == "loop":
            nxt_mode = {"off": "track", "track": "queue", "queue": "off"}[queue_manager.loop_mode(chat_id)]
            queue_manager.set_loop(chat_id, nxt_mode)
            await _safe_answer(q, f"Loop: {nxt_mode}")
            await _rerender(q, settings, image=False)
        elif action == "shuffle":
            n = queue_manager.shuffle(chat_id)
            await _safe_answer(q, f"Shuffled {n} tracks" if n else "The queue is empty")
        elif action == "autoplay":
            new = not settings["autoplay"]
            await _safe_answer(q, "Autoplay " + ("on" if new else "off"))
            await groups_db.set_setting(chat_id, "autoplay", new)
            await _rerender(q, await groups_db.get_settings(chat_id), image=False)
        else:
            await _safe_answer(q, )
    except Exception:
        log.exception("control button failed")
        await _safe_answer(q, "That didn't work.", show_alert=True)


async def _tell(client, chat_id: int, text: str):
    """A failure after the button was already answered: say it in the chat for a moment."""
    try:
        m = await client.send_message(chat_id, f"⚠️ {text}")
        await asyncio.sleep(6)
        await m.delete()
    except Exception:  # noqa: BLE001
        pass


def _in_more_page(q: CallbackQuery) -> bool:
    """Is the clicked card currently showing the 'More' page? (its buttons include Back)"""
    try:
        return any(b.callback_data == "ctl:back" for row in q.message.reply_markup.inline_keyboard for b in row)
    except Exception:
        return False


async def _rerender(q: CallbackQuery, settings: dict, more: bool | None = None, image: bool = True):
    """Refresh the card's buttons (and caption, if it is the live card) after a control changed."""
    chat_id, msg_id = q.message.chat.id, q.message.id
    card = nowplaying.cards.get(chat_id)
    if card and card.message_id == msg_id:
        await nowplaying.refresh(chat_id, more=more, image=image)  # None keeps whichever page the live card is on
    else:
        if more is None:
            more = _in_more_page(q)
        await ui.edit_markup(chat_id, msg_id, controls_for(chat_id, more=more, settings=settings))


def _short(text: str) -> str:
    import re

    plain = re.sub(r"<[^>]+>", "", text)
    return plain[:190]


# ------------------------------------------------------------------ search picks
@Client.on_callback_query(filters.regex(r"^(v?pick):"))
async def pick_cb(client: Client, q: CallbackQuery):
    kind, idx = q.data.split(":")
    chat_id = q.message.chat.id
    cached = SEARCH_CACHE.get(chat_id)
    settings = await groups_db.get_settings(chat_id)
    if not await can_play_uid(client, chat_id, q.from_user.id, settings):
        return await q.answer("Playing is restricted to admins here.", show_alert=True)
    if not cached or int(idx) >= len(cached[0]):
        return await q.answer("Results expired, search again.", show_alert=True)
    track = cached[0][int(idx)]
    await q.answer("Adding…")
    err = await player.ensure_assistant(chat_id)
    if err:
        return await _edit(q, err_html(err))
    status, pos, _ = await enqueue_tracks(chat_id, [track], q.from_user.id, q.from_user.first_name,
                                          video=kind == "vpick")
    lang = settings["language"]
    if status == "playing":
        await ui.delete(chat_id, q.message.id)
        await nowplaying.post(chat_id, queue_manager.current(chat_id) or track, settings)
        return
    elif status == "queued":
        text = queued_text(track, pos, 0, lang)
    elif status == "full":
        text = "⚠️ The queue is full."
    elif status == "duplicate":
        text = "♻️ That song is already playing or in the queue."
    elif status == "toolong":
        from handlers.play import limit_text

        text = f"⏱ That one is too long. The limit is {limit_text()} per song or video."
    else:
        text = "❌ Couldn't start playback. Is a voice chat active?"
    await _edit(q, text, controls_for(chat_id, settings=settings) if status in ("playing", "queued") else None)


# ------------------------------------------------------------------ settings sub-menus
@Client.on_callback_query(filters.regex(r"^st:"))
async def settings_cb(client: Client, q: CallbackQuery):
    chat_id = q.message.chat.id
    if not await is_admin(client, chat_id, q.from_user.id):
        return await q.answer("Admins only.", show_alert=True)
    parts = q.data.split(":")
    action = parts[1]
    try:
        if action == "tog":
            if parts[2] not in groups_db.BOOL_KEYS:
                raise KeyError(parts[2])
            s = await groups_db.get_settings(chat_id)
            await groups_db.set_setting(chat_id, parts[2], not s[parts[2]])
            page = "home"
        elif action == "set":
            value = int(parts[3]) if parts[2] == "auto_delete" else parts[3]
            await groups_db.set_setting(chat_id, parts[2], value)
            page = "home" if parts[2] != "language" else "language"
        else:
            page = parts[2] if action == "open" else "home"
    except (ValueError, KeyError):
        return await q.answer("Invalid option.", show_alert=True)
    s = await groups_db.get_settings(chat_id)
    text, rows = skb.page(page, s)
    await _edit(q, text, rows)
    await q.answer("Updated" if action in ("tog", "set") else None)


# ------------------------------------------------------------------ playlists
@Client.on_callback_query(filters.regex(r"^pl:"))
async def playlist_cb(client: Client, q: CallbackQuery):
    _, action, pid = q.data.split(":")
    pid = int(pid)
    if await pl_db.owner_of(pid) != q.from_user.id:
        return await q.answer("Not your playlist.", show_alert=True)
    if action == "open":
        name = next((n for i, n in await pl_db.list_for(q.from_user.id) if i == pid), "Playlist")
        await _edit(q, await playlist_text(pid, name), kb.playlist_actions(pid))
    elif action == "play":
        if q.message.chat.type == ChatType.PRIVATE:
            return await q.answer("Play playlists from inside a group.", show_alert=True)
        n, err = await load_into_queue(client, q.message.chat.id, pid, q.from_user)
        return await q.answer(err or f"Queued {n} tracks", show_alert=bool(err))
    elif action == "del":
        await pl_db.delete(pid)
        items = await pl_db.list_for(q.from_user.id)
        await _edit(q, "🗑 Deleted.", kb.playlists_panel(items))
    await q.answer()


@Client.on_callback_query(filters.regex(r"^close$"))
async def close_cb(client: Client, q: CallbackQuery):
    try:
        await q.message.delete()
    except Exception:
        await q.answer()
