"""Voice chat playback via py-tgcalls (runs on the assistant account)."""
import asyncio
import logging
import time
from dataclasses import dataclass

from pytgcalls import filters
from pytgcalls.types import MediaStream

import config
from database import groups as groups_db
from services import alerts, audio_provider, queue_manager
from services.models import Track

log = logging.getLogger("player")

_bot = None
_assistant = None  # helper #1 (kept for older call sites)
_calls = None
_assistant_id: int | None = None


@dataclass(eq=False)
class Helper:
    """One assistant account (a Telegram user logged in with a session string) and its voice-call engine."""
    client: object
    calls: object
    index: int
    id: int | None = None
    username: str = ""
    name: str = ""
    source: str = "env"  # env | db
    db_id: int | None = None
    platform: str = "android"  # which API app (android | ios) this account's session belongs to
    proxy: str | None = None  # the Telegram proxy this account always connects through
    healthy: bool = True  # False while its Telegram connection is dead (watchdog)
    fails: int = 0
    last_error: str = ""
    frozen_until: float = 0.0  # Telegram froze/restricted this account: don't use it until then


_helpers: list[Helper] = []
_assign: dict[int, Helper] = {}  # chat -> the helper that plays there (one helper can serve many chats at once)

manual_paused: set[int] = set()  # paused by a person
auto_paused: set[int] = set()  # paused because nobody is listening
muted: set[int] = set()
_clock: dict[int, dict] = {}  # playback position tracking
_source: dict[int, str] = {}  # what ffmpeg is currently reading (for seek/restart)
_joined: set[int] = set()
_verified_at: dict[int, float] = {}
last_error: dict[int, str] = {}

# UI hooks, set by handlers: async fn(chat_id, ...) -> None
hooks = {"now_playing": None, "notice": None, "state": None, "ended": None}


def setup(bot, assistant, calls):
    """Register the bot and helper #1. More helpers join later through add_helper()."""
    global _bot, _assistant, _calls
    _bot, _assistant, _calls = bot, assistant, calls
    _helpers.clear()
    _assign.clear()
    if assistant is not None:  # helper #1 from .env is optional: accounts can be logged in from the bot's DM instead
        add_helper(assistant, calls)


def add_helper(client, calls, source: str = "env", db_id: int | None = None) -> Helper:
    helper = Helper(client=client, calls=calls, index=len(_helpers) + 1, source=source, db_id=db_id)
    _helpers.append(helper)
    _wire(calls)
    return helper


def helpers() -> list[Helper]:
    return list(_helpers)


def remove_helper(helper: Helper):
    _helpers.remove(helper)
    for chat in [c for c, h in _assign.items() if h is helper]:
        _assign.pop(chat, None)
        _joined.discard(chat)
    for n, h in enumerate(_helpers, 1):
        h.index = n


NO_HELPER_TEXT = ("No assistant account is set up yet. The bot owner can add one in a private chat with me: "
                  "/owner → 🤖 Helpers → 📱 Add by phone number.")


def usable(h: Helper) -> bool:
    return h.healthy and time.time() >= h.frozen_until


def helper_for(chat_id: int) -> Helper:
    h = _assign.get(chat_id)
    if h is not None and usable(h):
        return h
    alive = [x for x in _helpers if usable(x)]
    pool = alive or ([h] if h else _helpers)
    if not pool:
        raise RuntimeError(NO_HELPER_TEXT)
    return pool[0]


FREEZE_HOURS = 6


def is_frozen_error(e: Exception) -> bool:
    text = f"{type(e).__name__} {e}".upper()
    return "FROZEN_METHOD_INVALID" in text or "FROZEN_PARTICIPANT_MISSING" in text or "FROZEN_ACCOUNT" in text


_NO_VC_WORDS = ("NOACTIVEGROUPCALL", "NO ACTIVE", "GROUPCALL_INVALID", "GROUPCALLNOTFOUND", "GROUP_CALL_INVALID",
                "GROUPCALL_FORBIDDEN", "NO_GROUPCALL", "VOICE CHAT NOT", "CALL NOT FOUND", "NOT STARTED", "NO VOICE CHAT",
                "NO GROUP CALL", "GROUPCALL_NOT")


def is_no_vc_error(e: Exception) -> bool:
    """py-tgcalls reports "no voice chat is running" under different names/messages depending on its version."""
    text = f"{type(e).__name__} {e}".upper()
    return any(w in text for w in _NO_VC_WORDS)


async def vc_is_off(chat_id: int) -> bool:
    """Ask Telegram whether the group has no voice chat running (False when it can't tell)."""
    try:
        from pyrogram.raw import functions, types

        client = helper_for(chat_id).client
        peer = await client.resolve_peer(chat_id)
        if isinstance(peer, types.InputPeerChannel):
            full = await client.invoke(functions.channels.GetFullChannel(channel=peer))
        elif isinstance(peer, types.InputPeerChat):
            full = await client.invoke(functions.messages.GetFullChat(chat_id=peer.chat_id))
        else:
            return False
        return getattr(full.full_chat, "call", None) is None
    except Exception:  # noqa: BLE001
        return False


