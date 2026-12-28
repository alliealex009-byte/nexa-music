"""The catalogue: every song the service has seen, with the id each provider uses for it ("your own track database").

SQLite by default (file in the data folder). MongoCatalog is the same interface on MongoDB for a bigger setup."""
import asyncio
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from search_api.models import clean


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SqliteCatalog:
    def __init__(self, path: str = ""):
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path or ":memory:", check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS tracks (track_id TEXT PRIMARY KEY, title TEXT, artist TEXT, "
                            "duration INTEGER, thumbnail TEXT, providers TEXT, last_verified TEXT, search_text TEXT, plays INTEGER DEFAULT 0)")
            self.db.commit()

    def _upsert(self, hits: list[dict]):
        with self.lock:
            for h in hits:
                row = self.db.execute("SELECT providers, plays FROM tracks WHERE track_id=?", (h["track_id"],)).fetchone()
                providers = json.loads(row[0]) if row else {}
                providers[h["provider"]] = h.get("provider_id") or h.get("url") or ""
                text = clean(f"{h.get('artist', '')} {h['title']}")
                self.db.execute(
                    "INSERT INTO tracks (track_id, title, artist, duration, thumbnail, providers, last_verified, search_text, plays) "
                    "VALUES (?,?,?,?,?,?,?,?,0) ON CONFLICT(track_id) DO UPDATE SET title=excluded.title, "
                    "duration=CASE WHEN excluded.duration>0 THEN excluded.duration ELSE tracks.duration END, "
                    "thumbnail=CASE WHEN excluded.thumbnail!='' THEN excluded.thumbnail ELSE tracks.thumbnail END, "
                    "providers=excluded.providers, last_verified=excluded.last_verified, search_text=excluded.search_text",
                    (h["track_id"], h["title"], h.get("artist", ""), int(h.get("duration") or 0), h.get("thumbnail", ""),
                     json.dumps(providers), _now(), text))
            self.db.commit()

    def _row(self, r) -> dict:
        return {"track_id": r[0], "title": r[1], "artist": r[2], "duration": r[3], "thumbnail": r[4],
                "providers": json.loads(r[5] or "{}"), "last_verified": r[6]}

    def _get(self, track_id: str):
        with self.lock:
            r = self.db.execute("SELECT track_id,title,artist,duration,thumbnail,providers,last_verified FROM tracks WHERE track_id=?",
                                (track_id,)).fetchone()
        return self._row(r) if r else None

    def _find(self, text: str, limit: int):
        words = [w for w in clean(text).split() if w][:6]
        if not words:
            return []
        where = " AND ".join("search_text LIKE ?" for _ in words)
        with self.lock:
            rows = self.db.execute(
                f"SELECT track_id,title,artist,duration,thumbnail,providers,last_verified FROM tracks WHERE {where} "
                "ORDER BY plays DESC, last_verified DESC LIMIT ?", [f"%{w}%" for w in words] + [limit]).fetchall()
        return [self._row(r) for r in rows]

    def _count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]

    async def upsert(self, hits: list[dict]):
        if hits:
            await asyncio.to_thread(self._upsert, hits)

    async def get(self, track_id: str):
        return await asyncio.to_thread(self._get, track_id)

    async def find(self, text: str, limit: int = 5):
        return await asyncio.to_thread(self._find, text, limit)

    async def count(self) -> int:
        return await asyncio.to_thread(self._count)


class MongoCatalog:
    """The same catalogue on MongoDB (pymongo). Not covered by the automated tests here (no MongoDB available):
    check it once on your server with `python -m search_api.selfcheck`."""

    def __init__(self, url: str, db: str = "nexa", collection: str = "tracks"):
        from pymongo import MongoClient  # imported here so the service runs without pymongo

        self.col = MongoClient(url, serverSelectionTimeoutMS=3000, maxPoolSize=3, minPoolSize=0, maxIdleTimeMS=60000)[db][collection]
        self.col.create_index("search_text")

    def _upsert(self, hits):
        for h in hits:
            self.col.update_one(
                {"_id": h["track_id"]},
                {"$set": {"title": h["title"], "artist": h.get("artist", ""), "duration": int(h.get("duration") or 0),
                          "thumbnail": h.get("thumbnail", ""), "last_verified": _now(),
                          "search_text": clean(f"{h.get('artist', '')} {h['title']}"),
                          f"providers.{h['provider']}": h.get("provider_id") or h.get("url") or ""}},
                upsert=True)

    def _doc(self, d):
        return {"track_id": d["_id"], "title": d.get("title", ""), "artist": d.get("artist", ""), "duration": d.get("duration", 0),
                "thumbnail": d.get("thumbnail", ""), "providers": d.get("providers", {}), "last_verified": d.get("last_verified", "")}

    def _get(self, track_id):
        d = self.col.find_one({"_id": track_id})
        return self._doc(d) if d else None

    def _find(self, text, limit):
        words = [w for w in clean(text).split() if w][:6]
        if not words:
            return []
        q = {"$and": [{"search_text": {"$regex": w}} for w in words]}
        return [self._doc(d) for d in self.col.find(q).limit(limit)]

    async def upsert(self, hits):
        if hits:
            await asyncio.to_thread(self._upsert, hits)

    async def get(self, track_id):
        return await asyncio.to_thread(self._get, track_id)

    async def find(self, text, limit=5):
        return await asyncio.to_thread(self._find, text, limit)

    async def count(self):
        return await asyncio.to_thread(self.col.estimated_document_count)


def stale(rec: dict, max_age_hours: float) -> bool:
    try:
        t = datetime.strptime(rec["last_verified"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (time.time() - t.timestamp()) > max_age_hours * 3600
    except Exception:  # noqa: BLE001
        return True
