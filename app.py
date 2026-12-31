import asyncio
import logging

from pyrogram import Client, idle
from pytgcalls import PyTgCalls

import config
from database import init_db
from services import alerts, audio_provider, botapi, commands_menu, helpers, logchat, mongo_backup, player, proxy_manager, searchapi, ui, vault_filler, vc_monitor
from services.recovery import start_watchdog
from utils.logging_config import setup_logging

import os

os.makedirs(config.DATA_DIR, exist_ok=True)
setup_logging()
log = logging.getLogger("nexa")

bot = Client(
    "nexa_bot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    plugins=dict(root="handlers"),
    workdir=config.DATA_DIR,
)

from services.helpers import tg_proxy_dict  # noqa: E402


_main_proxy = (proxy_manager.normalize(config.HELPER_PROXIES[0])
               if config.HELPER_PROXIES and config.HELPER_PROXIES[0] != "-" else None)
# Helper #1 can still come from SESSION_STRING in .env, but it is optional: leave it empty and log accounts in
# from the bot's private chat instead (/owner -> Helpers -> Add by phone number).
from utils import device as _device

assistant = None
calls = None
if config.SESSION_STRING:
    assistant = Client(
        "nexa_assistant",
        proxy=tg_proxy_dict(_main_proxy),
        api_id=_device.api_for(config.SESSION_STRING)[0],
        api_hash=_device.api_for(config.SESSION_STRING)[1],
        session_string=config.SESSION_STRING,
        in_memory=True,
        **_device.profile(config.SESSION_STRING[20:70], _device.api_for(config.SESSION_STRING)[2]),
    )
    calls = PyTgCalls(assistant)


async def notify_owner(text: str, rows=None):
    """Owner DM (the startup message etc.)."""
    if config.OWNER_ID:
        return await ui.send(config.OWNER_ID, text, rows, sticky=True)


async def notify_problem(text: str, rows=None):
    """Something is wrong: owner DM and the log channel."""
    return await alerts.alert(text, rows=rows)


async def announce_start(username: str, problems: list[str] | None = None):
    """Tell the owner the bot is up. If this fails, OWNER_ID is probably wrong (or the owner never pressed Start)."""
    if config.OWNER_ID in (0, 123456789):
        log.warning("OWNER_ID is not set (it is %s). Owner commands will not work: send /id to the bot and put that "
                    "number in .env as OWNER_ID.", config.OWNER_ID)
    mid = await notify_owner(
        f"✅ <b>{config.BOT_NAME} is online</b> (@{username}) · {len(player.helpers())} helper(s)\n"
        + ("" if player.helpers() else "\n⚠️ <b>No assistant account yet.</b> Open the owner panel → 🤖 Helpers → "
                                  "📱 Add by phone number (add a proxy first).\n")
        + "Open the owner panel to add cookies, proxies, API keys and helpers."
        + ("".join(f"\n⚠️ {p}" for p in (problems or []))),
        [[ui.b("🛠 Owner Panel", "own:home", style="primary")]],
    )
    if not mid:
        log.warning("Could not message OWNER_ID=%s. Open @%s, press Start, and check OWNER_ID in .env.",
                    config.OWNER_ID, username)


