"""Shared yt-dlp plumbing: cookies jar, SOCKS5 proxies (then direct), thread offloading."""
import asyncio
import logging
import os
import shutil
import time

import config

import yt_dlp

from services import cookie_manager, proxy_manager

log = logging.getLogger("ytdlp")


def js_runtime() -> str | None:
    """YouTube's signature/'n' challenges need a JavaScript runtime. Deno is installed in the Docker image."""
    for name in ("deno", "node", "bun"):
        if shutil.which(name):
            return name
    return None


def _cache_dir():
    """Keep yt-dlp's player/signature cache on the data volume so it survives restarts (faster first play)."""
    path = os.path.join(config.DATA_DIR, "ytdlp-cache")
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except OSError:
        return None


def base_opts(proxy: str | None = None, jar: str | None = None) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "geo_bypass": True, "socket_timeout": 20, "retries": 2,
            "remote_components": ["ejs:github"], "cachedir": _cache_dir()}  # challenge-solver scripts (also bundled with yt-dlp[default])
    runtime = js_runtime()
    if runtime:
        opts["js_runtimes"] = {runtime: {}}
    if config.POT_BASE_URL:  # optional PO-token provider (bgutil): yt-dlp asks it for YouTube's proof-of-origin token
        opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [config.POT_BASE_URL]}}
    if proxy:
        opts["proxy"] = proxy_manager.for_ytdlp(proxy)
    if jar:
        opts["cookiefile"] = jar
    return opts


PROXY_FALLBACK_SECONDS = 1800
_proxy_until = 0.0  # while in the future, YouTube is blocking our own IP: go through the proxies


def proxy_mode_active() -> bool:
    """True when yt-dlp should use proxies first (always with YTDLP_USE_PROXY, or for 30 min after a block)."""
    return config.YTDLP_USE_PROXY or time.time() < _proxy_until


def enter_proxy_mode(reason: str = ""):
    global _proxy_until
    if time.time() >= _proxy_until:
        log.warning("YouTube blocked this server's own IP (%s): using proxies for %s min", reason[:60],
                    PROXY_FALLBACK_SECONDS // 60)
        from services import alerts

        alerts.fire("🧦 <b>YouTube blocked the server's own IP.</b>\nSwitched to your proxies for "
                    f"{PROXY_FALLBACK_SECONDS // 60} min (direct is retried afterwards).", key="proxy_mode", every=3600)
    _proxy_until = time.time() + PROXY_FALLBACK_SECONDS


async def _proxies(count: int = 2):
    out, tried = [], set()
    for _ in range(count):
        picked = await proxy_manager.pick(exclude=tried)
        if not picked:
            break
        tried.add(picked[0])
        out.append(picked)
    return out


async def _attempt(work, jar, use_proxy):
    """Direct first (free). If YouTube answers 'sign in / too many requests', retry through up to 2 proxies and
    keep using proxies for a while. With YTDLP_USE_PROXY the proxies always go first."""
    from services import audio_provider

    last: Exception | None = None
    proxies_first = use_proxy and proxy_mode_active()
    plan: list[tuple[int | None, str | None]] = []
    if proxies_first:
        plan += await _proxies()
    plan.append((None, None))
    tried_proxies = bool(proxies_first)
    i = 0
    while i < len(plan):
        pid, url = plan[i]
        i += 1
        try:
            return await asyncio.to_thread(work, base_opts(url, jar)), pid
        except Exception as e:
            last = e
            if pid is not None:
                log.info("yt-dlp via proxy #%s failed: %s", pid, str(e)[:120])
                asyncio.create_task(proxy_manager.report_failure(pid))
            elif use_proxy and not tried_proxies and audio_provider.classify(e) == "blocked":
                extra = await _proxies()
                if extra:  # our own IP is blocked: remember it and retry through the proxies
                    enter_proxy_mode(str(e))
                    tried_proxies = True
                    plan += extra
    raise last  # type: ignore[misc]


NOCOOKIE_REST = 1800
_nocookie_until = 0.0  # while in the future, cookie-free tries are skipped (YouTube just refused one)


def nocookie_resting() -> bool:
    return time.time() < _nocookie_until


async def run(work, use_proxy: bool = True):
    """work(opts) -> result (sync, runs in a thread). Tries up to 2 proxies, then a direct connection.

    With several YouTube accounts saved they take turns; an account that gets "sign in / not a bot"
    rests for 30 minutes and the next one is tried. A last attempt WITHOUT cookies always follows, so expired
    cookies never stop a song that YouTube would give out anyway. With "cookies as backup" (owner panel) the
    cookie-free try goes FIRST and the cookies are used only when YouTube refuses it (then cookie-free rests 30 min).
    Returns (result, proxy_id_used | None).
    """
    global _nocookie_until
    from services import audio_provider

    saved = cookie_manager.rotation(await cookie_manager.youtube_services())
    if not saved:
        accounts: list[str | None] = [None]
    elif config.YT_COOKIES_BACKUP and not nocookie_resting():
        accounts = [None] + saved
    else:
        accounts = saved + [None]
    last: Exception | None = None
    for account in accounts:
        jar = await cookie_manager.make_jar(account) if account else None
        try:
            result = await _attempt(work, jar, use_proxy)
            if account:
                cookie_manager.mark_ok(account)
            return result
        except Exception as e:
            last = e
            blocked = audio_provider.classify(e) == "blocked"
            if account and blocked:
                log.warning("YouTube account %s blocked, trying the next", cookie_manager.yt_label(account))
                cookie_manager.mark_blocked(account)
                continue
            if account is None and saved and blocked and len(accounts) > 1:
                _nocookie_until = time.time() + NOCOOKIE_REST
                log.info("YouTube refused a cookie-free request; using cookies (cookie-free rests %s min)", NOCOOKIE_REST // 60)
                continue
            raise
        finally:
            if jar:
                cookie_manager.cleanup(jar)
    raise last  # type: ignore[misc]
