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


def _clean(text: str) -> str:
    """Fancy styled letters (𝑹𝒊𝒂 𝙉𝙤 𝘼𝙙𝙨) -> plain ones, and drop emoji: no font here draws either (empty boxes)."""
    from utils.text import defancy

    return re.sub(r"\s+", " ", _EMOJI.sub("", defancy(text or ""))).strip()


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


def _font(size: int, bold: bool = False, text: str = ""):
    if text:
        path = _script_font(text, bold)
        if path:
            try:
                return _load(path, size)
            except Exception:
                pass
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
        if draw.textlength(text, font=f) <= max_w:
            return text, f
        size -= 4
    f = font_fn(min_size, bold, text)
    while text and draw.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return text + "…", f


def _clock(sec: int) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _jpeg(img) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _canvas(cover_bytes: bytes | None, fallback_bytes: bytes | None = None):
    cover = _open(cover_bytes) or _open(fallback_bytes)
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
        d.text((x, 130), "PAUSED" if paused else "NOW STREAMING", font=_font(30, True), fill=ACCENT)
        t, f = _fit_text(d, title, _font, W - x - 70, 64)
        d.text((x, 190), t, font=f, fill="white")
        s, sf = _fit_text(d, subtitle, _font, W - x - 70, 34, bold=False, min_size=24)
        d.text((x, 280), s, font=sf, fill=(200, 200, 210))
        by = 470
        bar_w = W - 70 - x
        frac = min(1.0, max(0.0, position / duration)) if duration else 0.0
        fill = max(14, int(bar_w * frac))
        d.rounded_rectangle((x, by, W - 70, by + 10), 5, fill=(110, 110, 125))
        d.rounded_rectangle((x, by, x + fill, by + 10), 5, fill=ACCENT)
        d.ellipse((x + fill - 9, by - 9, x + fill + 9, by + 19), fill="white")
        d.text((x, by + 30), _clock(position), font=_font(28), fill=(220, 220, 230))
        end = _clock(duration) if duration else "LIVE"
        d.text((W - 70 - d.textlength(end, font=_font(28)), by + 30), end, font=_font(28), fill=(220, 220, 230))
        d.rounded_rectangle((x, 586, x + 8, 640), 4, fill=ACCENT)
        d.text((x + 24, 584), "RIA MUSIC", font=_font(46, True), fill=(255, 255, 255))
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
        tw = int(d.textlength(tag, font=_font(26, True)))
        bg = _glass(bg, (x, 140, x + tw + 56, 196), 28, 50)
        d = ImageDraw.Draw(bg)
        d.text((x + 26, 148), tag, font=_font(26, True), fill="white")
        t, f = _fit_text(d, title, _font, W - x - 130, 60, min_size=32)
        d.text((x, 225), t, font=f, fill="white")
        by = f"Requested by {_clean(requested_by)}"
        bf = _font(30, False, by)
        while d.textlength(by, font=bf) > W - x - 130 and len(by) > 12:
            by = by[:-2].rstrip() + "…"
        d.text((x, 305), by, font=bf, fill=(255, 255, 255, 215))
        left, right = f"{in_line} in line", f"starts in {str(starts_in).lower()}"
        pf = _font(32, True)
        lw, rw = int(d.textlength(left, font=pf)) + 60, int(d.textlength(right, font=pf)) + 60
        bg = _glass(bg, (x, 390, x + lw, 460), 35, 46)
        bg = _glass(bg, (x + lw + 20, 390, x + lw + 20 + rw, 460), 35, 46)
        d = ImageDraw.Draw(bg)
        d.text((x + 30, 405), left, font=pf, fill="white")
        d.text((x + lw + 50, 405), right, font=pf, fill="white")
        d.text((140, 520), "RIA MUSIC", font=_font(30, True), fill=(255, 255, 255, 235))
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
        d.text((100, 66), "QUEUE", font=_font(46, True), fill="white")
        d.text((300, 82), "RIA MUSIC", font=_font(28, True), fill=(255, 255, 255, 200))
        info = f"{len(upcoming) + 1} song{'s' if upcoming else ''}" + (f"  |  {total_text}" if total_text else "")
        d.text((CW - 100 - d.textlength(info, font=_font(30)), 76), info, font=_font(30), fill=(255, 255, 255, 225))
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
                d.text((147 - d.textlength(tag, font=nf) / 2, y + 36), tag, font=nf, fill="white")
            label = ("NOW PLAYING" if hot else f"UP NEXT #{tag}") + (f"   ·   {dur}" if dur else "")
            d.text((210, y + 14), label, font=_font(22, True), fill=(255, 255, 255, 215))
            rb = _clean(by or "—")
            rf = _font(28, True, rb)
            while d.textlength(rb, font=rf) > 250 and len(rb) > 4:
                rb = rb[:-2].rstrip() + "…"
            sf = _font(20, False)
            d.text((CW - 120 - d.textlength("requested by", font=sf), y + 20), "requested by", font=sf, fill=(255, 255, 255, 170))
            d.text((CW - 120 - d.textlength(rb, font=rf), y + 50), rb, font=rf, fill="white")
            t, f = _fit_text(d, title, _font, CW - 210 - 120 - 290, 34, min_size=24)
            d.text((210, y + 46), t, font=f, fill="white")
            y += 124
        if more:
            tx = f"+{more} more in the queue"
            d.text((CW / 2 - d.textlength(tx, font=_font(30, True)) / 2, CH - 100), tx, font=_font(30, True), fill=(255, 255, 255, 230))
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
        d.text((90, 90), "RIA MUSIC", font=_font(40, True), fill=ACCENT)
        d.text((90, 250), f"{latency_ms} ms", font=_font(170, True), fill="white")
        d.text((96, 450), f"UPTIME {uptime}   |   {status}", font=_font(40), fill=(220, 220, 230))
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
        d.text((124, 180), greeting, font=_font(36, False), fill=(220, 220, 230))
        t, f = _fit_text(d, name, _font, 640, 104)
        d.text((120, 225), t, font=f, fill="white")
        line = line if line is not None else (f"@{username}  ·  {user_id}" if username else f"ID  {user_id}")
        d.text((124, 380), line, font=_font(30, False), fill=(190, 190, 205))
        if chat_title:
            c, cf = _fit_text(d, chat_title, _font, 600, 34, bold=True, min_size=24)
            d.text((124, 560), c, font=cf, fill=ACCENT)
        d.text((124, 610), tagline, font=_font(28, False), fill=(160, 160, 175))
        return _jpeg(bg)
    except Exception:
        log.exception("render_welcome")
        return None


async def render(fn, *args, **kwargs):
    """Rendering is CPU work: keep it off the event loop."""
    return await asyncio.to_thread(fn, *args, **kwargs)
