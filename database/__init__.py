import os

import aiosqlite

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT,
    joined_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS groups (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    admin_only INTEGER DEFAULT 1,
    loop INTEGER DEFAULT 0,
    volume INTEGER DEFAULT 100,
    added_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    UNIQUE(user_id, name)
);
CREATE TABLE IF NOT EXISTS playlist_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL,
    title TEXT,
    url TEXT,
    duration INTEGER
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    api_key TEXT UNIQUE NOT NULL,
    added_at TEXT DEFAULT CURRENT_TIMESTAMP,
    exhausted_until TEXT,
    invalid INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS proxies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT UNIQUE NOT NULL,
    fails INTEGER DEFAULT 0,
    latency_ms INTEGER,
    checked_at TEXT,
    added_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS cookies (
    service TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS helper_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session TEXT NOT NULL UNIQUE,
    added_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS auth_users (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER,
    user_name TEXT,
    title TEXT,
    url TEXT,
    duration INTEGER,
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS plays_chat ON plays(chat_id, ts);
CREATE INDEX IF NOT EXISTS plays_user ON plays(user_id, ts);
CREATE TABLE IF NOT EXISTS lyrics_cache (
    key TEXT PRIMARY KEY,
    kind TEXT,
    payload TEXT,
    updated INTEGER
);
CREATE TABLE IF NOT EXISTS afk (
    user_id INTEGER PRIMARY KEY,
    reason TEXT,
    since INTEGER
);
CREATE TABLE IF NOT EXISTS whispers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    from_id INTEGER,
    from_name TEXT,
    to_id INTEGER,
    text TEXT,
    ts INTEGER
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    user_id INTEGER,
    reply_to INTEGER,
    due INTEGER,
    text TEXT
);
CREATE TABLE IF NOT EXISTS search_cache (
    key TEXT PRIMARY KEY,
    ts INTEGER,
    data TEXT
);
CREATE TABLE IF NOT EXISTS dj_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    track_key TEXT,
    title TEXT,
    event TEXT,
    frac REAL,
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS dj_events_chat ON dj_events(chat_id, ts);
CREATE INDEX IF NOT EXISTS dj_events_user ON dj_events(user_id, ts);
CREATE TABLE IF NOT EXISTS dj_profiles (
    user_id INTEGER PRIMARY KEY,
    data TEXT,
    optout INTEGER DEFAULT 0,
    updated INTEGER
);
CREATE TABLE IF NOT EXISTS dj_groups (
    chat_id INTEGER PRIMARY KEY,
    data TEXT,
    updated INTEGER
);
CREATE TABLE IF NOT EXISTS vault (
    key TEXT PRIMARY KEY,
    song_id TEXT,
    file_id TEXT,
    file_unique_id TEXT,
    chat_id INTEGER,
    message_id INTEGER,
    title TEXT,
    artist TEXT,
    duration INTEGER,
    size INTEGER,
    source TEXT,
    plays INTEGER DEFAULT 0,
    created INTEGER
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS emoji_ids (
    name TEXT PRIMARY KEY,
    emoji_id TEXT NOT NULL
);
"""

# Settings added after the first release; existing databases get them via ALTER TABLE.
GROUP_COLUMNS = {
    "auto_pause": "INTEGER DEFAULT 1",
    "play_mode": "TEXT DEFAULT 'everyone'",
    "delete_commands": "INTEGER DEFAULT 0",
    "auto_delete": "INTEGER DEFAULT 0",
    "silent": "INTEGER DEFAULT 0",
    "language": "TEXT DEFAULT 'en'",
    "autoplay": "INTEGER DEFAULT 0",
    "idle_stop": "INTEGER DEFAULT 1",
    "lyrics": "INTEGER DEFAULT 0",
    "karaoke": "INTEGER DEFAULT 0",
    "welcome": "INTEGER DEFAULT 0",
    "join_accept": "INTEGER DEFAULT 0",
    "vc_alerts": "INTEGER DEFAULT 0",
    "taste_autoplay": "INTEGER DEFAULT 1",
    "kind": "TEXT DEFAULT 'group'",
}


async def init_db():
    folder = os.path.dirname(config.DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    async with aiosqlite.connect(config.DB_PATH, timeout=30) as db:
        try:
            await db.execute("PRAGMA journal_mode=WAL")  # readers and one writer no longer block each other (stays set in the file)
        except Exception:  # noqa: BLE001
            pass
        await db.executescript(SCHEMA)
        cur = await db.execute("PRAGMA table_info(groups)")
        have = {row[1] for row in await cur.fetchall()}
        for column, decl in GROUP_COLUMNS.items():
            if column not in have:
                await db.execute(f"ALTER TABLE groups ADD COLUMN {column} {decl}")
        cur = await db.execute("PRAGMA table_info(helper_sessions)")
        if "proxy" not in {row[1] for row in await cur.fetchall()}:
            await db.execute("ALTER TABLE helper_sessions ADD COLUMN proxy TEXT")
        cur = await db.execute("PRAGMA table_info(vault)")
        if "thumb" not in {row[1] for row in await cur.fetchall()}:
            await db.execute("ALTER TABLE vault ADD COLUMN thumb TEXT")
        cur = await db.execute("PRAGMA table_info(vault)")
        if "bot" not in {row[1] for row in await cur.fetchall()}:
            await db.execute("ALTER TABLE vault ADD COLUMN bot TEXT")
        for col, decl in (("full_title", "TEXT"), ("channel", "TEXT"), ("views", "INTEGER")):
            cur = await db.execute("PRAGMA table_info(vault)")
            if col not in {row[1] for row in await cur.fetchall()}:
                await db.execute(f"ALTER TABLE vault ADD COLUMN {col} {decl}")
        await db.execute("CREATE TABLE IF NOT EXISTS vault_query (q TEXT PRIMARY KEY, key TEXT NOT NULL, hits INTEGER DEFAULT 0, created INTEGER)")
        cur = await db.execute("SELECT value FROM kv WHERE key = 'sc_purge_v97'")
        if not await cur.fetchone():  # one time: old remembered searches are dropped (the vault remembers requests now)
            await db.execute("DELETE FROM search_cache")
            await db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('sc_purge_v97', '1')")
        cur = await db.execute("SELECT value FROM kv WHERE key = 'vq_purge_v115'")
        if not await cur.fetchone():  # one time: remembered typed requests are dropped (some had locked in a wrong song)
            await db.execute("DELETE FROM vault_query")
            await db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('vq_purge_v115', '1')")
        cur = await db.execute("SELECT value FROM kv WHERE key = 'defaults_v8'")
        if not await cur.fetchone():  # one time: silent + delete commands on; auto-delete and autoplay off
            await db.execute("UPDATE groups SET silent = 1, delete_commands = 1, auto_delete = 0, autoplay = 0")
            await db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('defaults_v8', '1')")
        cur = await db.execute("SELECT value FROM kv WHERE key = 'defaults_v9'")
        if not await cur.fetchone():  # one time: confirmations on (they clean themselves up); admins can switch them off
            await db.execute("UPDATE groups SET silent = 0")
            await db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('defaults_v9', '1')")
        await db.commit()
    try:  # the DB holds API keys, proxy logins and cookies
        os.chmod(config.DB_PATH, 0o600)
    except OSError:
        pass


def connect():
    return aiosqlite.connect(config.DB_PATH, timeout=30)  # wait up to 30 s for another writer instead of failing at 5 s
