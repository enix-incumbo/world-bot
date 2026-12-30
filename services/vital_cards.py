"""Pillow renderers and Section 0 fallback text builders for Tier 1A vital cards.

Cards: [DOWN], [RESURGENCE], [DEAD] (1200x500 .webp) and [HEART OF THE WORLD] (1200x400 .webp).
Design reference: docs/ui/TIER1_VITAL_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Must never import discord, models, or cogs.
"""
from __future__ import annotations

import logging
import os

from PIL import Image, ImageDraw, ImageOps

from core.ui_render import (
    COL_ASH,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_CRIMSON,
    COL_EMERALD,
    COL_HP_ICE,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_FRAME,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_STRUGGLE_EMBER,
    COL_VOID,
    draw_chamfer_panel,
    draw_skew_bar,
    draw_text_vc,
    fit_text,
    fmt_num,
    get_cached_plate,
    get_glow_dot_sprite,
    load_display_font,
    load_mono_font,
    load_narrator_italic_font,
    render_webp_bytes,
    resolve_ui_backdrop_path,
    with_alpha,
)

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS & FILENAMES
# ==============================================================================

VITAL_CARD_W, VITAL_CARD_H = 1200, 500
HEART_CARD_W, HEART_CARD_H = 1200, 400

DOWN_CARD_FILENAME = "down.webp"
RESURGENCE_CARD_FILENAME = "resurgence.webp"
DEAD_CARD_FILENAME = "dead.webp"
HEART_CARD_FILENAME = "heart.webp"


# ==============================================================================
# HELPERS & SHARED LRU BASE PLATES
# ==============================================================================


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


def _fmt_thousands(value: int | float) -> str:
    rounded = round(float(value), 1)
    if rounded == 0.0:
        return "0"
    if rounded.is_integer():
        return f"{int(rounded):,}"
    return f"{rounded:,.1f}"


def _clean_nick(nickname: str | None) -> str:
    raw = str(nickname or "").strip()
    return raw.upper() if raw else "UNKNOWN"


def _fmt_resurgence_hp(hp_current: float | int) -> str:
    val = float(hp_current)
    if abs(val - 1.0) < 1e-6:
        return "1.0"
    return fmt_num(val)


def _heart_state(hp_current: float | int, hp_max: float | int) -> tuple[float, tuple[int, int, int, int], tuple[int, int, int, int], str, str]:
    hp_max_f = max(1.0, float(hp_max))
    hp_cur_f = max(0.0, float(hp_current))
    ratio = max(0.0, min(1.0, hp_cur_f / hp_max_f))
    if ratio <= 0.0:
        return ratio, COL_ASH, COL_ASH, "[COLLAPSED]", "The pulse has stopped."
    if ratio <= 0.30:
        return ratio, COL_CRIMSON, COL_CRIMSON, "[CRITICAL]", "The core is fracturing. Reality trembles."
    return ratio, COL_HP_ICE, COL_NEUTRAL_FRAME, "[STABLE]", "The vital core beats at a steady rhythm."


