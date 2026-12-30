"""Pillow renderer and Section 0 copy/view builders for Tier 1B onboarding & core screens.

Covers:
- /initialize Step 1 (Class Selection) & Step 2 (Starter Companion)
- /level_up card (1200x500 .webp) & fallback
- #forest expansion poll & unlock
- /hub_heal hearth rest
- /help tactical index (zero-Pillow TacticalPanelView)

Design reference: docs/ui/TIER1_ONBOARDING_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Must never import cogs/.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Sequence

from PIL import Image, ImageDraw, ImageOps

from core.config import get_config, load_json
from core.paths import PETS_FILE
from core.ui_render import (
    COL_ATK_RED,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_ESSENCE_TEAL,
    COL_HP_ICE,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_FRAME,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_SUBROW_BG,
    COL_VOID,
    clean_item_name,
    draw_chamfer_panel,
    draw_text_vc,
    fit_text,
    fmt_num,
    get_cached_plate,
    get_glow_dot_sprite,
    get_icon_sprite,
    load_display_font,
    load_mono_font,
    load_narrator_italic_font,
    render_webp_bytes,
    resolve_ui_backdrop_path,
)
from services.ui_v2 import ACCENT_NEUTRAL, TacticalPanelView, format_duration_human

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS & FILENAMES
# ==============================================================================

LEVEL_UP_CARD_W, LEVEL_UP_CARD_H = 1200, 500
LEVEL_UP_CARD_FILENAME = "level_up.webp"


# ==============================================================================
# INTERNAL HELPERS & SHARED LRU BASE PLATE
# ==============================================================================


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


def _clean_nick(nickname: str | None) -> str:
    raw = str(nickname or "").strip()
    return raw.upper() if raw else "UNKNOWN"


def _clean_class_tag(class_name: str | None) -> str:
    raw = str(class_name or "UNKNOWN").strip("[] ").upper()
    return raw or "UNKNOWN"


def _get_level_up_plate() -> Image.Image:
    backdrop_path = resolve_ui_backdrop_path("profile_backdrop")
    key = f"onboarding_level_up_500:{backdrop_path or 'void'}"

    def _build() -> Image.Image:
        canvas: Image.Image | None = None
        if backdrop_path and os.path.isfile(backdrop_path):
            try:
                with Image.open(backdrop_path) as img:
                    canvas = ImageOps.fit(
                        img.convert("RGBA"),
                        (LEVEL_UP_CARD_W, LEVEL_UP_CARD_H),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
            except OSError:
                logger.warning("Unable to load level-up card backdrop at %s", backdrop_path)
        if canvas is None:
            canvas = Image.new("RGBA", (LEVEL_UP_CARD_W, LEVEL_UP_CARD_H), COL_VOID)

        canvas.alpha_composite(Image.new("RGBA", (LEVEL_UP_CARD_W, LEVEL_UP_CARD_H), (6, 8, 12, 118)))
        draw_chamfer_panel(
            canvas,
            (36, 28, LEVEL_UP_CARD_W - 36, LEVEL_UP_CARD_H - 28),
            scale=1,
            supersample=2,
            bev_1x=(0, 16, 0, 14),
            fill=COL_PANEL_BG,
            outline=COL_BORDER,
            outline_w_1x=1.5,
        )
        return canvas

    return get_cached_plate(key, _build)


def _draw_neutral_pill(
    canvas: Image.Image,
    x1: float,
    cy: float,
    text: str,
    *,
    width: float = 160.0,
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
        outline=COL_NEUTRAL_FRAME,
        outline_w_1x=1.3,
    )
    draw = ImageDraw.Draw(canvas)
    fnt, fitted = fit_text(draw, text, width - 20.0, lambda sz: load_mono_font(sz, bold=True), 13, 10)
    draw_text_vc(draw, (x0 + x1) / 2.0, cy, fitted, fnt, COL_NEUTRAL_INK, anchor="mm")
    return x0


# ==============================================================================
# /level_up PILLOW CARD RENDERER (1200x500 WEBP)
# ==============================================================================


def render_level_up_card(
    nickname: str,
    level: int,
    class_name: str,
    hp_bonus: int | float = 0,
    pending_rewards: int = 1,
    *,
    hp_max: int | float | None = None,
    reopened: bool = False,
) -> bytes:
    """Render the /level_up card (1200x500 WebP).

    Section 0 compliance:
    - [LVL] without leading zero (e.g. '2', '9').
    - [CLASS] strictly neutral (no class colors).
    - +[HP] in flat ice-blue (#8CE0FF), zero decorative plus-cross.
    """
    canvas = _get_level_up_plate()
    lvl_str = str(max(1, int(level)))
    class_tag = f"[{_clean_class_tag(class_name)}]"
    header_tag = "[UNCLAIMED REWARD]" if reopened else "[LEVEL UP]"
    pending_count = max(0, int(pending_rewards))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([36, 48, 42, 452], fill=COL_NEUTRAL_FRAME)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.5, COL_NEUTRAL_INK, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=10),
        78,
        72,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 72, header_tag, load_mono_font(16, bold=True), COL_NEUTRAL_INK, anchor="lm")

    pill_w = max(136.0, float(draw.textlength(class_tag, font=load_mono_font(13, bold=True))) + 38.0)
    _draw_neutral_pill(canvas, 1132, 72, class_tag, width=min(280.0, pill_w), height=34.0)

    draw = ImageDraw.Draw(canvas)
    draw.line([(68, 106), (1132, 106)], fill=COL_BORDER_SOFT, width=1)

    # Left [LVL] badge (neutral, zero leading zero)
    draw_chamfer_panel(
        canvas,
        (68, 128, 252, 274),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_NEUTRAL_FRAME,
        outline_w_1x=1.4,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 160, 154, "[LVL]", load_mono_font(14, bold=True), COL_MUTED, anchor="mm")
    lvl_font, lvl_fit = fit_text(draw, lvl_str, 150, lambda sz: load_display_font(sz, semibold=False), 62, 30)
    draw_text_vc(draw, 160, 218, lvl_fit, lvl_font, COL_INK, anchor="mm")

    # Right hero block: nickname + +[HP] ice-blue bonus
    nick_font, nick_txt = fit_text(draw, _clean_nick(nickname), 840, lambda sz: load_display_font(sz, semibold=False), 40, 20)
    draw_text_vc(draw, 282, 166, nick_txt, nick_font, COL_INK, anchor="lm")

    if not reopened and float(hp_bonus) > 0:
        bonus_txt = f"+{fmt_num(hp_bonus)} [HP]"
        draw_text_vc(draw, 282, 224, bonus_txt, load_display_font(28, semibold=False), COL_HP_ICE, anchor="lm")
        if hp_max is not None:
            draw_text_vc(
                draw,
                1132,
                224,
                f"MAX {fmt_num(hp_max)} HP",
                load_mono_font(15, bold=False),
                COL_MUTED,
                anchor="rm",
            )
    else:
        draw_text_vc(
            draw,
            282,
            224,
            "Select an unclaimed reward.",
            load_narrator_italic_font(22),
            COL_NEUTRAL_INK,
            anchor="lm",
        )

    # Bottom [REWARD] preview strip
    draw_chamfer_panel(
        canvas,
        (68, 300, 1132, 444),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 326, "[REWARD]", load_mono_font(14, bold=True), COL_MUTED, anchor="lm")
    draw_text_vc(draw, 1106, 326, f"{pending_count} PENDING", load_mono_font(14, bold=True), COL_NEUTRAL_INK, anchor="rm")

    cells = (
        ("sword", "[ATK]", "+2", COL_ATK_RED),
        (None, "[HP]", "+10", COL_HP_ICE),
        ("diamond", "[ESSENCE]", "+200", COL_ESSENCE_TEAL),
    )
    cell_x0 = 94.0
    cell_gap = 18.0
    cell_w = (1106.0 - 94.0 - cell_gap * 2.0) / 3.0
    for idx, (icon_kind, tag, val, col) in enumerate(cells):
        cx0 = cell_x0 + idx * (cell_w + cell_gap)
        cx1 = cx0 + cell_w
        cy_mid = 386.0
        draw_chamfer_panel(
            canvas,
            (cx0, 348, cx1, 424),
            scale=1,
            supersample=2,
            bev_1x=7,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.1,
        )
        tx = cx0 + 22.0
        if icon_kind is not None:
            _paste_centered(canvas, get_icon_sprite(icon_kind, 18, col), tx + 8.0, cy_mid)
            tx += 28.0
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, tx, cy_mid, tag, load_mono_font(15, bold=True), col, anchor="lm")
        draw_text_vc(draw, cx1 - 22.0, cy_mid, val, load_display_font(24, semibold=False), col, anchor="rm")

    return render_webp_bytes(canvas, quality=90)


# ==============================================================================
# SECTION 0 TEXT & FALLBACK BUILDERS (NO EMOJIS, NO SYS.LOG, SINGLE-LINE C2)
# ==============================================================================


def build_level_up_fallback_text(
    nickname: str,
    level: int,
    class_name: str,
    hp_bonus: int | float = 0,
    pending_rewards: int = 1,
    *,
    reopened: bool = False,
) -> str:
    lvl = max(1, int(level))
    class_tag = f"[{_clean_class_tag(class_name)}]"
    header = f"**[UNCLAIMED REWARD]** — {_clean_nick(nickname)}" if reopened else f"**[LEVEL UP]** — {_clean_nick(nickname)}"
    lines = [header, f"`[LVL]` `{lvl}` • `{class_tag}`"]
    if not reopened and float(hp_bonus) > 0:
        lines.append(f"`[HP]` `+{fmt_num(hp_bonus)} [HP]`")
    lines.append(f"`[REWARD]` `{max(0, int(pending_rewards))} PENDING`")
    return "\n".join(lines)


def build_init_step1_narrator_text(nickname: str) -> str:
    return "SELECT. NOW, MAKE YOUR CHOICE."


def build_init_step1_details_text(nickname: str) -> str:
    return f"Vessel: **{nickname}**"


def build_init_step1_fallback_text(nickname: str) -> str:
    return f"**{nickname}**\nSELECT. NOW, MAKE YOUR CHOICE."


def build_starter_pet_narrator_text(
    nickname: str,
    *,
    class_name: str | None = None,
    from_sanctuary: bool = False,
) -> str:
    if from_sanctuary or not class_name:
        return f"{nickname} requires a bound companion before entering the [SANCTUARY]."
    return f"{nickname} stands bound as [{_clean_class_tag(class_name)}]. Choose an elemental companion for the [SANCTUARY]."


def build_starter_pet_details_text(
    *,
    nickname: str,
    class_name: str | None = None,
    hp_max: int | float | None = None,
    starting_weapon: str | None = None,
    show_roster: bool = False,
) -> str:
    if show_roster:
        pets_db = load_json(PETS_FILE)
        lines = [f"Companion pact required for **{nickname}**."]
        for pet_id, info in pets_db.items():
            if not info.get("is_starter", False):
                continue
            name = info.get("name", pet_id)
            element = info.get("element", "Neutral")
            arch = info.get("archetype", "Standard")
            lines.append(f"• **{name}** — {element} · {arch}")
        return "\n".join(lines)

    run_dur = format_duration_human(get_config().get("pet_run_duration_sec", 600))
    parts: list[str] = []
    if class_name:
        parts.append(f"**[CLASS]** [{_clean_class_tag(class_name)}]")
    if hp_max is not None:
        parts.append(f"**[HP]** {fmt_num(hp_max)}")
    if starting_weapon:
        parts.append(f"**[MAIN-HAND]** {clean_item_name(starting_weapon)}")
    lines = [" • ".join(parts)] if parts else []
    if class_name and _clean_class_tag(class_name) == "WARRIOR":
        lines.append("**[SKILL]** /slay — double [ATK] against your [TARGET].")
    lines.append(f"Choose a companion for your private [SANCTUARY] ({run_dur} Survivor runs).")
    return "\n".join(lines)


def build_starter_pact_narrator_text(nickname: str, pet_name: str) -> str:
    return f"{nickname} seals a pact with {pet_name}. The [SANCTUARY] opens inside the [HUB]."


def build_starter_pact_details_text(
    pet_info: dict,
    thread_ref: str,
    extra_err: str | None = None,
) -> str:
    name = pet_info.get("name", "Companion")
    tier = pet_info.get("tier", "[TIER-SUPER]")
    element = pet_info.get("element", "Neutral")
    arch = pet_info.get("archetype", "Standard")
    weapon_name = pet_info.get("weapon_name", "Basic Strike")
    weapon_desc = pet_info.get("weapon_desc", "")
    lines = [
        f"**{name}** `{tier}`",
        f"Element: `{element}` • Archetype: `{arch}`",
        f"Technique: **{weapon_name}** — *{weapon_desc}*" if weapon_desc else f"Technique: **{weapon_name}**",
        f"**[SANCTUARY]** {thread_ref}",
    ]
    if extra_err:
        lines.append(f"*(Note: {extra_err})*")
    return "\n".join(lines)


def build_starter_pact_fallback_text(
    nickname: str,
    pet_info: dict,
    thread_ref: str,
    extra_err: str | None = None,
) -> str:
    pet_name = pet_info.get("name", "Companion")
    return f"**[SANCTUARY]** — {nickname} bound **{pet_name}**.\n{build_starter_pact_details_text(pet_info, thread_ref, extra_err)}"


def build_forest_poll_narrator_text(req_players: int) -> str:
    req = max(1, int(req_players))
    return f"The perimeter beyond the [HUB] shifts. {req} [PLAYERS] are required to open the path to the [FOREST]."


def build_forest_poll_details_text(joined_users: Sequence[str], req_players: int) -> str:
    req = max(1, int(req_players))
    lines = [f"**[FOREST]** Expansion: `{len(joined_users)} / {req}`"]
    if joined_users:
        mentions = ", ".join(f"<@{uid}>" for uid in joined_users)
        lines.append(f"Joined: {mentions}")
    return "\n".join(lines)


def build_forest_unlocked_narrator_text() -> str:
    return "The thorny barrier gives way. The [FOREST] is now open beyond the [HUB]."


def build_forest_unlocked_details_text(joined_users: Sequence[str], channel_ref: str) -> str:
    mentions = ", ".join(f"<@{uid}>" for uid in joined_users) if joined_users else "[PLAYERS]"
    return f"**[FOREST]** unlocked by {mentions}.\nPath open: {channel_ref}"


def build_forest_fallback_text(text: str) -> str:
    return f"**[FOREST]**\n*{text}*"


def build_hub_heal_narrator_text(nickname: str, hp_max: int | float) -> str:
    return f"{nickname} rests by the hearth of the [HUB]. Every wound fades to {fmt_num(hp_max)} HP."


def build_hub_heal_details_text(
    hp_max: int | float,
    next_ts: int,
    *,
    burned: bool = False,
) -> str:
    hp_txt = fmt_num(hp_max)
    text = f"`[HP]` `{hp_txt} / {hp_txt}` • Next rest <t:{int(next_ts)}:R>"
    if burned:
        text += "\n*Burning...*"
    return text


def build_hub_heal_fallback_text(
    nickname: str,
    hp_max: int | float,
    *,
    burned: bool = False,
) -> str:
    hp_txt = fmt_num(hp_max)
    lines = [
        f"**[HUB]** — {_clean_nick(nickname)}",
        f"`[HP]` `{hp_txt} / {hp_txt}`",
    ]
    if burned:
        lines.append("*Burning...*")
    return "\n".join(lines)


# ==============================================================================
# /help ZERO-PILLOW TACTICAL PANEL VIEW
# ==============================================================================


def build_help_view() -> TacticalPanelView:
    """Build the minimal Section 0 /help TacticalPanelView with live durations from get_config()."""
    cfg = get_config()
    assault_dur = format_duration_human(cfg.get("assault_duration_sec", 600))
    explore_dur = format_duration_human(cfg.get("explore_duration_sec", 7200))
    survivor_dur = format_duration_human(cfg.get("pet_run_duration_sec", 600))

    hub_section = (
        "### [HUB]\n"
        "• `/profile` — Inspect `[CLASS]`, `[HP]`, `[EXP]`, and `[EQUIPMENT]`.\n"
        "• `/interact` — Open a private thread with an unlocked entity (try `[GUIDE]`).\n"
        "• `/build` — Contribute `[MATERIAL]` or `[ESSENCE]` to construct public facilities.\n"
        "• `/quest` & `/craft` — Use the commission board and crafting station once built.\n"
        "• `/hub_heal` — Rest at the hearth to restore `100% [HP]`."
    )
    wild_section = (
        "### [FOREST] & [CAVE]\n"
        "• `/search` & `/gather` — Scavenge items and harvest `[MATERIAL]`.\n"
        "• **Wild Encounters & `[EVENTS]`** — Fight hostile entities in channels or event threads.\n"
        f"• `/assault` — Launch a `{assault_dur}` incursion into a monster lair (`SOLO` or `[PARTY]`).\n"
        f"• `/explore` — Begin a `{explore_dur}` deep expedition."
    )
    sanctuary_section = (
        "### [SANCTUARY] & [PARTY]\n"
        f"• `/sanctuary` — Enter your private thread to upgrade your companion and run `{survivor_dur}` Survivor sessions.\n"
        "• `/party` — Form or manage a group with other `[PLAYERS]`."
    )

    return TacticalPanelView(
        title="[HELP]",
        body='> *"This is the basic command index for [PLAYERS]. Type `/` to inspect each command."* — **[GUIDE]**',
        sections=[hub_section, wild_section, sanctuary_section],
        footer="Type / to explore available commands.",
        accent_color=ACCENT_NEUTRAL,
        timeout=None,
    )
