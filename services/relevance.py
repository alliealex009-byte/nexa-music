"""How well does a search result match what the person typed?

Search sources (the search service, YouTube, yt-dlp, JioSaavn, the vault) all return *something* for any words, so
"the first source that answers wins" played wrong songs. This scores every result against the query (0..1), so the
best match wins, a clearly wrong answer makes the next source be asked, and the log can say why a song was picked.
"""
import difflib
import re

# words that say nothing about WHICH song it is
_FILLER = {"song", "songs", "video", "videos", "full", "official", "audio", "lyrics", "lyric", "lyrical", "hd", "4k", "new",
           "latest", "hit", "hits", "top", "best", "mp3", "download", "play", "by", "ft", "feat", "the", "a", "an", "of", "and",
           "movie", "film", "music", "from", "ka", "ki", "ke", "ko", "se", "me", "hai", "hain", "full song", "bhojpuri", "hindi",
           "punjabi", "haryanvi", "bollywood", "official video", "new song", "2024", "2025", "2026", "2023"}
# mood / occasion words: a query made only of these ("hindi romantic songs") asks for a kind of music, not one song
_MOODS = {"romantic", "sad", "love", "party", "dance", "chill", "workout", "gym", "devotional", "wedding", "rain", "breakup",
          "motivational", "sleep", "road", "trip", "retro", "old", "golden", "90s", "80s", "2000s", "playlist", "mix", "radio"}
# versions people only get when they ask for them
_VERSIONS = ("remix", "slowed", "reverb", "lofi", "lo-fi", "8d", "cover", "karaoke", "instrumental", "mashup", "sped", "nightcore",
             "dj", "bass boosted", "unplugged", "acoustic", "live", "reprise", "ringtone", "status", "shorts", "teaser", "trailer",
             "jukebox", "podcast", "episode")
_WORD = re.compile(r"\w+", re.U)


_CONS = {"क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n",
         "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
         "प": "p", "फ": "f", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
         "ष": "sh", "स": "s", "ह": "h", "ळ": "l", "क़": "k", "ख़": "kh", "ग़": "g", "ज़": "j", "ड़": "r", "ढ़": "rh", "फ़": "f"}
_VOW = {"अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u", "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
        "ऑ": "o", "ऍ": "e"}
_MATRA = {"ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "u", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au",
          "ॉ": "o", "ॅ": "e"}
_DEV = re.compile(r"[\u0900-\u097F]+")


def _translit_word(w: str) -> str:
    """Devanagari word -> rough Hinglish (galiyan, ek villain). Long vowels are written short so it fuzzy-matches."""
    w = w.replace("\u093c", "")  # nukta: the dotted letters are rare and sound close
    out = []
    i = 0
    while i < len(w):
        c = w[i]
        if c in _CONS:
            nxt = w[i + 1] if i + 1 < len(w) else ""
            out.append(_CONS[c])
            if nxt == "\u094d":  # halant: no vowel
                i += 2
                continue
            if nxt in _MATRA:
                out.append(_MATRA[nxt])
                i += 2
                continue
            # inherent 'a' but not at the end of a word
            if i + 1 < len(w) and nxt not in ("\u0902", "\u0901", "\u0903"):
                out.append("a")
            elif i + 1 < len(w):
                out.append("a")
        elif c in _VOW:
            out.append(_VOW[c])
        elif c in ("\u0902", "\u0901"):
            out.append("n")
        elif c == "\u0903":
            out.append("h")
        i += 1
    return "".join(out)


def translit(text: str) -> str:
    return _DEV.sub(lambda m: _translit_word(m.group(0)), text or "")


def tokens(text: str) -> list[str]:
    text = (text or "").lower()
    if any("\u0900" <= c <= "\u097f" for c in text):
        text = translit(text)  # Hindi-script titles ("गलियाँ") become Latin words so they can match what people type
    return [w for w in _WORD.findall(text) if w]


def _significant(words: list[str]) -> list[str]:
    sig = [w for w in words if w not in _FILLER]
    return sig or words


def _fold(w: str) -> str:
    """Spelling-neutral form: ishq/ishk, ruswa/ruswaa, pawan/pavan, mein/men, dukh/dukha all sound alike in Hinglish."""
    w = w.replace("q", "k").replace("w", "v").replace("ph", "f").replace("ck", "k").replace("ee", "i").replace("oo", "u")
    w = re.sub(r"(.)\1+", r"\1", w)  # aa -> a, ll -> l
    w = w.replace("ai", "e").replace("ein", "en")
    return w


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    a, b = _fold(a), _fold(b)
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4 or a[0] != b[0]:
        return False  # kamar is not umar: a typo keeps the first letter
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.85  # kamar/kammar, pyar/pyaar


def score(query: str, title: str, artist: str = "") -> float:
    """0..1. 1 = every wanted word is in the title/artist and nothing unwanted came with it."""
    q_all = tokens(query)
    q = list(dict.fromkeys(_significant(q_all)))  # "17 17" is one word to match
    if not q or all(w in _MOODS for w in q):
        return 1.0
    if any(ord(c) > 0x2FF for c in query):  # Devanagari, Arabic, ... : words cannot be compared with Latin titles
        return 1.0
    t_all = tokens(f"{title} {artist}")
    t = set(t_all)
    hit = 0
    for w in q:
        if w in t or any(_same(w, x) for x in t):
            hit += 1
    coverage = hit / len(q)
    title_sig = _significant(tokens(title))
    extra = max(0, len(title_sig) - len(q))
    precision = 1.0 / (1.0 + 0.08 * extra)  # a title full of unrelated words is a weaker match
    s = 0.85 * coverage + 0.15 * precision * coverage
    ql = " ".join(q_all)
    tl = " ".join(tokens(title))
    for v in _VERSIONS:
        if (v in tl.split() or f" {v} " in f" {tl} ") and v not in ql:
            s -= 0.25
            break
    if tokens(title) and " ".join(tokens(title)).startswith(" ".join(q)):
        s += 0.05
    return max(0.0, min(1.0, s))


def rank(query: str, tracks: list, key=None) -> list[tuple[float, object]]:
    """[(score, track)] best first; equal scores keep the order the source gave (its own popularity order)."""
    out = []
    for i, t in enumerate(tracks):
        title, artist = (key(t) if key else (getattr(t, "title", ""), ""))
        out.append((score(query, title, artist), i, t))
    out.sort(key=lambda x: (-round(x[0], 2), x[1]))
    return [(s, t) for s, _, t in out]


GOOD = 0.78  # at or above: this is the song asked for (one wanted word missing out of three is not good enough)
