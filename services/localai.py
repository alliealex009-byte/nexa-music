"""Local AI (Ollama, e.g. Qwen 2.5 3B on the second VPS) that polishes autoplay.

How it fits: the main bot never talks to Ollama directly (no open port on the worker machine). It drops a small job into
the shared Redis; the worker that lives next to Ollama picks it up, asks the model and puts the answer back.
The AI only RE-ORDERS songs that the normal autoplay already found and approved: it can never add a song, and when it is
off, slow or wrong, autoplay simply uses its normal order. Nothing here can stop the music."""
import asyncio
import json
import logging
import re
import time
import uuid

import aiohttp

import config
from services import rstore

log = logging.getLogger("localai")

Q = "nx:ai:q"  # jobs waiting
R = "nx:ai:r:"  # + job id: the answer
ALIVE = "nx:ai:alive"  # set by the worker every 30 s while Ollama answers
STAT = "nx:ai:stat"


async def alive() -> bool:
    """Is an AI worker up, and has the owner not switched the AI off (/ai off)?"""
    if not rstore.enabled():
        return False
    try:
        if await rstore.cfg_get("ai", "1") == "0":
            return False
        return await rstore.call("EXISTS", ALIVE) == 1
    except Exception:  # noqa: BLE001
        return False


def _prompt(last: str, recent: list[str], cands: list[str], want: int) -> str:
    lines = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(cands))
    hist = "; ".join(recent[:5]) or "-"
    return (
        "You are a music DJ for an Indian Telegram voice chat. Choose the songs to play NEXT.\n"
        f"Song that just played: {last}\n"
        f"Earlier songs: {hist}\n"
        "Candidates:\n" + lines + "\n\n"
        f"Pick the best {want} candidates in playing order. Prefer the same language and mood as the song that just "
        "played, a natural flow (energy changes slowly), the original popular version, and different singers in a row. "
        "Avoid remixes, slowed or lofi versions, and songs that repeat an earlier one.\n"
        'Answer ONLY with JSON like {"order":[3,1,5]} using the candidate numbers.')


def parse(text: str, n: int, want: int) -> list[int]:
    """Candidate indices (0-based) from the model's answer; anything invalid is dropped. [] = no usable answer."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        return []
    out: list[int] = []
    for v in data.get("order", []) if isinstance(data, dict) else []:
        try:
            i = int(v) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in out:
            out.append(i)
    return out[:want]


async def rank(last: str, recent: list[str], cands: list[str], want: int = 5, wait: float | None = None) -> list[int]:
    """Ask the AI (through Redis). Returns candidate indices in the AI's order, or [] when it is off / slow / unclear."""
    if len(cands) <= want or not await alive():
        return []
    wait = float(wait if wait is not None else config.AI_WAIT)
    try:
        if int(await rstore.call("LLEN", Q) or 0) >= 4:
            return []  # the AI is busy with other groups: do not queue behind them
        job = uuid.uuid4().hex[:12]
        body = json.dumps({"id": job, "prompt": _prompt(last, recent, cands, want), "n": len(cands), "want": want})
        await rstore.call("LPUSH", Q, body)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            await asyncio.sleep(0.7)
            ans = await rstore.call("RPOP", R + job)
            if ans is not None:
                res = json.loads(rstore.s(ans))
                idx = parse(res.get("text", ""), len(cands), want)
                log.info("AI picked %s of %s in %.1fs", idx, len(cands), res.get("secs", 0))
                await rstore.call("HINCRBY", STAT, "used" if idx else "unclear", 1)
                return idx
        await rstore.call("HINCRBY", STAT, "timeout", 1)
    except Exception as e:  # noqa: BLE001
        log.info("AI rank skipped: %s", type(e).__name__)
    return []


# ------------------------------------------------------------------ worker side (next to Ollama)
async def _ask(session: aiohttp.ClientSession, prompt: str) -> str:
    body = {"model": config.OLLAMA_MODEL, "stream": False, "keep_alive": "30m", "format": "json",
            "options": {"temperature": 0.2, "num_predict": 60, "num_ctx": 2048},
            "messages": [{"role": "user", "content": prompt}]}
    async with session.post(config.OLLAMA_URL + "/api/chat", json=body) as r:
        r.raise_for_status()
        data = await r.json()
    return (data.get("message") or {}).get("content", "")


async def _health(session: aiohttp.ClientSession) -> bool:
    try:
        async with session.get(config.OLLAMA_URL + "/api/tags") as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


async def serve():
    """Runs on the worker that has OLLAMA_URL. One job at a time (two CPU cores): a job takes roughly 5-20 seconds."""
    name = config.OLLAMA_MODEL
    log.info("local AI: using %s at %s", name, config.OLLAMA_URL)
    timeout = aiohttp.ClientTimeout(total=90)
    last_beat = 0.0
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            try:
                if time.monotonic() - last_beat > 25:
                    last_beat = time.monotonic()
                    if await _health(session):
                        await rstore.call("SET", ALIVE, name, "EX", 60)
                raw = await rstore.call("RPOP", Q)
                if raw is None:
                    await asyncio.sleep(1)
                    continue
                job = json.loads(rstore.s(raw))
                t0 = time.monotonic()
                text = await _ask(session, job["prompt"])
                secs = round(time.monotonic() - t0, 1)
                await rstore.call("LPUSH", R + job["id"], json.dumps({"text": text, "secs": secs}))
                await rstore.call("EXPIRE", R + job["id"], 120)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.info("local AI job failed: %s", type(e).__name__)
                await asyncio.sleep(3)


def start_worker():
    if config.OLLAMA_URL and rstore.enabled():
        asyncio.ensure_future(serve())
        return True
    return False
