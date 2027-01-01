"""How alike two songs are, for autoplay: the next song should feel like the one that just played - same singer first, then the
same language / script, then YouTube Music's own "radio" for that song (it is built from what people really listen to together)."""
import asyncio
import re

from services.models import Track

_SPLIT = re.compile(r",|&| and | x | feat\.?| ft\.?| with ", re.I)


def artists_of(t: Track) -> list[str]:
    """Singer names from 'A, B - Title' or from the channel; lower case, 3+ letters."""
    names = []
    if " - " in (t.title or ""):
        names += _SPLIT.split(t.title.split(" - ", 1)[0])
    ch = getattr(t, "channel", "") or ""
    if ch:
        names += _SPLIT.split(re.sub(r"(?i)\s*-\s*topic$|vevo$|official$", "", ch))
    out = []
    for n in names:
        n = re.sub(r"\W+", " ", n.lower()).strip()
        if len(n) >= 3 and n not in out:
            out.append(n)
    return out[:4]


def lead_of(t: "Track | str") -> str:
    """The LEAD singer: the first name of 'A, B - Title' (or the first channel name). '' when unknown."""
    title = t if isinstance(t, str) else (t.title or "")
    if " - " in title:
        first = _SPLIT.split(title.split(" - ", 1)[0])[0]
    elif not isinstance(t, str):
        first = _SPLIT.split(re.sub(r"(?i)\s*-\s*topic$|vevo$|official$", "", getattr(t, "channel", "") or ""))[0]
    else:
        first = ""
    first = re.sub(r"\W+", " ", first.lower()).strip()
    return first if len(first) >= 3 else ""


def script_of(text: str) -> str:
    """The writing system of a title (a Hindi song written in Hindi letters and a Punjabi one in Gurmukhi differ)."""
    for ch in text or "":
        o = ord(ch)
        if 0x0900 <= o <= 0x097F:
            return "deva"
        if 0x0A00 <= o <= 0x0A7F:
            return "guru"
        if 0x0980 <= o <= 0x09FF:
            return "beng"
        if 0x0B80 <= o <= 0x0BFF:
            return "taml"
        if 0x0C00 <= o <= 0x0C7F:
            return "telu"
        if 0xAC00 <= o <= 0xD7AF:
            return "hang"
        if 0x0600 <= o <= 0x06FF:
            return "arab"
    return "latn"


_MOODS = {
    "party": r"party|dance|dj\b|nacho|nach\b|thumka|bhangra|club|beat|dhol|garba|dandiya|item|desi bass|hookup|balam pichkari|\bnach|पार्टी|नाच|डांस|ठुमका|भांगड़ा|गरबा",
    "sad": r"sad|dard|judai|bewafa|bewafai|tanha|tanhai|alvida|aansu|ansu|gham|ghum|heartbreak|broken|rula|rulaya|toot|bichad|yaad|dil toota|उदास|दर्द|जुदाई|बेवफा|तन्हा|अलविदा|आंसू|ग़म|गम|रुला|याद",
    "romantic": r"love|pyar|pyaar|ishq|ishk|mohabbat|romantic|dil\b|tum hi|tera|humsafar|इश्क|प्यार|मोहब्बत|रोमांटिक",
    "devotional": r"bhajan|aarti|shiv|krishna|ram\b|hanuman|chalisa|gurbani|shabad|mantra|ganesh|devi|mata|sai baba|भजन|आरती|शिव|कृष्ण|राम|हनुमान|चालीसा|गुरबाणी|शबद|मंत्र|गणेश|माता",
    "patriotic": r"desh|vande|mataram|bharat|tiranga|jai hind|देश|वंदे|मातरम|भारत|तिरंगा",
}
_MOOD_RE = {k: re.compile(v, re.I) for k, v in _MOODS.items()}
_CLASH = {("party", "sad"), ("party", "devotional"), ("sad", "party"), ("sad", "devotional"), ("devotional", "party"),
          ("devotional", "sad"), ("devotional", "romantic"), ("romantic", "party"), ("romantic", "devotional"),
          ("patriotic", "sad"), ("sad", "patriotic"), ("party", "patriotic"), ("patriotic", "party")}


def mood_of(t: Track) -> str:
    """party / sad / romantic / devotional / patriotic from the title (and channel). '' when nothing tells."""
    text = f"{t.title or ''} {getattr(t, 'channel', '') or ''}"
    for m in ("devotional", "party", "sad", "patriotic", "romantic"):
        if _MOOD_RE[m].search(text):
            return m
    return ""


def clashes(last: Track, cand: Track) -> bool:
    a, b = mood_of(last), mood_of(cand)
    return bool(a and b and (a, b) in _CLASH)


def fit(last: Track, cand: Track, radio_urls: set[str] | frozenset = frozenset()) -> float:
    """~ -1 (a different kind of song) up to ~2.5 (same singer, same language, in YouTube Music's radio for this song)."""
    score = 0.0
    low = f"{cand.title} {getattr(cand, 'channel', '') or ''}".lower()
    mine = artists_of(last)
    ll, lc = lead_of(last), lead_of(cand)
    if ll and ll == lc:
        score -= 0.6  # the SAME lead singer again is what autoplay must avoid: a similar song, not the next song of that singer
    elif mine and any(a in low for a in mine):
        score += 0.5  # the same singer only as a guest / duet partner: fine, a small plus
    if cand.url in radio_urls:
        score += 0.8
    ml, mc = mood_of(last), mood_of(cand)
    if ml and mc:
        score += 1.0 if ml == mc else (-2.0 if (ml, mc) in _CLASH else 0.0)
    sl, sc = script_of(last.title), script_of(cand.title)
    if sl != "latn" or sc != "latn":
        score += 0.4 if sl == sc else -0.8  # Hindi -> Hindi good, Hindi -> Korean / Tamil drift is not
    if last.duration and cand.duration:
        r = cand.duration / last.duration
        score += 0.15 if 0.6 <= r <= 1.6 else -0.2
    return score


def rerank(last: Track, order: list[Track], radio_urls=frozenset()) -> list[Track]:
    """Most alike first. Equal scores keep their order, so the earlier cache / taste / alternation ordering still decides ties."""
    return sorted(order, key=lambda t: -round(fit(last, t, radio_urls), 1))


def _to_track(it: dict) -> Track | None:
    vid = it.get("videoId") or ""
    if not re.fullmatch(r"[\w-]{11}", vid):
        return None
    vt = it.get("videoType")
    if vt and vt not in ("MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"):
        return None
    artists = ", ".join(a["name"] for a in it.get("artists") or [] if a.get("name"))
    title = it.get("title") or ""
    secs = 0
    for part in str(it.get("length") or "").split(":") if it.get("length") else []:
        secs = secs * 60 + int(part) if part.isdigit() else secs
    t = Track(title=f"{artists} - {title}" if artists else title, url=f"https://www.youtube.com/watch?v={vid}", duration=secs, source="youtube")
    try:
        t.channel = artists
    except Exception:  # noqa: BLE001
        pass
    return t


async def ytm_radio(last: Track, limit: int = 25) -> list[Track]:
    """YouTube Music's radio for the song that just played (songs people play together). Empty on any problem."""
    from services import music_search

    vid = music_search.youtube_id(last.url or "")
    if not vid:
        return []
    try:
        client = music_search.ytm_client()
        data = await asyncio.wait_for(asyncio.to_thread(client.get_watch_playlist, videoId=vid, radio=True, limit=limit), 20)
    except Exception:  # noqa: BLE001
        return []
    out = [t for t in (_to_track(i) for i in (data or {}).get("tracks") or []) if t and t.url != last.url]
    return out
