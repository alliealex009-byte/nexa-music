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
import time

import config
from database import credentials as cred
from database import history
from database import vault as db
from services import saavn, vault
from services.models import Track

log = logging.getLogger("vault_filler")

BUSY_CHATS = 8  # pause while this many voice chats are playing: the music comes first
PACE = 2.5  # seconds a worker rests between songs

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
status = {"running": False, "stored": 0, "skipped": 0, "failed": 0, "today": 0, "seed": "", "paused": "", "last_error": "", "queued": 0}
_day = ""
_task: asyncio.Task | None = None


def _charts() -> dict[str, list[str]]:
    """'Top hits' style searches per genre and year, so the filler also covers what is popular, not only named artists."""
    out = {}
    for g in ("bollywood", "punjabi", "haryanvi", "bhojpuri"):
        q = [f"top 50 {g} songs", f"{g} trending songs", f"{g} all time hits", f"best of {g} songs", f"{g} new songs",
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


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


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
        if not key or (t.duration and not 60 <= t.duration <= config.VAULT_MAX_SECONDS):
            continue
        if await vault.already_stored(key, t):  # also the same song stored from another source
            status["skipped"] += 1
            continue
        await q.put(t)
        status["queued"] = q.qsize()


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
            if await vault.already_stored(key, t):
                continue
            url = await saavn.stream_url(t.url[6:])
            if not url:
                status["failed"] += 1
                continue
            rec = await vault.store(key, t, url, nice=True)  # ffmpeg at low priority: live plays keep their CPU
            if rec:
                status["stored"] += 1
                status["today"] += 1
        except Exception as e:  # noqa: BLE001
            status["failed"] += 1
            status["last_error"] = f"{type(e).__name__}: {e}"[:140]
            log.info("fill failed: %s", status["last_error"])
            await asyncio.sleep(5)
        await asyncio.sleep(PACE)


async def run():
    """Supervisor: top plays of your groups first, then the rotating seeds, forever (until switched off)."""
    status["running"] = True
    pos = int((await cred.get_kv("vf_pos")) or 0)
    seeds = all_seeds()
    first = True
    while True:
        if not (config.VAULT_FILL and vault.enabled()):
            status["paused"] = "off"
            await asyncio.sleep(60)
            continue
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
    return (f"Filler: {'ON' if config.VAULT_FILL else 'OFF'} · workers {config.VAULT_FILL_WORKERS} · cap {config.VAULT_FILL_CAP}/day\n"
            f"Filled {s['stored']} (today {s['today']}) · already there {s['skipped']} · failed {s['failed']} · waiting {s['queued']}\n"
            f"Now: {s['seed'] or '-'}" + (f" · paused: {s['paused']}" if s["paused"] else "")
            + (f"\nLast error: {s['last_error']}" if s["last_error"] else ""))
