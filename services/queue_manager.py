import random
from collections import defaultdict, deque

import config
from services.models import Track

_queues: dict[int, deque[Track]] = defaultdict(deque)
_current: dict[int, Track] = {}
_loop: dict[int, str] = {}  # chat_id -> "track" | "queue" (absent = off)
_history: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=60))
_history_keys: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=80))  # song_key of what played (same song, other upload)


def is_autoplay(track: Track) -> bool:
    return track.requested_by == 0 and track.requested_name == "Autoplay"


def add(chat_id: int, track: Track) -> int | None:
    """Append. Returns position (1-based) or None if the queue is full.
    A song somebody asked for goes before the autoplay suggestions, so it is never stuck behind them."""
    q = _queues[chat_id]
    if not is_autoplay(track):
        items = list(q)
        first_auto = next((i for i, t in enumerate(items) if is_autoplay(t)), None)
        if len(items) >= config.MAX_QUEUE:
            if first_auto is None:
                return None
            items.pop()  # make room by dropping the last suggestion
            first_auto = first_auto if first_auto < len(items) else None
        if first_auto is None:
            items.append(track)
            pos = len(items)
        else:
            items.insert(first_auto, track)
            pos = first_auto + 1
        _queues[chat_id] = deque(items)
        return pos
    if len(q) >= config.MAX_QUEUE:
        return None
    q.append(track)
    return len(q)


def add_front(chat_id: int, track: Track):
    _queues[chat_id].appendleft(track)


def next_track(chat_id: int) -> Track | None:
    q = _queues[chat_id]
    if not q:
        _current.pop(chat_id, None)
        return None
    track = q.popleft()
    _current[chat_id] = track
    _history[chat_id].append(track.url)
    from utils.versions import song_key

    _history_keys[chat_id].append(song_key(track.title))
    return track


def finish_current(chat_id: int, skipped: bool = False):
    """Apply loop mode to the track that just ended (call before next_track).

    A manual skip always moves on, even in single-track loop mode.
    """
    cur = _current.get(chat_id)
    mode = _loop.get(chat_id)
    if cur and mode == "track" and not skipped:
        add_front(chat_id, cur)
    elif cur and mode == "queue":
        _queues[chat_id].append(cur)


def current(chat_id: int) -> Track | None:
    return _current.get(chat_id)


def upcoming(chat_id: int) -> list[Track]:
    return list(_queues[chat_id])


def remove_at(chat_id: int, index: int) -> Track | None:
    q = _queues[chat_id]
    if not 1 <= index <= len(q):
        return None
    items = list(q)
    track = items.pop(index - 1)
    _queues[chat_id] = deque(items)
    return track


def clear_upcoming(chat_id: int) -> int:
    n = len(_queues[chat_id])
    _queues[chat_id].clear()
    return n


def shuffle(chat_id: int) -> int:
    items = list(_queues[chat_id])
    random.shuffle(items)
    _queues[chat_id] = deque(items)
    return len(items)


def clear(chat_id: int):
    _queues.pop(chat_id, None)
    _current.pop(chat_id, None)
    _loop.pop(chat_id, None)


def loop_mode(chat_id: int) -> str:
    return _loop.get(chat_id, "off")


def set_loop(chat_id: int, mode: str):
    if mode == "off":
        _loop.pop(chat_id, None)
    else:
        _loop[chat_id] = mode


def played_keys(chat_id: int) -> list[str]:
    return list(_history_keys[chat_id])


def played_recently(chat_id: int) -> set[str]:
    return set(_history[chat_id])


def active_chats() -> list[int]:
    return list(_current)


def count_by(chat_id: int, user_id: int) -> int:
    """How many songs this member currently has waiting in the queue."""
    return sum(1 for t in _queues[chat_id] if t.requested_by == user_id)


def drop_autoplay(chat_id: int) -> int:
    """Remove queued autoplay suggestions (they were picked for an older song). Returns how many."""
    q = _queues[chat_id]
    keep = [t for t in q if not is_autoplay(t)]
    dropped = len(q) - len(keep)
    if dropped:
        _queues[chat_id] = deque(keep)
    return dropped