def mark_frozen(h: Helper):
    """Telegram restricts some accounts (FROZEN_METHOD_INVALID): they can't join voice chats. Stop using it for a while."""
    first = time.time() >= h.frozen_until
    h.frozen_until = time.time() + FREEZE_HOURS * 3600
    h.last_error = "frozen by Telegram"
    for chat in [c for c, x in _assign.items() if x is h]:
        _assign.pop(chat, None)
        _joined.discard(chat)
    if first:
        from services import alerts

        alerts.fire(f"🧊 <b>Assistant #{h.index}</b> (<code>{h.username or h.id}</code>) is <b>frozen/restricted by Telegram</b> "
                    "(FROZEN_METHOD_INVALID) — it can't join voice chats. Its groups were moved to another assistant. "
                    "Open that account in the Telegram app and check for a notice (appeal at telegram.org/support or "
                    "@SpamBot), or replace it with a new helper.", f"frozen{h.index}", 6 * 3600)


def tag(me) -> str:
    """How to name an assistant in messages: @username, or a profile link when the account has no username."""
    if getattr(me, "username", None):
        return "@" + me.username
    name = " ".join(x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x) or "assistant"
    return f'<a href="tg://user?id={me.id}">{name}</a>'


_saved_assign: dict[str, int] = {}


async def restore_assignments():
    """After a restart, bring back 'this group is served by that helper' so counts and choices survive."""
    import json

    from database import credentials as cred

    try:
        saved = json.loads(await cred.get_kv("helper_assign") or "{}")
    except Exception:  # noqa: BLE001
        return 0
    by_id = {h.id: h for h in _helpers if h.id}
    n = 0
    for chat, hid in saved.items():
        h = by_id.get(hid)
        if h is not None and int(chat) not in _assign:
            _assign[int(chat)] = h
            n += 1
    _saved_assign.update(saved)
    return n


async def assignment_saver():
    import json

    from database import credentials as cred

    while True:
        await asyncio.sleep(30)
        try:
            snap = {str(c): h.id for c, h in _assign.items() if h.id}
            if snap != _saved_assign:
                await cred.set_kv("helper_assign", json.dumps(snap))
                _saved_assign.clear()
                _saved_assign.update(snap)
        except Exception as e:  # noqa: BLE001
            log.info("could not save helper assignments: %s", type(e).__name__)


def _load(helper: Helper) -> int:
    return sum(1 for h in _assign.values() if h is helper)


async def _on_stream_end(update):
    chat_id = update.chat_id
    # Switching tracks with calls.play() makes the library report the OLD stream as ended.
    # Without this guard that stray event skips the new song too ("skip not working").
    if chat_id in _switching or time.monotonic() - _started_at.get(chat_id, 0) < END_GRACE:
        log.info("ignoring stray stream_end in %s", chat_id)
        return
    cur = queue_manager.current(chat_id)
    if cur is None:
        return
    if await _ended_too_early(chat_id, cur, update):
        return
    await play_next(chat_id)


_early: dict[int, tuple[str, int]] = {}  # chat -> (track url, restarts already tried)
EARLY_SLACK = 15  # seconds: an end this far before the song's length is a dropped stream, not the end of the song


async def _ended_too_early(chat_id: int, track: Track, update) -> bool:
    """A "stream ended" signal also comes from a network hiccup or a hiccup of ffmpeg. Skipping on it made songs jump
    to the next one after 10-20 seconds. If the song is clearly not finished, carry on from where it stopped instead."""
    dur = track.duration or 0
    if not dur or dur < 40 or queue_manager.loop_mode(chat_id) == "track":
        return False
    pos = position(chat_id)
    if dur - pos <= max(EARLY_SLACK, dur * 0.08):
        return False  # a real ending (our clock is only approximate, hence the slack)
    if chat_id in manual_paused or chat_id in auto_paused:
        return False
    url, tried = _early.get(chat_id, ("", 0))
    if url != track.url:
        tried = 0
    if tried >= 2:
        log.warning("stream ended again at %ss of %ss in %s: giving up on %s", pos, dur, chat_id, track.title)
        _early.pop(chat_id, None)
        return False
    _early[chat_id] = (track.url, tried + 1)
    log.warning("stream ended early at %ss of %ss in %s (%s): resuming instead of skipping (try %s)",
                pos, dur, chat_id, track.title, tried + 1)
    try:
        return await restart_current(chat_id)
    except Exception:  # noqa: BLE001
        return False


def _register(calls, handler):
    """Register an update handler without relying on py-tgcalls filter objects (their API changed in 3.x and
    `filters.stream_end` raised "object stream_end can't be used in 'await' expression", so track ends were lost).
    The handler gets every update and picks its own kind by class name."""
    try:
        deco = calls.on_update()
    except TypeError:
        deco = calls.on_update(None)
    deco(handler)


