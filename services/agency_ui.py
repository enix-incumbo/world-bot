"""[PLAYERAGENCY] perceptual menu UI (Pillow + Components V2) and Narrator C2 awakening wrapper.

Design reference: docs/ui/PLAYERAGENCY_UI_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Zero numeric [STRUGGLE] values, costs, or percentages may ever appear on cards, buttons, or fallback text.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
from functools import lru_cache
from typing import Literal

import discord
from PIL import Image, ImageDraw, ImageOps

from core.paths import UI_FRAMES_DIR
from core.ui_render import (
    COL_AGENCY_FRAME,
    COL_ATK_RED,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_DEF_BLUE,
    COL_DIM,
    COL_HP_ICE,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_STRUGGLE_CORE,
    COL_STRUGGLE_DIM,
    COL_STRUGGLE_EMBER,
    COL_VOID,
    draw_chamfer_panel,
    draw_icon,
    draw_patch_glow,
    draw_skew_bar,
    draw_text_vc,
    fit_text,
    get_glow_dot_sprite,
    get_icon_sprite,
    load_display_font,
    load_mono_font,
    run_render_job,
    with_alpha,
)
from models.player import Player
from services.agency import (
    apply_permanent_stat_boost,
    apply_stat_respec,
    get_agency_view_state,
    set_manual_focus,
    toggle_agency_mode,
)
from services.npc_dialogue import DialogueBeat, render_npc_dialogue_card

logger = logging.getLogger(__name__)

# ==============================================================================
# FROZEN CONSTANTS & NARRATOR C2 TEXT (WORKER 4 SIGN-OFF)
# ==============================================================================

AGENCY_CARD_W, AGENCY_CARD_H = 1200, 675
AGENCY_CARD_FILENAME = "playeragency.webp"
AWAKENING_FILENAME = "awakening.webp"
_SCALE = 2
_CW, _CH = AGENCY_CARD_W * _SCALE, AGENCY_CARD_H * _SCALE
_ACCENT_COLOR = 0x526280

AWAKENING_TEXT_LEVEL_2 = (
    "Something beneath the shell ignites. The lock breaks — {nickname} can feel [PLAYERAGENCY] answering."
)
AWAKENING_TEXT_FORCED_DOWN = (
    "{nickname} refused to stop without a conductor. The vessel cracks open anyway — [PLAYERAGENCY] awakens."
)

_FOCUS_COLORS = {
    "ATK": COL_ATK_RED,
    "DEF": COL_DEF_BLUE,
    "HP": COL_HP_ICE,
}
_VALID_STATS = ("ATK", "DEF", "HP")
_RESPEC_BACK_VALUE = "__BACK__"
_ACTION_SELECT_PLACEHOLDER = "[PLAYERAGENCY] — SELECT ACTION"
_RESPEC_SELECT_PLACEHOLDER = "[RESPEC]"
_MSG_NOT_ENOUGH_STRUGGLE = "Not enough [STRUGGLE]."
_MSG_NO_RESPEC_STATS = "No allocatable stats to [RESPEC]."
_MSG_NOT_ALIVE = "Vessel must be [ALIVE] to act."


def _fmt_num(value: float) -> str:
    return str(int(round(value))) if float(value).is_integer() else f"{round(float(value), 1)}"


def _lerp_color(
    c0: tuple[int, int, int, int],
    c1: tuple[int, int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    k = max(0.0, min(1.0, float(t)))
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * k)),
        int(round(c0[1] + (c1[1] - c0[1]) * k)),
        int(round(c0[2] + (c1[2] - c0[2]) * k)),
        255,
    )


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


def _resolve_agency_backdrop_path(name: str = "profile_backdrop") -> str | None:
    if not name:
        return None
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(UI_FRAMES_DIR, f"{name}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


# ==============================================================================
# CONTRATTO B — NARRATOR C2 AWAKENING CLIMAX
# ==============================================================================


class AwakeningClimaxView(discord.ui.LayoutView):
    """Single-beat Components V2 wrapper for the [PLAYERAGENCY] awakening card (no NEXT button)."""

    def __init__(
        self,
        nickname: str,
        filename: str = AWAKENING_FILENAME,
        *,
        fallback_text: str | None = None,
    ):
        super().__init__(timeout=60)
        if fallback_text is not None:
            child: discord.ui.Item = discord.ui.TextDisplay(f"*{fallback_text}*")
        else:
            child = discord.ui.MediaGallery(
                discord.MediaGalleryItem(
                    f"attachment://{filename}",
                    description=f"[PLAYERAGENCY] awakening for {nickname}",
                )
            )
        self.add_item(discord.ui.Container(child, accent_color=_ACCENT_COLOR))


async def send_awakening_climax(
    sendable,
    trigger: Literal["level_2", "forced_down"],
    nickname: str,
    *,
    ephemeral: bool = True,
) -> None:
    """Render the Narrator C2 awakening card (1200x500 .webp) via run_render_job and send in LayoutView V2.

    Isolates the try/except to the Pillow render only with a V2 TextDisplay fallback.
    Never raises unhandled exceptions back to the caller.
    """
    if sendable is None:
        return

    template = AWAKENING_TEXT_FORCED_DOWN if trigger == "forced_down" else AWAKENING_TEXT_LEVEL_2
    text = template.format(nickname=nickname)
    beat = DialogueBeat(
        speaker="",
        text=text,
        portrait=None,
        highlight_terms=(nickname,) if nickname else (),
    )

    try:
        card_bytes = await run_render_job(render_npc_dialogue_card, beat, False, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering [PLAYERAGENCY] awakening card (%s) for %s", trigger, nickname)
        card_bytes = None

    view = AwakeningClimaxView(
        nickname,
        filename=AWAKENING_FILENAME,
        fallback_text=None if card_bytes is not None else text,
    )
    kwargs: dict = {"view": view}
    if card_bytes is not None:
        kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=AWAKENING_FILENAME)
    if not isinstance(sendable, discord.abc.Messageable):
        kwargs["ephemeral"] = ephemeral

    try:
        await sendable.send(**kwargs)
    except Exception:
        logger.exception("Error sending [PLAYERAGENCY] awakening card (%s) for %s", trigger, nickname)


# ==============================================================================
# PERCEPTUAL [PLAYERAGENCY] MENU RENDERER (1200x675 WEBP, ZERO [STRUGGLE] DIGITS)
# ==============================================================================


@lru_cache(maxsize=2)
def _get_agency_base_plate(backdrop_path: str | None) -> Image.Image:
    """Pre-bake the static 1200x675 RGBA [PLAYERAGENCY] plate (~3.2 MB cached)."""
    s = _SCALE
    canvas: Image.Image | None = None
    if backdrop_path and os.path.isfile(backdrop_path):
        try:
            with Image.open(backdrop_path) as img:
                canvas = ImageOps.fit(
                    img.convert("RGBA"),
                    (_CW, _CH),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
        except OSError:
            logger.warning("Unable to load agency backdrop at %s", backdrop_path)
    if canvas is None:
        canvas = Image.new("RGBA", (_CW, _CH), COL_VOID)

    # Slightly darker obsidian veil so the warm-white ember bar reads crisply
    canvas.alpha_composite(Image.new("RGBA", (_CW, _CH), (6, 8, 12, 96)))

    # 1. Header panel
    draw_chamfer_panel(canvas, (44, 36, 1156, 126), scale=s, bev_1x=(0, 16, 0, 14), fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([44 * s, 48 * s, 49 * s, 114 * s], fill=COL_AGENCY_FRAME)
    f_sec = load_mono_font(13 * s, bold=True)
    draw_text_vc(draw, 72 * s, 60 * s, "[PLAYERAGENCY]", f_sec, COL_AGENCY_FRAME, anchor="lm")

    # 2. Central [STRUGGLE] conductor panel
    draw_chamfer_panel(canvas, (44, 146, 1156, 418), scale=s, bev_1x=14, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 72 * s, 178 * s, "[STRUGGLE]", f_sec, COL_STRUGGLE_EMBER, anchor="lm")
    draw.line([(72 * s, 198 * s), (1128 * s, 198 * s)], fill=COL_BORDER_SOFT, width=int(1 * s))

    # Subtle outer conductor guide brackets (fixed full track x:118..1082)
    gx0, gx1 = 104 * s, 1096 * s
    gy0, gy1 = 236 * s, 314 * s
    bl = 16 * s
    bc = with_alpha(COL_STRUGGLE_DIM, 185)
    bw = max(1, int(1.5 * s))
    draw.line([(gx0, gy0 + bl), (gx0, gy0), (gx0 + bl, gy0)], fill=bc, width=bw)
    draw.line([(gx1 - bl, gy0), (gx1, gy0), (gx1, gy0 + bl)], fill=bc, width=bw)
    draw.line([(gx0, gy1 - bl), (gx0, gy1), (gx0 + bl, gy1)], fill=bc, width=bw)
    draw.line([(gx1 - bl, gy1), (gx1, gy1), (gx1, gy1 - bl)], fill=bc, width=bw)

    # Full dormant horizontal rail underneath bar
    draw.line([(118 * s, 334 * s), (1082 * s, 334 * s)], fill=COL_BORDER_SOFT, width=int(2 * s))

    # 3. [FOCUS] & [MODE] panels
    draw_chamfer_panel(canvas, (44, 438, 586, 532), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 72 * s, 464 * s, "[FOCUS]", f_sec, COL_MUTED, anchor="lm")

    draw_chamfer_panel(canvas, (606, 438, 1156, 532), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 634 * s, 464 * s, "[MODE]", f_sec, COL_MUTED, anchor="lm")

    # 4. Bottom Vessel Stats strip (4 equal modules: [PWR], [ATK], [DEF], [HP])
    draw_chamfer_panel(canvas, (44, 552, 1156, 638), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    mod_w = 258
    mod_gap = 16
    start_x = 64
    f_lbl = load_mono_font(12 * s, bold=True)
    specs = (
        ("[PWR]", None, COL_NEUTRAL_INK),
        ("[ATK]", "sword", COL_ATK_RED),
        ("[DEF]", "shield", COL_DEF_BLUE),
        ("[HP]", None, COL_HP_ICE),
    )
    for idx, (label, icon_kind, col) in enumerate(specs):
        mx0 = start_x + idx * (mod_w + mod_gap)
        mx1 = mx0 + mod_w
        draw_chamfer_panel(canvas, (mx0, 566, mx1, 624), scale=s, bev_1x=8, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.2)
        draw = ImageDraw.Draw(canvas)
        if icon_kind:
            draw_icon(draw, icon_kind, (mx0 + 28) * s, 595 * s, 17, col, scale=s)
            draw_text_vc(draw, (mx0 + 48) * s, 595 * s, label, f_lbl, col, anchor="lm")
        else:
            draw_text_vc(draw, (mx0 + 22) * s, 595 * s, label, f_lbl, col, anchor="lm")

    return canvas.resize((AGENCY_CARD_W, AGENCY_CARD_H), Image.Resampling.LANCZOS)


def render_agency_card(nickname: str, state: dict) -> bytes:
    """Render the perceptual [PLAYERAGENCY] card (1200x675 WebP). Zero [STRUGGLE] digits."""
    canvas = _get_agency_base_plate(_resolve_agency_backdrop_path()).copy()
    draw = ImageDraw.Draw(canvas)

    mode = str(state.get("mode", "AUTO")).upper()
    if mode not in ("AUTO", "MANUAL"):
        mode = "AUTO"
    fill_ratio = max(0.0, min(1.0, float(state.get("fill_ratio", 0.0))))
    cap_tier_ratio = max(0.0, min(1.0, float(state.get("cap_tier_ratio", 0.0))))

    # 1. Header: nickname + mode pill
    nick_font, nick_txt = fit_text(
        draw,
        str(nickname or "UNKNOWN").upper(),
        760,
        lambda sz: load_display_font(sz, semibold=False),
        34,
        18,
    )
    draw_text_vc(draw, 72, 95, nick_txt, nick_font, COL_INK, anchor="lm")

    pill_outline = COL_STRUGGLE_EMBER if mode == "AUTO" else COL_AGENCY_FRAME
    pill_text_col = COL_STRUGGLE_CORE if mode == "AUTO" else COL_NEUTRAL_INK
    draw_chamfer_panel(
        canvas,
        (986, 62, 1128, 100),
        scale=1,
        supersample=2,
        bev_1x=7,
        fill=COL_MODULE_BG,
        outline=with_alpha(pill_outline, 200),
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 1057, 81, f"[{mode}]", load_mono_font(13, bold=True), pill_text_col, anchor="mm")

    # 2. Perceptual [STRUGGLE] conductor bar (NO numbers, NO costs, NO percentages)
    track_x0, track_x1 = 118.0, 1082.0
    max_bar_w = track_x1 - track_x0
    bar_w = round(max_bar_w * (0.56 + 0.44 * cap_tier_ratio))
    bar_x = 600.0 - bar_w / 2.0
    bar_y = 252.0
    bar_h = 46.0
    segments = 10 + int(round(cap_tier_ratio * 12))

    # Dormant expansion traces on left & right of current conductor width
    mid_y = bar_y + bar_h / 2.0
    if bar_x - 14 > track_x0:
        lx0, lx1 = int(track_x0), int(bar_x - 14)
        draw.line([(lx0, mid_y), (lx1, mid_y)], fill=COL_BORDER_SOFT, width=2)
        for tx in range(lx0, lx1 + 1, 20):
            draw.line([(tx, mid_y - 5), (tx, mid_y + 5)], fill=COL_STRUGGLE_DIM, width=1)
    if bar_x + bar_w + 14 < track_x1:
        rx0, rx1 = int(bar_x + bar_w + 14), int(track_x1)
        draw.line([(rx0, mid_y), (rx1, mid_y)], fill=COL_BORDER_SOFT, width=2)
        for tx in range(rx1, rx0 - 1, -20):
            draw.line([(tx, mid_y - 5), (tx, mid_y + 5)], fill=COL_STRUGGLE_DIM, width=1)

    # Outer warm ember halo proportional to fill_ratio
    if fill_ratio > 0.005:
        lit_w = bar_w * fill_ratio
        ember_alpha = int(28 + 82 * fill_ratio)
        draw_patch_glow(
            canvas,
            (bar_x, bar_y, bar_x + lit_w, bar_y + bar_h),
            pad=42,
            blur_radius=16,
            draw_fn=lambda pd, ox, oy: pd.rectangle(
                [bar_x - ox, bar_y - oy, bar_x + lit_w - ox, bar_y + bar_h - oy],
                fill=with_alpha(COL_STRUGGLE_EMBER, ember_alpha),
            ),
        )
        fill_col = _lerp_color(COL_STRUGGLE_EMBER, COL_STRUGGLE_CORE, fill_ratio / 0.65)
        draw_skew_bar(
            canvas,
            bar_x,
            bar_y,
            bar_w,
            bar_h,
            fill_ratio,
            fill_col,
            scale=1,
            supersample=2,
            segments=segments,
            gap_1x=5.0,
            skew_1x=11.0,
            glow_alpha=int(35 + 65 * fill_ratio),
            spec_color=(255, 253, 246, 145),
        )
        # Focused ignition point at the leading combustion edge
        tip_x = bar_x + lit_w
        tip_alpha = int(60 + 110 * fill_ratio)
        draw_patch_glow(
            canvas,
            (tip_x - 10, bar_y, tip_x + 10, bar_y + bar_h),
            pad=26,
            blur_radius=10,
            draw_fn=lambda pd, ox, oy: pd.ellipse(
                [tip_x - 10 - ox, bar_y + 4 - oy, tip_x + 10 - ox, bar_y + bar_h - 4 - oy],
                fill=with_alpha(COL_STRUGGLE_CORE, tip_alpha),
            ),
        )
    else:
        draw_skew_bar(
            canvas,
            bar_x,
            bar_y,
            bar_w,
            bar_h,
            0.0,
            COL_STRUGGLE_DIM,
            scale=1,
            supersample=2,
            segments=segments,
            gap_1x=5.0,
            skew_1x=11.0,
            glow_alpha=0,
            spec_color=(255, 255, 255, 0),
        )

    # Subtle conductor tier notches underneath (purely visual, no digits)
    draw = ImageDraw.Draw(canvas)
    total_notches = 20
    lit_notches = int(round(cap_tier_ratio * total_notches))
    for i in range(total_notches):
        nx = track_x0 + (i / (total_notches - 1)) * max_bar_w
        is_lit = i < lit_notches
        n_col = COL_AGENCY_FRAME if is_lit else COL_STRUGGLE_DIM
        n_h = 9 if is_lit else 5
        draw.line([(nx, 334 - n_h / 2.0), (nx, 334 + n_h / 2.0)], fill=n_col, width=2 if is_lit else 1)

    # Thin active indicator span on the lower rail showing current fill visually
    if fill_ratio > 0.005:
        draw.line(
            [(bar_x, 334), (bar_x + bar_w * fill_ratio, 334)],
            fill=with_alpha(COL_STRUGGLE_EMBER, 210),
            width=2,
        )

    # 3. [FOCUS] module: semantic tag + diamond pips ONLY (no digits)
    active_focus = state.get("active_focus")
    active_focus = str(active_focus).upper() if active_focus else None
    charges = max(0, int(state.get("active_focus_charges", 0)))
    f_val = load_display_font(24, semibold=False)

    if active_focus in _FOCUS_COLORS and charges > 0:
        f_col = _FOCUS_COLORS[active_focus]
        draw.rectangle([44, 452, 49, 518], fill=f_col)
        draw_text_vc(draw, 72, 498, f"[{active_focus}]", f_val, f_col, anchor="lm")
        total_pips = max(3, min(5, charges))
        pip_start_x = 540 - (total_pips - 1) * 32
        for i in range(total_pips):
            px = pip_start_x + i * 32
            p_col = f_col if i < charges else with_alpha(COL_DIM, 150)
            _paste_centered(canvas, get_icon_sprite("diamond", 19, p_col), px, 496)
    else:
        draw_text_vc(draw, 72, 498, "[NONE]", load_mono_font(16, bold=True), COL_DIM, anchor="lm")
        for i in range(3):
            px = 476 + i * 32
            _paste_centered(canvas, get_icon_sprite("diamond", 17, with_alpha(COL_DIM, 120)), px, 496)

    # 4. [MODE] module
    dot_col = COL_STRUGGLE_EMBER if mode == "AUTO" else COL_AGENCY_FRAME
    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.0, dot_col, glow_radius_1x=10.0, glow_alpha=125, blur_1x=4.0, pad_1x=12),
        642,
        498,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 664, 498, f"[{mode}]", f_val, pill_text_col, anchor="lm")

    # 5. Bottom Vessel Stats strip (from state["stats"], zero trailing .0)
    stats = state.get("stats") or {}
    mod_w = 258
    mod_gap = 16
    start_x = 64
    f_stat_val = load_display_font(24, semibold=False)
    stat_entries = (
        (_fmt_num(float(stats.get("power", 0))), COL_INK),
        (_fmt_num(float(stats.get("atk", 0))), COL_ATK_RED),
        (_fmt_num(float(stats.get("def", 0))), COL_DEF_BLUE),
        (_fmt_num(float(stats.get("hp_max", 0))), COL_HP_ICE),
    )
    for idx, (val_txt, col) in enumerate(stat_entries):
        mx1 = start_x + idx * (mod_w + mod_gap) + mod_w
        vf, vtxt = fit_text(draw, val_txt, 140, lambda sz: load_display_font(sz, semibold=False), 24, 15)
        draw_text_vc(draw, mx1 - 22, 595, vtxt, vf if vtxt != val_txt else f_stat_val, col, anchor="rm")

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="WEBP", quality=92, method=0)
    return buf.getvalue()


# ==============================================================================
# COMPONENTS V2 MENU VIEW (ZERO DIGITS IN FALLBACK, LABELS, AND SELECT)
# ==============================================================================


def build_agency_fallback_text(nickname: str, state: dict) -> str:
    """Zero-digit V2 TextDisplay fallback used only if Pillow rendering fails."""
    mode = str(state.get("mode", "AUTO")).upper()
    if mode not in ("AUTO", "MANUAL"):
        mode = "AUTO"
    fill_ratio = max(0.0, min(1.0, float(state.get("fill_ratio", 0.0))))
    blocks = 12
    filled = int(round(fill_ratio * blocks))
    bar = "▓" * filled + "░" * (blocks - filled)

    active_focus = state.get("active_focus")
    charges = max(0, int(state.get("active_focus_charges", 0)))
    if active_focus in _FOCUS_COLORS and charges > 0:
        pips = "◆" * min(charges, 5) + "◇" * max(0, 3 - charges)
        focus_line = f"`[{active_focus}]` {pips}"
    else:
        focus_line = "`[NONE]` ◇◇◇"

    return (
        f"**[PLAYERAGENCY]** — {nickname}\n"
        f"`[STRUGGLE]` `{bar}`\n"
        f"`[MODE]` `[{mode}]` • `[FOCUS]` {focus_line}"
    )


def _build_action_options(state: dict, *, can_act: bool) -> list[discord.SelectOption]:
    active_focus = str(state.get("active_focus") or "").upper()
    active_charges = int(state.get("active_focus_charges", 1) or 0) if active_focus else 0
    can_focus = can_act and bool(state.get("can_focus"))
    can_perm = can_act and bool(state.get("can_perm_boost"))
    respec_sources = tuple(state.get("respec_sources") or ())
    can_respec = can_act and bool(state.get("can_respec")) and bool(respec_sources)

    options: list[discord.SelectOption] = []
    for stat in _VALID_STATS:
        if active_focus == stat and active_charges > 0:
            desc = "Active"
        elif can_focus:
            desc = "Ready"
        else:
            desc = "Dormant"
        options.append(
            discord.SelectOption(
                label=f"[FOCUS] {stat}",
                value=f"focus:{stat}",
                description=desc,
            )
        )

    forge_desc = "Ready" if can_perm else "Dormant"
    for stat in _VALID_STATS:
        options.append(
            discord.SelectOption(
                label=f"[FORGE] +{stat}",
                value=f"forge:{stat}",
                description=forge_desc,
            )
        )

    options.append(
        discord.SelectOption(
            label="[RESPEC]",
            value="respec",
            description="Ready" if can_respec else "Dormant",
        )
    )
    return options


def _build_respec_options(respec_sources: tuple[str, ...] | list[str]) -> list[discord.SelectOption]:
    options: list[discord.SelectOption] = []
    for src in respec_sources:
        src_u = str(src).upper()
        if src_u not in _VALID_STATS:
            continue
        for dst in _VALID_STATS:
            if dst != src_u:
                options.append(
                    discord.SelectOption(
                        label=f"[{src_u}] → [{dst}]",
                        value=f"{src_u}:{dst}",
                    )
                )
    if options:
        options.append(
            discord.SelectOption(
                label="[BACK]",
                value=_RESPEC_BACK_VALUE,
                description="Return to actions",
            )
        )
    return options


async def _render_and_edit_agency(
    interaction: discord.Interaction,
    player: Player,
    *,
    respec_open: bool = False,
) -> None:
    """Render the [PLAYERAGENCY] card and edit the original ephemeral message in place."""
    if not player.is_registered:
        view = discord.ui.LayoutView(timeout=60)
        view.add_item(discord.ui.Container(discord.ui.TextDisplay("[LOCKED]"), accent_color=_ACCENT_COLOR))
        await interaction.edit_original_response(attachments=[], view=view)
        return

    if not player.agency_unlocked:
        await _return_to_profile_in_place(interaction, str(player.user_id))
        return

    state = get_agency_view_state(player)
    try:
        card_bytes = await run_render_job(render_agency_card, player.nickname, state, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering [PLAYERAGENCY] card for user %s", player.user_id)
        card_bytes = None

    fallback_text = None if card_bytes is not None else build_agency_fallback_text(player.nickname, state)
    view = AgencyMenuView(
        str(player.user_id),
        player.nickname,
        state,
        filename=AGENCY_CARD_FILENAME,
        respec_open=respec_open,
        fallback_text=fallback_text,
        can_act=player.is_alive,
    )
    if card_bytes is not None:
        file = discord.File(io.BytesIO(card_bytes), filename=AGENCY_CARD_FILENAME)
        await interaction.edit_original_response(attachments=[file], view=view)
    else:
        await interaction.edit_original_response(attachments=[], view=view)


async def _return_to_profile_in_place(interaction: discord.Interaction, user_id: str) -> None:
    """Lazy-import services.profile_card to navigate back to /profile without circular imports."""
    from services.profile_card import (
        PROFILE_CARD_FILENAME,
        ProfileCardView,
        collect_profile_data,
        fetch_avatar_bytes,
        render_profile_card,
    )

    player = await Player.create(str(user_id))
    if not player.is_registered:
        view = discord.ui.LayoutView(timeout=60)
        view.add_item(discord.ui.Container(discord.ui.TextDisplay("[LOCKED]"), accent_color=0x2B354C))
        await interaction.edit_original_response(attachments=[], view=view)
        return

    guild_id = str(interaction.guild_id) if interaction.guild_id else None
    data, avatar_bytes = await asyncio.gather(
        collect_profile_data(player, guild_id),
        fetch_avatar_bytes(interaction.user),
    )

    try:
        card_bytes = await run_render_job(render_profile_card, data, avatar_bytes, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /profile card from [PLAYERAGENCY] for user %s", user_id)
        card_bytes = None

    if card_bytes is not None:
        file = discord.File(io.BytesIO(card_bytes), filename=PROFILE_CARD_FILENAME)
        view = ProfileCardView(
            data["nickname"],
            filename=PROFILE_CARD_FILENAME,
            user_id=str(data.get("user_id", player.user_id)),
            agency_unlocked=bool(data.get("agency_unlocked", player.agency_unlocked)),
        )
        await interaction.edit_original_response(attachments=[file], view=view)
    else:
        status = data.get("status", "ALIVE")
        agency_tag = "[PLAYERAGENCY]" if data.get("agency_unlocked") else "[LOCKED]"
        fallback_text = (
            f"**{data['nickname']}** — `[{status}]`\n"
            f"`{agency_tag}` • `[CLASS]` `[{data['class_name']}]`"
        )
        view = ProfileCardView(
            data["nickname"],
            filename=PROFILE_CARD_FILENAME,
            user_id=str(data.get("user_id", player.user_id)),
            agency_unlocked=bool(data.get("agency_unlocked", player.agency_unlocked)),
            fallback_text=fallback_text,
        )
        await interaction.edit_original_response(attachments=[], view=view)


async def open_agency_menu_in_place(interaction: discord.Interaction, user_id: str) -> None:
    """Entry point called from ProfileCardView's [PLAYERAGENCY] button (interaction already deferred)."""
    player = await Player.create(str(user_id))
    await _render_and_edit_agency(interaction, player, respec_open=False)


