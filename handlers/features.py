"""Newer extras: /sleep (sleep timer)."""
from pyrogram import Client, filters

import os
import config
from database import credentials as cred
from handlers.extras import duration_text, parse_delay
from services import botapi, queue_manager, searchapi, sleep, ui, vault
from utils.guards import group_cmd
from utils.permissions import can_control, is_owner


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
import re  # noqa: E402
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
        tracks = await asyncio.wait_for(music_search.search(random.choice(queries), 12, allow_keys=False), 25)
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


# ------------------------------------------------------------------ taste
@Client.on_message(filters.command(["taste", "vibe"]) & filters.group)
@group_cmd
async def taste_cmd(client, message, ctx):
    from services import taste

    prof = await taste.for_chat(message.chat.id)
    if not prof:
        return await ui.reply(message, f"🎯 <b>Group taste</b>\nNot enough history yet — I learn from the songs people request "
                                       f"here (about {taste.MIN_PLAYS} so far needed). Keep playing and I'll start matching "
                                       "autoplay to your vibe!")
    top = "\n".join(f"{i}. {esc(t)}" for i, (t, _, _, _) in enumerate(prof.songs[:5], 1))
    on = ctx.settings.get("taste_autoplay", True)
    await ui.reply(message, "🎯 <b>This group's taste</b>\n\n" + "\n".join(taste.describe(prof)) +
                   f"\n\n🔥 <b>Most played</b>\n{top}\n\n♾ Autoplay follows this taste: <b>{'on' if on else 'off'}</b> "
                   "(admins: /settings → Taste autoplay)")


@Client.on_message(filters.command(["mytaste"]))
async def mytaste_cmd(client, message):
    from services import taste

    if not message.from_user:
        return
    prof = await taste.for_user(message.from_user.id)
    if not prof:
        return await ui.reply(message, "🎯 No taste yet — request a few songs with /play in a group and I'll learn what you like.")
    top = "\n".join(f"{i}. {esc(t)}" for i, (t, _, _, _) in enumerate(prof.songs[:5], 1))
    await ui.reply(message, f"🎯 <b>{esc(message.from_user.first_name)}'s taste</b>\n\n" + "\n".join(taste.describe(prof)) +
                   f"\n\n🔥 <b>Most played</b>\n{top}\n\n<i>When your song ends and autoplay is on, I also mix in songs you like.</i>")


