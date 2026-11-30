"""Things that bring people back: /top, /history, /mystats, /voteskip, /invite."""
import asyncio
import math

from pyrogram import Client, filters
from pyrogram.enums import ChatType

from database import history
from services import player, queue_manager, ui, vc_monitor
from services.ui import b
from utils.guards import group_cmd
from utils.text import err_html, esc

_votes: dict[int, tuple[str, set[int]]] = {}  # chat -> (track url, voters)


def _hours(seconds: int) -> str:
    return f"{seconds // 3600}h {seconds % 3600 // 60}m" if seconds >= 3600 else f"{seconds // 60} min"


@Client.on_message(filters.command(["top", "toptracks"]) & filters.group)
@group_cmd
async def top_cmd(client, message, ctx):
    rows = await history.top_chat(message.chat.id)
    if not rows:
        return await ui.reply(message, "🏆 Nothing played here yet. Start with /play!")
    songs, secs, people = await history.chat_totals(message.chat.id)
    lines = [f"{i}. <b>{esc(t)}</b> — {c}×" for i, (t, c) in enumerate(rows, 1)]
    await ui.reply(message, "🏆 <b>Top songs in this group</b> (30 days)\n\n" + "\n".join(lines) +
                   f"\n\n📈 This week: {songs} songs · {_hours(secs)} of music · {people} listeners")


@Client.on_message(filters.command(["history", "recent"]))
async def history_cmd(client, message):
    if not message.from_user:
        return
    rows = await history.recent_user(message.from_user.id)
    if not rows:
        return await ui.reply(message, "🕘 You haven't requested any songs yet.")
    await ui.reply(message, "🕘 <b>Your recent songs</b>\n\n" + "\n".join(f"{i}. {esc(t)}" for i, (t, _) in enumerate(rows, 1)) +
                   "\n\n<i>Tip: /play a title again to replay it.</i>")


@Client.on_message(filters.command(["mystats", "me"]))
async def mystats_cmd(client, message):
    if not message.from_user:
        return
    songs, secs, fav = await history.user_stats(message.from_user.id)
    if not songs:
        return await ui.reply(message, "📊 No stats yet — request a song with /play in a group.")
    lines = "\n".join(f"• {esc(t)} ({c}×)" for t, c in fav)
    await ui.reply(message, f"📊 <b>{esc(message.from_user.first_name)}'s music stats</b>\n\n"
                            f"🎵 Songs requested: <b>{songs}</b>\n⏱ Music you brought: <b>{_hours(secs)}</b>\n\n"
                            f"❤️ Your favourites\n{lines}")


@Client.on_message(filters.command(["voteskip", "vskip"]) & filters.group)
@group_cmd
async def voteskip_cmd(client, message, ctx):
    chat_id = message.chat.id
    cur = queue_manager.current(chat_id)
    if cur is None or not message.from_user:
        return await ui.reply(message, "Nothing is playing.")
    key = cur.url or cur.title
    url, voters = _votes.get(chat_id, ("", set()))
    if url != key:
        voters = set()
    voters.add(message.from_user.id)
    _votes[chat_id] = (key, voters)
    listeners = await vc_monitor.humans_in_call(chat_id)
    need = max(2, math.ceil((listeners or 0) / 2))
    if len(voters) >= need:
        _votes.pop(chat_id, None)
        await ui.reply(message, f"⏭ Skipping — {len(voters)} votes.")
        return await player.skip(chat_id)
    await ui.reply(message, f"🗳 Skip vote {len(voters)}/{need}. Others can send /voteskip too.")


@Client.on_message(filters.command("invite"))
async def invite_cmd(client, message):
    me = await client.get_me()
    link = f"https://t.me/{me.username}?startgroup=true&admin=delete_messages+invite_users+manage_video_chats"
    await ui.reply(message, "➕ <b>Add me to your group</b> and play music in voice chats for free.",
                   [[b("➕ Add to a group", url=link, style="success")]])


# ------------------------------------------------------------------ favourites
FAV = "❤️ Favorites"


async def save_favorite(user_id: int, track) -> str:
    """Put a song into this person's "❤️ Favorites" playlist. Returns "saved", "exists" or "none"."""
    from database import playlists as pl_db

    if track is None or not track.url:
        return "none"
    found = await pl_db.find(user_id, FAV)
    if not found:
        await pl_db.create(user_id, FAV)
        found = await pl_db.find(user_id, FAV)
    if any(u == track.url for _, u, _ in await pl_db.tracks(found[0])):
        return "exists"
    await pl_db.add_track(found[0], track.title, track.url, track.duration)
    return "saved"


