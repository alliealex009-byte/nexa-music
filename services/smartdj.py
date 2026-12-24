"""Nexa Smart DJ: picks the next song from the host's taste, the group's taste, the mood and the energy.

Everything that ranks songs is local Python (no AI call per song). An optional small LLM (any OpenAI-compatible endpoint,
DJ_LLM_*) is used ONLY to understand a typed request such as "Ria, aaj kuch chill aur romantic bajao"; without it, or when
it fails, a built-in keyword parser (English + Hinglish) does the same job.

Honest limits: the bot has no audio analysis, so a song's mood/energy is ESTIMATED from its title and the requested mood and
is labelled as an estimate; real measured features are only possible when a provider supplies them (none does today).
"""
import asyncio
import json
import logging
import math
import re
import time
import zlib
from collections import defaultdict

import aiohttp

import config
from database import dj as db
from services import taste
from services.models import Track
from utils.versions import song_key

log = logging.getLogger("smartdj")

MOODS = {
    "romantic": ["romantic", "love", "pyaar", "pyar", "ishq", "mohabbat", "dil", "tum hi ho", "kesariya", "sanam", "tera ban", "rangrez"],
    "sad": ["sad", "dard", "judai", "bewafa", "alvida", "broken", "tanha", "rula", "aansu", "heartbreak", "gham", "bekhayali"],
    "happy": ["happy", "khushi", "masti", "gud naal", "badtameez", "joy", "cheerful"],
    "chill": ["chill", "lofi", "lo-fi", "slowed", "reverb", "calm", "soft", "acoustic", "unplugged", "mashup chill"],
    "energetic": ["energetic", "energy", "workout", "gym", "pump", "power", "fire", "beast"],
    "emotional": ["emotional", "emotion", "maa", "yaadein", "yaad", "bichhad", "judaa", "dil ko", "tere liye"],
    "party": ["party", "dance", "dj", "club", "remix", "nachle", "bhangra", "dhol", "naach", "banger", "beat"],
    "devotional": ["devotional", "bhakti", "aarti", "bhajan", "ram", "krishna", "shiv", "hanuman", "mantra", "chalisa", "gayatri"],
    "focus": ["focus", "study", "instrumental", "concentration", "work", "meditation", "ambient", "piano"],
    "nostalgic": ["nostalgic", "old", "90s", "80s", "retro", "purane", "classic", "golden", "kumar sanu", "kishore", "rafi", "lata"],
    "relaxed": ["relaxed", "relax", "sukoon", "peace", "sleep", "night drive", "late night", "slow"],
}
# rough energy per mood (0-1): used as the TARGET the DJ steers towards and as an ESTIMATE for a song
MOOD_ENERGY = {"romantic": 0.35, "sad": 0.25, "happy": 0.65, "chill": 0.25, "energetic": 0.9, "emotional": 0.3, "party": 0.88,
               "devotional": 0.4, "focus": 0.2, "nostalgic": 0.4, "relaxed": 0.2}
CONFLICT = {("party", "sad"), ("party", "relaxed"), ("party", "focus"), ("party", "devotional"), ("energetic", "sad"),
            ("energetic", "relaxed"), ("energetic", "focus"), ("sad", "happy"), ("sad", "party"), ("chill", "energetic"),
            ("chill", "party")}
LANGS = {"punjabi": ["punjabi", "diljit", "sidhu", "karan aujla", "ap dhillon", "gippy"], "haryanvi": ["haryanvi", "sapna", "masoom sharma", "renuka"],
         "bhojpuri": ["bhojpuri", "pawan singh", "khesari", "nirahua"], "hindi": ["hindi", "bollywood"], "english": ["english"],
         "tamil": ["tamil"], "telugu": ["telugu"], "bengali": ["bengali"], "marathi": ["marathi"], "gujarati": ["gujarati"]}
MAX_STEP = 0.25  # energy never jumps by more than this from one song to the next (unless listeners ask for it)
PROFILE_TOP = 60

# ------------------------------------------------------------------------------------------------ group state
_state: dict[int, dict] = {}
_locks: defaultdict = defaultdict(asyncio.Lock)
_recent_artists: dict[int, list] = defaultdict(list)
_profile_cache: dict[int, tuple[float, dict | None]] = {}
PROFILE_TTL = 120


def enabled_globally() -> bool:
    return bool(config.SMART_DJ_ENABLED)


