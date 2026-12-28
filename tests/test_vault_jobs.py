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

if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
