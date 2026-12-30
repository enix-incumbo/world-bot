"""Pillow renderers, data collectors, and V2 UI builders for /leaderboard and /party.

Design reference: docs/ui/SOCIAL_CARDS_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Layering: imports only stdlib, discord, PIL, core.*, models.player, services.down, services.ui_v2.
"""
from __future__ import annotations

import logging
import os

import discord
from PIL import Image, ImageDraw, ImageOps

from core.config import load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.paths import DB_FILE, ITEMS_FILE
from core.ui_render import (
    COL_AGENCY_FRAME,
    COL_ASH,
    COL_BORDER,
    COL_BORDER_SOFT,
    COL_CRIMSON,
    COL_DIM,
    COL_EMERALD,
    COL_HP_ICE,
    COL_INK,
    COL_MODULE_BG,
    COL_MUTED,
    COL_NEUTRAL_FRAME,
    COL_NEUTRAL_INK,
    COL_PANEL_BG,
    COL_SUBROW_BG,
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
    render_webp_bytes,
    resolve_ui_backdrop_path,
    with_alpha,
)
from models.player import Player, remove_from_party
from services.down import check_player_can_act
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_DOWN,
    ACCENT_NEUTRAL,
    SingleCardView,
    TacticalPanelView,
)

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS & FILENAMES
# ==============================================================================

SOCIAL_CARD_W, SOCIAL_CARD_H = 1200, 675
LEADERBOARD_CARD_FILENAME = "leaderboard.webp"
PARTY_CARD_FILENAME = "party.webp"
PARTY_MAX_MEMBERS = 5


# ==============================================================================
# SHARED HELPERS & SINGLE LRU BASE PLATE
# ==============================================================================


def _paste_centered(canvas: Image.Image, sprite: Image.Image, cx: float, cy: float) -> None:
    canvas.alpha_composite(
        sprite,
        dest=(int(round(cx - sprite.width / 2.0)), int(round(cy - sprite.height / 2.0))),
    )


