import unicodedata
import html
import re


def esc(value) -> str:
    """Escape user-provided text for HTML parse mode."""
    return html.escape(str(value), quote=False)


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def chunk(text: str, size: int = 3500) -> list[str]:
    """Split on line breaks so every piece fits in one Telegram message."""
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:  # a single huge line
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:size])
            line = line[size:]
        if len(current) + len(line) > size:
            parts.append(current)
            current = ""
        current += line
    if current.strip():
        parts.append(current)
    return parts


def fmt_duration(seconds: int) -> str:
    if not seconds:
        return "Live"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_clock(seconds: int) -> str:
    """Playback position (0 is a valid position, unlike a duration of 0 = live)."""
    m, s = divmod(max(int(seconds), 0), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_SMALL_CAPS = dict(zip("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ", "abcdefghijklmnopqrstuvwxyz"))
_SMALL_CAPS.update({"ꜱ": "s", "ᴦ": "g", "ʜ": "h", "ɢ": "g", "ɴ": "n", "ʀ": "r", "ʟ": "l", "ʏ": "y", "ɪ": "i", "ʙ": "b"})
_JUNK = re.compile("[̀-ͯ​-‏⁠︎️‪-‮]")


def defancy(text: str) -> str:
    """Telegram users style their text with special Unicode letters (𝐌𝐑 𝐂𝐋𝐀𝐒𝐒𝐘, ᴘᴏɴɢ, 🅰🅱, Ｆｕｌｌ, ⓒⓘⓡⓒⓛⓔⓓ, Z̶a̶l̶g̶o̶).
    Turn them into plain letters so search, lyrics and cards can read them. Hindi and other scripts are untouched."""
    if not text:
        return ""
    out = []
    for ch in unicodedata.normalize("NFKC", text):
        o = ord(ch)
        if 0x1F150 <= o <= 0x1F169:      # negative circled A-Z
            ch = chr(ord("a") + o - 0x1F150)
        elif 0x1F170 <= o <= 0x1F189:    # negative squared A-Z
            ch = chr(ord("a") + o - 0x1F170)
        elif 0x1F1E6 <= o <= 0x1F1FF:    # regional indicator letters
            ch = chr(ord("a") + o - 0x1F1E6)
        else:
            ch = _SMALL_CAPS.get(ch, ch)
        out.append(ch)
    return re.sub(r"\s+", " ", _JUNK.sub("", "".join(out))).strip()


def err_html(err: str) -> str:
    """Assistant/setup errors are written by the bot (they may contain <b>); give plain ones a ❌ in front."""
    return err if err and ord(err[0]) > 127 else f"❌ {err}"


def short_count(n: int) -> str:
    """12400 -> 12.4K, 3500000 -> 3.5M"""
    for limit, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= limit:
            v = n / limit
            return f"{v:.1f}".rstrip("0").rstrip(".") + unit
    return str(n)


def ago(iso: str) -> str:
    """'2026-12-15T10:00:00Z' -> '2 days ago' (empty when unknown)."""
    import datetime as _dt

    try:
        then = _dt.datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    secs = int((_dt.datetime.now(_dt.timezone.utc) - then).total_seconds())
    for size, name in ((31536000, "year"), (2592000, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            n = secs // size
            return f"{n} {name}{'s' if n != 1 else ''} ago"
    return "just now"
