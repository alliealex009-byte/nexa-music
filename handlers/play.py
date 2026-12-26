import asyncio
import logging
import os
import time

from pyrogram import Client, filters
from pyrogram.types import Message

import config
from database import groups as groups_db
from keyboards.inline import player_controls, search_results
from services import covers, logchat, music_search, nowplaying, player, queue_manager, ui
from services.models import Track
from utils import guards, permissions, ratelimit
from utils.guards import Ctx, group_cmd, query_of, with_silent
from utils.permissions import can_play
from utils.text import err_html, esc, fmt_duration

log = logging.getLogger("play")

# chat_id -> (tracks, video) from the last /search, used by the pick callbacks
SEARCH_CACHE: dict[int, tuple[list[Track], bool]] = {}


# ------------------------------------------------------------------ cards
def now_playing_text(track: Track, lang: str = "en") -> str:
    from services.i18n import t

    title = esc(track.title)
    name = f'<a href="{esc(track.url)}">{title}</a>' if track.url.startswith("http") else title
    extra = " • 🎬 Video" if track.video else ""
    who = esc(track.requested_name or "—")
    return (
        f"{ui.em('play', '▶️')} <b>{t(lang, 'now_playing')}</b>\n{name}\n"
        f"⏱ {fmt_duration(track.duration)} • 👤 {who}{extra}"
    )


def queued_text(track: Track, pos: int, more: int, lang: str = "en") -> str:
    from services.i18n import t

    extra = f"\n➕ +{more} more tracks queued" if more else ""
    return (
        f"{ui.em('queue', '📋')} <b>{t(lang, 'queued', pos=pos)}</b>\n{esc(track.title)}\n"
        f"⏱ {fmt_duration(track.duration)}{extra}"
    )


def controls_for(chat_id: int, more: bool = False, settings: dict | None = None):
    return nowplaying.controls(chat_id, settings or {}, more)


async def fail_text(ctx_or_lang, chat_id: int) -> str:
    """Failure message; a banned/removed assistant is named (with a tap-to-copy id) so it can be found and unbanned."""
    text = _fail_text(ctx_or_lang, chat_id)
    if player.last_error.get(chat_id) in ("helper_banned", "helper_left"):
        who = await player.helper_who(chat_id)
        if who:
            text += "\n\n" + who
    return text


def _fail_text(ctx_or_lang, chat_id: int) -> str:
    lang = ctx_or_lang.lang if isinstance(ctx_or_lang, Ctx) else ctx_or_lang
    from services.i18n import t

    reason = player.last_error.get(chat_id)
    key = {"no_vc": "no_vc", "blocked": "yt_blocked", "js": "yt_js", "unavailable": "unavailable", "frozen": "helper_frozen", "helper_banned": "helper_banned", "helper_left": "helper_left"}.get(reason, "play_failed")
    return t(lang, key)


# ------------------------------------------------------------------ hooks used by the player
async def _on_now_playing(chat_id: int, track: Track):
    settings = await groups_db.get_settings(chat_id)
    await nowplaying.post(chat_id, track, settings)
    if track.queued_mid:  # the "queued #02" card is obsolete once the song plays
        mid, track.queued_mid = track.queued_mid, 0
        await ui.delete(chat_id, mid)
    try:
        from database import history

        await history.record(chat_id, track.requested_by, track.requested_name, track.title, track.url, track.duration)
    except Exception:
        log.debug("history write failed", exc_info=True)
    bits = []
    src = nowplaying.source_line(track)
    if src:
        bits.append(f"source <b>{esc(src)}</b>")
    bits.append(f"cover <b>{esc(nowplaying.cover_source(track))}</b>")
    if track.duration:
        bits.append(fmt_duration(track.duration))
    if track.took:
        bits.append(f"started in {track.took:.1f}s")
    if track.requested_name:
        bits.append(f"by {esc(track.requested_name)}")
    extra = (" · " + " · ".join(bits)) if bits else ""
    await logchat.event(f"▶️ <b>{esc(track.title)}</b>{extra}\n📍 {await logchat.where(chat_id)}")


