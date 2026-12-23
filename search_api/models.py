"""Normalising titles and building stable track ids."""
import hashlib
import re

_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]|\{.*?\}")
_NOISE = {"official", "video", "audio", "lyrics", "lyric", "full", "hd", "4k", "song", "songs", "music", "new", "latest",
          "version", "feat", "ft", "remastered", "visualizer", "mv", "out", "now"}


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", _BRACKETS.sub(" ", text or "").lower())).strip()


def normalize_query(q: str) -> str:
    """Same words in any order / case / punctuation -> the same cache key."""
    return " ".join(sorted(re.findall(r"\w+", (q or "").lower())))


def split_title(title: str, artist: str = "") -> tuple[str, str]:
    """(artist, song). Uses the artist field when a provider gives one, else 'Artist - Song' in the title."""
    t = _BRACKETS.sub(" ", title or "").strip()
    if artist:
        song = t
        low = t.lower()
        a = artist.lower().split(",")[0].strip()
        if low.startswith(a + " - "):
            song = t[len(a) + 3:]
        return artist.strip(), song.strip()
    if " - " in t:
        left, right = t.split(" - ", 1)
        if 1 <= len(left.split()) <= 4:
            return left.strip(), right.strip()
    return "", t


def track_id(title: str, artist: str = "") -> str:
    a, s = split_title(title, artist)
    words = [w for w in clean(s).split() if w not in _NOISE]
    key = clean(a.split(",")[0]) + "|" + " ".join(words)
    return "nexa_" + hashlib.sha1(key.encode()).hexdigest()[:12]