def _wire(calls):
    async def _on_update(_, update):
        try:
            kind = type(update).__name__
            if "ended" in kind.lower() and hasattr(update, "chat_id"):
                await _on_stream_end(update)
            elif "participant" in kind.lower() and hasattr(update, "chat_id"):
                from services import vc_alerts

                await vc_alerts.on_event(update)
            elif kind == "ChatUpdate":
                from pytgcalls.types import ChatUpdate

                st = ChatUpdate.Status
                closed = st.CLOSED_VOICE_CHAT | st.KICKED | st.LEFT_GROUP
                if update.status & closed:
                    log.info("call closed in %s", update.chat_id)
                    _reset(update.chat_id)
                    queue_manager.clear(update.chat_id)
        except Exception:
            log.exception("update handler")

    _register(calls, _on_update)


async def _notice(chat_id: int, text: str):
    fn = hooks.get("notice")
    if fn:
        try:
            await fn(chat_id, text)
        except Exception:
            log.exception("notice hook")


def _fire(name: str, chat_id: int):
    """Run a UI hook in the background (card refresh / card end); never breaks playback."""
    fn = hooks.get(name)
    if not fn:
        return
    try:
        asyncio.get_running_loop().create_task(_safe(fn, chat_id))
    except RuntimeError:
        pass


async def _safe(fn, chat_id: int):
    try:
        await fn(chat_id)
    except Exception:
        log.exception("ui hook")


END_GRACE = 4.0  # seconds after a stream starts during which "stream ended" is ignored
_switching: set[int] = set()
_started_at: dict[int, float] = {}
_locks: dict[int, asyncio.Lock] = {}
_ALIASES = {
    "pause": ("pause", "pause_stream"),
    "resume": ("resume", "resume_stream"),
    "mute": ("mute", "mute_stream"),
    "unmute": ("unmute", "unmute_stream"),
    "leave": ("leave_call", "leave_group_call", "leave"),
    "volume": ("change_volume_call", "change_volume"),
}


def _lock(chat_id: int) -> asyncio.Lock:
    if len(_locks) > 500:  # forget idle chats' locks
        for k in [k for k, v in _locks.items() if not v.locked() and k != chat_id]:
            _locks.pop(k, None)
    return _locks.setdefault(chat_id, asyncio.Lock())


async def _call(chat_id: int, action: str, *args) -> bool:
    """Call a py-tgcalls method by any of its known names; log (never hide) failures."""
    calls = helper_for(chat_id).calls
    last = None
    for name in _ALIASES[action]:
        fn = getattr(calls, name, None)
        if fn is None:
            continue
        try:
            await fn(chat_id, *args)
            return True
        except Exception as e:
            last = e
            log.warning("%s(%s) failed in %s: %s: %s", name, args, chat_id, type(e).__name__, e)
            break
    if last is None:
        log.error("no py-tgcalls method for %s", action)
    errors.append((time.time(), chat_id, action, repr(last)))
    del errors[:-30]
    return False


errors: list[tuple[float, int, str, str]] = []


def _reset(chat_id: int):
    _fire("ended", chat_id)
    from services import sleep

    sleep.cancel(chat_id)
    _gapless_cancel(chat_id)
    manual_paused.discard(chat_id)
    auto_paused.discard(chat_id)
    muted.discard(chat_id)
    _verified_at.pop(chat_id, None)
    _clock.pop(chat_id, None)
    _source.pop(chat_id, None)


# ------------------------------------------------------------------ assistant presence
async def helper_me(helper: Helper):
    me = await helper.client.get_me()
    helper.id, helper.username = me.id, me.username or ""
    helper.name = " ".join(x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x)
    return me


async def assistant_info(helper: Helper | None = None):
    """Profile of a helper account (helper #1 by default)."""
    global _assistant_id
    if helper is None and not _helpers:
        raise RuntimeError(NO_HELPER_TEXT)
    helper = helper or _helpers[0]
    me = await helper_me(helper)
    if helper is _helpers[0]:
        _assistant_id = me.id
    return me


async def banned_helpers(chat_id: int) -> list[Helper]:
    out = []
    for h in list(_helpers):
        try:
            if await _member_state(chat_id, h) == "banned":
                out.append(h)
        except Exception:
            pass
    return out


def _helper_line(h: Helper) -> str:
    from html import escape

    bits = [f"Helper #{h.index}"]
    if h.name:
        bits.append(f"<b>{escape(h.name)}</b>")
    if h.username:
        bits.append(f"@{escape(h.username)}")
    return " · ".join(bits) + (f"\n🆔 ID: <code>{h.id}</code>" if h.id else "")


async def helper_who(chat_id: int) -> str:
    """HTML naming every assistant that is banned in this chat (else the assigned one), with tap-to-copy ids."""
    try:
        for h in _helpers:
            if h.id is None:
                await helper_me(h)
        bad = await banned_helpers(chat_id)
        if not bad:
            h = _assign.get(chat_id) or helper_for(chat_id)
            bad = [h]
    except Exception:
        return ""
    head = "Banned here:"
    return head + "\n" + "\n".join(_helper_line(h) for h in bad)


async def assistant_id(chat_id: int | None = None) -> int:
    if not _helpers:
        raise RuntimeError(NO_HELPER_TEXT)
    helper = helper_for(chat_id) if chat_id is not None else _helpers[0]
    if helper.id is None:
        await helper_me(helper)
    return helper.id  # type: ignore[return-value]