def _get_social_plate() -> Image.Image:
    backdrop_path = resolve_ui_backdrop_path("profile_backdrop")
    key = f"social_card_675:{backdrop_path or 'void'}"

    def _build() -> Image.Image:
        canvas: Image.Image | None = None
        if backdrop_path and os.path.isfile(backdrop_path):
            try:
                with Image.open(backdrop_path) as img:
                    canvas = ImageOps.fit(
                        img.convert("RGBA"),
                        (SOCIAL_CARD_W, SOCIAL_CARD_H),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
            except OSError:
                logger.warning("Unable to load social card backdrop at %s", backdrop_path)
        if canvas is None:
            canvas = Image.new("RGBA", (SOCIAL_CARD_W, SOCIAL_CARD_H), COL_VOID)

        canvas.alpha_composite(Image.new("RGBA", (SOCIAL_CARD_W, SOCIAL_CARD_H), (6, 8, 12, 124)))
        draw_chamfer_panel(
            canvas,
            (30, 26, SOCIAL_CARD_W - 30, SOCIAL_CARD_H - 26),
            scale=1,
            supersample=2,
            bev_1x=(0, 16, 0, 14),
            fill=COL_PANEL_BG,
            outline=COL_BORDER,
            outline_w_1x=1.5,
        )
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([30, 42, 36, SOCIAL_CARD_H - 42], fill=COL_NEUTRAL_FRAME)
        return canvas

    return get_cached_plate(key, _build)


def _status_style(status: str) -> tuple[str, tuple[int, int, int, int]]:
    upper = str(status or "ALIVE").upper()
    if upper == "DEAD":
        return "[DEAD]", COL_ASH
    if upper == "DOWN":
        return "[DOWN]", COL_CRIMSON
    return "[ALIVE]", COL_EMERALD


def _clean_label(value: str | None, default: str = "UNKNOWN") -> str:
    raw = str(value or "").strip()
    return raw.upper() if raw else default


def is_player_blocked(player: Player, guild_id: int | str | None) -> bool:
    """Return True if the player cannot act (unregistered, wrong World, DEAD, or DOWN) without doing I/O."""
    if not getattr(player, "is_registered", False):
        return True
    if guild_id and player.home_guild_id and str(player.home_guild_id) != str(guild_id):
        return True
    return player.is_dead or player.is_down or not player.is_alive


# ==============================================================================
# LEADERBOARD COLLECTOR, RENDERER & FALLBACK
# ==============================================================================


async def collect_leaderboard_data(
    guild_id: str | int,
    *,
    guild_name: str | None = None,
    bot=None,
    items_db: dict | None = None,
) -> dict:
    """Collect Top 8 players in this World and cross-world stats (Alive/Fallen/Zones, zero buildings)."""
    guild_id_str = str(guild_id)
    db_items = items_db if items_db is not None else load_json(ITEMS_FILE)

    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT user_id FROM players WHERE (home_guild_id = ? OR home_guild_id IS NULL) AND status != 'DEAD'",
            (guild_id_str,),
        ) as cur:
            player_rows = await cur.fetchall()

        async with db.execute(
            "SELECT guild_id, heart_hp_current, heart_hp_max, cave_unlocked FROM worlds"
        ) as cur_w:
            all_worlds = await cur_w.fetchall()

        worlds: list[dict] = []
        for w in all_worlds:
            w_gid = str(w["guild_id"])
            w_guild = bot.get_guild(int(w_gid)) if (bot is not None and w_gid.isdigit()) else None
            if w_guild is not None and getattr(w_guild, "name", None):
                w_name = str(w_guild.name)
            elif w_gid == guild_id_str and guild_name:
                w_name = str(guild_name)
            else:
                w_name = f"World #{w_gid[-4:]}"

            async with db.execute(
                "SELECT count(*) FROM players WHERE home_guild_id = ? AND status != 'DEAD'",
                (w_gid,),
            ) as c1:
                alive_cnt = int((await c1.fetchone())[0])
            async with db.execute(
                "SELECT count(*) FROM players WHERE home_guild_id = ? AND status = 'DEAD'",
                (w_gid,),
            ) as c2:
                fallen_cnt = int((await c2.fetchone())[0])

            cave_unlocked = bool(int(w["cave_unlocked"] or 0))
            worlds.append(
                {
                    "guild_id": w_gid,
                    "name": w_name,
                    "is_current": w_gid == guild_id_str,
                    "alive": alive_cnt,
                    "fallen": fallen_cnt,
                    "cave_unlocked": cave_unlocked,
                    "zones": "FOREST + CAVE" if cave_unlocked else "FOREST",
                }
            )

    worlds.sort(key=lambda w: (not w["is_current"], -w["alive"], -int(w["cave_unlocked"]), w["name"].lower()))

    scored: list[tuple[float, int, str, Player]] = []
    for r in player_rows:
        p = await Player.create(r["user_id"])
        power = float(p.get_power(db_items))
        level = int(getattr(p, "level", 1) or 1)
        nick = str(getattr(p, "nickname", "Unknown") or "Unknown")
        scored.append((power, level, nick.lower(), p))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))

    players: list[dict] = []
    for idx, (power, level, _nick_key, p) in enumerate(scored[:8], start=1):
        players.append(
            {
                "rank": idx,
                "user_id": str(p.user_id),
                "nickname": str(getattr(p, "nickname", "Unknown") or "Unknown"),
                "class_name": str(getattr(p, "class_name", "WARRIOR") or "WARRIOR").strip("[] ").upper(),
                "level": level,
                "power": power,
                "status": "DOWN" if p.is_down else "ALIVE",
            }
        )

    resolved_world_name = guild_name
    if not resolved_world_name and bot is not None and guild_id_str.isdigit():
        g = bot.get_guild(int(guild_id_str))
        if g is not None and getattr(g, "name", None):
            resolved_world_name = str(g.name)
    if not resolved_world_name:
        resolved_world_name = f"World #{guild_id_str[-4:]}"

    return {
        "guild_id": guild_id_str,
        "world_name": str(resolved_world_name),
        "players": players,
        "worlds": worlds,
    }