async def group(chat_id: int) -> dict:
    st = _state.get(chat_id)
    if st is None:
        try:
            st = await db.get_group(chat_id)
        except Exception:  # noqa: BLE001
            st = {}
        if not st:
            st = {"enabled": True}   # groups that never touched the setting start with the DJ on
        _state[chat_id] = st
    return st


async def save_group(chat_id: int, st: dict) -> None:
    _state[chat_id] = st
    try:
        await db.put_group(chat_id, st)
    except Exception:  # noqa: BLE001
        log.info("dj group save failed", exc_info=True)


async def is_on(chat_id: int) -> bool:
    return enabled_globally() and bool((await group(chat_id)).get("enabled"))


# ------------------------------------------------------------------------------------------------ understanding requests
def parse_local(text: str) -> dict:
    """Natural language -> {intent, mood[], energy_min, energy_max, language, genre, artist}. Keyword based, English + Hinglish."""
    low = " " + re.sub(r"[^\w\s\-]", " ", (text or "").lower()) + " "
    moods = [m for m, kws in MOODS.items() if m in low or any(f" {k} " in low or (len(k) > 4 and k in low) for k in kws)]
    lang = next((l for l, kws in LANGS.items() if any(k in low for k in kws)), None)
    artist = None
    m = re.search(r"(?:of|by|ke|ka|ki)\s+([a-z][a-z .]{2,30}?)(?:\s+(?:songs?|gaane|gane|ke|ka|ki)|$)", low.strip())
    if m and m.group(1).strip() not in MOODS and m.group(1).strip() not in LANGS:
        artist = m.group(1).strip()
    if "arijit" in low:
        artist = "arijit singh"
    moods = moods[:3]
    lo = hi = None
    if moods:
        e = [MOOD_ENERGY[x] for x in moods]
        lo, hi = max(0.0, min(e) - 0.15), min(1.0, max(e) + 0.15)
    if re.search(r"\b(slow|soft|dheema|halka)\b", low):
        lo, hi = 0.1, 0.4
    if re.search(r"\b(fast|upbeat|tez|loud|jor)\b", low):
        lo, hi = 0.65, 1.0
    intent = "set_music_context" if (moods or lang or artist or lo is not None) else "unknown"
    return {"intent": intent, "mood": moods, "energy_min": lo, "energy_max": hi, "language": lang, "genre": None, "artist": artist}


def validate(d) -> dict | None:
    """Accept only well-formed model output; anything else is dropped (the local parser takes over)."""
    if not isinstance(d, dict) or d.get("intent") not in ("set_music_context", "unknown"):
        return None
    moods = [m for m in (d.get("mood") or []) if isinstance(m, str) and m.lower() in MOODS][:3]

    def num(x):
        return max(0.0, min(1.0, float(x))) if isinstance(x, (int, float)) else None

    lo, hi = num(d.get("energy_min")), num(d.get("energy_max"))
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo

    def txt(x):
        return x.strip().lower()[:40] if isinstance(x, str) and x.strip() else None

    return {"intent": d["intent"], "mood": [m.lower() for m in moods], "energy_min": lo, "energy_max": hi,
            "language": txt(d.get("language")), "genre": txt(d.get("genre")), "artist": txt(d.get("artist"))}


_llm_cache: dict[str, tuple[float, dict]] = {}
_llm_times: list[float] = []
LLM_PER_MINUTE = 20
LLM_RETRIES = 1
_llm_fail_until = 0.0


async def _llm(text: str) -> dict | None:
    global _llm_fail_until
    if not (config.DJ_LLM_URL and config.DJ_LLM_MODEL) or time.time() < _llm_fail_until:
        return None
    now = time.time()
    _llm_times[:] = [t for t in _llm_times if now - t < 60]
    if len(_llm_times) >= LLM_PER_MINUTE:  # rate limit
        return None
    _llm_times.append(now)
    sysmsg = ("Convert the user's music request into JSON only: {\"intent\":\"set_music_context\"|\"unknown\",\"mood\":[from "
              + ",".join(MOODS) + "],\"energy_min\":0-1|null,\"energy_max\":0-1|null,\"language\":string|null,\"genre\":string|null,"
              "\"artist\":string|null}. No prose.")
    body = {"model": config.DJ_LLM_MODEL, "temperature": 0, "max_tokens": 150,
            "messages": [{"role": "system", "content": sysmsg}, {"role": "user", "content": text[:300]}]}
    headers = {"Authorization": f"Bearer {config.DJ_LLM_KEY}"} if config.DJ_LLM_KEY else {}
    for attempt in range(LLM_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=config.DJ_LLM_TIMEOUT)) as s:
                async with s.post(config.DJ_LLM_URL, json=body, headers=headers) as r:
                    if r.status != 200:
                        raise RuntimeError(f"http {r.status}")
                    data = await r.json(content_type=None)
            content = data["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", content, re.S)
            ok = validate(json.loads(m.group(0))) if m else None
            if ok:
                return ok
        except Exception as e:  # noqa: BLE001
            log.info("DJ model failed (%s)", type(e).__name__)
    _llm_fail_until = time.time() + 60  # provider trouble: use the local parser for a minute
    return None