async def _member_state(chat_id: int, helper: Helper) -> str:
    """'member' | 'banned' | 'none'"""
    if helper.id is None:
        await helper_me(helper)
    try:
        member = await _bot.get_chat_member(chat_id, helper.id)
    except Exception:
        return "none"
    status = str(getattr(member, "status", "")).lower()
    if "banned" in status:
        return "banned"
    return "none" if "left" in status else "member"


async def _choose_helper(chat_id: int) -> Helper:
    """A helper already in the group, else the least busy one that isn't banned there."""
    ordered = sorted(_helpers, key=lambda h: (not usable(h), _load(h), h.index))
    if len(ordered) == 1:
        return ordered[0]
    states = {h: await _member_state(chat_id, h) for h in ordered}
    for h in ordered:
        if states[h] == "member":
            return h
    # A helper that is banned here must be unbanned first: never quietly play with another account instead.
    banned = sorted((h for h in ordered if states[h] == "banned"), key=lambda h: h.index)
    if banned:
        return banned[0]
    return ordered[0]


async def ensure_assistant(chat_id: int) -> str | None:
    """Make sure a helper account is in the group. Returns an error text or None."""
    if not _helpers:
        return NO_HELPER_TEXT
    if chat_id in _joined and chat_id in _assign:
        return None
    if chat_id not in _assign:
        _assign[chat_id] = await _choose_helper(chat_id)
        _joined.discard(chat_id)
    helper = _assign[chat_id]
    if chat_id in _joined:
        return None
    me = await assistant_info(helper)
    state = await _member_state(chat_id, helper)
    if state == "banned":
        try:  # a bot with the "ban users" right can lift the ban itself
            await _bot.unban_chat_member(chat_id, helper.id)
            state = "none"
            log.info("unbanned the assistant in %s", chat_id)
        except Exception:
            _assign.pop(chat_id, None)  # not playing here yet: don't count it as load, ask again next time
            return (f"🚫 The assistant is <b>banned</b> in this group. Open the group's "
                    "<b>Administrators → Removed users</b> list and unban it (or give me the \"ban users\" "
                    "right and I'll do it), then try again.\n\n" + await helper_who(chat_id))
    if state == "member":
        _joined.add(chat_id)
        return None
    if not config.AUTO_JOIN_ASSISTANT:
        return f"Add the assistant account {tag(me)} to this group first."
    try:
        chat = await _bot.get_chat(chat_id)
        target = chat.username or await _bot.export_chat_invite_link(chat_id)
    except Exception as e:
        log.info("could not get an invite link: %s", type(e).__name__)
        return (f"🔗 The assistant {tag(me)} isn't in this group yet and I can't invite it. Make me an admin with "
                f"the <b>Invite users</b> right, or add {tag(me)} to the group yourself, then try again.")
    try:
        await helper.client.join_chat(target)
        _joined.add(chat_id)
        return None
    except Exception as e:
        name = type(e).__name__
        log.info("assistant auto-join failed: %s", name)
        if name == "UserAlreadyParticipant":
            _joined.add(chat_id)
            return None
        if name == "InviteRequestSent":
            # the group approves new members: with the "invite users" right the bot can approve the request itself
            try:
                await _bot.approve_chat_join_request(chat_id, me.id)
                _joined.add(chat_id)
                log.info("approved the assistant's join request in %s", chat_id)
                await asyncio.sleep(1.5)
                return None
            except Exception as e2:
                log.info("could not approve the join request: %s", type(e2).__name__)
            return (
                f"⏳ This group needs admin approval for new members. I sent a join request for {tag(me)}: "
                "approve it under the group's join requests (or give me the \"invite users\" admin right and I'll approve it myself), then try again."
            )
        if name in ("UserBannedInChannel", "UserRestricted"):
            alerts.fire(f"🚫 <b>Assistant #{helper.index}</b> ({tag(me)}) is limited by Telegram and can't join "
                        "groups. Check it with @SpamBot.", f"helper_limited{helper.index}", 6 * 3600)
            return (f"🚫 The assistant {tag(me)} is limited by Telegram right now and can't join groups. "
                    "The owner has been told; please try again later.")
        if name == "ChannelsTooMuch":
            alerts.fire(f"⚠️ <b>Assistant #{helper.index}</b> ({tag(me)}) is in the maximum number of groups "
                        "(Telegram limit). Add another helper or run /leaveall.", f"helper_full{helper.index}", 6 * 3600)
            return (f"⚠️ The assistant {tag(me)} has reached Telegram's limit of joined groups. "
                    "The owner has been told.")
        if name in ("InviteHashExpired", "InviteHashInvalid"):
            return "🔗 The group's invite link is no longer valid. Create a new invite link and try again."
        if name == "UserKicked":
            return (f"🚫 The assistant {tag(me)} was removed from this group. Unban it in the group's "
                    "removed-users list, then try again.")
        if is_frozen_error(e):
            mark_frozen(helper)
            return (f"🧊 The assistant {tag(me)} is <b>frozen by Telegram</b> and can't join. "
                    "Its groups move to another assistant; replace or appeal this account.")
        if name in ("AuthKeyUnregistered", "SessionRevoked", "SessionExpired", "UserDeactivated", "UserDeactivatedBan"):
            helper.healthy = False
            alerts.fire(f"❌ <b>Assistant #{helper.index}</b> ({tag(me)}) lost its login ({name}). Remove it in "
                        "/owner → 🤖 Helpers and add it again.", f"helper_dead{helper.index}", 6 * 3600)
            return (f"❌ The assistant {tag(me)} lost its Telegram login ({name}). The owner has been told.")
        if name == "FloodWait":
            return "⏳ Telegram asked the assistant to wait a little. Please try again in a minute."
        return (
            f"I couldn't add the assistant automatically ({esc_name(name)}). Add {tag(me)} to this group "
            "(or make me an admin with the invite-users right) and try again."
        )


