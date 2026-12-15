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