async def _on_notice(chat_id: int, key: str):
    settings = await groups_db.get_settings(chat_id)
    from services.i18n import t

    if key.startswith("skip_failed:"):
        return await ui.send(chat_id, f"⚠️ Couldn't play <b>{esc(key.split(':', 1)[1])}</b>, skipping.")
    if settings["silent"] and key != "idle_stopped":
        return
    await ui.send(chat_id, t(settings["language"], key))


PROGRESS: dict[int, int] = {}  # chat -> the "searching…" message of a /play that is still loading


async def _on_status(chat_id: int, key: str):
    if key == "clear":
        return await nowplaying.drop(chat_id)
    if await nowplaying.show_status(chat_id, key):
        return
    mid = PROGRESS.get(chat_id)
    if mid:
        await ui.edit(chat_id, mid, nowplaying.status_text(key), None)


async def _on_state(chat_id: int):
    await nowplaying.refresh(chat_id)


async def _on_ended(chat_id: int):
    card = nowplaying.cards.get(chat_id)
    final = f"⏹ <b>Playback ended</b>\n{esc(card.track.title)}" if card else None
    await nowplaying.stop_live(chat_id, final=final)


player.hooks["state"] = _on_state
player.hooks["ended"] = _on_ended
player.hooks["now_playing"] = _on_now_playing
player.hooks["notice"] = _on_notice
player.hooks["status"] = _on_status


# ------------------------------------------------------------------ helpers
def _requester(message: Message) -> tuple[int, str]:
    from utils.permissions import is_anonymous_admin

    if is_anonymous_admin(message):
        return 0, "Anonymous admin"
    if message.from_user:
        return message.from_user.id, message.from_user.first_name or "User"
    return 0, "Anonymous"


def _media_of(reply: Message | None):
    if not reply:
        return None
    if reply.audio or reply.voice or reply.video or reply.video_note:
        return reply.audio or reply.voice or reply.video or reply.video_note
    doc = reply.document
    if doc and (doc.mime_type or "").startswith(("audio/", "video/")):
        return doc
    return None


async def _telegram_track(client: Client, reply: Message, video: bool) -> Track | str:
    media = _media_of(reply)
    size_mb = (getattr(media, "file_size", 0) or 0) / 2**20
    if size_mb > config.MAX_TG_FILE_MB:
        return f"❌ That file is {size_mb:.0f} MB; the limit is {config.MAX_TG_FILE_MB} MB."
    tg_dir = os.path.join(config.CACHE_DIR, "tg")  # kept apart: these can't be re-downloaded like YouTube songs
    os.makedirs(tg_dir, exist_ok=True)
    path = await client.download_media(reply, file_name=tg_dir + "/")
    if not path:
        return "❌ Couldn't download that file."
    title = getattr(media, "title", None) or getattr(media, "file_name", None) or "Telegram file"
    is_video = bool(reply.video or reply.video_note or (getattr(media, "mime_type", "") or "").startswith("video/"))
    return Track(title=title, url="", duration=int(getattr(media, "duration", 0) or 0), source="file",
                 stream_url=path, video=video and is_video)


async def _mix_tracks(query: str) -> list[Track]:
    seeds = await music_search.resolve_many(query, 1)
    if not seeds:
        return []
    seed = seeds[0]
    if seed.source == "query":  # link from a platform we can't stream: turn it into a real track first
        real = await music_search.materialize(seed)
        seed = real or seed
    related = await music_search.related(seed, max(config.MIX_SIZE - 1, 1))
    return [seed] + related


def too_long(track: Track, user_id: int) -> bool:
    """Same limit for audio and video; the owner is exempt."""
    return bool(track.duration) and track.duration > config.MAX_TRACK_MINUTES * 60 and user_id != config.OWNER_ID


def limit_text() -> str:
    m = config.MAX_TRACK_MINUTES
    return f"{m // 60}h {m % 60}m" if m >= 60 and m % 60 else (f"{m // 60}h" if m >= 60 else f"{m} min")


