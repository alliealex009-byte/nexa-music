"""Builds the engine from a Config."""
import os

from search_api.cache import Cache
from search_api.catalog import MongoCatalog, SqliteCatalog
from search_api.config import Config
from search_api.engine import SearchEngine
from search_api.jobs import JobQueue
from search_api.keys import KeyManager
from search_api.metrics import Metrics
from search_api.providers import JioSaavn, YouTubeApi, YtDlpSearch


def build(cfg: Config, providers=None, catalog=None) -> SearchEngine:
    metrics = Metrics()
    cache = Cache(cfg.redis_url)
    if catalog is None:
        if cfg.mongo_url:
            catalog = MongoCatalog(cfg.mongo_url)
        else:
            os.makedirs(cfg.data_dir, exist_ok=True)
            catalog = SqliteCatalog(os.path.join(cfg.data_dir, "catalog.db"))
    if providers is None:
        providers = []
        cd = cfg.provider_cooldown
        for name in cfg.providers:
            if name == "jiosaavn" and cfg.jiosaavn_urls:
                providers.append(JioSaavn(cfg.jiosaavn_urls, cfg.jiosaavn_style, base_cooldown=cd))
            elif name == "youtube" and cfg.youtube_keys:
                km = KeyManager(cfg.youtube_keys, cfg.youtube_daily_units, os.path.join(cfg.data_dir, "yt_keys.json"))
                providers.append(YouTubeApi(km, cfg.youtube_base, base_cooldown=cd))
            elif name == "yt-dlp":
                providers.append(YtDlpSearch("yt-dlp", "ytsearch", base_cooldown=cd))
            elif name == "soundcloud":
                providers.append(YtDlpSearch("soundcloud", "scsearch", base_cooldown=cd))
    return SearchEngine(cfg, cache, providers, catalog, metrics, JobQueue(cfg.redis_url))