def esc_name(name: str) -> str:
    return "".join(ch for ch in name if ch.isalnum() or ch == "_")


async def vc_is_on(chat_id: int) -> bool | None:
    """Is a voice chat running in the group? None when I can't tell."""
    try:
        from pyrogram import raw

        peer = await _bot.resolve_peer(chat_id)
        if isinstance(peer, raw.types.InputPeerChannel):
            full = (await _bot.invoke(raw.functions.channels.GetFullChannel(channel=peer))).full_chat
        else:
            full = (await _bot.invoke(raw.functions.messages.GetFullChat(chat_id=peer.chat_id))).full_chat
        return bool(getattr(full, "call", None))
    except Exception:
        return None


# ------------------------------------------------------------------ position tracking
def position(chat_id: int) -> int:
    c = _clock.get(chat_id)
    if not c:
        return 0
    pos = c["base"] + ((time.monotonic() - c["t0"]) if c["t0"] else 0)
    return int(pos)


def _clock_start(chat_id: int, base: float = 0):
    _clock[chat_id] = {"base": base, "t0": time.monotonic()}


def _clock_pause(chat_id: int):
    c = _clock.get(chat_id)
    if c and c["t0"]:
        c["base"] += time.monotonic() - c["t0"]
        c["t0"] = None


def _clock_resume(chat_id: int):
    c = _clock.get(chat_id)
    if c and not c["t0"]:
        c["t0"] = time.monotonic()


# ------------------------------------------------------------------ streaming
def _ffmpeg_input_args(src: str, seek: int) -> str:
    """Options placed before the input: reconnect on network hiccups (stuttering/cut-off audio) and optional seek."""
    parts = []
    if src.startswith(("http://", "https://")):
        parts.append("-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5")
        parts.append("-user_agent Mozilla/5.0")
    if seek:
        parts.append(f"-ss {int(seek)}")
    elif config.START_SKIP_MS > 0:
        # skip the first few milliseconds: some files start with a decoder warm-up click/distortion
        parts.append(f"-ss {config.START_SKIP_MS / 1000:.3f}")
    return " ".join(parts)


def _media(src: str, video: bool, seek: int = 0):
    kwargs = {}
    extra = _ffmpeg_input_args(src, seek)
    if extra:
        kwargs["ffmpeg_parameters"] = extra
    flags = getattr(MediaStream, "Flags", None)
    if flags is not None and not video:
        kwargs["video_flags"] = flags.IGNORE
    try:  # clean, full-band audio instead of the low default quality
        from pytgcalls.types import AudioQuality

        kwargs["audio_parameters"] = getattr(AudioQuality, config.AUDIO_QUALITY.upper(), AudioQuality.HIGH)
    except Exception:
        pass
    if video:
        try:
            from pytgcalls.types import VideoQuality

            kwargs["video_parameters"] = VideoQuality.SD_480p
        except Exception:
            pass
    return MediaStream(src, **kwargs)


async def _log_fail(chat_id: int, track: Track, reason: str):
    try:
        from html import escape

        from services import logchat

        await logchat.event(f"❌ Couldn't play <b>{escape(track.title)}</b> in {await logchat.where(chat_id)} — "
                            f"<code>{escape(reason[:160])}</code>")
    except Exception:
        pass


async def _start_stream(chat_id: int, track: Track, seek: int = 0, status: bool = True) -> bool:
    started = time.monotonic()
    ok = await _start_stream_inner(chat_id, track, seek, status)
    if ok:
        track.took = time.monotonic() - started
    else:
        asyncio.create_task(_log_fail(chat_id, track, last_error.get(chat_id) or "unknown"))
    return ok


