import os
import re
from dotenv import load_dotenv

load_dotenv()


def _str(name: str, default: str = "") -> str:
    """Env string; a value that is really a trailing comment ("# ...") counts as empty."""
    value = os.getenv(name, default).strip()
    return "" if value.startswith("#") else value


def _int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


API_ID = _int("API_ID")
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SESSION_STRING = os.getenv("SESSION_STRING", "")  # helper #1: assistant userbot (joins voice chats)
# more helpers: space/comma separated session strings here, or add them from the owner panel (up to MAX_HELPERS)
SESSION_STRINGS = [x for x in re.split(r"[\s,]+", os.getenv("SESSION_STRINGS", "")) if x]
MAX_HELPERS = _int("MAX_HELPERS", 10)
# Telegram proxies for helper accounts: one dedicated proxy per account, never changed (a changing IP gets accounts frozen).
# HELPER_PROXIES lines up with SESSION_STRING, then SESSION_STRINGS (space/comma separated, "-" = none for that one).
HELPER_PROXIES = [x for x in re.split(r"[\s,]+", os.getenv("HELPER_PROXIES", "")) if x]
DEVICE_SPOOF = _bool("DEVICE_SPOOF", True)  # show helper logins as a normal Android phone instead of "Pyrogram/CPython/Linux"
API_ID_IOS = _int("API_ID_IOS")  # optional second pair, registered at my.telegram.org with platform iOS
API_HASH_IOS = os.getenv("API_HASH_IOS", "")
HELPER_API_PLATFORM = os.getenv("HELPER_API_PLATFORM", "auto").strip().lower()  # auto | android | ios (new logins only)
HELPER_USE_PROXY = _bool("HELPER_USE_PROXY", False)  # helper accounts connect through proxies only when this is on (owner-panel switch overrides)
HELPER_REQUIRE_PROXY = _bool("HELPER_REQUIRE_PROXY", True)  # panel-added helpers need a free proxy
YTDLP_USE_PROXY = _bool("YTDLP_USE_PROXY", True)  # route yt-dlp through rotational proxies when available
HIDE_VPS_IP = _bool("HIDE_VPS_IP", True)  # never fall back to direct VPS IP when CF reverse proxy or proxies are configured
STRICT_HIDE_VPS_IP = _bool("STRICT_HIDE_VPS_IP", False)  # if true, refuse scraping/yt-dlp completely if 0 proxies & 0 CF workers exist
CF_PROXY_URLS = [u.strip().rstrip("/") for u in os.getenv("CF_PROXY_URLS", "").split(",") if u.strip()]
CF_PROXY_SECRET = _str("CF_PROXY_SECRET")  # optional X-Proxy-Secret header for your Cloudflare Worker(s)
SCRAPE_PROXIES = [p.strip() for p in re.split(r"[\s,]+", os.getenv("SCRAPE_PROXIES", "")) if p.strip()]
YTDLP_PROXY_RETRIES = _int("YTDLP_PROXY_RETRIES", 4)  # rotational proxies tried per cookie slot
DEFAULT_YTM_CHARTS_URLS = [
    "https://charts.youtube.com/charts/TopSongs/in/weekly/20261217",
    "https://charts.youtube.com/charts/TopSongs/in/",
    "https://charts.youtube.com/charts/TopSongs/",
]
YTM_CHARTS_URLS = [u.strip() for u in os.getenv("YTM_CHARTS_URLS", "").split(",") if u.strip()] or list(DEFAULT_YTM_CHARTS_URLS)
HELPER_START_GAP = _int("HELPER_START_GAP", 8)  # seconds between helper log-ins at startup
HELPER_BIO = _str("HELPER_BIO") or "Always ads-free music 🎵"  # Telegram allows 70 characters
HELPER_DP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "dp.jpg")
HELPER_BRANDING = _bool("HELPER_BRANDING", False)  # name helpers "<BOT_NAME> 1, 2, ..." and set bio + photo

# --- MongoDB (free Atlas M0 is fine): snapshots of the bot's data so it survives a VPS rebuild
MONGO_URL = _str("MONGO_URL")
REDIS_URL = _str("REDIS_URL")  # shared queue / de-duplication for the main bot and every worker (redis://:password@host:6379/0)
AARU_URL = _str("AARU_URL")  # optional: your AaruAPI (fast downloads); more nodes can be added with /aaru
AARU_KEY = _str("AARU_KEY")
POT_BASE_URL = _str("POT_BASE_URL")  # optional: http://HOST:4416 of a bgutil PO-token provider (docker-compose.pot.yml)
BULK_MAX_SECONDS = _int("BULK_MAX_SECONDS", 1800)  # bulk catalogue: songs up to 30 minutes
MONGO_DB = _str("MONGO_DB") or "ria_music"
BACKUP_INTERVAL_MINUTES = _int("BACKUP_INTERVAL_MINUTES", 30)