@Client.on_message(filters.command(["like", "fav"]) & filters.group)
@group_cmd
async def like_cmd(client, message, ctx):
    cur = queue_manager.current(message.chat.id)
    if cur is None or not message.from_user:
        return await ui.reply(message, "Nothing playing right now to save.")
    res = await save_favorite(message.from_user.id, cur)
    if res == "exists":
        return await ui.reply(message, f"❤️ <b>{esc(cur.title)}</b> is already in your favourites.")
    if res == "none":
        return await ui.reply(message, "Nothing playing right now to save.")
    await ui.reply(message, f"❤️ Saved <b>{esc(cur.title)}</b> to your favourites.\n"
                            "Play them any time with /playfav · see them with /favorites")


@Client.on_message(filters.command(["favorites", "favourites", "favs"]))
async def favorites_cmd(client, message):
    from database import playlists as pl_db
    from handlers.playlists import playlist_text

    found = await pl_db.find(message.from_user.id, FAV) if message.from_user else None
    if not found:
        return await ui.reply(message, "❤️ No favourites yet. Use /like while a song is playing.")
    await ui.reply(message, await playlist_text(*found))


@Client.on_message(filters.command(["playfav", "playfavorites"]) & filters.group)
@group_cmd
async def playfav_cmd(client, message, ctx):
    from database import playlists as pl_db
    from handlers.playlists import load_into_queue

    found = await pl_db.find(message.from_user.id, FAV) if message.from_user else None
    if not found:
        return await ui.reply(message, "❤️ No favourites yet. Use /like while a song is playing.")
    n, err = await load_into_queue(client, message.chat.id, found[0], message.from_user)
    await ui.reply(message, err_html(err) if err else f"❤️ Queued {n} of your favourite songs.")


# ------------------------------------------------------------------ sleep timer and replay
_sleep: dict[int, "asyncio.Task"] = {}


async def _sleep_then_stop(chat_id: int, minutes: int):
    await asyncio.sleep(minutes * 60)
    _sleep.pop(chat_id, None)
    if queue_manager.current(chat_id) is not None:
        await player.stop(chat_id)
        await ui.send(chat_id, f"😴 Sleep timer ({minutes} min) finished — music stopped. Good night!")


@Client.on_message(filters.command(["sleep", "sleeptimer"]) & filters.group)
@group_cmd
async def sleep_cmd(client, message, ctx):
    from utils.permissions import can_control

    if not await can_control(client, message, ctx.settings):
        return await ui.reply(message, ctx.t("admins_only"))
    arg = message.command[1].lower() if len(message.command) > 1 else ""
    chat_id = message.chat.id
    if arg in ("off", "cancel", "0"):
        task = _sleep.pop(chat_id, None)
        if task:
            task.cancel()
        return await ui.reply(message, "😴 Sleep timer cancelled." if task else "No sleep timer is set.")
    if not arg.isdigit() or not 1 <= int(arg) <= 480:
        return await ui.reply(message, "Usage: <code>/sleep 30</code> — stop the music after 30 minutes "
                                       "(1–480) · <code>/sleep off</code> to cancel.")
    old = _sleep.pop(chat_id, None)
    if old:
        old.cancel()
    _sleep[chat_id] = asyncio.get_running_loop().create_task(_sleep_then_stop(chat_id, int(arg)))
    await ui.reply(message, f"😴 Music will stop in <b>{arg} min</b>.")


@Client.on_message(filters.command(["replay", "again"]) & filters.group)
@group_cmd
async def replay_cmd(client, message, ctx):
    from handlers.play import enqueue_tracks
    from services import music_search

    last = await history.last_chat(message.chat.id)
    if not last or not last[1] or not message.from_user:
        return await ui.reply(message, "Nothing to replay yet.")
    err = await player.ensure_assistant(message.chat.id)
    if err:
        return await ui.reply(message, err_html(err))
    tracks = await music_search.resolve_many(last[1], 1)
    if not tracks:
        return await ui.reply(message, "❌ Couldn't load that song again.")
    status, pos, _ = await enqueue_tracks(message.chat.id, tracks, message.from_user.id, message.from_user.first_name)
    if status == "toolong":
        return await ui.reply(message, "⏱ That song is longer than the allowed limit.")
    if status == "error":
        return await ui.reply(message, ctx.t("play_failed"))
    await ui.reply(message, f"🔁 {'Queued' if status == 'queued' else 'Playing'} again: <b>{esc(last[0])}</b>")
