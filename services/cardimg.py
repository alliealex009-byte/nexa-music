"""Pillow-rendered cards (now playing, queued, ping, welcome). Everything degrades gracefully:
render_* return JPEG bytes, or None if Pillow / the picture is unavailable, and callers fall back to a plain photo."""
import asyncio
import io
import logging
import os
import re
import unicodedata
import time

import aiohttp

import config

log = logging.getLogger("cardimg")

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
except Exception:  # pragma: no cover
    Image = None

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
W, H = 1280, 720
ACCENT = (255, 94, 120)
_cache: dict[str, tuple[float, bytes]] = {}
_session: aiohttp.ClientSession | None = None


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]")


def _clean(text: str, keep_emoji: bool = True) -> str:
    """Fancy styled letters (𝑹𝒊𝒂 𝙉𝙤 𝘼𝙙𝙨) -> plain ones. Emoji are kept (drawn with the colour emoji font); keep_emoji=False strips them."""
    from utils.text import defancy

    text = defancy(text or "")
    if not keep_emoji:
        text = _EMOJI.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


_SCRIPT_FONTS = [  # (first, last code point, font file names to look for)
    (0x0900, 0x0DFF, ("NotoSansDevanagari-Bold.ttf", "NotoSansDevanagari-Regular.ttf")),  # Hindi, Bengali, Tamil...
    (0x0600, 0x06FF, ("NotoSansArabic-Bold.ttf", "NotoSansArabic-Regular.ttf")),
    (0x0E00, 0x0E7F, ("NotoSansThai-Bold.ttf", "NotoSansThai-Regular.ttf")),
    (0x3000, 0x9FFF, ("NotoSansCJK-Bold.ttc", "NotoSansCJK-Regular.ttc")),
    (0xAC00, 0xD7AF, ("NotoSansCJK-Bold.ttc", "NotoSansCJK-Regular.ttc")),
]
_FONT_DIRS = (FONT_DIR, "/usr/share/fonts/truetype/noto", "/usr/share/fonts/opentype/noto",
              "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/noto")
_layout = None


def _load(path: str, size: int):
    global _layout
    if _layout is None:
        try:
            from PIL import features

            _layout = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
        except Exception:
            _layout = ImageFont.Layout.BASIC
    try:
        return ImageFont.truetype(path, size, layout_engine=_layout)
    except Exception:
        return ImageFont.truetype(path, size)


def _find(names) -> str | None:
    for name in names:
        for base in _FONT_DIRS:
            path = os.path.join(base, name)
            if os.path.exists(path):
                return path
    return None


def _script_font(text: str, bold: bool) -> str | None:
    """A font that really has the glyphs: Hindi etc. would otherwise show as empty boxes in Inter."""
    for ch in text:
        cp = ord(ch)
        for lo, hi, names in _SCRIPT_FONTS:
            if lo <= cp <= hi:
                path = _find(names if bold else names[::-1])
                if path:
                    return path
    return None


# ---- per-character font fallback: one title can mix Hindi + English + emoji + symbols -------------------------
_NOTO_DIRS = ("/usr/share/fonts/truetype/noto", "/usr/share/fonts/opentype/noto", "/usr/share/fonts/noto",
              "/usr/share/fonts/truetype/dejavu", FONT_DIR)
_BLOCKS = [  # (first, last, name words of the Noto font that covers it)
    (0x0590, 0x05FF, ("Hebrew",)), (0x0600, 0x077F, ("Arabic",)), (0x0900, 0x097F, ("Devanagari",)),
    (0x0980, 0x09FF, ("Bengali",)), (0x0A00, 0x0A7F, ("Gurmukhi",)), (0x0A80, 0x0AFF, ("Gujarati",)),
    (0x0B00, 0x0B7F, ("Oriya",)), (0x0B80, 0x0BFF, ("Tamil",)), (0x0C00, 0x0C7F, ("Telugu",)),
    (0x0C80, 0x0CFF, ("Kannada",)), (0x0D00, 0x0D7F, ("Malayalam",)), (0x0D80, 0x0DFF, ("Sinhala",)),
    (0x0E00, 0x0E7F, ("Thai",)), (0x0E80, 0x0EFF, ("Lao",)), (0x0F00, 0x0FFF, ("Tibetan",)),
    (0x1000, 0x109F, ("Myanmar",)), (0x10A0, 0x10FF, ("Georgian",)), (0x1200, 0x139F, ("Ethiopic",)),
    (0x1780, 0x17FF, ("Khmer",)), (0x0530, 0x058F, ("Armenian",)),
    (0x3000, 0x9FFF, ("CJK",)), (0xAC00, 0xD7AF, ("CJK",)), (0xFF00, 0xFFEF, ("CJK",)),
]
_EMOJI_FONT = "NotoColorEmoji.ttf"
_font_objs: dict[tuple, object] = {}
_covers: dict[tuple, bool] = {}
_notdef: dict[tuple, bytes] = {}


def _noto_files(words: tuple, bold: bool) -> list[str]:
    out = []
    for base in _NOTO_DIRS:
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for n in names:
            if n.lower().endswith((".ttf", ".otf", ".ttc")) and all(w.lower() in n.lower() for w in words):
                if "serif" in n.lower() or "ui-" in n.lower():
                    continue
                out.append(os.path.join(base, n))
    out.sort(key=lambda f: ("bold" in f.lower()) != bold)
    return out


def _fo(path: str, size: int):
    key = (path, size)
    if key not in _font_objs:
        try:
            _font_objs[key] = _load(path, size)
        except Exception:
            _font_objs[key] = None
    return _font_objs[key]