@Client.on_message(filters.command(["vault"]) & filters.private)
async def vault_cmd(client, message):
    """Owner only. /vault  |  /vault set <channel id>  |  /vault on|off  |  /vault test"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    args = message.command[1:]
    if args[:1] == ["set"] and len(args) == 2 and args[1].lstrip("-").isdigit():
        config.VAULT_CHAT_ID = int(args[1])
        await cred.set_kv("vault_chat", args[1])
        return await message.reply_text("✅ Vault channel saved. Make the bot an admin there, then send /vault test and /vault on.")
    if args[:1] == ["clean"]:
        import re as _re

        from database import vault as _vdb
        from services import vault_filler as _vf

        rows = await _vdb.all_titles()
        bad = [(k, t, a) for k, t, a in rows if _vf._JUNK.search(f"{t} {a}") or _re.search(r"\b50\b", t) or len(t.strip()) < 2]
        if args[1:2] == ["yes"]:
            await _vdb.forget_many([k for k, _, _ in bad])
            return await message.reply_text(f"🧹 Removed {len(bad)} junk records from the vault list (the posts in the channel are untouched).")
        sample = "\n".join(f"• {t[:40]} — {a[:24]}" for _, t, a in bad[:12])
        return await message.reply_text(f"🧹 Found {len(bad)} of {len(rows)} stored songs that look like junk (podcasts, prayers, 'UP 50' style titles).\n"
                                        f"{sample}\n\n/vault clean yes — remove them from the list so they are never played or searched.")
    if args[:1] == ["fill"]:
        sub = args[1:]
        if sub[:1] in (["on"], ["off"]):
            config.VAULT_FILL = sub[0] == "on"
            await cred.set_kv("vf_on", "1" if config.VAULT_FILL else "0")
        elif len(sub) == 2 and sub[0] == "workers" and sub[1].isdigit():
            config.VAULT_FILL_WORKERS = max(1, min(int(sub[1]), 3))
            await cred.set_kv("vf_workers", str(config.VAULT_FILL_WORKERS))
        elif len(sub) == 2 and sub[0] == "window":
            w = sub[1].lower()
            if w == "always" or re.fullmatch(r"\d{1,2}-\d{1,2}", w):
                config.VAULT_FILL_WINDOW = w
                await cred.set_kv("vf_window", w)
        elif len(sub) == 2 and sub[0] == "pace" and sub[1].replace(".", "", 1).isdigit():
            config.VAULT_FILL_PACE = max(2.0, min(float(sub[1]), 120.0))
            await cred.set_kv("vf_pace", str(config.VAULT_FILL_PACE))
        elif len(sub) == 2 and sub[0] == "cap" and sub[1].isdigit():
            config.VAULT_FILL_CAP = max(10, min(int(sub[1]), 5000))
            await cred.set_kv("vf_cap", str(config.VAULT_FILL_CAP))
        return await message.reply_text("🎵 " + __import__("services.vault_filler", fromlist=["x"]).describe() +
                                        "\n\n/vault clean · /vault fill on|off · /vault fill workers 1-3 · /vault fill cap <songs per day>\n/vault fill window 1-4 (Indian hours) | always · /vault fill pace <seconds between songs>")
    if args[:1] == ["gapless"] and args[1:2] in (["on"], ["off"]):
        config.GAPLESS = args[1] == "on"
        return await message.reply_text(f"〰️ Gapless hand-over: {'ON' if config.GAPLESS else 'OFF'} (until the next restart; set GAPLESS=0 in the environment to keep it off)")
    if args[:1] == ["search"] and args[1:2] in (["on"], ["off"]):
        config.VAULT_SEARCH = args[1] == "on"
        await cred.set_kv("vault_search", "1" if config.VAULT_SEARCH else "0")
        return await message.reply_text(f"🔎 Vault-first search: {'ON' if config.VAULT_SEARCH else 'OFF'}")
    if args[:1] in (["on"], ["off"]):
        if args[0] == "on" and not config.VAULT_CHAT_ID:
            return await message.reply_text("Set the channel first: /vault set -100xxxxxxxxxx")
        config.VAULT_ENABLED = args[0] == "on"
        await cred.set_kv("vault_on", "1" if config.VAULT_ENABLED else "0")
    elif args[:1] == ["test"]:
        try:
            m = await botapi.call("sendMessage", chat_id=config.VAULT_CHAT_ID, text="✅ Song vault test: the bot can post here.")
            await botapi.call("deleteMessage", chat_id=config.VAULT_CHAT_ID, message_id=m["message_id"])
            return await message.reply_text("✅ The bot can post in the vault channel.")
        except Exception as e:  # noqa: BLE001
            return await message.reply_text(f"❌ Can't post there: {e}\nMake the bot an admin of the channel.")
    await message.reply_text("🎵 Song vault\n" + await vault.describe() +
                             "\n\n/vault set <channel id> · /vault on|off · /vault test · /vault fill on|off")


@Client.on_message(filters.command(["apicookies"]) & filters.private)
async def apicookies_cmd(client, message):
    """Owner only. /apicookies [slot]: copy the bot's saved YouTube cookie accounts (all, or one slot) to the YouTube API."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import ytapi

    a = message.command[1:]
    slots = [int(a[0])] if a and a[0].isdigit() else [1, 2, 3, 4, 5]
    lines = []
    for slot in slots:
        name = "youtube" if slot == 1 else f"youtube:{slot}"
        text = await cred.get_cookies(name)
        if not text:
            if len(slots) == 1:
                lines.append(f"❌ No YouTube cookies saved in slot #{slot}. See /cookies.")
            continue
        lines.append(await ytapi.upload_cookies(text, slot) + f" (your youtube #{slot})")
    if not lines:
        lines = ["❌ No YouTube cookie accounts saved. See /cookies."]
    await message.reply_text("\n".join(lines) + "\n\nThe API now uses a different account for each request. /apicookies copies all of them, /apicookies &lt;slot&gt; just one.")


async def _share_nodes():
    """Workers use the same YouTube API / AaruAPI nodes (through Redis) when Redis is set up."""
    from services import bulk, rstore

    if rstore.enabled():
        try:
            await bulk.push_nodes()
        except Exception:  # noqa: BLE001
            pass