async def understand(text: str) -> dict:
    """The optional model first (cached, rate limited, validated), the local parser otherwise. Never raises."""
    key = " ".join(re.findall(r"\w+", (text or "").lower()))
    hit = _llm_cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    res = None
    try:
        res = await _llm(text)
    except Exception:  # noqa: BLE001
        res = None
    res = res or parse_local(text)
    if len(_llm_cache) > 500:
        _llm_cache.clear()
    _llm_cache[key] = (time.time(), res)
    return res


# ------------------------------------------------------------------------------------------------ profiles
def _decay(d: dict, now: float) -> dict:
    t = d.get("t") or now
    f = math.pow(0.5, max(0.0, now - t) / 86400 / config.DJ_HALF_LIFE_DAYS)
    for part in ("artists", "tokens", "lang"):
        d[part] = {k: v * f for k, v in (d.get(part) or {}).items() if abs(v * f) > 0.02}
    d["t"] = now
    return d


def _artist_name(title: str) -> str:
    return taste.artist_of(title)


def signal_weight(event: str, frac: float) -> float:
    """A skip is not a dislike: how much of the song was heard decides how much it counts (<25% full, <75% half, later none)."""
    w = config.DJ_EVENT_WEIGHTS.get(event, 0.0)
    if event == "skip":
        return w if frac < 0.25 else (w / 2 if frac < 0.75 else 0.0)
    return w


async def profile(user_id: int) -> dict | None:
    c = _profile_cache.get(user_id)
    if c and time.time() - c[0] < PROFILE_TTL:
        return c[1]
    try:
        p = await db.get_profile(user_id)
    except Exception:  # noqa: BLE001
        p = None
    _profile_cache[user_id] = (time.time(), p)
    return p


async def record(user_id: int, chat_id: int, track: Track, event: str, frac: float = 1.0) -> bool:
    """One listening signal. Opted-out users are not learned from; repeats within an hour are ignored."""
    if not user_id or not enabled_globally() or not (await group(chat_id)).get("enabled"):
        return False
    try:
        p = await db.get_profile(user_id) or {}
        if p.get("optout"):
            return False
        w = signal_weight(event, frac)
        if w == 0:
            return False
        if not await db.add_event(user_id, chat_id, song_key(track.title), track.title, event, frac):
            return False
        now = time.time()
        p = _decay(p, now)
        p.setdefault("artists", {})
        p.setdefault("tokens", {})
        p.setdefault("lang", {})
        a = _artist_name(track.title)
        if a:
            p["artists"][a] = p["artists"].get(a, 0) + w
        for tok in taste.tokens_of(track.title):
            p["tokens"][tok] = p["tokens"].get(tok, 0) + w / 3
        low = track.title.lower()
        for l, kws in LANGS.items():
            if any(k in low for k in kws):
                p["lang"][l] = p["lang"].get(l, 0) + w
        for part in ("artists", "tokens", "lang"):  # keep it small
            p[part] = dict(sorted(p[part].items(), key=lambda kv: -abs(kv[1]))[:PROFILE_TOP])
        p["n"] = p.get("n", 0) + 1
        p["optout"] = False
        await db.put_profile(user_id, dict(p))
        _profile_cache.pop(user_id, None)
        return True
    except Exception:  # noqa: BLE001
        log.info("dj record failed", exc_info=True)
        return False