def render_leaderboard_card(data: dict) -> bytes:
    """Render the /leaderboard card (1200x675 WebP). Neutral [CLASS]/[LVL]/[PWR]; zero buildings."""
    canvas = _get_social_plate().copy()

    world_name = _clean_label(data.get("world_name"), "WORLD")
    players = list(data.get("players") or [])[:8]
    worlds = list(data.get("worlds") or [])

    # 1. HEADER
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 58, 56, "[LEADERBOARD]", load_mono_font(13, bold=True), COL_NEUTRAL_INK, anchor="lm")
    w_font, w_txt = fit_text(draw, world_name, 780, lambda sz: load_display_font(sz, semibold=False), 30, 18)
    draw_text_vc(draw, 58, 84, w_txt, w_font, COL_INK, anchor="lm")

    draw_text_vc(
        draw,
        1142,
        56,
        f"TOP {len(players)} PLAYERS",
        load_mono_font(12, bold=True),
        COL_MUTED,
        anchor="rm",
    )
    draw_text_vc(
        draw,
        1142,
        84,
        f"{len(worlds)} {'WORLD' if len(worlds) == 1 else 'WORLDS'}",
        load_mono_font(13, bold=True),
        COL_NEUTRAL_INK,
        anchor="rm",
    )
    draw.line([(58, 108), (1142, 108)], fill=COL_BORDER_SOFT, width=1)

    # 2. LEFT COLUMN: TOP 8 [PLAYERS] (x=58..748)
    f_sec = load_mono_font(12, bold=True)
    f_col = load_mono_font(11, bold=True)
    draw_text_vc(draw, 58, 130, "[PLAYERS]", f_sec, COL_NEUTRAL_INK, anchor="lm")
    draw_text_vc(draw, 478, 130, "[CLASS]", f_col, COL_MUTED, anchor="mm")
    draw_text_vc(draw, 592, 130, "[LVL]", f_col, COL_MUTED, anchor="mm")
    draw_text_vc(draw, 728, 130, "[PWR]", f_col, COL_MUTED, anchor="rm")

    if not players:
        draw_chamfer_panel(
            canvas,
            (58, 152, 748, 617),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 403, 384, "[NO ACTIVE PLAYERS]", load_mono_font(16, bold=True), COL_DIM, anchor="mm")
    else:
        row_y0 = 152.0
        row_h = 52.0
        row_gap = 7.0
        f_rank = load_display_font(18, semibold=False)
        f_cls = load_mono_font(12, bold=True)
        f_lvl = load_display_font(17, semibold=False)
        f_pwr = load_display_font(17, semibold=False)

        for idx, p in enumerate(players):
            y0 = row_y0 + idx * (row_h + row_gap)
            y1 = y0 + row_h
            yc = (y0 + y1) / 2.0
            rank = int(p.get("rank", idx + 1))
            is_top = rank == 1
            nick = _clean_label(p.get("nickname"), "UNKNOWN")
            cls_tag = f"[{_clean_label(p.get('class_name'), 'WARRIOR').strip('[] ')}]"
            lvl_str = str(max(1, int(p.get("level", 1))))
            pwr_str = fmt_num(float(p.get("power", 0.0)))

            outline_col = COL_AGENCY_FRAME if is_top else COL_BORDER_SOFT
            stripe_col = COL_AGENCY_FRAME if is_top else COL_NEUTRAL_FRAME
            draw_chamfer_panel(
                canvas,
                (58, y0, 748, y1),
                scale=1,
                supersample=2,
                bev_1x=6,
                fill=COL_MODULE_BG,
                outline=outline_col,
                outline_w_1x=1.3 if is_top else 1.1,
            )
            draw = ImageDraw.Draw(canvas)
            draw.rectangle([58, int(y0 + 7), 63, int(y1 - 7)], fill=stripe_col)

            draw_text_vc(draw, 84, yc, f"#{rank}", f_rank, COL_INK if is_top else COL_MUTED, anchor="mm")
            nf, ntxt = fit_text(draw, nick, 280, lambda sz: load_display_font(sz, semibold=True), 17, 11)
            draw_text_vc(draw, 112, yc, ntxt, nf, COL_INK, anchor="lm")
            draw_text_vc(draw, 478, yc, cls_tag, f_cls, COL_NEUTRAL_INK, anchor="mm")
            draw_text_vc(draw, 592, yc, lvl_str, f_lvl, COL_INK, anchor="mm")
            draw_text_vc(draw, 728, yc, pwr_str, f_pwr, COL_INK, anchor="rm")

    # 3. RIGHT COLUMN: CROSS-WORLD COMPARISON (x=768..1142, ZERO BUILDINGS)
    draw_text_vc(draw, 768, 130, "[WORLDS]", f_sec, COL_NEUTRAL_INK, anchor="lm")

    if not worlds:
        draw_chamfer_panel(
            canvas,
            (768, 152, 1142, 617),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 955, 384, "[NO WORLDS]", load_mono_font(16, bold=True), COL_DIM, anchor="mm")
    else:
        shown_worlds = worlds[:6]
        if len(shown_worlds) <= 4:
            card_h = 98.0
            card_gap = 12.0
        else:
            card_h = 71.0
            card_gap = 7.0

        dot_alive = get_glow_dot_sprite(3.5, COL_EMERALD, glow_radius_1x=6.0, glow_alpha=110, blur_1x=2.5, pad_1x=8)
        dot_fallen = get_glow_dot_sprite(3.5, COL_ASH, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=8)
        f_stat = load_mono_font(11, bold=True)
        f_tag = load_mono_font(9, bold=True)

        for idx, w in enumerate(shown_worlds):
            y0 = 152.0 + idx * (card_h + card_gap)
            y1 = y0 + card_h
            is_cur = bool(w.get("is_current"))
            w_title = _clean_label(w.get("name"), "WORLD")
            alive_c = int(w.get("alive", 0))
            fallen_c = int(w.get("fallen", 0))
            zones_str = str(w.get("zones") or ("FOREST + CAVE" if w.get("cave_unlocked") else "FOREST")).upper()

            draw_chamfer_panel(
                canvas,
                (768, y0, 1142, y1),
                scale=1,
                supersample=2,
                bev_1x=8,
                fill=COL_MODULE_BG,
                outline=COL_AGENCY_FRAME if is_cur else COL_BORDER_SOFT,
                outline_w_1x=1.3 if is_cur else 1.1,
            )
            draw = ImageDraw.Draw(canvas)
            top_y = y0 + (28.0 if card_h >= 90 else 22.0)
            bot_y = y1 - (26.0 if card_h >= 90 else 20.0)

            name_max_w = 236.0 if is_cur else 334.0
            wf, wtxt = fit_text(draw, w_title, name_max_w, lambda sz: load_display_font(sz, semibold=True), 17, 11)
            draw_text_vc(draw, 786, top_y, wtxt, wf, COL_INK, anchor="lm")

            if is_cur:
                draw_chamfer_panel(
                    canvas,
                    (1036, top_y - 10, 1126, top_y + 10),
                    scale=1,
                    supersample=2,
                    bev_1x=4,
                    fill=COL_SUBROW_BG,
                    outline=COL_AGENCY_FRAME,
                    outline_w_1x=1.0,
                )
                draw = ImageDraw.Draw(canvas)
                draw_text_vc(draw, 1081, top_y, "[THIS WORLD]", f_tag, COL_NEUTRAL_INK, anchor="mm")

            draw.line([(786, (top_y + bot_y) / 2.0), (1126, (top_y + bot_y) / 2.0)], fill=COL_BORDER_SOFT, width=1)

            _paste_centered(canvas, dot_alive, 792, bot_y)
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 804, bot_y, f"ALIVE {alive_c}", f_stat, COL_EMERALD, anchor="lm")

            _paste_centered(canvas, dot_fallen, 888, bot_y)
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 900, bot_y, f"FALLEN {fallen_c}", f_stat, COL_ASH, anchor="lm")

            zf, ztxt = fit_text(draw, zones_str, 130, lambda sz: load_mono_font(sz, bold=True), 11, 9)
            draw_text_vc(draw, 1126, bot_y, ztxt, zf, COL_NEUTRAL_INK, anchor="rm")

        if len(worlds) > 6:
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(
                draw,
                1142,
                630,
                f"+{len(worlds) - 6} MORE WORLDS",
                load_mono_font(11, bold=True),
                COL_MUTED,
                anchor="rm",
            )

    return render_webp_bytes(canvas, quality=90, method=0)


