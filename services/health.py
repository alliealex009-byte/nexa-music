"""Background health: daily cookie check, local database backups, heartbeat (restart if the bot hangs)."""
import asyncio
import glob
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config
from services import alerts

log = logging.getLogger("health")
IST = ZoneInfo("Asia/Kolkata")
BACKUP_DIR = os.path.join(config.DATA_DIR, "backups")
KEEP_BACKUPS = 7


# ------------------------------------------------------------------ cookies
async def check_cookies() -> list[str]:
    """Test the saved YouTube and Spotify cookies; tell the owner (DM + log channel) about every broken one."""
    from database import credentials as cred
    from services import admin_ops, cookie_manager

    problems = []
    names = await cookie_manager.youtube_services()
    for sv in names:
        res = await admin_ops.verify_youtube_cookies(await cred.get_cookies(sv))
        if res.startswith("✅"):
            cookie_manager.mark_ok(sv)
        elif res.startswith("❌"):
            problems.append(f"<b>{cookie_manager.yt_label(sv)}</b>\n{res}")
    if await cred.get_cookies("spotify"):
        res = await admin_ops.verify_spotify_cookies()
        if res.startswith("❌"):
            problems.append(f"<b>Spotify</b>\n{res}")
    if problems:
        await alerts.alert("🍪 <b>Cookie check failed</b>\n\n" + "\n\n".join(problems) +
                           "\n\nOwner panel → 🍪 Cookies to replace them.", key="cookiecheck", every=6 * 3600)
    return problems


async def cookie_loop(first_delay: int = 600, every: int = 24 * 3600):
    await asyncio.sleep(first_delay)
    while True:
        try:
            await check_cookies()
        except Exception:
            log.exception("cookie check")
        await asyncio.sleep(every)


# ------------------------------------------------------------------ database backups on this server
def backup_now() -> str:
    """Consistent copy of the live database into data/backups (keeps the newest KEEP_BACKUPS)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, datetime.now(IST).strftime("nexa-%Y%m%d-%H%M.db"))
    src, dst = sqlite3.connect(config.DB_PATH), sqlite3.connect(path)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    for old in sorted(glob.glob(os.path.join(BACKUP_DIR, "nexa-*.db")))[:-KEEP_BACKUPS]:
        try:
            os.remove(old)
        except OSError:
            pass
    return path


async def backup_loop(hour: int = 4):
    """Every day at 04:00 India time."""
    while True:
        now = datetime.now(IST)
        nxt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            path = await asyncio.to_thread(backup_now)
            log.info("database backup: %s (%.1f KB)", path, os.path.getsize(path) / 1024)
        except Exception as e:
            await alerts.alert(f"💾 <b>Daily database backup failed:</b> <code>{type(e).__name__}: {str(e)[:150]}</code>",
                               key="backup", every=6 * 3600)


def valid_backup(path: str) -> str | None:
    """None if `path` looks like a Nexa database, else the reason it does not."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
    except Exception as e:
        return f"not a SQLite database ({type(e).__name__})"
    missing = {"kv", "cookies", "groups"} - tables
    return f"missing tables: {', '.join(sorted(missing))}" if missing else None


def apply_pending_restore() -> str | None:
    """Called at startup before the database is opened: swap in a file staged by /restore."""
    staged = config.DB_PATH + ".restore"
    if not os.path.exists(staged):
        return None
    if valid_backup(staged):
        os.remove(staged)
        return None
    if os.path.exists(config.DB_PATH):
        os.replace(config.DB_PATH, config.DB_PATH + ".before-restore")
    for ext in ("-wal", "-shm"):
        try:
            os.remove(config.DB_PATH + ext)
        except OSError:
            pass
    os.replace(staged, config.DB_PATH)
    return "Database restored from the file you sent (the old one is kept as nexa.db.before-restore)."


# ------------------------------------------------------------------ heartbeat
_beat = time.monotonic()
HEARTBEAT_FILE = os.path.join(config.DATA_DIR, "heartbeat")
HANG_SECONDS = 150


async def heartbeat_loop():
    """Runs on the event loop: if the loop is frozen it stops beating and the thread below restarts the bot."""
    global _beat
    while True:
        _beat = time.monotonic()
        try:
            with open(HEARTBEAT_FILE, "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass
        await asyncio.sleep(10)


def start_hang_guard():
    def guard():
        while True:
            time.sleep(30)
            if time.monotonic() - _beat > HANG_SECONDS:
                log.critical("event loop frozen for %ss: exiting so Docker restarts the bot", HANG_SECONDS)
                os._exit(1)

    threading.Thread(target=guard, daemon=True, name="hang-guard").start()
