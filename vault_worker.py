"""Second-VPS worker: only fills the SAME vault channel, nothing else.

No voice chats, no Telegram user accounts, no commands. It has its own bot (an admin of the vault channel), takes
trending Hindi / Bollywood / Bhojpuri songs of the last three years from JioSaavn, converts them to tagged MP3 with a
cover and posts them to the channel.

No duplicates: both bots share one MongoDB index (the same MONGO_URL). Before every song the worker asks that index
(same key, or the same song under another source), and every song it stores is written there, where the main bot sees
it and plays it by reading the channel post.

Run:  docker compose -f docker-compose.worker.yml up -d --build
"""
import asyncio
import logging
import os
import sys
import time

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("vault_worker")

REPORT_EVERY = 6 * 3600  # one short status message to the owner every 6 hours


def check_setup() -> str:
    if not config.BOT_TOKEN:
        return "BOT_TOKEN is empty (use the worker bot's token)."
    if not config.VAULT_CHAT_ID:
        return "VAULT_CHAT_ID is empty (the same channel id the main bot uses)."
    if not config.MONGO_URL:
        return ("MONGO_URL is empty. Both bots must share one MongoDB (free Atlas M0 is fine) so no song is stored twice. "
                "Put the same MONGO_URL and MONGO_DB in the main bot's .env too.")
    return ""


async def _report():
    from services import botapi, vault, vault_filler

    while True:
        await asyncio.sleep(REPORT_EVERY)
        if not config.OWNER_ID:
            continue
        try:
            s = vault_filler.status
            await botapi.call("sendMessage", chat_id=config.OWNER_ID, disable_notification=True,
                              text=f"🛠 Vault worker\nStored since start: {s['stored']} (today {s['today']})\n"
                                   f"Already there: {s['skipped']} · failed: {s['failed']} · waiting: {s['queued']}\n"
                                   f"Hours: {vault_filler.window_text()}" + (f"\nPaused: {s['paused']}" if s["paused"] else "")
                                   + (f"\nLast error: {s['last_error']}" if s["last_error"] else "")
                                   + f"\nVault status: {vault.status}")
        except Exception as e:  # noqa: BLE001 (the owner may not have pressed Start on this bot yet)
            log.info("status message not sent: %s", type(e).__name__)


async def main():
    problem = check_setup()
    if problem:
        log.error("%s", problem)
        sys.exit(2)
    from database import init_db
    from services import botapi, vault, vault_filler

    await init_db()
    config.WORKER_MODE = True
    config.MONGO_MAX_POOL = max(2, min(int(os.getenv("MONGO_MAX_POOL", "5")), 10))  # a worker needs few connections (Atlas M0 allows 500 in total)
    config.VAULT_ENABLED = True
    config.VAULT_FILL = os.getenv("VAULT_FILL", "0").lower() in ("1", "true", "yes")  # off unless asked: songs people request are stored by the main bot
    config.VAULT_SEARCH = False
    config.VAULT_MAX_SECONDS = min(config.VAULT_MAX_SECONDS, 780)  # stays under the 19 MB the bot HTTP API can send
    config.VAULT_FILL_WORKERS = max(1, min(int(os.getenv("VAULT_FILL_WORKERS", "2")), 3))
    config.VAULT_FILL_CAP = int(os.getenv("VAULT_FILL_CAP", "6000"))
    config.VAULT_FILL_GB_MONTH = float(os.getenv("VAULT_FILL_GB_MONTH", "5500"))  # stays well under a 7 TB monthly allowance
    config.VAULT_FILL_WINDOW = os.getenv("VAULT_FILL_WINDOW", "always")  # a dedicated machine: all day, slowly
    config.VAULT_FILL_PACE = float(os.getenv("VAULT_FILL_PACE", "10"))
    if not vault.enabled():
        log.error("ffmpeg is missing or the vault settings are incomplete")
        sys.exit(2)
    try:
        me = await botapi.call("getMe")
        log.info("worker bot @%s -> vault channel %s (index: MongoDB %s)", me.get("username"), config.VAULT_CHAT_ID, config.MONGO_DB)
    except Exception as e:  # noqa: BLE001
        log.error("worker bot token not accepted: %s", e)
        sys.exit(2)
    from services import vault_jobs

    threads = max(1, min(int(os.getenv("WORKER_THREADS", "1")), 12))  # songs downloaded at once on this machine
    small = min(threads, 2)  # playlist jobs / trending saver: a couple of threads is plenty, the big catalogue gets the rest
    for _ in range(small):
        vault_jobs.start()  # playlist songs the main bot queued (always on: these are songs people asked for)
    log.info("vault jobs: taking playlist songs queued by the main bot (%s at a time)", small)
    from services import ytm_trending

    ytm_trending.start_worker_saver(small)  # shares the collected trending/history songs with the main bot (one song = one machine)
    log.info("trending songs: saving them into the vault together with the main bot")
    from services import rstore

    if rstore.enabled():  # the big catalogue: queue + crawler + downloads shared by every worker (see /bulk on the main bot)
        from services import bulk

        bulk.start_worker(threads)
        from services import localai

        if localai.start_worker():
            log.info("local AI (Ollama %s) is serving autoplay ranking requests", config.OLLAMA_MODEL)
        log.info("bulk catalogue: %s download thread(s) + crawler (one machine crawls at a time)", threads)
    else:
        log.info("bulk catalogue is OFF here: REDIS_URL is not set")
    if config.VAULT_FILL:
        vault_filler.start()
        asyncio.ensure_future(_report())
    else:
        log.info("background filling is OFF (set VAULT_FILL=1 in .env.worker to start it); the worker is idle")
    started = time.time()
    stop = asyncio.Event()
    import signal

    for sig in (signal.SIGTERM, signal.SIGINT):  # docker stop / Ctrl+C: leave cleanly, MongoDB connection included
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        while not stop.is_set():  # keep the process alive; the background tasks do the work
            try:
                await asyncio.wait_for(stop.wait(), 300)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                break
            s = vault_filler.status
            log.info("up %dh · stored %s (today %s) · there already %s · failed %s · waiting %s%s", (time.time() - started) // 3600,
                     s["stored"], s["today"], s["skipped"], s["failed"], s["queued"], f" · {s['paused']}" if s["paused"] else "")
    finally:
        from services import mongo_backup

        await mongo_backup.close_runtime_client()
        await rstore.close()
        log.info("worker stopped; database connections closed")


if __name__ == "__main__":
    asyncio.run(main())
