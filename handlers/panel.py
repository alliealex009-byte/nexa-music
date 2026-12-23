"""Owner panel: every owner tool behind buttons. Secrets are collected by replying to a prompt."""
import asyncio
import logging

from pyrogram import Client, filters
from pyrogram.enums import MessageEntityType

import config
from database import credentials as cred
from database import groups as groups_db
from database import subscriptions as subs_db
from database import users as users_db
from keyboards import owner as kb
from services import admin_ops as ops
from services import botapi, cookie_manager, helpers, logchat, mongo_backup, player, proxy_manager, ui, ytapi
from utils.guards import owner_cmd
from utils.text import esc

log = logging.getLogger("panel")

PENDING: dict[int, dict] = {}       # owner id -> what the next message should be used for
_BROADCAST: dict[int, dict] = {}     # owner id -> text waiting for confirmation

PROMPTS = {
    "addkey": "🔑 <b>Add API key</b>\nSend your YouTube Data API key (you can send several, one per line). "
              "I delete your message afterwards.",
    "addproxy": "🧦 <b>Add proxy</b>\nSend a proxy (socks5, socks4 or http):\n<code>host:port</code>\n<code>host:port:user:pass</code>\n"
                "<code>socks5://user:pass@host:port</code>\nOne per line for many; a trailing # 49ms is ignored. Each is health-checked before saving.",
    "cookie": "🍪 <b>Add {service} cookies</b>\nSend the <b>cookies.txt file</b> (Netscape format, or a JSON export). "
              "Text over 4096 characters must be a file. I delete your message afterwards.",
    "cookie_site": "🌐 <b>Other site</b>\nType the site name (for example <code>soundcloud</code>), then I'll ask for its cookies file.",
    "emoji": "✨ <b>Premium emoji for “{name}”</b>\nSend <b>one premium emoji</b> (or its numeric id).",
    "grant": "💎 <b>Grant premium</b>\nSend: <code>user_id days</code>  (example: <code>123456789 30</code>)",
    "revoke": "➖ <b>Revoke premium</b>\nSend the user id.",
    "addhelper": "🤖 <b>Add helper account</b>\nSend the <b>Pyrogram session string</b> of another Telegram account. "
                 "It connects through its own proxy (add proxies first). Names/bio/photo are only changed when you press the "
                 "Set names button. I delete your message afterwards.",
    "helperphone": "📱 <b>Add helper by phone</b>\nSend the account's phone number with country code "
                   "(e.g. <code>+1 555 123 4567</code>). The login goes through this account's own proxy.",
    "saavnproxy": "🎼 <b>JioSaavn proxy</b>\nSend a proxy (socks5, socks4 or http):\n<code>host:port</code>\n<code>host:port:user:pass</code>\n"
                  "<code>socks5://user:pass@host:port</code>\nIt is health-checked first. Only used for JioSaavn, never for YouTube.",
    "ytapi_url": "🌐 <b>YouTube API address</b>\nSend the address of your API, e.g. <code>http://yt-api:8080</code> "
                 "(same server) or <code>https://api.yourdomain.com</code>.",
    "ytapi_admin": "🔐 <b>API admin token</b>\nSend the <code>ADMIN_TOKEN</code> from your docker-compose.yml (yt-api service). I delete your message afterwards.",
    "ytapi_cookies": "🍪 <b>Cookies for the YouTube API</b>\nSend a Netscape <code>cookies.txt</code> (as a file or pasted text). Use a throw-away Google account, not your main one. I delete your message afterwards.",
    "ytapi_key": "🔑 <b>YouTube API key</b>\nSend the key (it starts with <code>yta_</code>). I delete your message afterwards.",
    "broadcast": "📣 <b>{label}</b>\nSend the message now — I copy it exactly (quotes, formatting, premium emoji, photos, videos).",
}