def _without_duplicates(chat_id: int, tracks: list[Track]) -> list[Track]:
    """Drop songs that are already playing or waiting (same link, or the same song under another upload).
    A playlist with a few repeats still loads; only a request that adds nothing new is refused."""
    from utils.versions import same_song, song_key

    seen_urls, seen_keys = set(), []
    for t in [queue_manager.current(chat_id), *queue_manager.upcoming(chat_id)]:
        if t:
            seen_urls.add(t.url)
            seen_keys.append(song_key(t.title))
    out = []
    for t in tracks:
        k = song_key(t.title)
        if t.url in seen_urls or any(same_song(k, x) for x in seen_keys):
            continue
        out.append(t)
        seen_urls.add(t.url)
        seen_keys.append(k)
    return out


async def enqueue_tracks(chat_id: int, tracks: list[Track], user_id: int, user_name: str, *,
                         video: bool = False, force: bool = False) -> tuple[str, int, int]:
    """Returns (status, position, extra_tracks_queued). status "toolong" = nothing was allowed by the length limit."""
    allowed = [t for t in tracks if not too_long(t, user_id)]
    if not allowed:
        return "toolong", 0, 0
    tracks = allowed
    if not force:
        fresh = _without_duplicates(chat_id, tracks)
        if not fresh:
            return "duplicate", 0, 0
        tracks = fresh
    for t in tracks:
        t.requested_by, t.requested_name = user_id, user_name
        t.video = video or t.video
    if force:
        status, pos = await player.play_now(chat_id, tracks)
        return status, pos, max(len(tracks) - 1, 0) if status != "error" else 0
    status, pos = await player.play_or_queue(chat_id, tracks[0])
    extra = 0
    if status in ("playing", "queued"):
        for t in tracks[1:]:
            if queue_manager.add(chat_id, t) is None:
                break
            extra += 1
    return status, pos, extra


async def _finish(message: Message, ctx: Ctx, progress: int | None, status: str, pos: int, extra: int,
                  first: Track):
    chat_id = message.chat.id
    if status == "error":
        text = await fail_text(ctx, chat_id)
        return await _edit_or_send(message, progress, text)
    if status == "full":
        return await _edit_or_send(message, progress, ctx.t("queue_full"))
    if status == "duplicate":
        return await _edit_or_send(message, progress, f"♻️ <b>{esc(first.title)}</b> is already playing or in the "
                                                      "queue. Use /fplay to play it right now anyway.")
    if status == "toolong":
        return await _edit_or_send(message, progress, f"⏱ That one is too long. The limit is <b>{limit_text()}</b> "
                                                      "per song or video.")
    if status == "playing":
        if progress:
            await ui.delete(chat_id, progress)
        await nowplaying.post(chat_id, queue_manager.current(chat_id) or first, ctx.settings)
        if extra:
            await ui.send(chat_id, f"➕ +{extra} more tracks queued")
    else:
        await _send_queued(message, progress, first, pos, extra, ctx)
    await logchat.event(f"🎵 <b>{esc(first.title)}</b> requested in {await logchat.where(chat_id)}")


def starts_in(chat_id: int, pos: int) -> int:
    """Seconds until the track at queue position `pos` (1 = next) begins."""
    from services import player as _p

    cur = queue_manager.current(chat_id)
    left = max((cur.duration or 0) - _p.position(chat_id), 0) if cur else 0
    ahead = queue_manager.upcoming(chat_id)[: max(pos - 1, 0)]
    return left + sum(t.duration or 0 for t in ahead)


LIST_FROM = 3          # queued #02 and #03 get the single-song card, #04 and later the full line-up card
_list_cards: dict[int, int] = {}  # chat -> message id of the latest line-up card (replaced by the next one)


