"""Low-level Pillow rendering primitives, design tokens, and asset/avatar caches.

Follows docs/ui/STYLE_BIBLE.md (v0.6). Must never import models, services, or cogs.
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import threading
from collections import OrderedDict
from collections.abc import Callable
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from core.paths import FONTS_DIR, UI_FRAMES_DIR

logger = logging.getLogger(__name__)

# ==============================================================================
# DESIGN TOKENS (STYLE_BIBLE.md v0.6)
# ==============================================================================

COL_VOID = (9, 11, 16, 255)                # #090B10
COL_BACKING = (13, 17, 26, 255)            # #0D111A
COL_PANEL_BG = (15, 20, 31, 224)           # rgba(15, 20, 31, 224)
COL_MODULE_BG = (23, 30, 46, 235)          # rgba(23, 30, 46, 235)
COL_SUBROW_BG = (19, 25, 39, 228)          # rgba(19, 25, 39, 228)
COL_BORDER = (43, 53, 76, 255)             # #2B354C
COL_BORDER_SOFT = (34, 44, 65, 255)        # #222C41
COL_NEUTRAL_FRAME = (82, 98, 128, 255)     # #526280 (classes stay neutral)
COL_NEUTRAL_INK = (194, 206, 224, 255)     # #C2CEE0
COL_INK = (238, 242, 255, 255)             # #EEF2FF
COL_MUTED = (138, 150, 176, 255)           # #8A96B0
COL_DIM = (86, 98, 122, 255)               # #56627A

# Semantic accents
COL_HP_ICE = (140, 224, 255, 255)          # #8CE0FF (frozen ice-blue, minimal)
COL_EXP_SILVER = (206, 214, 226, 255)      # #CED6E2 (matte neutral silver)
COL_ATK_RED = (240, 82, 82, 255)           # #F05252
COL_ATK_BONUS = (224, 102, 102, 255)       # #E06666
COL_DEF_BLUE = (75, 142, 255, 255)         # #4B8EFF
COL_ESSENCE_TEAL = (45, 212, 191, 255)     # #2DD4BF
COL_EMERALD = (46, 204, 113, 255)          # #2ECC71 ([ALIVE] only)
COL_CRIMSON = (231, 76, 60, 255)           # #E74C3C ([DOWN] only)
COL_ASH = (148, 163, 184, 255)             # #94A3B8 ([DEAD] / 0 HP)
COL_AGENCY_FRAME = (158, 174, 204, 255)    # #9EAECC (unlocked base [PLAYERAGENCY] frame, neutral)
COL_STRUGGLE_CORE = (255, 244, 226, 255)   # #FFF4E2 (warm-white core of [STRUGGLE] bar)
COL_STRUGGLE_EMBER = (242, 166, 108, 255)  # #F2A66C (minimal ember glow of [STRUGGLE])
COL_STRUGGLE_DIM = (92, 74, 62, 255)       # #5C4A3E (dormant [STRUGGLE] conductor trace)

TIER_COLORS = {
    "[TIER-0]": (148, 163, 184, 255),
    "[TIER-1]": (46, 204, 113, 255),
    "[TIER-2]": (56, 189, 248, 255),
    "[TIER-3]": (168, 85, 247, 255),
    "[TIER-4]": (245, 185, 66, 255),
    "[TIER-SUPER]": (56, 189, 248, 255),
    "[TIER-MEGA]": (168, 85, 247, 255),
    "[TIER-GIGA]": (249, 115, 22, 255),
    "[TIER-ULTRA]": (245, 185, 66, 255),
}

RARITY_COLORS = {
    "Common": (148, 163, 184, 255),
    "Uncommon": (46, 204, 113, 255),
    "Rare": (56, 189, 248, 255),
    "Epic": (168, 85, 247, 255),
    "Legendary": (245, 185, 66, 255),
}

# ==============================================================================
# CACHES (FONTS, STATIC ASSETS, LIVE AVATAR LRU BY URL)
# ==============================================================================

_AVATAR_CACHE_MAX = 64
_AVATAR_CACHE: OrderedDict[str, bytes] = OrderedDict()
_AVATAR_LOCK = threading.Lock()


def get_cached_avatar(url: str) -> bytes | None:
    if not url:
        return None
    with _AVATAR_LOCK:
        data = _AVATAR_CACHE.get(url)
        if data is not None:
            _AVATAR_CACHE.move_to_end(url)
        return data


def put_cached_avatar(url: str, data: bytes) -> None:
    if not url or not data:
        return
    with _AVATAR_LOCK:
        _AVATAR_CACHE[url] = data
        _AVATAR_CACHE.move_to_end(url)
        while len(_AVATAR_CACHE) > _AVATAR_CACHE_MAX:
            _AVATAR_CACHE.popitem(last=False)


def clear_avatar_cache() -> None:
    with _AVATAR_LOCK:
        _AVATAR_CACHE.clear()


SECONDARY_PLATE_CACHE_MAX = 4
_PLATE_CACHE: OrderedDict[str, Image.Image] = OrderedDict()
_PLATE_LOCK = threading.Lock()


def get_cached_plate(cache_key: str, builder_fn: Callable[[], Image.Image]) -> Image.Image:
    """Return a fresh .copy() of a cached Pillow plate, thread-safe LRU bounded to SECONDARY_PLATE_CACHE_MAX."""
    with _PLATE_LOCK:
        cached = _PLATE_CACHE.get(cache_key)
        if cached is not None:
            _PLATE_CACHE.move_to_end(cache_key)
            return cached.copy()

    built = builder_fn()
    if not isinstance(built, Image.Image):
        raise TypeError("builder_fn must return a PIL.Image.Image")

    with _PLATE_LOCK:
        existing = _PLATE_CACHE.get(cache_key)
        if existing is not None:
            _PLATE_CACHE.move_to_end(cache_key)
            return existing.copy()
        stored = built.copy()
        _PLATE_CACHE[cache_key] = stored
        _PLATE_CACHE.move_to_end(cache_key)
        while len(_PLATE_CACHE) > SECONDARY_PLATE_CACHE_MAX:
            _PLATE_CACHE.popitem(last=False)
        return stored.copy()


def clear_plate_cache() -> None:
    """Clear all cached secondary Pillow base plates."""
    with _PLATE_LOCK:
        _PLATE_CACHE.clear()


def fmt_num(value: int | float) -> str:
    """Format a numeric stat cleanly without trailing '.0' (e.g. 18.0 -> '18', 18.5 -> '18.5')."""
    rounded = round(float(value), 1)
    if rounded == 0.0:
        return "0"
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.1f}"


def resolve_ui_backdrop_path(name: str = "profile_backdrop") -> str | None:
    """Return the first existing backdrop asset path under UI_FRAMES_DIR, preferring WebP."""
    if not name:
        return None
    direct = os.path.join(UI_FRAMES_DIR, name)
    if os.path.isfile(direct):
        return direct
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(UI_FRAMES_DIR, f"{name}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


def render_webp_bytes(canvas: Image.Image, quality: int = 90, *, method: int = 0) -> bytes:
    """Encode a Pillow canvas as RGB WebP bytes for Discord attachment upload."""
    buf = io.BytesIO()
    rgb = canvas if canvas.mode == "RGB" else canvas.convert("RGB")
    rgb.save(buf, format="WEBP", quality=int(quality), method=int(method))
    return buf.getvalue()


@lru_cache(maxsize=64)
def load_display_font(size_px: int, semibold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    filename = "ChakraPetch-SemiBold.ttf" if semibold else "ChakraPetch-Bold.ttf"
    path = os.path.join(FONTS_DIR, filename)
    try:
        return ImageFont.truetype(path, size_px)
    except OSError:
        logger.warning("Display font missing at %s, falling back to default font", path)
        return ImageFont.load_default()


@lru_cache(maxsize=64)
def load_mono_font(size_px: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    filename = "JetBrainsMono-Bold.ttf" if bold else "JetBrainsMono-Regular.ttf"
    path = os.path.join(FONTS_DIR, filename)
    try:
        return ImageFont.truetype(path, size_px)
    except OSError:
        logger.warning("Mono font missing at %s, falling back to default font", path)
        return ImageFont.load_default()


@lru_cache(maxsize=64)
def load_pixel_font(size_px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = os.path.join(FONTS_DIR, "VT323-Regular.ttf")
    try:
        return ImageFont.truetype(path, size_px)
    except OSError:
        logger.warning("Pixel font missing at %s, falling back to default font", path)
        return ImageFont.load_default()


@lru_cache(maxsize=64)
def load_narrator_italic_font(size_px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = os.path.join(FONTS_DIR, "ChakraPetch-Italic.ttf")
    try:
        return ImageFont.truetype(path, size_px)
    except OSError:
        logger.warning("Narrator italic font missing at %s, falling back to default font", path)
        return ImageFont.load_default()


# Per-loop concurrency limiter protecting container RAM on simultaneous 2x renders
_RENDER_SEMAPHORE: asyncio.Semaphore | None = None
_RENDER_SEMAPHORE_LOOP: asyncio.AbstractEventLoop | None = None


def _get_render_semaphore(limit: int = 2) -> asyncio.Semaphore:
    global _RENDER_SEMAPHORE, _RENDER_SEMAPHORE_LOOP
    loop = asyncio.get_running_loop()
    if _RENDER_SEMAPHORE is None or _RENDER_SEMAPHORE_LOOP is not loop:
        _RENDER_SEMAPHORE = asyncio.Semaphore(limit)
        _RENDER_SEMAPHORE_LOOP = loop
    return _RENDER_SEMAPHORE


async def run_render_job(fn, *args, max_seconds: float = 8.0):
    """Run a CPU/RAM-heavy Pillow render off the event loop with bounded concurrency."""
    async with _get_render_semaphore():
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=max_seconds)


@lru_cache(maxsize=4)
def load_backdrop_rgba(path: str, width: int, height: int) -> Image.Image | None:
    """Return a cached fitted RGBA backdrop (bounded tightly; always .copy() before mutating)."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with Image.open(path) as img:
            return ImageOps.fit(img.convert("RGBA"), (width, height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    except OSError:
        logger.warning("Unable to load backdrop image at %s", path)
        return None


@lru_cache(maxsize=64)
def load_thumb_rgba(
    path: str,
    width: int,
    height: int,
    centering: tuple[float, float] = (0.5, 0.5),
) -> Image.Image | None:
    """Return a cached aspect-ratio-safe RGBA thumbnail/portrait (always .copy() before mutating)."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with Image.open(path) as img:
            return ImageOps.fit(img.convert("RGBA"), (width, height), method=Image.Resampling.LANCZOS, centering=centering)
    except OSError:
        logger.warning("Unable to load thumbnail image at %s", path)
        return None


# ==============================================================================
# DRAWING PRIMITIVES
# ==============================================================================


def with_alpha(color: tuple[int, int, int, int], alpha: int) -> tuple[int, int, int, int]:
    return (color[0], color[1], color[2], max(0, min(255, int(alpha))))


def chamfer_poly(x0: float, y0: float, x1: float, y1: float, bev: float | tuple[float, float, float, float]) -> list[tuple[float, float]]:
    if isinstance(bev, (int, float)):
        tl = tr = br = bl = bev
    else:
        tl, tr, br, bl = bev
    return [
        (x0 + tl, y0),
        (x1 - tr, y0),
        (x1, y0 + tr),
        (x1, y1 - br),
        (x1 - br, y1),
        (x0 + bl, y1),
        (x0, y1 - bl),
        (x0, y0 + tl),
    ]


def draw_patch_glow(
    canvas: Image.Image,
    bbox: tuple[float, float, float, float],
    pad: int,
    blur_radius: float,
    draw_fn,
) -> None:
    """Render a soft glow inside a tight local patch to avoid full-canvas GaussianBlur overhead."""
    cw, ch = canvas.size
    x0 = max(0, int(bbox[0]) - pad)
    y0 = max(0, int(bbox[1]) - pad)
    x1 = min(cw, int(bbox[2]) + pad)
    y1 = min(ch, int(bbox[3]) + pad)
    if x1 <= x0 or y1 <= y0:
        return
    patch = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    pd = ImageDraw.Draw(patch)
    draw_fn(pd, x0, y0)
    patch = patch.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    canvas.alpha_composite(patch, dest=(x0, y0))


def draw_chamfer_panel(
    canvas: Image.Image,
    rect_1x: tuple[float, float, float, float],
    scale: int = 2,
    bev_1x: float | tuple[float, float, float, float] = 12,
    fill=COL_PANEL_BG,
    outline=COL_BORDER,
    outline_w_1x: float = 1.5,
    supersample: int = 1,
) -> None:
    x0, y0, x1, y1 = (v * scale for v in rect_1x)
    lw = max(1, int(round(outline_w_1x * scale)))
    pad = lw + 2
    px0 = max(0, int(x0) - pad)
    py0 = max(0, int(y0) - pad)
    px1 = min(canvas.size[0], int(x1) + pad)
    py1 = min(canvas.size[1], int(y1) + pad)
    pw, ph = px1 - px0, py1 - py0
    if pw <= 0 or ph <= 0:
        return

    if supersample > 1:
        ss = int(supersample)
        eff = scale * ss
        bev_eff = bev_1x * eff if isinstance(bev_1x, (int, float)) else tuple(b * eff for b in bev_1x)
        pts = chamfer_poly((x0 - px0) * ss, (y0 - py0) * ss, (x1 - px0) * ss, (y1 - py0) * ss, bev_eff)
        lw_eff = max(1, int(round(outline_w_1x * eff)))
        overlay = Image.new("RGBA", (pw * ss, ph * ss), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        od.polygon(pts, fill=fill)
        od.polygon(pts, outline=outline, width=lw_eff)
        overlay = overlay.resize((pw, ph), Image.Resampling.LANCZOS)
        canvas.alpha_composite(overlay, dest=(px0, py0))
        return

    bev = bev_1x * scale if isinstance(bev_1x, (int, float)) else tuple(b * scale for b in bev_1x)
    pts = chamfer_poly(x0, y0, x1, y1, bev)
    local_pts = [(px - px0, py - py0) for px, py in pts]

    overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.polygon(local_pts, fill=fill)
    od.polygon(local_pts, outline=outline, width=lw)
    canvas.alpha_composite(overlay, dest=(px0, py0))


def draw_skew_bar(
    canvas: Image.Image,
    x_1x: float,
    y_1x: float,
    w_1x: float,
    h_1x: float,
    ratio: float,
    fill_color: tuple[int, int, int, int],
    scale: int = 2,
    segments: int = 14,
    gap_1x: float = 4.5,
    skew_1x: float = 7.0,
    glow_alpha: int = 55,
    spec_color: tuple[int, int, int, int] = (255, 255, 255, 65),
    supersample: int = 1,
) -> None:
    ratio = max(0.0, min(1.0, ratio))
    x0, y0, tw, th = x_1x * scale, y_1x * scale, w_1x * scale, h_1x * scale
    pad = int(12 * scale)

    px0 = max(0, int(x0) - pad)
    py0 = max(0, int(y0) - pad)
    px1 = min(canvas.size[0], int(x0 + tw) + pad)
    py1 = min(canvas.size[1], int(y0 + th) + pad)
    pw, ph = px1 - px0, py1 - py0
    if pw <= 0 or ph <= 0:
        return

    ss = max(1, int(supersample))
    eff = scale * ss
    bw, bh = pw * ss, ph * ss
    ox = (x0 - px0) * ss
    oy = (y0 - py0) * ss
    tw_s = w_1x * eff
    th_s = h_1x * eff
    gap = gap_1x * eff
    skew = skew_1x * eff

    usable_w = tw_s - skew
    seg_w = (usable_w - gap * (segments - 1)) / segments
    exact_fill = ratio * segments

    has_glow = glow_alpha > 0 and ratio > 0
    trough = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    fill_layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    glow_layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0)) if has_glow else None
    td = ImageDraw.Draw(trough)
    fd = ImageDraw.Draw(fill_layer)
    gd = ImageDraw.Draw(glow_layer) if glow_layer is not None else None

    for i in range(segments):
        sx = ox + i * (seg_w + gap)
        poly = [
            (sx + skew, oy),
            (sx + seg_w + skew, oy),
            (sx + seg_w, oy + th_s),
            (sx, oy + th_s),
        ]
        td.polygon(poly, fill=(24, 32, 48, 235), outline=(44, 58, 82, 220))

        seg_frac = max(0.0, min(1.0, exact_fill - i))
        if seg_frac > 0:
            fw = seg_w * seg_frac
            fpoly = [
                (sx + skew, oy),
                (sx + fw + skew, oy),
                (sx + fw, oy + th_s),
                (sx, oy + th_s),
            ]
            fd.polygon(fpoly, fill=fill_color)
            spec_h = th_s * 0.30
            sp_dx = skew * (1.0 - spec_h / th_s)
            spoly = [
                (sx + skew, oy),
                (sx + fw + skew, oy),
                (sx + fw + sp_dx, oy + spec_h),
                (sx + sp_dx, oy + spec_h),
            ]
            fd.polygon(spoly, fill=spec_color)
            if gd is not None:
                gd.polygon(fpoly, fill=with_alpha(fill_color, glow_alpha))

    if ss > 1:
        if glow_layer is not None:
            trough.alpha_composite(glow_layer.filter(ImageFilter.GaussianBlur(radius=4.5 * eff)))
        trough.alpha_composite(fill_layer)
        patch = trough.resize((pw, ph), Image.Resampling.LANCZOS)
        canvas.alpha_composite(patch, dest=(px0, py0))
    else:
        canvas.alpha_composite(trough, dest=(px0, py0))
        if glow_layer is not None:
            glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=4.5 * scale))
            canvas.alpha_composite(glow_layer, dest=(px0, py0))
        canvas.alpha_composite(fill_layer, dest=(px0, py0))


def draw_icon(draw: ImageDraw.ImageDraw, kind: str, cx: float, cy: float, size_1x: float, color, scale: int = 2) -> None:
    r = (size_1x * scale) / 2.0
    lw = max(1, int(round(1.5 * scale)))

    if kind == "sword":
        draw.polygon(
            [
                (cx + r * 0.80, cy - r * 0.80),
                (cx + r * 0.42, cy - r * 0.72),
                (cx - r * 0.28, cy + r * 0.02),
                (cx - r * 0.02, cy + r * 0.28),
                (cx + r * 0.72, cy - r * 0.42),
            ],
            fill=color,
        )
        draw.line([(cx - r * 0.46, cy - r * 0.08), (cx + r * 0.08, cy + r * 0.46)], fill=color, width=int(2.2 * scale))
        draw.line([(cx - r * 0.24, cy + r * 0.24), (cx - r * 0.68, cy + r * 0.68)], fill=color, width=int(2.1 * scale))
        draw.ellipse([cx - r * 0.80, cy + r * 0.56, cx - r * 0.56, cy + r * 0.80], fill=color)

    elif kind == "shield":
        pts = [
            (cx, cy - r * 0.80),
            (cx + r * 0.68, cy - r * 0.50),
            (cx + r * 0.58, cy + r * 0.22),
            (cx, cy + r * 0.82),
            (cx - r * 0.58, cy + r * 0.22),
            (cx - r * 0.68, cy - r * 0.50),
        ]
        draw.polygon(pts, fill=with_alpha(color, 185), outline=color, width=lw)
        draw.line([(cx, cy - r * 0.52), (cx, cy + r * 0.52)], fill=(15, 20, 31, 220), width=max(1, int(1.2 * scale)))

    elif kind == "helmet":
        pts = [
            (cx, cy - r * 0.80),
            (cx + r * 0.56, cy - r * 0.52),
            (cx + r * 0.68, cy + r * 0.16),
            (cx + r * 0.42, cy + r * 0.72),
            (cx + r * 0.16, cy + r * 0.72),
            (cx + r * 0.16, cy + r * 0.20),
            (cx + r * 0.34, cy + r * 0.08),
            (cx + r * 0.34, cy - r * 0.08),
            (cx - r * 0.34, cy - r * 0.08),
            (cx - r * 0.34, cy + r * 0.08),
            (cx - r * 0.16, cy + r * 0.20),
            (cx - r * 0.16, cy + r * 0.72),
            (cx - r * 0.42, cy + r * 0.72),
            (cx - r * 0.68, cy + r * 0.16),
            (cx - r * 0.56, cy - r * 0.52),
        ]
        draw.polygon(pts, fill=color)

    elif kind == "chestplate":
        pts = [
            (cx - r * 0.34, cy - r * 0.74),
            (cx - r * 0.16, cy - r * 0.46),
            (cx + r * 0.16, cy - r * 0.46),
            (cx + r * 0.34, cy - r * 0.74),
            (cx + r * 0.78, cy - r * 0.46),
            (cx + r * 0.78, cy - r * 0.08),
            (cx + r * 0.52, cy + r * 0.04),
            (cx + r * 0.46, cy + r * 0.76),
            (cx - r * 0.46, cy + r * 0.76),
            (cx - r * 0.52, cy + r * 0.04),
            (cx - r * 0.78, cy - r * 0.08),
            (cx - r * 0.78, cy - r * 0.46),
        ]
        draw.polygon(pts, fill=color)

    elif kind == "gauntlet":
        pts = [
            (cx - r * 0.46, cy + r * 0.72),
            (cx + r * 0.30, cy + r * 0.72),
            (cx + r * 0.58, cy + r * 0.04),
            (cx + r * 0.46, cy - r * 0.52),
            (cx + r * 0.24, cy - r * 0.62),
            (cx + r * 0.08, cy - r * 0.18),
            (cx + r * 0.02, cy - r * 0.74),
            (cx - r * 0.18, cy - r * 0.74),
            (cx - r * 0.24, cy - r * 0.24),
            (cx - r * 0.44, cy - r * 0.62),
            (cx - r * 0.60, cy - r * 0.44),
            (cx - r * 0.46, cy + r * 0.20),
        ]
        draw.polygon(pts, fill=color)

    elif kind == "leggings":
        pts = [
            (cx - r * 0.54, cy - r * 0.74),
            (cx + r * 0.54, cy - r * 0.74),
            (cx + r * 0.56, cy + r * 0.76),
            (cx + r * 0.16, cy + r * 0.76),
            (cx + r * 0.06, cy - r * 0.10),
            (cx - r * 0.06, cy - r * 0.10),
            (cx - r * 0.16, cy + r * 0.76),
            (cx - r * 0.56, cy + r * 0.76),
        ]
        draw.polygon(pts, fill=color)

    elif kind == "boots":
        pts = [
            (cx - r * 0.42, cy - r * 0.74),
            (cx + r * 0.12, cy - r * 0.74),
            (cx + r * 0.16, cy + r * 0.12),
            (cx + r * 0.72, cy + r * 0.34),
            (cx + r * 0.74, cy + r * 0.74),
            (cx - r * 0.48, cy + r * 0.74),
            (cx - r * 0.48, cy + r * 0.18),
        ]
        draw.polygon(pts, fill=color)

    elif kind == "crosshair":
        rr = r * 0.62
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=color, width=lw)
        draw.line([(cx - r * 0.90, cy), (cx - r * 0.34, cy)], fill=color, width=lw)
        draw.line([(cx + r * 0.34, cy), (cx + r * 0.90, cy)], fill=color, width=lw)
        draw.line([(cx, cy - r * 0.90), (cx, cy - r * 0.34)], fill=color, width=lw)
        draw.line([(cx, cy + r * 0.34), (cx, cy + r * 0.90)], fill=color, width=lw)
        dot = r * 0.14
        draw.ellipse([cx - dot, cy - dot, cx + dot, cy + dot], fill=color)

    elif kind == "diamond":
        pts = [
            (cx, cy - r * 0.88),
            (cx + r * 0.56, cy - r * 0.10),
            (cx, cy + r * 0.88),
            (cx - r * 0.56, cy - r * 0.10),
        ]
        draw.polygon(pts, fill=color)
        facet = [
            (cx, cy - r * 0.88),
            (cx + r * 0.56, cy - r * 0.10),
            (cx, cy + r * 0.06),
        ]
        draw.polygon(facet, fill=(255, 255, 255, 85))


def clean_item_name(raw: str | None) -> str:
    if not raw:
        return "[EMPTY]"
    return raw.strip("[]").replace("_", " ").upper()


def fit_text(draw: ImageDraw.ImageDraw, text: str, max_width_px: float, font_loader, start_size: int, min_size: int = 11):
    for sz in range(start_size, min_size - 1, -1):
        font = font_loader(sz)
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width_px:
            return font, text
    font = font_loader(min_size)
    ell = "…"
    trimmed = text
    while trimmed:
        candidate = trimmed + ell
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width_px:
            return font, candidate
        trimmed = trimmed[:-1]
    return font, ell


def draw_text_vc(draw: ImageDraw.ImageDraw, x: float, cy: float, text: str, font, fill, anchor: str = "lm") -> None:
    draw.text((x, cy), text, font=font, fill=fill, anchor=anchor)


# ==============================================================================
# CACHED 2x-ANTIALIASED SPRITE & MASK HELPERS (TINY FOOTPRINT, NEVER MUTATE)
# ==============================================================================


@lru_cache(maxsize=16)
def get_chamfer_mask(width: int, height: int, bev: float, supersample: int = 2) -> Image.Image:
    """Return a cached anti-aliased L-mode chamfer mask (never mutate)."""
    ss = max(1, int(supersample))
    mask = Image.new("L", (width * ss, height * ss), 0)
    ImageDraw.Draw(mask).polygon(chamfer_poly(0, 0, width * ss - 1, height * ss - 1, bev * ss), fill=255)
    return mask.resize((width, height), Image.Resampling.LANCZOS) if ss > 1 else mask


@lru_cache(maxsize=16)
def get_chamfer_rim_overlay(
    width: int,
    height: int,
    bev: float,
    outline: tuple[int, int, int, int],
    outline_w: float = 2.0,
    glow_color: tuple[int, int, int, int] | None = None,
    glow_blur: float = 0.0,
    glow_width: float = 4.0,
    pad: int = 12,
    supersample: int = 2,
) -> Image.Image:
    """Return a cached anti-aliased chamfer border + optional glow overlay (never mutate)."""
    ss = max(1, int(supersample))
    ow, oh = width + 2 * pad, height + 2 * pad
    overlay = Image.new("RGBA", (ow * ss, oh * ss), (0, 0, 0, 0))
    poly = chamfer_poly(pad * ss, pad * ss, (pad + width) * ss, (pad + height) * ss, bev * ss)
    if glow_color is not None and glow_blur > 0:
        glow = Image.new("RGBA", (ow * ss, oh * ss), (0, 0, 0, 0))
        ImageDraw.Draw(glow).polygon(poly, outline=glow_color, width=max(1, int(round(glow_width * ss))))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=glow_blur * ss))
        overlay.alpha_composite(glow)
    ImageDraw.Draw(overlay).polygon(poly, outline=outline, width=max(1, int(round(outline_w * ss))))
    return overlay.resize((ow, oh), Image.Resampling.LANCZOS) if ss > 1 else overlay


@lru_cache(maxsize=128)
def get_icon_sprite(kind: str, size_1x: int, color: tuple[int, int, int, int], supersample: int = 2) -> Image.Image:
    """Return a cached anti-aliased RGBA icon sprite (never mutate)."""
    ss = max(1, int(supersample))
    side = int(size_1x) + 6
    side += side % 2
    img = Image.new("RGBA", (side * ss, side * ss), (0, 0, 0, 0))
    draw_icon(ImageDraw.Draw(img), kind, side * ss / 2.0, side * ss / 2.0, size_1x, color, scale=ss)
    return img.resize((side, side), Image.Resampling.LANCZOS) if ss > 1 else img


@lru_cache(maxsize=16)
def get_glow_dot_sprite(
    radius_1x: float,
    color: tuple[int, int, int, int],
    glow_radius_1x: float = 11.0,
    glow_alpha: int = 135,
    blur_1x: float = 4.0,
    pad_1x: int = 14,
    supersample: int = 2,
) -> Image.Image:
    """Return a cached anti-aliased glowing status dot sprite (never mutate)."""
    ss = max(1, int(supersample))
    side = int(math.ceil(max(radius_1x, glow_radius_1x) * 2)) + pad_1x * 2
    side += side % 2
    c = (side * ss) / 2.0
    img = Image.new("RGBA", (side * ss, side * ss), (0, 0, 0, 0))
    if glow_alpha > 0 and blur_1x > 0:
        gr = glow_radius_1x * ss
        ImageDraw.Draw(img).ellipse([c - gr, c - gr, c + gr, c + gr], fill=with_alpha(color, glow_alpha))
        img = img.filter(ImageFilter.GaussianBlur(radius=blur_1x * ss))
    r = radius_1x * ss
    ImageDraw.Draw(img).ellipse([c - r, c - r, c + r, c + r], fill=color)
    return img.resize((side, side), Image.Resampling.LANCZOS) if ss > 1 else img


@lru_cache(maxsize=16)
def get_tier_pip_sprite(color: tuple[int, int, int, int], equipped: bool, supersample: int = 2) -> Image.Image:
    """Return a cached anti-aliased equipment tier pip sprite (never mutate)."""
    ss = max(1, int(supersample))
    side = 22
    c = side * ss / 2.0
    img = Image.new("RGBA", (side * ss, side * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if equipped:
        r_out = 7.5 * ss
        r_in = 4.0 * ss
        d.ellipse([c - r_out, c - r_out, c + r_out, c + r_out], outline=with_alpha(color, 140), width=max(1, int(1.2 * ss)))
        d.ellipse([c - r_in, c - r_in, c + r_in, c + r_in], fill=color)
    else:
        r_emp = 4.5 * ss
        d.ellipse([c - r_emp, c - r_emp, c + r_emp, c + r_emp], outline=color, width=max(1, int(1.2 * ss)))
    return img.resize((side, side), Image.Resampling.LANCZOS) if ss > 1 else img