# ------------------------------------------------------------------ rendering
async def render(page: str) -> tuple[str, list]:
    if page == "keys":
        return await ops.keys_overview(), kb.keys_menu(await cred.list_keys(), config.YT_KEYS_MODE)
    if page == "proxies":
        return await ops.proxies_overview(), kb.proxies_menu(await cred.list_proxies())
    if page == "cookies":
        return await ops.cookies_overview(), kb.cookies_menu(await cred.all_cookies(), config.YT_COOKIES_BACKUP)
    if page == "emoji":
        return ops.emoji_overview(), kb.emoji_menu(ui.emoji_ids())
    if page == "helpers":
        return helpers.overview(), kb.helpers_menu(player.helpers(), len(player.helpers()) < config.MAX_HELPERS, config.HELPER_USE_PROXY)
    if page == "backup":
        return mongo_backup.describe(), kb.backup_menu(mongo_backup.enabled())
    if page == "sp":
        cur = config.SAAVN_PROXY
        state = f"<code>{esc(proxy_manager.mask(cur))}</code>" if cur else "none (JioSaavn uses the server's own connection)"
        note = ""
        if not any(ops_public(b) for b in config.SAAVN_API_BASES):
            note = ("\n\n⚠️ Your JioSaavn API is a local container, so this proxy is not used. "
                    "(Only public hosts such as saavn.dev go through it.)")
        return (f"🎼 <b>JioSaavn proxy</b>\nCurrent: {state}\nUsed only for JioSaavn searches, not for YouTube.{note}",
                kb.saavn_proxy_menu(bool(cur)))
    if page == "bc":
        users, groups = await broadcast_targets()
        return ("📣 <b>Broadcast</b>\nWho should get it?\n"
                f"👤 <b>{len(users)}</b> people who started the bot · 👥 <b>{len(groups)}</b> groups"), kb.broadcast_menu(len(users), len(groups))
    if page == "ytapi":
        url = esc(config.YTAPI_URL) if config.YTAPI_URL else "—"
        key = ("<code>" + esc(config.YTAPI_KEY[:8]) + "…</code>") if config.YTAPI_KEY else "—"
        return (f"🌐 <b>Our YouTube API</b>\nAddress: <code>{url}</code>\nKey: {key}\nStatus: {ytapi.status_line()}\n\n"
                "When set, every YouTube song is asked from it first. If it is down or refuses, the built-in yt-dlp "
                "takes over automatically."), kb.ytapi_menu(ytapi.configured())
    if page == "premium":
        return "💎 <b>Premium users</b>\nGrant or revoke premium (more playlists).", kb.premium_menu()
    return (
        f"🛠 <b>{esc(config.BOT_NAME)} — owner panel</b>\nEverything you can manage lives here. Pick a tool:",
        kb.home(logchat.enabled(), config.ENABLE_VPLAY, config.SAAVN_FIRST, config.MAINTENANCE,
                config.VAULT_ENABLED),
    )


async def show(chat_id: int, page: str, notes: list[str] | None = None):
    text, rows = await render(page)
    if notes:
        text = "\n".join(notes) + "\n\n" + text
    await ui.send(chat_id, text, rows, sticky=True)


def ops_public(base: str) -> bool:
    from services import saavn

    return saavn._public(base)


PARENT = {"saavnproxy": "sp", "addkey": "keys", "addproxy": "proxies", "cookie": "cookies", "cookie_site": "cookies", "emoji": "emoji",
          "grant": "premium", "revoke": "premium", "broadcast": "bc", "ytapi_url": "ytapi", "ytapi_key": "ytapi", "ytapi_admin": "ytapi", "ytapi_cookies": "ytapi", "addhelper": "helpers", "helperphone": "helpers"}


async def _prompt(q, action: str, **extra):
    PENDING[q.from_user.id] = {"action": action, **extra}
    await ui.edit_cb(q, PROMPTS.get(action, "Send the value.").format(**extra), kb.cancel_menu(PARENT.get(action, "")))


@Client.on_message(filters.command(["owner", "panel"]))
@owner_cmd(private_only=True)
async def owner_cmd_handler(client, message):
    PENDING.pop(message.from_user.id, None)
    text, rows = await render("home")
    await ui.reply(message, text, rows, sticky=True)


