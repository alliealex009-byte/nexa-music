"""Autoplay: when the queue runs out, queue fresh songs related to the last one - from YouTube and/or JioSaavn."""
import asyncio

import config
from services import music_search, queue_manager, saavn, similar, taste
from services.models import Track
from utils.versions import same_song, song_key

BATCH = 5


CACHED_FROM_TASTE = 2  # at most this many cached favourites per batch, so it is not just the same few songs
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


AI_POOL = 12  # candidates shown to the local AI; it chooses the best BATCH of them


async def _ai_alive() -> bool:
    try:
        from services import localai

        return await localai.alive()
    except Exception:  # noqa: BLE001
        return False


async def _ai_polish(chat_id: int, last: Track, pool: list[Track], wait: float) -> list[Track]:
    """The AI re-orders songs autoplay already approved. Any problem: the normal order (first BATCH) is used."""
    try:
        from database import history
        from services import localai

        recent = [t for t, _ in (await history.recent_chat(chat_id))[:6]]
        names = [f"{t.title} ({t.duration // 60}:{t.duration % 60:02d})" if t.duration else t.title for t in pool]
        idx = await localai.rank(last.title, recent, names, BATCH, wait)
        if not idx:
            return pool[:BATCH]
        chosen = [pool[i] for i in idx]
        rest = [t for t in pool if t not in chosen]
        return (chosen + rest)[:BATCH]
    except Exception:  # noqa: BLE001
        return pool[:BATCH]


async def _saavn_seed(last: Track) -> str:
    """JioSaavn id of the song that just played (its own id, or the best title match)."""
    if last.source == "saavn" and last.url.startswith("saavn:"):
        return last.url.removeprefix("saavn:")
    from services.audio_provider import _clean_title, _title_match

    found, _ = await saavn.search_checked(_clean_title(last.title), 4)
    from services import relevance

    for f in found:
        if _title_match(last.title, f.title, close_length=True) and relevance.score(_clean_title(last.title), f.title) >= relevance.GOOD:
            return f.url.removeprefix("saavn:")
    return ""


async def _from_saavn(last: Track) -> list[Track]:
    sid = await _saavn_seed(last)
    return await saavn.suggestions(sid, BATCH * 3) if sid else []


async def _from_youtube(last: Track) -> list[Track]:
    if last.source == "saavn":  # no YouTube id to build a radio from: search by the song itself
        base = last.title.split(" - ", 1)[-1]
        if base.strip().lower() in ("", "unknown", "unknown title"):
            return []  # "Unknown similar songs" played a random song before
        return await music_search.search(f"{base} similar songs", BATCH * 3, allow_keys=False)
    return await music_search.related(last, BATCH * 3)


def _is_cached(t: Track, video: bool) -> bool:
    from services import audio_provider
    return t.source == "youtube" and bool(audio_provider.cached_path(t.url, video))


async def _from_cache(chat_id: int, last: Track) -> list[Track]:
    """Songs this group played before that are still on disk: they start at once and cost no download."""
    from database import history

    try:
        rows = await history.liked_chat(chat_id)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for title, url, dur in rows:
        t = Track(title=title, url=url, duration=dur, source="youtube", video=last.video)
        if _is_cached(t, last.video):
            out.append(t)
    return out


async def _related_of(title: str, url: str, dur: int, video: bool) -> list[Track]:
    """Songs similar to one of the group's favourites (not the song that just played)."""
    if url.startswith("saavn:"):
        return await saavn.suggestions(url.removeprefix("saavn:"), 8)
    return await music_search.related(Track(title=title, url=url, duration=dur, source="youtube", video=video), 8)


async def _taste_candidates(prof, uprof, skip_keys: list[str], video: bool) -> list[Track]:
    """Fresh songs in the group's taste: similar-to-favourites lists plus a favourite artist's songs."""
    jobs = [_related_of(t, u, d, video) for t, u, d in taste.seeds(prof, skip_keys, 2)]
    jobs += [_related_of(t, u, d, video) for t, u, d in taste.seeds(uprof, skip_keys, 1)]
    q = taste.top_artist_query(prof)
    if q:
        jobs.append(music_search.search(q, 8, allow_keys=False))
    res = await asyncio.gather(*[asyncio.wait_for(j, 25) for j in jobs], return_exceptions=True)
    out, seen = [], set()
    for r in res:
        for t in (r if isinstance(r, list) else []):
            if t.url not in seen:
                seen.add(t.url)
                out.append(t)
    return out


async def _apply_taste(chat_id: int, last: Track, order: list[Track], seen_keys: list[str]) -> list[Track]:
    """Add songs from the group's taste and rank everything: cached first, then the best fit to what the group
    (and the person who asked for the last song) usually plays. Without enough history nothing changes."""
    try:
        from database import groups as groups_db

        if not (await groups_db.get_settings(chat_id)).get("taste_autoplay", True):
            return order
        prof = await taste.for_chat(chat_id)
        if not prof:
            return order
        uprof = await taste.for_user(last.requested_by) if getattr(last, "requested_by", 0) else None
        extra = await _taste_candidates(prof, uprof, seen_keys, last.video)
    except Exception:  # noqa: BLE001
        return order
    known = {t.url for t in order}
    mine = {t.url for t in extra}
    pool = order + [t for t in extra if t.url not in known]

    def rank(t: Track) -> float:
        return (2.0 * _is_cached(t, last.video) + taste.score(prof, t.title) + 0.3 * taste.score(uprof, t.title)
                + (0.25 if t.url in mine else 0.0))

    return sorted(pool, key=rank, reverse=True)  # stable: equal scores keep the YouTube/JioSaavn alternation