def build_leaderboard_fallback_text(data: dict) -> str:
    """Build a clean Section 0 V2 TextDisplay fallback for /leaderboard (zero emojis, zero buildings)."""
    world_name = str(data.get("world_name") or "World")
    players = list(data.get("players") or [])[:8]
    worlds = list(data.get("worlds") or [])

    lines = [f"## [LEADERBOARD] {world_name}", "**[PLAYERS]**"]
    if players:
        for idx, p in enumerate(players, start=1):
            rank = int(p.get("rank", idx))
            nick = str(p.get("nickname") or "Unknown")
            cls_name = str(p.get("class_name") or "WARRIOR").strip("[] ").upper()
            lvl = max(1, int(p.get("level", 1)))
            pwr = fmt_num(float(p.get("power", 0.0)))
            lines.append(f"`#{rank}` **{nick}** — `[{cls_name}]` `[LVL] {lvl}` · `[PWR] {pwr}`")
    else:
        lines.append("[NO ACTIVE PLAYERS]")

    lines.append("")
    lines.append("**[WORLDS]**")
    if worlds:
        for w in worlds:
            name = str(w.get("name") or "World")
            alive_c = int(w.get("alive", 0))
            fallen_c = int(w.get("fallen", 0))
            zones = str(w.get("zones") or ("FOREST + CAVE" if w.get("cave_unlocked") else "FOREST"))
            cur_tag = " `[THIS WORLD]`" if w.get("is_current") else ""
            lines.append(f"- **{name}**{cur_tag} — Alive `{alive_c}` | Fallen `{fallen_c}` | Zones `{zones}`")
    else:
        lines.append("[NO WORLDS]")

    return "\n".join(lines)


def build_leaderboard_view(data: dict, card_bytes: bytes | None) -> SingleCardView:
    """Wrap the rendered leaderboard card (or clean fallback) in a SingleCardView."""
    world_name = str(data.get("world_name") or "World")
    if card_bytes is not None:
        return SingleCardView(
            LEADERBOARD_CARD_FILENAME,
            description=f"[LEADERBOARD] {world_name}",
            accent_color=ACCENT_NEUTRAL,
            timeout=None,
        )
    return SingleCardView(
        None,
        fallback_text=build_leaderboard_fallback_text(data),
        accent_color=ACCENT_NEUTRAL,
        timeout=None,
    )


