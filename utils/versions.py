"""Is a title a remix / DJ / mix / lofi style version of a song?"""
import re

VERSION_WORDS = re.compile(
    r"\b(remix(?:es|ed)?|rmx|dj|mix|mashup|lo-?fi|slowed|reverb|sped[ -]?up|speed[ -]?up|bass[ -]?boosted|8d|club|"
    r"dance|dholki|jhankar|trap|edm|bootleg|flip|hardstyle|tapori|house|reprise|unplugged|karaoke|instrumental|"
    r"recreated|remake|tribute|covers?|covered|cover version|(?:female|male|sad|slow|acoustic|chill|romantic|"
    r"unplugged|extended|short|slow) version)\b", re.I)


def is_altered(title: str) -> bool:
    """Remix / DJ / mix / lofi / slowed-style version?"""
    return bool(VERSION_WORDS.search(title or ""))


_NOISE = re.compile(r"\b(official|video|audio|lyrics?|lyrical|hd|4k|full|song|songs|music|feat|ft|featuring|new|"
                    r"version|original|soundtrack|visualizer|topic|out now)\b", re.I)


def song_key(title: str) -> str:
    """Same song, different upload: 'Ed Sheeran - Sapphire (Official Music Video)' and '... [Lyric Video]' share a key."""
    t = re.sub(r"\(.*?\)|\[.*?\]|\|.*$", " ", title or "")
    t = _NOISE.sub(" ", t.lower())
    words = sorted(set(re.findall(r"\w+", t)))
    return " ".join(words)


def same_song(a: str, b: str) -> bool:
    """Two song keys that describe one song (equal, or one contained in the other with 2+ words)."""
    if not a or not b:
        return False
    if a == b:
        return True
    sa, sb = set(a.split()), set(b.split())
    small, big = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    return len(small) >= 2 and small <= big
