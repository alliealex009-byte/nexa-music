"""Vault filler: in the background, store popular Indian songs (Bollywood, Punjabi, Haryanvi, Bhojpuri) in the vault
channel ahead of time, so they play fast everywhere without any search/download cost later.

* Source is JioSaavn only (free, no YouTube load, no risk to your YouTube cookies/helpers).
* First the songs people really play in your groups, then a rotating list of artists / genres.
* Gentle by design: ffmpeg runs at low priority, workers pause while many voice chats are active, a daily cap stops it.
* OFF until the owner turns it on:  /vault fill on   (workers: /vault fill workers 2   daily cap: /vault fill cap 300)
"""
import asyncio
import datetime
import logging
import random
import re
import time

import config
from database import credentials as cred
from database import history
from database import vault as db
from services import saavn, vault
from services.models import Track

log = logging.getLogger("vault_filler")

BUSY_CHATS = 8  # pause while this many voice chats are playing: the music comes first
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
MAX_TRIES = 2  # a song that fails this many times is skipped (it is not tried again and again)
SONG_TIMEOUT = 420  # one song (download + convert + upload) never blocks a worker longer than this
_bad: dict[str, int] = {}
_cool = {"until": 0.0, "step": 0}  # shared back-off when JioSaavn / Telegram say "too many requests"

SEEDS = {
    "Bollywood": ["arijit singh best songs", "atif aslam hits", "shreya ghoshal hits", "neha kakkar songs", "badshah songs",
                  "jubin nautiyal songs", "darshan raval songs", "sonu nigam hits", "kumar sanu 90s hits", "udit narayan hits",
                  "alka yagnik hits", "lata mangeshkar hits", "kishore kumar hits", "mohammed rafi hits", "latest bollywood songs",
                  "bollywood romantic songs", "bollywood party songs", "bollywood sad songs", "90s bollywood songs",
                  "2000s bollywood songs", "bollywood dance songs", "yo yo honey singh songs", "b praak songs", "vishal mishra songs",
                  "armaan malik songs", "mohit chauhan songs", "pritam hits", "a r rahman hits", "tony kakkar songs", "dhvani bhanushali songs"],
    "Punjabi": ["diljit dosanjh songs", "sidhu moose wala songs", "ap dhillon songs", "karan aujla songs", "guru randhawa songs",
                "jass manak songs", "ammy virk songs", "gurdas maan songs", "sunanda sharma songs", "jazzy b songs", "babbu maan songs",
                "harrdy sandhu songs", "b praak punjabi songs", "latest punjabi songs", "punjabi party songs", "punjabi romantic songs",
                "kaka songs", "shubh songs", "ninja punjabi songs", "gippy grewal songs", "mankirt aulakh songs", "amrinder gill songs"],
    "Haryanvi": ["sapna choudhary songs", "masoom sharma songs", "renuka panwar songs", "ajay hooda songs", "diler kharkiya songs",
                 "pranjal dahiya songs", "kay d songs", "sumit goswami songs", "ruchika jangid songs", "vijay varma songs",
                 "latest haryanvi songs", "haryanvi dj songs", "haryanvi dance songs", "raju punjabi songs", "gajender phogat songs"],
    "Bhojpuri": ["pawan singh songs", "khesari lal yadav songs", "neelkamal singh songs", "samar singh songs", "shilpi raj songs",
                 "arvind akela kallu songs", "dinesh lal yadav nirahua songs", "ritesh pandey songs", "priyanka singh bhojpuri songs",
                 "latest bhojpuri songs", "bhojpuri dj songs", "bhojpuri holi songs", "bhojpuri chhath songs", "bhojpuri romantic songs",
                 "alka jha bhojpuri songs", "khushboo jain bhojpuri songs"],
}
_JUNK = re.compile(
    r"\b(podcast|episode|chalisa|aarti|bhajan|doha|mantra|kirtan|katha|jaap|stotram|shlok|sloka|ringtone|pravachan|sermon|"
    r"audiobook|asmr|stand.?up|comedy)\b|^\s*(pb\d|ep\s?\d)|\b[a-z]{1,3}\d{1,3}\s+[a-z]\d{1,3}\b", re.I)


def junk(t: Track) -> bool:
    """Things the JioSaavn search returns that are not songs people ask for (podcast episodes, prayers, 'Pb1 S41')."""
    name = f"{t.title} {getattr(t, 'artist', '') or ''}"
    return bool(_JUNK.search(name)) or len((t.title or "").strip()) < 2


status = {"running": False, "stored": 0, "skipped": 0, "failed": 0, "today": 0, "seed": "", "paused": "", "last_error": "", "queued": 0, "now": "", "gb_month": 0.0}
_day = ""
_task: asyncio.Task | None = None


