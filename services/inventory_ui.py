"""Pillow renderers and Discord Components V2 UI for /inventory, /storage, and /info.

Design reference: docs/ui/INVENTORY_CARD_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Must never import from cogs/.
"""
from __future__ import annotations

import io
import logging
import os

import discord
from PIL import Image, ImageDraw, ImageOps

from core.config import load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.paths import DB_FILE, ITEMS_FILE
from core.ui import EMOJI_ESSENCE, EMOJI_HUB, EMOJI_STORAGE
from core.ui_render import (
    COL_ASH,
    COL_ATK_RED,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_CRIMSON,
    COL_DEF_BLUE,
    COL_DIM,
    COL_EMERALD,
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
    get_tier_pip_sprite,
    load_display_font,
    load_mono_font,
    render_webp_bytes,
    resolve_ui_backdrop_path,
    run_render_job,
    with_alpha,
)
from models.player import Player
from services.down import check_player_can_act
from services.ui_v2 import ACCENT_NEUTRAL, SingleCardView, _OwnedLayoutView

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS, FILENAMES & CONSTANTS
# ==============================================================================

INVENTORY_CARD_W, INVENTORY_CARD_H = 1200, 675
STORAGE_CARD_W, STORAGE_CARD_H = 1200, 675
INFO_CARD_W, INFO_CARD_H = 1200, 500

INVENTORY_CARD_FILENAME = "inventory.webp"
STORAGE_CARD_FILENAME = "storage.webp"
INFO_CARD_FILENAME = "item_info.webp"

INVENTORY_TABS = ("INVENTORY", "EQUIPMENT", "MATERIAL", "CURRENCIES")
STORAGE_TABS = ("STANDARD", "MATERIAL")

STANDARD_MAX_SLOTS = 12
MATERIAL_MAX_SLOTS = 18
MATERIAL_STACK_CAP = 9
CONSUMABLE_STACK_CAP = 99

SLOT_SPECS = (
    ("[MAIN-HAND]", "sword"),
    ("[OFF-HAND]", "shield"),
    ("[HEAD]", "helmet"),
    ("[BODY]", "chestplate"),
    ("[ARMS]", "gauntlet"),
    ("[LEGS]", "leggings"),
    ("[FEET]", "boots"),
)
SLOT_ICON_MAP = dict(SLOT_SPECS)

_STANDARD_TYPES = ("[WEAPON]", "[ARMOR]", "[CONSUMABLE]")
_MATERIAL_TYPES = ("[MATERIAL]",)

# ==============================================================================
# SHARED HELPERS & PLATE CACHE (NO LOCAL @lru_cache)
# ==============================================================================


def normalize_inventory_tab(tab: str | None) -> str:
    value = str(tab or "INVENTORY").strip("[] ").upper()
    return value if value in INVENTORY_TABS else "INVENTORY"


def normalize_storage_tab(tab: str | None) -> str:
    value = str(tab or "STANDARD").strip("[] ").upper()
    if value == "INVENTORY":
        return "STANDARD"
    return value if value in STORAGE_TABS else "STANDARD"


def resolve_item_icon(item_info: dict | None) -> str:
    info = item_info or {}
    slot = str(info.get("slot") or "")
    if slot in SLOT_ICON_MAP:
        return SLOT_ICON_MAP[slot]
    item_type = str(info.get("type") or "")
    if item_type == "[WEAPON]":
        return "sword"
    if item_type == "[ARMOR]":
        return "shield"
    if item_type in ("[MATERIAL]", "[CONSUMABLE]", "[ESSENCES]"):
        return "diamond"
    return "crosshair"


def resolve_tier_color(tier: str | None, item_type: str | None = None) -> tuple[int, int, int, int]:
    if item_type == "[ESSENCES]" or tier == "[TIER-X]":
        return COL_ESSENCE_TEAL
    return TIER_COLORS.get(str(tier or ""), COL_ASH)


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
    """Draw a vector icon via core.ui_render.draw_icon on a local 2x patch and composite anti-aliased."""
    ss = 2
    side = int(size_1x) + 6
    side += side % 2
    patch = Image.new("RGBA", (side * ss, side * ss), (0, 0, 0, 0))
    draw_icon(ImageDraw.Draw(patch), kind, side * ss / 2.0, side * ss / 2.0, size_1x, color, scale=ss)
    icon_img = patch.resize((side, side), Image.Resampling.LANCZOS)
    _paste_centered(canvas, icon_img, cx, cy)


def _clean_nick(nickname: str | None) -> str:
    raw = str(nickname or "").strip()
    return raw.upper() if raw else "UNKNOWN"


def _fmt_thousands(value: int | float) -> str:
    rounded = round(float(value), 1)
    if rounded == 0.0:
        return "0"
    if rounded.is_integer():
        return f"{int(rounded):,}"
    return f"{rounded:,.1f}"


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width_px: float,
    max_lines: int = 3,
) -> list[str]:
    words = str(text or "").split()
    if not words:
        return ["No description available."]

    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width_px:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) == max_lines - 1:
                break

    used_words = len(" ".join(lines).split()) if lines else 0
    if len(lines) == max_lines - 1:
        remaining = " ".join(words[used_words:])
        _, fitted = fit_text(draw, remaining, max_width_px, lambda _sz: font, 16, 16)
        lines.append(fitted)
    else:
        _, fitted = fit_text(draw, current, max_width_px, lambda _sz: font, 16, 16)
        lines.append(fitted)
    return lines[:max_lines]


def _get_card_plate(width: int, height: int, cache_prefix: str) -> Image.Image:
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
                logger.warning("Unable to load inventory card backdrop at %s", backdrop_path)
        if canvas is None:
            canvas = Image.new("RGBA", (width, height), COL_VOID)

        canvas.alpha_composite(Image.new("RGBA", (width, height), (6, 8, 12, 118)))
        draw_chamfer_panel(
            canvas,
            (34, 28, width - 34, height - 28),
            scale=1,
            supersample=2,
            bev_1x=(0, 16, 0, 14),
            fill=COL_PANEL_BG,
            outline=COL_BORDER,
            outline_w_1x=1.5,
        )
        return canvas

    return get_cached_plate(key, _build)


def _draw_tab_pills(
    canvas: Image.Image,
    tabs: tuple[str, ...],
    active_tab: str,
    *,
    x0: float = 68.0,
    y0: float = 104.0,
    pill_h: float = 34.0,
    gap: float = 12.0,
    pill_w: float = 148.0,
) -> None:
    f_tab = load_mono_font(12, bold=True)
    for idx, tab in enumerate(tabs):
        px0 = x0 + idx * (pill_w + gap)
        px1 = px0 + pill_w
        is_active = tab == active_tab
        draw_chamfer_panel(
            canvas,
            (px0, y0, px1, y0 + pill_h),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_MODULE_BG if is_active else COL_SUBROW_BG,
            outline=COL_NEUTRAL_FRAME if is_active else COL_BORDER_SOFT,
            outline_w_1x=1.4 if is_active else 1.0,
        )
        draw = ImageDraw.Draw(canvas)
        if is_active:
            draw.line([(px0 + 8, y0 + pill_h - 3), (px1 - 8, y0 + pill_h - 3)], fill=COL_INK, width=2)
        draw_text_vc(
            draw,
            (px0 + px1) / 2.0,
            y0 + pill_h / 2.0,
            f"[{tab}]",
            f_tab,
            COL_INK if is_active else COL_MUTED,
            anchor="mm",
        )