# ==============================================================================
# PARTY COLLECTOR, RENDERER & FALLBACK
# ==============================================================================


async def collect_party_data(party_id: str, *, items_db: dict | None = None) -> dict | None:
    """Collect party header and up to 5 members sorted Leader-first, then Power descending."""
    db_items = items_db if items_db is not None else load_json(ITEMS_FILE)

    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT party_id, party_name, leader_id, guild_id FROM parties WHERE party_id = ?",
            (str(party_id),),
        ) as cur:
            party_row = await cur.fetchone()
        if not party_row:
            return None

        async with db.execute("SELECT user_id FROM players WHERE party_id = ?", (str(party_id),)) as cur_m:
            member_rows = await cur_m.fetchall()

    leader_id = str(party_row["leader_id"] or "")
    members: list[dict] = []
    for r in member_rows:
        m = await Player.create(r["user_id"])
        if m.is_dead:
            status = "DEAD"
        elif m.is_down:
            status = "DOWN"
        else:
            status = "ALIVE"
        members.append(
            {
                "user_id": str(m.user_id),
                "nickname": str(getattr(m, "nickname", "Unknown") or "Unknown"),
                "class_name": str(getattr(m, "class_name", "WARRIOR") or "WARRIOR").strip("[] ").upper(),
                "level": max(1, int(getattr(m, "level", 1) or 1)),
                "power": float(m.get_power(db_items)),
                "hp_current": float(getattr(m, "hp_current", 0.0)),
                "hp_max": max(1.0, float(getattr(m, "hp_max", 100.0))),
                "status": status,
                "is_leader": str(m.user_id) == leader_id,
            }
        )

    members.sort(key=lambda mem: (not mem["is_leader"], -mem["power"], mem["nickname"].lower()))
    capped = members[:PARTY_MAX_MEMBERS]
    total_power = round(sum(float(mem["power"]) for mem in capped), 1)

    return {
        "party_id": str(party_row["party_id"]),
        "party_name": str(party_row["party_name"] or "Party"),
        "leader_id": leader_id,
        "member_count": len(members),
        "max_members": PARTY_MAX_MEMBERS,
        "total_power": total_power,
        "members": capped,
    }


