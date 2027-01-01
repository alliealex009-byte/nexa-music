"""The song vault index: which songs are already stored in the private channel, and their Telegram file ids.
SQLite is the live copy; every record is mirrored to MongoDB (collection `vault`) when MONGO_URL is set, and a
lookup that misses locally asks MongoDB too, so a wiped VPS still finds its songs."""
import logging
import time

import config
from database import connect

log = logging.getLogger("vault")
_COLS = ("key", "song_id", "file_id", "file_unique_id", "chat_id", "message_id", "title", "artist", "duration",
         "size", "source", "plays", "created", "thumb", "bot", "full_title", "channel", "views")


def _row(r) -> dict | None:
    return dict(zip(_COLS, r)) if r else None


async def get_local(key: str) -> dict | None:
    async with connect() as db:
        cur = await db.execute(f"SELECT {','.join(_COLS)} FROM vault WHERE key=?", (key,))
        return _row(await cur.fetchone())


async def get(key: str) -> dict | None:
    async with connect() as db:
        cur = await db.execute(f"SELECT {','.join(_COLS)} FROM vault WHERE key=?", (key,))
        rec = _row(await cur.fetchone())
    if rec is None and config.MONGO_URL:
        rec = await _mongo_get(key)
        if rec:
            await put(rec, mirror=False)
    return rec


async def put(rec: dict, mirror: bool = True) -> None:
    rec = {**{c: None for c in _COLS}, **rec}
    rec["created"] = rec["created"] or int(time.time())
    rec["plays"] = rec["plays"] or 0
    async with connect() as db:
        await db.execute(f"INSERT OR REPLACE INTO vault ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                         tuple(rec[c] for c in _COLS))
        await db.commit()
    if mirror and config.MONGO_URL:
        await _mongo_put(rec)


async def all_titles() -> list[tuple[str, str, str]]:
    async with connect() as db:
        cur = await db.execute("SELECT key, COALESCE(title,''), COALESCE(artist,'') FROM vault WHERE key NOT LIKE 'n:%'")
        return await cur.fetchall()


async def forget_many(keys: list[str]) -> None:
    """Drop records (and their same-song alias rows) here and in the shared MongoDB. Posts in the channel stay."""
    file_ids = []
    async with connect() as db:
        for k in keys:
            cur = await db.execute("SELECT file_id FROM vault WHERE key=?", (k,))
            row = await cur.fetchone()
            if row and row[0]:
                file_ids.append(row[0])
        for k in keys:
            await db.execute("DELETE FROM vault_query WHERE key=?", (k,))
            await db.execute("DELETE FROM vault WHERE key LIKE 'n:%' AND file_id IN (SELECT file_id FROM vault WHERE key=?)", (k,))
            await db.execute("DELETE FROM vault WHERE key=?", (k,))
        await db.commit()
    if config.MONGO_URL:
        try:
            col = await _mongo_col()
            await col.delete_many({"_id": {"$in": keys}})
            if file_ids:  # the same-song alias rows (n:...) point at the same file: they go too
                await col.delete_many({"file_id": {"$in": file_ids}})
        except Exception as e:  # noqa: BLE001
            log.info("Mongo vault delete failed: %s", type(e).__name__)


async def forget(key: str) -> None:
    """A stored file that Telegram no longer finds (channel cleaned out): drop the record so it is stored again."""
    async with connect() as db:
        await db.execute("DELETE FROM vault WHERE key=?", (key,))
        await db.execute("DELETE FROM vault_query WHERE key=?", (key,))
        await db.commit()


async def touch(key: str) -> None:
    async with connect() as db:
        await db.execute("UPDATE vault SET plays = plays + 1 WHERE key=?", (key,))
        await db.commit()


async def search(words: list[str], limit: int = 5) -> list[dict]:
    """Stored songs whose title, artist, full title or channel contain every word (most played first). Alias rows are skipped."""
    if not words:
        return []
    where = " AND ".join("LOWER(COALESCE(title,'') || ' ' || COALESCE(artist,'') || ' ' || COALESCE(full_title,'') || ' ' "
                         "|| COALESCE(channel,'')) LIKE ?" for _ in words)
    args = [f"%{w.lower()}%" for w in words]
    async with connect() as db:
        cur = await db.execute(f"SELECT {','.join(_COLS)} FROM vault WHERE key NOT LIKE 'n:%' AND {where} "
                               "ORDER BY plays DESC, created DESC LIMIT ?", (*args, limit))
        return [_row(r) for r in await cur.fetchall()]


async def query_get(q: str) -> str | None:
    """The song key a typed request was answered with before (so the same request needs no search at all)."""
    async with connect() as db:
        cur = await db.execute("SELECT key FROM vault_query WHERE q=?", (q,))
        row = await cur.fetchone()
        if row:
            await db.execute("UPDATE vault_query SET hits = hits + 1 WHERE q=?", (q,))
            await db.commit()
    return row[0] if row else None


async def query_put(q: str, key: str) -> None:
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO vault_query (q, key, hits, created) VALUES (?,?,0,?)", (q, key, int(time.time())))
        await db.commit()


async def query_forget_key(key: str) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM vault_query WHERE key=?", (key,))
        await db.commit()


async def query_delete(q: str) -> int:
    async with connect() as db:
        cur = await db.execute("DELETE FROM vault_query WHERE q=?", (q,))
        await db.commit()
        return cur.rowcount or 0


async def stats() -> dict:
    async with connect() as db:
        cur = await db.execute("SELECT COUNT(*), COALESCE(SUM(size),0), COALESCE(SUM(plays),0) FROM vault WHERE key NOT LIKE 'n:%'")
        n, size, plays = await cur.fetchone()
    return {"songs": n, "bytes": size, "plays": plays}


async def _mongo_col():
    from services import mongo_backup  # the one shared client of this process

    return mongo_backup.runtime_client()[config.MONGO_DB]["vault"]


async def _mongo_get(key: str) -> dict | None:
    try:
        doc = await (await _mongo_col()).find_one({"_id": key})
    except Exception as e:  # noqa: BLE001
        log.info("Mongo vault lookup failed: %s", type(e).__name__)
        return None
    if not doc:
        return None
    doc["key"] = doc.pop("_id")
    return {c: doc.get(c) for c in _COLS}


async def mongo_pull(since: int, limit: int = 500) -> list[dict]:
    """Records another bot (the second-VPS worker) added to the shared MongoDB index after `since`."""
    try:
        cur = (await _mongo_col()).find({"created": {"$gt": since}}).sort("created", 1).limit(limit)
        docs = [d async for d in cur]
    except Exception as e:  # noqa: BLE001
        log.info("Mongo vault sync failed: %s", type(e).__name__)
        return []
    out = []
    for doc in docs:
        doc["key"] = doc.pop("_id")
        out.append({c: doc.get(c) for c in _COLS})
    return out


async def _mongo_put(rec: dict) -> None:
    try:
        doc = {c: rec[c] for c in _COLS if c != "key"}
        await (await _mongo_col()).update_one({"_id": rec["key"]}, {"$set": doc}, upsert=True)
    except Exception as e:  # noqa: BLE001
        log.info("Mongo vault write failed: %s", type(e).__name__)
