"""What was played: powers /top, /history and /mystats."""
import time

from database import connect

KEEP_DAYS = 90


async def record(chat_id: int, user_id: int, user_name: str, title: str, url: str, duration: int):
    async with connect() as db:
        await db.execute("INSERT INTO plays (chat_id, user_id, user_name, title, url, duration, ts) VALUES (?,?,?,?,?,?,?)",
                         (chat_id, user_id or 0, user_name or "", title[:200], url or "", duration or 0, int(time.time())))
        if time.time() % 50 < 1:  # now and then: forget very old rows
            await db.execute("DELETE FROM plays WHERE ts < ?", (int(time.time()) - KEEP_DAYS * 86400,))
        await db.commit()


async def top_chat(chat_id: int, days: int = 30, limit: int = 10):
    async with connect() as db:
        cur = await db.execute(
            "SELECT title, COUNT(*) c FROM plays WHERE chat_id=? AND ts>? GROUP BY LOWER(title) "
            "ORDER BY c DESC, MAX(ts) DESC LIMIT ?", (chat_id, int(time.time()) - days * 86400, limit))
        return await cur.fetchall()


async def recent_user(user_id: int, limit: int = 10):
    async with connect() as db:
        cur = await db.execute("SELECT title, ts FROM plays WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))
        return await cur.fetchall()


async def user_stats(user_id: int):
    """(songs, seconds, [(title, count) x3])"""
    async with connect() as db:
        cur = await db.execute("SELECT COUNT(*), COALESCE(SUM(duration),0) FROM plays WHERE user_id=?", (user_id,))
        songs, secs = await cur.fetchone()
        cur = await db.execute("SELECT title, COUNT(*) c FROM plays WHERE user_id=? GROUP BY LOWER(title) "
                               "ORDER BY c DESC LIMIT 3", (user_id,))
        return songs, secs, await cur.fetchall()


async def chat_totals(chat_id: int, days: int = 7):
    async with connect() as db:
        cur = await db.execute("SELECT COUNT(*), COALESCE(SUM(duration),0), COUNT(DISTINCT user_id) FROM plays "
                               "WHERE chat_id=? AND ts>?", (chat_id, int(time.time()) - days * 86400))
        return await cur.fetchone()


async def last_chat(chat_id: int):
    """(title, url) of the song that started most recently in this chat."""
    async with connect() as db:
        cur = await db.execute("SELECT title, url FROM plays WHERE chat_id=? ORDER BY id DESC LIMIT 1", (chat_id,))
        return await cur.fetchone()


async def liked_chat(chat_id: int, days: int = 60, limit: int = 40):
    """(title, url, duration) of this chat's songs, the most-played first - the group's own taste."""
    async with connect() as db:
        cur = await db.execute(
            "SELECT title, url, MAX(duration), COUNT(*) c FROM plays WHERE chat_id=? AND ts>? AND url LIKE 'http%' "
            "GROUP BY url ORDER BY c DESC, MAX(id) DESC LIMIT ?", (chat_id, int(time.time()) - days * 86400, limit))
        return [(r[0], r[1], r[2] or 0) for r in await cur.fetchall()]


async def top_listeners(chat_id: int, days: int = 30, limit: int = 3):
    """(name, songs requested) of the people who asked for the most songs in this chat."""
    async with connect() as db:
        cur = await db.execute(
            "SELECT MAX(user_name), COUNT(*) c FROM plays WHERE chat_id=? AND ts>? AND user_id>0 "
            "GROUP BY user_id ORDER BY c DESC LIMIT ?", (chat_id, int(time.time()) - days * 86400, limit))
        return [(r[0] or "User", r[1]) for r in await cur.fetchall()]


async def taste_rows(chat_id: int = 0, user_id: int = 0, days: int = 60, limit: int = 200):
    """(title, url, duration, times requested, last time) for one chat or one person. Autoplay's own songs (user 0) are
    left out, so a taste profile learns only from what people chose."""
    where, arg = ("chat_id=?", chat_id) if chat_id else ("user_id=?", user_id)
    async with connect() as db:
        cur = await db.execute(
            f"SELECT MAX(title), url, MAX(duration), COUNT(*), MAX(ts) FROM plays WHERE {where} AND ts>? AND user_id>0 "
            "AND url != '' GROUP BY url ORDER BY COUNT(*) DESC, MAX(ts) DESC LIMIT ?",
            (arg, int(time.time()) - days * 86400, limit))
        return [(r[0], r[1], r[2] or 0, r[3], r[4]) for r in await cur.fetchall()]


async def top_global(days: int = 14, limit: int = 60):
    """The most played song titles across every group (what the search service pre-indexes)."""
    async with connect() as db:
        cur = await db.execute("SELECT title, COUNT(*) c FROM plays WHERE ts>? AND user_id != 0 GROUP BY LOWER(title) "
                               "ORDER BY c DESC LIMIT ?", (int(time.time()) - days * 86400, limit))
        return [r[0] for r in await cur.fetchall()]


async def recent_chat(chat_id: int, hours: int = 12, limit: int = 150):
    """(title, url) of what this chat played lately - survives restarts, unlike the in-memory 'played' lists."""
    async with connect() as db:
        cur = await db.execute("SELECT title, url FROM plays WHERE chat_id=? AND ts>? ORDER BY ts DESC LIMIT ?",
                               (chat_id, int(time.time()) - hours * 3600, limit))
        return [(r[0] or "", r[1] or "") for r in await cur.fetchall()]
