"""API keys, daily limits and per-minute rate limits (SQLite, thread safe)."""
import hashlib
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._recent: dict[int, deque] = defaultdict(deque)  # key id -> request times in the last minute
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, key_hash TEXT UNIQUE, prefix TEXT,
                    daily_limit INTEGER, rpm INTEGER, disabled INTEGER DEFAULT 0, created INTEGER);
                CREATE TABLE IF NOT EXISTS usage (key_id INTEGER, day TEXT, count INTEGER DEFAULT 0,
                    PRIMARY KEY (key_id, day));
            """)
            self._db.commit()

    # ---- key management ----------------------------------------------------------------------------
    def create_key(self, name: str, daily_limit: int = 500, rpm: int = 30) -> str:
        key = "yta_" + secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute("INSERT INTO keys (name, key_hash, prefix, daily_limit, rpm, created) VALUES (?,?,?,?,?,?)",
                             (name[:60], _hash(key), key[:8], daily_limit, rpm, int(time.time())))
            self._db.commit()
        return key  # shown once; only the hash is stored

    def list_keys(self) -> list[dict]:
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            rows = self._db.execute("""SELECT k.id, k.name, k.prefix, k.daily_limit, k.rpm, k.disabled, k.created,
                                       COALESCE(u.count, 0) FROM keys k LEFT JOIN usage u ON u.key_id=k.id AND u.day=?
                                       ORDER BY k.id""", (day,)).fetchall()
        return [dict(id=r[0], name=r[1], prefix=r[2], daily_limit=r[3], rpm=r[4], disabled=bool(r[5]), created=r[6],
                     used_today=r[7]) for r in rows]

    def set_disabled(self, key_id: int, disabled: bool) -> bool:
        with self._lock:
            cur = self._db.execute("UPDATE keys SET disabled=? WHERE id=?", (1 if disabled else 0, key_id))
            self._db.commit()
            return cur.rowcount > 0

    def set_limits(self, key_id: int, daily_limit: int | None = None, rpm: int | None = None) -> bool:
        with self._lock:
            if daily_limit is not None:
                self._db.execute("UPDATE keys SET daily_limit=? WHERE id=?", (daily_limit, key_id))
            if rpm is not None:
                self._db.execute("UPDATE keys SET rpm=? WHERE id=?", (rpm, key_id))
            self._db.commit()
            return self._db.execute("SELECT 1 FROM keys WHERE id=?", (key_id,)).fetchone() is not None

    def delete_key(self, key_id: int) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM keys WHERE id=?", (key_id,))
            self._db.execute("DELETE FROM usage WHERE key_id=?", (key_id,))
            self._db.commit()
            return cur.rowcount > 0

    # ---- request checks ----------------------------------------------------------------------------
    def authenticate(self, key: str) -> dict | None:
        if not key:
            return None
        with self._lock:
            r = self._db.execute("SELECT id, name, daily_limit, rpm, disabled FROM keys WHERE key_hash=?", (_hash(key),)).fetchone()
        if not r or r[4]:
            return None
        return {"id": r[0], "name": r[1], "daily_limit": r[2], "rpm": r[3]}

    def usage_total(self, key_id: int) -> int:
        with self._lock:
            r = self._db.execute("SELECT COALESCE(SUM(count), 0) FROM usage WHERE key_id=?", (key_id,)).fetchone()
        return r[0] if r else 0

    def usage_today(self, key_id: int) -> int:
        with self._lock:
            r = self._db.execute("SELECT count FROM usage WHERE key_id=? AND day=?", (key_id, time.strftime("%Y-%m-%d"))).fetchone()
        return r[0] if r else 0

    def rate_ok(self, row: dict) -> bool:
        """Per-minute limit (not counted against the day)."""
        now = time.time()
        with self._lock:
            q = self._recent[row["id"]]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= row["rpm"]:
                return False
            q.append(now)
            return True

    def charge(self, row: dict) -> bool:
        """Use one of today's requests. False when the daily limit is reached."""
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO usage (key_id, day, count) VALUES (?,?,0)", (row["id"], day))
            used = self._db.execute("SELECT count FROM usage WHERE key_id=? AND day=?", (row["id"], day)).fetchone()[0]
            if used >= row["daily_limit"]:
                return False
            self._db.execute("UPDATE usage SET count=count+1 WHERE key_id=? AND day=?", (row["id"], day))
            self._db.commit()
            return True