# ------------------------------------------------------------------ buttons
@Client.on_callback_query(filters.regex(r"^own:"))
async def own_cb(client, q):
    if q.from_user.id != config.OWNER_ID:
        return await q.answer("Owner only.", show_alert=True)
    parts = q.data.split(":")
    area = parts[1]
    act = parts[2] if len(parts) > 2 else ""
    arg = ":".join(parts[3:]) if len(parts) > 3 else ""
    uid = q.from_user.id

    async def page(name: str, note: str | None = None):
        text, rows = await render(name)
        await ui.edit_cb(q, (note + "\n\n" if note else "") + text, rows)

    if area == "home":
        PENDING.pop(uid, None)
        return await _answer(q, page("home"))
    if area == "links":
        import os

        await q.answer("Collecting links… this can take a minute")
        await ui.edit_cb(q, "🔗 <b>Collecting group links…</b>\nThis can take a minute with many groups.", [[kb.BACK]])
        from services import grouplinks

        text = await grouplinks.collect(client)
        path = os.path.join(config.DATA_DIR, "group_links.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        n = text.splitlines()[1] if len(text.splitlines()) > 1 else ""
        await client.send_document(q.message.chat.id, path, caption=f"🔗 Group links\n{n}")
        try:
            os.remove(path)
        except OSError:
            pass
        return await page("home")
    if area == "sp":
        if act == "set":
            return await _answer(q, _prompt(q, "saavnproxy"))
        if act == "rm":
            config.SAAVN_PROXY = ""
            await cred.set_kv("saavn_proxy", "")
            return await _answer(q, page("sp"), "Removed")
        PENDING.pop(uid, None)
        return await _answer(q, page("sp"))
    if area in ("keys", "proxies", "cookies", "emoji", "premium", "helpers", "backup"):
        PENDING.pop(uid, None)
        return await _answer(q, page(area))
    if area == "ya":
        PENDING.pop(uid, None)
        if act in ("url", "key", "adm", "ck"):
            return await _answer(q, _prompt(q, {"url": "ytapi_url", "key": "ytapi_key", "adm": "ytapi_admin", "ck": "ytapi_cookies"}[act]))
        if act == "ckrm":
            await q.answer("Removing…")
            return await page("ytapi", [await ytapi.remove_cookies()])
        if act == "test":
            await q.answer("Testing…")
            return await page("ytapi", await ytapi.test())
        if act == "rm":
            config.YTAPI_URL = config.YTAPI_KEY = ""
            await cred.set_kv("ytapi_url", "")
            await cred.set_kv("ytapi_key", "")
            return await _answer(q, page("ytapi"), "Removed")
        return await _answer(q, page("ytapi"))
    if area == "bc" and not act:
        PENDING.pop(uid, None)
        _BROADCAST.pop(uid, None)
        return await _answer(q, page("bc"))
    if area == "cancel":
        PENDING.pop(uid, None)
        await helpers.login_cancel(uid)
        _BROADCAST.pop(uid, None)
        return await _answer(q, page(act if act in PARENT.values() else "home"), "Cancelled")
    if area == "stats":
        await ui.edit_cb(q, await ops.stats_text(), [[kb.BACK]])
    elif area == "av":
        await ui.edit_cb(q, await ops.av_text(client), [[kb.BACK]])
    elif area == "clear":
        await ui.edit_cb(q, await ops.clear_cache(), [[kb.BACK]])
    elif area == "diag":
        await q.answer("Running checks…")
        await ui.edit_cb(q, "🔎 Running checks… (up to 30 seconds)", [[kb.BACK]])
        return await ui.edit_cb(q, await ops.diagnostics(), [[kb.BACK]])
    elif area == "maint":
        config.MAINTENANCE = not config.MAINTENANCE
        await cred.set_kv("maintenance", "1" if config.MAINTENANCE else "0")
        return await _answer(q, page("home"), "Maintenance " + ("ON — only you can use the bot" if config.MAINTENANCE else "OFF"))
    elif area == "vplay":
        config.ENABLE_VPLAY = not config.ENABLE_VPLAY
        await cred.set_kv("vplay_enabled", "1" if config.ENABLE_VPLAY else "0")
        return await _answer(q, page("home"), "Video play " + ("on" if config.ENABLE_VPLAY else "off"))
    elif area == "vault":
        if not config.VAULT_ENABLED and not config.VAULT_CHAT_ID:
            return await _answer(q, page("home"), "Set the channel first: send /vault set <channel id> (add the bot as admin)")
        config.VAULT_ENABLED = not config.VAULT_ENABLED
        await cred.set_kv("vault_on", "1" if config.VAULT_ENABLED else "0")
        return await _answer(q, page("home"), "Song vault " + ("on" if config.VAULT_ENABLED else "off"))
    elif area == "saavn":
        config.SAAVN_FIRST = not config.SAAVN_FIRST
        await cred.set_kv("saavn_first", "1" if config.SAAVN_FIRST else "0")
        return await _answer(q, page("home"), "JioSaavn first " + ("on" if config.SAAVN_FIRST else "off"))
    elif area == "logger":
        await logchat.set_enabled(not logchat.enabled())
        return await _answer(q, page("home"), "Logger " + ("on" if logchat.enabled() else "off"))
    elif area == "k":
        if act == "add":
            return await _answer(q, _prompt(q, "addkey"))
        if act == "mode":
            order = ["backup", "first", "off"]
            config.YT_KEYS_MODE = order[(order.index(config.YT_KEYS_MODE) + 1) % 3] if config.YT_KEYS_MODE in order else "backup"
            await cred.set_kv("yt_keys_mode", config.YT_KEYS_MODE)
            return await _answer(q, page("keys"), "Keys: " + {"backup": "backup only", "first": "first", "off": "off"}[config.YT_KEYS_MODE])
        if act == "rm" and arg.isdigit():
            await cred.remove_key(int(arg))
        elif act == "all":
            await cred.clear_keys()
        return await _answer(q, page("keys"), "Removed")
    elif area == "p":
        if act == "add":
            return await _answer(q, _prompt(q, "addproxy"))
        if act == "check":
            await q.answer("Checking…")
            alive, removed = await proxy_manager.check_all() if await cred.list_proxies() else (0, 0)
            return await page("proxies", f"✅ {alive} working · 🗑 {removed} removed")
        if act == "rm" and arg.isdigit():
            await cred.remove_proxy(int(arg))
        elif act == "all":
            await cred.clear_proxies()
        return await _answer(q, page("proxies"), "Removed")
    elif area == "h":
        if act == "add":
            return await _answer(q, _prompt(q, "addhelper", bot=esc(config.BOT_NAME)))
        if act == "phone":
            return await _answer(q, _prompt(q, "helperphone"))
        if act == "check":
            await q.answer("Checking assistants…")
            return await ui.edit_cb(q, await helpers.check_all(), [[kb.BACK_HELPERS]])
        if act == "px":
            config.HELPER_USE_PROXY = not config.HELPER_USE_PROXY
            await cred.set_kv("helper_proxy", "1" if config.HELPER_USE_PROXY else "0")
            await q.answer("Helper proxies " + ("on" if config.HELPER_USE_PROXY else "off") + " — reconnecting helpers…")
            text = await helpers.fix_connections()
            return await ui.edit_cb(q, f"🧦 Helper proxies are now <b>{'ON' if config.HELPER_USE_PROXY else 'OFF'}</b>.\n\n" + text,
                                    [[kb.BACK_HELPERS]])
        if act == "fix":
            await q.answer("Reconnecting helpers… (up to a minute)")
            return await ui.edit_cb(q, await helpers.fix_connections(), [[kb.BACK_HELPERS]])
        if act == "brand":
            await q.answer("Updating profiles… (can take a minute)")
            report = await helpers.brand_all(force=True)
            return await page("helpers", "\n".join(esc(r) for r in report) or "Nothing to update.")
        if act in ("rm", "rmf") and arg.isdigit():
            return await page("helpers", await helpers.remove(int(arg), force=act == "rmf"))
    elif area == "bk":
        if act == "now":
            await q.answer("Backing up…")
            return await page("backup", esc(await mongo_backup.backup_now(force=True)))
    elif area == "c":
        if act == "set" and arg == "ytnew":
            try:
                arg = cookie_manager.next_youtube_slot(await cookie_manager.youtube_services())
            except cookie_manager.CookieError as e:
                return await q.answer(str(e), show_alert=True)
            return await _answer(q, _prompt(q, "cookie", service=arg))
        if act == "set" and (arg in ("spotify", "apple") or cookie_manager.is_youtube(arg)):
            return await _answer(q, _prompt(q, "cookie", service=arg))
        if act == "mode":
            config.YT_COOKIES_BACKUP = not config.YT_COOKIES_BACKUP
            await cred.set_kv("yt_cookies_backup", "1" if config.YT_COOKIES_BACKUP else "0")
            return await _answer(q, page("cookies"), "Cookies are now the backup" if config.YT_COOKIES_BACKUP else "Cookies are used first")
        if act == "other":
            return await _answer(q, _prompt(q, "cookie_site"))
        if act == "test" and arg == "spotify":
            await q.answer("Testing…")
            return await page("cookies", await ops.verify_spotify_cookies())
        if act == "test":
            await q.answer("Testing… (up to 90s)")
            await ui.edit_cb(q, "🔍 Testing every YouTube account against a real video…", [[kb.BACK_COOKIES]])
            return await page("cookies", await ops.verify_all_youtube())
        if act == "rm":
            await cred.remove_cookies(arg)
        elif act == "all":
            await cred.clear_cookies()
        return await _answer(q, page("cookies"), "Removed")
    elif area == "e":
        if act == "set" and arg in ui.EMOJI_NAMES:
            return await _answer(q, _prompt(q, "emoji", name=arg))
        if act == "all":
            await cred.clear_emojis()
            await ui.load_emojis()
        return await _answer(q, page("emoji"), "Cleared")
    elif area == "pr":
        return await _answer(q, _prompt(q, "grant" if act == "grant" else "revoke"))
    elif area == "bc":
        if act == "pick":  # own:bc:pick:<target>
            target = parts[3] if len(parts) > 3 and parts[3] in ("dm", "groups", "both") else "both"
            label = {"dm": "DM broadcast", "groups": "Group broadcast", "both": "Broadcast to DMs and groups"}[target]
            return await _answer(q, _prompt(q, "broadcast", target=target, label=label))
        if act == "go":  # own:bc:go:<target>
            target = parts[3] if len(parts) > 3 else "both"
            item = _BROADCAST.pop(uid, None)
            if not item or target not in ("dm", "groups", "both"):
                return await q.answer("Nothing to send.", show_alert=True)
            await q.answer("Sending…")
            await ui.edit_cb(q, "📣 Sending… this can take a minute.", [])
            res = await _broadcast(item, target)
            return await ui.edit_cb(q, broadcast_report(res, target), [[kb.back("bc")]])
    await q.answer()


async def _answer(q, coro, text: str | None = None):
    await coro
    await q.answer(text)


async def broadcast_targets() -> tuple[list[int], list[int]]:
    """(user ids, group ids) — everyone who started the bot, and every group it is in."""
    users = await users_db.all_user_ids()
    groups = [g for g in await groups_db.all_group_ids() if g not in set(users)]
    return users, groups


async def _deliver(chat_id: int, item: dict) -> bool:
    """One recipient. A saved message is copied as it is (formatting, quotes, media); plain text is sent as text."""
    if item.get("mid"):
        try:
            await botapi.call("copyMessage", chat_id=chat_id, from_chat_id=item["chat"], message_id=item["mid"])
            return True
        except Exception as e:
            log.info("broadcast to %s failed: %s", chat_id, e)
            return False
    return bool(await ui.send(chat_id, esc(item["text"]), sticky=True))


async def _broadcast(item, target: str = "both") -> dict:
    """Send to DMs, groups or both. `item` is {"text", "chat", "mid"} (or a plain string). Returns per-kind counts."""
    if isinstance(item, str):
        item = {"text": item}
    users, groups = await broadcast_targets()
    plan = []
    if target in ("dm", "both"):
        plan += [("dm", c) for c in users]
    if target in ("groups", "both"):
        plan += [("grp", c) for c in groups]
    res = {"dm_sent": 0, "dm_failed": 0, "grp_sent": 0, "grp_failed": 0}
    for kind, chat_id in plan:
        ok = await _deliver(chat_id, item)
        res[f"{kind}_{'sent' if ok else 'failed'}"] += 1
        await asyncio.sleep(0.05)
    return res


def broadcast_report(res: dict, target: str = "both") -> str:
    lines = ["📣 <b>Broadcast finished</b>"]
    if target in ("dm", "both"):
        lines.append(f"👤 DMs: <b>{res['dm_sent']}</b> delivered · {res['dm_failed']} failed")
    if target in ("groups", "both"):
        lines.append(f"👥 Groups: <b>{res['grp_sent']}</b> delivered · {res['grp_failed']} failed")
    lines.append(f"✅ Total delivered: <b>{res['dm_sent'] + res['grp_sent']}</b>")
    if res["dm_failed"] or res["grp_failed"]:
        lines.append("<i>Failed = users who blocked the bot or groups it was removed from.</i>")
    return "\n".join(lines)


# ------------------------------------------------------------------ the owner's next message
async def _forget(message):
    try:
        await message.delete()
    except Exception:
        pass


def _custom_emoji_id(message) -> str | None:
    for ent in (message.entities or []) + (getattr(message, "caption_entities", None) or []):
        if ent.type == MessageEntityType.CUSTOM_EMOJI:
            return str(ent.custom_emoji_id)
    return None


async def read_text_or_file(client, message) -> str | None:
    """Text of the message, or of an attached small text file."""
    doc = message.document
    if doc:
        if (doc.file_size or 0) > 512 * 1024:
            raise ValueError("That file is too large (max 512 KB).")
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = await client.download_media(message, file_name=os.path.join(tmp, "in.txt"))
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
    return message.text or message.caption


@Client.on_message(filters.private, group=5)
async def pending_input(client, message):
    uid = message.from_user.id if message.from_user else None
    if uid != config.OWNER_ID or uid not in PENDING:
        return
    text = (message.text or message.caption or "").strip()
    if text.startswith("/"):  # typing any command abandons the prompt
        PENDING.pop(uid, None)
        return
    state = PENDING.pop(uid)
    action, chat = state["action"], message.chat.id
    try:
        if action == "addkey":
            body = await read_text_or_file(client, message)
            await _forget(message)
            return await show(chat, "keys", await ops.add_keys(body or ""))
        if action == "addproxy":
            body = await read_text_or_file(client, message)
            await _forget(message)
            progress = await ui.send(chat, "🔎 Checking proxies…")
            lines = await ops.add_proxies(body or "")
            if progress:
                await ui.delete(chat, progress)
            return await show(chat, "proxies", lines)
        if action == "ytapi_admin":
            await _forget(message)
            config.YTAPI_ADMIN = text.strip()
            await cred.set_kv("ytapi_admin", config.YTAPI_ADMIN)
            return await show(chat, "ytapi", ["Admin token saved. Your message was deleted. Now press 🍪 API cookies."])
        if action == "ytapi_cookies":
            body = await read_text_or_file(client, message)
            await _forget(message)
            return await show(chat, "ytapi", [await ytapi.upload_cookies(body or "")])
        if action in ("ytapi_url", "ytapi_key"):
            await _forget(message)
            value = text.strip()
            if action == "ytapi_url":
                if not value.startswith(("http://", "https://")):
                    PENDING[uid] = state
                    return await ui.send(chat, "❌ The address must start with http:// or https://", kb.cancel_menu("ytapi"))
                value = value.rstrip("/")
                config.YTAPI_URL = value
                await cred.set_kv("ytapi_url", value)
            else:
                config.YTAPI_KEY = value
                await cred.set_kv("ytapi_key", value)
            return await show(chat, "ytapi", ["Saved. Your message was deleted. Press 🔍 Test to check it."])
        if action == "saavnproxy":
            await _forget(message)
            try:
                url = proxy_manager.normalize(text)
            except proxy_manager.ProxyError as e:
                PENDING[uid] = state
                return await ui.send(chat, f"❌ {esc(str(e))}", kb.cancel_menu("sp"))
            progress = await ui.send(chat, "🔎 Checking the proxy…")
            ok, ms = await proxy_manager.check(url)
            if progress:
                await ui.delete(chat, progress)
            if not ok:
                PENDING[uid] = state
                return await ui.send(chat, "❌ That proxy didn't answer. Send another one, or cancel.", kb.cancel_menu("sp"))
            config.SAAVN_PROXY = url
            await cred.set_kv("saavn_proxy", url)
            return await show(chat, "sp", [f"✅ Saved ({ms} ms)."])
        if action == "cookie_site":
            site = text.split()[0] if text else ""
            try:
                service = cookie_manager.resolve_service(f"other:{site}")
            except cookie_manager.CookieError as e:
                return await show(chat, "cookies", [f"❌ {esc(str(e))}"])
            PENDING[uid] = {"action": "cookie", "service": service}
            return await ui.send(chat, PROMPTS["cookie"].format(service=esc(service)), kb.cancel_menu(PARENT.get(action, "")))
        if action == "addhelper":
            session = (message.text or "").strip()
            await _forget(message)
            await ui.send(chat, "⏳ Logging the helper in…")
            result = await helpers.add_from_owner(session)
            return await show(chat, "helpers", [result])
        if action == "helperphone":
            await _forget(message)
            note = await ui.send(chat, "⏳ Asking Telegram for the login code…")
            result = await helpers.login_begin(uid, text)
            if note:
                await ui.delete(chat, note)
            if result != "OK":
                return await show(chat, "helpers", [result])
            PENDING[uid] = {"action": "helpercode"}
            return await ui.send(chat, "📨 A code was sent to that account in Telegram.\n<b>Type it with spaces or dashes</b> "
                                 "(e.g. <code>1 2 3 4 5</code>) — Telegram cancels the login if the code is sent as one plain number.",
                                 kb.cancel_menu(PARENT.get(action, "")))
        if action in ("helpercode", "helperpass"):
            await _forget(message)
            fn = helpers.login_code if action == "helpercode" else helpers.login_password
            result = await fn(uid, text)
            if result == "PASSWORD":
                PENDING[uid] = {"action": "helperpass"}
                return await ui.send(chat, "🔐 This account has two-step verification. Send its password "
                                     "(I delete your message).", kb.cancel_menu(PARENT.get(action, "")))
            if result.startswith("RETRY:"):
                PENDING[uid] = state
                return await ui.send(chat, result[6:], kb.cancel_menu(PARENT.get(action, "")))
            return await show(chat, "helpers", [result])
        if action == "cookie":
            service = state["service"]
            try:
                raw = await read_text_or_file(client, message)
                note = await ops.save_cookies(service, raw or "")
            except (cookie_manager.CookieError, ValueError) as e:
                await _forget(message)
                PENDING[uid] = state  # let them try again
                return await ui.send(chat, f"❌ {esc(ops.scrub(str(e)))}\nSend the file again, or cancel.", kb.cancel_menu(PARENT.get(action, "")))
            await _forget(message)
            return await show(chat, "cookies", [note, "Your message was deleted."])
        if action == "emoji":
            emoji_id = _custom_emoji_id(message) or (text if text.isdigit() else None)
            if not emoji_id:
                PENDING[uid] = state
                return await ui.send(chat, "That wasn't a premium emoji. Send one premium emoji (or its numeric id).", kb.cancel_menu(PARENT.get(action, "")))
            await cred.set_emoji(state["name"], emoji_id)
            ui.set_emoji(state["name"], emoji_id)
            return await show(chat, "emoji", [f"✅ <b>{esc(state['name'])}</b> → {ui.em(state['name'], '✨')}"])
        if action == "grant":
            parts = text.split()
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                PENDING[uid] = state
                return await ui.send(chat, "Send: <code>user_id days</code>", kb.cancel_menu(PARENT.get(action, "")))
            await subs_db.grant(int(parts[0]), int(parts[1]))
            return await show(chat, "premium", [f"✅ Granted {parts[1]} days to {parts[0]}."])
        if action == "revoke":
            if not text.isdigit():
                PENDING[uid] = state
                return await ui.send(chat, "Send the numeric user id.", kb.cancel_menu(PARENT.get(action, "")))
            await subs_db.revoke(int(text))
            return await show(chat, "premium", ["✅ Revoked."])
        if action == "broadcast":
            if not text:
                PENDING[uid] = state
                return await ui.send(chat, "Send the text to broadcast.", kb.cancel_menu(PARENT.get(action, "")))
            # keep the owner's message itself: copying it later keeps quotes, bold, links, premium emoji and media exactly
            _BROADCAST[uid] = {"text": text, "chat": chat, "mid": message.id}
            target = state.get("target", "both")
            users, groups = await broadcast_targets()
            await ui.send(chat, "📣 <b>Preview</b> — this is exactly what will be sent:", sticky=True)
            await _deliver(chat, _BROADCAST[uid])
            return await ui.send(chat, "Ready to send?", kb.confirm_broadcast(target, len(users), len(groups)), sticky=True)
    except Exception:
        log.exception("panel input failed (%s)", action)
        await ui.send(chat, "⚠️ That failed — see the bot log.", kb.cancel_menu(PARENT.get(action, "")))