@Client.on_message(filters.command(["apinodes", "apinode"]) & filters.private)
async def apinodes_cmd(client, message):
    """Owner only. Extra servers running our YouTube API (each has its own IP address, so YouTube blocks them separately).
    /apinodes · /apinodes add <name> <url> <key> [admin-token] · /apinodes remove <name> · /apinodes test"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    import json
    from services import ytapi

    a = message.command[1:]
    if a[:1] == ["add"] and len(a) >= 4:
        name, url, key = a[1], a[2], a[3]
        admin = a[4] if len(a) > 4 else ""
        if not url.startswith("http"):
            return await message.reply_text("❌ The address must start with http:// or https://")
        ytapi.EXTRA[:] = [e for e in ytapi.EXTRA if e.get("name") != name]
        ytapi.EXTRA.append({"name": name, "url": url.rstrip("/"), "key": key, "admin": admin})
        await cred.set_kv("ytapi_nodes", json.dumps(ytapi.EXTRA))
        await _share_nodes()
        try:
            await message.delete()  # it holds the key
        except Exception:  # noqa: BLE001
            pass
        return await message.reply_text(f"✅ Node “{name}” saved (I deleted your message with the key).\n" + await ytapi.test())
    if a[:1] == ["remove"] and len(a) >= 2:
        before = len(ytapi.EXTRA)
        ytapi.EXTRA[:] = [e for e in ytapi.EXTRA if e.get("name") != a[1]]
        await cred.set_kv("ytapi_nodes", json.dumps(ytapi.EXTRA))
        await _share_nodes()
        return await message.reply_text("🗑 Removed." if len(ytapi.EXTRA) < before else "❌ No node with that name.")
    if a[:1] == ["test"]:
        return await message.reply_text(await ytapi.test())
    ns = ytapi.nodes()
    lines = [f"• {n.name} — {n.url} · {'⏸ resting' if n.resting() else '✅ ready'} · {n.ok} good answers" for n in ns] or ["(none yet)"]
    await message.reply_text("🌐 <b>YouTube API nodes</b> (asked in turn; a failing one is skipped)\n" + "\n".join(lines) +
                             "\n\n/apinodes add &lt;name&gt; &lt;url&gt; &lt;key&gt; [admin-token]\n/apinodes remove &lt;name&gt;\n/apinodes test")


@Client.on_message(filters.command(["aaru"]) & filters.private)
async def aaru_cmd(client, message):
    """Owner only: AaruAPI servers (your Rust download API). /aaru add <name> <url> <key> · /aaru remove <name> · /aaru test"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import aaru, bulk, rstore

    a = message.command[1:]
    if a[:1] == ["add"] and len(a) >= 4:
        name, url, key = a[1], a[2], a[3]
        if not url.startswith("http"):
            return await message.reply_text("❌ The address must start with http:// or https://")
        aaru.EXTRA[:] = [e for e in aaru.EXTRA if e.get("name") != name]
        aaru.EXTRA.append({"name": name, "url": url.rstrip("/"), "key": key})
        await cred.set_kv("aaru_nodes", aaru.dump_extra())
        if rstore.enabled():
            try:
                await bulk.push_nodes()
            except Exception:  # noqa: BLE001
                pass
        try:
            await message.delete()  # it holds the key
        except Exception:  # noqa: BLE001
            pass
        return await message.reply_text(f"✅ AaruAPI “{name}” saved (I deleted your message with the key; every worker gets it within 2 minutes).\n" + await aaru.test())
    if a[:1] == ["remove"] and len(a) >= 2:
        before = len(aaru.EXTRA)
        aaru.EXTRA[:] = [e for e in aaru.EXTRA if e.get("name") != a[1]]
        await cred.set_kv("aaru_nodes", aaru.dump_extra())
        if rstore.enabled():
            try:
                await bulk.push_nodes()
            except Exception:  # noqa: BLE001
                pass
        return await message.reply_text("🗑 Removed." if len(aaru.EXTRA) < before else "❌ No AaruAPI with that name.")
    if a[:1] == ["test"]:
        return await message.reply_text(await aaru.test())
    await message.reply_text("🚀 <b>AaruAPI</b> (asked first for a song that is not in the vault; a failing one is skipped)\n" + aaru.describe() +
                             "\n\n/aaru add &lt;name&gt; &lt;url&gt; &lt;key&gt;\n/aaru remove &lt;name&gt;\n/aaru test")


