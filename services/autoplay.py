"""Autoplay: when the queue runs out, queue songs related to the last one."""
import config
from services import music_search, queue_manager
from services.models import Track

BATCH = 5


MIN_SECONDS = 90  # clips shorter than this (Shorts / reels / "lyrics" edits) are not songs


def good_pick(t: Track, last: Track) -> bool:
    """Autoplay must not queue low-quality clips: they are short, trimmed, often scratchy and end after a minute."""
    from services.audio_provider import _is_altered
    title = t.title or ""
    if t.duration and t.duration < MIN_SECONDS and not (last.duration and last.duration < MIN_SECONDS):
        return False
    if "/shorts/" in (t.url or "") or "#shorts" in title.lower():
        return False
    if title.count("#") >= 2:  # hashtag-style titles are reels / lyric edits
        return False
    if _is_altered(title) and not _is_altered(last.title or ""):
        return False  # last song was the normal version: don't drift into remix / lofi / slowed
    return True


async def pick(chat_id: int, last: Track) -> list[Track]:
    seen = queue_manager.played_recently(chat_id) | {last.url}
    found = await music_search.related(last, BATCH * 3)
    fresh = [t for t in found if t.url not in seen and good_pick(t, last) and not (t.duration and t.duration > config.MAX_TRACK_MINUTES * 60)][:BATCH]
    for t in fresh:
        t.requested_by, t.requested_name, t.video = 0, "Autoplay", last.video
    return fresh