def render_party_card(data: dict) -> bytes:
    """Render the /party roster card (1200x675 WebP). Up to 5 slots; neutral [CLASS]/[LVL]/[PWR]."""
    canvas = _get_social_plate().copy()

    party_name = _clean_label(data.get("party_name"), "PARTY")
    members = list(data.get("members") or [])[:PARTY_MAX_MEMBERS]
    member_count = int(data.get("member_count", len(members)))
    max_members = max(PARTY_MAX_MEMBERS, int(data.get("max_members", PARTY_MAX_MEMBERS)))
    total_power = float(data.get("total_power", sum(float(m.get("power", 0.0)) for m in members)))

    # 1. HEADER
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 58, 56, "[PARTY]", load_mono_font(13, bold=True), COL_NEUTRAL_INK, anchor="lm")
    p_font, p_txt = fit_text(draw, party_name, 700, lambda sz: load_display_font(sz, semibold=False), 32, 18)
    draw_text_vc(draw, 58, 86, p_txt, p_font, COL_INK, anchor="lm")

    # Neutral KPI boxes
    kpi_specs = (
        (796, 962, "[MEMBERS]", f"{member_count} / {max_members}"),
        (976, 1142, "[PWR]", fmt_num(total_power)),
    )
    f_kpi_lbl = load_mono_font(11, bold=True)
    for x0, x1, lbl, val in kpi_specs:
        draw_chamfer_panel(
            canvas,
            (x0, 44, x1, 100),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, x0 + 14, 72, lbl, f_kpi_lbl, COL_MUTED, anchor="lm")
        vf, vt = fit_text(draw, val, 84, lambda sz: load_display_font(sz, semibold=False), 20, 14)
        draw_text_vc(draw, x1 - 14, 72, vt, vf, COL_INK, anchor="rm")

    draw.line([(58, 114), (1142, 114)], fill=COL_BORDER_SOFT, width=1)

    # 2. COLUMN HEADERS
    f_col = load_mono_font(11, bold=True)
    draw_text_vc(draw, 58, 134, "[ROSTER]", f_col, COL_NEUTRAL_INK, anchor="lm")
    draw_text_vc(draw, 548, 134, "[CLASS]", f_col, COL_MUTED, anchor="mm")
    draw_text_vc(draw, 676, 134, "[LVL]", f_col, COL_MUTED, anchor="mm")
    draw_text_vc(draw, 786, 134, "[PWR]", f_col, COL_MUTED, anchor="rm")
    draw_text_vc(draw, 814, 134, "[HP]", f_col, COL_MUTED, anchor="lm")
    draw_text_vc(draw, 1066, 134, "[STATUS]", f_col, COL_MUTED, anchor="mm")

    # 3. 5 ROSTER SLOTS
    slot_y0 = 152.0
    slot_h = 84.0
    slot_gap = 12.0
    f_idx = load_display_font(20, semibold=False)
    f_badge = load_mono_font(10, bold=True)
    f_cls = load_mono_font(12, bold=True)
    f_num = load_display_font(20, semibold=False)
    f_hp = load_mono_font(11, bold=True)
    f_status = load_mono_font(12, bold=True)

    for idx in range(PARTY_MAX_MEMBERS):
        y0 = slot_y0 + idx * (slot_h + slot_gap)
        y1 = y0 + slot_h
        yc = (y0 + y1) / 2.0

        if idx >= len(members):
            draw_chamfer_panel(
                canvas,
                (58, y0, 1142, y1),
                scale=1,
                supersample=2,
                bev_1x=8,
                fill=COL_SUBROW_BG,
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.0,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 84, yc, f"#{idx + 1}", f_idx, COL_DIM, anchor="mm")
            draw_text_vc(draw, 116, yc, "[OPEN SLOT]", load_mono_font(13, bold=True), COL_DIM, anchor="lm")
            continue

        mem = members[idx]
        is_leader = bool(mem.get("is_leader"))
        nick = _clean_label(mem.get("nickname"), "UNKNOWN")
        cls_tag = f"[{_clean_label(mem.get('class_name'), 'WARRIOR').strip('[] ')}]"
        lvl_str = str(max(1, int(mem.get("level", 1))))
        pwr_str = fmt_num(float(mem.get("power", 0.0)))
        hp_max = max(1.0, float(mem.get("hp_max", 100.0)))
        hp_cur = max(0.0, float(mem.get("hp_current", 0.0)))
        hp_ratio = max(0.0, min(1.0, hp_cur / hp_max))
        status_tag, status_col = _status_style(str(mem.get("status") or "ALIVE"))
        hp_col = COL_HP_ICE if hp_cur > 0.0 else COL_ASH

        draw_chamfer_panel(
            canvas,
            (58, y0, 1142, y1),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=COL_AGENCY_FRAME if is_leader else COL_BORDER_SOFT,
            outline_w_1x=1.4 if is_leader else 1.1,
        )
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([58, int(y0 + 8), 63, int(y1 - 8)], fill=COL_AGENCY_FRAME if is_leader else COL_NEUTRAL_FRAME)
        draw_text_vc(draw, 84, yc, f"#{idx + 1}", f_idx, COL_INK if is_leader else COL_MUTED, anchor="mm")

        if is_leader:
            draw_chamfer_panel(
                canvas,
                (112, yc - 12, 192, yc + 12),
                scale=1,
                supersample=2,
                bev_1x=4,
                fill=COL_SUBROW_BG,
                outline=COL_AGENCY_FRAME,
                outline_w_1x=1.1,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 152, yc, "[LEADER]", f_badge, COL_INK, anchor="mm")
            name_x = 206.0
        else:
            name_x = 112.0

        max_name_w = 458.0 - name_x
        nf, ntxt = fit_text(draw, nick, max_name_w, lambda sz: load_display_font(sz, semibold=True), 20, 12)
        draw_text_vc(draw, name_x, yc, ntxt, nf, COL_INK, anchor="lm")

        # Neutral [CLASS] pill
        draw_chamfer_panel(
            canvas,
            (476, yc - 15, 620, yc + 15),
            scale=1,
            supersample=2,
            bev_1x=5,
            fill=COL_SUBROW_BG,
            outline=COL_NEUTRAL_FRAME,
            outline_w_1x=1.1,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 548, yc, cls_tag, f_cls, COL_NEUTRAL_INK, anchor="mm")

        # Neutral [LVL] and [PWR]
        draw_text_vc(draw, 676, yc, lvl_str, f_num, COL_INK, anchor="mm")
        draw_text_vc(draw, 786, yc, pwr_str, f_num, COL_INK, anchor="rm")

        # Mini [HP] bar
        draw_text_vc(draw, 814, yc - 13, "[HP]", f_hp, hp_col, anchor="lm")
        hp_label = f"{fmt_num(hp_cur)}/{fmt_num(hp_max)}"
        draw_text_vc(draw, 974, yc - 13, hp_label, f_hp, COL_MUTED, anchor="rm")
        draw_skew_bar(
            canvas,
            814.0,
            yc + 2.0,
            160.0,
            14.0,
            hp_ratio,
            hp_col,
            scale=1,
            supersample=2,
            segments=10,
            gap_1x=3.0,
            skew_1x=4.5,
            glow_alpha=40 if hp_ratio > 0 else 0,
        )

        # Semantic status pill
        draw_chamfer_panel(
            canvas,
            (1002, yc - 17, 1130, yc + 17),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_SUBROW_BG,
            outline=with_alpha(status_col, 210),
            outline_w_1x=1.2,
        )
        dot_sprite = get_glow_dot_sprite(
            4.0,
            status_col,
            glow_radius_1x=7.0 if status_col != COL_ASH else 0.0,
            glow_alpha=120 if status_col != COL_ASH else 0,
            blur_1x=3.0,
            pad_1x=10,
        )
        _paste_centered(canvas, dot_sprite, 1020, yc)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 1072, yc, status_tag, f_status, status_col, anchor="mm")

    return render_webp_bytes(canvas, quality=90, method=0)