@Client.on_message(filters.command(["ai"]))
async def ai_cmd(client, message):
    """Owner only: the local AI that polishes autoplay. /ai · /ai on · /ai off"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import localai, rstore

    if not rstore.enabled():
        return await message.reply_text("❌ The AI needs the shared Redis (REDIS_URL).")
    a = [x.lower() for x in message.command[1:]]
    if a[:1] in (["on"], ["off"]):
        await rstore.cfg_set("ai", "1" if a[0] == "on" else "0")
    worker = await rstore.call("GET", localai.ALIVE)
    st = await rstore.call("HGETALL", localai.STAT) or []
    st = {rstore.s(st[i]): rstore.s(st[i + 1]) for i in range(0, len(st) - 1, 2)}
    sw = await rstore.cfg_get("ai", "1")
    await ui.reply(
        message,
        "🤖 <b>Local AI for autoplay</b>\n"
        f"Switch: {'on' if sw != '0' else 'OFF'}\n"
        f"Worker: {('✅ ' + rstore.s(worker)) if worker else '❌ none answering (set OLLAMA_URL in .env.worker on the VPS with Ollama)'}\n"
        f"Used: {st.get('used', 0)} · unclear answers: {st.get('unclear', 0)} · too slow: {st.get('timeout', 0)}\n\n"
        "/ai on · /ai off")


@Client.on_message(filters.command(["bulk"]))
async def bulk_cmd(client, message):
    """Owner only: the 2,000,000-song catalogue. /bulk · on|off · crawl on|off · pace <s> · seed · redis"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import bulk, rstore

    if not rstore.enabled():
        return await message.reply_text("❌ Redis is not set up: put REDIS_URL=redis://:password@host:6379/0 in .env (main bot and every worker) and restart. "
                                        "Guide: docker-compose.redis.yml")
    a = [x.lower() for x in message.command[1:]]
    try:
        if a[:1] in (["on"], ["off"]):
            await rstore.cfg_set("on", "1" if a[0] == "on" else "0")
        elif a[:1] == ["crawl"] and a[1:2] in (["on"], ["off"]):
            await rstore.cfg_set("crawl", "1" if a[1] == "on" else "0")
        elif a[:1] == ["catalog"] and a[1:2] in (["on"], ["off"]):
            await rstore.cfg_set("catalog", "1" if a[1] == "on" else "0")
        elif a[:1] == ["catalog"] and a[1:2] == ["reload"]:
            n = await bulk.load_catalog(force=True)
            return await message.reply_text(f"📚 Indian songs file: {n} new row(s) added to the waiting list.")
        elif a[:1] == ["charts"] and a[1:2] in (["on"], ["off"]):
            await rstore.cfg_set("charts", "1" if a[1] == "on" else "0")
        elif a[:1] == ["charts"] and a[1:2] == ["now"]:
            await rstore.call("DEL", bulk.P + "charts_done")
            return await message.reply_text("📈 All charts will be fetched again now (the crawler machine does it within a minute, then the songs go to the front of the queue).")
        elif a[:1] == ["pace"] and len(a) == 2 and a[1].replace(".", "", 1).isdigit():
            await rstore.cfg_set("pace", str(max(0.0, min(float(a[1]), 120))))
        elif a[:1] == ["clearqueue"]:
            if a[1:2] != ["yes"]:
                return await message.reply_text("This empties ONLY the waiting list of the bulk download (songs queued by the older plan) and forgets those songs so the "
                                                "year sweep can queue the good ones again. Nothing in the vault or in MongoDB is touched.\nSend: /bulk clearqueue yes")
            n = await bulk.clear_queue()
            return await message.reply_text(f"🧹 Removed {n} waiting song(s). The year sweep (2026 → 1990, Hindi first) fills the list again.")
        elif a[:1] == ["seed"]:
            n = await bulk.seed_from_vault()
            return await message.reply_text(f"🌱 Told the workers about {n} songs already in the vault: they will never download them again.")
        elif a[:1] == ["redis"]:
            d = await rstore.diagnostics()
            return await message.reply_text(f"Redis: {'✅' if d.get('ok') else '❌ ' + d.get('error', '')} · ping {d.get('ping_ms', '—')} ms · memory {d.get('memory', '?')} · "
                                            f"connections made {d['connects']} · errors {d['errors']}")
        await message.reply_text(await bulk.report() + "\n\n/bulk on|off · /bulk crawl on|off · /bulk pace <seconds between songs per thread> · /bulk seed · /bulk clearqueue · /bulk charts on|off|now · /bulk catalog on|off|reload")
    except Exception as e:  # noqa: BLE001
        await message.reply_text(f"❌ Redis problem: {type(e).__name__}: {str(e)[:100]}")


_chart_jobs: dict[str, dict] = {}


