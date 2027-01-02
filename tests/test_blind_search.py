import sys
sys.path.insert(0, ".")
from services import music_search as ms
from services.models import Track

def T(title, dur, vid):
    return Track(title=title, url="https://www.youtube.com/watch?v=" + vid, duration=dur)

q = "acha chalta hu duo m yad rakhna"
res = [T("Short clip", 40, "AAAAAAAAAAA"),
       T("Arijit Singh - Channa Mereya", 289, "BBBBBBBBBBB"),
       T("Achha chalta hoon cover", 200, "CCCCCCCCCCC")]
out = ms._like_others(q, res)
assert out and out[0].url.endswith("BBBBBBBBBBB"), out
# when titles do match, the old similarity gate still applies
res2 = [T("Random upload", 200, "DDDDDDDDDDD"), T("Ae Dil Hai Mushkil (Title Track)", 301, "EEEEEEEEEEE")]
out2 = ms._like_others("ae dil hai mushkil", res2)
assert out2[0].url.endswith("EEEEEEEEEEE"), out2
# hour-long mix skipped in blind mode
res3 = [T("Best songs 1 hour mix", 3600, "FFFFFFFFFFF"), T("Channa Mereya", 290, "GGGGGGGGGGG")]
assert ms._like_others(q, res3)[0].url.endswith("GGGGGGGGGGG")
print("ok")