def _charts() -> dict[str, list[str]]:
    """'Top hits' style searches per genre and year, so the filler also covers what is popular, not only named artists."""
    out = {}
    for g in ("bollywood", "punjabi", "haryanvi", "bhojpuri"):
        q = [f"top hits {g} songs", f"{g} trending songs", f"{g} all time hits", f"best of {g} songs", f"{g} new songs",
             f"{g} romantic hits", f"{g} sad songs", f"{g} party hits", f"old {g} songs", f"{g} superhit songs"]
        q += [f"{g} hits {y}" for y in range(2026, 2009, -1)]
        out[g] = q
    return out


def all_seeds() -> list[str]:
    """Interleave the genres so a cycle visits every kind of music early, not Bollywood first for hours."""
    lists = list(SEEDS.values()) + list(_charts().values())
    out = []
    for i in range(max(len(x) for x in lists)):
        out += [x[i] for x in lists if i < len(x)]
    return out


def worker_seeds() -> list[str]:
    """Second-VPS worker: what has been trending in the last three years in Hindi / Bollywood / Bhojpuri."""
    months = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
    kinds = ["top hits", "trending", "latest", "romantic", "sad", "party", "dj remix", "superhit", "viral", "new", "lofi", "dance"]
    now = datetime.datetime.now(IST)
    years = [now.year, now.year - 1, now.year - 2]
    per_genre = []
    for g in ("hindi", "bollywood", "bhojpuri"):
        lst = [f"{g} {k} songs {y}" for y in years for k in kinds]
        lst += [f"{g} songs {m} {y}" for y in years for m in months]
        lst += [f"{g} movie songs {y}" for y in years] + [f"{g} wedding songs {y}" for y in years]
        per_genre.append(lst)
    out = []
    for i in range(max(len(x) for x in per_genre)):
        out += [x[i] for x in per_genre if i < len(x)]
    return out


def seed_list() -> list[str]:
    return worker_seeds() if config.WORKER_MODE else all_seeds()


def _today() -> str:
    return datetime.datetime.now(IST).strftime("%Y-%m-%d")


def in_window(now: datetime.datetime | None = None) -> bool:
    """True when the filler may work: inside the Indian-time window (default 01:00-04:00), or any time with 'always'."""
    w = (config.VAULT_FILL_WINDOW or "always").lower()
    if w == "always":
        return True
    try:
        a, b = (int(x) % 24 for x in w.split("-"))
    except ValueError:
        return True
    h = (now or datetime.datetime.now(IST)).hour
    return a <= h < b if a < b else (h >= a or h < b)  # also works for windows past midnight, like 23-3


def window_text() -> str:
    w = (config.VAULT_FILL_WINDOW or "always").lower()
    return "all day (slowly)" if w == "always" else f"{w.replace('-', ':00-')}:00 IST"


def _rate_limited(text: str) -> bool:
    t = (text or "").lower()
    return any(x in t for x in ("429", "too many", "rate", "blocked", "forbidden", "403", "retry after"))


async def _wait_window():
    while config.VAULT_FILL and not in_window():
        status["paused"] = f"waiting for the night window ({window_text()})"
        await asyncio.sleep(60)
    while time.time() < _cool["until"]:
        status["paused"] = "cooling down after a rate limit"
        await asyncio.sleep(10)


def _busy() -> bool:
    try:
        from services import player
        return len(player._clock) >= BUSY_CHATS
    except Exception:  # noqa: BLE001
        return False


async def _produce(q: asyncio.Queue, seed: str):
    """Songs for one search that are not in the vault yet."""
    found, answered = await saavn.search_checked(seed, 40)
    if not answered:
        status["last_error"] = "JioSaavn not answering"
        await asyncio.sleep(60)
        return
    for t in found:
        key = vault.key_for(t)
        if not key or (t.duration and not 90 <= t.duration <= config.VAULT_MAX_SECONDS) or junk(t):
            continue
        if await vault.already_stored(key, t):  # also the same song stored from another source
            status["skipped"] += 1
            continue
        await q.put(t)
        status["queued"] = q.qsize()


async def _count_bandwidth(size: int):
    """Everything the filler moves in a month (download + upload) is counted; VAULT_FILL_GB_MONTH stops it before a data cap."""
    month = datetime.datetime.now(IST).strftime("%Y-%m")
    try:
        used = float((await cred.get_kv(f"vf_bw_{month}")) or 0) + size * 2 / 1e9
        await cred.set_kv(f"vf_bw_{month}", f"{used:.4f}")
        status["gb_month"] = used
    except Exception:  # noqa: BLE001
        pass


async def _wait_budget():
    while config.VAULT_FILL and config.VAULT_FILL_GB_MONTH and status["gb_month"] >= config.VAULT_FILL_GB_MONTH:
        status["paused"] = f"monthly data budget reached ({config.VAULT_FILL_GB_MONTH:g} GB)"
        await asyncio.sleep(600)


def _back_off():
    """Everybody rests, longer each time in a row (1, 2, 4 ... 15 minutes), so a limit is never hammered."""
    _cool["step"] = min(_cool["step"] + 1, 5)
    _cool["until"] = time.time() + min(900, 30 * 2 ** _cool["step"])


