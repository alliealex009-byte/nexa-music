"""Search results kept in the database, so the same song asked again after a restart costs no YouTube quota."""
import json
import random
import time

from database import connect
from services.models import Track

TTL = 24 * 3600
_FIELDS = ("title", "url", "duration", "thumbnail", "source", "views")


async def get(key: str) -> list[Track] | None:
    async with connect() as db:
        cur = await db.execute("SELECT ts, data FROM search_cache WHERE key=?", (key,))
        row = await cur.fetchone()
    if not row or time.time() - (row[0] or 0) > TTL:
        return None
    try:
        return [Track(**{k: v for k, v in d.items() if k in _FIELDS}) for d in json.loads(row[1])] or None
    except Exception:  # noqa: BLE001
        return None


async def put(key: str, tracks: list[Track]) -> None:
    data = json.dumps([{k: getattr(t, k) for k in _FIELDS} for t in tracks])
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO search_cache (key, ts, data) VALUES (?, ?, ?)", (key, int(time.time()), data))
        if random.random() < 0.03:  # now and then drop what is too old to be used
            await db.execute("DELETE FROM search_cache WHERE ts < ?", (int(time.time()) - 2 * TTL,))
        await db.commit()


async def get_json(key: str):
    """Any small JSON value (video details) stored under `key`, or None when missing / older than 24 h."""
    async with connect() as db:
        cur = await db.execute("SELECT ts, data FROM search_cache WHERE key=?", (key,))
        row = await cur.fetchone()
    if not row or time.time() - (row[0] or 0) > TTL:
        return None
    try:
        return json.loads(row[1])
    except Exception:  # noqa: BLE001
        return None


async def put_json(key: str, value) -> None:
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO search_cache (key, ts, data) VALUES (?, ?, ?)",
                         (key, int(time.time()), json.dumps(value)))
        await db.commit()