class AgencyMenuView(discord.ui.LayoutView):
    """Perceptual Components V2 menu for base [PLAYERAGENCY] (zero digits, zero costs)."""

    def __init__(
        self,
        user_id: str,
        nickname: str,
        state: dict,
        *,
        filename: str = AGENCY_CARD_FILENAME,
        respec_open: bool = False,
        fallback_text: str | None = None,
        can_act: bool = True,
    ):
        super().__init__(timeout=180)
        self.user_id = str(user_id)
        self.nickname = str(nickname)
        self.state = dict(state)
        self.respec_open = bool(respec_open)
        self.can_act = bool(can_act)

        if fallback_text is not None:
            header_item: discord.ui.Item = discord.ui.TextDisplay(fallback_text)
        else:
            header_item = discord.ui.MediaGallery(
                discord.MediaGalleryItem(
                    f"attachment://{filename}",
                    description=f"[PLAYERAGENCY] for {self.nickname}",
                )
            )
        self.add_item(discord.ui.Container(header_item, accent_color=_ACCENT_COLOR))

        mode = str(self.state.get("mode", "AUTO")).upper()
        if mode not in ("AUTO", "MANUAL"):
            mode = "AUTO"
        respec_sources = tuple(self.state.get("respec_sources") or ())
        can_respec = self.can_act and bool(self.state.get("can_respec")) and bool(respec_sources)
        respec_options = _build_respec_options(respec_sources) if (respec_open and can_respec) else []
        self.respec_open = bool(respec_options)

        # Row 1: Single unified Select (7 actions, or in-place [RESPEC] submenu + [BACK])
        if self.respec_open:
            select = discord.ui.Select(
                placeholder=_RESPEC_SELECT_PLACEHOLDER,
                min_values=1,
                max_values=1,
                options=respec_options,
                disabled=not self.can_act,
            )
            select.callback = self._on_select_respec
        else:
            select = discord.ui.Select(
                placeholder=_ACTION_SELECT_PLACEHOLDER,
                min_values=1,
                max_values=1,
                options=_build_action_options(self.state, can_act=self.can_act),
                disabled=not self.can_act,
            )
            select.callback = self._on_select_action
        self.add_item(discord.ui.ActionRow(select))

        # Row 2: [AUTO]/[MANUAL] + [PROFILE]
        btn_mode = discord.ui.Button(
            label=f"[{mode}]",
            style=discord.ButtonStyle.secondary,
            disabled=not self.can_act,
        )
        btn_mode.callback = self._on_toggle_mode

        btn_profile = discord.ui.Button(
            label="[PROFILE]",
            style=discord.ButtonStyle.secondary,
        )
        btn_profile.callback = self._on_back_profile
        self.add_item(discord.ui.ActionRow(btn_mode, btn_profile))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("❌ This [PLAYERAGENCY] menu does not belong to you.", ephemeral=True)
            return False
        return True

    async def _on_toggle_mode(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        player, _new_mode = await toggle_agency_mode(self.user_id)
        await _render_and_edit_agency(interaction, player, respec_open=False)

    async def _on_select_action(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        raw_values = interaction.data.get("values") if isinstance(interaction.data, dict) else None
        selected = str(raw_values[0]) if raw_values else ""

        if selected.startswith("focus:"):
            stat = selected.split(":", 1)[1].upper()
            if stat not in _VALID_STATS:
                player = await Player.create(self.user_id)
                await _render_and_edit_agency(interaction, player, respec_open=False)
                return
            ok, player = await set_manual_focus(self.user_id, stat)  # type: ignore[arg-type]
            await _render_and_edit_agency(interaction, player, respec_open=False)
            if not ok and player.is_registered and player.agency_unlocked:
                msg = _MSG_NOT_ALIVE if not player.is_alive else _MSG_NOT_ENOUGH_STRUGGLE
                await interaction.followup.send(msg, ephemeral=True)
            return

        if selected.startswith("forge:"):
            stat = selected.split(":", 1)[1].upper()
            if stat not in _VALID_STATS:
                player = await Player.create(self.user_id)
                await _render_and_edit_agency(interaction, player, respec_open=False)
                return
            ok, player = await apply_permanent_stat_boost(self.user_id, stat)  # type: ignore[arg-type]
            await _render_and_edit_agency(interaction, player, respec_open=False)
            if not ok and player.is_registered and player.agency_unlocked:
                msg = _MSG_NOT_ALIVE if not player.is_alive else _MSG_NOT_ENOUGH_STRUGGLE
                await interaction.followup.send(msg, ephemeral=True)
            return

        if selected == "respec":
            player = await Player.create(self.user_id)
            if not player.is_registered or not player.agency_unlocked:
                await _render_and_edit_agency(interaction, player, respec_open=False)
                return
            fresh_state = get_agency_view_state(player)
            if not player.is_alive:
                await _render_and_edit_agency(interaction, player, respec_open=False)
                await interaction.followup.send(_MSG_NOT_ALIVE, ephemeral=True)
            elif not fresh_state.get("respec_sources"):
                await _render_and_edit_agency(interaction, player, respec_open=False)
                await interaction.followup.send(_MSG_NO_RESPEC_STATS, ephemeral=True)
            elif not fresh_state.get("can_respec"):
                await _render_and_edit_agency(interaction, player, respec_open=False)
                await interaction.followup.send(_MSG_NOT_ENOUGH_STRUGGLE, ephemeral=True)
            else:
                await _render_and_edit_agency(interaction, player, respec_open=True)
            return

        player = await Player.create(self.user_id)
        await _render_and_edit_agency(interaction, player, respec_open=False)

    async def _on_select_respec(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        raw_values = interaction.data.get("values") if isinstance(interaction.data, dict) else None
        selected = str(raw_values[0]) if raw_values else ""
        if selected == _RESPEC_BACK_VALUE or ":" not in selected:
            player = await Player.create(self.user_id)
            await _render_and_edit_agency(interaction, player, respec_open=False)
            return
        src, dst = selected.split(":", 1)
        ok, player = await apply_stat_respec(self.user_id, src, dst)  # type: ignore[arg-type]
        await _render_and_edit_agency(interaction, player, respec_open=False)
        if not ok and player.is_registered and player.agency_unlocked:
            fresh_state = get_agency_view_state(player)
            if not player.is_alive:
                msg = _MSG_NOT_ALIVE
            elif src.upper() not in (fresh_state.get("respec_sources") or ()):
                msg = _MSG_NO_RESPEC_STATS
            else:
                msg = _MSG_NOT_ENOUGH_STRUGGLE
            await interaction.followup.send(msg, ephemeral=True)

    async def _on_back_profile(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await _return_to_profile_in_place(interaction, self.user_id)
