"""Newer extras: /sleep (sleep timer)."""
from pyrogram import Client, filters

from handlers.extras import duration_text, parse_delay
from services import queue_manager, sleep, ui
from utils.guards import group_cmd
from utils.permissions import can_control


@Client.on_message(filters.command(["sleep", "sleeptimer"]) & filters.group)
@group_cmd
async def sleep_cmd(client, message, ctx):
    chat_id = message.chat.id
    arg = (message.command[1] if len(message.command) > 1 else "").strip().lower()
    if not arg:
        n = sleep.left(chat_id)
        return await ui.reply(message, f"😴 Sleep timer: <b>{duration_text(n)} left</b>\nTurn off: /sleep off" if n else
                              "😴 <b>Sleep timer</b>\nStops the music after a while.\n"
                              "Examples: <code>/sleep 30</code> (minutes) · <code>/sleep 1h</code> · <code>/sleep 45m</code> · "
                              "<code>/sleep off</code>")
    if not await can_control(client, message, ctx.settings):
        return await ui.reply(message, ctx.t("admins_only"))
    if arg in ("off", "cancel", "stop", "0"):
        return await ui.reply(message, "😴 Sleep timer turned off." if sleep.cancel(chat_id) else "No sleep timer is set.")
    parsed = parse_delay(arg if arg[-1].isalpha() else arg + "m")
    if not parsed:
        return await ui.reply(message, "Use a time like <code>/sleep 30</code> or <code>/sleep 1h30m</code>.")
    secs = min(parsed[0], sleep.MAX_SECONDS)
    if queue_manager.current(chat_id) is None:
        return await ui.reply(message, "Nothing is playing — start a song first, then set the timer.")
    sleep.set_timer(chat_id, secs)
    await ui.reply(message, f"😴 Sleep timer set: the music stops in <b>{duration_text(secs)}</b>.\n<i>Cancel with /sleep off.</i>")


# ------------------------------------------------------------------ request approval
import asyncio  # noqa: E402
import logging  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402

from pyrogram.types import CallbackQuery  # noqa: E402

from services import nowplaying, player  # noqa: E402
from services.ui import b  # noqa: E402
from utils.permissions import is_privileged  # noqa: E402
from utils.text import esc  # noqa: E402

log = logging.getLogger("features")
PENDING: dict[str, dict] = {}
PENDING_TTL = 15 * 60
MAX_PENDING_PER_USER = 3


def _prune():
    now = time.time()
    for k in [k for k, v in PENDING.items() if now - v["at"] > PENDING_TTL]:
        PENDING.pop(k, None)


async def ask_approval(message, progress, tracks, uid: int, name: str, *, video: bool = False, force: bool = False):
    """A member's song request in 'needs approval' mode: park it and ask the admins."""
    from handlers.play import _edit_or_send

    _prune()
    chat_id = message.chat.id
    if sum(1 for v in PENDING.values() if v["chat"] == chat_id and v["uid"] == uid) >= MAX_PENDING_PER_USER:
        return await _edit_or_send(message, progress, f"🕓 You already have {MAX_PENDING_PER_USER} requests waiting for approval.")
    tok = secrets.token_hex(4)
    PENDING[tok] = {"chat": chat_id, "tracks": tracks, "uid": uid, "name": name, "video": video, "force": force,
                    "at": time.time()}
    first = tracks[0]
    more = f" (+{len(tracks) - 1} more)" if len(tracks) > 1 else ""
    text = (f"🕓 <b>Request waiting for approval</b>\n🎵 <b>{esc(first.title)}</b>{more}\n👤 {esc(name)}\n\n"
            "<i>An admin can approve or reject it.</i>")
    rows = [[b("✅ Approve", f"apr:y:{tok}", style="success"), b("❌ Reject", f"apr:n:{tok}", style="danger")]]
    if progress:
        await ui.edit(chat_id, progress, text, rows)
    else:
        await ui.send(chat_id, text, rows, reply_to=message.id)


