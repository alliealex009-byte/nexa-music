"""Autoplay: when the queue runs out, queue fresh songs related to the last one - from YouTube and/or JioSaavn."""
import asyncio

import config
from services import music_search, queue_manager, saavn
from services.models import Track
from utils.versions import same_song, song_key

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


async def _saavn_seed(last: Track) -> str:
    """JioSaavn id of the song that just played (its own id, or the best title match)."""
    if last.source == "saavn" and last.url.startswith("saavn:"):
        return last.url.removeprefix("saavn:")
    from services.audio_provider import _clean_title, _title_match

    found, _ = await saavn.search_checked(_clean_title(last.title), 4)
    for f in found:
        if _title_match(last.title, f.title, close_length=True):
            return f.url.removeprefix("saavn:")
    return ""


async def _from_saavn(last: Track) -> list[Track]:
    sid = await _saavn_seed(last)
    return await saavn.suggestions(sid, BATCH * 3) if sid else []


async def _from_youtube(last: Track) -> list[Track]:
    if last.source == "saavn":  # no YouTube id to build a radio from: search by the song itself
        base = last.title.split(" - ", 1)[-1]
        return await music_search.search(f"{base} similar songs", BATCH * 3)
    return await music_search.related(last, BATCH * 3)


async def pick(chat_id: int, last: Track) -> list[Track]:
    seen_urls = queue_manager.played_recently(chat_id) | {last.url}
    seen_keys = [song_key(last.title), *queue_manager.played_keys(chat_id)]
    use_saavn = config.SAAVN_FIRST or last.source == "saavn"
    jobs = [_from_youtube(last)] + ([_from_saavn(last)] if use_saavn else [])
    results = await asyncio.gather(*[asyncio.wait_for(j, 25) for j in jobs], return_exceptions=True)
    yt = results[0] if isinstance(results[0], list) else []
    sv = results[1] if len(results) > 1 and isinstance(results[1], list) else []
    # alternate the two sources so a playlist is a real mix (JioSaavn first when that option is on)
    order: list[Track] = []
    a = (sv, yt) if config.SAAVN_FIRST else (yt, sv)
    for i in range(max(len(yt), len(sv))):
        for src in a:
            if i < len(src):
                order.append(src[i])
    fresh: list[Track] = []
    for t in order:
        key = song_key(t.title)
        if t.url in seen_urls or not good_pick(t, last) or (t.duration and t.duration > config.MAX_TRACK_MINUTES * 60):
            continue
        if any(same_song(key, k) for k in seen_keys):  # the same song again, from another upload / platform
            continue
        fresh.append(t)
        seen_keys.append(key)
        if len(fresh) >= BATCH:
            break
    for t in fresh:
        t.requested_by, t.requested_name, t.video = 0, "Autoplay", last.video
    return fresh
