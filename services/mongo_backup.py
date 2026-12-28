"""MongoDB snapshots of the bot's SQLite database (keys, proxies, cookies, helpers, settings, playlists, users).

SQLite stays the live database (fast, no network on every command). Every BACKUP_INTERVAL_MINUTES a consistent copy
is gzipped and stored in MongoDB; when the bot starts with no local database (new VPS, wiped volume) the latest
snapshot is restored automatically. Needs MONGO_URL in .env (a free Atlas M0 cluster is plenty).
"""
import asyncio
import gzip
import hashlib
import logging
import os
import sqlite3
import tempfile
import time

import config

log = logging.getLogger("backup")

CHUNK = 4 * 1024 * 1024
COLLECTION = "snapshots"
status = {"last_ok": None, "last_error": "", "size": 0, "restored": False}
_last_hash = ""


def enabled() -> bool:
    return bool(config.MONGO_URL)


# ONE MongoDB client for the whole process. Every module (vault index, locks, queue, trending, backups) uses it, so the number
# of connections this process holds is fixed (<= MONGO_MAX_POOL + a few monitoring links), however many songs or users there are.
_runtime_client = None
_stats = {"created": 0, "closed": 0, "errors": 0, "last_error": "", "last_ping_ms": None, "last_ping_ok": None}


def runtime_client():
    global _runtime_client
    if _runtime_client is None:
        from pymongo import AsyncMongoClient

        _runtime_client = AsyncMongoClient(
            config.MONGO_URL,
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=8000,
            maxPoolSize=max(2, int(config.MONGO_MAX_POOL)),
            minPoolSize=0,
            maxConnecting=2,
            maxIdleTimeMS=60000,  # idle connections are given back after a minute
            appName="nexa-worker" if config.WORKER_MODE else "nexa-main",
        )
        _stats["created"] += 1
    return _runtime_client


async def close_runtime_client():
    global _runtime_client
    client, _runtime_client = _runtime_client, None
    if client is not None:
        try:
            await client.close()
        finally:
            _stats["closed"] += 1


def _client():
    """Kept for the modules that already call it: it is the shared client (never a new one; never close it yourself)."""
    return runtime_client()


def note_error(e: Exception):
    _stats["errors"] += 1
    _stats["last_error"] = f"{type(e).__name__}: {str(e)[:80]}"


async def diagnostics() -> dict:
    """Safe to show: no address, user name or password. Pings MongoDB and measures one real read."""
    out = {"configured": bool(config.MONGO_URL), "role": "worker" if config.WORKER_MODE else "main", "max_pool": int(config.MONGO_MAX_POOL),
           "min_pool": 0, "max_connecting": 2, "clients_created": _stats["created"], "clients_closed": _stats["closed"],
           "client_open": _runtime_client is not None, "errors": _stats["errors"], "last_error": _stats["last_error"]}
    if not config.MONGO_URL:
        return out
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(runtime_client().admin.command("ping"), 10)
        out["ping_ms"] = round((time.perf_counter() - t0) * 1000)
        t1 = time.perf_counter()
        await asyncio.wait_for(runtime_client()[config.MONGO_DB][COLLECTION].find_one({"_id": "meta"}), 10)
        out["read_ms"] = round((time.perf_counter() - t1) * 1000)
        out["ping_ok"] = True
    except Exception as e:  # noqa: BLE001
        note_error(e)
        out.update(ping_ok=False, error=f"{type(e).__name__}: {str(e)[:80]}")
    _stats["last_ping_ok"] = out.get("ping_ok")
    return out


