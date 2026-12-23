"""Music taste of a group (or a person), learned from what was really requested there.

Autoplay used to look only at the last song. With a taste profile it also looks at the songs and artists this
group plays most (recent plays count more), so a lofi group drifts to more lofi and a Punjabi group to Punjabi,
instead of whatever YouTube's radio suggests after one song. Songs the bot itself queued (autoplay) are ignored,
so the profile only learns from what people chose."""
import math
import random
import re
import time
from dataclasses import dataclass, field

from database import history
from utils.versions import song_key

MIN_PLAYS = 8          # a group needs this many requested songs before it has a "taste"
MIN_DISTINCT = 3
HALF_LIFE_DAYS = 21.0  # a play this old counts half as much as one today
TTL = 600
_STOP = {"official", "video", "song", "songs", "lyrics", "lyric", "audio", "full", "hd", "new", "latest", "music",
         "hindi", "feat", "ft", "bollywood", "version", "the", "and", "with", "from", "film", "movie", "out", "now"}
_cache: dict[tuple, tuple[float, "Profile | None"]] = {}


@dataclass
class Profile:
    songs: list = field(default_factory=list)    # (title, url, duration, weight) heaviest first
    artists: list = field(default_factory=list)  # (name, weight) heaviest first
    tokens: dict = field(default_factory=dict)   # word -> weight (sums to 1)
    plays: int = 0


def artist_of(title: str) -> str:
    """'Arijit Singh - Kesariya (Official Video)' -> 'arijit singh' (only when the title follows that pattern)."""
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", title or "")
    if " - " in t:
        left = t.split(" - ", 1)[0].strip().lower()
        if 1 <= len(left.split()) <= 4 and len(left) >= 3:
            return left
    return ""


def tokens_of(title: str) -> set[str]:
    return {w for w in song_key(title).split() if len(w) >= 3 and w not in _STOP and not w.isdigit()}


def build(rows, now: float | None = None) -> "Profile | None":
    """rows: (title, url, duration, plays, last_ts). None when there is too little history."""
    now = time.time() if now is None else now
    total = sum(r[3] for r in rows)
    if total < MIN_PLAYS or len(rows) < MIN_DISTINCT:
        return None
    songs, art, tok = [], {}, {}
    for title, url, dur, count, ts in rows:
        age = max(0.0, (now - (ts or now)) / 86400)
        w = count * math.pow(0.5, age / HALF_LIFE_DAYS)
        songs.append((title, url, dur or 0, w))
        a = artist_of(title)
        if a:
            art[a] = art.get(a, 0) + w
        for word in tokens_of(title):
            tok[word] = tok.get(word, 0) + w
    s = sum(tok.values()) or 1.0
    songs.sort(key=lambda x: -x[3])
    return Profile(songs, sorted(art.items(), key=lambda x: -x[1]), {k: v / s for k, v in tok.items()}, total)


def score(p: "Profile | None", title: str) -> float:
    """How well a song fits the profile: ~0 (unrelated) up to ~1.5 (a favourite artist and matching words)."""
    if not p or not title:
        return 0.0
    low = title.lower()
    out = 0.0
    top = p.artists[0][1] if p.artists else 0
    for name, w in p.artists[:12]:
        if name in low:
            out += 0.7 + 0.5 * (w / top if top else 0)
            break
    words = tokens_of(title)
    if words:
        hit = sum(p.tokens.get(w, 0) for w in words)
        out += min(0.6, hit * 6)
    return out


async def for_chat(chat_id: int, days: int = 60) -> "Profile | None":
    key = ("c", chat_id)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    prof = build(await history.taste_rows(chat_id=chat_id, days=days))
    _cache[key] = (time.time(), prof)
    return prof


async def for_user(user_id: int, days: int = 120) -> "Profile | None":
    key = ("u", user_id)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    prof = build(await history.taste_rows(user_id=user_id, days=days))
    _cache[key] = (time.time(), prof)
    return prof


def seeds(p: "Profile | None", skip_keys: list[str], n: int = 2) -> list[tuple[str, str, int]]:
    """A few of the group's favourite songs to ask for 'similar songs', picked by weight (so it is not always #1)
    and skipping what was played lately."""
    if not p:
        return []
    from utils.versions import same_song

    pool = [s for s in p.songs[:15] if not any(same_song(song_key(s[0]), k) for k in skip_keys)]
    out = []
    while pool and len(out) < n:
        pick = random.choices(pool, weights=[max(s[3], 0.01) for s in pool])[0]
        pool.remove(pick)
        out.append((pick[0], pick[1], pick[2]))
    return out


def top_artist_query(p: "Profile | None") -> str:
    if not p or not p.artists:
        return ""
    names = [a for a, _ in p.artists[:5]]
    return random.choices(names, weights=[w for _, w in p.artists[:5]])[0] + " songs"


def describe(p: "Profile | None") -> list[str]:
    """Short readable lines for /taste."""
    if not p:
        return []
    lines = []
    if p.artists:
        lines.append("🎤 <b>Favourite artists:</b> " + ", ".join(a.title() for a, _ in p.artists[:4]))
    words = [w for w, _ in sorted(p.tokens.items(), key=lambda x: -x[1])[:6]]
    if words:
        lines.append("🏷 <b>Words that keep coming up:</b> " + ", ".join(words))
    return lines