async def _send_queued(message, progress, first, pos, extra, ctx):
    from services import cardimg
    from services.ui import b

    chat_id = message.chat.id
    wait = starts_in(chat_id, pos)
    eta = f"{wait // 60}M {wait % 60:02d}S" if wait else "SOON"
    in_line = len(queue_manager.upcoming(chat_id))
    text = (f"<blockquote>{ui.em('queue', '📋')} <b>ǫᴜᴇᴜᴇᴅ #{pos + 1:02d}</b> · {in_line} ɪɴ ʟɪɴᴇ</blockquote>\n"
            f"<blockquote expandable><b>TRACK:</b> {esc(first.title)}\n<b>DURATION:</b> {fmt_duration(first.duration)}\n"
            f"<b>STARTS IN:</b> {eta}\n<b>REQUESTED BY:</b> {esc(first.requested_name or '—')}"
            + (f"\n<b>+{extra} MORE QUEUED</b>" if extra else "") + "</blockquote>")
    rows = [[b("▶️ Play Now", f"qnow:{pos}", style="success", emoji="play"),
             b("⏭ Skip", "ctl:skip", style="primary", emoji="skip")],
            [b("✖️ Close", "close", style="danger", emoji="close")]]
    img = None
    if pos + 1 > LIST_FROM:  # 3rd queued song on: show the whole line-up (who asked what) instead of one song
        from handlers import queue as queue_handler

        img = await queue_handler.list_card(chat_id)
        if img:
            old = _list_cards.pop(chat_id, None)
            if old:
                await ui.delete(chat_id, old)
    if not img:
        cover = await covers.for_track(first)
        img = await cardimg.render(cardimg.render_queue, cover, first.title, first.requested_name or "—", pos + 1,
                                   in_line, eta, None if cover else await cardimg.fetch(config.WELCOME_IMAGE))
    mid = await ui.send(chat_id, text, rows, photo_bytes=img) if img else None
    if mid:
        first.queued_mid = mid
        if pos + 1 > LIST_FROM:
            _list_cards[chat_id] = mid
        if progress:
            await ui.delete(chat_id, progress)
        return
    await _edit_or_send(message, progress, text, rows)


async def _edit_or_send(message: Message, progress: int | None, text: str, rows=None):
    if progress:
        await ui.edit(message.chat.id, progress, text, rows)
    else:
        await ui.reply(message, text, rows)


# ------------------------------------------------------------------ the play family
async def do_play(client: Client, message: Message, ctx: Ctx, *, video=False, force=False, mix=False):
    chat_id = message.chat.id
    if video and not config.ENABLE_VPLAY:
        return await ui.reply(message, "🎬 Video playback is turned off on this bot.")
    if not await can_play(client, message, ctx.settings):
        return await ui.reply(message, ctx.t("play_restricted"))

    reply = message.reply_to_message
    media = _media_of(reply)
    query = "" if media and len(message.command) == 1 else query_of(message)
    if not query and not media:
        return await ui.reply(message, ctx.t("usage_play"))

    if message.from_user and message.from_user.id != config.OWNER_ID and not await permissions.message_is_privileged(client, message):
        wait = ratelimit.wait_time(("play", chat_id, message.from_user.id), config.PLAY_LIMIT, config.PLAY_WINDOW)
        if wait:
            return await ui.reply(message, f"⏳ Slow down — try again in {wait}s.")
        if queue_manager.count_by(chat_id, message.from_user.id) >= config.MAX_PER_USER_QUEUE:
            return await ui.reply(message, f"📋 You already have {config.MAX_PER_USER_QUEUE} songs waiting. "
                                           "Let some play first.")

    await groups_db.add_group(chat_id, message.chat.title or "", groups_db.kind_of(message.chat))
    progress = await ui.reply(message, ctx.t("searching"))

    try:
        await _play_body(client, message, ctx, progress, media, query, reply, video=video, force=force, mix=mix)
    except asyncio.TimeoutError:
        log.warning("play timed out in %s for %r", chat_id, query)
        await _edit_or_send(message, progress, "⏱ That took too long (the music source is not answering). Try again, "
                                               "or ask the owner to check /diag.")
    except Exception:
        log.exception("play failed in %s for %r", chat_id, query)
        await _edit_or_send(message, progress, ctx.t("play_failed"))