def _has_glyph(path: str, ch: str) -> bool:
    key = (path, ch)
    if key not in _covers:
        f = _fo(path, 40)
        ok = False
        if f is not None:
            try:
                nd = _notdef.get(path)
                if nd is None:
                    _notdef[path] = nd = bytes(f.getmask(chr(0x10FFFF)))
                m = f.getmask(ch)
                ok = m.getbbox() is not None and bytes(m) != nd
            except Exception:
                ok = False
        _covers[key] = ok
    return _covers[key]


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return (0x1F000 <= cp <= 0x1FAFF) or (0x2600 <= cp <= 0x27BF) or cp in (0x2B50, 0x2B55, 0x2764, 0x203C, 0x2049, 0x00A9, 0x00AE) \
        or 0x1F1E6 <= cp <= 0x1F1FF


def _emoji_clusters(text: str):
    """Split text into ('t', str) and ('e', str) parts; an emoji with its joiners / variation selectors is one part."""
    out, i, n = [], 0, len(text)
    while i < n:
        ch = text[i]
        if _is_emoji(ch) or (ch in "#*0123456789" and i + 1 < n and text[i + 1] in "\uFE0F\u20E3" and text[i + 1:i + 3] != ""):
            j = i + 1
            while j < n and (text[j] in "\uFE0F\u200d\u20E3" or 0x1F3FB <= ord(text[j]) <= 0x1F3FF or 0xE0020 <= ord(text[j]) <= 0xE007F
                             or (text[j - 1] == "\u200d" and _is_emoji(text[j]))
                             or (0x1F1E6 <= ord(ch) <= 0x1F1FF and j == i + 1 and 0x1F1E6 <= ord(text[j]) <= 0x1F1FF)):
                j += 1
            out.append(("e", text[i:j]))
            i = j
        else:
            if out and out[-1][0] == "t":
                out[-1] = ("t", out[-1][1] + ch)
            else:
                out.append(("t", ch))
            i += 1
    return out


class MixedFont:
    """A font that can draw any mix of scripts, emoji, hashtags and symbols: every character uses the first font that has it."""

    def __init__(self, size: int, bold: bool):
        self.size, self.bold = size, bold
        self._primary = _primary_path(bold)
        self.main = _fo(self._primary, size) if self._primary else ImageFont.load_default(size)

    def _font_path_for(self, ch: str) -> str | None:
        if ch.isspace() or ch in "|-–—·•,.;:!?()[]{}'\"/\\&@#$%*+=<>_~`^" or ch.isdigit():
            return self._primary
        if self._primary and _has_glyph(self._primary, ch):
            return self._primary
        cp = ord(ch)
        cands = []
        for lo, hi, words in _BLOCKS:
            if lo <= cp <= hi:
                cands += _noto_files(("Noto", "Sans") + words, self.bold) or _noto_files(("Noto",) + words, self.bold)
        cands += _noto_files(("DejaVuSans",), self.bold) + _noto_files(("Symbols",), self.bold) + _noto_files(("Math",), self.bold)
        for path in cands:
            if _has_glyph(path, ch):
                return path
        return self._primary

    def runs(self, text: str):
        """[(kind, text, font_or_None)] with neighbouring characters of the same font merged (keeps shaping intact)."""
        out = []
        for kind, part in _emoji_clusters(text):
            if kind == "e":
                out.append(("e", part, None))
                continue
            cur_path, buf = None, ""
            for ch in part:
                path = self._font_path_for(ch)
                if path != cur_path and buf and not (ch.isspace() or ch in "\u200d\u200c"):
                    out.append(("t", buf, _fo(cur_path, self.size) if cur_path else self.main))
                    buf = ""
                if buf == "" or not (ch.isspace() or ch in "\u200d\u200c"):
                    cur_path = path
                buf += ch
            if buf:
                out.append(("t", buf, _fo(cur_path, self.size) if cur_path else self.main))
        return out

    def _emoji_img(self, cluster: str):
        key = ("emoji", cluster, self.size)
        if key in _font_objs:
            return _font_objs[key]
        img = None
        path = _find((_EMOJI_FONT,))
        if path:
            try:
                f = ImageFont.truetype(path, 109)
                tmp = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
                ImageDraw.Draw(tmp).text((4, 4), cluster, font=f, embedded_color=True)
                bb = tmp.getbbox()
                if bb:
                    tmp = tmp.crop(bb)
                    s = self.size * 1.05 / max(tmp.size)
                    img = tmp.resize((max(1, int(tmp.width * s)), max(1, int(tmp.height * s))), Image.LANCZOS)
            except Exception:
                img = None
        _font_objs[key] = img
        return img

    def width(self, text: str) -> float:
        total = 0.0
        for kind, part, f in self.runs(text):
            if kind == "e":
                img = self._emoji_img(part)
                total += (img.width if img else 0) + self.size * 0.12
            else:
                total += f.getlength(part)
        return total

    def draw(self, d, xy, text: str, fill):
        x, y = xy
        base = y + self.main.getmetrics()[0]
        im = getattr(d, "_image", None)
        for kind, part, f in self.runs(text):
            if kind == "e":
                img = self._emoji_img(part)
                if img is not None and im is not None:
                    im.paste(img, (int(x), int(base - img.height * 0.88)), img)
                    x += img.width + self.size * 0.12
                continue
            d.text((x, base), part, font=f, fill=fill, anchor="ls")
            x += f.getlength(part)


def _primary_path(bold: bool) -> str | None:
    return _find(("Inter-Bold.otf" if bold else "Inter-Regular.otf", "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"))


def _t(d, xy, text, font=None, fill=None, **kw):
    """d.text that also understands MixedFont."""
    if isinstance(font, MixedFont):
        return font.draw(d, xy, text, fill)
    return d.text(xy, text, font=font, fill=fill, **kw)


def _tl(d, text, font=None) -> float:
    if isinstance(font, MixedFont):
        return font.width(text)
    return d.textlength(text, font=font)