def _get_vital_plate(width: int, height: int, cache_prefix: str) -> Image.Image:
    backdrop_path = resolve_ui_backdrop_path("profile_backdrop")
    key = f"{cache_prefix}:{backdrop_path or 'void'}"

    def _build() -> Image.Image:
        canvas: Image.Image | None = None
        if backdrop_path and os.path.isfile(backdrop_path):
            try:
                with Image.open(backdrop_path) as img:
                    canvas = ImageOps.fit(
                        img.convert("RGBA"),
                        (width, height),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
            except OSError:
                logger.warning("Unable to load vital card backdrop at %s", backdrop_path)
        if canvas is None:
            canvas = Image.new("RGBA", (width, height), COL_VOID)

        canvas.alpha_composite(Image.new("RGBA", (width, height), (6, 8, 12, 118)))
        draw_chamfer_panel(
            canvas,
            (36, 28, width - 36, height - 28),
            scale=1,
            supersample=2,
            bev_1x=(0, 16, 0, 14),
            fill=COL_PANEL_BG,
            outline=COL_BORDER,
            outline_w_1x=1.5,
        )
        return canvas

    return get_cached_plate(key, _build)


def _draw_status_pill(
    canvas: Image.Image,
    x1: float,
    cy: float,
    text: str,
    color: tuple[int, int, int, int],
    *,
    width: float = 132.0,
    height: float = 34.0,
) -> float:
    x0 = x1 - width
    y0 = cy - height / 2.0
    y1 = cy + height / 2.0
    draw_chamfer_panel(
        canvas,
        (x0, y0, x1, y1),
        scale=1,
        supersample=2,
        bev_1x=6,
        fill=COL_MODULE_BG,
        outline=with_alpha(color, 210),
        outline_w_1x=1.3,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, (x0 + x1) / 2.0, cy, text, load_mono_font(13, bold=True), color, anchor="mm")
    return x0


# ==============================================================================
# CARD RENDERERS (1200x500 / 1200x400 WEBP)
# ==============================================================================


def render_down_card(nickname: str, clicks: int, req_clicks: int) -> bytes:
    """Render the [DOWN] willpower card (1200x500 WebP)."""
    canvas = _get_vital_plate(VITAL_CARD_W, VITAL_CARD_H, "vital_500")
    req = max(1, int(req_clicks))
    cur = max(0, min(req, int(clicks)))
    ratio = cur / req

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([36, 48, 42, 452], fill=COL_CRIMSON)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.0, COL_CRIMSON, glow_radius_1x=11.0, glow_alpha=135, blur_1x=4.0, pad_1x=14),
        78,
        72,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 72, "[DOWN]", load_mono_font(16, bold=True), COL_CRIMSON, anchor="lm")

    nick_font, nick_txt = fit_text(draw, _clean_nick(nickname), 640, lambda sz: load_mono_font(sz, bold=True), 16, 12)
    draw_text_vc(draw, 1132, 72, nick_txt, nick_font, COL_NEUTRAL_INK, anchor="rm")
    draw.line([(68, 106), (1132, 106)], fill=COL_BORDER_SOFT, width=1)

    hero_font, hero_txt = fit_text(
        draw,
        "DON'T GIVE UP JUST NOW.",
        1040,
        lambda sz: load_display_font(sz, semibold=False),
        44,
        24,
    )
    draw_text_vc(draw, 68, 176, hero_txt, hero_font, COL_INK, anchor="lm")
    draw_text_vc(
        draw,
        68,
        230,
        "Your vessel collapsed. Refuse the end or abandon this reality.",
        load_narrator_italic_font(20),
        COL_MUTED,
        anchor="lm",
    )

    draw_chamfer_panel(
        canvas,
        (68, 284, 1132, 434),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 316, "[STRUGGLE]", load_mono_font(15, bold=True), COL_CRIMSON, anchor="lm")
    draw_text_vc(draw, 1106, 316, f"{cur} / {req}", load_mono_font(16, bold=True), COL_INK, anchor="rm")

    draw_skew_bar(
        canvas,
        94,
        348,
        1012,
        46,
        ratio,
        COL_CRIMSON,
        scale=1,
        supersample=2,
        segments=max(3, min(12, req * 3)),
        gap_1x=5.0,
        skew_1x=9.0,
        glow_alpha=65 if ratio > 0 else 0,
    )
    return render_webp_bytes(canvas, quality=90)


def render_resurgence_card(
    nickname: str,
    hp_max: float | int,
    *,
    burning: bool = False,
    hp_current: float | int = 1.0,
) -> bytes:
    """Render the [RESURGENCE] recovery card (1200x500 WebP)."""
    canvas = _get_vital_plate(VITAL_CARD_W, VITAL_CARD_H, "vital_500")
    hp_max_f = max(1.0, float(hp_max))
    hp_cur_f = max(0.0, float(hp_current))
    ratio = max(0.0, min(1.0, hp_cur_f / hp_max_f))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([36, 48, 42, 452], fill=COL_EMERALD)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.0, COL_EMERALD, glow_radius_1x=11.0, glow_alpha=135, blur_1x=4.0, pad_1x=14),
        78,
        72,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 72, "[RESURGENCE]", load_mono_font(16, bold=True), COL_EMERALD, anchor="lm")
    _draw_status_pill(canvas, 1132, 72, "[ALIVE]", COL_EMERALD, width=116.0, height=34.0)

    draw = ImageDraw.Draw(canvas)
    draw.line([(68, 106), (1132, 106)], fill=COL_BORDER_SOFT, width=1)

    nick_font, nick_txt = fit_text(
        draw,
        _clean_nick(nickname),
        1040,
        lambda sz: load_display_font(sz, semibold=False),
        40,
        20,
    )
    draw_text_vc(draw, 68, 166, nick_txt, nick_font, COL_INK, anchor="lm")
    draw_text_vc(draw, 68, 214, "Refused the end.", load_narrator_italic_font(21), COL_NEUTRAL_INK, anchor="lm")

    draw_chamfer_panel(
        canvas,
        (68, 256, 1132, 386),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 288, "[HP]", load_mono_font(15, bold=True), COL_HP_ICE, anchor="lm")
    hp_txt = f"{_fmt_resurgence_hp(hp_cur_f)} / {fmt_num(hp_max_f)} HP"
    draw_text_vc(draw, 1106, 288, hp_txt, load_display_font(22, semibold=False), COL_HP_ICE, anchor="rm")

    draw_skew_bar(
        canvas,
        94,
        318,
        1012,
        36,
        ratio,
        COL_HP_ICE,
        scale=1,
        supersample=2,
        segments=16,
        gap_1x=5.0,
        skew_1x=8.0,
        glow_alpha=45 if ratio > 0 else 0,
    )

    if burning:
        _paste_centered(
            canvas,
            get_glow_dot_sprite(5.0, COL_STRUGGLE_EMBER, glow_radius_1x=10.0, glow_alpha=130, blur_1x=4.0, pad_1x=12),
            78,
            428,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 96, 428, "Burning...", load_narrator_italic_font(22), COL_STRUGGLE_EMBER, anchor="lm")

    return render_webp_bytes(canvas, quality=90)