@Client.on_message(filters.command(["chart", "charts"]))
async def chart_cmd(client, message):
    """Owner only: send a YouTube Charts CSV (charts.youtube.com -> a week -> the download arrow) or a ZIP of several CSVs with the caption
    /chart (or reply to the file with /chart). The songs are queued for the workers in chart order, under the year of the chart week."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    import io
    import zipfile

    from services import bulk, rstore

    holder = message if message.document else (message.reply_to_message if message.reply_to_message and message.reply_to_message.document else None)
    if not rstore.enabled():
        return await message.reply_text("❌ Redis is not set up (REDIS_URL).")
    DONE_FILES = bulk.P + "chart_files"
    holders: list = []
    if holder:
        holders = [holder]
        if getattr(holder, "media_group_id", None):  # several files sent together as one album: take them all
            try:
                holders = [m for m in await client.get_media_group(holder.chat.id, holder.id) if m.document] or [holder]
            except Exception:  # noqa: BLE001
                holders = [holder]
    else:  # plain /chart: every chart file in the recent chat that was not imported yet
        try:
            async for m in client.get_chat_history(message.chat.id, limit=80):
                d = m.document
                if d and (d.file_name or "").lower().endswith((".csv", ".zip")) and not await rstore.call("SISMEMBER", DONE_FILES, d.file_unique_id):
                    holders.append(m)
        except Exception:  # noqa: BLE001
            holders = []
    if not holders:
        st = _chart_jobs.get("last")
        return await message.reply_text(
            "📈 <b>YouTube Charts import</b>\nOpen charts.youtube.com → Top songs → pick a week → press the download arrow. Do that for as many weeks as you like, "
            "send all the CSV files (or a ZIP) to me in this chat, then just send <code>/chart</code>: I take every chart file from the recent chat that I have not imported yet. "
            "(Or use <code>/chart</code> as the caption of the files, or reply to one of them.) The year comes from the file name (…20190912.csv = 2019); "
            "add a year to override: <code>/chart 2019</code>.\nOnly Hindi / Punjabi / Haryanvi / Bhojpuri songs are downloaded.\n" + (f"\nLast import: {st['text']}" if st else ""))
    explicit = int(message.command[1]) if len(message.command) > 1 and message.command[1].isdigit() else 0
    files: list[tuple[str, str]] = []
    seen_text: set[int] = set()
    for h in holders[:40]:
        doc = h.document
        if (doc.file_size or 0) > 20 * 1024 * 1024:
            continue
        buf = await client.download_media(h, in_memory=True)
        data = bytes(buf.getbuffer()) if hasattr(buf, "getbuffer") else bytes(buf)
        if (doc.file_name or "").lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for n in sorted(z.namelist()):
                    if n.lower().endswith(".csv"):
                        files.append((n, z.read(n).decode("utf-8", "replace")))
        else:
            files.append((doc.file_name or "chart.csv", data.decode("utf-8", "replace")))
    plan = []
    for name, text in files:
        if hash(text) in seen_text:  # the same file sent twice
            continue
        seen_text.add(hash(text))
        rows, year = bulk.parse_chart_csv(text), bulk.chart_year(name, explicit)
        if rows and year:
            plan.append((name, year, rows))
    if not plan:
        return await message.reply_text("❌ No chart rows found. I need the CSV from charts.youtube.com (Rank, Track Name, Artist Names … columns) and a year "
                                        "in the file name (e.g. …20190912.csv) or <code>/chart 2019</code>.")
    try:
        for h in holders:
            await rstore.call("SADD", DONE_FILES, h.document.file_unique_id)
    except Exception:  # noqa: BLE001
        pass
    plan.sort(key=lambda x: x[0], reverse=True)
    plan.sort(key=lambda x: -x[1])  # newest year first, and inside a year the newest week first
    status = await message.reply_text(f"📈 {len(plan)} chart(s), {sum(len(p[2]) for p in plan)} rows: looking the songs up (about 1 s each), the workers start downloading as they are queued.")

    async def run():
        total = {"rows": 0, "queued": 0, "known": 0, "unresolved": 0, "skipped": 0}
        try:
            for name, year, rows in plan:
                r = await bulk.import_chart(rows, year)
                for k in total:
                    total[k] += r[k]
                _chart_jobs["last"] = {"text": f"{name} ({year}): {r['queued']} queued · {r['known']} known · {r['unresolved']} not found"}
            text = (f"✅ Charts imported: {total['queued']} songs queued · {total['known']} already known · {total['unresolved']} not found on YouTube Music · "
                    f"{total['skipped']} too short/long or not a clean song.")
        except Exception as e:  # noqa: BLE001
            text = f"❌ Chart import stopped: {type(e).__name__}: {str(e)[:100]}"
        _chart_jobs["last"] = {"text": text}
        try:
            await status.reply_text(text)
        except Exception:  # noqa: BLE001
            pass
    asyncio.create_task(run())


@Client.on_message(filters.command(["vaultjobs"]))
async def vaultjobs_cmd(client, message):
    """Owner only: the playlist songs waiting for the vault worker (second VPS). /vaultjobs retry = try the failed ones again."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import vault_jobs

    if not config.MONGO_URL:
        return await message.reply_text("❌ MongoDB is not configured (MONGO_URL), the worker and this bot share it.")
    try:
        if message.command[1:2] == ["retry"]:
            n = await vault_jobs.retry_failed()
            return await message.reply_text(f"🔁 {n} failed song(s) will be tried again.")
        c = await vault_jobs.counts()
    except Exception as e:  # noqa: BLE001
        return await message.reply_text(f"❌ MongoDB not reachable: {type(e).__name__}")
    await message.reply_text(f"📥 Playlist songs for the vault worker\nWaiting: {c['pending']} · being stored: {c['working']} · "
                             f"stored: {c['done']} · gave up: {c['failed']}\n\nThe second VPS takes them one by one (about one every "
                             f"{int(vault_jobs.PACE)} s). /vaultjobs retry")


