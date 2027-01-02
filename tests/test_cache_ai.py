"""Cache rules (42 GB / 45 days, replays keep a song longer) and the local AI's answer parsing."""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from services import audio_provider as ap  # noqa: E402
from services import localai  # noqa: E402
from services.models import Track  # noqa: E402

assert config.CACHE_MAX_MB == 43008 and config.CACHE_MAX_AGE == 45 * 86400

# ---- answer parsing: junk is dropped, order kept
assert localai.parse('{"order":[3,1,5]}', 8, 5) == [2, 0, 4]
assert localai.parse('Sure! {"order":[2,2,9,0,"x",4]} hope it helps', 6, 5) == [1, 3]
assert localai.parse("no json", 6, 5) == []
assert localai.parse('{"order":[1,2,3,4,5,6,7]}', 8, 3) == [0, 1, 2]

# ---- warm keys: audio and video of one song are separate
a, v = Track(title="x", url="https://youtu.be/abcdefghijk"), Track(title="x", url="https://youtu.be/abcdefghijk", video=True)
assert ap._wkey(a) != ap._wkey(v)
ap._warm[ap._wkey(a)] = (time.time(), "/nonexistent.m4a", "x")
assert not ap.is_warm(a) and not ap.is_warm(v)
f = tempfile.NamedTemporaryFile(delete=False); f.write(b"x" * 2048); f.close()
ap._warm[ap._wkey(a)] = (time.time(), f.name, "x")
assert ap.is_warm(a) and not ap.is_warm(v)
os.remove(f.name)

# ---- cleaning: replays earn extra days, the least replayed song goes first
d = tempfile.mkdtemp()
config.CACHE_DIR = d
config.DATA_DIR = d
now = time.time()
def mk(name, size, age_days):
    p = os.path.join(d, name)
    with open(p, "wb") as fh:
        fh.write(b"0" * size)
    os.utime(p, (now - age_days * 86400,) * 2)
    return p
mk("a_old_once.m4a", 100, 46)      # 46 days, never replayed -> due
mk("a_old_loved.m4a", 100, 46)     # 46 days but replayed 10 times -> stays (45 + 9*2 days)
mk("a_fresh.m4a", 100, 1)
ap._hits.clear(); ap._hits["a_old_loved.m4a"] = 10
n = ap.purge_cache()
left = sorted(os.listdir(d))
assert n == 1 and "a_old_once.m4a" not in left and "a_old_loved.m4a" in left, (n, left)

# size cap: least played first
config.CACHE_MAX_MB = 0.00014  # ~147 bytes: room for one of the two
for x in os.listdir(d):
    os.utime(os.path.join(d, x), (now - 600,) * 2)  # none counts as "just fetched"
ap._hits.update({"a_old_loved.m4a": 10, "a_fresh.m4a": 1})
ap.enforce_limits()
left = sorted(os.listdir(d))
assert "a_old_loved.m4a" in left and "a_fresh.m4a" not in left, left
# counters survive a restart
ap._note_use("a_old_loved.m4a"); ap._hits_save({"a_old_loved.m4a"})
ap._hits.clear(); ap._hits_load()
assert ap._hits.get("a_old_loved.m4a", 0) >= 11
print("cache + ai tests ok")
