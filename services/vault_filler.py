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

# Artists, not phrases: JioSaavn search matches words inside titles, so "bhojpuri trending songs" returns songs that
# happen to have "Trending" in the name. An artist name returns that artist's real songs.
SEEDS = {
    "Bollywood": ["arijit singh", "atif aslam", "shreya ghoshal", "neha kakkar", "badshah", "jubin nautiyal", "darshan raval",
                  "sonu nigam", "kumar sanu", "udit narayan", "alka yagnik", "lata mangeshkar", "kishore kumar", "mohammed rafi",
                  "yo yo honey singh", "b praak", "vishal mishra", "armaan malik", "mohit chauhan", "pritam", "a r rahman",
                  "tony kakkar", "dhvani bhanushali", "sachet tandon", "parampara thakur", "stebin ben", "ankit tiwari", "mithoon",
                  "palak muchhal", "payal dev", "guru randhawa", "kanika kapoor", "mika singh", "sunidhi chauhan", "shaan",
                  "kk", "sukhwinder singh", "rahat fateh ali khan", "papon", "ash king", "asees kaur", "vishal dadlani",
                  "amit trivedi", "salim sulaiman", "sachin jigar", "javed ali", "benny dayal", "raghav chaitanya", "kaifi khalil"],
    "Punjabi": ["diljit dosanjh", "sidhu moose wala", "ap dhillon", "karan aujla", "jass manak", "ammy virk", "gurdas maan",
                "sunanda sharma", "jazzy b", "babbu maan", "harrdy sandhu", "kaka", "shubh", "ninja", "gippy grewal",
                "mankirt aulakh", "amrinder gill", "satinder sartaaj", "hardy sandhu", "jordan sandhu", "gur sidhu", "nimrat khaira"],
    "Haryanvi": ["sapna choudhary", "masoom sharma", "renuka panwar", "ajay hooda", "diler kharkiya", "pranjal dahiya", "kay d",
                 "sumit goswami", "ruchika jangid", "vijay varma", "raju punjabi", "gajender phogat", "amit saini rohtakiya",
                 "mukesh jaji", "sheenam katholic", "komal chaudhary"],
    "Bhojpuri": ["pawan singh", "khesari lal yadav", "neelkamal singh", "samar singh", "shilpi raj", "arvind akela kallu",
                 "dinesh lal yadav", "ritesh pandey", "priyanka singh", "alka jha", "khushboo jain", "monu albela", "pramod premi yadav",
                 "ankush raja", "amrita dixit", "kajal raghwani", "antra singh priyanka", "ritesh pandey", "ashish yadav",
                 "tuntun yadav", "gunjan singh", "rakesh mishra", "vijay lal yadav", "bharat sharma vyas", "dhananjay mishra"],
}
PAGES = 3  # pages of 40 songs for each name: the first page is the all-time favourites, later pages reach deeper
_JUNK = re.compile(
    r"\b(podcast|episode|chalisa|aarti|bhajan|doha|mantra|kirtan|katha|jaap|stotram|shlok|sloka|ringtone|pravachan|sermon|"
    r"audiobook|asmr|stand.?up|comedy|naat|naats|nasheed|hamd|qawwali|azan|adhan|quran|tilawat|trending|pakistan|pakistani)\b|[\u0600-\u06FF]|^\s*(pb\d|ep\s?\d)|\b[a-z]{1,3}\d{1,3}\s+[a-z]\d{1,3}\b", re.I)


def junk(t: Track) -> bool:
    """Things the JioSaavn search returns that are not songs people ask for (podcast episodes, prayers, 'Pb1 S41')."""
    name = f"{t.title} {getattr(t, 'artist', '') or ''}"
    return bool(_JUNK.search(name)) or len((t.title or "").strip()) < 2


def wanted(t: Track) -> bool:
    """Indian songs only (Hindi / Bhojpuri / Punjabi / Haryanvi ...), and on the worker only the last three years."""
    if t.language and t.language not in config.VAULT_LANGS:
        return False  # english, arabic, urdu, tamil ... are not what this vault is for
    if config.WORKER_MODE and t.year and t.year < datetime.datetime.now(IST).year - 2:
        return False
    return True


status = {"running": False, "stored": 0, "skipped": 0, "failed": 0, "today": 0, "seed": "", "paused": "", "last_error": "", "queued": 0, "now": "", "gb_month": 0.0}
_day = ""
_task: asyncio.Task | None = None


def _paged(lists: list[list[str]]) -> list[str]:
    out = []
    for page in range(PAGES):
        for i in range(max(len(x) for x in lists)):
            out += [f"{x[i]}@{page}" for x in lists if i < len(x)]
    return list(dict.fromkeys(out))  # no name twice


def all_seeds() -> list[str]:
    """Artist searches, genres interleaved so a cycle visits every kind of music early; page 0 of everybody first."""
    return _paged(list(SEEDS.values()))


def worker_seeds() -> list[str]:
    """Second-VPS worker: Bollywood / Hindi and Bhojpuri artists. Only songs of the last three years are kept (see _produce)."""
    return _paged([SEEDS["Bollywood"], SEEDS["Bhojpuri"]])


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
    name, _, page = seed.partition("@")
    found, answered = await saavn.search_checked(name, 40, int(page) if page.isdigit() else 0)
    if not answered:
        status["last_error"] = "JioSaavn not answering"
        await asyncio.sleep(60)
        return
    for t in found:
        key = vault.key_for(t)
        if not key or (t.duration and not 90 <= t.duration <= config.VAULT_MAX_SECONDS) or junk(t) or not wanted(t):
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
