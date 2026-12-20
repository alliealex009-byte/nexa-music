"""Sleep timer: stop the music (and leave the voice chat) after a set time."""
import asyncio
import logging
import time

from services import player, ui

log = logging.getLogger("sleep")

_timers: dict[int, tuple[float, asyncio.Task]] = {}  # chat -> (when it fires, the waiting task)
MAX_SECONDS = 12 * 3600


def left(chat_id: int) -> int:
    t = _timers.get(chat_id)
    return max(0, int(t[0] - time.time())) if t else 0


def cancel(chat_id: int) -> bool:
    t = _timers.pop(chat_id, None)
    if t:
        t[1].cancel()
    return bool(t)


def set_timer(chat_id: int, seconds: int):
    cancel(chat_id)
    seconds = max(1, min(int(seconds), MAX_SECONDS))
    task = asyncio.get_event_loop().create_task(_run(chat_id, seconds))
    _timers[chat_id] = (time.time() + seconds, task)


async def _run(chat_id: int, seconds: int):
    try:
        await asyncio.sleep(seconds)
        _timers.pop(chat_id, None)
        await player.stop(chat_id)
        await ui.send(chat_id, "😴 <b>Sleep timer finished</b> — music stopped. Sweet dreams!")
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("sleep timer")
