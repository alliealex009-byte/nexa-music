"""Tests for services/ytm_trending.py with fake MongoDB collections, a fake YouTube Music client and a fake Telegram send.
Run:  python tests/test_ytm_trending.py   (or pytest)"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import importlib.util  # noqa: E402
import types  # noqa: E402

for _m in ("dotenv", "yt_dlp", "aiohttp", "pymongo", "aiosqlite"):  # stand-ins only where a library is not installed here
    if importlib.util.find_spec(_m) is None:
        sys.modules[_m] = types.ModuleType(_m)
sys.modules["dotenv"].load_dotenv = getattr(sys.modules["dotenv"], "load_dotenv", lambda *a, **k: None)
if not hasattr(sys.modules["aiohttp"], "ClientSession"):
    sys.modules["aiohttp"].__getattr__ = lambda n: type(n, (), {})
from services import ytm_trending as yt  # noqa: E402


class Dup(Exception):
    pass


class Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction=1):
        self.docs = sorted(self.docs, key=lambda d: d.get(key) or 0, reverse=direction < 0)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    async def to_list(self, n=None):
        return [dict(d) for d in self.docs[:n]]


def _match(doc, q):
    for k, v in q.items():
        if isinstance(v, dict) and "$in" in v:
            if doc.get(k) not in v["$in"]:
                return False
        elif doc.get(k) != v:
            return False
    return True


class FakeColl:
    """Just enough of a pymongo async collection; ``backing`` survives a 'restart' (a new Store on the same data)."""

    def __init__(self, backing=None, unique=None):
        self.docs = backing if backing is not None else []
        self.unique = unique

    async def create_index(self, *a, **k):
        return "ok"

    async def insert_one(self, doc):
        if self.unique and any(d.get(self.unique) == doc.get(self.unique) for d in self.docs):
            raise Dup()
        self.docs.append(dict(doc))

    def find(self, q=None):
        return Cursor([d for d in self.docs if _match(d, q or {})])

    async def find_one(self, q):
        return next((dict(d) for d in self.docs if _match(d, q)), None)

    async def update_one(self, q, upd, upsert=False):
        doc = next((d for d in self.docs if _match(d, q)), None)
        if doc is None and upsert:
            doc = dict(q)
            self.docs.append(doc)
        if doc is None:
            return types.SimpleNamespace(modified_count=0)
        for k, v in (upd.get("$set") or {}).items():
            doc[k] = v
        for k, v in (upd.get("$inc") or {}).items():
            doc[k] = doc.get(k, 0) + v
        return types.SimpleNamespace(modified_count=1)

    async def count_documents(self, q):
        return len([d for d in self.docs if _match(d, q)])


def new_store(coll_docs=None, meta_docs=None):
    return yt.Store(FakeColl(coll_docs, "video_id"), FakeColl(meta_docs), Dup)


def rec(i, title=None, artist="Artist", secs=200):
    return {"video_id": f"vid{i:08d}"[:11].ljust(11, "x"), "title": title or f"Song {i}", "artist": artist, "album": "Album",
            "duration": f"{secs // 60}:{secs % 60:02d}", "duration_seconds": secs, "thumbnail": "http://t/x.jpg"}


def run(coro):
    return asyncio.run(coro)


def fresh():
    yt.status.update(requests=0, cycles=0, last_error="")
    yt.Settings.songs_per_cycle = 10
    yt.Settings.tolerance = 5


def test_unique_insert():
    st = new_store()
    assert run(st.claim(rec(1))) is True
    assert run(st.coll.count_documents({})) == 1
    d = st.coll.docs[0]
    assert d["publication_status"] == "pending" and d["source"] == yt.SOURCE and d["published_at"] is None


def test_duplicate_video_rejected():
    st = new_store()
    assert run(st.claim(rec(1))) is True
    assert run(st.claim(rec(1))) is False
    assert len(st.coll.docs) == 1


def test_duplicate_after_restart():
    docs = []
    run(new_store(docs).claim(rec(1)))
    restarted = new_store(docs)  # new objects, same database
    assert run(restarted.claim(rec(1))) is False


def test_random_selection():
    fresh()
    songs = [rec(i) for i in range(30)]
    seen = set()
    for _ in range(6):
        st = new_store()
        yt.Settings.songs_per_cycle = 5

        async def fetch(n):
            import random
            c = list(songs)
            random.shuffle(c)
            return c

        r = run(yt.run_cycle(st, fetch, lambda text: asyncio.sleep(0)))
        assert r["new"] == 5
        seen.add(tuple(d["video_id"] for d in st.coll.docs))
    assert len(seen) > 1  # not always the same five


def test_tolerance_exactly_5():
    assert yt.within_tolerance(200, 205, 5) is True
    assert yt.within_tolerance(205, 200, 5) is True


def test_tolerance_over_5():
    assert yt.within_tolerance(200, 206, 5) is False
    assert yt.within_tolerance(None, 200, 5) is False


def test_duration_alone_is_not_identity():
    a, b = rec(1, "Tum Hi Ho", "Arijit"), rec(2, "Kesariya", "Arijit")
    assert not yt.same_song(a, b)  # same duration, different song
    c = rec(3, "Tum Hi Ho (Official Video)", "Arijit", 203)
    assert yt.same_song(a, c)  # same normalized title+artist, within 5 s
    assert not yt.same_song(a, rec(4, "Tum Hi Ho", "Arijit", 260))  # same name but 60 s apart


def test_known_version_skipped():
    fresh()
    st = new_store()
    run(st.claim(rec(1, "Tum Hi Ho", "Arijit", 200)))
    assert run(st.known_version(rec(2, "Tum Hi Ho (Official Video)", "Arijit", 202))) is True
    assert run(st.known_version(rec(3, "Tum Hi Ho", "Arijit", 300))) is False


def test_failed_publication_then_retry():
    fresh()
    st = new_store()
    sent = []
    calls = {"n": 0}

    async def flaky(text):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Bad Request: chat not found")
        sent.append(text)

    async def fetch(n):
        return [rec(1)]

    r1 = run(yt.run_cycle(st, fetch, flaky))
    assert r1["new"] == 1 and r1["published"] == 0
    assert st.coll.docs[0]["publication_status"] == "failed"
    r2 = run(yt.run_cycle(st, fetch, flaky))  # the same song is offered again: only the post is retried
    assert r2["new"] == 0 and r2["published"] == 1
    assert len(st.coll.docs) == 1 and st.coll.docs[0]["publication_status"] == "published"
    assert len(sent) == 1 and "NEXA MUSIC" in sent[0]
    r3 = run(yt.run_cycle(st, fetch, flaky))
    assert r3["published"] == 0 and len(sent) == 1  # never posted twice


def test_concurrent_insert_one_winner():
    st = new_store()

    async def go():
        return await asyncio.gather(*[st.claim(rec(7)) for _ in range(20)])

    res = run(go())
    assert res.count(True) == 1 and len(st.coll.docs) == 1


def test_api_timeout_and_backoff():
    fresh()
    yt.Settings.retries = 2
    yt.Settings.timeout = 0.05
    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        slept.append(s)
        await real_sleep(0)

    class Client:
        def get_explore(self):
            import time
            time.sleep(0.3)

    from services import music_search
    music_search._ytm = Client()
    old = yt.asyncio.sleep
    yt.asyncio.sleep = fake_sleep
    try:
        try:
            run(yt._ytm_call("get_explore"))
            assert False, "should fail"
        except yt.ApiError as e:
            assert "get_explore failed" in str(e)
    finally:
        yt.asyncio.sleep = old
        music_search._ytm = None
        yt.Settings.retries, yt.Settings.timeout = 3, 20.0
    assert yt.status["requests"] == 3 and len(slept) == 2 and slept[1] > slept[0] * 1.2  # exponential


def test_rate_limit_error_is_reported_not_raised():
    fresh()
    st = new_store()

    async def fetch(n):
        raise yt.ApiError("get_explore failed: HTTP 429")

    r = run(yt.run_cycle(st, fetch, lambda t: asyncio.sleep(0)))
    assert r["new"] == 0 and "429" in r["error"] and len(st.coll.docs) == 0


def test_empty_trending():
    fresh()
    st = new_store()

    async def fetch(n):
        return []

    r = run(yt.run_cycle(st, fetch, lambda t: asyncio.sleep(0)))
    assert r["new"] == 0 and "no trending" in r["error"]


def test_parse_items_missing_fields():
    assert yt.parse_item({"title": "x"}) is None  # no video id
    assert yt.parse_item({"videoId": "short", "title": "x"}) is None
    p = yt.parse_item({"videoId": "abcdefghijk", "title": "T", "artists": [{"name": "A"}, {"name": "B"}]})
    assert p["artist"] == "A, B" and p["album"] == "" and p["duration_seconds"] is None and p["thumbnail"] == ""
    p = yt.parse_item({"videoId": "abcdefghijk", "title": "T", "album": {"name": "Al"}, "duration": "3:05", "thumbnails": [{"url": "u1"}, {"url": "u2"}]})
    assert p["album"] == "Al" and p["duration_seconds"] == 185 and p["thumbnail"] == "u2"


def test_fetch_uses_explore_and_playlist():
    fresh()

    class Client:
        def get_explore(self):
            return {"trending": {"playlist": "PL1", "items": [{"videoId": "aaaaaaaaaaa", "title": "A"}]},
                    "top_songs": {"items": [{"videoId": "bbbbbbbbbbb", "title": "B"}]}, "new_videos": {"items": [{"videoId": "ccccccccccc", "title": "NOPE"}]}}

        def get_playlist(self, pid, limit=100):
            assert pid == "PL1"
            return {"tracks": [{"videoId": "aaaaaaaaaaa", "title": "A", "duration_seconds": 190, "album": {"name": "AL"}},
                               {"videoId": "ddddddddddd", "title": "D"}]}

    from services import music_search
    music_search._ytm = Client()
    try:
        ids = {c["video_id"]: c for c in run(yt.fetch_candidates(10))}
    finally:
        music_search._ytm = None
    assert set(ids) == {"aaaaaaaaaaa", "bbbbbbbbbbb", "ddddddddddd"}  # new_videos is not a song section: ignored
    assert ids["aaaaaaaaaaa"]["duration_seconds"] == 190 and ids["aaaaaaaaaaa"]["album"] == "AL"
    assert yt.status["requests"] == 2


def test_missing_explore_is_an_error_not_a_substitute():
    fresh()

    class Client:
        pass

    from services import music_search
    music_search._ytm = Client()
    try:
        try:
            run(yt.fetch_candidates(5))
            assert False
        except yt.ApiError as e:
            assert "no get_explore" in str(e)
    finally:
        music_search._ytm = None


def test_message_format_escapes_html():
    m = yt.format_message(dict(rec(1, "A <b> & B"), collected_at=None))
    assert "A &lt;b&gt; &amp; B" in m and "Video ID" in m and "YouTube Music Trending" in m


class _Q:
    """A pretend queue for the radio: play() puts the song in 'upcoming' like the real player would."""

    def __init__(self, result="queued"):
        self.items, self.result, self.played = [], result, []

    def upcoming(self, chat_id):
        return list(self.items)

    async def play(self, chat_id, track):
        self.played.append(track)
        if self.result != "error":
            self.items.append(track)
        return self.result, 1

    async def ensure(self, chat_id):
        return None


def test_radio_queues_new_songs_once_each_and_keeps_two_ahead():
    fresh()
    st = new_store()
    for i in range(5):
        run(st.claim(rec(i)))
    q = _Q()
    out = [run(yt.radio_tick(st, 123, q.play, q.upcoming, q.ensure)) for _ in range(4)]
    assert len(q.played) == 2 and out[2] == "enough queued"  # two ahead, then it waits
    ids = [t.url[-11:] for t in q.played]
    assert len(set(ids)) == 2
    q.items.clear()  # the player consumed them
    run(yt.radio_tick(st, 123, q.play, q.upcoming, q.ensure))
    assert len({t.url for t in q.played}) == 3  # never the same song twice while new ones wait
    t = q.played[0]
    assert t.ytdlp_only and t.requested_name == "Trending" and t.source == "youtube" and t.requested_by == 0


def test_radio_replays_when_nothing_new():
    fresh()
    st = new_store()
    run(st.claim(rec(1)))
    q = _Q()
    run(yt.radio_tick(st, 123, q.play, q.upcoming, q.ensure))
    q.items.clear()
    r = run(yt.radio_tick(st, 123, q.play, q.upcoming, q.ensure))
    assert r.startswith("queued") and len(q.played) == 2  # the one song again (it is in the vault now)


def test_radio_nothing_collected_and_failures():
    fresh()
    st = new_store()
    q = _Q()
    assert run(yt.radio_tick(st, 1, q.play, q.upcoming, q.ensure)) == "nothing collected yet"
    run(st.claim(rec(1)))
    bad = _Q("error")
    assert run(yt.radio_tick(st, 1, bad.play, bad.upcoming, bad.ensure)) == "error"
    assert st.coll.docs[0]["radio_queued_at"] is not None  # a dead song is not retried forever

    async def no_helper(chat_id):
        return "no assistant"

    assert run(yt.radio_tick(st, 1, q.play, q.upcoming, no_helper)) == "assistant not in the group"


def test_radio_track_uses_ytdlp_only_flag():
    from services import audio_provider
    import config
    config.SAAVN_FIRST = True
    t = yt.radio_track(rec(1))
    assert run(audio_provider._saavn_first(t)) is None  # JioSaavn is never asked for the radio's songs


def test_vault_tick_stores_checks_and_gives_up():
    fresh()
    st = new_store()
    for i in range(3):
        run(st.claim(rec(i)))
    done = set()
    calls = {"src": 0}

    async def is_stored(key, track):
        return key in done

    async def get_src(track):
        calls["src"] += 1
        assert track.ytdlp_only  # yt-dlp only, never JioSaavn
        return "/tmp/x.mp3" if "vid00000001" not in track.url else None  # the second song cannot be downloaded

    async def store_fn(key, track, src):
        done.add(key)

    r = [run(yt.vault_tick(st, is_stored, get_src, store_fn, 900)) for _ in range(1)]
    assert r[0].startswith("stored") and st.coll.docs[0]["vault_status"] == "stored" and len(done) == 1
    done.add("yt:" + st.coll.docs[2]["video_id"])  # the third is in the vault already (played before)
    out = [run(yt.vault_tick(st, is_stored, get_src, store_fn, 900)) for _ in range(5)]
    assert st.coll.docs[2]["vault_status"] == "stored"
    assert st.coll.docs[1]["vault_status"] == "failed" and out.count("failed") == 3  # three real tries, then it moves on
    assert run(yt.vault_tick(st, is_stored, get_src, store_fn, 900)) == "idle"


def test_vault_tick_skips_long_songs():
    fresh()
    st = new_store()
    run(st.claim(rec(1, secs=5000)))

    async def boom(*a):
        raise AssertionError("must not download")

    r = run(yt.vault_tick(st, boom, boom, boom, 900))
    assert r.startswith("skipped") and st.coll.docs[0]["vault_status"] == "skipped"


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
            print("ok ", name)
    print(f"{n} tests passed")