def match(p: dict | None, title: str) -> float:
    """How well a song fits a personal profile: -1 (disliked) .. +1 (favourite). 0 when nothing is known."""
    if not p or p.get("optout"):
        return 0.0
    now = time.time()
    if now - (p.get("t") or 0) > 90 * 86400:  # a stale profile must not steer today's music
        return 0.0
    f = math.pow(0.5, max(0.0, now - (p.get("t") or now)) / 86400 / config.DJ_HALF_LIFE_DAYS)
    low = title.lower()
    arts = p.get("artists") or {}
    top = max([abs(v) for v in arts.values()] or [1.0])
    s_art = 0.0
    for name, w in arts.items():
        if name in low:
            s_art = max(-1.0, min(1.0, w * f / top)) if abs(w) >= abs(s_art) else s_art
    toks = p.get("tokens") or {}
    ttop = max([abs(v) for v in toks.values()] or [1.0])
    s_tok = sum(toks.get(t, 0) * f for t in taste.tokens_of(title)) / (ttop * 3)
    s_tok = max(-1.0, min(1.0, s_tok))
    s_lang = 0.0
    for l, w in (p.get("lang") or {}).items():
        if any(k in low for k in LANGS.get(l, [])):
            s_lang = max(-1.0, min(1.0, w * f / 5))
    return max(-1.0, min(1.0, 0.6 * s_art + 0.3 * s_tok + 0.1 * s_lang))


# ------------------------------------------------------------------------------------------------ song features (ESTIMATED)
def estimate(title: str, moods: list[str] | None = None) -> dict:
    """Mood tags and an energy guess from the title. Flagged estimated=True: never a measurement."""
    low = " " + title.lower() + " "
    tags = [m for m, kws in MOODS.items() if any(k in low for k in kws)][:3]
    if tags:
        e = sum(MOOD_ENERGY[t] for t in tags) / len(tags)
    else:
        e = 0.5
    return {"mood": tags, "energy": round(e, 2), "estimated": True}


def mood_match(song_moods: list[str], want: list[str]) -> float:
    if not want:
        return 0.5
    if not song_moods:
        return 0.45  # unknown: slightly below neutral, never a hard "no"
    if set(song_moods) & set(want):
        return 1.0
    if any((a, b) in CONFLICT or (b, a) in CONFLICT for a in song_moods for b in want):
        return 0.0
    return 0.4


def next_energy_target(cur: float | None, goal: float) -> float:
    """Move toward the goal in small steps: slow romantic -> soft Bollywood -> upbeat -> dance, not a sudden jump."""
    if cur is None:
        return goal
    return cur + max(-MAX_STEP, min(MAX_STEP, goal - cur))


# ------------------------------------------------------------------------------------------------ ranking
def weights(host_w: float, group_w: float, mood_w: float, n_active_others: int) -> tuple[float, float, float]:
    """Host 50 / group 30 / mood+energy 20 by default; the host counts for more when nobody else is taking part and the group
    for more when many people are. Always normalised to 1."""
    if n_active_others == 0:
        host_w, group_w = host_w + 0.2, max(0.0, group_w - 0.2)
    elif n_active_others >= 3:
        host_w, group_w = max(0.0, host_w - 0.15), group_w + 0.15
    tot = (host_w + group_w + mood_w) or 1.0
    return host_w / tot, group_w / tot, mood_w / tot


def _chance(chat_id: int, title: str) -> float:
    """Stable 0..1 number per (group, song): the discovery draw does not flicker between calls."""
    return (zlib.crc32(f"{chat_id}|{song_key(title)}".encode()) % 1000) / 1000.0


async def group_match(chat_id: int, title: str, active: dict[int, int], host_id: int) -> float:
    """Weighted average of the active listeners' matches. Each person's influence is capped (sqrt of activity, at most 3), so one
    person pressing buttons cannot take over; people with no signals (or an opt-out) simply don't take part."""
    num = den = 0.0
    for uid, n in active.items():
        if uid == host_id:
            continue
        p = await profile(uid)
        if not p or p.get("optout"):
            continue
        w = min(math.sqrt(max(n, 1)), 3.0)
        num += w * match(p, title)
        den += w
    return num / den if den else 0.0


async def rank(chat_id: int, last: Track, candidates: list[Track]) -> list[Track]:
    """Re-order autoplay candidates by the hybrid score. On any failure the original order is returned (autoplay keeps working)."""
    if not candidates or not await is_on(chat_id):
        return candidates
    try:
        async with _locks[chat_id]:
            return await _rank(chat_id, last, candidates)
    except Exception:  # noqa: BLE001
        log.info("smart dj rank failed", exc_info=True)
        return candidates


