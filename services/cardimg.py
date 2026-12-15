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
    """The 'Streaming in VC' card: blurred backdrop, big cover, title, who asked, and a progress bar."""
    if Image is None:
        return None
    try:
        bg, art = _canvas(cover, fallback)
        d = ImageDraw.Draw(bg)
        bg.paste(_rounded(art, 520, 36), (90, 100), _rounded(art, 520, 36))
        x = 680
        _t(d, (x, 130), "PAUSED" if paused else "NOW STREAMING", font=_font(30, True), fill=ACCENT)
        lines, f = _fit_lines(d, title, W - x - 70, 64, min_size=36, max_lines=3)
        ty = 180
        for ln in lines:
            _t(d, (x, ty), ln, font=f, fill="white")
            ty += int(f.size * 1.22)
        s, sf = _fit_text(d, subtitle, _font, W - x - 70, 34, bold=False, min_size=24)
        _t(d, (x, max(280, ty + 14)), s, font=sf, fill=(200, 200, 210))
        by = 470
        bar_w = W - 70 - x
        frac = min(1.0, max(0.0, position / duration)) if duration else 0.0
        fill = max(14, int(bar_w * frac))
        d.rounded_rectangle((x, by, W - 70, by + 10), 5, fill=(110, 110, 125))
        d.rounded_rectangle((x, by, x + fill, by + 10), 5, fill=ACCENT)
        d.ellipse((x + fill - 9, by - 9, x + fill + 9, by + 19), fill="white")
        _t(d, (x, by + 30), _clock(position), font=_font(28), fill=(220, 220, 230))
        end = _clock(duration) if duration else "LIVE"
        _t(d, (W - 70 - _tl(d, end, font=_font(28)), by + 30), end, font=_font(28), fill=(220, 220, 230))
        d.rounded_rectangle((x, 586, x + 8, 640), 4, fill=ACCENT)
        _t(d, (x + 24, 584), "RIA MUSIC", font=_font(46, True), fill=(255, 255, 255))
        return _jpeg(bg)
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
        bg = _glass(bg, (x, 140, x + tw + 56, 196), 28, 50)
        d = ImageDraw.Draw(bg)
        _t(d, (x + 26, 148), tag, font=_font(26, True), fill="white")
        lines, f = _fit_lines(d, title, W - x - 130, 60, min_size=34, max_lines=3)
        ty = 215
        for ln in lines:
            _t(d, (x, ty), ln, font=f, fill="white")
            ty += int(f.size * 1.22)
        by = f"Requested by {_clean(requested_by)}"
        bf = _font(30, False, by)
        while _tl(d, by, font=bf) > W - x - 130 and len(by) > 12:
            by = by[:-2].rstrip() + "…"
        _t(d, (x, max(305, ty + 10)), by, font=bf, fill=(255, 255, 255, 215))
        left, right = f"{in_line} in line", f"starts in {str(starts_in).lower()}"
        pf = _font(32, True)
        lw, rw = int(_tl(d, left, font=pf)) + 60, int(_tl(d, right, font=pf)) + 60
        bg = _glass(bg, (x, 420, x + lw, 490), 35, 46)
        bg = _glass(bg, (x + lw + 20, 420, x + lw + 20 + rw, 490), 35, 46)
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
    """Queue card (liquid glass): the playing song + up to 7 next ones, one per row, each with who requested it and
    its length. now / upcoming items are (title, requested_by, length_text). Taller with more songs, '+N more' after 7."""
    if Image is None:
        return None
    try:
        _, art = _canvas(cover, fallback)
        shown = upcoming[:7]
        more = max(0, len(upcoming) - 7)
        rows = [("NOW", *now)] + [(f"{i:02d}", *u) for i, u in enumerate(shown, 2)]
        CW, CH = 1280, 150 + len(rows) * 124 + (148 if more else 48)
        bg = art.convert("RGB").resize((CW, CW)).crop((0, 0, CW, min(CH, CW))).filter(ImageFilter.GaussianBlur(44))
        if CH > CW:
            bg = bg.resize((CW, CH))
        bg = ImageEnhance.Color(bg).enhance(1.5).convert("RGBA")
        bg = _glass(bg, (50, 40, CW - 50, CH - 40), 54, 30)
        d = ImageDraw.Draw(bg)
        _t(d, (100, 66), "QUEUE", font=_font(46, True), fill="white")
        _t(d, (300, 82), "RIA MUSIC", font=_font(28, True), fill=(255, 255, 255, 200))
        info = f"{len(upcoming) + 1} song{'s' if upcoming else ''}" + (f"  |  {total_text}" if total_text else "")
        _t(d, (CW - 100 - _tl(d, info, font=_font(30)), 76), info, font=_font(30), fill=(255, 255, 255, 225))
        y = 150
        for tag, title, by, dur in rows:
            hot = tag == "NOW"
            bg = _glass(bg, (90, y, CW - 90, y + 110), 32, 70 if hot else 30)
            d = ImageDraw.Draw(bg)
            if hot:
                m = _rounded(art, 74, 16)
                bg.paste(m, (110, y + 18), m)
            else:
                ov = Image.new("RGBA", bg.size, (0, 0, 0, 0))
                ImageDraw.Draw(ov).ellipse((110, y + 18, 184, y + 92), fill=(255, 255, 255, 60), outline=(255, 255, 255, 150), width=2)
                bg = Image.alpha_composite(bg, ov)
            d = ImageDraw.Draw(bg)
            if not hot:
                nf = _font(30, True)
                _t(d, (147 - _tl(d, tag, font=nf) / 2, y + 36), tag, font=nf, fill="white")
            label = ("NOW PLAYING" if hot else f"UP NEXT #{tag}") + (f"   ·   {dur}" if dur else "")
            _t(d, (210, y + 14), label, font=_font(22, True), fill=(255, 255, 255, 215))
            rb = _clean(by or "—")
            rf = _font(28, True, rb)
            while _tl(d, rb, font=rf) > 250 and len(rb) > 4:
                rb = rb[:-2].rstrip() + "…"
            sf = _font(20, False)
            _t(d, (CW - 120 - _tl(d, "requested by", font=sf), y + 20), "requested by", font=sf, fill=(255, 255, 255, 170))
            _t(d, (CW - 120 - _tl(d, rb, font=rf), y + 50), rb, font=rf, fill="white")
            t, f = _fit_text(d, title, _font, CW - 210 - 120 - 290, 34, min_size=24)
            _t(d, (210, y + 46), t, font=f, fill="white")
            y += 124
        if more:
            tx = f"+{more} more in the queue"
            _t(d, (CW / 2 - _tl(d, tx, font=_font(30, True)) / 2, CH - 100), tx, font=_font(30, True), fill=(255, 255, 255, 230))
        return _jpeg(bg.convert("RGB"))
    except Exception:
        log.exception("render_queue_list")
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
