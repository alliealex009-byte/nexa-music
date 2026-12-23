"""Settings, all from environment variables (so docker-compose / .env is the only place to configure the service)."""
import os
from dataclasses import dataclass, field


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in os.getenv(name, default).replace("\n", ",").split(",") if x.strip()]


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    host: str = field(default_factory=lambda: os.getenv("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _int("PORT", 8090))
    api_keys: list = field(default_factory=lambda: _list("API_KEYS"))          # clients (the bot) send one of these
    metrics_token: str = field(default_factory=lambda: os.getenv("METRICS_TOKEN", ""))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", ""))  # redis://redis:6379/0 ; empty = memory only
    mongo_url: str = field(default_factory=lambda: os.getenv("MONGO_URL", ""))  # empty = SQLite catalogue
    data_dir: str = field(default_factory=lambda: os.getenv("DATA_DIR", "/data"))
    # priority: the first provider with a good answer wins
    providers: list = field(default_factory=lambda: _list("PROVIDERS", "jiosaavn,yt-dlp,soundcloud,youtube"))
    jiosaavn_urls: list = field(default_factory=lambda: _list("JIOSAAVN_API", "http://jiosaavn-api:3000/api"))
    jiosaavn_style: str = field(default_factory=lambda: os.getenv("JIOSAAVN_API_STYLE", "new"))
    youtube_keys: list = field(default_factory=lambda: _list("YOUTUBE_API_KEYS"))
    youtube_base: str = field(default_factory=lambda: os.getenv("YOUTUBE_API_BASE", ""))
    youtube_daily_units: int = field(default_factory=lambda: _int("YOUTUBE_DAILY_UNITS", 10000))
    # cache lifetimes (seconds)
    search_ttl: int = field(default_factory=lambda: _int("SEARCH_TTL", 6 * 3600))
    popular_ttl: int = field(default_factory=lambda: _int("POPULAR_TTL", 24 * 3600))
    popular_hits: int = field(default_factory=lambda: _int("POPULAR_HITS", 5))   # asked this often = a "popular" song
    meta_hours: float = field(default_factory=lambda: _float("META_HOURS", 48))
    fail_ttl: int = field(default_factory=lambda: _int("FAIL_TTL", 120))
    provider_cooldown: float = field(default_factory=lambda: _float("PROVIDER_COOLDOWN", 30))
    # limits
    rate_per_minute: int = field(default_factory=lambda: _int("RATE_PER_MINUTE", 1200))
    rate_burst: int = field(default_factory=lambda: _int("RATE_BURST", 200))
    max_limit: int = field(default_factory=lambda: _int("MAX_LIMIT", 20))
    workers: int = field(default_factory=lambda: _int("WORKERS", 2))  # in-process prewarm workers; 0 = run search_api.worker elsewhere
    relevance: float = field(default_factory=lambda: _float("RELEVANCE", 0.5))
