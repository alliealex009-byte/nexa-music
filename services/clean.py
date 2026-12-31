"""What counts as a CLEAN song for the big catalogue and the trending collector: one official studio song, not a playlist,
compilation, remix, lofi / slowed version, cover, karaoke or live clip. The same title is never taken twice."""
import hashlib
import re

# one regex for everything we do not want in a title
_NO = re.compile(
    r"\b(playlist|jukebox|non-?stop|collection|best of|top \d+|\d+ songs|songs|hits|all time|mashup|mix|medley|"
    r"lo-?fi|remix|remixed|slowed|reverb|sped up|speed up|nightcore|8d|bass boosted|karaoke|instrumental|cover|covers|tribute|"
    r"live|unplugged|reprise|version|edit|dj|ringtone|status|shorts|reel|podcast|episode|interview|teaser|trailer|promo|"
    r"full album|audio jukebox|video jukebox|background music|bgm|sleep|study|relax|meditation)\b", re.I)
_PIPES = re.compile(r"\|.*\|")  # "A | B | C" titles are lists / click-bait


def is_clean(title: str, seconds: int = 0, max_seconds: int = 1800, min_seconds: int = 60) -> bool:
    t = title or ""
    if not t.strip():
        return False
    plain = re.sub(r"\s+", " ", t)
    if _NO.search(plain) or _PIPES.search(plain) or plain.count("#") >= 2 or t.count("❤") >= 2:
        return False
    if seconds and not (min_seconds <= seconds <= max_seconds):
        return False
    return True


def _core_words(title: str) -> str:
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", title or "")
    s = s.split("|")[0].split(" - ")[0]
    s = re.sub(r"\b(official|audio|video|lyrics?|lyrical|full song|hd|4k|feat\.?|ft\.?|with|from|movie|film|song)\b", " ", s.lower())
    return " ".join(re.findall(r"\w+", s))


def title_hash(title: str, first_artist: str = "") -> str:
    """Same TITLE = same song, whoever sings it and whatever the version. A one-word title ("Dil", "Pyaar") is too common to treat
    that way, so for those the first singer is part of the key."""
    core = _core_words(title)
    if len(core.split()) < 2:
        core += "|" + " ".join(re.findall(r"\w+", (first_artist or "").lower()))
    return hashlib.sha1(core.encode()).hexdigest()[:14]