async def _start_stream_inner(chat_id: int, track: Track, seek: int = 0, status: bool = True) -> bool:
    async def _progress(pct, speed, eta):
        await _status(chat_id, f"dl:{pct}:{int(speed or 0)}:{int(eta or 0)}")

    fresh = chat_id not in _source  # first song of a session: the only time a stale call can bite
    token = audio_provider.progress_cb.set(_progress if status else None)
    try:
        src = await audio_provider.get_source(track)
    finally:
        audio_provider.progress_cb.reset(token)
    if not src:
        last_error[chat_id] = track.error or "source"
        return False
    if track.thumbnail:  # warm the card picture while the voice chat connects
        asyncio.create_task(_warm_cover(track.thumbnail))
    starting = asyncio.ensure_future(_status(chat_id, "starting")) if status else None  # runs while we connect
    _switching.add(chat_id)
    try:
        try:
            try:
                t_play = time.monotonic()
                await helper_for(chat_id).calls.play(chat_id, _media(src, track.video, seek))
                if not fresh:  # switching songs inside a running call: this is the gap the listener hears
                    _play_latency.append(time.monotonic() - t_play)
                    del _play_latency[:-8]
            except Exception as first:
                if not is_frozen_error(first):
                    raise
                bad = helper_for(chat_id)
                mark_frozen(bad)
                _assign.pop(chat_id, None)
                _joined.discard(chat_id)
                if not any(usable(x) for x in _helpers):
                    last_error[chat_id] = "frozen"
                    raise
                await helper_for(chat_id).calls.play(chat_id, _media(src, track.video, seek))  # another assistant
        except Exception as e:
            name = type(e).__name__
            last_error[chat_id] = "frozen" if is_frozen_error(e) else "no_vc" if is_no_vc_error(e) else "play"
            if last_error[chat_id] == "play" and await vc_is_off(chat_id):
                last_error[chat_id] = "no_vc"  # whatever the library called it: the group simply has no voice chat on
            if last_error[chat_id] == "play":  # was the assistant removed or banned while it was playing?
                try:
                    state = await _member_state(chat_id, helper_for(chat_id))
                except Exception:
                    state = "member"
                if state != "member":
                    _joined.discard(chat_id)
                    _assign.pop(chat_id, None)  # next /play picks a helper that is in the group / not banned
                    last_error[chat_id] = "helper_banned" if state == "banned" else "helper_left"
            log.warning("play failed in %s: %s: %s", chat_id, name, e)
            errors.append((time.time(), chat_id, "play", repr(e)))
            del errors[:-30]
            return False
        _started_at[chat_id] = time.monotonic()
    finally:
        if starting:
            try:
                await starting  # a late edit would overwrite the live card, so finish it before returning
            except Exception:
                pass
        # keep ignoring events for a moment: the old stream's "ended" arrives late
        asyncio.get_running_loop().call_later(1.5, _switching.discard, chat_id)
    _source[chat_id] = src
    manual_paused.discard(chat_id)
    auto_paused.discard(chat_id)
    muted.discard(chat_id)
    _clock_start(chat_id, seek)
    if fresh and time.monotonic() - _verified_at.get(chat_id, 0) > 300:
        asyncio.get_running_loop().create_task(_verify_in_call(chat_id, track, src, seek))
    settings = await groups_db.get_settings(chat_id)
    if settings["volume"] != 100:
        await _call(chat_id, "volume", settings["volume"])
    ahead = queue_manager.upcoming(chat_id)
    if config.GAPLESS and track.via == "Song vault" and not track.video and (track.duration or 0) > 30:
        _gapless_arm(chat_id, track)
    for nxt in ahead[:2]:  # the next two songs get ready while this one plays: the hand-over is instant
        asyncio.get_running_loop().create_task(audio_provider.prefetch(nxt))
    if not ahead and not track.video:  # nothing queued: autoplay chooses the next song NOW, so it is ready before this one ends
        asyncio.get_running_loop().create_task(_autoplay_ahead(chat_id, track))
    return True


async def _autoplay_ahead(chat_id: int, track: Track):
    try:
        await asyncio.sleep(10)  # let this song start cleanly first
        cur = queue_manager.current(chat_id)
        if cur is None or cur.url != track.url or queue_manager.upcoming(chat_id):
            return
        if not (await groups_db.get_settings(chat_id)).get("autoplay"):
            return
        from services import autoplay

        budget = min(config.AI_WAIT, max(0, (track.duration or 0) - position(chat_id) - 45))  # never wait into the last seconds
        picks = await autoplay.pick(chat_id, track, ai_wait=budget)
        cur = queue_manager.current(chat_id)
        if cur is None or cur.url != track.url or queue_manager.upcoming(chat_id):
            return  # the queue changed meanwhile: leave it alone
        for t in picks:
            queue_manager.add(chat_id, t)
        for nxt in queue_manager.upcoming(chat_id)[:2]:
            asyncio.get_running_loop().create_task(audio_provider.prefetch(nxt))
    except Exception:  # noqa: BLE001
        log.debug("autoplay-ahead failed", exc_info=True)


GAPLESS_LEAD = 0.9  # seconds before the end: the next song is started so that it begins as the soft ending finishes
_gapless: dict[int, asyncio.Task] = {}
_play_latency: list[float] = []  # how long the last song switches took (seconds)