async def _rank(chat_id: int, last: Track, candidates: list[Track]) -> list[Track]:
    st = await group(chat_id)
    host_id = int(st.get("host") or 0)
    mode = st.get("mode", "hybrid")
    hp = await profile(host_id) if host_id else None
    active = await db.active_users(chat_id, 30)
    others = len([u for u in active if u != host_id])
    hw, gw, mw = weights(*config.DJ_WEIGHTS, others)
    if mode == "host":
        hw, gw = hw + gw, 0.0
    elif mode == "group":
        gw, hw = gw + hw, 0.0
    moods = st.get("mood") or []
    lo, hi = st.get("energy_min"), st.get("energy_max")
    goal = (lo + hi) / 2 if lo is not None and hi is not None else (sum(MOOD_ENERGY[m] for m in moods) / len(moods) if moods else None)
    cur_e = st.get("energy_now")
    if cur_e is None:
        cur_e = estimate(last.title)["energy"]
    target = next_energy_target(cur_e, goal) if goal is not None else None
    disc = float(st.get("discovery", config.DJ_DISCOVERY))
    gprof = await taste.for_chat(chat_id)
    recent_a = _recent_artists[chat_id][-3:]
    if not (hp or gprof or active or moods):
        return candidates  # nothing learned about this group yet: keep autoplay's own order (cached songs first)
    scored = []
    for t in candidates:
        f = estimate(t.title)
        host_m = match(hp, t.title) if hp else (taste.score(gprof, t.title) / 1.5 if gprof else 0.0)
        grp_m = await group_match(chat_id, t.title, active, host_id) if gw else 0.0
        mood_m = mood_match(f["mood"], moods)
        en_m = 1 - min(1.0, abs(f["energy"] - target)) if target is not None else 0.5
        s = hw * host_m + gw * grp_m + mw * 0.6 * mood_m + mw * 0.4 * en_m
        familiar = host_m > 0.05 or grp_m > 0.05
        if not familiar and _chance(chat_id, t.title) < disc:
            s += 0.15  # controlled discovery: some new music outside the usual
        a = _artist_name(t.title)
        if a and a in recent_a:
            s -= 0.25 * recent_a.count(a)  # artist repetition
        scored.append((s, t, f))
    scored.sort(key=lambda x: -x[0])
    if scored and target is not None:
        st["energy_now"] = scored[0][2]["energy"]
        _state[chat_id] = st
    return [t for _, t, _ in scored]


async def mood_candidates(chat_id: int) -> list[Track]:
    """Songs for the requested mood/language, through the normal search (free providers only). Empty without a mood."""
    st = await group(chat_id)
    moods, lang, artist = st.get("mood") or [], st.get("language"), st.get("artist")
    if not (moods or lang or artist):
        return []
    from services import music_search

    q = " ".join([artist or "", lang or "", *moods[:2], "songs"]).strip()
    try:
        return await asyncio.wait_for(music_search.search(q, 8, allow_keys=False), 20)
    except Exception:  # noqa: BLE001
        return []


def note_played(chat_id: int, track: Track) -> None:
    a = _artist_name(track.title)
    if a:
        r = _recent_artists[chat_id]
        r.append(a)
        del r[:-6]


async def on_track_end(chat_id: int, track: Track, skipped: bool, frac: float) -> None:
    """Passive signals from the player: a finished song (+1 for the person who asked) or an early skip (-2 scaled by how much was heard)."""
    if not enabled_globally() or not track or getattr(track, "requested_by", 0) == 0:
        return
    note_played(chat_id, track)
    await record(track.requested_by, chat_id, track, "skip" if skipped else "complete", frac)


def describe(st: dict) -> str:
    w = weights(*config.DJ_WEIGHTS, 1)
    en = "Adaptive" if st.get("energy_min") is None else f"{st['energy_min']:.1f}–{st['energy_max']:.1f}"
    return (f"🎧 <b>NEXA SMART DJ</b>\n\nStatus: <b>{'Enabled' if st.get('enabled') else 'Off'}</b>\n"
            f"Mode: <b>{st.get('mode', 'hybrid').title()}</b>\nMood: <b>{', '.join(st.get('mood') or []) or 'Automatic'}</b>\n"
            f"Energy: <b>{en}</b>\nDiscovery: <b>{int(float(st.get('discovery', config.DJ_DISCOVERY)) * 100)}%</b>\n\n"
            f"Host taste: {int(config.DJ_WEIGHTS[0] * 100)}%\nGroup consensus: {int(config.DJ_WEIGHTS[1] * 100)}%\n"
            f"Mood and energy: {int(config.DJ_WEIGHTS[2] * 100)}%\n<i>(these shift automatically with how many people take part)</i>\n\n"
            "<i>Mood and energy are estimated from song titles, not measured.</i>")