async def main():
    from services import health

    swapped = health.apply_pending_restore()
    if swapped:
        log.warning(swapped)
    restored = await mongo_backup.restore_if_missing()  # new server / wiped data folder: bring the data back first
    if restored:
        log.info(restored)
    await init_db()
    await logchat.load()
    await logchat.load_target()
    from services import chatnames

    await chatnames.load()
    from database import credentials as _cred

    _v = await _cred.get_kv("vplay_enabled")
    if _v is not None:
        config.ENABLE_VPLAY = _v == "1"
    config.MAINTENANCE = (await _cred.get_kv("maintenance")) == "1"
    config.YTAPI_URL = (await _cred.get_kv("ytapi_url")) or config.YTAPI_URL
    config.YTAPI_KEY = (await _cred.get_kv("ytapi_key")) or config.YTAPI_KEY
    config.YTAPI_ADMIN = (await _cred.get_kv("ytapi_admin")) or config.YTAPI_ADMIN
    from services import ytapi as _ytapi
    _ytapi.load_extra(await _cred.get_kv("ytapi_nodes") or "[]")
    from services import aaru as _aaru

    _aaru.load_extra(await _cred.get_kv("aaru_nodes") or "[]")
    _yb = await _cred.get_kv("yt_cookies_backup")
    if _yb in ("0", "1"):
        config.YT_COOKIES_BACKUP = _yb == "1"
    _sf = await _cred.get_kv("saavn_first")  # the panel button, once pressed, wins over .env
    if _sf is not None:
        config.SAAVN_FIRST = _sf == "1"
    _km = await _cred.get_kv("yt_keys_mode")  # owner-panel choice for the YouTube API keys
    if _km in ("first", "backup", "off"):
        config.YT_KEYS_MODE = _km
    config.SEARCHAPI_URL = (await _cred.get_kv("searchapi_url")) or config.SEARCHAPI_URL
    config.SEARCHAPI_KEY = (await _cred.get_kv("searchapi_key")) or config.SEARCHAPI_KEY
    _se = await _cred.get_kv("searchapi_on")
    config.SEARCHAPI_ENABLED = bool(config.SEARCHAPI_URL) if _se is None else (_se == "1")
    _vc = await _cred.get_kv("vault_chat")  # song vault: channel and switch are set from the owner panel / /vault
    if _vc and _vc.lstrip("-").isdigit():
        config.VAULT_CHAT_ID = int(_vc)
    config.VAULT_ENABLED = (await _cred.get_kv("vault_on")) == "1"
    config.VAULT_SEARCH = (await _cred.get_kv("vault_search")) != "0"
    if not await _cred.get_kv("vf_off_v96"):  # one time: background downloading stops everywhere; only requested songs are kept
        await _cred.set_kv("vf_on", "0")
        await _cred.set_kv("vf_off_v96", "1")
    config.VAULT_FILL = (await _cred.get_kv("vf_on")) == "1"
    config.VAULT_FILL_WORKERS = int((await _cred.get_kv("vf_workers")) or config.VAULT_FILL_WORKERS)
    config.VAULT_FILL_CAP = int((await _cred.get_kv("vf_cap")) or config.VAULT_FILL_CAP)
    config.VAULT_FILL_WINDOW = (await _cred.get_kv("vf_window")) or config.VAULT_FILL_WINDOW
    from services import catalog as _catalog
    _catalog.ENABLED = (await _cred.get_kv("catalog_on")) != "0"
    _mq, _mi = (await _cred.get_kv("max_queue")) or "", (await _cred.get_kv("max_import")) or ""
    config.MAX_QUEUE = int(_mq) if _mq.isdigit() else config.MAX_QUEUE
    config.MAX_PLAYLIST_IMPORT = int(_mi) if _mi.isdigit() else config.MAX_PLAYLIST_IMPORT
    config.SEARCH_LIKE_OTHERS = (await _cred.get_kv("search_like")) != "0"
    from services import covers as _covers
    _covers.YOUTUBE_LAST_RESORT = (await _cred.get_kv("cover_yt")) != "0"
    config.VAULT_FILL_PACE = float((await _cred.get_kv("vf_pace")) or config.VAULT_FILL_PACE)
    _hp = await _cred.get_kv("helper_proxy")  # owner-panel switch for helper proxies
    if _hp in ("0", "1"):
        config.HELPER_USE_PROXY = _hp == "1"
    if assistant is not None:
        assistant.proxy = tg_proxy_dict(_main_proxy)  # re-read now that the switch is known
    _sp = await _cred.get_kv("saavn_proxy")  # set from the owner panel, wins over .env
    if _sp is not None:
        config.SAAVN_PROXY = _sp
    await ui.load_emojis()

    await bot.start()
    if assistant is not None:
        await assistant.start()
        await calls.start()

    me = await bot.get_me()
    ui.setup(bot, me.username or "")
    player.setup(bot, assistant, calls)
    if assistant is not None:
        player.helpers()[0].proxy = _main_proxy if config.HELPER_USE_PROXY else None
        await player.assistant_info()
    problems = await helpers.start_extra()
    for _h in player.helpers():
        try:
            await player.helper_me(_h)
        except Exception:
            pass
    log.info("restored %s group->helper links", await player.restore_assignments())
    branding = await helpers.brand_all()
    for line in branding:
        log.info("helper branding: %s", line)

    await commands_menu.register()
    audio_provider.alert_hook = notify_problem
    proxy_manager.start(notify=notify_problem)
    from services import scrape_proxy as _scrape_proxy
    try:
        await _scrape_proxy.refresh_sync_pool()
    except Exception:  # noqa: BLE001
        pass
    vc_monitor.start()
    mongo_backup.start()
    start_watchdog(bot)
    asyncio.get_event_loop().create_task(audio_provider.purge_loop(player.sources_in_use))
    asyncio.get_event_loop().create_task(helpers.watchdog())
    vault_filler.start()
    from services import ytm_trending as _ytm_trending
    await _ytm_trending.load_settings()
    from services import bulk as _bulk, rstore as _rstore

    if _rstore.enabled():  # shared queue: the workers' finished songs arrive here, and the nodes you add reach every worker
        try:
            await _bulk.push_nodes()
        except Exception as e:  # noqa: BLE001
            log.warning("Redis not reachable at start: %s", e)
        asyncio.ensure_future(_bulk.ingest_loop())
    from services import vault as _vault
    asyncio.get_event_loop().create_task(_vault.sync_loop())
    asyncio.get_event_loop().create_task(_dj_housekeeping())
    asyncio.get_event_loop().create_task(searchapi.maintenance_loop(lambda: len(player._clock)))
    asyncio.get_event_loop().create_task(player.assignment_saver())
    loop = asyncio.get_event_loop()
    from handlers import extras
    extras._ensure_loop()
    loop.create_task(health.heartbeat_loop())
    loop.create_task(health.cookie_loop())
    loop.create_task(health.backup_loop())
    health.start_hang_guard()
    audio_provider.in_use_fn = player.sources_in_use
    audio_provider.purge_cache()

    log.info("Bot started as @%s", me.username)
    await announce_start(me.username or "", problems)
    await idle()

    await botapi.close()
    await bot.stop()
    for h in player.helpers():
        await h.client.stop()
    await mongo_backup.close_runtime_client()  # the one shared MongoDB client, closed cleanly
    from services import rstore as _rs

    await _rs.close()


async def _dj_housekeeping():
    """Smart DJ keeps events only for DJ_RETENTION_DAYS."""
    from database import dj as _dj

    while True:
        try:
            await _dj.purge(config.DJ_RETENTION_DAYS)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(86400)


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
