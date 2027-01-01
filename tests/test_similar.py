import sys
sys.path.insert(0, "/tmp")
import pre  # noqa
from services import similar
from services.models import Track


def T(title, url="u", d=240, ch=""):
    t = Track(title=title, url=url, duration=d, source="youtube")
    t.channel = ch
    return t


def test_same_singer_and_language_first():
    last = T("Arijit Singh - Tum Hi Ho", "l")
    same_singer = T("Arijit Singh - Channa Mereya", "a")
    other_english = T("Ed Sheeran - Perfect", "b")
    radio_hindi = T("Shreya Ghoshal - Sun Raha Hai Na Tu", "c")
    korean = T("방탄소년단 - Dynamite", "d")
    out = similar.rerank(last, [other_english, korean, radio_hindi, same_singer], {"c"})
    assert out[0].url == "c"                      # a similar song of ANOTHER singer (in the radio) beats the same singer again
    assert similar.fit(last, same_singer) < similar.fit(last, radio_hindi) and out[-1].url in ("d", "b")
    assert similar.fit(last, korean) < similar.fit(last, other_english) + 0.01


def test_lead_singer_and_duet_partner():
    assert similar.lead_of(T("Arijit Singh, Shreya Ghoshal - Tum Hi Ho")) == "arijit singh"
    assert similar.lead_of("Badshah & Aastha Gill - DJ Waley Babu") == "badshah"
    last = T("Arijit Singh - Tum Hi Ho", "l")
    assert similar.fit(last, T("Arijit Singh - Channa Mereya", "a")) < similar.fit(last, T("Shreya Ghoshal, Arijit Singh - Deewani Mastani", "b"))


def test_devanagari_prefers_devanagari():
    last = T("अरिजीत सिंह - तुम ही हो", "l")
    assert similar.fit(last, T("श्रेया घोषाल - सुन रहा है", "x")) > similar.fit(last, T("Ed Sheeran - Perfect", "y"))


def test_to_track_official_only():
    ok = {"videoId": "abcdefghijk", "title": "Tum Hi Ho", "artists": [{"name": "Arijit Singh"}], "length": "4:22", "videoType": "MUSIC_VIDEO_TYPE_ATV"}
    t = similar._to_track(ok)
    assert t.title == "Arijit Singh - Tum Hi Ho" and t.duration == 262
    assert similar._to_track({**ok, "videoType": "MUSIC_VIDEO_TYPE_UGC"}) is None

def test_mood_party_vs_sad():
    from services import similar
    from services.models import Track
    party = Track(title="Nacho Nacho - DJ Party Song", url="u1", duration=200, source="youtube")
    sad = Track(title="Judai - Dard Bhare Gaane", url="u2", duration=200, source="youtube")
    love = Track(title="Tera Pyar", url="u3", duration=200, source="youtube")
    assert similar.mood_of(party) == "party" and similar.mood_of(sad) == "sad"
    assert similar.clashes(party, sad) and similar.clashes(sad, party)
    assert not similar.clashes(sad, love)
    assert similar.rerank(party, [sad, Track(title="Bhangra Dance Mix2", url="u4", duration=200, source="youtube")])[0].url == "u4"


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
