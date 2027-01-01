import asyncio, sys, types
sys.path.insert(0, "/tmp"); 
import pre  # noqa
from services import vault_jobs as vj
from services.models import Track


class Res:
    def __init__(s, u=None): s.upserted_id = u


class Coll:
    def __init__(s): s.d = {}
    async def update_one(s, f, u, upsert=False):
        k = f["_id"]
        if "$setOnInsert" in u:
            if k in s.d: return Res(None)
            s.d[k] = dict(u["$setOnInsert"], _id=k); return Res(k)
        s.d[k].update(u["$set"]); return Res(None)


def run(c): return asyncio.run(c)

def t(title, url, src="youtube"): return Track(title=title, url=url, duration=200, source=src)

def test_enqueue_dedupes():
    c = Coll()
    tr = [t("A", "https://www.youtube.com/watch?v=abcdefghijk"), t("A again", "https://youtu.be/abcdefghijk"), t("Kesariya", "search:Kesariya", "query")]
    assert run(vj.enqueue(tr, c)) == 2
    assert set(c.d) == {"yt:abcdefghijk", "q:kesariya"}
    assert run(vj.enqueue(tr, c)) == 0

def _pipe(have_set, fail=False):
    async def claim(c):
        for k, v in c.d.items():
            if v["status"] == "pending": v["status"] = "working"; return dict(v)
    async def resolve(x): return x
    async def have(k, tr): return k in have_set
    async def fetch(tr): return None if fail else "/tmp/x.mp3"
    async def store(k, tr, src): have_set.add(k)
    return dict(claim=claim, resolve=resolve, have=have, fetch=fetch, store=store, max_seconds=5400)

def test_process_store_and_skip_and_fail():
    c = Coll(); run(vj.enqueue([t("A", "https://www.youtube.com/watch?v=abcdefghijk")], c))
    have = set()
    r = run(vj.process_one(c, **_pipe(have)))
    assert r.startswith("stored") and c.d["yt:abcdefghijk"]["status"] == "done"
    c2 = Coll(); run(vj.enqueue([t("B", "https://www.youtube.com/watch?v=bbbbbbbbbbb")], c2))
    r = run(vj.process_one(c2, **_pipe({"yt:bbbbbbbbbbb"})))
    assert r.startswith("already")
    c3 = Coll(); run(vj.enqueue([t("C", "https://www.youtube.com/watch?v=ccccccccccc")], c3))
    for i in range(3):
        c3.d["yt:ccccccccccc"]["status"] = "working" if False else c3.d["yt:ccccccccccc"]["status"]
        run(vj.process_one(c3, **_pipe(set(), fail=True)))
    assert c3.d["yt:ccccccccccc"]["status"] == "failed" and c3.d["yt:ccccccccccc"]["tries"] == 3

def test_sweep_order_and_year_filter():
    from services import ytm_trending as y
    q = y.sweep_queries(2026)
    assert q[0] == ("Bollywood Hindi top songs 2026", 2026, "playlist") and q[4][2] == "songs"
    years = [x[1] for x in q if x[1]]
    assert years == sorted(years, reverse=True) and years[0] == 2026 and years[-1] == 1990 and q[-1][1] is None
    assert sum(1 for x in q if x[1] == 2026) == 4 + 4 * len(y.SWEEP_VARIANTS)
    assert y._year_ok({"year": "2026"}, 2026) and not y._year_ok({"year": "2019"}, 2026) and y._year_ok({}, 2026)


def test_sweep_fill_moves_on_when_known():
    from services import ytm_trending as y
    calls = []
    async def fake(fn, text, **kw):
        calls.append(text)
        if kw.get("filter") == "playlists":
            return []
        return [{"videoId": "a" * 10 + str(len(calls) % 10), "title": "Some Song", "artists": [{"name": "Singer"}], "duration_seconds": 200, "year": str(__import__("datetime").datetime.now(__import__("datetime").timezone.utc).year)}] if len(calls) < 3 else []
    class St:
        async def known_version(self, r): return False
    y._ytm_call = fake
    y.sweep.update(pos=4, fetched=False, buf=[], on=True)
    y.status["requests"] = 0
    asyncio.run(y._sweep_fill(St(), 20, 0))
    yr = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).year   # the sweep starts at the current year
    assert calls == [f"Bollywood Hindi superhit songs {yr}"] or calls == [f"Bollywood Hindi top songs {yr}"] and len(y.sweep["buf"]) == 1


def test_two_machines_never_take_the_same_song():
    import types
    from services import ytm_trending as y
    class C:
        def __init__(s): s.d = {"vault_status": None, "video_id": "x"}
        async def update_one(s, q, u):
            if s.d["vault_status"] != q["vault_status"]: return types.SimpleNamespace(modified_count=0)
            s.d.update(u["$set"]); return types.SimpleNamespace(modified_count=1)
    st = y.Store(C(), None, Exception)
    rec = {"video_id": "x", "vault_status": None}
    assert asyncio.run(st.claim_for_vault(rec)) is True
    assert asyncio.run(st.claim_for_vault(rec)) is False


def test_same_song_is_stored_once_when_two_tasks_race():
    from services import vault
    stored, calls = set(), []
    async def fake_already(key, track): return track.title in stored
    async def fake_inner(key, track, src, nice=False, bulk=False):
        calls.append(key); await asyncio.sleep(0.05); stored.add(track.title); return {"key": key}
    async def fake_get(k): return None
    vault.already_stored, vault._store_inner, vault.db.get = fake_already, fake_inner, fake_get
    vault.config.MONGO_URL = ""
    async def go():
        tr = lambda: Track(title="Kala Chashma - Badshah", url="x", duration=187, source="saavn")
        await asyncio.gather(vault.store("sv:aaa", tr(), "f"), vault.store("sv:bbb", tr(), "f"), vault.store("yt:ccc", tr(), "f"))
    asyncio.run(go())
    assert len(calls) == 1, calls


def test_vaultdel_finds_and_removes():
    from services import vault
    rows = {"sv:a": dict(key="sv:a", title="Kala Chashma", artist="X", plays=5, views=0, created=1, message_id=11, chat_id=-100, song_id="s1"),
            "sv:b": dict(key="sv:b", title="Kala Chashma", artist="Y", plays=0, views=0, created=2, message_id=12, chat_id=-100, song_id="s2"),
            "sv:c": dict(key="sv:c", title="Lattu", artist="Z", plays=0, views=0, created=3, message_id=13, chat_id=-100, song_id="s3")}
    gone, deleted = [], []
    async def titles(): return [(k, r["title"], r["artist"]) for k, r in rows.items()]
    async def local(k): return rows.get(k)
    async def many(keys): gone.extend(keys)
    async def qf(k): pass
    async def call(m, **kw): deleted.append(kw["message_id"])
    vault.db.all_titles, vault.db.get_local, vault.db.forget_many, vault.db.query_forget_key = titles, local, many, qf
    vault.botapi.call = call
    vault.config.MONGO_URL = ""
    found = asyncio.run(vault.find_songs(["kala", "chashma"]))
    assert [r["key"] for r in found] == ["sv:a", "sv:b"]
    res = asyncio.run(vault.remove_songs(found[1:]))
    assert gone == ["sv:b"] and deleted == [12] and res == {"songs": 1, "posts": 1}


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