def build_party_fallback_text(data: dict) -> str:
    """Build a clean Section 0 V2 TextDisplay fallback for /party."""
    party_name = str(data.get("party_name") or "Party")
    members = list(data.get("members") or [])[:PARTY_MAX_MEMBERS]
    member_count = int(data.get("member_count", len(members)))
    max_members = max(PARTY_MAX_MEMBERS, int(data.get("max_members", PARTY_MAX_MEMBERS)))
    total_power = float(data.get("total_power", sum(float(m.get("power", 0.0)) for m in members)))

    lines = [
        f"## [PARTY] {party_name}",
        f"`[MEMBERS]` `{member_count} / {max_members}` · `[PWR]` `{fmt_num(total_power)}`",
    ]
    if members:
        lines.append("")
        for idx, mem in enumerate(members, start=1):
            nick = str(mem.get("nickname") or "Unknown")
            cls_name = str(mem.get("class_name") or "WARRIOR").strip("[] ").upper()
            lvl = max(1, int(mem.get("level", 1)))
            pwr = fmt_num(float(mem.get("power", 0.0)))
            status_tag, _ = _status_style(str(mem.get("status") or "ALIVE"))
            leader_tag = " `[LEADER]`" if mem.get("is_leader") else ""
            lines.append(
                f"`#{idx}` **{nick}**{leader_tag} — `[{cls_name}]` `[LVL] {lvl}` · `[PWR] {pwr}` · `{status_tag}`"
            )
    else:
        lines.append("\n[OPEN SLOT]")
    return "\n".join(lines)


def build_party_view(data: dict, card_bytes: bytes | None) -> SingleCardView:
    """Wrap the rendered party roster card (or clean fallback) in a SingleCardView."""
    party_name = str(data.get("party_name") or "Party")
    if card_bytes is not None:
        return SingleCardView(
            PARTY_CARD_FILENAME,
            description=f"[PARTY] {party_name}",
            accent_color=ACCENT_NEUTRAL,
            timeout=None,
        )
    return SingleCardView(
        None,
        fallback_text=build_party_fallback_text(data),
        accent_color=ACCENT_NEUTRAL,
        timeout=None,
    )


# ==============================================================================
# ZERO-PILLOW TACTICAL PANEL V2 VIEWS FOR PARTY LIFECYCLE
# ==============================================================================


def build_party_created_view(party_name: str, *, leader_nickname: str | None = None) -> TacticalPanelView:
    """Build the V2 confirmation panel sent after creating a new [PARTY]."""
    leader_line = f"**[LEADER]** {leader_nickname}\n" if leader_nickname else ""
    body = (
        f"Founded `[PARTY]` **{party_name}**.\n"
        f"{leader_line}"
        f"`[MEMBERS]` `1 / {PARTY_MAX_MEMBERS}`\n"
        "Use `/party_invite` to recruit members or `/party` to inspect your roster."
    )
    return TacticalPanelView(
        title="[PARTY] CREATED",
        body=body,
        accent_color=ACCENT_NEUTRAL,
        timeout=None,
    )


def build_party_joined_view(nickname: str, party_name: str) -> TacticalPanelView:
    """Build the V2 announcement panel sent when a player joins a [PARTY]."""
    return TacticalPanelView(
        title="[PARTY] MEMBER JOINED",
        body=f"**{nickname}** joined `[PARTY]` **{party_name}**.",
        accent_color=ACCENT_ALIVE,
        timeout=None,
    )