def _font(size: int, bold: bool = False, text: str = ""):
    if text:
        return MixedFont(size, bold)
    for name in ("Inter-Bold.otf" if bold else "Inter-Regular.otf", "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"):
        for base in (FONT_DIR, "/usr/share/fonts/truetype/dejavu"):
            path = os.path.join(base, name)
            if os.path.exists(path):
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    pass
    return ImageFont.load_default()


async def fetch(url: str, timeout: float = 4.0) -> bytes | None:
    """Download a picture (cached for 10 minutes). Never raises."""
    if not url or not url.startswith("http"):
        if url and os.path.exists(url):
            try:
                with open(url, "rb") as f:
                    return f.read()
            except Exception:
                return None
        return None
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    global _session
    try:
        if _session is None or _session.closed:
            _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
        async with _session.get(url) as r:
            if r.status != 200:
                return None
            data = await r.read()
    except Exception as e:
        log.info("thumbnail fetch failed: %s", e)
        return None
    if len(_cache) > 60:
        _cache.clear()
    _cache[url] = (time.time(), data)
    return data


def _open(data: bytes | None):
    if not data or Image is None:
        return None
    try:
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return None


def _background(img):
    bg = ImageOps.fit(img, (W, H)).filter(ImageFilter.GaussianBlur(38))
    return Image.blend(bg, Image.new("RGB", (W, H), (10, 10, 16)), 0.55)


def _rounded(img, size: int, radius: int):
    img = ImageOps.fit(img, (size, size))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), radius, fill=255)
    out = Image.new("RGBA", (size, size))
    out.paste(img, (0, 0))
    out.putalpha(mask)
    return out


def _fit_text(draw, text: str, font_fn, max_w: int, size: int, bold=True, min_size=30):
    text = _clean(text)
    while size > min_size:
        f = font_fn(size, bold, text)
        if _tl(draw, text, font=f) <= max_w:
            return text, f
        size -= 4
    f = font_fn(min_size, bold, text)
    while text and _tl(draw, text + "…", font=f) > max_w:
        text = text[:-1]
    return text + "…", f


def _wrap(draw, text: str, f, max_w: int) -> list[str]:
    """Greedy word wrap (breaks inside a word only when a single word is wider than the line, e.g. Chinese)."""
    lines, cur = [], ""
    for word in text.split(" "):
        trial = (cur + " " + word).strip()
        if _tl(draw, trial, font=f) <= max_w:
            cur = trial
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if _tl(draw, word, font=f) <= max_w:
            cur = word
            continue
        for ch in word:
            if cur and _tl(draw, cur + ch, font=f) > max_w:
                lines.append(cur)
                cur = ""
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def _fit_lines(draw, text: str, max_w: int, size: int, min_size: int = 30, max_lines: int = 2, bold: bool = True):
    """(lines, font): the biggest size at which the whole title fits in at most max_lines lines; '…' only as a last resort."""
    text = _clean(text)
    s = size
    while s >= min_size:
        f = _font(s, bold, text)
        lines = _wrap(draw, text, f, max_w)
        if len(lines) <= max_lines:
            return lines, f
        s -= 4
    f = _font(min_size, bold, text)
    lines = _wrap(draw, text, f, max_w)[:max_lines]
    while lines and _tl(draw, lines[-1] + "…", font=f) > max_w and len(lines[-1]) > 1:
        lines[-1] = lines[-1][:-1]
    lines[-1] = lines[-1].rstrip() + "…"
    return lines, f