def _draw_capacity_strip(
    canvas: Image.Image,
    used: int,
    max_slots: int,
    *,
    label: str = "SLOTS",
    right_badge: str | None = None,
    cap_tag: str | None = None,
) -> None:
    x0, y0, x1, y1 = 68.0, 154.0, 1132.0, 212.0
    is_full = used >= max_slots
    bar_col = COL_CRIMSON if is_full else COL_NEUTRAL_INK
    ratio = max(0.0, min(1.0, used / max(1, max_slots)))

    draw_chamfer_panel(
        canvas,
        (x0, y0, x1, y1),
        scale=1,
        supersample=2,
        bev_1x=8,
        fill=COL_MODULE_BG,
        outline=with_alpha(COL_CRIMSON, 170) if is_full else COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    f_lbl = load_mono_font(13, bold=True)
    cap_txt = f"{used} / {max_slots} {label}"
    if cap_tag:
        cap_txt = f"{cap_txt}  •  {cap_tag}"
    draw_text_vc(draw, x0 + 20, (y0 + y1) / 2.0, cap_txt, f_lbl, COL_CRIMSON if is_full else COL_INK, anchor="lm")

    bar_x = 408.0
    bar_w = 560.0 if right_badge else 700.0
    draw_skew_bar(
        canvas,
        bar_x,
        y0 + 16,
        bar_w,
        26,
        ratio,
        bar_col,
        scale=1,
        supersample=2,
        segments=max_slots,
        gap_1x=4.0,
        skew_1x=6.0,
        glow_alpha=45 if is_full else 0,
    )
    if right_badge:
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, x1 - 20, (y0 + y1) / 2.0, right_badge, load_mono_font(13, bold=True), COL_NEUTRAL_INK, anchor="rm")


def _draw_slot_grid(
    canvas: Image.Image,
    slots: list[dict],
    *,
    cols: int,
    rows: int,
    max_slots: int,
    is_material: bool = False,
) -> None:
    gx0, gy0 = 68.0, 228.0
    total_w = 1064.0
    total_h = 392.0
    gap_x = 16.0 if cols == 2 else 14.0
    gap_y = 12.0 if rows == 6 else 14.0
    cell_w = (total_w - gap_x * (cols - 1)) / cols
    cell_h = (total_h - gap_y * (rows - 1)) / rows

    if not slots:
        draw_chamfer_panel(
            canvas,
            (gx0, gy0, gx0 + total_w, gy0 + total_h),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, gx0 + total_w / 2.0, gy0 + total_h / 2.0 - 10, "[EMPTY]", load_mono_font(18, bold=True), COL_DIM, anchor="mm")
        sub = "No materials stored." if is_material else "No standard items stored."
        draw_text_vc(draw, gx0 + total_w / 2.0, gy0 + total_h / 2.0 + 20, sub, load_mono_font(13, bold=False), COL_MUTED, anchor="mm")
        return

    f_tier = load_mono_font(11, bold=True)
    f_qty = load_mono_font(12, bold=True)
    f_empty = load_mono_font(11, bold=True)

    for idx in range(max_slots):
        r = idx // cols
        c = idx % cols
        cx0 = gx0 + c * (cell_w + gap_x)
        cy0 = gy0 + r * (cell_h + gap_y)
        cx1 = cx0 + cell_w
        cy1 = cy0 + cell_h
        cy_mid = (cy0 + cy1) / 2.0

        if idx < len(slots):
            entry = slots[idx]
            tier = str(entry.get("tier") or "[TIER-0]")
            t_col = resolve_tier_color(tier, entry.get("type"))
            draw_chamfer_panel(
                canvas,
                (cx0, cy0, cx1, cy1),
                scale=1,
                supersample=2,
                bev_1x=7,
                fill=COL_MODULE_BG,
                outline=with_alpha(t_col, 130) if entry.get("is_full") else COL_BORDER_SOFT,
                outline_w_1x=1.2,
            )
            _paste_centered(canvas, get_tier_pip_sprite(t_col, True), cx0 + 18, cy_mid)
            tx = cx0 + 36
            if not is_material:
                _draw_icon_aa(canvas, str(entry.get("icon") or "diamond"), cx0 + 44, cy_mid, 16, COL_NEUTRAL_INK)
                tx = cx0 + 64

            draw = ImageDraw.Draw(canvas)
            qty = int(entry.get("qty", 1))
            right_parts: list[tuple[str, tuple[int, int, int, int]]] = []
            if entry.get("is_full") and is_material:
                right_parts.append(("[FULL]", COL_CRIMSON))
            if qty > 1 or is_material:
                right_parts.append((f"x{qty}", COL_INK))
            if not is_material:
                right_parts.append((tier, t_col))

            rx = cx1 - 14.0
            for txt, col in right_parts:
                w = draw.textbbox((0, 0), txt, font=f_qty if txt.startswith("x") else f_tier)[2]
                draw_text_vc(draw, rx, cy_mid, txt, f_qty if txt.startswith("x") else f_tier, col, anchor="rm")
                rx -= w + 10.0

            max_name_w = max(60.0, rx - tx - 6.0)
            nm_font, nm_txt = fit_text(
                draw,
                str(entry.get("clean_name") or clean_item_name(entry.get("item_name"))),
                max_name_w,
                lambda sz: load_display_font(sz, semibold=True),
                17 if cols == 2 else 15,
                11,
            )
            draw_text_vc(draw, tx, cy_mid, nm_txt, nm_font, COL_INK, anchor="lm")
        else:
            draw_chamfer_panel(
                canvas,
                (cx0, cy0, cx1, cy1),
                scale=1,
                supersample=2,
                bev_1x=7,
                fill=with_alpha(COL_SUBROW_BG, 145),
                outline=with_alpha(COL_BORDER_SOFT, 140),
                outline_w_1x=1.0,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, cx0 + 18, cy_mid, "[EMPTY]", f_empty, with_alpha(COL_DIM, 160), anchor="lm")


# ==============================================================================
# SLOT EXPANSION & SNAPSHOT BUILDERS (1:1 PARITY WITH models/player.py)
# ==============================================================================


def expand_standard_slots(container: dict[str, int], items_db: dict) -> list[dict]:
    slots: list[dict] = []
    for item_name, raw_qty in container.items():
        qty = int(raw_qty or 0)
        if qty <= 0:
            continue
        info = items_db.get(item_name, {})
        item_type = str(info.get("type") or "[UNKNOWN]")
        if item_type not in _STANDARD_TYPES:
            continue
        tier = str(info.get("tier") or "[TIER-0]")
        icon = resolve_item_icon(info)
        cleaned = clean_item_name(item_name)
        max_stack = CONSUMABLE_STACK_CAP if item_type == "[CONSUMABLE]" else 1
        full_stacks, remainder = divmod(qty, max_stack)
        for _ in range(full_stacks):
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "type": item_type,
                    "tier": tier,
                    "icon": icon,
                    "qty": max_stack,
                    "is_full": max_stack > 1 and max_stack == CONSUMABLE_STACK_CAP,
                }
            )
        if remainder > 0:
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "type": item_type,
                    "tier": tier,
                    "icon": icon,
                    "qty": remainder,
                    "is_full": False,
                }
            )
    return slots


def expand_material_slots(container: dict[str, int], items_db: dict) -> list[dict]:
    slots: list[dict] = []
    for item_name, raw_qty in container.items():
        qty = int(raw_qty or 0)
        if qty <= 0:
            continue
        info = items_db.get(item_name, {})
        item_type = str(info.get("type") or "[UNKNOWN]")
        if item_type not in _MATERIAL_TYPES:
            continue
        tier = str(info.get("tier") or "[TIER-0]")
        cleaned = clean_item_name(item_name)
        full_stacks, remainder = divmod(qty, MATERIAL_STACK_CAP)
        for _ in range(full_stacks):
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "type": item_type,
                    "tier": tier,
                    "icon": "diamond",
                    "qty": MATERIAL_STACK_CAP,
                    "is_full": True,
                }
            )
        if remainder > 0:
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "type": item_type,
                    "tier": tier,
                    "icon": "diamond",
                    "qty": remainder,
                    "is_full": False,
                }
            )
    return slots