@Client.on_callback_query(filters.regex(r"^apr:"))
async def approval_cb(client, q: CallbackQuery):
    from handlers.play import enqueue_tracks, fail_text

    _, act, tok = q.data.split(":")
    req = PENDING.get(tok)
    chat_id = q.message.chat.id
    if not req or req["chat"] != chat_id:
        await ui.edit(chat_id, q.message.id, "🕓 This request has expired.", None)
        return await q.answer("Expired.")
    admin = await is_privileged(client, chat_id, q.from_user.id)
    if act == "n":
        if not admin and q.from_user.id != req["uid"]:
            return await q.answer("Only an admin (or the requester) can do this.", show_alert=True)
        PENDING.pop(tok, None)
        who = "cancelled by the requester" if q.from_user.id == req["uid"] and not admin else f"rejected by {esc(q.from_user.first_name)}"
        await ui.edit(chat_id, q.message.id, f"❌ <b>{esc(req['tracks'][0].title)}</b> — {who}.", None)
        return await q.answer("Rejected")
    if not admin:
        return await q.answer("Only admins can approve requests.", show_alert=True)
    PENDING.pop(tok, None)
    await q.answer("Approved ✅")
    err = await player.ensure_assistant(chat_id)
    if err:
        from utils.text import err_html

        return await ui.edit(chat_id, q.message.id, err_html(err), None)
    status, pos, extra = await enqueue_tracks(chat_id, req["tracks"], req["uid"], req["name"], video=req["video"],
                                              force=req["force"])
    first = req["tracks"][0]
    if status == "playing":
        await ui.delete(chat_id, q.message.id)
        await nowplaying.post(chat_id, queue_manager.current(chat_id) or first, await _settings(chat_id))
    elif status == "queued":
        await ui.edit(chat_id, q.message.id, f"✅ Approved by {esc(q.from_user.first_name)} — <b>{esc(first.title)}</b> "
                                             f"is queued at #{pos}.", None)
    elif status == "duplicate":
        await ui.edit(chat_id, q.message.id, "♻️ That song is already playing or in the queue.", None)
    else:
        await ui.edit(chat_id, q.message.id, await fail_text("en", chat_id), None)


async def _settings(chat_id: int):
    from database import groups as groups_db

    return await groups_db.get_settings(chat_id)


# ------------------------------------------------------------------ mood radio
import random  # noqa: E402

from services import music_search  # noqa: E402
from utils.permissions import can_play  # noqa: E402

MOODS = {
    "sad": ("🥀", ["sad hindi songs", "heartbreak songs arijit singh", "emotional sad songs"]),
    "romantic": ("💖", ["romantic hindi songs", "love songs bollywood", "romantic songs arijit singh"]),
    "party": ("🎉", ["party songs hindi", "bollywood dance hits", "club party songs"]),
    "lofi": ("🌙", ["lofi hindi songs", "lofi chill beats", "lofi slowed reverb hindi"]),
    "chill": ("🍃", ["chill hindi songs", "relaxing songs bollywood", "acoustic chill songs"]),
    "workout": ("💪", ["workout songs", "gym motivation songs", "high energy songs"]),
    "punjabi": ("🪘", ["punjabi hit songs", "latest punjabi songs", "punjabi party songs"]),
    "hiphop": ("🎤", ["hindi rap songs", "hip hop hits", "desi hip hop"]),
    "retro": ("📻", ["old hindi songs", "kishore kumar hits", "90s bollywood songs"]),
    "devotional": ("🙏", ["bhajan", "devotional songs", "aarti songs"]),
}
RADIO_SONGS = 5


@Client.on_message(filters.command(["radio"]) & filters.group)
@group_cmd
async def radio_cmd(client, message, ctx):
    from database import groups as groups_db
    from handlers.play import _requester, enqueue_tracks, fail_text, _finish
    from utils.text import err_html

    chat_id = message.chat.id
    mood = (message.command[1] if len(message.command) > 1 else "").lower().strip().lstrip("#")
    if mood not in MOODS:
        names = " · ".join(f"{e} <code>/radio {m}</code>" for m, (e, _) in MOODS.items())
        return await ui.reply(message, "📻 <b>Mood radio</b>\nPick a mood and I'll play it non-stop with autoplay:\n\n" + names)
    if not await can_play(client, message, ctx.settings):
        return await ui.reply(message, ctx.t("play_restricted"))
    emoji, queries = MOODS[mood]
    progress = await ui.reply(message, f"{emoji} Tuning the <b>{mood}</b> radio…")
    joining = asyncio.ensure_future(asyncio.wait_for(player.ensure_assistant(chat_id), 30))
    tracks = []
    try:
        tracks = await asyncio.wait_for(music_search.search(random.choice(queries), 12), 25)
    except Exception:  # noqa: BLE001
        log.info("radio search failed", exc_info=True)
    tracks = [t for t in tracks if 90 <= (t.duration or 0) <= 600]
    random.shuffle(tracks)
    tracks = tracks[:RADIO_SONGS]
    if not tracks:
        joining.cancel()
        return await ui.edit(chat_id, progress, "😕 Couldn't find songs for that mood right now. Try again in a moment.", None)
    err = await joining
    if err:
        return await ui.edit(chat_id, progress, err_html(err), None)
    uid, _ = _requester(message)
    status, pos, extra = await enqueue_tracks(chat_id, tracks, uid, f"{emoji} {mood.title()} radio")
    if status in ("playing", "queued"):
        await groups_db.set_setting(chat_id, "autoplay", True)  # keeps going with related songs afterwards
    await _finish(message, ctx, progress, status, pos, extra, tracks[0])