async def _worker(q: asyncio.Queue, n: int):
    global _day
    while config.VAULT_FILL and vault.enabled():
        try:
            t: Track = await asyncio.wait_for(q.get(), 5)
        except asyncio.TimeoutError:
            if q.empty():
                return  # nothing left in this round: the supervisor refills
            continue
        status["queued"] = q.qsize()
        try:
            await _wait_window()
            await _wait_budget()
            while _busy() and config.VAULT_FILL:
                status["paused"] = "many voice chats active"
                await asyncio.sleep(30)
            status["paused"] = ""
            if _today() != _day:
                _day, status["today"] = _today(), 0
            if status["today"] >= config.VAULT_FILL_CAP:
                status["paused"] = "daily cap reached"
                await asyncio.sleep(600)
                continue
            key = vault.key_for(t)
            if _bad.get(key, 0) >= MAX_TRIES or await vault.already_stored(key, t):
                continue
            url = await saavn.stream_url(t.url[6:])
            if not url:
                _bad[key] = _bad.get(key, 0) + 1
                status["failed"] += 1
                _back_off()
                continue
            _song, _artist = vault.split_title(t.title)
            status["now"] = f"{_song[:60]} — {_artist or '?'}"[:90]
            rec = await asyncio.wait_for(vault.store(key, t, url, nice=True), SONG_TIMEOUT)  # ffmpeg at low priority
            if rec:
                status["stored"] += 1
                status["today"] += 1
                _cool["step"] = 0
                await _count_bandwidth(rec.get("size") or 0)
        except Exception as e:  # noqa: BLE001
            _bad[vault.key_for(t) or t.title] = _bad.get(vault.key_for(t) or t.title, 0) + 1
            status["failed"] += 1
            status["last_error"] = f"{type(e).__name__}: {e}"[:140]
            log.info("fill failed: %s", status["last_error"])
            if _rate_limited(status["last_error"]):
                _back_off()
            await asyncio.sleep(5)
        await asyncio.sleep(config.VAULT_FILL_PACE * (0.8 + 0.4 * random.random()))


async def run():
    """Supervisor: top plays of your groups first, then the rotating seeds, forever (until switched off)."""
    status["running"] = True
    try:
        status["gb_month"] = float((await cred.get_kv(f"vf_bw_{datetime.datetime.now(IST).strftime('%Y-%m')}")) or 0)
    except ValueError:
        pass
    pos = int((await cred.get_kv("vf_pos")) or 0)
    seeds = seed_list()
    first = not config.WORKER_MODE
    while True:
        if not (config.VAULT_FILL and vault.enabled()):
            status["paused"] = "off"
            await asyncio.sleep(60)
            continue
        await _wait_window()
        status["paused"] = ""
        q: asyncio.Queue = asyncio.Queue(maxsize=60)
        workers = [asyncio.ensure_future(_worker(q, i)) for i in range(max(1, min(config.VAULT_FILL_WORKERS, 3)))]
        try:
            if first:  # what your own groups play comes first
                first = False
                for title in await history.top_global(30, 150):
                    status["seed"] = title[:60]
                    await _produce(q, title)
                    await asyncio.sleep(0.5)
            for _ in range(5):  # five seeds per round, then the supervisor re-checks the switches
                seed = seeds[pos % len(seeds)]
                status["seed"] = seed
                await _produce(q, seed)
                pos += 1
                await cred.set_kv("vf_pos", str(pos))
                await asyncio.sleep(1)
            await asyncio.gather(*workers, return_exceptions=True)
        except Exception as e:  # noqa: BLE001
            status["last_error"] = f"{type(e).__name__}: {e}"[:140]
            log.info("filler round failed", exc_info=True)
            await asyncio.sleep(30)
        finally:
            for w in workers:
                w.cancel()


def start():
    global _task
    if _task is None or _task.done():
        _task = asyncio.ensure_future(run())


def describe() -> str:
    s = status
    return (f"Filler: {'ON' if config.VAULT_FILL else 'OFF'} · workers {config.VAULT_FILL_WORKERS} · cap {config.VAULT_FILL_CAP}/day"
            f" · hours {window_text()} · pace {config.VAULT_FILL_PACE:g}s\n"
            f"Filled {s['stored']} (today {s['today']}) · already there {s['skipped']} · failed {s['failed']} · waiting {s['queued']}\n"
            f"Now storing: {s['now'] or '-'}\nSearching: {s['seed'] or '-'}"
            + (f"\nData this month: {s['gb_month']:.1f} GB" + (f" of {config.VAULT_FILL_GB_MONTH:g}" if config.VAULT_FILL_GB_MONTH else "") if s["gb_month"] else "") + (f" · paused: {s['paused']}" if s["paused"] else "")
            + (f"\nLast error: {s['last_error']}" if s["last_error"] else ""))