def collect_currencies(inventory: dict[str, int], items_db: dict) -> list[dict]:
    currencies: list[dict] = []
    for item_name, raw_qty in inventory.items():
        qty = int(raw_qty or 0)
        if qty < 0:
            continue
        info = items_db.get(item_name, {})
        item_type = str(info.get("type") or "[UNKNOWN]")
        if item_type == "[ESSENCES]" or item_name == "[ESSENCE]":
            currencies.append(
                {
                    "item_name": item_name,
                    "clean_name": clean_item_name(item_name),
                    "type": item_type,
                    "tier": str(info.get("tier") or "[TIER-X]"),
                    "qty": qty,
                }
            )
    currencies.sort(key=lambda c: (0 if c["item_name"] == "[ESSENCE]" else 1, c["clean_name"]))
    return currencies


def build_inventory_snapshot(player: Player, items_db: dict) -> dict:
    equipped_rows: list[dict] = []
    for slot_key, icon_kind in SLOT_SPECS:
        item_name = player.equipped.get(slot_key)
        info = items_db.get(item_name, {}) if item_name else {}
        stats = info.get("stats", {}) if isinstance(info.get("stats"), dict) else {}
        equipped_rows.append(
            {
                "slot": slot_key,
                "icon": icon_kind,
                "item_name": item_name,
                "clean_name": clean_item_name(item_name) if item_name else "[EMPTY]",
                "type": str(info.get("type") or "[UNKNOWN]") if item_name else None,
                "tier": str(info.get("tier") or "[TIER-0]") if item_name else None,
                "atk": float(stats.get("ATK", 0) or 0),
                "def": float(stats.get("DEF", 0) or 0),
            }
        )

    return {
        "user_id": str(player.user_id),
        "nickname": str(player.nickname),
        "total_atk": float(player.get_total_atk(items_db)),
        "bonus_atk": int(getattr(player, "bonus_atk", 0) or 0),
        "total_def": float(player.get_total_def(items_db)),
        "bonus_def": int(getattr(player, "bonus_def", 0) or 0),
        "equipped": equipped_rows,
        "standard_slots": expand_standard_slots(player.inventory, items_db),
        "material_slots": expand_material_slots(player.inventory, items_db),
        "currencies": collect_currencies(player.inventory, items_db),
    }


def build_storage_snapshot(player: Player, items_db: dict) -> dict:
    return {
        "user_id": str(player.user_id),
        "nickname": str(player.nickname),
        "standard_slots": expand_standard_slots(player.storage, items_db),
        "material_slots": expand_material_slots(player.storage, items_db),
        "inv_standard_used": len(expand_standard_slots(player.inventory, items_db)),
        "inv_material_used": len(expand_material_slots(player.inventory, items_db)),
    }


def build_item_info_snapshot(player: Player, item_name: str, items_db: dict) -> dict:
    details = items_db.get(
        item_name,
        {"type": "[UNKNOWN]", "tier": "[TIER-0]", "description": "No description available.", "stats": {}},
    )
    stats = dict(details.get("stats") or {})
    item_type = str(details.get("type") or "[UNKNOWN]")
    slot = str(details.get("slot") or "") or None
    tier = str(details.get("tier") or "[TIER-0]")
    return {
        "item_name": item_name,
        "clean_name": clean_item_name(item_name),
        "type": item_type,
        "slot": slot,
        "tier": tier,
        "icon": resolve_item_icon(details),
        "description": str(details.get("description") or "No description available."),
        "stats": stats,
        "inv_qty": int(player.inventory.get(item_name, 0) or 0),
        "storage_qty": int(player.storage.get(item_name, 0) or 0),
        "is_equipped": item_name in player.equipped.values(),
    }


# ==============================================================================
# PILLOW RENDERERS (1200x675 INVENTORY/STORAGE, 1200x500 ITEM INFO)
# ==============================================================================