def gapless_lead() -> float:
    """Start the next song this long before the end: the time a switch really takes on this machine (+ a small margin),
    so the new song's soft start lines up with the old song's soft ending."""
    if not _play_latency:
        return GAPLESS_LEAD
    typical = sorted(_play_latency)[len(_play_latency) // 2]
    return max(0.4, min(2.5, typical + 0.2))


def _gapless_cancel(chat_id: int):
    t = _gapless.pop(chat_id, None)
    if t and not t.done() and t is not asyncio.current_task():
        t.cancel()


def _gapless_arm(chat_id: int, track: Track):
    """Songs from the vault carry a soft ending and a soft start. Starting the next one just before the end means the fade-out
    flows straight into the next fade-in instead of ending in silence. (A dip-and-rise hand-over, not an overlapping crossfade.)"""
    _gapless_cancel(chat_id)
    _gapless[chat_id] = asyncio.ensure_future(_gapless_watch(chat_id, track))


async def _gapless_watch(chat_id: int, track: Track):
    try:
        while True:
            if queue_manager.current(chat_id) is not track:
                return
            if chat_id in manual_paused or chat_id in auto_paused:
                await asyncio.sleep(2)
                continue
            remaining = track.duration - position(chat_id)
            lead = gapless_lead()
            if remaining <= lead + 0.15:
                break
            await asyncio.sleep(max(0.15, min(remaining - lead, 2.0)))  # short naps: a seek is noticed quickly
        ahead = queue_manager.upcoming(chat_id)
        if queue_manager.loop_mode(chat_id) != "off" or not ahead:
            return  # looping, or nothing lined up yet: the normal end-of-song handling takes over
        if not audio_provider.is_warm(ahead[0]):
            return  # the next song is not downloaded yet: an early start would cut this one short for nothing
        _gapless.pop(chat_id, None)
        await play_next(chat_id, skipped=False, announce=True, quick=True)
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        log.info("gapless hand-over failed", exc_info=True)


async def _verify_in_call(chat_id: int, track: Track, src: str, seek: int):
    """After a start: is the assistant really listed in the voice chat? When a call was ended and a new one started, the
    library can believe it is still connected and "play" into nothing — the bot shows playing but nobody hears it.
    If the assistant never appears, leave and join again."""
    try:
        me = await assistant_id(chat_id)
        for delay in (2.5, 3, 4):
            await asyncio.sleep(delay)
            if queue_manager.current(chat_id) is not track:
                return  # song changed meanwhile; the next start verifies again
            try:
                parts = await participants(chat_id)
            except Exception:
                return  # can't read the list: unknown, never guess
            if not parts:
                return  # an empty list proves nothing (not loaded yet) — never restart a song on that
            if any(getattr(p, "user_id", None) == me for p in parts):
                _verified_at[chat_id] = time.monotonic()
                return
        log.warning("assistant not found in the voice chat of %s although playing — rejoining", chat_id)
        _switching.add(chat_id)
        try:
            await _call(chat_id, "leave")
            await asyncio.sleep(1)
            await helper_for(chat_id).calls.play(chat_id, _media(src, track.video, seek))
            _started_at[chat_id] = time.monotonic()
            _clock_start(chat_id, seek)
            _verified_at[chat_id] = time.monotonic()
        finally:
            asyncio.get_running_loop().call_later(2, _switching.discard, chat_id)
    except Exception as e:
        log.warning("voice chat check failed in %s: %s", chat_id, e)


async def play_or_queue(chat_id: int, track: Track) -> tuple[str, int]:
    """Returns ('playing'|'queued'|'full'|'error', position)."""
    if queue_manager.current(chat_id) is None:
        queue_manager.add(chat_id, track)
        nxt = queue_manager.next_track(chat_id)
        if not await _start_stream(chat_id, nxt):
            queue_manager.clear(chat_id)
            return "error", 0
        return "playing", 0
    pos = queue_manager.add(chat_id, track)
    if pos is not None and pos <= 1:  # next in line: fetch its audio now so it starts instantly
        asyncio.get_running_loop().create_task(audio_provider.prefetch(track))
    return ("full", 0) if pos is None else ("queued", pos)


async def play_now(chat_id: int, tracks: list[Track]) -> tuple[str, int]:
    """Play immediately, ahead of the queue (the /fplay family)."""
    for t in reversed(tracks):
        queue_manager.add_front(chat_id, t)
    if queue_manager.current(chat_id) is None:
        nxt = queue_manager.next_track(chat_id)
        if not await _start_stream(chat_id, nxt):
            queue_manager.clear(chat_id)
            return "error", 0
        return "playing", 0
    nxt = await play_next(chat_id, skipped=True, announce=False)
    return ("playing", 0) if nxt else ("error", 0)


async def play_next(chat_id: int, skipped: bool = False, announce: bool = True, quick: bool = False) -> Track | None:
    async with _lock(chat_id):
        return await _play_next(chat_id, skipped, announce, quick)


async def _warm_cover(url: str):
    try:
        from services import cardimg

        await cardimg.fetch(url)
    except Exception:
        pass


async def _status(chat_id: int, key: str):
    fn = hooks.get("status")
    if fn:
        try:
            await fn(chat_id, key)
        except Exception:
            log.exception("status hook")


async def _play_next(chat_id: int, skipped: bool, announce: bool, quick: bool = False) -> Track | None:
    last = queue_manager.current(chat_id)
    if last and not last.video and config.SMART_DJ_ENABLED:  # how much of it was heard decides what a skip means
        try:
            from services import smartdj

            frac = min(1.0, position(chat_id) / last.duration) if last.duration else 1.0
            asyncio.ensure_future(smartdj.on_track_end(chat_id, last, skipped, frac))
        except Exception:  # noqa: BLE001
            pass
    queue_manager.finish_current(chat_id, skipped)
    tried_autoplay = False
    while True:
        nxt = queue_manager.next_track(chat_id)
        if nxt is None:
            settings = await groups_db.get_settings(chat_id)
            if settings["autoplay"] and last and not last.video and not tried_autoplay:  # autoplay is audio-only
                tried_autoplay = True
                from services import autoplay

                for t in await autoplay.pick(chat_id, last):
                    queue_manager.add(chat_id, t)
                if queue_manager.upcoming(chat_id):
                    continue
            await leave(chat_id)
            if announce:
                await _notice(chat_id, "queue_finished")
            return None
        if not queue_manager.is_autoplay(nxt):
            # somebody chose this song: suggestions picked for an older song (maybe another language) are stale.
            # When the queue runs out, autoplay will pick again, based on THIS song.
            queue_manager.drop_autoplay(chat_id)
        if announce and not quick:  # the gapless hand-over has no time for a "downloading" edit: the next song is ready
            await _status(chat_id, "downloading")
        if await _start_stream(chat_id, nxt, status=announce and not quick):
            fn = hooks.get("now_playing")
            if announce and fn:
                try:
                    await fn(chat_id, nxt)
                except Exception:
                    log.exception("now_playing hook")
            return nxt
        if announce:
            await _status(chat_id, "clear")
        await _notice(chat_id, f"skip_failed:{nxt.title}")


async def restart_current(chat_id: int) -> bool:
    """Re-open the current track at its last known position (call dropped)."""
    track = queue_manager.current(chat_id)
    if not track:
        return False
    return await _start_stream(chat_id, track, seek=position(chat_id))


async def leave(chat_id: int):
    _switching.add(chat_id)
    try:
        await _call(chat_id, "leave")
    finally:
        _started_at.pop(chat_id, None)
        asyncio.get_running_loop().call_later(2, _switching.discard, chat_id)
    _reset(chat_id)


async def stop(chat_id: int):
    queue_manager.clear(chat_id)
    await leave(chat_id)


async def pause(chat_id: int) -> bool:
    if not await _call(chat_id, "pause"):
        return False
    manual_paused.add(chat_id)
    _clock_pause(chat_id)
    _fire("state", chat_id)
    return True


async def resume(chat_id: int) -> bool:
    if not await _call(chat_id, "resume"):
        return False
    manual_paused.discard(chat_id)
    auto_paused.discard(chat_id)
    _clock_resume(chat_id)
    _fire("state", chat_id)
    return True


async def auto_pause(chat_id: int) -> bool:
    if chat_id in manual_paused or chat_id in auto_paused:
        return False
    if not await _call(chat_id, "pause"):
        return False
    auto_paused.add(chat_id)
    _clock_pause(chat_id)
    _fire("state", chat_id)
    return True


async def auto_resume(chat_id: int) -> bool:
    """Resume after listeners came back — never overrides a manual pause."""
    if chat_id not in auto_paused or chat_id in manual_paused:
        return False
    if not await _call(chat_id, "resume"):
        return False
    auto_paused.discard(chat_id)
    _clock_resume(chat_id)
    _fire("state", chat_id)
    return True


async def skip(chat_id: int, announce: bool = True) -> Track | None:
    return await play_next(chat_id, skipped=True, announce=announce)


async def seek(chat_id: int, delta: int) -> int | None:
    """Jump `delta` seconds (negative = back). Returns the new position, or None if not possible."""
    track = queue_manager.current(chat_id)
    src = _source.get(chat_id)
    if not track or not src or not track.duration:
        return None
    target = max(0, position(chat_id) + delta)
    if target >= track.duration - 1:
        return None
    _switching.add(chat_id)
    try:
        await helper_for(chat_id).calls.play(chat_id, _media(src, track.video, target))
        _started_at[chat_id] = time.monotonic()
    except Exception:
        log.exception("seek failed")
        return None
    finally:
        asyncio.get_running_loop().call_later(1.5, _switching.discard, chat_id)
    was_paused = chat_id in manual_paused or chat_id in auto_paused
    _clock_start(chat_id, target)
    if was_paused:
        if await _call(chat_id, "pause"):
            _clock_pause(chat_id)
    _fire("state", chat_id)
    return target


async def mute(chat_id: int) -> bool:
    ok = await _call(chat_id, "mute")
    if ok:
        muted.add(chat_id)
    return ok


async def unmute(chat_id: int) -> bool:
    ok = await _call(chat_id, "unmute")
    if ok:
        muted.discard(chat_id)
    return ok


async def set_volume(chat_id: int, volume: int) -> bool:
    return await _call(chat_id, "volume", volume)


def sources_in_use() -> set[str]:
    return set(_source.values())


async def participants(chat_id: int):
    return await helper_for(chat_id).calls.get_participants(chat_id)
