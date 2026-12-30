"""Dynamic /profile card rendering (Pillow) and Components V2 LayoutView wrapper.

Design reference: docs/ui/STYLE_BIBLE.md (v0.6) & docs/ui/PROFILE_CARD_SPEC.md (v0.6).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
from functools import lru_cache

import discord
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

from core.config import load_json
from core.database import open_db
from core.paths import DB_FILE, ITEMS_FILE, PET_ASSETS_DIR, UI_FRAMES_DIR
from core.ui_render import (
    COL_AGENCY_FRAME,
    COL_ASH,
    COL_ATK_BONUS,
    COL_ATK_RED,
    COL_BACKING,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_CRIMSON,
    COL_DEF_BLUE,
    COL_DIM,
    COL_EMERALD,
    COL_ESSENCE_TEAL,
    COL_EXP_SILVER,
    COL_HP_ICE,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_FRAME,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_SUBROW_BG,
    COL_VOID,
    RARITY_COLORS,
    TIER_COLORS,
    clean_item_name,
    draw_chamfer_panel,
    draw_icon,
    draw_patch_glow,
    draw_skew_bar,
    draw_text_vc,
    fit_text,
    get_cached_avatar,
    get_chamfer_mask,
    get_chamfer_rim_overlay,
    get_glow_dot_sprite,
    get_icon_sprite,
    get_tier_pip_sprite,
    load_display_font,
    load_mono_font,
    load_thumb_rgba,
    put_cached_avatar,
    with_alpha,
)
from models.pet import PlayerPet
from models.player import Player

logger = logging.getLogger(__name__)

CARD_W, CARD_H = 1200, 675
PROFILE_CARD_FILENAME = "profile.webp"
_SCALE = 2
_CW, _CH = CARD_W * _SCALE, CARD_H * _SCALE

_SLOT_ORDER = (
    ("[MAIN-HAND]", "MAIN-HAND", "sword"),
    ("[OFF-HAND]", "OFF-HAND", "shield"),
    ("[HEAD]", "HEAD", "helmet"),
    ("[BODY]", "BODY", "chestplate"),
    ("[ARMS]", "ARMS", "gauntlet"),
    ("[LEGS]", "LEGS", "leggings"),
    ("[FEET]", "FEET", "boots"),
)


async def fetch_avatar_bytes(user, timeout_sec: float = 4.0) -> bytes | None:
    """Fetch a player's live Discord avatar as static PNG bytes, cached by avatar.url.

    Discord updates the URL hash whenever a user changes their PFP, so caching
    by URL guarantees instant updates with zero stale avatars.
    """
    avatar = getattr(user, "display_avatar", None)
    if avatar is None:
        return None
    try:
        static_avatar = avatar.replace(static_format="png", size=512) if hasattr(avatar, "replace") else avatar
        url = str(getattr(static_avatar, "url", "") or "")
        cached = get_cached_avatar(url)
        if cached is not None:
            return cached
        raw = await asyncio.wait_for(static_avatar.read(), timeout=timeout_sec)
        if raw:
            put_cached_avatar(url, raw)
            return raw
    except Exception:
        logger.warning("Failed to fetch live Discord avatar for user %s", getattr(user, "id", "?"))
    return None


def resolve_backdrop_path(name: str = "profile_backdrop") -> str | None:
    """Return the first existing backdrop asset path, preferring WebP."""
    if not name:
        return None
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(UI_FRAMES_DIR, f"{name}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


def resolve_pet_image_path(pet_id: str) -> str | None:
    """Return the first existing standalone asset path for a pet_id, preferring WebP."""
    if not pet_id:
        return None
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(PET_ASSETS_DIR, f"{pet_id}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


async def collect_profile_data(player: Player, guild_id: str | None) -> dict:
    """Gather all real gameplay data needed to render the /profile card."""
    items_db = load_json(ITEMS_FILE)
    total_atk = player.get_total_atk(items_db)
    total_def = int(player.get_total_def(items_db))
    power = player.get_power(items_db)
    essence = int(player.inventory.get("[ESSENCE]", 0))

    party_name: str | None = None
    target_info: dict | None = None

    async with open_db(DB_FILE) as db:
        if player.party_id:
            async with db.execute("SELECT party_name FROM parties WHERE party_id = ?", (player.party_id,)) as cur:
                p_row = await cur.fetchone()
                if p_row:
                    party_name = str(p_row["party_name"])

        if player.target:
            if guild_id:
                query = (
                    "SELECT nickname, rarity FROM active_enemies "
                    "WHERE (instance_id = ? OR nickname COLLATE NOCASE = ?) "
                    "AND (guild_id = ? OR guild_id IS NULL) LIMIT 1"
                )
                params = (player.target, player.target, str(guild_id))
            else:
                query = (
                    "SELECT nickname, rarity FROM active_enemies "
                    "WHERE instance_id = ? OR nickname COLLATE NOCASE = ? LIMIT 1"
                )
                params = (player.target, player.target)
            async with db.execute(query, params) as cur:
                t_row = await cur.fetchone()
                if t_row:
                    target_info = {"name": str(t_row["nickname"]), "rarity": str(t_row["rarity"] or "") or None}
                else:
                    target_info = {"name": str(player.target), "rarity": None}

    active_pet = await PlayerPet.get_active_pet(player.user_id)
    pet_data: dict | None = None
    if active_pet:
        p_info = active_pet.get_static_info()
        pet_data = {
            "pet_id": active_pet.pet_id,
            "name": str(p_info.get("name", active_pet.pet_id)),
            "tier": str(p_info.get("tier", "[TIER-SUPER]")),
            "level": int(active_pet.level),
            "element": str(p_info.get("element", "Neutral")),
            "soul_dust": int(active_pet.soul_dust),
        }

    equipped_rows: list[dict] = []
    for slot_key, label, icon_kind in _SLOT_ORDER:
        item_id = player.equipped.get(slot_key)
        item_info = items_db.get(item_id, {}) if item_id else {}
        equipped_rows.append(
            {
                "slot_key": slot_key,
                "label": label,
                "icon": icon_kind,
                "item_id": item_id,
                "tier": str(item_info.get("tier", "[TIER-0]")) if item_id else None,
            }
        )

    return {
        "user_id": str(player.user_id),
        "nickname": str(player.nickname),
        "class_name": str(player.class_name or "UNKNOWN").upper(),
        "status": str(player.status or "ALIVE").upper(),
        "level": int(player.level),
        "power": power,
        "essence": essence,
        "hp_current": float(player.hp_current),
        "hp_max": float(player.hp_max),
        "exp_current": round(float(player.exp_current), 1),
        "exp_required": float(player.get_required_exp()),
        "total_atk": total_atk,
        "bonus_atk": int(player.bonus_atk),
        "bonus_def": int(getattr(player, "bonus_def", 0)),
        "total_def": total_def,
        "agency_unlocked": bool(getattr(player, "agency_unlocked", 0)),
        "agency_key": str(getattr(player, "agency_key", "BASE") or "BASE").upper(),
        "party_name": party_name,
        "pending_level_ups": int(getattr(player, "pending_level_ups", 0)),
        "target": target_info,
        "equipped": equipped_rows,
        "active_pet": pet_data,
    }


def _fmt_num(value: float) -> str:
    return str(int(round(value))) if float(value).is_integer() else f"{round(float(value), 1)}"


def _open_image_bytes(raw: bytes | None) -> Image.Image | None:
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            return img.convert("RGBA")
    except Exception:
        return None


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


@lru_cache(maxsize=2)
def _get_profile_base_plate(backdrop_path: str | None) -> Image.Image:
    """Pre-bake the static /profile plate once at 2x and cache it at 1x (1200x675 RGBA, ~3.2 MB)."""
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
            logger.warning("Unable to load backdrop image at %s", backdrop_path)
    if canvas is None:
        canvas = Image.new("RGBA", (_CW, _CH), COL_VOID)

    # Subtle neutral atmospheric sheen behind the PFP (no class color)
    draw_patch_glow(
        canvas,
        (26 * s, 36 * s, 404 * s, 408 * s),
        pad=int(48 * s),
        blur_radius=36 * s,
        draw_fn=lambda pd, ox, oy: pd.ellipse(
            [26 * s - ox, 36 * s - oy, 404 * s - ox, 408 * s - oy],
            fill=(100, 116, 139, 22),
        ),
    )

    # 1. Left column main panel + PFP corner reticle brackets
    draw_chamfer_panel(canvas, (34, 34, 394, 641), scale=s, bev_1x=16, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    bx0, by0, bx1, by1 = (62 - 6) * s, (48 - 6) * s, (366 + 6) * s, (352 + 6) * s
    bl = 14 * s
    tc = with_alpha(COL_INK, 125)
    tw = max(1, int(1.3 * s))
    draw.line([(bx0, by0 + bl), (bx0, by0), (bx0 + bl, by0)], fill=tc, width=tw)
    draw.line([(bx1 - bl, by0), (bx1, by0), (bx1, by0 + bl)], fill=tc, width=tw)
    draw.line([(bx0, by1 - bl), (bx0, by1), (bx0 + bl, by1)], fill=tc, width=tw)
    draw.line([(bx1 - bl, by1), (bx1, by1), (bx1, by1 - bl)], fill=tc, width=tw)

    # Status box, [CLASS], [PARTY] panels & static labels ([LOCKED]/[PLAYERAGENCY] drawn dynamically)
    draw_chamfer_panel(canvas, (54, 366, 374, 460), scale=s, bev_1x=11, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.3)
    draw = ImageDraw.Draw(canvas)
    f_meta_lbl = load_mono_font(12 * s, bold=True)

    for idx, label in enumerate(("[CLASS]", "[PARTY]")):
        ry0 = 526 + idx * 52
        draw_chamfer_panel(canvas, (54, ry0, 374, ry0 + 42), scale=s, bev_1x=8, fill=COL_SUBROW_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.1)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 70 * s, (ry0 + 21) * s, label, f_meta_lbl, COL_MUTED, anchor="lm")

    # 2. Top-right header panel, neutral left accent bar, [LVL] & [PWR] pill panels
    draw_chamfer_panel(canvas, (418, 34, 1166, 134), scale=s, bev_1x=(0, 16, 0, 14), fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([418 * s, 46 * s, 422 * s, 122 * s], fill=COL_NEUTRAL_FRAME)
    draw_chamfer_panel(canvas, (440, 92, 552, 120), scale=s, bev_1x=6, fill=COL_MODULE_BG, outline=COL_BORDER, outline_w_1x=1.2)
    draw_chamfer_panel(canvas, (564, 92, 702, 120), scale=s, bev_1x=6, fill=COL_MODULE_BG, outline=COL_BORDER, outline_w_1x=1.2)

    # 3. Mid-right vitals/stats panel & static [EXP] label + stat module panels/icons/labels
    draw_chamfer_panel(canvas, (418, 150, 1166, 292), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 438 * s, 213 * s, "[EXP]", load_mono_font(13 * s, bold=True), COL_EXP_SILVER, anchor="lm")

    f_stat_lbl = load_mono_font(12 * s, bold=True)
    draw_chamfer_panel(canvas, (436, 236, 622, 278), scale=s, bev_1x=7, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.2)
    draw = ImageDraw.Draw(canvas)
    draw_icon(draw, "sword", 455 * s, 257 * s, 16, COL_ATK_RED, scale=s)
    draw_text_vc(draw, 472 * s, 257 * s, "[ATK]", f_stat_lbl, COL_ATK_RED, anchor="lm")

    draw_chamfer_panel(canvas, (634, 236, 782, 278), scale=s, bev_1x=7, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.2)
    draw = ImageDraw.Draw(canvas)
    draw_icon(draw, "shield", 653 * s, 257 * s, 16, COL_DEF_BLUE, scale=s)
    draw_text_vc(draw, 670 * s, 257 * s, "[DEF]", f_stat_lbl, COL_DEF_BLUE, anchor="lm")

    draw_chamfer_panel(canvas, (794, 236, 1148, 278), scale=s, bev_1x=7, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.2)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 832 * s, 257 * s, "TARGET:", f_stat_lbl, COL_MUTED, anchor="lm")

    # 4. Bottom-right [EQUIPMENT] & [PET] outer panels, headers, dividers & 7 slot rows
    f_sec = load_mono_font(13 * s, bold=True)
    draw_chamfer_panel(canvas, (418, 308, 826, 641), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 436 * s, 330 * s, "[EQUIPMENT]", f_sec, COL_MUTED, anchor="lm")
    draw.line([(436 * s, 345 * s), (808 * s, 345 * s)], fill=COL_BORDER_SOFT, width=int(1 * s))

    f_sl = load_mono_font(10 * s, bold=True)
    for idx, (_slot_key, label, _icon_kind) in enumerate(_SLOT_ORDER):
        ry0 = 354 + idx * 39
        ry1 = ry0 + 34
        rcy = (ry0 + ry1) / 2.0
        draw_chamfer_panel(canvas, (434, ry0, 810, ry1), scale=s, bev_1x=6, fill=COL_MODULE_BG, outline=COL_BORDER_SOFT, outline_w_1x=1.0)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 474 * s, rcy * s, f"[{label}]", f_sl, COL_MUTED, anchor="lm")

    draw_chamfer_panel(canvas, (842, 308, 1166, 641), scale=s, bev_1x=12, fill=COL_PANEL_BG, outline=COL_BORDER, outline_w_1x=1.5)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 860 * s, 330 * s, "[PET]", f_sec, COL_MUTED, anchor="lm")
    draw.line([(860 * s, 345 * s), (1148 * s, 345 * s)], fill=COL_BORDER_SOFT, width=int(1 * s))

    return canvas.resize((CARD_W, CARD_H), Image.Resampling.LANCZOS)


def render_profile_card(data: dict, avatar_bytes: bytes | None = None) -> bytes:
    """Render the approved v0.6 /profile card (1200x675 WebP) from plain data dict."""
    backdrop_path = resolve_backdrop_path("profile_backdrop")
    canvas = _get_profile_base_plate(backdrop_path).copy()

    class_name = str(data.get("class_name", "UNKNOWN")).upper()
    status = str(data.get("status", "ALIVE")).upper()
    hp_cur = float(data.get("hp_current", 0.0))
    hp_max = float(data.get("hp_max", 1.0))
    hp_col = COL_HP_ICE if hp_cur > 0 else COL_ASH
    status_col = COL_EMERALD if status == "ALIVE" else (COL_CRIMSON if status == "DOWN" else COL_ASH)

    # =========================================================================
    # 1. LEFT COLUMN: 1:1 LIVE PFP + [ALIVE] BOX + [CLASS] / [PARTY] VALUES
    # =========================================================================
    px0, py0, px1, _py1 = 62, 48, 366, 352  # 304x304 exact 1:1
    p_size = px1 - px0
    p_bev = 17

    pfp_plate = Image.new("RGBA", (p_size, p_size), COL_BACKING)
    pfp_img = _open_image_bytes(avatar_bytes)
    if pfp_img is not None:
        fitted = ImageOps.fit(pfp_img, (p_size, p_size), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        if status == "DEAD":
            fitted = ImageEnhance.Color(fitted).enhance(0.15)
            fitted = ImageEnhance.Brightness(fitted).enhance(0.55)
        pfp_plate.alpha_composite(fitted)
    else:
        pd = ImageDraw.Draw(pfp_plate)
        pd.text((p_size // 2, p_size // 2), "[NO SIGNAL]", font=load_mono_font(15, bold=True), fill=COL_MUTED, anchor="mm")

    if status == "DOWN":
        pfp_plate.alpha_composite(Image.new("RGBA", (p_size, p_size), with_alpha(COL_CRIMSON, 42)))

    canvas.paste(pfp_plate, (px0, py0), get_chamfer_mask(p_size, p_size, p_bev))

    rim_col = COL_CRIMSON if status == "DOWN" else (COL_ASH if status == "DEAD" else COL_NEUTRAL_FRAME)
    rim_overlay = get_chamfer_rim_overlay(p_size, p_size, p_bev, with_alpha(rim_col, 225), outline_w=2.0, pad=6)
    canvas.alpha_composite(rim_overlay, dest=(px0 - 6, py0 - 6))

    # Medium-large box below PFP: ● [ALIVE] / [DOWN] / [DEAD]
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([54, 380, 59, 446], fill=status_col)

    f_status_big = load_display_font(30, semibold=False)
    st_text = f"[{status}]"
    st_w = draw.textbbox((0, 0), st_text, font=f_status_big)[2]
    total_st_w = 24 + st_w
    st_start_x = 214 - total_st_w / 2.0
    dot_cx, dot_cy = st_start_x + 7, 413

    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.5, status_col, glow_radius_1x=11.0, glow_alpha=135, blur_1x=4.0, pad_1x=14),
        dot_cx,
        dot_cy,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, st_start_x + 24, 413, st_text, f_status_big, status_col, anchor="lm")

    # Dynamic slot above [CLASS]: [LOCKED] vs [PLAYERAGENCY]
    if bool(data.get("agency_unlocked", False)):
        draw_chamfer_panel(
            canvas,
            (54, 474, 374, 516),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=(21, 28, 43, 236),
            outline=COL_AGENCY_FRAME,
            outline_w_1x=1.3,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 214, 495, "[PLAYERAGENCY]", load_mono_font(12, bold=True), COL_INK, anchor="mm")
    else:
        draw_chamfer_panel(
            canvas,
            (54, 474, 374, 516),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.1,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 214, 495, "[LOCKED]", load_mono_font(12, bold=True), COL_MUTED, anchor="mm")

    # Rows 2-3: [CLASS] and [PARTY] values
    party_str = data.get("party_name")
    meta_values = (
        (f"[{class_name}]", COL_NEUTRAL_INK),
        (party_str.upper() if party_str else "[NONE]", COL_INK if party_str else COL_DIM),
    )
    for idx, (v, vc) in enumerate(meta_values):
        ry0 = 526 + idx * 52
        vf, vtxt = fit_text(draw, v, 200, lambda sz: load_mono_font(sz, bold=True), 13, 10)
        draw_text_vc(draw, 358, ry0 + 21, vtxt, vf, vc, anchor="rm")

    # =========================================================================
    # 2. TOP-RIGHT HEADER: NICKNAME, [LVL], [PWR], TEAL [ESSENCE]
    # =========================================================================
    nick_font, nick_txt = fit_text(
        draw,
        str(data.get("nickname", "UNKNOWN")).upper(),
        470,
        lambda sz: load_display_font(sz, semibold=False),
        40,
        20,
    )
    draw_text_vc(draw, 440, 64, nick_txt, nick_font, COL_INK, anchor="lm")

    f_pill = load_display_font(16, semibold=False)
    draw_text_vc(draw, 496, 106, f"[LVL] {int(data.get('level', 1))}", f_pill, COL_INK, anchor="mm")
    draw_text_vc(draw, 633, 106, f"[PWR] {_fmt_num(float(data.get('power', 0)))}", f_pill, COL_INK, anchor="mm")

    pending = int(data.get("pending_level_ups", 0))
    if pending > 0:
        pill_txt = f"▲ LVL UP ({pending})" if pending > 1 else "▲ LVL UP"
        draw_chamfer_panel(
            canvas,
            (714, 92, 842, 120),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=(24, 38, 52, 235),
            outline=COL_ESSENCE_TEAL,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 778, 106, pill_txt, load_mono_font(11, bold=True), COL_ESSENCE_TEAL, anchor="mm")

    # [ESSENCE] in teal (#2DD4BF)
    ess_txt = f"{int(data.get('essence', 0)):,}"
    f_ess_num = load_display_font(31, semibold=False)
    ess_w = draw.textbbox((0, 0), ess_txt, font=f_ess_num)[2]
    ess_right = 1144
    ess_cy = 84
    draw_text_vc(draw, ess_right, ess_cy, ess_txt, f_ess_num, COL_ESSENCE_TEAL, anchor="rm")
    diamond_cx = ess_right - ess_w - 23
    _paste_centered(canvas, get_icon_sprite("diamond", 23, COL_ESSENCE_TEAL), diamond_cx, ess_cy)
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, diamond_cx - 19, ess_cy, "[ESSENCE]", load_mono_font(12, bold=True), with_alpha(COL_ESSENCE_TEAL, 215), anchor="rm")

    # =========================================================================
    # 3. MID-RIGHT: [HP] ICE-BLUE & [EXP] SILVER + [ATK] RED, [DEF] BLUE, TARGET
    # =========================================================================
    f_bar_lbl = load_mono_font(13, bold=True)
    f_bar_num = load_display_font(19, semibold=False)

    # [HP] — frozen ice-blue, minimal, NO '+' cross
    draw_text_vc(draw, 438, 178, "[HP]", f_bar_lbl, hp_col, anchor="lm")
    draw_skew_bar(
        canvas, 502, 169, 500, 18, hp_cur / max(1.0, hp_max), hp_col,
        scale=1, supersample=2, segments=14, gap_1x=4.5, skew_1x=7, glow_alpha=55, spec_color=(240, 252, 255, 105),
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 1146, 178, f"{_fmt_num(hp_cur)} / {_fmt_num(hp_max)}", f_bar_num, COL_INK, anchor="rm")

    # [EXP] — matte silver-chalk
    exp_cur = float(data.get("exp_current", 0.0))
    exp_req = max(1.0, float(data.get("exp_required", 1.0)))
    draw_skew_bar(
        canvas, 502, 204, 500, 18, exp_cur / exp_req, COL_EXP_SILVER,
        scale=1, supersample=2, segments=14, gap_1x=4.5, skew_1x=7, glow_alpha=30, spec_color=(255, 255, 255, 55),
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 1146, 213, f"{_fmt_num(exp_cur)} / {_fmt_num(exp_req)}", f_bar_num, COL_INK, anchor="rm")

    # 3 Stat Modules: [ATK] red, [DEF] blue, TARGET
    f_stat_lbl = load_mono_font(12, bold=True)
    f_stat_val = load_display_font(20, semibold=False)

    atk_val_x = 472 + draw.textbbox((0, 0), "[ATK]", font=f_stat_lbl)[2] + 9
    atk_val_txt = _fmt_num(data.get("total_atk", 0))
    draw_text_vc(draw, atk_val_x, 257, atk_val_txt, f_stat_val, COL_ATK_RED, anchor="lm")
    bonus_atk = int(data.get("bonus_atk", 0))
    if bonus_atk > 0:
        atk_w = draw.textbbox((0, 0), atk_val_txt, font=f_stat_val)[2]
        draw_text_vc(draw, atk_val_x + atk_w + 7, 257, f"(+{bonus_atk})", load_mono_font(12, bold=True), COL_ATK_BONUS, anchor="lm")

    def_val_x = 670 + draw.textbbox((0, 0), "[DEF]", font=f_stat_lbl)[2] + 9
    def_val_txt = _fmt_num(data.get("total_def", 0))
    draw_text_vc(draw, def_val_x, 257, def_val_txt, f_stat_val, COL_DEF_BLUE, anchor="lm")
    bonus_def = int(data.get("bonus_def", 0))
    if bonus_def > 0:
        f_def_bonus = load_mono_font(12, bold=True)
        def_w = draw.textbbox((0, 0), def_val_txt, font=f_stat_val)[2]
        bonus_txt = f"(+{bonus_def})"
        bonus_w = draw.textbbox((0, 0), bonus_txt, font=f_def_bonus)[2]
        if def_val_x + def_w + 6 + bonus_w <= 774:
            draw_text_vc(draw, def_val_x + def_w + 6, 257, bonus_txt, f_def_bonus, (110, 165, 255, 255), anchor="lm")

    target = data.get("target")
    t_icon_col = RARITY_COLORS.get(target.get("rarity") or "", COL_NEUTRAL_INK) if target else COL_DIM
    _paste_centered(canvas, get_icon_sprite("crosshair", 16, t_icon_col), 814, 257)
    draw = ImageDraw.Draw(canvas)
    if target:
        rarity = target.get("rarity")
        t_name = str(target["name"]).upper()
        if rarity:
            r_tag = f"[{rarity.upper()}]"
            f_rt = load_mono_font(11, bold=True)
            rt_w = draw.textbbox((0, 0), r_tag, font=f_rt)[2]
            draw_text_vc(draw, 1134, 257, r_tag, f_rt, RARITY_COLORS.get(rarity, COL_NEUTRAL_INK), anchor="rm")
            max_tn = (1134 - rt_w - 10) - 896
        else:
            max_tn = 1134 - 896
        tn_font, tn_txt = fit_text(draw, t_name, max_tn, lambda sz: load_display_font(sz, semibold=False), 16, 11)
        draw_text_vc(draw, 896, 257, tn_txt, tn_font, COL_INK, anchor="lm")
    else:
        draw_text_vc(draw, 896, 257, "[NONE]", load_mono_font(12, bold=True), COL_DIM, anchor="lm")

    # =========================================================================
    # 4. BOTTOM-RIGHT SPLIT: [EQUIPMENT] + [PET]
    # =========================================================================
    f_sl = load_mono_font(10, bold=True)
    f_empty = load_mono_font(10, bold=False)
    for idx, row in enumerate(data.get("equipped", [])):
        ry0 = 354 + idx * 39
        ry1 = ry0 + 34
        rcy = (ry0 + ry1) / 2.0
        item_id = row.get("item_id")
        tier_key = row.get("tier")
        pip_col = TIER_COLORS.get(tier_key, COL_ASH) if item_id else COL_DIM

        if row["slot_key"] == "[MAIN-HAND]" and item_id:
            draw.rectangle([434, ry0 + 5, 438, ry1 - 5], fill=COL_NEUTRAL_FRAME)

        _paste_centered(canvas, get_icon_sprite(row["icon"], 15, pip_col if item_id else COL_DIM), 456, rcy)
        _paste_centered(canvas, get_tier_pip_sprite(pip_col, bool(item_id)), 792, rcy)
        draw = ImageDraw.Draw(canvas)

        lbl_str = f"[{row['label']}]"
        name_x = 474 + draw.textbbox((0, 0), lbl_str, font=f_sl)[2] + 9
        max_name_w = 776 - name_x

        if item_id:
            nm_font, nm_txt = fit_text(draw, clean_item_name(item_id), max_name_w, lambda sz: load_display_font(sz, semibold=True), 15, 11)
            draw_text_vc(draw, name_x, rcy, nm_txt, nm_font, COL_INK, anchor="lm")
        else:
            draw_text_vc(draw, name_x, rcy, "[EMPTY]", f_empty, COL_DIM, anchor="lm")

    # [PET]
    pet = data.get("active_pet")
    if pet:
        pet_tier = str(pet["tier"])
        pet_col = TIER_COLORS.get(pet_tier, COL_NEUTRAL_INK)
        pet_box = (918, 360, 1090, 532)  # 172x172 exact 1:1
        ps = pet_box[2] - pet_box[0]
        pbev = 14

        pet_plate = Image.new("RGBA", (ps, ps), COL_BACKING)
        pet_path = resolve_pet_image_path(str(pet["pet_id"]))
        pet_img = load_thumb_rgba(pet_path, ps, ps, centering=(0.5, 0.45)) if pet_path else None
        if pet_img is not None:
            pet_plate.alpha_composite(pet_img)
        else:
            # Minimal geometric placeholder emblem when pet portrait asset is not yet added
            _paste_centered(pet_plate, get_icon_sprite("diamond", 44, with_alpha(pet_col, 165)), ps / 2, ps / 2 - 10)
            pd = ImageDraw.Draw(pet_plate)
            initials = "".join(part[0] for part in str(pet["name"]).split()[:2]).upper() or "?"
            pd.text((ps / 2, ps / 2 + 44), initials, font=load_mono_font(13, bold=True), fill=COL_MUTED, anchor="mm")

        canvas.paste(pet_plate, (pet_box[0], pet_box[1]), get_chamfer_mask(ps, ps, pbev))

        pet_rim = get_chamfer_rim_overlay(
            ps,
            ps,
            pbev,
            pet_col,
            outline_w=2.0,
            glow_color=with_alpha(pet_col, 130),
            glow_blur=4.0,
            glow_width=4.0,
            pad=16,
        )
        canvas.alpha_composite(pet_rim, dest=(pet_box[0] - 16, pet_box[1] - 16))

        draw = ImageDraw.Draw(canvas)
        pn_font, pn_txt = fit_text(draw, str(pet["name"]).upper(), 284, lambda sz: load_display_font(sz, semibold=False), 22, 14)
        draw_text_vc(draw, 1004, 556, pn_txt, pn_font, COL_INK, anchor="mm")

        f_pt = load_mono_font(11, bold=True)
        tier_w = draw.textbbox((0, 0), pet_tier, font=f_pt)[2]
        lvl_str = f"·  [LVL] {int(pet['level'])}"
        lvl_w = draw.textbbox((0, 0), lvl_str, font=f_pt)[2]
        start_x = 1004 - (tier_w + 10 + lvl_w) / 2.0
        draw_text_vc(draw, start_x, 583, pet_tier, f_pt, pet_col, anchor="lm")
        draw_text_vc(draw, start_x + tier_w + 10, 583, lvl_str, f_pt, COL_INK, anchor="lm")

        elem_txt = f"{pet['element']}  •"
        dust_txt = f"{int(pet['soul_dust']):,} Soul Dust"
        f_pd = load_mono_font(11, bold=False)
        ew = draw.textbbox((0, 0), elem_txt, font=f_pd)[2]
        dw = draw.textbbox((0, 0), dust_txt, font=f_pd)[2]
        rx = 1004 - (ew + 28 + dw) / 2.0
        draw_text_vc(draw, rx, 612, elem_txt, f_pd, COL_MUTED, anchor="lm")
        _paste_centered(canvas, get_icon_sprite("diamond", 13, COL_ESSENCE_TEAL), rx + ew + 14, 612)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, rx + ew + 26, 612, dust_txt, f_pd, COL_INK, anchor="lm")
    else:
        draw_text_vc(draw, 1004, 474, "[NO BOUND COMPANION]", load_mono_font(12, bold=True), COL_DIM, anchor="mm")
        draw_text_vc(draw, 1004, 500, "Use /sanctuary", load_mono_font(11, bold=False), COL_MUTED, anchor="mm")

    final = canvas.convert("RGB")
    buf = io.BytesIO()
    final.save(buf, format="WEBP", quality=92, method=0)
    return buf.getvalue()


class ProfileCardView(discord.ui.LayoutView):
    """Discord Components V2 wrapper for the rendered /profile WebP card."""

    def __init__(
        self,
        nickname: str,
        filename: str = PROFILE_CARD_FILENAME,
        *,
        user_id: str | None = None,
        agency_unlocked: bool = False,
        fallback_text: str | None = None,
    ):
        self.user_id = str(user_id) if user_id is not None else None
        self.agency_unlocked = bool(agency_unlocked)
        super().__init__(timeout=180 if (self.agency_unlocked and self.user_id) else 60)
        if fallback_text is not None:
            content_item: discord.ui.Item = discord.ui.TextDisplay(fallback_text)
        else:
            content_item = discord.ui.MediaGallery(
                discord.MediaGalleryItem(f"attachment://{filename}", description=f"Profile card for {nickname}")
            )
        self.add_item(discord.ui.Container(content_item, accent_color=0x2B354C))
        if self.agency_unlocked and self.user_id:
            btn = discord.ui.Button(label="[PLAYERAGENCY]", style=discord.ButtonStyle.secondary)
            btn.callback = self._open_agency_menu
            self.add_item(discord.ui.ActionRow(btn))

    async def _open_agency_menu(self, interaction: discord.Interaction) -> None:
        if not self.user_id or str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("❌ This profile does not belong to you.", ephemeral=True)
            return
        await interaction.response.defer()
        from services.agency_ui import open_agency_menu_in_place

        await open_agency_menu_in_place(interaction, self.user_id)


def build_profile_fallback_embed(data: dict) -> discord.Embed:
    """Concise text fallback used only if Pillow card rendering fails unexpectedly."""
    status = data.get("status", "ALIVE")
    agency_tag = "[PLAYERAGENCY]" if data.get("agency_unlocked") else "[LOCKED]"
    bonus_def = int(data.get("bonus_def", 0))
    def_suffix = f" (+{bonus_def})" if bonus_def > 0 else ""
    target = data.get("target")
    target_txt = f"{target['name']} [{target['rarity']}]" if target and target.get("rarity") else (target["name"] if target else "[NONE]")
    pet = data.get("active_pet")
    pet_txt = f"{pet['name']} `{pet['tier']}` `[LVL] {pet['level']}`" if pet else "[NONE]"
    embed = discord.Embed(
        title=f"{data['nickname']} — [{status}]",
        description=(
            f"`[LVL] {data['level']}` • `[PWR] {_fmt_num(data['power'])}` • `[ESSENCE]` `{data['essence']:,}`\n"
            f"`{agency_tag}` • `[CLASS]` `[{data['class_name']}]` • `[PARTY]` `{data.get('party_name') or '[NONE]'}`"
        ),
        color=0x2B354C,
    )
    embed.add_field(name="[HP]", value=f"`{_fmt_num(data['hp_current'])} / {_fmt_num(data['hp_max'])}`", inline=True)
    embed.add_field(name="[EXP]", value=f"`{_fmt_num(data['exp_current'])} / {_fmt_num(data['exp_required'])}`", inline=True)
    embed.add_field(name="[ATK] / [DEF]", value=f"`{_fmt_num(data['total_atk'])}` (+{data['bonus_atk']}) / `{_fmt_num(data['total_def'])}`{def_suffix}", inline=True)
    embed.add_field(name="TARGET", value=f"`{target_txt}`", inline=True)
    embed.add_field(name="[PET]", value=pet_txt, inline=True)
    return embed