def render_inventory_card(snapshot: dict, tab: str = "INVENTORY") -> bytes:
    """Render the /inventory card (1200x675 WebP) for one of the 4 tabs."""
    active_tab = normalize_inventory_tab(tab)
    canvas = _get_card_plate(INVENTORY_CARD_W, INVENTORY_CARD_H, "inv_plate_675")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([34, 46, 40, 628], fill=COL_NEUTRAL_FRAME)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.0, COL_NEUTRAL_INK, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=10),
        78,
        66,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 66, f"[{active_tab}]", load_display_font(26, semibold=False), COL_INK, anchor="lm")

    nick_font, nick_txt = fit_text(draw, _clean_nick(snapshot.get("nickname")), 560, lambda sz: load_mono_font(sz, bold=True), 16, 12)
    draw_text_vc(draw, 1132, 66, nick_txt, nick_font, COL_NEUTRAL_INK, anchor="rm")
    draw.line([(68, 94), (1132, 94)], fill=COL_BORDER_SOFT, width=1)

    _draw_tab_pills(canvas, INVENTORY_TABS, active_tab)

    if active_tab == "INVENTORY":
        std_slots = list(snapshot.get("standard_slots") or [])
        _draw_capacity_strip(canvas, len(std_slots), STANDARD_MAX_SLOTS, label="SLOTS")
        _draw_slot_grid(canvas, std_slots, cols=2, rows=6, max_slots=STANDARD_MAX_SLOTS, is_material=False)

    elif active_tab == "MATERIAL":
        mat_slots = list(snapshot.get("material_slots") or [])
        _draw_capacity_strip(
            canvas,
            len(mat_slots),
            MATERIAL_MAX_SLOTS,
            label="SLOTS",
            cap_tag=f"CAP x{MATERIAL_STACK_CAP}",
        )
        _draw_slot_grid(canvas, mat_slots, cols=3, rows=6, max_slots=MATERIAL_MAX_SLOTS, is_material=True)

    elif active_tab == "EQUIPMENT":
        equipped = list(snapshot.get("equipped") or [])
        eq_count = sum(1 for row in equipped if row.get("item_name"))
        tot_atk = float(snapshot.get("total_atk", 0) or 0)
        tot_def = float(snapshot.get("total_def", 0) or 0)
        bonus_atk = int(snapshot.get("bonus_atk", 0) or 0)
        bonus_def = int(snapshot.get("bonus_def", 0) or 0)

        gap = 16.0
        mw = (1064.0 - gap * 2.0) / 3.0
        stats_strip = (
            ("sword", "[ATK]", f"{fmt_num(tot_atk)}" + (f" (+{bonus_atk})" if bonus_atk > 0 else ""), COL_ATK_RED),
            ("shield", "[DEF]", f"{fmt_num(tot_def)}" + (f" (+{bonus_def})" if bonus_def > 0 else ""), COL_DEF_BLUE),
            (None, "[EQUIPPED]", f"{eq_count} / {len(SLOT_SPECS)}", COL_NEUTRAL_INK),
        )
        for idx, (icon_kind, lbl, val, col) in enumerate(stats_strip):
            mx0 = 68.0 + idx * (mw + gap)
            mx1 = mx0 + mw
            draw_chamfer_panel(
                canvas,
                (mx0, 154, mx1, 210),
                scale=1,
                supersample=2,
                bev_1x=8,
                fill=COL_MODULE_BG,
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.2,
            )
            tx = mx0 + 20.0
            if icon_kind:
                _draw_icon_aa(canvas, icon_kind, tx + 9, 182, 18, col)
                tx += 28.0
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, tx, 182, lbl, load_mono_font(13, bold=True), col, anchor="lm")
            draw_text_vc(draw, mx1 - 20, 182, val, load_display_font(22, semibold=False), col, anchor="rm")

        row_y0 = 226.0
        row_h = 49.0
        row_gap = 8.0
        f_slot = load_mono_font(12, bold=True)
        f_tier = load_mono_font(12, bold=True)
        f_stat = load_mono_font(12, bold=True)

        for idx, (slot_key, fallback_icon) in enumerate(SLOT_SPECS):
            row = equipped[idx] if idx < len(equipped) else {"slot": slot_key, "icon": fallback_icon, "item_name": None}
            y0 = row_y0 + idx * (row_h + row_gap)
            y1 = y0 + row_h
            ym = (y0 + y1) / 2.0
            item_name = row.get("item_name")
            tier = str(row.get("tier") or "[TIER-0]") if item_name else None
            t_col = resolve_tier_color(tier, row.get("type")) if item_name else COL_DIM

            draw_chamfer_panel(
                canvas,
                (68, y0, 1132, y1),
                scale=1,
                supersample=2,
                bev_1x=7,
                fill=COL_MODULE_BG if item_name else with_alpha(COL_SUBROW_BG, 160),
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.1,
            )
            _draw_icon_aa(canvas, str(row.get("icon") or fallback_icon), 98, ym, 19, COL_NEUTRAL_INK if item_name else COL_DIM)
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 124, ym, slot_key, f_slot, COL_MUTED if item_name else COL_DIM, anchor="lm")

            if item_name:
                _paste_centered(canvas, get_tier_pip_sprite(t_col, True), 1104, ym)
                draw = ImageDraw.Draw(canvas)
                draw_text_vc(draw, 1082, ym, tier, f_tier, t_col, anchor="rm")

                rx = 980.0
                atk_v = float(row.get("atk", 0) or 0)
                def_v = float(row.get("def", 0) or 0)
                if def_v != 0:
                    d_txt = f"DEF +{fmt_num(def_v)}"
                    dw = draw.textbbox((0, 0), d_txt, font=f_stat)[2]
                    draw_text_vc(draw, rx, ym, d_txt, f_stat, COL_DEF_BLUE, anchor="rm")
                    rx -= dw + 20.0
                if atk_v != 0:
                    a_txt = f"ATK +{fmt_num(atk_v)}"
                    aw = draw.textbbox((0, 0), a_txt, font=f_stat)[2]
                    draw_text_vc(draw, rx, ym, a_txt, f_stat, COL_ATK_RED, anchor="rm")
                    rx -= aw + 20.0

                max_nw = max(140.0, rx - 266.0)
                nf, nt = fit_text(
                    draw,
                    str(row.get("clean_name") or clean_item_name(item_name)),
                    max_nw,
                    lambda sz: load_display_font(sz, semibold=True),
                    19,
                    12,
                )
                draw_text_vc(draw, 256, ym, nt, nf, COL_INK, anchor="lm")
            else:
                _paste_centered(canvas, get_tier_pip_sprite(COL_DIM, False), 1104, ym)
                draw = ImageDraw.Draw(canvas)
                draw_text_vc(draw, 256, ym, "[EMPTY]", load_mono_font(13, bold=True), COL_DIM, anchor="lm")

    else:  # CURRENCIES
        currencies = list(snapshot.get("currencies") or [])
        essence_qty = next((int(c["qty"]) for c in currencies if c["item_name"] == "[ESSENCE]"), 0)
        others = [c for c in currencies if c["item_name"] != "[ESSENCE]"]

        draw_chamfer_panel(
            canvas,
            (68, 174, 1132, 376),
            scale=1,
            supersample=2,
            bev_1x=12,
            fill=COL_MODULE_BG,
            outline=with_alpha(COL_ESSENCE_TEAL, 175),
            outline_w_1x=1.4,
        )
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([68, 194, 75, 356], fill=COL_ESSENCE_TEAL)
        _draw_icon_aa(canvas, "diamond", 142, 275, 58, COL_ESSENCE_TEAL)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 206, 232, "[ESSENCE]", load_mono_font(18, bold=True), COL_ESSENCE_TEAL, anchor="lm")
        bal_txt = _fmt_thousands(essence_qty)
        bf, bt = fit_text(draw, bal_txt, 820, lambda sz: load_display_font(sz, semibold=False), 64, 30)
        draw_text_vc(draw, 206, 294, bt, bf, COL_INK, anchor="lm")
        draw_text_vc(draw, 1098, 232, "[SOUL-BOUND]", load_mono_font(13, bold=True), COL_MUTED, anchor="rm")
        draw_text_vc(draw, 1098, 336, "Zero inventory weight.", load_mono_font(13, bold=False), COL_MUTED, anchor="rm")

        draw_chamfer_panel(
            canvas,
            (68, 404, 1132, 608),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 98, 438, "[OTHER]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
        draw.line([(98, 458), (1102, 458)], fill=COL_BORDER_SOFT, width=1)
        if not others:
            draw_text_vc(
                draw,
                600,
                532,
                "[SOUL-BOUND] Cannot be stored or discarded.",
                load_mono_font(14, bold=False),
                COL_DIM,
                anchor="mm",
            )
        else:
            for idx, cur in enumerate(others[:4]):
                ry = 486 + idx * 32
                _draw_icon_aa(canvas, "diamond", 108, ry, 14, COL_ESSENCE_TEAL)
                draw = ImageDraw.Draw(canvas)
                draw_text_vc(draw, 128, ry, cur["clean_name"], load_display_font(17, semibold=True), COL_INK, anchor="lm")
                draw_text_vc(draw, 1102, ry, _fmt_thousands(cur["qty"]), load_mono_font(14, bold=True), COL_ESSENCE_TEAL, anchor="rm")

    return render_webp_bytes(canvas, quality=90)


def render_storage_card(
    snapshot: dict,
    tab: str = "STANDARD",
    status_note: str | None = None,
) -> bytes:
    """Render the /storage card (1200x675 WebP) for [STANDARD] or [MATERIAL]."""
    active_tab = normalize_storage_tab(tab)
    canvas = _get_card_plate(STORAGE_CARD_W, STORAGE_CARD_H, "inv_plate_675")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([34, 46, 40, 628], fill=COL_NEUTRAL_FRAME)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.0, COL_NEUTRAL_INK, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=10),
        78,
        66,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 66, "[STORAGE]", load_display_font(26, semibold=False), COL_INK, anchor="lm")

    nick_font, nick_txt = fit_text(draw, _clean_nick(snapshot.get("nickname")), 560, lambda sz: load_mono_font(sz, bold=True), 16, 12)
    draw_text_vc(draw, 1132, 66, nick_txt, nick_font, COL_NEUTRAL_INK, anchor="rm")
    draw.line([(68, 94), (1132, 94)], fill=COL_BORDER_SOFT, width=1)

    _draw_tab_pills(canvas, STORAGE_TABS, active_tab)

    if status_note and status_note.strip():
        note_clean = status_note.strip()
        pill_x0, pill_x1 = 420.0, 1132.0
        draw_chamfer_panel(
            canvas,
            (pill_x0, 104, pill_x1, 138),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_MODULE_BG,
            outline=with_alpha(COL_EMERALD, 195),
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        nf, nt = fit_text(draw, note_clean, pill_x1 - pill_x0 - 28.0, lambda sz: load_mono_font(sz, bold=True), 12, 10)
        draw_text_vc(draw, (pill_x0 + pill_x1) / 2.0, 121, nt, nf, COL_EMERALD, anchor="mm")

    if active_tab == "STANDARD":
        std_slots = list(snapshot.get("standard_slots") or [])
        inv_used = int(snapshot.get("inv_standard_used", 0) or 0)
        _draw_capacity_strip(
            canvas,
            len(std_slots),
            STANDARD_MAX_SLOTS,
            label="SLOTS",
            right_badge=f"BAG {inv_used}/{STANDARD_MAX_SLOTS}",
        )
        _draw_slot_grid(canvas, std_slots, cols=2, rows=6, max_slots=STANDARD_MAX_SLOTS, is_material=False)
    else:
        mat_slots = list(snapshot.get("material_slots") or [])
        inv_used = int(snapshot.get("inv_material_used", 0) or 0)
        _draw_capacity_strip(
            canvas,
            len(mat_slots),
            MATERIAL_MAX_SLOTS,
            label="SLOTS",
            cap_tag=f"CAP x{MATERIAL_STACK_CAP}",
            right_badge=f"BAG {inv_used}/{MATERIAL_MAX_SLOTS}",
        )
        _draw_slot_grid(canvas, mat_slots, cols=3, rows=6, max_slots=MATERIAL_MAX_SLOTS, is_material=True)

    return render_webp_bytes(canvas, quality=90)


def render_item_info_card(snapshot: dict) -> bytes:
    """Render the /info item inspection card (1200x500 WebP)."""
    canvas = _get_card_plate(INFO_CARD_W, INFO_CARD_H, "inv_info_500")
    item_type = str(snapshot.get("type") or "[UNKNOWN]")
    tier = str(snapshot.get("tier") or "[TIER-0]")
    slot = snapshot.get("slot")
    t_col = resolve_tier_color(tier, item_type)
    clean_name = str(snapshot.get("clean_name") or clean_item_name(snapshot.get("item_name")))
    icon_kind = str(snapshot.get("icon") or resolve_item_icon(snapshot))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([34, 48, 40, 452], fill=t_col)

    # Icon frame (left)
    draw_chamfer_panel(
        canvas,
        (68, 56, 178, 166),
        scale=1,
        supersample=2,
        bev_1x=10,
        fill=COL_MODULE_BG,
        outline=with_alpha(t_col, 200),
        outline_w_1x=1.6,
    )
    _draw_icon_aa(canvas, icon_kind, 123, 111, 52, t_col)

    # Tier pill (top right)
    draw_chamfer_panel(
        canvas,
        (960, 58, 1132, 98),
        scale=1,
        supersample=2,
        bev_1x=7,
        fill=COL_MODULE_BG,
        outline=with_alpha(t_col, 210),
        outline_w_1x=1.4,
    )
    _paste_centered(canvas, get_tier_pip_sprite(t_col, True), 986, 78)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 1054, 78, tier, load_mono_font(14, bold=True), t_col, anchor="mm")

    # Item name + type / slot badges
    nf, nt = fit_text(draw, clean_name, 730, lambda sz: load_display_font(sz, semibold=False), 36, 18)
    draw_text_vc(draw, 204, 86, nt, nf, COL_INK, anchor="lm")

    bx = 204.0
    for badge_txt in (item_type, slot) if slot else (item_type,):
        bw = max(92.0, float(draw.textlength(badge_txt, font=load_mono_font(13, bold=True))) + 28.0)
        draw_chamfer_panel(
            canvas,
            (bx, 118, bx + bw, 152),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.1,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, bx + bw / 2.0, 135, badge_txt, load_mono_font(13, bold=True), COL_NEUTRAL_INK, anchor="mm")
        bx += bw + 12.0

    # [DESCRIPTION] panel
    draw_chamfer_panel(
        canvas,
        (68, 190, 1132, 314),
        scale=1,
        supersample=2,
        bev_1x=9,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 94, 214, "[DESCRIPTION]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")
    f_desc = load_display_font(18, semibold=True)
    desc_lines = _wrap_text(draw, str(snapshot.get("description") or "No description available."), f_desc, 1004.0, max_lines=3)
    for idx, line in enumerate(desc_lines):
        draw_text_vc(draw, 94, 244 + idx * 25, line, f_desc, COL_NEUTRAL_INK, anchor="lm")

    # Bottom left: stats / effect / properties (x:68..762, y:336..442)
    stats = snapshot.get("stats") if isinstance(snapshot.get("stats"), dict) else {}
    has_combat = item_type in ("[WEAPON]", "[ARMOR]") or "ATK" in stats or "DEF" in stats

    if has_combat:
        atk_val = float(stats.get("ATK", 0) or 0)
        def_val = float(stats.get("DEF", 0) or 0)
        mod_w = 339.0
        for idx, (icon_k, lbl, val, col) in enumerate(
            (
                ("sword", "[ATK]", fmt_num(atk_val), COL_ATK_RED),
                ("shield", "[DEF]", fmt_num(def_val), COL_DEF_BLUE),
            )
        ):
            mx0 = 68.0 + idx * (mod_w + 16.0)
            mx1 = mx0 + mod_w
            draw_chamfer_panel(
                canvas,
                (mx0, 336, mx1, 442),
                scale=1,
                supersample=2,
                bev_1x=9,
                fill=COL_MODULE_BG,
                outline=with_alpha(col, 165),
                outline_w_1x=1.4,
            )
            _draw_icon_aa(canvas, icon_k, mx0 + 38, 389, 26, col)
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, mx0 + 66, 389, lbl, load_mono_font(16, bold=True), col, anchor="lm")
            draw_text_vc(draw, mx1 - 28, 389, val, load_display_font(42, semibold=False), col, anchor="rm")

    elif "EFFECT" in stats:
        eff_txt = str(stats.get("EFFECT") or "").strip()
        eff_col = COL_HP_ICE if "HP" in eff_txt.upper() else COL_INK
        draw_chamfer_panel(
            canvas,
            (68, 336, 762, 442),
            scale=1,
            supersample=2,
            bev_1x=9,
            fill=COL_MODULE_BG,
            outline=with_alpha(eff_col, 165),
            outline_w_1x=1.3,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 96, 368, "[EFFECT]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
        ef, et = fit_text(draw, eff_txt or "NONE", 630, lambda sz: load_display_font(sz, semibold=False), 32, 16)
        draw_text_vc(draw, 96, 408, et, ef, eff_col, anchor="lm")

    elif stats:
        items_list = list(stats.items())[:2]
        mod_w = 694.0 if len(items_list) == 1 else 339.0
        for idx, (k, v) in enumerate(items_list):
            mx0 = 68.0 + idx * (mod_w + 16.0)
            mx1 = mx0 + mod_w
            draw_chamfer_panel(
                canvas,
                (mx0, 336, mx1, 442),
                scale=1,
                supersample=2,
                bev_1x=9,
                fill=COL_MODULE_BG,
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.2,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, mx0 + 24, 368, f"[{str(k).upper()}]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
            vf, vt = fit_text(draw, str(v), mod_w - 48, lambda sz: load_display_font(sz, semibold=False), 28, 14)
            draw_text_vc(draw, mx0 + 24, 408, vt, vf, COL_INK, anchor="lm")

    else:
        if item_type == "[MATERIAL]":
            prop_txt = f"RAW RESOURCE  ·  STACK CAP x{MATERIAL_STACK_CAP}"
            prop_col = COL_NEUTRAL_INK
        elif item_type == "[ESSENCES]":
            prop_txt = "ZERO WEIGHT  ·  SOUL-BOUND"
            prop_col = COL_ESSENCE_TEAL
        else:
            prop_txt = "NO COMBAT STATS"
            prop_col = COL_DIM
        draw_chamfer_panel(
            canvas,
            (68, 336, 762, 442),
            scale=1,
            supersample=2,
            bev_1x=9,
            fill=COL_MODULE_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 96, 368, "[PROPERTIES]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
        draw_text_vc(draw, 96, 408, prop_txt, load_mono_font(16, bold=True), prop_col, anchor="lm")

    # Bottom right: [OWNED] summary (x:780..1132, y:336..442)
    draw_chamfer_panel(
        canvas,
        (780, 336, 1132, 442),
        scale=1,
        supersample=2,
        bev_1x=9,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 804, 366, "[OWNED]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
    if snapshot.get("is_equipped"):
        draw_chamfer_panel(
            canvas,
            (1004, 350, 1110, 380),
            scale=1,
            supersample=2,
            bev_1x=5,
            fill=COL_SUBROW_BG,
            outline=COL_NEUTRAL_FRAME,
            outline_w_1x=1.1,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 1057, 365, "[EQUIPPED]", load_mono_font(11, bold=True), COL_INK, anchor="mm")

    inv_qty = int(snapshot.get("inv_qty", 0) or 0)
    stg_qty = int(snapshot.get("storage_qty", 0) or 0)
    draw_text_vc(draw, 804, 410, f"BAG x{inv_qty}", load_mono_font(15, bold=True), COL_INK, anchor="lm")
    draw_text_vc(draw, 1108, 410, f"STORAGE x{stg_qty}", load_mono_font(15, bold=True), COL_NEUTRAL_INK, anchor="rm")

    return render_webp_bytes(canvas, quality=90)


# ==============================================================================
# SECTION 0 FALLBACK TEXT BUILDERS (ZERO EMOJI, ZERO SYS.LOG)
# ==============================================================================


def build_inventory_fallback_text(snapshot: dict, tab: str = "INVENTORY") -> str:
    active_tab = normalize_inventory_tab(tab)
    nick = _clean_nick(snapshot.get("nickname"))
    lines = [f"**[{active_tab}]** — {nick}"]

    if active_tab == "INVENTORY":
        slots = list(snapshot.get("standard_slots") or [])
        lines.append(f"`{len(slots)} / {STANDARD_MAX_SLOTS}` SLOTS")
        if not slots:
            lines.append("[EMPTY]")
        else:
            for entry in slots:
                qty = int(entry.get("qty", 1))
                qty_txt = f" x{qty}" if qty > 1 else ""
                lines.append(f"- `{entry['tier']}` **{entry['clean_name']}**{qty_txt}")
    elif active_tab == "EQUIPMENT":
        tot_atk = fmt_num(float(snapshot.get("total_atk", 0) or 0))
        tot_def = fmt_num(float(snapshot.get("total_def", 0) or 0))
        lines.append(f"`[ATK]` {tot_atk}  |  `[DEF]` {tot_def}")
        for row in snapshot.get("equipped") or []:
            if row.get("item_name"):
                lines.append(f"- `{row['slot']}` **{row['clean_name']}** `{row['tier']}`")
            else:
                lines.append(f"- `{row['slot']}` [EMPTY]")
    elif active_tab == "MATERIAL":
        slots = list(snapshot.get("material_slots") or [])
        lines.append(f"`{len(slots)} / {MATERIAL_MAX_SLOTS}` SLOTS (CAP x{MATERIAL_STACK_CAP})")
        if not slots:
            lines.append("[EMPTY]")
        else:
            for entry in slots:
                full_tag = " [FULL]" if entry.get("is_full") else ""
                lines.append(f"- `{entry['tier']}` **{entry['clean_name']}** x{entry['qty']}{full_tag}")
    else:
        currencies = list(snapshot.get("currencies") or [])
        if not currencies:
            lines.append("`[ESSENCE]` `0`")
        else:
            for cur in currencies:
                lines.append(f"- `{cur['item_name']}` `{_fmt_thousands(cur['qty'])}`")
    return "\n".join(lines)


def build_storage_fallback_text(
    snapshot: dict,
    tab: str = "STANDARD",
    *,
    status_note: str | None = None,
) -> str:
    active_tab = normalize_storage_tab(tab)
    nick = _clean_nick(snapshot.get("nickname"))
    lines = [f"**[STORAGE]** — `[{active_tab}]` — {nick}"]
    if status_note and status_note.strip():
        lines.append(status_note.strip())

    if active_tab == "STANDARD":
        slots = list(snapshot.get("standard_slots") or [])
        inv_used = int(snapshot.get("inv_standard_used", 0) or 0)
        lines.append(f"`{len(slots)} / {STANDARD_MAX_SLOTS}` SLOTS  |  BAG `{inv_used}/{STANDARD_MAX_SLOTS}`")
        if not slots:
            lines.append("[EMPTY]")
        else:
            for entry in slots:
                qty = int(entry.get("qty", 1))
                qty_txt = f" x{qty}" if qty > 1 else ""
                lines.append(f"- `{entry['tier']}` **{entry['clean_name']}**{qty_txt}")
    else:
        slots = list(snapshot.get("material_slots") or [])
        inv_used = int(snapshot.get("inv_material_used", 0) or 0)
        lines.append(
            f"`{len(slots)} / {MATERIAL_MAX_SLOTS}` SLOTS (CAP x{MATERIAL_STACK_CAP})  |  BAG `{inv_used}/{MATERIAL_MAX_SLOTS}`"
        )
        if not slots:
            lines.append("[EMPTY]")
        else:
            for entry in slots:
                full_tag = " [FULL]" if entry.get("is_full") else ""
                lines.append(f"- `{entry['tier']}` **{entry['clean_name']}** x{entry['qty']}{full_tag}")
    return "\n".join(lines)


def build_item_info_fallback_text(snapshot: dict) -> str:
    lines = [
        f"**{snapshot['clean_name']}** — `{snapshot['tier']}`",
        f"`{snapshot['type']}`" + (f" `{snapshot['slot']}`" if snapshot.get("slot") else ""),
        str(snapshot.get("description") or "No description available."),
    ]
    stats = snapshot.get("stats") if isinstance(snapshot.get("stats"), dict) else {}
    for k, v in stats.items():
        val_txt = fmt_num(v) if isinstance(v, (int, float)) else str(v)
        lines.append(f"- `[{str(k).upper()}]` {val_txt}")
    owned_parts = [f"BAG x{int(snapshot.get('inv_qty', 0) or 0)}", f"STORAGE x{int(snapshot.get('storage_qty', 0) or 0)}"]
    if snapshot.get("is_equipped"):
        owned_parts.append("[EQUIPPED]")
    lines.append("  |  ".join(owned_parts))
    return "\n".join(lines)


# ==============================================================================
# STORAGE ACCESS CHECK (SHARED)
# ==============================================================================


async def verify_storage_access(interaction: discord.Interaction) -> tuple[bool, str]:
    """Verify the player is inside the HUB channel and [STORAGE] has been completed."""
    guild_id_str = str(interaction.guild_id)
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (guild_id_str,)) as cur_w:
            w_row = await cur_w.fetchone()
            if not w_row or str(interaction.channel_id) != str(w_row["hub_channel_id"]):
                return False, f"❌ **WRONG ZONE:** {EMOJI_STORAGE} `[STORAGE]` can only be accessed inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB} channel!"

        async with db.execute(
            "SELECT is_completed FROM server_buildings WHERE guild_id = ? AND building_name = '[STORAGE]'",
            (guild_id_str,),
        ) as cur_b:
            b_row = await cur_b.fetchone()
            if not b_row or not b_row["is_completed"]:
                return False, f"❌ **MISSING STRUCTURE:** {EMOJI_STORAGE} `[STORAGE]` has not been constructed in this World's {EMOJI_HUB} **[HUB]** {EMOJI_HUB} yet!"

    return True, ""


# ==============================================================================
# COMPONENTS V2 VIEWS & MODAL
# ==============================================================================


def _selected_value(interaction: discord.Interaction, select_item: discord.ui.Select, default: str = "") -> str:
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        raw_values = data.get("values")
        if raw_values:
            return str(raw_values[0])
    if select_item.values:
        return str(select_item.values[0])
    return default


def _build_transfer_options(items_dict: dict[str, int], items_db: dict) -> list[discord.SelectOption]:
    options: list[discord.SelectOption] = []
    for obj_name, qty in items_dict.items():
        if qty <= 0:
            continue
        info = items_db.get(obj_name, {})
        item_type = str(info.get("type") or "")
        if item_type == "[ESSENCES]" or obj_name == "[ESSENCE]":
            continue
        tier = str(info.get("tier") or "[TIER-0]")
        label = f"{clean_item_name(obj_name)} (x{qty})"[:100]
        options.append(
            discord.SelectOption(
                label=label,
                value=obj_name,
                description=f"{tier} {item_type}".strip()[:100],
            )
        )
        if len(options) >= 25:
            break
    return options


class InventoryCardView(_OwnedLayoutView):
    """Components V2 view for /inventory with exactly one tab Select updating in place."""

    def __init__(
        self,
        user_id: str,
        current_tab: str = "INVENTORY",
        *,
        filename: str = INVENTORY_CARD_FILENAME,
        fallback_text: str | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(owner_id=user_id, timeout=timeout)
        self.user_id = str(user_id)
        self.current_tab = normalize_inventory_tab(current_tab)

        if fallback_text is not None:
            header_item: discord.ui.Item = discord.ui.TextDisplay(fallback_text)
        else:
            header_item = discord.ui.MediaGallery(
                discord.MediaGalleryItem(f"attachment://{filename}", description=f"[{self.current_tab}]")
            )

        self.tab_select = discord.ui.Select(
            placeholder=f"[{self.current_tab}]",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=f"[{tab}]",
                    value=tab,
                    default=(tab == self.current_tab),
                )
                for tab in INVENTORY_TABS
            ],
        )
        self.tab_select.callback = self._on_tab_select

        self.container = discord.ui.Container(
            header_item,
            discord.ui.ActionRow(self.tab_select),
            accent_color=ACCENT_NEUTRAL,
        )
        self.add_item(self.container)

    async def _on_tab_select(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        new_tab = normalize_inventory_tab(_selected_value(interaction, self.tab_select, self.current_tab))
        await interaction.response.defer()

        player = await Player.create(self.user_id)
        if not await check_player_can_act(interaction, player):
            return

        items_db = load_json(ITEMS_FILE)
        snapshot = build_inventory_snapshot(player, items_db)
        try:
            card_bytes = await run_render_job(render_inventory_card, snapshot, new_tab, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering /inventory card (tab=%s) for user %s", new_tab, self.user_id)
            card_bytes = None

        fallback_text = None if card_bytes is not None else build_inventory_fallback_text(snapshot, new_tab)
        view = InventoryCardView(
            self.user_id,
            new_tab,
            filename=INVENTORY_CARD_FILENAME,
            fallback_text=fallback_text,
        )
        attachments = [discord.File(io.BytesIO(card_bytes), filename=INVENTORY_CARD_FILENAME)] if card_bytes is not None else []
        await interaction.edit_original_response(attachments=attachments, view=view)


class StorageTransferModal(discord.ui.Modal):
    """Modal for DEPOSIT / WITHDRAW quantity that saves under player_<id> lock and refreshes card in place."""

    def __init__(
        self,
        user_id: str,
        item_name: str,
        mode: str,
        max_qty: int,
        current_tab: str = "STANDARD",
    ):
        verb = "Deposit" if mode == "DEPOSIT" else "Withdraw"
        super().__init__(title=f"{verb} {clean_item_name(item_name)}"[:45])
        self.user_id = str(user_id)
        self.item_name = item_name
        self.mode = mode
        self.max_qty = int(max_qty)
        self.current_tab = normalize_storage_tab(current_tab)

        self.qty_input = discord.ui.TextInput(
            label=f"Quantity (Max: {self.max_qty})",
            placeholder="1",
            default="1",
            min_length=1,
            max_length=4,
        )
        self.add_item(self.qty_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, access_err = await verify_storage_access(interaction)
        if not ok:
            await interaction.response.send_message(access_err, ephemeral=True)
            return

        try:
            qty = int(self.qty_input.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ Enter a valid whole number!", ephemeral=True)
            return

        if qty <= 0:
            await interaction.response.send_message("❌ Quantity must be at least 1!", ephemeral=True)
            return

        items_db = load_json(ITEMS_FILE)
        item_type = str(items_db.get(self.item_name, {}).get("type") or "[UNKNOWN]")
        clean_name = clean_item_name(self.item_name)
        err_msg: str | None = None
        feedback = ""
        blocked_player: Player | None = None

        async with get_entity_lock(f"player_{self.user_id}"):
            player = await Player.create(self.user_id)
            if (
                not getattr(player, "is_registered", False)
                or (interaction.guild_id and player.home_guild_id and str(player.home_guild_id) != str(interaction.guild_id))
                or player.is_dead
                or player.is_down
            ):
                blocked_player = player
            elif self.mode == "DEPOSIT":
                if item_type == "[ESSENCES]" or self.item_name == "[ESSENCE]":
                    err_msg = f"❌ {EMOJI_ESSENCE} **[ESSENCE]** is soul-bound and cannot be deposited!"
                elif player.inventory.get(self.item_name, 0) < qty:
                    err_msg = f"❌ You do not have `{qty}x {clean_name}` in your inventory!"
                elif not player.add_to_storage(self.item_name, item_type, qty):
                    err_msg = f"❌ Not enough space in {EMOJI_STORAGE} `[STORAGE]` to complete this deposit!"
                else:
                    player.remove_item(self.item_name, qty)
                    await player.save()
                    feedback = f"Deposited +{qty}x {clean_name} into [STORAGE]."
            else:
                if player.storage.get(self.item_name, 0) < qty:
                    err_msg = f"❌ You do not have `{qty}x {clean_name}` in {EMOJI_STORAGE} `[STORAGE]`!"
                elif not player.add_item(self.item_name, item_type, qty):
                    err_msg = "❌ Your inventory is full! Free up space before withdrawing."
                else:
                    player.remove_from_storage(self.item_name, qty)
                    await player.save()
                    feedback = f"Withdrew +{qty}x {clean_name} from [STORAGE]."

        if blocked_player is not None:
            await check_player_can_act(interaction, blocked_player)
            return

        if err_msg:
            await interaction.response.send_message(err_msg, ephemeral=True)
            return

        await interaction.response.defer()
        snapshot = build_storage_snapshot(player, items_db)
        try:
            card_bytes = await run_render_job(
                render_storage_card,
                snapshot,
                self.current_tab,
                feedback,
                max_seconds=8.0,
            )
        except Exception:
            logger.exception("Error rendering /storage card after %s for user %s", self.mode, self.user_id)
            card_bytes = None

        fallback_text = (
            None
            if card_bytes is not None
            else build_storage_fallback_text(snapshot, self.current_tab, status_note=feedback)
        )
        view = StorageCardView(
            player,
            items_db,
            current_tab=self.current_tab,
            filename=STORAGE_CARD_FILENAME,
            status_note=feedback,
            fallback_text=fallback_text,
        )
        attachments = [discord.File(io.BytesIO(card_bytes), filename=STORAGE_CARD_FILENAME)] if card_bytes is not None else []
        await interaction.edit_original_response(attachments=attachments, view=view)


class StorageCardView(_OwnedLayoutView):
    """Components V2 view for /storage with tab Select plus DEPOSIT/WITHDRAW Selects."""

    def __init__(
        self,
        player: Player,
        items_db: dict,
        current_tab: str = "STANDARD",
        *,
        filename: str = STORAGE_CARD_FILENAME,
        status_note: str | None = None,
        fallback_text: str | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(owner_id=player.user_id, timeout=timeout)
        self.user_id = str(player.user_id)
        self.current_tab = normalize_storage_tab(current_tab)
        self.items_db = items_db

        children: list[discord.ui.Item] = []
        if fallback_text is not None:
            children.append(discord.ui.TextDisplay(fallback_text))
        else:
            children.append(
                discord.ui.MediaGallery(
                    discord.MediaGalleryItem(f"attachment://{filename}", description=f"[STORAGE] [{self.current_tab}]")
                )
            )
            if status_note and status_note.strip():
                children.append(discord.ui.TextDisplay(status_note.strip()))

        self.tab_select = discord.ui.Select(
            placeholder=f"[STORAGE] [{self.current_tab}]",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=f"[{tab}]",
                    value=tab,
                    default=(tab == self.current_tab),
                )
                for tab in STORAGE_TABS
            ],
        )
        self.tab_select.callback = self._on_tab_select
        children.append(discord.ui.ActionRow(self.tab_select))

        valid_types = _STANDARD_TYPES if self.current_tab == "STANDARD" else _MATERIAL_TYPES
        inv_filtered = {
            k: v
            for k, v in player.inventory.items()
            if v > 0 and k != "[ESSENCE]" and items_db.get(k, {}).get("type") in valid_types
        }
        storage_filtered = {
            k: v
            for k, v in player.storage.items()
            if v > 0 and k != "[ESSENCE]" and items_db.get(k, {}).get("type") in valid_types
        }

        self.deposit_select: discord.ui.Select | None = None
        dep_options = _build_transfer_options(inv_filtered, items_db)
        if dep_options:
            self.deposit_select = discord.ui.Select(
                placeholder="[DEPOSIT] Select item from bag...",
                min_values=1,
                max_values=1,
                options=dep_options,
            )
            self.deposit_select.callback = self._make_transfer_callback("DEPOSIT", inv_filtered, self.deposit_select)
            children.append(discord.ui.ActionRow(self.deposit_select))

        self.withdraw_select: discord.ui.Select | None = None
        wd_options = _build_transfer_options(storage_filtered, items_db)
        if wd_options:
            self.withdraw_select = discord.ui.Select(
                placeholder="[WITHDRAW] Select item from storage...",
                min_values=1,
                max_values=1,
                options=wd_options,
            )
            self.withdraw_select.callback = self._make_transfer_callback("WITHDRAW", storage_filtered, self.withdraw_select)
            children.append(discord.ui.ActionRow(self.withdraw_select))

        self.container = discord.ui.Container(*children, accent_color=ACCENT_NEUTRAL)
        self.add_item(self.container)

    def _make_transfer_callback(self, mode: str, items_dict: dict[str, int], select_item: discord.ui.Select):
        async def _callback(interaction: discord.Interaction) -> None:
            if not await self.interaction_check(interaction):
                return
            selected_item = _selected_value(interaction, select_item)
            max_qty = int(items_dict.get(selected_item, 1) or 1)
            await interaction.response.send_modal(
                StorageTransferModal(self.user_id, selected_item, mode, max_qty, current_tab=self.current_tab)
            )

        return _callback

    async def _on_tab_select(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        new_tab = normalize_storage_tab(_selected_value(interaction, self.tab_select, self.current_tab))
        await interaction.response.defer()

        player = await Player.create(self.user_id)
        if not await check_player_can_act(interaction, player):
            return

        items_db = load_json(ITEMS_FILE)
        snapshot = build_storage_snapshot(player, items_db)
        try:
            card_bytes = await run_render_job(render_storage_card, snapshot, new_tab, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering /storage card (tab=%s) for user %s", new_tab, self.user_id)
            card_bytes = None

        fallback_text = None if card_bytes is not None else build_storage_fallback_text(snapshot, new_tab)
        view = StorageCardView(
            player,
            items_db,
            current_tab=new_tab,
            filename=STORAGE_CARD_FILENAME,
            fallback_text=fallback_text,
        )
        attachments = [discord.File(io.BytesIO(card_bytes), filename=STORAGE_CARD_FILENAME)] if card_bytes is not None else []
        await interaction.edit_original_response(attachments=attachments, view=view)


# ==============================================================================
# SLASH ENTRY-POINT HELPERS (CALL AFTER interaction.response.defer(ephemeral=True))
# ==============================================================================


async def send_inventory_card(
    interaction: discord.Interaction,
    player: Player,
    items_db: dict,
    tab: str = "INVENTORY",
) -> None:
    """Render and send /inventory card via followup.send (interaction must already be deferred)."""
    active_tab = normalize_inventory_tab(tab)
    snapshot = build_inventory_snapshot(player, items_db)
    try:
        card_bytes = await run_render_job(render_inventory_card, snapshot, active_tab, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /inventory card for user %s", player.user_id)
        card_bytes = None

    fallback_text = None if card_bytes is not None else build_inventory_fallback_text(snapshot, active_tab)
    view = InventoryCardView(
        str(player.user_id),
        active_tab,
        filename=INVENTORY_CARD_FILENAME,
        fallback_text=fallback_text,
    )
    if card_bytes is not None:
        await interaction.followup.send(
            file=discord.File(io.BytesIO(card_bytes), filename=INVENTORY_CARD_FILENAME),
            view=view,
            ephemeral=True,
        )
    else:
        await interaction.followup.send(view=view, ephemeral=True)


async def send_storage_card(
    interaction: discord.Interaction,
    player: Player,
    items_db: dict,
    tab: str = "STANDARD",
) -> None:
    """Render and send /storage card via followup.send (interaction must already be deferred)."""
    active_tab = normalize_storage_tab(tab)
    snapshot = build_storage_snapshot(player, items_db)
    try:
        card_bytes = await run_render_job(render_storage_card, snapshot, active_tab, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /storage card for user %s", player.user_id)
        card_bytes = None

    fallback_text = None if card_bytes is not None else build_storage_fallback_text(snapshot, active_tab)
    view = StorageCardView(
        player,
        items_db,
        current_tab=active_tab,
        filename=STORAGE_CARD_FILENAME,
        fallback_text=fallback_text,
    )
    if card_bytes is not None:
        await interaction.followup.send(
            file=discord.File(io.BytesIO(card_bytes), filename=STORAGE_CARD_FILENAME),
            view=view,
            ephemeral=True,
        )
    else:
        await interaction.followup.send(view=view, ephemeral=True)


async def send_item_info_card(
    interaction: discord.Interaction,
    player: Player,
    item_name: str,
    items_db: dict,
) -> None:
    """Render and send /info card via followup.send (interaction must already be deferred)."""
    snapshot = build_item_info_snapshot(player, item_name, items_db)
    try:
        card_bytes = await run_render_job(render_item_info_card, snapshot, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /info card (%s) for user %s", item_name, player.user_id)
        card_bytes = None

    t_col = resolve_tier_color(snapshot["tier"], snapshot["type"])
    accent_hex = (t_col[0] << 16) | (t_col[1] << 8) | t_col[2]
    view = SingleCardView(
        INFO_CARD_FILENAME if card_bytes is not None else None,
        description=f"{snapshot['clean_name']} {snapshot['tier']}",
        fallback_text=None if card_bytes is not None else build_item_info_fallback_text(snapshot),
        accent_color=accent_hex,
        owner_id=player.user_id,
        timeout=120.0,
    )
    if card_bytes is not None:
        await interaction.followup.send(
            file=discord.File(io.BytesIO(card_bytes), filename=INFO_CARD_FILENAME),
            view=view,
            ephemeral=True,
        )
    else:
        await interaction.followup.send(view=view, ephemeral=True)