def _dump() -> bytes:
    """Consistent gzipped copy of the live database (safe while the bot is writing)."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(config.DB_PATH)
        dst = sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        with open(tmp, "rb") as f:
            return gzip.compress(f.read(), 6)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


async def backup_now(force: bool = False) -> str:
    """Returns a short result text. Skips when nothing changed since the last snapshot (unless forced)."""
    global _last_hash
    if not enabled():
        return "MongoDB is not configured (set MONGO_URL in .env)."
    if not os.path.exists(config.DB_PATH):
        return "No local database yet."
    client = runtime_client()
    try:
        blob = await asyncio.to_thread(_dump)
        digest = hashlib.sha256(blob).hexdigest()
        if digest == _last_hash and not force:
            return "Unchanged since the last snapshot."
        col = client[config.MONGO_DB][COLLECTION]
        version = int(time.time())
        parts = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)] or [b""]
        for n, part in enumerate(parts):
            await col.replace_one({"_id": f"{version}:{n}"}, {"_id": f"{version}:{n}", "v": version, "n": n, "data": part},
                                  upsert=True)
        await col.replace_one({"_id": "meta"}, {"_id": "meta", "v": version, "parts": len(parts), "sha": digest,
                                                "size": len(blob), "at": version}, upsert=True)
        await col.delete_many({"v": {"$lt": version}})  # drop older snapshots
        _last_hash = digest
        status.update(last_ok=version, last_error="", size=len(blob))
        return f"Snapshot saved ({len(blob) / 1024:.0f} KB)."
    except Exception as e:
        status["last_error"] = type(e).__name__
        log.warning("backup failed: %s", e)
        return f"Backup failed ({type(e).__name__}). Check MONGO_URL and Atlas Network Access (allow this server's IP)."
    finally:
        pass  # the shared client stays open (it is closed once, at shutdown)


async def restore_if_missing() -> str | None:
    """Called before the database is opened. Restores the newest snapshot only when there is no local database."""
    if not enabled():
        return None
    if os.path.exists(config.DB_PATH) and os.path.getsize(config.DB_PATH) > 0:
        return None
    client = runtime_client()
    try:
        col = client[config.MONGO_DB][COLLECTION]
        meta = await col.find_one({"_id": "meta"})
        if not meta:
            return None
        chunks = [d async for d in col.find({"v": meta["v"]}).sort("n", 1) if "data" in d]
        blob = b"".join(d["data"] for d in chunks)
        if hashlib.sha256(blob).hexdigest() != meta["sha"]:
            log.error("snapshot checksum mismatch; not restoring")
            return "Snapshot in MongoDB is damaged; starting empty."
        os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
        with open(config.DB_PATH, "wb") as f:
            f.write(gzip.decompress(blob))
        os.chmod(config.DB_PATH, 0o600)
        status["restored"] = True
        return f"Restored your data from the MongoDB snapshot of {time.strftime('%Y-%m-%d %H:%M', time.gmtime(meta['at']))} UTC."
    except Exception as e:
        log.warning("restore failed: %s", e)
        return f"Couldn't restore from MongoDB ({type(e).__name__}); starting empty."
    finally:
        pass  # the shared client stays open (it is closed once, at shutdown)


def describe() -> str:
    if not enabled():
        return "💾 <b>Backup</b>\nMongoDB is <b>not configured</b>. Put <code>MONGO_URL=...</code> in .env and restart."
    when = (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(status["last_ok"])) if status["last_ok"] else "not yet")
    err = f"\n⚠️ Last error: {status['last_error']}" if status["last_error"] else ""
    return (f"💾 <b>MongoDB backup</b>\nEvery {config.BACKUP_INTERVAL_MINUTES} min · last snapshot: {when} "
            f"({status['size'] / 1024:.0f} KB){err}\nOn a fresh server the newest snapshot is restored automatically.")


async def _loop():
    await asyncio.sleep(60)
    while True:
        try:
            await backup_now()
        except Exception:
            log.exception("backup loop")
        await asyncio.sleep(max(5, config.BACKUP_INTERVAL_MINUTES) * 60)


def start():
    if enabled():
        return asyncio.get_event_loop().create_task(_loop())


if __name__ == "__main__":  # python -m services.mongo_backup [backup|restore]
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "backup"
    if cmd == "restore":
        if os.path.exists(config.DB_PATH):
            os.rename(config.DB_PATH, config.DB_PATH + ".old")
        print(asyncio.run(restore_if_missing()))
    else:
        print(asyncio.run(backup_now(force=True)))