@Client.on_message(filters.command(["searchmode"]))
async def searchmode_cmd(client, message):
    """Owner only: /searchmode like (YouTube's first good result, like the other bots) | smart (our own ranking by views etc.)"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    a = [x.lower() for x in message.command[1:]]
    if a[:1] in (["like"], ["smart"]):
        config.SEARCH_LIKE_OTHERS = a[0] == "like"
        await cred.set_kv("search_like", "1" if a[0] == "like" else "0")
        from services import music_search

        music_search._cache.clear()
    now = "like the other bots (YouTube's first good result)" if config.SEARCH_LIKE_OTHERS else "smart (our own ranking)"
    await message.reply_text(f"🔎 Search mode: {now}\n/searchmode like | smart")


@Client.on_message(filters.command(["vaultdel"]))
async def vaultdel_cmd(client, message):
    """Owner only: delete wrong / duplicate songs from the vault.
    /vaultdel <words>        lists matches · /vaultdel <words> yes  deletes ALL listed · /vaultdel <words> dups  keeps the best one, deletes the rest
    /vaultdel key <yt:ID or sv:ID>  deletes exactly one."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    a = message.command[1:]
    if not a:
        return await message.reply_text("/vaultdel <words>  — list the stored songs with these words\n/vaultdel <words> yes — delete all of them\n"
                                        "/vaultdel <words> dups — keep the best one, delete the other copies\n/vaultdel key sv:XXXX — delete one exact song")
    mode = "list"
    if a[-1].lower() in ("yes", "dups"):
        mode, a = a[-1].lower(), a[:-1]
    if a[:1] == ["key"] and len(a) == 2:
        recs = [r for r in [await _vdb_get(a[1])] if r]
        words = [a[1]]
    else:
        words = [w.lower() for w in a]
        recs = await vault.find_songs(words) if words else []
    if not recs:
        return await message.reply_text("Nothing stored with those words.")
    shown = "\n".join(f"{i + 1}. {r['title'][:36]} — {(r.get('artist') or '')[:22]} · {int(r.get('duration') or 0) // 60}:{int(r.get('duration') or 0) % 60:02d} · "
                      f"plays {int(r.get('plays') or 0)} · {r['key']}" for i, r in enumerate(recs[:25]))
    if mode == "list":
        return await message.reply_text(f"{len(recs)} stored:\n{shown}\n\n/vaultdel {' '.join(words)} yes — delete all\n/vaultdel {' '.join(words)} dups — keep #1 only")
    victims = recs if mode == "yes" else recs[1:]
    res = await vault.remove_songs(victims)
    from services import music_search

    music_search._cache.clear()
    await message.reply_text(f"🗑 Deleted {res['songs']} song(s), {res['posts']} channel post(s). "
                             f"{'Kept: ' + recs[0]['title'][:40] if mode == 'dups' else 'Next play searches fresh.'}\n"
                             "Other servers pick up the deletion from MongoDB. Posts older than 48 h can fail to delete: remove those by hand.")


async def _vdb_get(key: str):
    from database import vault as _v

    return await _v.get_local(key)


@Client.on_message(filters.command(["mongostatus"]))
async def mongostatus_cmd(client, message):
    """Owner only: MongoDB health of THIS process (no address or password is ever shown)."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import mongo_backup

    d = await mongo_backup.diagnostics()
    if not d["configured"]:
        return await message.reply_text("MongoDB is not configured (MONGO_URL).")
    ok = "✅ answering" if d.get("ping_ok") else f"❌ {d.get('error', 'not answering')}"
    await message.reply_text(
        f"🍃 MongoDB ({d['role']} process)\n{ok}\nPing {d.get('ping_ms', '—')} ms · read {d.get('read_ms', '—')} ms\n"
        f"Connections this process may open: up to {d['max_pool']} (min {d['min_pool']}, {d['max_connecting']} at a time)\n"
        f"Clients created: {d['clients_created']} (should stay 1) · closed: {d['clients_closed']} · errors: {d['errors']}"
        + (f"\nLast error: {d['last_error']}" if d["last_error"] else ""))


@Client.on_message(filters.command(["queuesize"]))
async def queuesize_cmd(client, message):
    """Owner only: /queuesize <songs in a group's queue> [<songs taken from a playlist link>]  e.g. /queuesize 100 100 (max 500)."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    a = message.command[1:3]
    if a and all(x.isdigit() for x in a):
        config.MAX_QUEUE = max(1, min(500, int(a[0])))
        config.MAX_PLAYLIST_IMPORT = max(1, min(500, int(a[1]) if len(a) > 1 else config.MAX_QUEUE))
        await cred.set_kv("max_queue", str(config.MAX_QUEUE))
        await cred.set_kv("max_import", str(config.MAX_PLAYLIST_IMPORT))
    await message.reply_text(f"📋 Queue: {config.MAX_QUEUE} songs per group · a playlist link adds up to {config.MAX_PLAYLIST_IMPORT}\n"
                             "/queuesize <queue> <playlist>   e.g. /queuesize 100 100   (the vault always gets the whole playlist)")