OWNER_ID = _int("OWNER_ID")
BOT_NAME = os.getenv("BOT_NAME", "RIA Music")
VERSION = "7.20"
SUPPORT_GROUP = _str("SUPPORT_GROUP").lstrip("@")  # empty = hide the Support button
UPDATES_CHANNEL = _str("UPDATES_CHANNEL").lstrip("@")  # empty = hide the Updates button
DEFAULT_BANNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "welcome.jpg")
ENDED_SPOILER = _bool("ENDED_SPOILER", True)  # blur the picture of a finished / stopped now-playing card
WELCOME_DM_SPOILER = _bool("WELCOME_DM_SPOILER", True)  # blur the banner in the bot's welcome DM until tapped
WELCOME_SPOILER = _bool("WELCOME_SPOILER", True)  # blur the new-member welcome picture until tapped
WELCOME_IMAGE = _str("WELCOME_IMAGE") or (DEFAULT_BANNER if os.path.exists(DEFAULT_BANNER) else "")  # URL, file_id or local path

DB_PATH = os.getenv("DB_PATH", "data/nexa.db")
DATA_DIR = os.getenv("DATA_DIR", "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
LOG_DIR = os.getenv("LOG_DIR", "logs")

BOT_API_IPV4 = os.getenv("BOT_API_IPV4", "1").lower() not in ("0", "false", "no", "off")  # reach api.telegram.org over IPv4 only
BOT_API_BASE = os.getenv("BOT_API_BASE", "https://api.telegram.org").rstrip("/")

# --- JioSaavn (unofficial API; point this at your own deployment for reliability)
# One or more hosts, comma-separated; they are tried in order and the last working one is preferred.
SAAVN_API_BASES = [b.strip().rstrip("/") for b in os.getenv("SAAVN_API_BASE", "https://saavn.sumit.co/api,https://saavn.dev/api").split(",") if b.strip()]
SAAVN_API_BASE = SAAVN_API_BASES[0] if SAAVN_API_BASES else ""
SAAVN_API_STYLE = os.getenv("SAAVN_API_STYLE", "dev").lower()  # dev | legacy
SAAVN_PROXY = os.getenv("SAAVN_PROXY", "").strip()  # optional socks5/http proxy used only for public JioSaavn hosts
SAAVN_STRICT_MATCH = _bool("SAAVN_STRICT_MATCH", True)  # JioSaavn result must have the same song title (0 = old behaviour: length only)
# YouTube Data API keys: "backup" = free sources first (own API, yt-dlp), keys only when those fail (saves quota);
# "first" = keys first (old behaviour); "off" = never use keys. The owner-panel button overrides this.
YT_KEYS_MODE = os.getenv("YT_KEYS_MODE", "backup").strip().lower() if os.getenv("YT_KEYS_MODE", "backup").strip().lower() in ("first", "backup", "off") else "backup"
SAAVN_FIRST = _bool("SAAVN_FIRST", False)  # default for "JioSaavn first"; the owner-panel button overrides it
SAAVN_FALLBACK = _bool("SAAVN_FALLBACK", True)  # try JioSaavn when YouTube fails

# --- Lyrics (community database, no key needed)
IMAGE_UPDATE_SECONDS = float(os.getenv("IMAGE_UPDATE_SECONDS", "10"))  # re-render the timer in the card image (default 10 seconds; 0 = off)
LIVE_UPDATE_SECONDS = float(os.getenv("LIVE_UPDATE_SECONDS", "7"))  # now-playing progress refresh
KARAOKE_UPDATE_SECONDS = float(os.getenv("KARAOKE_UPDATE_SECONDS", "3"))
SEARCH_TIMEOUT = int(os.getenv("SEARCH_TIMEOUT", "45"))  # seconds before a stuck search gives up
LYRICS_API_BASE = os.getenv("LYRICS_API_BASE", "https://lrclib.net/api").rstrip("/")

# --- Proxies (SOCKS5 only; managed by the owner in DM)
PROXY_CHECK_INTERVAL = _int("PROXY_CHECK_INTERVAL", 300)  # seconds
PROXY_TIMEOUT = _int("PROXY_TIMEOUT", 10)
PROXY_MAX_FAILS = _int("PROXY_MAX_FAILS", 2)  # consecutive failed checks before auto-removal
PROXY_TEST_URL = os.getenv("PROXY_TEST_URL", "https://www.youtube.com/generate_204")

# --- Voice chat presence: pause when empty, leave when empty for a while (saves the VPS)
VC_CHECK_INTERVAL = _int("VC_CHECK_INTERVAL", 10)  # seconds
VC_EMPTY_CHECKS = _int("VC_EMPTY_CHECKS", 2)  # consecutive empty checks before pausing
VC_IDLE_STOP_SECONDS = _int("VC_IDLE_STOP_SECONDS", 300)  # empty this long -> stop and leave

# --- Audio cache and limits
MAX_DOWNLOAD_SECONDS = _int("MAX_DOWNLOAD_SECONDS", 3 * 3600)
# Search service (search_api): URL/key/switch are set with /searchapi and stored in the database
SEARCHAPI_URL = os.getenv("SEARCHAPI_URL", "").strip()
SEARCHAPI_KEY = os.getenv("SEARCHAPI_KEY", "").strip()
SEARCHAPI_ENABLED = bool(SEARCHAPI_URL)
SEARCHAPI_TIMEOUT = float(os.getenv("SEARCHAPI_TIMEOUT", "9"))
# Smart DJ (on by default; every group starts with it on, admins can switch it off with /smartdj)
SMART_DJ_ENABLED = os.getenv("SMART_DJ_ENABLED", "true").lower() in ("1", "true", "yes")
DJ_WEIGHTS = (float(os.getenv("DJ_W_HOST", "0.5")), float(os.getenv("DJ_W_GROUP", "0.3")), float(os.getenv("DJ_W_MOOD", "0.2")))
DJ_DISCOVERY = float(os.getenv("DJ_DISCOVERY", "0.15"))  # share of picks that may be new to the group
DJ_EVENT_WEIGHTS = {"favourite": 5.0, "replay": 4.0, "like": 3.0, "complete": 1.0, "skip": -2.0, "dislike": -4.0}
DJ_HALF_LIFE_DAYS = float(os.getenv("DJ_HALF_LIFE_DAYS", "30"))
DJ_RETENTION_DAYS = int(os.getenv("DJ_RETENTION_DAYS", "90"))
DJ_LLM_URL = os.getenv("DJ_LLM_URL", "")  # optional: any OpenAI-compatible /chat/completions endpoint
DJ_LLM_KEY = os.getenv("DJ_LLM_KEY", "")
DJ_LLM_MODEL = os.getenv("DJ_LLM_MODEL", "")
DJ_LLM_TIMEOUT = float(os.getenv("DJ_LLM_TIMEOUT", "6"))
GAPLESS = os.getenv("GAPLESS", "1") != "0"  # start the next song a moment early so the soft ending flows into it
# Song vault: songs are stored as tagged MP3 in a private channel and played from there next time (owner panel / /vault)
VAULT_CHAT_ID = _int("VAULT_CHAT_ID", 0)
VAULT_ENABLED = False  # switched on from the owner panel once a channel is set
SEARCH_LIKE_OTHERS = True  # the song is YouTube's first acceptable result, like the other bots (/searchmode smart = our own ranking)
VAULT_FILL = False  # background filler: owner switches it on with /vault fill on
VAULT_FILL_WORKERS = 2
VAULT_FILL_CAP = 1000  # songs per day
VAULT_FILL_WINDOW = os.getenv("VAULT_FILL_WINDOW", "1-4")  # Indian hours in which the filler works ("1-4" = 01:00-04:00 IST, "always" = all day, slowly)
VAULT_FILL_PACE = float(os.getenv("VAULT_FILL_PACE", "8"))  # seconds a worker rests between songs (slow on purpose: no blocking)
VAULT_LANGS = {x.strip().lower() for x in os.getenv("VAULT_LANGS", "hindi,bhojpuri,punjabi,haryanvi,rajasthani").split(",") if x.strip()}  # only these languages are stored by the filler
VAULT_FILL_GB_MONTH = float(os.getenv("VAULT_FILL_GB_MONTH", "0"))  # 0 = no limit; the worker sets a monthly data budget
WORKER_MODE = os.getenv("WORKER_MODE", "0").lower() in ("1", "true", "yes")  # second VPS: vault_worker.py
VAULT_MAX_SECONDS = _int("VAULT_MAX_SECONDS", 5400)  # longer tracks (90 min) are not stored
VAULT_FADE = os.getenv("VAULT_FADE", "1") != "0"  # soft start (0.8 s) and soft ending (3.5 s) baked into stored songs
VAULT_SEARCH = True  # search the vault before YouTube/JioSaavn (owner: /vault search on|off)
VAULT_BITRATE = os.getenv("VAULT_BITRATE", "192k")
VAULT_MAX_MB = _int("VAULT_MAX_MB", 19)  # Telegram bots can fetch back at most 20 MB
CACHE_MAX_AGE = _int("CACHE_MAX_AGE", 7 * 86400)  # a song not played for this long leaves the cache
CACHE_MAX_MB = _int("CACHE_MAX_MB", 10240)  # total cache size cap; the least recently used songs go first
CACHE_MIN_FREE_PCT = _int("CACHE_MIN_FREE_PCT", 10)  # also evict when the disk has less than this % free
MAX_TG_FILE_MB = _int("MAX_TG_FILE_MB", 200)
CARD_WIDTH = _int("CARD_WIDTH", 0)  # width (px) of the cards sent to chats; 0 = full size (1280). Smaller opens faster
CARD_QUALITY = _int("CARD_QUALITY", 88)  # JPEG quality of those cards
YT_COOKIES_BACKUP = _bool("YT_COOKIES_BACKUP", False)  # try without cookies first; cookies only when YouTube blocks (owner panel toggle)
YTAPI_URL = os.getenv("YTAPI_URL", "").strip()  # our own YouTube API (owner panel → 🌐 YT API overrides)
YTAPI_KEY = os.getenv("YTAPI_KEY", "").strip()
YTAPI_ADMIN = os.getenv("YTAPI_ADMIN", "").strip()  # the API's ADMIN_TOKEN (needed only to upload its cookies from the panel)
MAINTENANCE = False  # owner panel switch (kept in the database): only the owner can use the bot
ENABLE_VPLAY = _bool("ENABLE_VPLAY", True)
VIDEO_MAX_HEIGHT = _int("VIDEO_MAX_HEIGHT", 480)  # keep video light on the VPS

AUDIO_QUALITY = _str("AUDIO_QUALITY") or "HIGH"  # STUDIO | HIGH | MEDIUM | LOW (lower = less CPU/bandwidth)
MAX_QUEUE = _int("MAX_QUEUE", 50)
MONGO_MAX_POOL = _int("MONGO_MAX_POOL", 10)  # connections one process may open to MongoDB (the worker sets 5)
VC_MUTE_PAUSE = _bool("VC_MUTE_PAUSE", False)  # pause when an admin mutes the assistant (off: it misfired)
MAX_TRACK_MINUTES = _int("MAX_TRACK_MINUTES", 72)  # longest song/video anyone but the owner can play (1.2 h)
START_SKIP_MS = _int("START_SKIP_MS", 0)  # trim this much from the start of every track (default 10 seconds; 0 = off)
MAX_PER_USER_QUEUE = _int("MAX_PER_USER_QUEUE", 15)  # songs one member may have waiting (admins/owner exempt)
PLAY_LIMIT = _int("PLAY_LIMIT", 6)  # /play-style commands per member ...
PLAY_WINDOW = _int("PLAY_WINDOW", 30)  # ... per this many seconds (admins/owner exempt)
MAX_PLAYLIST_IMPORT = _int("MAX_PLAYLIST_IMPORT", 25)  # songs taken from a playlist/album link
MIX_SIZE = _int("MIX_SIZE", 10)
AUTO_JOIN_ASSISTANT = _bool("AUTO_JOIN_ASSISTANT", True)

TAGALL_PER_MESSAGE = _int("TAGALL_PER_MESSAGE", 5)
TAGALL_DELAY = float(os.getenv("TAGALL_DELAY", "2.5"))
TAGALL_MAX = _int("TAGALL_MAX", 5000)

FREE_PLAYLIST_LIMIT = _int("FREE_PLAYLIST_LIMIT", 3)
PREMIUM_PLAYLIST_LIMIT = _int("PREMIUM_PLAYLIST_LIMIT", 50)

# Where /logger sends play/error logs (defaults to the owner's DM)
LOG_CHAT_ID = _int("LOG_CHAT_ID", 0)

# Coloured inline buttons (Bot API `style`). Set false to use Telegram's default look.
BUTTON_STYLES = _bool("BUTTON_STYLES", True)