async def pick(chat_id: int, last: Track, ai_wait: float = 0) -> list[Track]:
    """ai_wait > 0: the local AI may polish the order (only used when nothing is waiting for the result)."""
    use_ai = ai_wait > 0 and not last.video and await _ai_alive()
    seen_urls = queue_manager.played_recently(chat_id) | {last.url}
    seen_keys = [song_key(last.title), *queue_manager.played_keys(chat_id)]
    try:  # the last hours from the database: a restart must not make the same songs come round again
        from database import history

        for title, url in await history.recent_chat(chat_id):
            seen_urls.add(url)
            seen_keys.append(song_key(title))
    except Exception:  # noqa: BLE001
        pass
    use_saavn = True  # YouTube radio AND JioSaavn suggestions together (JioSaavn alone misses songs, YouTube alone repeats)
    jobs = [_from_youtube(last)] + ([_from_saavn(last)] if use_saavn else []) + [similar.ytm_radio(last)]
    results = await asyncio.gather(*[asyncio.wait_for(j, 25) for j in jobs], return_exceptions=True)
    yt = results[0] if isinstance(results[0], list) else []
    sv = results[1] if use_saavn and isinstance(results[1], list) else []
    radio = results[-1] if isinstance(results[-1], list) else []  # YouTube Music's radio for this very song: the most alike songs
    radio_urls = {t.url for t in radio}
    have_yt = {t.url for t in yt}
    yt = radio + [t for t in yt if t.url not in {r.url for r in radio}]
    # alternate the two sources so a playlist is a real mix (JioSaavn first when that option is on)
    order: list[Track] = []
    a = (sv, yt) if config.SAAVN_FIRST else (yt, sv)
    for i in range(max(len(yt), len(sv))):
        for src in a:
            if i < len(src):
                order.append(src[i])
    # cached songs first: related ones the YouTube/JioSaavn radio suggested, then a couple of the group's own
    # favourites that are still cached; everything else keeps the alternating order
    rel_cached = [t for t in order if _is_cached(t, last.video)]
    taste = (await _from_cache(chat_id, last))[:CACHED_FROM_TASTE * 3]
    ordered_rest = [t for t in order if t not in rel_cached]
    order = rel_cached + taste[:CACHED_FROM_TASTE] + ordered_rest + taste[CACHED_FROM_TASTE:]
    order = await _apply_taste(chat_id, last, order, seen_keys)
    try:  # Smart DJ (off unless enabled for this group): mood songs join the pool, then the hybrid score decides the order
        from services import smartdj

        if await smartdj.is_on(chat_id):
            have = {t.url for t in order}
            order += [t for t in await smartdj.mood_candidates(chat_id) if t.url not in have]
            order = await smartdj.rank(chat_id, last, order)
    except Exception:  # noqa: BLE001
        pass
    order = similar.rerank(last, order, radio_urls)  # the next song must be ALIKE: same singer, same language, YouTube Music's radio first
    fresh: list[Track] = []
    try:  # lead singers of the last songs: autoplay must not keep playing songs of the same singer
        from database import history as _hist

        recent_titles = [t for t, _ in (await _hist.recent_chat(chat_id))[:5]]
    except Exception:  # noqa: BLE001
        recent_titles = []
    recent_leads = {x for x in (similar.lead_of(last), *(similar.lead_of(t) for t in recent_titles)) if x}
    same_mood = [t for t in order if not similar.clashes(last, t)]  # party stays party, sad stays sad
    if len(same_mood) >= 3:
        order = same_mood  # (if almost nothing fits the mood, keep everything so autoplay never stops)
    batch_leads: set[str] = set()
    repeats: list[Track] = []
    for t in order:
        key = song_key(t.title)
        if t.url in seen_urls or not good_pick(t, last) or (t.duration and t.duration > config.MAX_TRACK_MINUTES * 60):
            continue
        if any(same_song(key, k) for k in seen_keys):  # the same song again, from another upload / platform
            continue
        lead = similar.lead_of(t)
        if lead and (lead in recent_leads or lead in batch_leads):
            repeats.append(t)  # same lead singer as one of the last songs: only if nothing else is left
            continue
        fresh.append(t)
        seen_keys.append(key)
        batch_leads.add(lead)
        if len(fresh) >= (AI_POOL if use_ai else BATCH):
            break
    if use_ai and len(fresh) > BATCH:
        fresh = await _ai_polish(chat_id, last, fresh, ai_wait)
    if len(fresh) < 3:  # never let autoplay stop: the singer repeats are the fallback (still at most one per singer)
        for t in repeats:
            lead = similar.lead_of(t)
            if lead in batch_leads:
                continue
            fresh.append(t)
            batch_leads.add(lead)
            if len(fresh) >= 3:
                break
    for t in fresh:
        t.requested_by, t.requested_name, t.video = 0, "Autoplay", last.video
    return fresh