async def _play_body(client, message, ctx, progress, media, query, reply, *, video, force, mix):
    chat_id = message.chat.id
    t0 = time.monotonic()
    joining = asyncio.ensure_future(asyncio.wait_for(player.ensure_assistant(chat_id), 30))  # while we search
    try:
        return await _play_search(client, message, ctx, progress, media, query, reply, joining, t0,
                                  video=video, force=force, mix=mix)
    finally:
        if not joining.done():
            joining.cancel()


async def _play_search(client, message, ctx, progress, media, query, reply, joining, t0, *, video, force, mix):
    chat_id = message.chat.id
    if media and not query:
        got = await _telegram_track(client, reply, video)
        if isinstance(got, str):
            return await _edit_or_send(message, progress, got)
        tracks = [got]
    elif mix:
        tracks = await asyncio.wait_for(_mix_tracks(query), config.SEARCH_TIMEOUT)
    else:
        kw = {"allow_saavn": False} if (video and config.SAAVN_FIRST) else {}  # a video request must come from YouTube
        tracks = await asyncio.wait_for(music_search.resolve_many(query, config.MAX_PLAYLIST_IMPORT, **kw),
                                        config.SEARCH_TIMEOUT)
    if not tracks:
        joining.cancel()
        return await _edit_or_send(message, progress, ctx.t("not_found"))
    t_search = time.monotonic() - t0
    if not force and queue_manager.current(chat_id) is None and not too_long(tracks[0], _requester(message)[0]):
        # nothing is playing: start fetching the audio now, while the assistant is still joining the voice chat
        from services import audio_provider, cardimg
        asyncio.ensure_future(audio_provider.prefetch(tracks[0]))
        asyncio.ensure_future(covers.for_track(tracks[0]))  # cover is ready when the card is drawn
    if ctx.settings.get("play_mode") == "approval":
        from handlers.features import ask_approval
        from utils.permissions import message_is_privileged

        if not await message_is_privileged(client, message):  # members' requests wait for an admin's tap
            joining.cancel()
            uid, name = _requester(message)
            return await ask_approval(message, progress, tracks, uid, name, video=video, force=force)
    err = await joining
    if err:
        return await _edit_or_send(message, progress, err_html(err))

    uid, name = _requester(message)
    if progress:
        PROGRESS[chat_id] = progress
        await ui.edit(chat_id, progress, nowplaying.status_text("downloading"), None)
    try:
        status, pos, extra = await asyncio.wait_for(
            enqueue_tracks(chat_id, tracks, uid, name, video=video, force=force), config.SEARCH_TIMEOUT * 2)
    finally:
        PROGRESS.pop(chat_id, None)
    log.info("play timing in %s: search+join %.1fs, source+start %.1fs", chat_id, t_search,
             time.monotonic() - t0 - t_search)
    await _finish(message, ctx, progress, status, pos, extra, tracks[0])


def _register(names, **kw):
    @Client.on_message(filters.command(with_silent(names)) & filters.group)
    @group_cmd
    async def handler(client, message, ctx):
        await do_play(client, message, ctx, **kw)

    return handler


play_cmd = _register(guards.PLAY)
vplay_cmd = _register(guards.VPLAY, video=True)
fplay_cmd = _register(guards.FPLAY, force=True)
fvplay_cmd = _register(guards.FVPLAY, video=True, force=True)
mix_cmd = _register(guards.MIX, mix=True)


@Client.on_message(filters.command(with_silent(guards.SEARCH)) & filters.group)
@group_cmd
async def search_cmd(client, message, ctx):
    if not await can_play(client, message, ctx.settings):
        return await ui.reply(message, ctx.t("play_restricted"))
    query = query_of(message)
    if not query:
        return await ui.reply(message, "Usage: <code>/search song name</code>")
    tracks = await music_search.search(query, 5)
    if not tracks:
        return await ui.reply(message, ctx.t("not_found"))
    SEARCH_CACHE[message.chat.id] = (tracks, False)
    await ui.reply(message, "🔎 <b>Pick a track:</b>", search_results(tracks))


@Client.on_message(filters.command(["play", "vplay", "mix", "search"]) & filters.private)
async def play_private(client, message):
    await ui.reply(message, "Add me to a group and use /play there. 🎵")