@Client.on_message(filters.command(["forget"]))
async def forget_cmd(client, message):
    """Owner only: /forget <the words you typed> - the bot searches that request fresh next time (a wrong remembered pick)."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import music_search

    words = " ".join(message.command[1:]).strip()
    if not words:
        return await message.reply_text("/forget &lt;the words you typed&gt; — e.g. /forget mubarika mubarika")
    n = await vault.forget_query(words)
    music_search._cache.clear() if hasattr(music_search, "_cache") else None
    await message.reply_text("🧹 Forgotten. The next play searches it fresh." if n else "ℹ️ I had nothing remembered for those words (the next play searches fresh anyway).")


@Client.on_message(filters.command(["trending"]))
async def trending_cmd(client, message):
    """Owner only: the YouTube Music trending collector (stores song data in MongoDB, posts it to a channel)."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import ytm_trending as yt

    a = [x.lower() for x in message.command[1:]]
    sub = a[0] if a else "status"
    if sub == "start":
        if not config.MONGO_URL:
            return await message.reply_text("❌ MongoDB is not configured (set MONGO_URL in .env).")
        await cred.set_kv("ytm_on", "1")
        yt.Settings.enabled = True
        return await message.reply_text("▶️ Trending collector started." if yt.start() else "ℹ️ It is already running.")
    if sub == "stop":
        await cred.set_kv("ytm_on", "0")
        yt.Settings.enabled = False
        return await message.reply_text("⏹ Trending collector stopped." if await yt.stop() else "ℹ️ It was not running.")
    if sub == "collect":
        if not config.MONGO_URL:
            return await message.reply_text("❌ MongoDB is not configured (set MONGO_URL in .env).")
        wait = await message.reply_text("⏳ One collection cycle…")
        try:
            r = await yt.run_cycle()
        except Exception as e:  # noqa: BLE001
            return await wait.edit_text(f"❌ {type(e).__name__}: {str(e)[:150]}")
        return await wait.edit_text(f"✅ New: {r['new']} · duplicates skipped: {r['duplicates']} · published: {r['published']}"
                                    + (f"\n⚠️ {r['error']}" if r["error"] else ""))
    if sub in ("status", "stats"):
        return await message.reply_text(await yt.describe())
    if sub == "channel" and len(a) > 1 and a[1].lstrip("-").isdigit():
        yt.Settings.channel_id = int(a[1])
        await cred.set_kv("ytm_channel", a[1])
        return await message.reply_text(f"✅ Datasets go to {a[1]} (0 = back to the log chat). The bot must be an admin there.")
    if sub == "set" and len(a) > 2 and a[1] in yt.KV_KEYS and a[2].replace(".", "", 1).isdigit():
        await cred.set_kv(f"ytm_{a[1]}", a[2])
        attr = yt.KV_KEYS[a[1]]
        setattr(yt.Settings, attr, type(getattr(yt.Settings, attr))(float(a[2])))
        return await message.reply_text(f"✅ {a[1]} = {a[2]}")
    if sub == "sweep":
        if a[1:2] == ["reset"]:
            yt.sweep.update(pos=0, fetched=False, buf=[])
            await cred.set_kv("ytm_sweep_pos", "0")
            return await message.reply_text("🔄 History sweep starts again from the newest year.")
        if a[1:2] in (["on"], ["off"]):
            yt.sweep["on"] = a[1] == "on"
            await cred.set_kv("ytm_sweep", "1" if a[1] == "on" else "0")
            return await message.reply_text(f"📚 History sweep (2026 → 1990 + evergreen): {a[1].upper()}")
        return await message.reply_text("/trending sweep on | off | reset")
    if sub == "vault":
        word = a[1] if len(a) > 1 else ""
        modes = {"on": "both", "both": "both", "main": "main", "worker": "worker", "off": "off"}
        if word not in modes:
            return await message.reply_text("/trending vault worker | both | main | off\nworker = only the worker servers save the collected songs "
                                            "(default: the main server just plays for users); both = the main bot helps too; main = only this bot.")
        yt.Settings.vault_save = modes[word] != "off"
        await cred.set_kv("ytm_vault", "1" if yt.Settings.vault_save else "0")
        if not config.MONGO_URL:
            return await message.reply_text("❌ MongoDB is not configured.")
        await (await yt.store()).set_meta(vault_mode=modes[word])
        return await message.reply_text(f"💾 Saving collected songs into the vault: {modes[word].upper()}")
    if sub == "radio":
        arg = a[1] if len(a) > 1 else ""
        if arg == "here" and message.chat.type.name in ("GROUP", "SUPERGROUP"):
            arg = str(message.chat.id)
        if arg == "off":
            arg = "0"
        if not arg.lstrip("-").isdigit():
            return await message.reply_text("/trending radio here (send it inside the group) · /trending radio &lt;group id&gt; · /trending radio off\n"
                                            "Only ONE group plays the trending songs 24/7. The assistant account must be able to join it.")
        yt.Settings.radio_chat = int(arg)
        await cred.set_kv("ytm_radio_chat", arg)
        if int(arg) and not yt.status["running"]:
            await cred.set_kv("ytm_on", "1")
            yt.Settings.enabled = True
            yt.start()
        return await message.reply_text(f"📻 Radio group: {arg}. It now keeps a trending song playing there, every song downloaded from YouTube with yt-dlp, and the bot stores each in the vault as it plays."
                                        if int(arg) else "📻 Radio off.")
    if sub == "probe":  # what YouTube Music really returns (to check the library on this server)
        try:
            from services import music_search

            ex = await asyncio.wait_for(asyncio.to_thread(music_search.ytm_client().get_explore), 25)
            keys = ", ".join(f"{k}({len(v.get('items') or [])})" if isinstance(v, dict) else k for k, v in list(ex.items())[:12])
            return await message.reply_text(f"✅ get_explore works. Sections: {keys}")
        except Exception as e:  # noqa: BLE001
            return await message.reply_text(f"❌ {type(e).__name__}: {str(e)[:200]}")
    await message.reply_text("/trending start | stop | status | stats | collect | probe\n/trending radio here | &lt;group id&gt; | off\n/trending vault on | off\n/trending channel &lt;id&gt; (0 = log chat)\n"
                             "/trending set &lt;interval|songs|requests|timeout|retries|tolerance&gt; &lt;number&gt;")