def render_dead_card(nickname: str, *, confiscated: bool = False) -> bytes:
    """Render the [DEAD] permadeath card (1200x500 WebP)."""
    canvas = _get_vital_plate(VITAL_CARD_W, VITAL_CARD_H, "vital_500")
    canvas.alpha_composite(Image.new("RGBA", (VITAL_CARD_W, VITAL_CARD_H), (8, 10, 14, 72)))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([36, 48, 42, 452], fill=COL_ASH)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.5, COL_ASH, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=10),
        78,
        72,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 72, "[DEAD]", load_mono_font(16, bold=True), COL_ASH, anchor="lm")

    nick_font, nick_txt = fit_text(draw, _clean_nick(nickname), 640, lambda sz: load_mono_font(sz, bold=True), 16, 12)
    draw_text_vc(draw, 1132, 72, nick_txt, nick_font, COL_ASH, anchor="rm")
    draw.line([(68, 106), (1132, 106)], fill=COL_BORDER_SOFT, width=1)

    hero_font, hero_txt = fit_text(
        draw,
        "CONNECTION SEVERED",
        1040,
        lambda sz: load_display_font(sz, semibold=False),
        44,
        24,
    )
    draw_text_vc(draw, 68, 172, hero_txt, hero_font, COL_ASH, anchor="lm")
    draw_text_vc(
        draw,
        68,
        226,
        "You chose to surrender. Access to this World has ended.",
        load_narrator_italic_font(20),
        COL_MUTED,
        anchor="lm",
    )

    draw_chamfer_panel(
        canvas,
        (68, 266, 1132, 374),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 294, "[HP]", load_mono_font(14, bold=True), COL_ASH, anchor="lm")
    draw_text_vc(draw, 1106, 294, "0 HP", load_mono_font(15, bold=True), COL_ASH, anchor="rm")

    draw_skew_bar(
        canvas,
        94,
        320,
        1012,
        28,
        0.0,
        COL_ASH,
        scale=1,
        supersample=2,
        segments=16,
        gap_1x=5.0,
        skew_1x=8.0,
        glow_alpha=0,
        spec_color=(255, 255, 255, 0),
    )

    if confiscated:
        draw_chamfer_panel(
            canvas,
            (68, 396, 1132, 446),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=with_alpha(COL_ASH, 180),
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 94, 421, "[PLAYERAGENCY] confiscated.", load_mono_font(16, bold=True), COL_NEUTRAL_INK, anchor="lm")

    return render_webp_bytes(canvas, quality=90)


