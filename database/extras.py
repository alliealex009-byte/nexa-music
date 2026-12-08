"""AFK status, whispers and reminders."""
import time

from database import connect

WHISPER_KEEP_DAYS = 14


# ---- AFK ----------------------------------------------------------------------------------------------
async def afk_all() -> dict[int, tuple[str, int]]:
    async with connect() as db:
        cur = await db.execute("SELECT user_id, reason, since FROM afk")
        return {u: (r or "", s) for u, r, s in await cur.fetchall()}


async def afk_set(user_id: int, reason: str):
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO afk (user_id, reason, since) VALUES (?,?,?)",
                         (user_id, reason[:200], int(time.time())))
        await db.commit()


async def afk_clear(user_id: int):
    async with connect() as db:
        await db.execute("DELETE FROM afk WHERE user_id=?", (user_id,))
        await db.commit()


# ---- whispers -----------------------------------------------------------------------------------------
async def whisper_add(chat_id: int, from_id: int, from_name: str, to_id: int, text: str) -> int:
    async with connect() as db:
        cur = await db.execute("INSERT INTO whispers (chat_id, from_id, from_name, to_id, text, ts) VALUES (?,?,?,?,?,?)",
                               (chat_id, from_id, from_name[:60], to_id, text, int(time.time())))
        await db.execute("DELETE FROM whispers WHERE ts < ?", (int(time.time()) - WHISPER_KEEP_DAYS * 86400,))
        await db.commit()
        return cur.lastrowid


async def whisper_get(wid: int):
    """(chat_id, from_id, from_name, to_id, text) or None"""
    async with connect() as db:
        cur = await db.execute("SELECT chat_id, from_id, from_name, to_id, text FROM whispers WHERE id=?", (wid,))
        return await cur.fetchone()


# ---- reminders ----------------------------------------------------------------------------------------
async def remind_add(chat_id: int, user_id: int, reply_to: int, due: int, text: str) -> int:
    async with connect() as db:
        cur = await db.execute("INSERT INTO reminders (chat_id, user_id, reply_to, due, text) VALUES (?,?,?,?,?)",
                               (chat_id, user_id, reply_to, due, text[:300]))
        await db.commit()
        return cur.lastrowid


async def remind_count(user_id: int) -> int:
    async with connect() as db:
        cur = await db.execute("SELECT COUNT(*) FROM reminders WHERE user_id=?", (user_id,))
        return (await cur.fetchone())[0]


async def remind_due(now: int | None = None):
    async with connect() as db:
        cur = await db.execute("SELECT id, chat_id, user_id, reply_to, text FROM reminders WHERE due<=?",
                               (now or int(time.time()),))
        return await cur.fetchall()


async def remind_delete(rid: int):
    async with connect() as db:
        await db.execute("DELETE FROM reminders WHERE id=?", (rid,))
        await db.commit()


async def remind_list(user_id: int):
    async with connect() as db:
        cur = await db.execute("SELECT id, due, text FROM reminders WHERE user_id=? ORDER BY due", (user_id,))
        return await cur.fetchall()
