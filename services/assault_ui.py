"""Pillow Damage Chart renderer and zero-Pillow V2 UI builders for /assault.

Design reference: docs/ui/ASSAULT_CHART_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Layering: imports only stdlib, discord, PIL, core.*, and services.ui_v2.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence

from PIL import Image, ImageDraw, ImageOps

from core.config import get_config
from core.ui_render import (
    COL_ATK_RED,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_DIM,
    COL_EMERALD,
    COL_ESSENCE_TEAL,
    COL_EXP_SILVER,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_FRAME,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_SUBROW_BG,
    COL_VOID,
    TIER_COLORS,
    clean_item_name,
    draw_chamfer_panel,
    draw_icon,
    draw_skew_bar,
    draw_text_vc,
    fit_text,
    fmt_num,
    get_cached_plate,
    get_glow_dot_sprite,
    load_display_font,
    load_mono_font,
    render_webp_bytes,
    resolve_ui_backdrop_path,
    with_alpha,
)
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_DEAD,
    ACCENT_DOWN,
    ActionRowInput,
    SingleCardView,
    TacticalPanelView,
    format_duration_human,
)

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS, FILENAMES & DESIGN TOKENS
# ==============================================================================

ASSAULT_CHART_W, ASSAULT_CHART_H = 1200, 675
ASSAULT_CHART_FILENAME = "assault_chart.webp"
COL_MVP_GOLD = TIER_COLORS["[TIER-4]"]

_QTY_PREFIX_RE = re.compile(r"^(\d+x)\s+(.+)$", re.IGNORECASE)

# ==============================================================================
# FORMATTING & DYNAMIC CONFIG HELPERS
# ==============================================================================


def format_mm_ss(seconds: int | float) -> str:
    """Format a duration in seconds as MM:SS."""
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def get_assault_timing_labels(cfg: dict | None = None) -> tuple[str, str]:
    """Return (max_duration_human, cooldown_human) dynamically from config."""
    active_cfg = cfg if cfg is not None else get_config()
    dur_sec = float(active_cfg.get("assault_duration_sec", 600))
    cd_sec = float(active_cfg.get("assault_cooldown_sec", 2400))
    return format_duration_human(dur_sec), format_duration_human(cd_sec)


def _clean_drop_entry(entry: str) -> str:
    raw = str(entry or "").strip()
    if not raw:
        return ""
    match = _QTY_PREFIX_RE.match(raw)
    if match:
        qty_prefix, item_raw = match.group(1).lower(), match.group(2)
        return f"{qty_prefix} {clean_item_name(item_raw)}"
    return clean_item_name(raw)


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


def _draw_icon_aa(
    canvas: Image.Image,
    kind: str,
    cx: float,
    cy: float,
    size_1x: int,
    color: tuple[int, int, int, int],
) -> None:
    """Render a vector icon on a local 2x patch and composite anti-aliased."""
    ss = 2
    side = int(size_1x) + 6
    side += side % 2
    patch = Image.new("RGBA", (side * ss, side * ss), (0, 0, 0, 0))
    draw_icon(ImageDraw.Draw(patch), kind, side * ss / 2.0, side * ss / 2.0, size_1x, color, scale=ss)
    icon_img = patch.resize((side, side), Image.Resampling.LANCZOS)
    _paste_centered(canvas, icon_img, cx, cy)


# ==============================================================================
# ZERO-PILLOW TACTICAL PANEL V2 BUILDERS
# ==============================================================================


def build_assault_lobby_payload(
    *,
    zone: str,
    lair_id: str,
    lair_cfg: dict,
    members: Sequence[dict],
    cfg: dict | None = None,
) -> dict:
    """Build keyword arguments for TacticalPanelView representing an /assault lobby."""
    lair_name = str(lair_cfg.get("name") or lair_id)
    rec_power = float(lair_cfg.get("recommended_power", 55))
    total_power = round(sum(float(m.get("power", 0.0)) for m in members), 1)
    is_party = len(members) > 1
    mode_tag = "[PARTY]" if is_party else "[SOLO]"

    if total_power >= rec_power:
        readiness = "**[READY]** Squad power meets the recommendation."
        accent = ACCENT_ALIVE
    elif total_power >= rec_power * 0.75:
        readiness = "**[HIGH RISK]** Power slightly below target. Use skills and potions."
        accent = ACCENT_AMBER
    else:
        readiness = "**[EXTREME DANGER]** Power far below recommended threshold."
        accent = ACCENT_DOWN

    rewards_cfg = lair_cfg.get("rewards") or {}
    pool_ess = int(
        rewards_cfg.get("total_essence_pool_party", 45)
        if is_party
        else rewards_cfg.get("total_essence_pool_solo", 20)
    )
    duration_lbl, cooldown_lbl = get_assault_timing_labels(cfg)

    desc = str(lair_cfg.get("description") or "").strip()
    body_lines: list[str] = []
    if desc:
        body_lines.append(f"*{desc}*")
    body_lines.extend(
        [
            f"**Difficulty** `{lair_cfg.get('difficulty', 'Medium')}` • **Recommended** `{lair_cfg.get('recommended_party', '1-2 Players')}`",
            f"**[PWR]** Target `{fmt_num(rec_power)}` • Current `{fmt_num(total_power)}` {mode_tag}",
            f"**Assessment** {readiness}",
            f"**Victory Pool** `{pool_ess} [ESSENCE]` split by total % damage + exclusive boss drops on Last-Hit",
            f"**Max Duration** `{duration_lbl}` • **Cooldown** `{cooldown_lbl}`",
            f"**Stakes** On wipe or `{duration_lbl}` timeout you receive **0 `[ESSENCE]`**.",
        ]
    )

    member_lines = [
        f"- **{m.get('nickname', 'Unknown')}** (`[{str(m.get('class_name') or 'UNKNOWN').upper()}]` `[LVL] {int(m.get('level', 1))}`) — `[PWR] {fmt_num(float(m.get('power', 0.0)))}`"
        for m in members
    ]
    squad_section = f"**[SQUAD] ({len(members)})**\n" + ("\n".join(member_lines) if member_lines else "- *None*")

    return {
        "title": f"[ASSAULT] {lair_name}",
        "body": "\n".join(body_lines),
        "sections": [squad_section],
        "footer": f"Zone {zone.upper()} • Lair {lair_id.upper()}",
        "accent_color": accent,
    }


def build_assault_lobby_view(
    *,
    zone: str,
    lair_id: str,
    lair_cfg: dict,
    members: Sequence[dict],
    cfg: dict | None = None,
    action_rows: Sequence[ActionRowInput] | None = None,
    timeout: float | None = 180.0,
) -> TacticalPanelView:
    """Create a standalone zero-Pillow TacticalPanelView for an /assault lobby."""
    payload = build_assault_lobby_payload(
        zone=zone,
        lair_id=lair_id,
        lair_cfg=lair_cfg,
        members=members,
        cfg=cfg,
    )
    return TacticalPanelView(**payload, action_rows=action_rows, timeout=timeout)


def build_assault_cancelled_view(lair_name: str) -> TacticalPanelView:
    """Create the zero-Pillow TacticalPanelView shown when a lobby host cancels."""
    return TacticalPanelView(
        title=f"[ASSAULT] {lair_name}",
        body="Preparation **[CANCELLED]**. No cooldown consumed.",
        accent_color=ACCENT_DEAD,
        timeout=None,
    )


def build_assault_phase1_intro_view(
    lair_cfg: dict,
    lair_id: str,
    participants: Sequence[str],
    expire_time: float,
    *,
    cfg: dict | None = None,
) -> TacticalPanelView:
    """Create the zero-Pillow TacticalPanelView posted at the start of Phase 1."""
    lair_name = str(lair_cfg.get("name") or lair_id)
    duration_lbl, _ = get_assault_timing_labels(cfg)
    mentions_str = ", ".join(f"<@{uid}>" for uid in participants)
    body = (
        f"{mentions_str} breached the lair.\n\n"
        f"- **Hard Cutoff ({duration_lbl})** Raid terminates <t:{int(expire_time)}:R>.\n"
        "- **Rule** Guard `[EXP]` splits by % damage dealt; materials go to the Last-Hit.\n"
        "- **Objective** Eliminate every entrance guard to flush out the Lair Lord (`[PHASE 2]`)."
    )
    return TacticalPanelView(
        title=f"[PHASE 1] {lair_name}",
        body=body,
        footer="Clear all entrance guards",
        accent_color=ACCENT_AMBER,
        timeout=None,
    )


def build_assault_phase2_intro_view(
    lair_cfg: dict,
    lair_id: str,
    boss_name: str,
    minion_name: str,
    minion_count: int,
    atk_interval: int,
    aura_desc: str,
    remaining_sec: float,
    *,
    expire_time: float | None = None,
) -> TacticalPanelView:
    """Create the zero-Pillow TacticalPanelView posted when Phase 2 begins."""
    lair_name = str(lair_cfg.get("name") or lair_id)
    rem_lbl = format_duration_human(max(0, int(round(remaining_sec))))
    cutoff_line = (
        f"- **Remaining Time** `{rem_lbl}` (<t:{int(expire_time)}:R>)"
        if expire_time is not None
        else f"- **Remaining Time** `{rem_lbl}`"
    )
    body = (
        f"The entrance guards have fallen. **{boss_name}** emerges with **{minion_count}x {minion_name}**.\n\n"
        f"- **Active Strikes** Every `{int(atk_interval)}s`. `[GUARDIAN]` players can `/taunt` to intercept.\n"
        f"- **Minion Aura ({minion_name})** *{aura_desc}*. Defeat minions to weaken the boss.\n"
        f"{cutoff_line}"
    )
    return TacticalPanelView(
        title=f"[PHASE 2] {lair_name}",
        body=body,
        footer="Defeat the Lair Lord to claim the [ESSENCE] pool",
        accent_color=ACCENT_DOWN,
        timeout=None,
    )


def build_assault_defeat_view(
    lair_name: str,
    outcome: str,
    close_sec: int,
    *,
    cfg: dict | None = None,
) -> TacticalPanelView:
    """Create the zero-Pillow TacticalPanelView posted on WIPE or TIMEOUT."""
    duration_lbl, _ = get_assault_timing_labels(cfg)
    close_lbl = format_duration_human(close_sec)
    outcome_key = str(outcome or "WIPE").upper()
    if outcome_key == "TIMEOUT":
        title = f"[TIMEOUT] {lair_name}"
        reason_desc = f"The `{duration_lbl}` hard cutoff expired. The pack regroups and drives the squad out."
    else:
        title = f"[WIPE] {lair_name}"
        reason_desc = "Every member of the raiding squad collapsed `[DOWN]`."

    body = (
        f"{reason_desc}\n\n"
        "**Stakes Penalty** **0 `[ESSENCE]`** gained from this raid "
        "(you keep only `[EXP]` and base materials looted in `[PHASE 1]`)."
    )
    return TacticalPanelView(
        title=title,
        body=body,
        footer=f"Outcome {outcome_key} • Thread closes in {close_lbl}",
        accent_color=ACCENT_DOWN,
        timeout=None,
    )


# ==============================================================================
# PILLOW DAMAGE CHART (1200x675 .webp) & VICTORY V2 VIEW
# ==============================================================================


def _get_assault_chart_plate() -> Image.Image:
    backdrop_path = resolve_ui_backdrop_path("profile_backdrop")
    key = f"assault_chart_675:{backdrop_path or 'void'}"

    def _build() -> Image.Image:
        canvas: Image.Image | None = None
        if backdrop_path and os.path.isfile(backdrop_path):
            try:
                with Image.open(backdrop_path) as img:
                    canvas = ImageOps.fit(
                        img.convert("RGBA"),
                        (ASSAULT_CHART_W, ASSAULT_CHART_H),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
            except OSError:
                logger.warning("Unable to load assault chart backdrop at %s", backdrop_path)
        if canvas is None:
            canvas = Image.new("RGBA", (ASSAULT_CHART_W, ASSAULT_CHART_H), COL_VOID)

        canvas.alpha_composite(Image.new("RGBA", (ASSAULT_CHART_W, ASSAULT_CHART_H), (6, 8, 12, 124)))
        draw_chamfer_panel(
            canvas,
            (30, 26, ASSAULT_CHART_W - 30, ASSAULT_CHART_H - 26),
            scale=1,
            supersample=2,
            bev_1x=(0, 16, 0, 14),
            fill=COL_PANEL_BG,
            outline=COL_BORDER,
            outline_w_1x=1.5,
        )
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([30, 42, 36, ASSAULT_CHART_H - 42], fill=COL_EMERALD)
        return canvas

    return get_cached_plate(key, _build)


def render_assault_damage_chart(data: dict) -> bytes:
    """Render the final /assault Damage Chart card (1200x675 WebP)."""
    canvas = _get_assault_chart_plate().copy()

    lair_name = str(data.get("lair_name") or "UNKNOWN LAIR").upper()
    zone = str(data.get("zone") or "WILD").upper()
    mode = str(data.get("mode") or "SOLO").upper()
    duration_sec = float(data.get("duration_sec", 0))
    essence_pool = int(data.get("essence_pool", 0))
    exp_pool = float(data.get("exp_pool", 0.0))
    total_damage = float(data.get("total_damage", 0.0))
    members = list(data.get("members") or [])[:5]
    last_hitter = str(data.get("last_hitter") or "HERO").upper()
    raw_drops = list(data.get("boss_drops") or [])
    cleaned_drops = [d for d in (_clean_drop_entry(item) for item in raw_drops) if d]

    # 1. HEADER
    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.5, COL_EMERALD, glow_radius_1x=10.0, glow_alpha=120, blur_1x=3.5, pad_1x=12),
        74,
        66,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 58, "[ASSAULT CLEARED]", load_mono_font(13, bold=True), COL_EMERALD, anchor="lm")
    lair_font, lair_txt = fit_text(draw, lair_name, 700, lambda sz: load_display_font(sz, semibold=False), 30, 18)
    draw_text_vc(draw, 94, 86, lair_txt, lair_font, COL_INK, anchor="lm")

    draw_text_vc(draw, 1142, 58, f"[{mode}]  ·  {zone}", load_mono_font(12, bold=True), COL_NEUTRAL_INK, anchor="rm")
    draw_text_vc(draw, 1142, 86, f"CLEAR TIME  {format_mm_ss(duration_sec)}", load_display_font(20, semibold=False), COL_INK, anchor="rm")
    draw.line([(58, 112), (1142, 112)], fill=COL_BORDER_SOFT, width=1)

    # 2. KPI STRIP (3 modules across x=58..1142)
    kpi_gap = 16.0
    kpi_w = (1084.0 - kpi_gap * 2.0) / 3.0
    kpis = (
        ("diamond", "[ESSENCE] POOL", f"{essence_pool:,}", COL_ESSENCE_TEAL, None),
        (None, "BOSS [EXP]", f"+{fmt_num(exp_pool)}", COL_EXP_SILVER, None),
        ("sword", "TOTAL DAMAGE", fmt_num(total_damage), COL_ATK_RED, f"{len(members)} {'RAIDER' if len(members) == 1 else 'RAIDERS'}"),
    )
    for idx, (icon_kind, lbl, val, col, sub_lbl) in enumerate(kpis):
        mx0 = 58.0 + idx * (kpi_w + kpi_gap)
        mx1 = mx0 + kpi_w
        draw_chamfer_panel(
            canvas,
            (mx0, 124, mx1, 186),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        tx = mx0 + 18.0
        if icon_kind:
            _draw_icon_aa(canvas, icon_kind, tx + 9, 155, 18, col)
            tx += 28.0
        draw = ImageDraw.Draw(canvas)
        if sub_lbl:
            draw_text_vc(draw, tx, 145, lbl, load_mono_font(12, bold=True), col, anchor="lm")
            draw_text_vc(draw, tx, 166, sub_lbl, load_mono_font(10, bold=False), COL_MUTED, anchor="lm")
        else:
            draw_text_vc(draw, tx, 155, lbl, load_mono_font(12, bold=True), col, anchor="lm")
        vf, vt = fit_text(draw, val, 140, lambda sz: load_display_font(sz, semibold=False), 26, 16)
        draw_text_vc(draw, mx1 - 18, 155, vt, vf, col, anchor="rm")

    # 3. MEMBER DAMAGE ROWS (1-5 members)
    draw_text_vc(draw, 58, 208, "[DAMAGE CONTRIBUTION]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")

    if not members:
        draw_chamfer_panel(
            canvas,
            (58, 228, 1142, 536),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 600, 382, "[NO DAMAGE DATA]", load_mono_font(16, bold=True), COL_DIM, anchor="mm")
    else:
        row_y0 = 226.0
        if len(members) <= 3:
            row_h = 66.0
            row_gap = 12.0
        else:
            row_h = 56.0
            row_gap = 8.0

        f_rank = load_display_font(20, semibold=False)
        f_mvp = load_mono_font(10, bold=True)
        f_pct = load_display_font(19, semibold=False)
        f_dmg = load_mono_font(11, bold=False)
        f_gain = load_mono_font(13, bold=True)
        f_exp_gain = load_mono_font(12, bold=False)

        for idx, member in enumerate(members):
            y0 = row_y0 + idx * (row_h + row_gap)
            y1 = y0 + row_h
            yc = (y0 + y1) / 2.0
            rank = int(member.get("rank", idx + 1))
            is_mvp = bool(member.get("is_mvp")) or rank == 1
            nick_raw = str(member.get("nickname") or "UNKNOWN").upper()
            damage_val = float(member.get("damage", 0.0))
            share_pct = max(0.0, min(100.0, float(member.get("share_pct", 0.0))))
            ess_gain = int(member.get("essence", 0))
            exp_gain = float(member.get("exp", 0.0))

            row_outline = with_alpha(COL_MVP_GOLD, 195) if is_mvp else COL_BORDER_SOFT
            stripe_col = COL_MVP_GOLD if is_mvp else COL_NEUTRAL_FRAME
            bar_col = COL_MVP_GOLD if is_mvp else COL_ATK_RED

            draw_chamfer_panel(
                canvas,
                (58, y0, 1142, y1),
                scale=1,
                supersample=2,
                bev_1x=7,
                fill=COL_MODULE_BG,
                outline=row_outline,
                outline_w_1x=1.4 if is_mvp else 1.1,
            )
            draw = ImageDraw.Draw(canvas)
            draw.rectangle([58, int(y0 + 7), 63, int(y1 - 7)], fill=stripe_col)

            draw_text_vc(draw, 84, yc, f"#{rank}", f_rank, COL_MVP_GOLD if is_mvp else COL_MUTED, anchor="mm")

            if is_mvp:
                draw_chamfer_panel(
                    canvas,
                    (110, yc - 11, 162, yc + 11),
                    scale=1,
                    supersample=2,
                    bev_1x=4,
                    fill=(42, 34, 18, 240),
                    outline=COL_MVP_GOLD,
                    outline_w_1x=1.1,
                )
                draw = ImageDraw.Draw(canvas)
                draw_text_vc(draw, 136, yc, "[MVP]", f_mvp, COL_MVP_GOLD, anchor="mm")
                name_x = 174.0
            else:
                name_x = 112.0

            max_name_w = 374.0 - name_x
            nf, ntxt = fit_text(draw, nick_raw, max_name_w, lambda sz: load_display_font(sz, semibold=True), 19, 12)
            draw_text_vc(draw, name_x, yc, ntxt, nf, COL_INK, anchor="lm")

            bar_h = 18.0
            draw_skew_bar(
                canvas,
                386.0,
                yc - bar_h / 2.0,
                350.0,
                bar_h,
                share_pct / 100.0,
                bar_col,
                scale=1,
                supersample=2,
                segments=16,
                gap_1x=3.5,
                skew_1x=6.0,
                glow_alpha=50 if is_mvp else 30,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 818, yc - 9, f"{fmt_num(share_pct)}%", f_pct, COL_MVP_GOLD if is_mvp else COL_INK, anchor="rm")
            draw_text_vc(draw, 818, yc + 12, f"{fmt_num(damage_val)} DMG", f_dmg, COL_MUTED, anchor="rm")

            draw_text_vc(draw, 990, yc, f"+{ess_gain} [ESSENCE]", f_gain, COL_ESSENCE_TEAL, anchor="rm")
            draw_text_vc(draw, 1124, yc, f"+{fmt_num(exp_gain)} [EXP]", f_exp_gain, COL_EXP_SILVER, anchor="rm")

    # 4. LAST-HIT DROPS BOX
    draw_chamfer_panel(
        canvas,
        (58, 552, 1142, 628),
        scale=1,
        supersample=2,
        bev_1x=9,
        fill=COL_MODULE_BG,
        outline=with_alpha(COL_MVP_GOLD, 160) if cleaned_drops else COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    _draw_icon_aa(canvas, "crosshair", 86, 578, 18, COL_MVP_GOLD)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 108, 578, "[LAST-HIT DROPS]", load_mono_font(12, bold=True), COL_MVP_GOLD, anchor="lm")
    draw_text_vc(draw, 1122, 578, f"FINISHING BLOW  {last_hitter}", load_mono_font(11, bold=True), COL_NEUTRAL_INK, anchor="rm")

    if cleaned_drops:
        drops_line = "  ·  ".join(cleaned_drops)
        df, dtxt = fit_text(draw, drops_line, 1012, lambda sz: load_display_font(sz, semibold=True), 18, 12)
        draw_text_vc(draw, 108, 606, dtxt, df, COL_INK, anchor="lm")
    else:
        draw_text_vc(draw, 108, 606, "No rare drops extracted.", load_mono_font(13, bold=False), COL_MUTED, anchor="lm")

    return render_webp_bytes(canvas, quality=90, method=0)


def build_assault_chart_fallback_text(data: dict) -> str:
    """Build a clean Section 0 V2 TextDisplay fallback (ZERO ASCII box borders)."""
    lair_name = str(data.get("lair_name") or "Unknown Lair")
    zone = str(data.get("zone") or "wild").upper()
    mode = str(data.get("mode") or "SOLO").upper()
    duration_sec = float(data.get("duration_sec", 0))
    essence_pool = int(data.get("essence_pool", 0))
    exp_pool = float(data.get("exp_pool", 0.0))
    total_damage = float(data.get("total_damage", 0.0))
    members = list(data.get("members") or [])[:5]
    last_hitter = str(data.get("last_hitter") or "Hero")
    raw_drops = list(data.get("boss_drops") or [])
    cleaned_drops = [d for d in (_clean_drop_entry(item) for item in raw_drops) if d]

    lines = [
        f"## [ASSAULT CLEARED] {lair_name}",
        f"`[{mode}]` • `{zone}` • Clear Time `{format_mm_ss(duration_sec)}`",
        f"**[ESSENCE] Pool** `{essence_pool:,}` • **Boss [EXP]** `+{fmt_num(exp_pool)}` • **Total Damage** `{fmt_num(total_damage)}`",
    ]
    if members:
        lines.append("")
        for idx, member in enumerate(members):
            rank = int(member.get("rank", idx + 1))
            is_mvp = bool(member.get("is_mvp")) or rank == 1
            mvp_tag = "[MVP] " if is_mvp else ""
            nick = str(member.get("nickname") or "Unknown")
            pct = fmt_num(float(member.get("share_pct", 0.0)))
            dmg = fmt_num(float(member.get("damage", 0.0)))
            ess = int(member.get("essence", 0))
            exp = fmt_num(float(member.get("exp", 0.0)))
            lines.append(f"{rank}. {mvp_tag}**{nick}** — `{pct}%` ({dmg} DMG) -> `+{ess} [ESSENCE]`, `+{exp} [EXP]`")
    else:
        lines.append("\n[NO DAMAGE DATA]")

    drops_str = ", ".join(cleaned_drops) if cleaned_drops else "No rare drops extracted."
    lines.append(f"\n**[LAST-HIT DROPS]** ({last_hitter}) {drops_str}")
    return "\n".join(lines)


def build_assault_victory_view(
    data: dict,
    chart_bytes: bytes | None,
    *,
    close_sec: int,
) -> SingleCardView:
    """Wrap the rendered damage chart (or its clean V2 TextDisplay fallback) in a SingleCardView."""
    lair_name = str(data.get("lair_name") or "Unknown Lair")
    meta_text = f"-# Thread closes in {format_duration_human(close_sec)}."
    if chart_bytes is not None:
        return SingleCardView(
            ASSAULT_CHART_FILENAME,
            description=f"[ASSAULT CLEARED] {lair_name}",
            meta_text=meta_text,
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
    return SingleCardView(
        None,
        fallback_text=build_assault_chart_fallback_text(data),
        meta_text=meta_text,
        accent_color=ACCENT_ALIVE,
        timeout=None,
    )