class PartyInviteView(TacticalPanelView):
    """Zero-Pillow V2 invitation panel preserving btn_accept and btn_reject attributes."""

    def __init__(
        self,
        inviter_id: str,
        target_id: str,
        party_id: str,
        party_name: str,
        *,
        inviter_name: str | None = None,
    ):
        self.inviter_id = str(inviter_id)
        self.target_id = str(target_id)
        self.party_id = str(party_id)
        self.party_name = str(party_name)
        self.inviter_name = str(inviter_name) if inviter_name else None
        self.resolved = False

        self.btn_accept = discord.ui.Button(label="[ACCEPT]", style=discord.ButtonStyle.success)
        self.btn_accept.callback = self._on_accept
        self.btn_reject = discord.ui.Button(label="[DECLINE]", style=discord.ButtonStyle.danger)
        self.btn_reject.callback = self._on_reject

        inviter_label = f"**{self.inviter_name}**" if self.inviter_name else f"<@{self.inviter_id}>"
        body = (
            f"<@{self.target_id}>\n"
            f"{inviter_label} invited you to join `[PARTY]` **{self.party_name}**."
        )
        super().__init__(
            title="[PARTY] INVITATION",
            body=body,
            footer="Respond using the controls below",
            accent_color=ACCENT_NEUTRAL,
            action_rows=[[self.btn_accept, self.btn_reject]],
            timeout=300.0,
        )

    def _rebuild_state(self, status_tag: str, summary: str, accent_color: int) -> None:
        self.btn_accept.disabled = True
        self.btn_reject.disabled = True
        self.resolved = True
        self.stop()

        inviter_label = f"**{self.inviter_name}**" if self.inviter_name else f"<@{self.inviter_id}>"
        body = (
            f"<@{self.target_id}>\n"
            f"{inviter_label} invited you to join `[PARTY]` **{self.party_name}**.\n"
            f"`{status_tag}` {summary}"
        )
        children: list[discord.ui.Item] = [
            discord.ui.TextDisplay("## [PARTY] INVITATION"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(body),
            discord.ui.ActionRow(self.btn_accept, self.btn_reject),
        ]
        self.clear_items()
        self.container = discord.ui.Container(*children, accent_color=accent_color)
        self.add_item(self.container)

    async def _on_accept(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.target_id:
            return await interaction.response.send_message("❌ This invitation is not for you!", ephemeral=True)
        if self.resolved:
            return await interaction.response.send_message("❌ This invitation has already been handled!", ephemeral=True)

        # Reserve synchronously before the first await to block concurrent accept/decline clicks
        self.resolved = True
        blocked_player = None
        error = None
        try:
            async with get_entity_lock(f"player_{self.target_id}"):
                invited_player = await Player.create(self.target_id)
                if is_player_blocked(invited_player, interaction.guild_id):
                    blocked_player = invited_player
                else:
                    if interaction.guild_id and not invited_player.home_guild_id:
                        invited_player.home_guild_id = str(interaction.guild_id)
                    async with transaction() as db:
                        async with db.execute("SELECT 1 FROM parties WHERE party_id = ?", (self.party_id,)) as cur:
                            party_exists = await cur.fetchone()
                        async with db.execute("SELECT count(*) FROM players WHERE party_id = ?", (self.party_id,)) as cur:
                            member_count = (await cur.fetchone())[0]
                        if not party_exists:
                            error = "❌ This party no longer exists!"
                        elif invited_player.party_id == self.party_id:
                            error = "❌ You are already in this party!"
                        elif member_count >= PARTY_MAX_MEMBERS:
                            error = "❌ This party has already reached the 5-member limit!"
                        else:
                            old_party = invited_player.party_id
                            invited_player.party_id = self.party_id
                            await invited_player.save(db)
                            if old_party:
                                await remove_from_party(db, self.target_id, old_party)
        except Exception:
            self.resolved = False
            raise

        if blocked_player is not None:
            self.resolved = False
            await check_player_can_act(interaction, blocked_player)
            return

        if error:
            self.resolved = False
            return await interaction.response.send_message(error, ephemeral=True)

        self._rebuild_state("[ACCEPTED]", f"**{invited_player.nickname}** joined the party.", ACCENT_ALIVE)
        await interaction.response.edit_message(view=self)
        if interaction.channel is not None:
            await interaction.channel.send(view=build_party_joined_view(invited_player.nickname, self.party_name))

    async def _on_reject(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.target_id:
            return await interaction.response.send_message("❌ This invitation is not for you!", ephemeral=True)
        if self.resolved:
            return await interaction.response.send_message("❌ This invitation has already been handled!", ephemeral=True)

        self._rebuild_state("[DECLINED]", "Invitation declined.", ACCENT_DOWN)
        await interaction.response.edit_message(view=self)
