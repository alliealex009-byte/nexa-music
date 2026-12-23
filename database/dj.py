"""Smart DJ storage (SQLite): listening events, personal profiles, per-group sessions. All times are UTC epoch seconds."""
import json
import time

from database import connect

DEDUP_SECONDS = 3600  # the same person repeating the same signal on the same song within an hour counts once


async def add_event(user_id: int, chat_id: int, key: str, title: str, event: str, frac: float = 1.0) -> bool:
    """False when it was a repeat (ignored): repeated taps must not inflate a preference."""
    now = int(time.time())
    async with connect() as db:
        cur = await db.execute("SELECT 1 FROM dj_events WHERE user_id=? AND track_key=? AND event=? AND ts>? LIMIT 1",
                               (user_id, key, event, now - DEDUP_SECONDS))
        if await cur.fetchone():
            return False
        await db.execute("INSERT INTO dj_events (user_id, chat_id, track_key, title, event, frac, ts) VALUES (?,?,?,?,?,?,?)",
                         (user_id, chat_id, key, title[:200], event, float(frac), now))
        await db.commit()
    return True


async def active_users(chat_id: int, minutes: int = 30) -> dict[int, int]:
    """user id -> number of signals in the last `minutes` (people who never interact simply don't appear: silence != dislike)."""
    async with connect() as db:
        cur = await db.execute("SELECT user_id, COUNT(*) FROM dj_events WHERE chat_id=? AND ts>? AND user_id!=0 GROUP BY user_id",
                               (chat_id, int(time.time()) - minutes * 60))
        return {r[0]: r[1] for r in await cur.fetchall()}


async def get_profile(user_id: int) -> dict | None:
    async with connect() as db:
        cur = await db.execute("SELECT data, optout FROM dj_profiles WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
    if not row:
        return None
    d = json.loads(row[0] or "{}")
    d["optout"] = bool(row[1])
    return d


async def put_profile(user_id: int, data: dict) -> None:
    opt = 1 if data.pop("optout", False) else 0
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO dj_profiles (user_id, data, optout, updated) VALUES (?,?,?,?)",
                         (user_id, json.dumps(data), opt, int(time.time())))
        await db.commit()


async def delete_profile(user_id: int, keep_optout: bool = False) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM dj_events WHERE user_id=?", (user_id,))
        if keep_optout:
            await db.execute("INSERT OR REPLACE INTO dj_profiles (user_id, data, optout, updated) VALUES (?, '{}', 1, ?)",
                             (user_id, int(time.time())))
        else:
            await db.execute("DELETE FROM dj_profiles WHERE user_id=?", (user_id,))
        await db.commit()


async def get_group(chat_id: int) -> dict:
    async with connect() as db:
        cur = await db.execute("SELECT data FROM dj_groups WHERE chat_id=?", (chat_id,))
        row = await cur.fetchone()
    return json.loads(row[0]) if row and row[0] else {}


async def put_group(chat_id: int, data: dict) -> None:
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO dj_groups (chat_id, data, updated) VALUES (?,?,?)",
                         (chat_id, json.dumps(data), int(time.time())))
        await db.commit()


async def reset_group(chat_id: int) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM dj_events WHERE chat_id=?", (chat_id,))
        await db.execute("DELETE FROM dj_groups WHERE chat_id=?", (chat_id,))
        await db.commit()


async def purge(days: int = 90) -> int:
    """Retention: old events are not kept."""
    async with connect() as db:
        cur = await db.execute("DELETE FROM dj_events WHERE ts<?", (int(time.time()) - days * 86400,))
        await db.commit()
        return cur.rowcount or 0