def _fit_box(draw, text: str, max_w: int, max_h: int, size: int, min_size: int = 30, bold: bool = True):
    """(lines, font, height): the biggest title that fits a box of max_w x max_h, so it can never run into what is below."""
    text = _clean(text)
    s = size
    while s >= min_size:
        f = _font(s, bold, text)
        lines = _wrap(draw, text, f, max_w)
        if len(lines) * int(s * 1.22) <= max_h:
            return lines, f, len(lines) * int(s * 1.22)
        s -= 2
    f = _font(min_size, bold, text)
    n = max(1, max_h // int(min_size * 1.22))
    lines = _wrap(draw, text, f, max_w)[:n]
    while lines and _tl(draw, lines[-1] + "…", font=f) > max_w and len(lines[-1]) > 1:
        lines[-1] = lines[-1][:-1]
    lines[-1] = lines[-1].rstrip() + "…"
    return lines, f, len(lines) * int(min_size * 1.22)


def _clock(sec: int) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _jpeg(img) -> bytes:
    img = img.convert("RGB")
    if config.CARD_WIDTH and img.width > config.CARD_WIDTH:  # smaller file = opens faster when people tap the card
        img = img.resize((config.CARD_WIDTH, round(img.height * config.CARD_WIDTH / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=config.CARD_QUALITY)
    return buf.getvalue()


def _trim_bars(img, dark: int = 18):
    """YouTube thumbnails often carry black bars (letterbox). Cut them off so the art fills its frame."""
    try:
        w, h = img.size
        g = img.convert("L")

        def span(px, n):
            lit = [i for i, v in enumerate(px) if v > dark]
            return (lit[0], lit[-1] + 1) if lit else (0, n)

        t, b = span(list(g.resize((1, h), Image.BOX).getdata()), h)
        l, r = span(list(g.resize((w, 1), Image.BOX).getdata()), w)
        if (b - t) < h * 0.4:
            t, b = 0, h
        if (r - l) < w * 0.4:
            l, r = 0, w
        if (t + (h - b)) < h * 0.04 and (l + (w - r)) < w * 0.04:
            return img  # no real bars
        return img.crop((l, t, r, b))
    except Exception:  # noqa: BLE001
        return img


def _canvas(cover_bytes: bytes | None, fallback_bytes: bytes | None = None):
    cover = _open(cover_bytes) or _open(fallback_bytes)
    if cover is not None:
        cover = _trim_bars(cover)
    if cover is None:
        cover = Image.new("RGB", (600, 600), (40, 40, 60))
        d = ImageDraw.Draw(cover)
        d.ellipse((150, 150, 450, 450), outline=ACCENT, width=14)
        d.ellipse((270, 270, 330, 330), fill=ACCENT)
    return _background(cover), cover


def render_player(cover: bytes | None, title: str, subtitle: str, duration: int, paused: bool = False,
                  fallback: bytes | None = None, position: int = 0) -> bytes | None:
    """The 'now playing' card: glass panel, the song's own accent colour, big cover, progress, controls."""
    if Image is None:
        return None
    try:
        _, art = _canvas(cover, fallback)
        acc = _accent(art)
        bg = _backdrop(art, (W, H), 125, acc)
        bg = _glass(bg, (60, 60, W - 60, H - 90), 56, 14)
        _cover_tile(bg, art, 110, 120, 440, 40)
        x0, x1 = 620, 1170
        d = ImageDraw.Draw(bg)
        f = _font(24, True)
        label = "PAUSED" if paused else "NOW PLAYING"
        tw = _spaced_w(d, label, f, 4)
        _shape(bg, "rr", (x0, 112, x0 + tw + 78, 160), fill=acc + (40,), outline=acc + (220,), width=2, radius=24)
        _shape(bg, "ell", (x0 + 20, 130, x0 + 34, 144), fill=acc + (255,))
        d = ImageDraw.Draw(bg)
        _spaced(d, (x0 + 48, 122), label, f, (255, 255, 255), 4)
        _equalizer(bg, x1 - 62, 114, acc, (10, 10, 10, 10, 10) if paused else (18, 34, 24, 40, 20))
        d = ImageDraw.Draw(bg)
        lines, tf, th = _fit_box(d, title, x1 - x0, 140, 52, min_size=30)
        ty = 188
        for ln in lines:
            _t(d, (x0, ty), ln, font=tf, fill="white")
            ty += int(tf.size * 1.22)
        sub = _clean(subtitle)
        sf = _font(28, False, sub)
        while _tl(d, sub, font=sf) > x1 - x0 and len(sub) > 8:
            sub = sub[:-2].rstrip() + "…"
        _t(d, (x0, ty + 4), sub, font=sf, fill=(255, 255, 255, 175))
        py = 398
        frac = min(1.0, max(0.0, position / duration)) if duration else 0.0
        _shape(bg, "rr", (x0, py, x1, py + 10), fill=(255, 255, 255, 60), radius=5)
        fx = x0 + max(12, int((x1 - x0) * frac))
        _shape(bg, "rr", (x0, py, fx, py + 10), fill=acc + (255,), radius=5)
        _shape(bg, "ell", (fx - 22, py - 17, fx + 22, py + 27), fill=acc + (70,))
        _shape(bg, "ell", (fx - 11, py - 6, fx + 11, py + 16), fill=(255, 255, 255, 255))
        d = ImageDraw.Draw(bg)
        cf = _font(24, True)
        _t(d, (x0, py + 24), _clock(position), font=cf, fill=(255, 255, 255, 200))
        end = ("-" + _clock(max(0, duration - position))) if duration else "LIVE"
        _t(d, (x1 - _tl(d, end, font=cf), py + 24), end, font=cf, fill=(255, 255, 255, 200))
        cx, cy = (x0 + x1) // 2, 535
        _shape(bg, "ell", (cx - 46, cy - 46, cx + 46, cy + 46), fill=acc + (255,))
        d = ImageDraw.Draw(bg)
        dark = (20, 12, 14, 255)
        if paused:
            d.polygon([(cx - 14, cy - 24), (cx - 14, cy + 24), (cx + 24, cy)], fill=dark)
        else:
            d.rounded_rectangle((cx - 17, cy - 22, cx - 5, cy + 22), 4, fill=dark)
            d.rounded_rectangle((cx + 5, cy - 22, cx + 17, cy + 22), 4, fill=dark)
        for sgn in (-1, 1):
            bx = cx + sgn * 150
            if sgn < 0:
                d.polygon([(bx + 18, cy - 24), (bx + 18, cy + 24), (bx - 12, cy)], fill="white")
                d.polygon([(bx - 8, cy - 24), (bx - 8, cy + 24), (bx - 38, cy)], fill="white")
            else:
                d.polygon([(bx - 18, cy - 24), (bx - 18, cy + 24), (bx + 12, cy)], fill="white")
                d.polygon([(bx + 8, cy - 24), (bx + 8, cy + 24), (bx + 38, cy)], fill="white")
        d = ImageDraw.Draw(bg)
        f = _font(24, True)
        word = "RIA MUSIC"
        ww = _spaced_w(d, word, f, 8)
        bx = (W - ww) / 2
        _spaced(d, (bx, 664), word, f, (255, 255, 255, 235), 8)
        for sx, ex in ((90, bx - 40), (bx + ww + 40, W - 90)):
            _shape(bg, "rr", (sx, 676, ex, 678), fill=acc + (150,), radius=1)
        _shape(bg, "ell", (bx - 26, 671, bx - 16, 681), fill=acc + (255,))
        _shape(bg, "ell", (bx + ww + 16, 671, bx + ww + 26, 681), fill=acc + (255,))
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_player")
        return None


def _glass(base, box, radius: int, tint: int = 40):
    """Apple-style 'liquid glass' panel on an RGBA image: blurred, brightened backdrop, soft shadow, rim light, top sheen."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 14, x1, y1 + 14), radius, fill=(0, 0, 0, 90))
    base = Image.alpha_composite(base, sh.filter(ImageFilter.GaussianBlur(26)))
    crop = base.crop(box).filter(ImageFilter.GaussianBlur(22)).convert("RGB")
    crop = ImageEnhance.Brightness(ImageEnhance.Color(crop).enhance(1.35)).enhance(1.12).convert("RGBA")
    crop.alpha_composite(Image.new("RGBA", (w, h), (255, 255, 255, tint)))
    sheen = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sheen)
    for i in range(h // 2):
        sd.line((0, i, w, i), fill=(255, 255, 255, int(70 * (1 - i / (h / 2)) ** 2)))
    crop.alpha_composite(sheen)
    rim = Image.new("RGBA", (w * 2, h * 2), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle((1, 1, w * 2 - 2, h * 2 - 2), radius * 2, outline=(255, 255, 255, 150), width=4)
    crop.alpha_composite(rim.resize((w, h), Image.LANCZOS))
    mask = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius * 2, fill=255)
    base.paste(crop, (x0, y0), mask.resize((w, h), Image.LANCZOS))
    return base



# ---------------------------------------------------------------- accent-colour helpers for the player / queue cards
def _accent(img) -> tuple:
    """The cover's own main colour (bright and saturated enough for text-sized shapes)."""
    import colorsys
    try:
        sm = img.resize((48, 48)).convert("RGB")
        px = list(sm.tobytes()) if hasattr(sm, "tobytes") else []
        tot = 0.0
        acc = [0.0, 0.0, 0.0]
        for i in range(0, len(px), 3):
            r, g, b = px[i], px[i + 1], px[i + 2]
            h, sat, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            w = (sat ** 1.5) * v
            acc[0] += r * w
            acc[1] += g * w
            acc[2] += b * w
            tot += w
        if not tot:
            return (255, 90, 110)
        r, g, b = (c / tot / 255 for c in acc)
        h, sat, v = colorsys.rgb_to_hsv(r, g, b)
        r, g, b = colorsys.hsv_to_rgb(h, max(0.55, min(sat * 1.2, 0.9)), 1.0)
        return (int(r * 255), int(g * 255), int(b * 255))
    except Exception:  # noqa: BLE001
        return (255, 90, 110)


def _shape(base, kind: str, box, fill=None, outline=None, width: int = 2, radius: int = 0):
    """Draw a (semi-transparent) rounded rectangle or ellipse onto an RGBA image."""
    lay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    if kind == "rr":
        d.rounded_rectangle(box, radius, fill=fill, outline=outline, width=width)
    else:
        d.ellipse(box, fill=fill, outline=outline, width=width)
    base.alpha_composite(lay)


def _spaced(d, xy, text: str, font, fill, gap: int = 6):
    x, y = xy
    for ch in text:
        d.text((x, y), ch, font=font, fill=fill)
        x += d.textlength(ch, font=font) + gap
    return x


def _spaced_w(d, text: str, font, gap: int = 6) -> float:
    return sum(d.textlength(ch, font=font) + gap for ch in text) - gap if text else 0


def _equalizer(base, x: int, y: int, acc, heights=(18, 34, 24, 40, 20), w: int = 7):
    for i, hh in enumerate(heights):
        _shape(base, "rr", (x + i * (w + 5), y + 40 - hh, x + i * (w + 5) + w, y + 40), fill=tuple(acc) + (255,), radius=3)


def _backdrop(art, size, dark: int, acc):
    w, h = size
    bg = art.convert("RGB").resize((max(w, h), max(w, h))).crop((0, 0, w, h)).filter(ImageFilter.GaussianBlur(50))
    bg = ImageEnhance.Color(bg).enhance(1.5).convert("RGBA")
    bg.alpha_composite(Image.new("RGBA", size, (0, 0, 0, dark)))
    lay = Image.new("RGBA", size, (0, 0, 0, 0))
    cx, cy = int(w * .15), int(h * .95)
    ImageDraw.Draw(lay).ellipse((cx - 420, cy - 220, cx + 420, cy + 220), fill=tuple(acc) + (95,))
    bg.alpha_composite(lay.filter(ImageFilter.GaussianBlur(90)))
    return bg


def _cover_tile(base, art, x: int, y: int, size: int, radius: int):
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x + 14, y + 40, x + size - 14, y + size + 34), radius, fill=(0, 0, 0, 170))
    base.alpha_composite(sh.filter(ImageFilter.GaussianBlur(34)))
    m = _rounded(art, size, radius)
    base.paste(m, (x, y), m)
    _shape(base, "rr", (x, y, x + size, y + size), outline=(255, 255, 255, 90), width=2, radius=radius)


def render_queue(cover: bytes | None, title: str, requested_by: str, number: int, in_line: int, starts_in: str,
                 fallback: bytes | None = None) -> bytes | None:
    """'Queued #NN' card in the liquid-glass style: the song's own cover, blurred, behind glass panels."""
    if Image is None:
        return None
    try:
        _, art = _canvas(cover, fallback)
        bg = art.convert("RGB").resize((W, W)).crop((0, 140, W, 140 + H)).filter(ImageFilter.GaussianBlur(40))
        bg = ImageEnhance.Color(bg).enhance(1.5).convert("RGBA")
        bg = _glass(bg, (80, 90, W - 80, H - 90), 56, 34)
        bg = _glass(bg, (130, 140, 470, 480), 44, 20)
        m = _rounded(art, 300, 34)
        bg.paste(m, (150, 160), m)
        d = ImageDraw.Draw(bg)
        x = 530
        tag = f"#{number:02d}  QUEUED"
        tw = int(_tl(d, tag, font=_font(26, True)))
        acc = _accent(art)
        bg = _glass(bg, (x, 140, x + tw + 56, 196), 28, 50)
        _shape(bg, "rr", (x, 140, x + tw + 56, 196), outline=acc + (230,), width=2, radius=28)
        d = ImageDraw.Draw(bg)
        _t(d, (x + 26, 148), tag, font=_font(26, True), fill="white")
        lines, f, th = _fit_box(d, title, W - x - 130, 150, 60, min_size=32)  # title never reaches the lines below
        ty = 212
        for ln in lines:
            _t(d, (x, ty), ln, font=f, fill="white")
            ty += int(f.size * 1.22)
        by = f"Requested by {_clean(requested_by)}"
        bf = _font(30, False, by)
        while _tl(d, by, font=bf) > W - x - 130 and len(by) > 12:
            by = by[:-2].rstrip() + "…"
        _t(d, (x, min(max(300, ty + 8), 372)), by, font=bf, fill=(255, 255, 255, 215))
        left, right = f"{in_line} in line", f"starts in {str(starts_in).lower()}"
        pf = _font(32, True)
        lw, rw = int(_tl(d, left, font=pf)) + 60, int(_tl(d, right, font=pf)) + 60
        bg = _glass(bg, (x, 420, x + lw, 490), 35, 46)
        bg = _glass(bg, (x + lw + 20, 420, x + lw + 20 + rw, 490), 35, 46)
        _shape(bg, "rr", (x, 420, x + lw, 490), outline=acc + (200,), width=2, radius=35)
        d = ImageDraw.Draw(bg)
        _t(d, (x + 30, 435), left, font=pf, fill="white")
        _t(d, (x + lw + 50, 435), right, font=pf, fill="white")
        _t(d, (140, 520), "RIA MUSIC", font=_font(30, True), fill=(255, 255, 255, 235))
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_queue")
        return None


def render_queue_list(cover: bytes | None, now: tuple[str, str, str], upcoming: list[tuple[str, str, str]],
                      total_text: str = "", fallback: bytes | None = None) -> bytes | None:
    """Queue card: 'UP NEXT' with the song's accent colour; the playing song highlighted, then up to 7 next ones.
    now / upcoming items are (title, requested_by, length_text). Taller with more songs, '+N more' after 7."""
    if Image is None:
        return None
    try:
        _, art = _canvas(cover, fallback)
        acc = _accent(art)
        shown = upcoming[:7]
        more = max(0, len(upcoming) - 7)
        rows = [("now", *now)] + [("q", *u) for u in shown]
        CW = 1200
        CH = 226 + len(rows) * 114 + (96 if more else 30) + 50
        bg = _backdrop(art, (CW, CH), 135, acc)
        bg = _glass(bg, (36, 36, CW - 36, CH - 36), 56, 12)
        d = ImageDraw.Draw(bg)
        _t(d, (90, 76), "UP NEXT", font=_font(60, True), fill="white")
        _shape(bg, "rr", (92, 150, 176, 156), fill=acc + (255,), radius=3)
        d = ImageDraw.Draw(bg)
        _t(d, (92, 170), "RIA MUSIC", font=_font(22, True), fill=(255, 255, 255, 150))
        pf = _font(28, True)
        t1 = f"{len(upcoming)} in line"
        t2 = total_text or ""
        w1 = int(_tl(d, t1, font=pf)) + 52
        w2 = int(_tl(d, t2, font=pf)) + 52 if t2 else 0
        x2 = CW - 90 - w2
        x1 = (x2 - 16 if t2 else CW - 90) - w1
        _shape(bg, "rr", (x1, 84, x1 + w1, 140), fill=acc + (40,), outline=acc + (230,), width=2, radius=28)
        if t2:
            _shape(bg, "rr", (x2, 84, x2 + w2, 140), fill=(255, 255, 255, 30), outline=(255, 255, 255, 120), width=2, radius=28)
        d = ImageDraw.Draw(bg)
        _t(d, (x1 + 26, 94), t1, font=pf, fill="white")
        if t2:
            _t(d, (x2 + 26, 94), t2, font=pf, fill="white")
        y = 226
        rh = 100
        for i, (kind, title, by, dur) in enumerate(rows):
            box = (80, y, CW - 80, y + rh)
            if kind == "now":
                _shape(bg, "rr", box, fill=acc + (60,), outline=acc + (255,), width=3, radius=34)
            else:
                _shape(bg, "rr", box, fill=(255, 255, 255, 26), outline=(255, 255, 255, 70), width=2, radius=34)
            d = ImageDraw.Draw(bg)
            bx = 104
            if kind == "now":
                _shape(bg, "ell", (bx, y + 22, bx + 56, y + 78), fill=acc + (255,))
                d = ImageDraw.Draw(bg)
                for k, hh in enumerate((14, 26, 18)):
                    cy = y + 50
                    d.rounded_rectangle((bx + 15 + k * 11, cy - hh // 2, bx + 21 + k * 11, cy + hh // 2), 2, fill=(20, 12, 14, 255))
                m = _rounded(art, 76, 20)
                bg.paste(m, (180, y + 12), m)
                tx = 280
            else:
                _shape(bg, "ell", (bx, y + 22, bx + 56, y + 78), fill=(255, 255, 255, 40), outline=(255, 255, 255, 120), width=2)
                d = ImageDraw.Draw(bg)
                num = str(i + 1)
                nf = _font(28, True)
                _t(d, (bx + 28 - _tl(d, num, font=nf) / 2, y + 33), num, font=nf, fill="white")
                tx = 190
            d = ImageDraw.Draw(bg)
            tag_w = 0
            if kind == "now":
                tf2 = _font(19, True)
                tag_w = int(_spaced_w(d, "NOW PLAYING", tf2, 3)) + 36
            dur_w = int(_tl(d, dur, font=_font(30, True))) + 40 if dur else 40
            maxw = CW - 80 - dur_w - tx - tag_w - 30
            tl, f3 = _fit_lines(d, title, maxw, 32, min_size=24, max_lines=1)
            _t(d, (tx, y + 12), (tl[0] if tl else ""), font=f3, fill="white")
            rb = _clean(by or "—")
            rf = _font(24, False, rb)
            while _tl(d, f"Requested by {rb}", font=rf) > maxw and len(rb) > 4:
                rb = rb[:-2].rstrip() + "…"
            _t(d, (tx, y + 52), f"Requested by {rb}", font=rf, fill=(255, 255, 255, 160))
            if dur:
                _t(d, (CW - 110 - _tl(d, dur, font=_font(30, True)), y + 33), dur, font=_font(30, True), fill=(255, 255, 255, 230))
            if tag_w:
                tx2 = CW - 80 - dur_w - tag_w - 10
                _shape(bg, "rr", (tx2, y + 18, tx2 + tag_w, y + 52), fill=acc + (255,), radius=17)
                d = ImageDraw.Draw(bg)
                _spaced(d, (tx2 + 18, y + 22), "NOW PLAYING", tf2, (20, 12, 14), 3)
                _shape(bg, "rr", (180, y + rh - 14, CW - 110, y + rh - 9), fill=(255, 255, 255, 50), radius=3)
            y += rh + 14
        if more:
            d = ImageDraw.Draw(bg)
            tx = f"+{more} more in the queue"
            _t(d, (CW / 2 - _tl(d, tx, font=_font(30, True)) / 2, y + 10), tx, font=_font(30, True), fill=(255, 255, 255, 230))
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_queue_list")
        return None


def _pill(bg, x: int, y: int, text: str, acc, size: int = 28, filled: bool = False):
    """A rounded label; returns its right edge."""
    d = ImageDraw.Draw(bg)
    f = _font(size, True)
    w = int(_tl(d, text, font=f)) + 52
    _shape(bg, "rr", (x, y, x + w, y + 56), fill=(tuple(acc) + (255,)) if filled else (255, 255, 255, 30),
           outline=tuple(acc) + (230,), width=2, radius=28)
    d = ImageDraw.Draw(bg)
    _t(d, (x + 26, y + 10), text, font=f, fill=(20, 12, 14) if filled else "white")
    return x + w


def render_top(group: str, songs: list[tuple[str, int]], listeners: list[tuple[str, int]], total_songs: int,
               total_text: str, people: int, days: int = 30, fallback: bytes | None = None) -> bytes | None:
    """Group chart card: most played songs with bars, and the top listeners."""
    if Image is None:
        return None
    try:
        _, art = _canvas(None, fallback)
        acc = _accent(art)
        songs = songs[:8]
        CW = 1200
        rh = 84
        CH = 250 + len(songs) * (rh + 12) + (150 if listeners else 40)
        bg = _backdrop(art, (CW, CH), 135, acc)
        bg = _glass(bg, (36, 36, CW - 36, CH - 36), 56, 12)
        d = ImageDraw.Draw(bg)
        _t(d, (90, 70), "TOP SONGS", font=_font(60, True), fill="white")
        _shape(bg, "rr", (92, 146, 176, 152), fill=tuple(acc) + (255,), radius=3)
        d = ImageDraw.Draw(bg)
        g = _clean(group or "this group")
        _t(d, (92, 166), f"{g[:34]} · last {days} days", font=_font(26, False, g), fill=(255, 255, 255, 170))
        x = CW - 90
        for label, filled in ((total_text, False), (f"{total_songs} plays", True)):
            if not label:
                continue
            w = int(_tl(d, label, font=_font(28, True))) + 52
            _pill(bg, x - w, 80, label, acc, 28, filled)
            x -= w + 16
        top = max([c for _, c in songs] or [1])
        y = 232
        for i, (title, count) in enumerate(songs, 1):
            box = (80, y, CW - 80, y + rh)
            first = i == 1
            _shape(bg, "rr", box, fill=(tuple(acc) + (55,)) if first else (255, 255, 255, 24),
                   outline=(tuple(acc) + (255,)) if first else (255, 255, 255, 60), width=3 if first else 2, radius=30)
            bar_w = int((CW - 160 - 40) * count / top)
            _shape(bg, "rr", (100, y + rh - 14, 100 + max(bar_w, 12), y + rh - 8), fill=tuple(acc) + (200 if first else 120,), radius=3)
            medal = {1: (255, 205, 80), 2: (205, 210, 220), 3: (222, 150, 96)}.get(i)
            _shape(bg, "ell", (100, y + 14, 152, y + 66), fill=(tuple(medal) + (255,)) if medal else (255, 255, 255, 40),
                   outline=None if medal else (255, 255, 255, 120), width=2)
            d = ImageDraw.Draw(bg)
            nf = _font(28, True)
            ns = str(i)
            _t(d, (126 - _tl(d, ns, font=nf) / 2, y + 22), ns, font=nf, fill=(30, 20, 10) if medal else "white")
            cnt = f"{count}x"
            cf = _font(30, True)
            cw_ = int(_tl(d, cnt, font=cf))
            tl, tf = _fit_lines(d, title, CW - 80 - 190 - cw_ - 70, 32, min_size=22, max_lines=1)
            _t(d, (176, y + 16), tl[0] if tl else "", font=tf, fill="white")
            _t(d, (CW - 112 - cw_, y + 20), cnt, font=cf, fill=tuple(acc) + (255,))
            y += rh + 12
        if listeners:
            d = ImageDraw.Draw(bg)
            _t(d, (92, y + 10), "TOP LISTENERS", font=_font(22, True), fill=(255, 255, 255, 150))
            cx = 92
            for name, c in listeners[:3]:
                label = f"{_clean(name)[:16]} · {c}"
                cx = _pill(bg, cx, y + 52, label, acc, 26) + 14
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_top")
        return None


def render_wrapped(name: str, songs: int, minutes: int, favourites: list[tuple[str, int]],
                   fallback: bytes | None = None) -> bytes | None:
    """Personal 'wrapped' card: how much music a person brought, and their favourites."""
    if Image is None:
        return None
    try:
        _, art = _canvas(None, fallback)
        acc = _accent(art)
        favourites = favourites[:3]
        CW, CH = 1200, 800 if favourites else 520
        bg = _backdrop(art, (CW, CH), 135, acc)
        bg = _glass(bg, (36, 36, CW - 36, CH - 36), 56, 12)
        d = ImageDraw.Draw(bg)
        _spaced(d, (92, 76), "YOUR MUSIC WRAPPED", _font(26, True), tuple(acc) + (255,), 6)
        nm = _clean(name or "You")
        tl, nf = _fit_lines(d, nm, CW - 184, 68, min_size=40, max_lines=1)
        _t(d, (92, 120), tl[0] if tl else nm, font=nf, fill="white")
        hrs = minutes // 60
        tiles = [(str(songs), "SONGS REQUESTED"), (f"{hrs}h {minutes % 60}m" if hrs else f"{minutes} min", "MUSIC BROUGHT")]
        tx, tw = 92, (CW - 184 - 24) // 2
        for big, small in tiles:
            _shape(bg, "rr", (tx, 230, tx + tw, 390), fill=tuple(acc) + (45,), outline=tuple(acc) + (230,), width=2, radius=36)
            d = ImageDraw.Draw(bg)
            bf = _font(72, True)
            _t(d, (tx + 36, 244), big, font=bf, fill="white")
            _spaced(d, (tx + 38, 338), small, _font(22, True), (255, 255, 255, 170), 4)
            tx += tw + 24
        if favourites:
            d = ImageDraw.Draw(bg)
            _t(d, (92, 424), "FAVOURITES", font=_font(24, True), fill=(255, 255, 255, 150))
            y = 466
            for i, (title, c) in enumerate(favourites, 1):
                _shape(bg, "rr", (92, y, CW - 92, y + 74), fill=(255, 255, 255, 26), outline=(255, 255, 255, 70), width=2, radius=28)
                d = ImageDraw.Draw(bg)
                _t(d, (122, y + 16), str(i), font=_font(30, True), fill=tuple(acc) + (255,))
                cnt = f"{c}x"
                cw_ = int(_tl(d, cnt, font=_font(28, True)))
                tl, tf = _fit_lines(d, title, CW - 184 - 100 - cw_, 30, min_size=22, max_lines=1)
                _t(d, (176, y + 16), tl[0] if tl else "", font=tf, fill="white")
                _t(d, (CW - 122 - cw_, y + 18), cnt, font=_font(28, True), fill=(255, 255, 255, 200))
                y += 86
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_wrapped")
        return None


def render_ping(base: bytes | None, latency_ms: int, uptime: str, status: str = "ONLINE") -> bytes | None:
    if Image is None:
        return None
    try:
        bg, _ = _canvas(base)
        d = ImageDraw.Draw(bg)
        _t(d, (90, 90), "RIA MUSIC", font=_font(40, True), fill=ACCENT)
        _t(d, (90, 250), f"{latency_ms} ms", font=_font(170, True), fill="white")
        _t(d, (96, 450), f"UPTIME {uptime}   |   {status}", font=_font(40), fill=(220, 220, 230))
        return _jpeg(bg)
    except Exception:
        log.exception("render_ping")
        return None


def render_welcome(avatar: bytes | None, name: str, user_id: int, username: str | None, chat_title: str = "",
                   base: bytes | None = None, *, greeting: str = "Glad you're here", line: str | None = None,
                   tagline: str = "Now playing together") -> bytes | None:
    """New-member card: the person's picture fades in from the right, their details sit on the left."""
    if Image is None:
        return None
    try:
        panel_w = 760
        photo = _open(avatar)
        if photo is None:  # no picture: show only the logo part (right side) of the banner
            photo = _open(base)
            if photo is not None:
                photo = photo.crop((int(photo.width * 0.62), 0, photo.width, photo.height))
        bg = Image.new("RGB", (W, H), (12, 12, 18))
        if photo is not None:
            bg.paste(ImageOps.fit(photo, (panel_w, H)), (W - panel_w, 0))
        fade = Image.new("L", (W, H), 0)
        fd = ImageDraw.Draw(fade)
        for x in range(W):
            a = 255 if x < W - panel_w else max(0, int(255 * (1 - (x - (W - panel_w)) / 420)))
            fd.line([(x, 0), (x, H)], fill=a)
        bg = Image.composite(Image.new("RGB", (W, H), (12, 12, 18)), bg, fade)
        d = ImageDraw.Draw(bg)
        d.rectangle((90, 190, 98, 330), fill=ACCENT)
        _t(d, (124, 180), greeting, font=_font(36, False), fill=(220, 220, 230))
        t, f = _fit_text(d, name, _font, 640, 104)
        _t(d, (120, 225), t, font=f, fill="white")
        line = line if line is not None else (f"@{username}  ·  {user_id}" if username else f"ID  {user_id}")
        _t(d, (124, 380), line, font=_font(30, False), fill=(190, 190, 205))
        if chat_title:
            c, cf = _fit_text(d, chat_title, _font, 600, 34, bold=True, min_size=24)
            _t(d, (124, 560), c, font=cf, fill=ACCENT)
        _t(d, (124, 610), tagline, font=_font(28, False), fill=(160, 160, 175))
        return _jpeg(bg)
    except Exception:
        log.exception("render_welcome")
        return None


async def render(fn, *args, **kwargs):
    """Rendering is CPU work: keep it off the event loop."""
    return await asyncio.to_thread(fn, *args, **kwargs)