def render_heart_card(
    hp_current: float | int,
    hp_max: float | int,
    world_name: str | None = None,
) -> bytes:
    """Render the #heart [HEART OF THE WORLD] banner card (1200x400 WebP)."""
    canvas = _get_vital_plate(HEART_CARD_W, HEART_CARD_H, "vital_heart_400")
    hp_max_f = max(1.0, float(hp_max))
    hp_cur_f = max(0.0, float(hp_current))
    ratio, bar_col, accent_col, state_tag, subtitle = _heart_state(hp_cur_f, hp_max_f)

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([36, 44, 42, 356], fill=accent_col)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.0, bar_col, glow_radius_1x=11.0, glow_alpha=120 if ratio > 0 else 0, blur_1x=4.0, pad_1x=14),
        78,
        72,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 100, 72, "[HEART OF THE WORLD]", load_display_font(28, semibold=False), COL_INK, anchor="lm")

    pill_x0 = _draw_status_pill(canvas, 1132, 72, state_tag, bar_col, width=148.0, height=34.0)
    draw = ImageDraw.Draw(canvas)
    if world_name and str(world_name).strip():
        max_w = max(120.0, pill_x0 - 540.0)
        w_font, w_txt = fit_text(draw, str(world_name).strip().upper(), max_w, lambda sz: load_mono_font(sz, bold=False), 14, 11)
        draw_text_vc(draw, pill_x0 - 18, 72, w_txt, w_font, COL_MUTED, anchor="rm")

    draw.line([(68, 112), (1132, 112)], fill=COL_BORDER_SOFT, width=1)
    draw_text_vc(draw, 68, 152, subtitle, load_narrator_italic_font(20), COL_NEUTRAL_INK, anchor="lm")

    draw_chamfer_panel(
        canvas,
        (68, 194, 1132, 340),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 228, "[HP]", load_mono_font(16, bold=True), bar_col, anchor="lm")
    hp_txt = f"{_fmt_thousands(hp_cur_f)} / {_fmt_thousands(hp_max_f)} HP"
    hp_font, hp_fit = fit_text(draw, hp_txt, 620, lambda sz: load_display_font(sz, semibold=False), 24, 16)
    draw_text_vc(draw, 1106, 228, hp_fit, hp_font, COL_INK, anchor="rm")

    draw_skew_bar(
        canvas,
        94,
        264,
        1012,
        44,
        ratio,
        bar_col,
        scale=1,
        supersample=2,
        segments=20,
        gap_1x=5.0,
        skew_1x=10.0,
        glow_alpha=60 if ratio > 0 else 0,
    )
    return render_webp_bytes(canvas, quality=90)


# ==============================================================================
# SECTION 0 FALLBACK TEXT BUILDERS (ZERO EMOJI, ZERO SYS.LOG)
# ==============================================================================


def build_down_fallback_text(nickname: str, clicks: int, req_clicks: int) -> str:
    req = max(1, int(req_clicks))
    cur = max(0, min(req, int(clicks)))
    filled = int(round((cur / req) * 9))
    bar = "▓" * filled + "░" * (9 - filled)
    return (
        f"**[DOWN]** — {_clean_nick(nickname)}\n"
        "**DON'T GIVE UP JUST NOW.**\n"
        f"`[STRUGGLE]` `{bar}` `{cur} / {req}`"
    )


def build_resurgence_fallback_text(
    nickname: str,
    hp_max: float | int,
    *,
    burning: bool = False,
    hp_current: float | int = 1.0,
) -> str:
    hp_max_f = max(1.0, float(hp_max))
    lines = [
        f"**[RESURGENCE]** — `[ALIVE]` {_clean_nick(nickname)}",
        f"`[HP]` `{_fmt_resurgence_hp(hp_current)} / {fmt_num(hp_max_f)} HP`",
    ]
    if burning:
        lines.append("*Burning...*")
    return "\n".join(lines)


def build_dead_fallback_text(nickname: str, *, confiscated: bool = False) -> str:
    lines = [
        f"**[DEAD]** — {_clean_nick(nickname)}",
        "**CONNECTION SEVERED**",
        "`[HP]` `0 HP`",
    ]
    if confiscated:
        lines.append("[PLAYERAGENCY] confiscated.")
    return "\n".join(lines)


def build_heart_fallback_text(
    hp_current: float | int,
    hp_max: float | int,
    world_name: str | None = None,
) -> str:
    hp_max_f = max(1.0, float(hp_max))
    hp_cur_f = max(0.0, float(hp_current))
    _ratio, _bar_col, _accent_col, state_tag, subtitle = _heart_state(hp_cur_f, hp_max_f)
    header = f"**[HEART OF THE WORLD]** — `{state_tag}`"
    if world_name and str(world_name).strip():
        header += f" ({str(world_name).strip()})"
    return (
        f"{header}\n"
        f"*{subtitle}*\n"
        f"`[HP]` `{_fmt_thousands(hp_cur_f)} / {_fmt_thousands(hp_max_f)} HP`"
    )