@Client.on_message(filters.command(["cover"]) & filters.private)
async def cover_cmd(client, message):
    """Owner only. /cover youtube on|off: may YouTube's image server be the LAST resort for a cover."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import covers

    a = [x.lower() for x in message.command[1:]]
    if len(a) == 2 and a[0] == "youtube" and a[1] in ("on", "off"):
        covers.YOUTUBE_LAST_RESORT = a[1] == "on"
        await cred.set_kv("cover_yt", "1" if covers.YOUTUBE_LAST_RESORT else "0")
    try:
        n = len(os.listdir(covers.DIR))
    except OSError:
        n = 0
    await message.reply_text("🖼 Covers are fetched once and saved (" + str(n) + " saved). Order: saved → vault MP3 → JioSaavn → Deezer/iTunes → YouTube.\n"
                             f"YouTube as the last resort: {'✅ ON' if covers.YOUTUBE_LAST_RESORT else '⛔ OFF (no cover then, banner instead)'}\n"
                             "/cover youtube on|off")


@Client.on_message(filters.command(["catalog"]) & filters.private)
async def catalog_cmd(client, message):
    """Owner only. /catalog on|off: the Deezer + iTunes check that picks the famous song for an exact song name."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    from services import catalog

    a = message.command[1:]
    if a[:1] in (["on"], ["off"]):
        catalog.ENABLED = a[0] == "on"
        await cred.set_kv("catalog_on", "1" if catalog.ENABLED else "0")
    await message.reply_text(f"📚 Song catalogs (Deezer + iTunes): {'✅ ON' if catalog.ENABLED else '⛔ OFF'}\n"
                             "They decide which song is meant when you type an exact song name. /catalog on|off · /whysearch <song>")


@Client.on_message(filters.command(["whysearch"]) & filters.private)
async def whysearch_cmd(client, message):
    """Owner only. /whysearch <words>: what every source says for these words, and which song would be played."""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    q = " ".join(message.command[1:]).strip()
    if not q:
        return await message.reply_text("Usage: /whysearch teri meri")
    import asyncio as _a

    from services import catalog, music_search, relevance, saavn

    wait = await message.reply_text("🔎 Asking every source…")
    yt, sv, cat = await _a.gather(music_search._youtube_search(q, 5, config.YT_KEYS_MODE), music_search._saavn_search(q, 4),
                                  catalog.search(q), return_exceptions=True)
    stored = await vault.search(q, 4)
    pick = catalog.canonical(q, cat) if isinstance(cat, list) else None
    L = [f"🔎 {q}"]
    for name, rows in (("YouTube", yt), ("JioSaavn", sv), ("Vault", stored)):
        L.append(f"\n{name}:")
        rows = rows if isinstance(rows, list) else []
        L += [f"  {i + 1}. {t.title[:60]}  [{relevance.score(q, t.title):.2f}, {t.views:,} views]" for i, t in enumerate(rows[:4])] or ["  (nothing)"]
    L.append("\nCatalogs:")
    L += [f"  {c.source}: {c.artist[:25]} - {c.title[:40]}  [fame {c.fame:,}{', EXACT' if catalog.exact(q, c.title, c.artist) else ''}]"
          for c in (cat if isinstance(cat, list) else [])[:8]] or ["  (nothing)"]
    L.append(f"\nCatalog pick: {pick.artist} - {pick.title} ({pick.source})" if pick else "\nCatalog pick: none (YouTube's answer stays)")
    final = await music_search.resolve_many(q, 1)
    L.append(f"▶️ Would play: {final[0].title[:70]}" if final else "▶️ Would play: nothing found")
    await wait.edit_text("\n".join(L)[:4000])


@Client.on_message(filters.command(["searchapi"]) & filters.private)
async def searchapi_cmd(client, message):
    """Owner only. /searchapi  |  /searchapi set <url> [key]  |  /searchapi on|off"""
    if not message.from_user or not is_owner(message.from_user.id):
        return
    a = message.command[1:]
    if a[:1] == ["set"] and len(a) >= 2 and a[1].startswith("http"):
        config.SEARCHAPI_URL, config.SEARCHAPI_KEY = a[1].rstrip("/"), (a[2] if len(a) > 2 else "")
        config.SEARCHAPI_ENABLED = True
        await cred.set_kv("searchapi_url", config.SEARCHAPI_URL)
        await cred.set_kv("searchapi_key", config.SEARCHAPI_KEY)
        await cred.set_kv("searchapi_on", "1")
        searchapi._rest_until = 0.0
    elif a[:1] in (["on"], ["off"]):
        config.SEARCHAPI_ENABLED = a[0] == "on"
        await cred.set_kv("searchapi_on", "1" if config.SEARCHAPI_ENABLED else "0")
    await message.reply_text(await searchapi.status_text() + "\n\n/searchapi set <url> <key> · /searchapi on|off")
