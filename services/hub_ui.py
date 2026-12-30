"""Pillow renderers and Discord Components V2 UI for /build, /craft, and /quest.

Design reference: docs/ui/HUB_FACILITIES_SPEC.md & docs/ui/STYLE_BIBLE.md (Sezione 0).
Uses core.ui_render.get_cached_plate exclusively (no local @lru_cache).
Must never import from cogs/.
"""
from __future__ import annotations

import io
import logging
import math
import os

import discord
from PIL import Image, ImageDraw, ImageOps

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import BUILDINGS_FILE, DB_FILE, QUESTS_FILE
from core.telemetry import record_telemetry_event
from core.ui import render_bar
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
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_GOLD,
    ACCENT_NEUTRAL,
    TacticalPanelView,
    _OwnedLayoutView,
    format_duration_human,
    v2_edit_or_replace,
)

logger = logging.getLogger(__name__)

# ==============================================================================
# DIMENSIONS, FILENAMES & DESIGN CONSTANTS
# ==============================================================================

BUILD_CARD_W, BUILD_CARD_H = 1200, 500
CRAFT_CARD_W, CRAFT_CARD_H = 1200, 675

BUILD_CARD_FILENAME = "build_site.webp"
CRAFT_CARD_FILENAME = "crafting.webp"

COL_AMBER = (230, 126, 34, 255)  # #E67E22 ([UNDER CONSTRUCTION])

CRAFTING_TABS = ("CRAFTING", "MATERIAL")
MATERIAL_MAX_SLOTS = 18
MATERIAL_STACK_CAP = 9

_SLOT_ICON_MAP = {
    "[MAIN-HAND]": "sword",
    "[OFF-HAND]": "shield",
    "[HEAD]": "helmet",
    "[BODY]": "chestplate",
    "[ARMS]": "gauntlet",
    "[LEGS]": "leggings",
    "[FEET]": "boots",
}

# ==============================================================================
# SHARED HELPERS & PLATE CACHE (NO LOCAL @lru_cache)
# ==============================================================================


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


def _resolve_item_icon(item_info: dict | None) -> str:
    info = item_info or {}
    slot = str(info.get("slot") or "")
    if slot in _SLOT_ICON_MAP:
        return _SLOT_ICON_MAP[slot]
    item_type = str(info.get("type") or "")
    if item_type == "[WEAPON]":
        return "sword"
    if item_type == "[ARMOR]":
        return "shield"
    if item_type in ("[MATERIAL]", "[CONSUMABLE]", "[ESSENCES]"):
        return "diamond"
    return "crosshair"


def _resolve_tier_color(tier: str | None, item_type: str | None = None) -> tuple[int, int, int, int]:
    if item_type == "[ESSENCES]" or tier == "[TIER-X]":
        return COL_ESSENCE_TEAL
    return TIER_COLORS.get(str(tier or ""), COL_ASH)


def _clean_nick(nickname: str | None) -> str:
    raw = str(nickname or "").strip()
    return raw.upper() if raw else "UNKNOWN"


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


def _get_hub_plate(width: int, height: int, cache_prefix: str) -> Image.Image:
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
                logger.warning("Unable to load hub card backdrop at %s", backdrop_path)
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


def _selected_value(interaction: discord.Interaction, select_item: discord.ui.Select, default: str = "") -> str:
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        raw_values = data.get("values")
        if raw_values:
            return str(raw_values[0])
    if select_item.values:
        return str(select_item.values[0])
    return default


# ==============================================================================
# PART A: /build — 1200x500 WEBP CARD + PERSISTENT BuildingView (LayoutView)
# ==============================================================================


def build_building_snapshot(
    building_name: str,
    b_data: dict | None,
    *,
    progress: int,
    max_amount: int,
    required_mat: str,
    is_completed: bool = False,
    last_donor: str | None = None,
    last_donate_qty: int = 0,
    donor_bag_left: int | None = None,
) -> dict:
    info = b_data or {}
    safe_max = max(1, int(max_amount))
    safe_prog = max(0, int(progress))
    done = bool(is_completed or safe_prog >= safe_max)
    missing = max(0, safe_max - safe_prog)
    pct = min(100.0, (safe_prog / safe_max) * 100.0)
    return {
        "building_name": str(building_name),
        "clean_name": clean_item_name(building_name),
        "description": str(info.get("description") or "Public World structure."),
        "required_mat": str(required_mat),
        "clean_mat": clean_item_name(required_mat),
        "progress": safe_prog,
        "max_amount": safe_max,
        "missing": missing,
        "pct": pct,
        "is_completed": done,
        "last_donor": str(last_donor).strip() if last_donor else None,
        "last_donate_qty": int(last_donate_qty or 0),
        "donor_bag_left": int(donor_bag_left) if donor_bag_left is not None else None,
    }


def render_building_card(snapshot: dict) -> bytes:
    """Render a /build construction or online status card (1200x500 WebP)."""
    canvas = _get_hub_plate(BUILD_CARD_W, BUILD_CARD_H, "hub_plate_500")
    is_completed = bool(snapshot.get("is_completed"))
    accent = COL_EMERALD if is_completed else COL_AMBER
    status_label = "[ONLINE]" if is_completed else "[UNDER CONSTRUCTION]"

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([34, 48, 40, 452], fill=accent)

    # Header
    _paste_centered(
        canvas,
        get_glow_dot_sprite(6.0, accent, glow_radius_1x=11.0, glow_alpha=120, blur_1x=4.0, pad_1x=14),
        82,
        82,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 108, 62, "[BUILD]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")

    status_font = load_mono_font(13, bold=True)
    pill_w = max(136.0, float(draw.textlength(status_label, font=status_font)) + 34.0)
    pill_x0 = 1132.0 - pill_w
    draw_chamfer_panel(
        canvas,
        (pill_x0, 62, 1132, 102),
        scale=1,
        supersample=2,
        bev_1x=7,
        fill=COL_MODULE_BG,
        outline=with_alpha(accent, 210),
        outline_w_1x=1.4,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, (pill_x0 + 1132.0) / 2.0, 82, status_label, status_font, accent, anchor="mm")

    title_max_w = max(240.0, pill_x0 - 132.0)
    tf, tt = fit_text(
        draw,
        str(snapshot.get("clean_name") or clean_item_name(snapshot.get("building_name"))),
        title_max_w,
        lambda sz: load_display_font(sz, semibold=False),
        34,
        18,
    )
    draw_text_vc(draw, 108, 92, tt, tf, COL_INK, anchor="lm")
    draw.line([(68, 120), (1132, 120)], fill=COL_BORDER_SOFT, width=1)

    # [FACILITY] description panel
    draw_chamfer_panel(
        canvas,
        (68, 134, 1132, 232),
        scale=1,
        supersample=2,
        bev_1x=9,
        fill=COL_MODULE_BG,
        outline=COL_BORDER_SOFT,
        outline_w_1x=1.2,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 92, 156, "[FACILITY]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")
    f_desc = load_display_font(17, semibold=True)
    desc_lines = _wrap_text(draw, str(snapshot.get("description") or "Public World structure."), f_desc, 1012.0, max_lines=2)
    for idx, line in enumerate(desc_lines):
        draw_text_vc(draw, 92, 184 + idx * 24, line, f_desc, COL_NEUTRAL_INK, anchor="lm")

    # [PROGRESS] panel
    draw_chamfer_panel(
        canvas,
        (68, 248, 1132, 364),
        scale=1,
        supersample=2,
        bev_1x=9,
        fill=COL_MODULE_BG,
        outline=with_alpha(accent, 175),
        outline_w_1x=1.3,
    )
    draw = ImageDraw.Draw(canvas)
    prog = int(snapshot.get("progress", 0) or 0)
    max_amt = max(1, int(snapshot.get("max_amount", 1) or 1))
    pct = float(snapshot.get("pct", 0.0) or 0.0)
    ratio = max(0.0, min(1.0, prog / max_amt))
    draw_text_vc(draw, 92, 274, "[PROGRESS]", load_mono_font(13, bold=True), COL_MUTED, anchor="lm")
    draw_text_vc(
        draw,
        1108,
        274,
        f"{fmt_num(prog)} / {fmt_num(max_amt)}  ({fmt_num(pct)}%)",
        load_mono_font(15, bold=True),
        accent,
        anchor="rm",
    )
    segments = min(max(max_amt, 4), 20)
    draw_skew_bar(
        canvas,
        92,
        296,
        1016,
        42,
        ratio,
        accent,
        scale=1,
        supersample=2,
        segments=segments,
        gap_1x=5.0,
        skew_1x=8.0,
        glow_alpha=50,
    )

    # Bottom 3 modules: [MATERIAL], [REMAINING], [STATUS]
    required_mat = str(snapshot.get("required_mat") or "")
    clean_mat = str(snapshot.get("clean_mat") or clean_item_name(required_mat))
    missing = int(snapshot.get("missing", 0) or 0)
    mat_col = COL_ESSENCE_TEAL if required_mat == "[ESSENCE]" else COL_INK
    rem_txt = "[COMPLETE]" if is_completed else f"{fmt_num(missing)}x {clean_mat}"
    rem_col = COL_EMERALD if is_completed else COL_INK

    last_donor = snapshot.get("last_donor")
    last_qty = int(snapshot.get("last_donate_qty", 0) or 0)
    if last_donor:
        status_txt = f"{_clean_nick(last_donor)} (+{fmt_num(last_qty)})"
        status_col = COL_NEUTRAL_INK
    elif is_completed:
        status_txt = "INTEGRATED INTO WORLD"
        status_col = COL_EMERALD
    else:
        status_txt = "PUBLIC SITE · PINNED IN HUB"
        status_col = COL_MUTED

    modules = (
        (68.0, 410.0, "[MATERIAL]", clean_mat, mat_col),
        (426.0, 740.0, "[REMAINING]", rem_txt, rem_col),
        (756.0, 1132.0, "[STATUS]", status_txt, status_col),
    )
    for mx0, mx1, lbl, val, col in modules:
        draw_chamfer_panel(
            canvas,
            (mx0, 380, mx1, 446),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, mx0 + 18, 398, lbl, load_mono_font(11, bold=True), COL_MUTED, anchor="lm")
        vf, vt = fit_text(draw, val, mx1 - mx0 - 36.0, lambda sz: load_display_font(sz, semibold=True), 19, 12)
        draw_text_vc(draw, mx0 + 18, 426, vt, vf, col, anchor="lm")

    return render_webp_bytes(canvas, quality=90)


def build_building_fallback_text(snapshot: dict) -> str:
    clean_name = str(snapshot.get("clean_name") or clean_item_name(snapshot.get("building_name")))
    clean_mat = str(snapshot.get("clean_mat") or clean_item_name(snapshot.get("required_mat")))
    is_completed = bool(snapshot.get("is_completed"))
    status_tag = "[ONLINE]" if is_completed else "[UNDER CONSTRUCTION]"
    prog = int(snapshot.get("progress", 0) or 0)
    max_amt = int(snapshot.get("max_amount", 1) or 1)
    missing = int(snapshot.get("missing", 0) or 0)
    lines = [
        f"**[BUILD]** — **{clean_name}** `{status_tag}`",
        str(snapshot.get("description") or "Public World structure."),
        f"`[PROGRESS]` `{fmt_num(prog)} / {fmt_num(max_amt)}` {clean_mat}",
        "`[REMAINING]` [COMPLETE]" if is_completed else f"`[REMAINING]` `{fmt_num(missing)}x` {clean_mat}",
    ]
    if snapshot.get("last_donor"):
        lines.append(f"`[STATUS]` {_clean_nick(snapshot['last_donor'])} (+{fmt_num(snapshot.get('last_donate_qty', 0))})")
    return "\n".join(lines)


class BuildingView(discord.ui.LayoutView):
    """Persistent Components V2 civic construction view preserving deterministic custom_ids."""

    def __init__(
        self,
        guild_id: str | None,
        building_name: str,
        required_mat: str,
        max_amount: int,
        *,
        completed: bool = False,
        filename: str | None = BUILD_CARD_FILENAME,
        fallback_text: str | None = None,
        meta_text: str | None = None,
    ):
        super().__init__(timeout=None)
        self.guild_id = str(guild_id) if guild_id else None
        self.building_name = building_name
        self.required_mat = required_mat
        self.max_amount = int(max_amount)
        self.completed = bool(completed)

        children: list[discord.ui.Item] = []
        if fallback_text is not None or not filename:
            text = fallback_text if (fallback_text and fallback_text.strip()) else f"**[BUILD]** — **{clean_item_name(building_name)}**"
            children.append(discord.ui.TextDisplay(text))
        else:
            media_url = filename if filename.startswith(("attachment://", "http://", "https://")) else f"attachment://{filename}"
            children.append(discord.ui.MediaGallery(discord.MediaGalleryItem(media_url, description=clean_item_name(building_name))))

        if meta_text and meta_text.strip():
            children.append(discord.ui.TextDisplay(meta_text.strip()))

        button_specs = [
            ("[ONLINE]" if self.completed else "[+1]", 1, discord.ButtonStyle.success, "1"),
            ("[+2]", 2, discord.ButtonStyle.primary, "2"),
            ("[+5]", 5, discord.ButtonStyle.primary, "5"),
            ("[ALL]", "ALL", discord.ButtonStyle.danger, "ALL"),
        ]
        self.donation_buttons: list[discord.ui.Button] = []
        for label, amount, style, suffix in button_specs:
            btn = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary if self.completed else style,
                disabled=self.completed,
                custom_id=f"build:{self.building_name}:{suffix}"[:100],
            )
            btn.callback = self._make_donation_callback(amount)
            self.donation_buttons.append(btn)

        children.append(discord.ui.ActionRow(*self.donation_buttons))
        self.container = discord.ui.Container(
            *children,
            accent_color=ACCENT_ALIVE if self.completed else ACCENT_AMBER,
        )
        self.add_item(self.container)
        if self.completed:
            self.stop()

    def _make_donation_callback(self, req_amount: int | str):
        async def callback(interaction: discord.Interaction):
            await self._handle_donation(interaction, req_amount)

        return callback

    async def _handle_donation(self, interaction: discord.Interaction, req_amount: int | str):
        user_id = str(interaction.user.id)
        guild_id_str = str(self.guild_id or interaction.guild_id)
        player_check = await Player.create(user_id)
        if not await check_player_can_act(interaction, player_check):
            return

        # Player and building are saved together; the transaction serializes donations atomically.
        error = None
        progress = 0
        completed_now = 0
        donate_qty = 0
        player = None
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            qty_owned = int(player.inventory.get(self.required_mat, 0))
            async with transaction() as db:
                async with db.execute(
                    "SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                    (guild_id_str, self.building_name),
                ) as cursor:
                    row = await cursor.fetchone()
                progress = int(row["current_progress"] or 0) if row else 0
                is_completed = int(row["is_completed"] or 0) if row else 0
                msg_id_db = row["building_message_id"] if row else None

                needed = max(0, self.max_amount - progress)
                donate_qty = min(qty_owned, needed) if req_amount == "ALL" else min(int(req_amount), qty_owned, needed)

                if qty_owned < 1:
                    error = f"❌ You do not have any **{self.required_mat}** in your inventory! *(Gather resources or withdraw from `/storage`)*"
                elif is_completed or needed == 0:
                    error = "✅ This structure has already been completed!"
                elif donate_qty <= 0:
                    error = "❌ Unable to contribute this amount."
                else:
                    player.remove_item(self.required_mat, donate_qty)
                    progress += donate_qty
                    completed_now = 1 if progress >= self.max_amount else 0
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO server_buildings (guild_id, building_name, current_progress, is_completed, building_message_id)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            guild_id_str,
                            self.building_name,
                            progress,
                            completed_now,
                            None if completed_now else (msg_id_db or str(interaction.message.id)),
                        ),
                    )
                    await player.save(db)

        if error:
            return await interaction.response.send_message(error, ephemeral=True)

        remaining_in_bag = int(player.inventory.get(self.required_mat, 0))
        record_telemetry_event(
            "RESOURCE_FLOW",
            user_id,
            {
                "resource": self.required_mat,
                "amount": donate_qty,
                "direction": "SPEND",
                "source": "BUILDING_DONATION",
                "building": self.building_name,
            },
            guild_id=guild_id_str,
        )

        await interaction.response.defer()

        b_data = load_json(BUILDINGS_FILE).get(self.building_name, {})
        snapshot = build_building_snapshot(
            self.building_name,
            b_data,
            progress=progress,
            max_amount=self.max_amount,
            required_mat=self.required_mat,
            is_completed=bool(completed_now),
            last_donor=player.nickname,
            last_donate_qty=donate_qty,
            donor_bag_left=remaining_in_bag,
        )

        try:
            card_bytes = await run_render_job(render_building_card, snapshot, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering /build card for %s", self.building_name)
            card_bytes = None

        clean_mat = clean_item_name(self.required_mat)
        meta_text = (
            f"-# [ONLINE] {_clean_nick(player.nickname)} (+{fmt_num(donate_qty)} {clean_mat})"
            if completed_now
            else f"-# {_clean_nick(player.nickname)} (+{fmt_num(donate_qty)} {clean_mat}) · BAG {fmt_num(remaining_in_bag)}"
        )
        updated_view = BuildingView(
            guild_id_str,
            self.building_name,
            self.required_mat,
            self.max_amount,
            completed=bool(completed_now),
            filename=BUILD_CARD_FILENAME if card_bytes is not None else None,
            fallback_text=None if card_bytes is not None else build_building_fallback_text(snapshot),
            meta_text=meta_text,
        )

        if completed_now and getattr(self, "_cache_key", None) is not None:
            self.stop()

        old_msg_id = str(getattr(interaction.message, "id", ""))
        sent_msg = await v2_edit_or_replace(
            interaction.message,
            updated_view,
            channel=getattr(interaction, "channel", None),
            file_bytes=card_bytes,
            filename=BUILD_CARD_FILENAME,
            delete_legacy_on_replace=True,
            pin_on_replace=not bool(completed_now),
        )

        if completed_now:
            if sent_msg is not None and str(sent_msg.id) == old_msg_id:
                try:
                    await sent_msg.unpin()
                except Exception:
                    log_ignored(logger, "_handle_donation.unpin")
        elif sent_msg is not None and str(sent_msg.id) != old_msg_id:
            async with open_db(DB_FILE) as db:
                await db.execute(
                    "UPDATE server_buildings SET building_message_id = ? WHERE guild_id = ? AND building_name = ? AND is_completed = 0",
                    (str(sent_msg.id), guild_id_str, self.building_name),
                )
                await db.commit()


async def send_building_site(
    interaction: discord.Interaction,
    guild_id: str,
    building_name: str,
    b_data: dict,
    progress: int,
) -> discord.Message | None:
    """Render and send a new /build site message (interaction must already be deferred)."""
    required_mat = str(b_data.get("material_required") or "[WOOD]")
    max_amount = int(b_data.get("amount_required", 1))
    snapshot = build_building_snapshot(
        building_name,
        b_data,
        progress=progress,
        max_amount=max_amount,
        required_mat=required_mat,
        is_completed=False,
    )
    try:
        card_bytes = await run_render_job(render_building_card, snapshot, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /build card for %s", building_name)
        card_bytes = None

    view = BuildingView(
        guild_id,
        building_name,
        required_mat,
        max_amount,
        completed=False,
        filename=BUILD_CARD_FILENAME if card_bytes is not None else None,
        fallback_text=None if card_bytes is not None else build_building_fallback_text(snapshot),
    )

    if card_bytes is not None:
        sent_msg = await interaction.followup.send(
            file=discord.File(io.BytesIO(card_bytes), filename=BUILD_CARD_FILENAME),
            view=view,
            wait=True,
        )
    else:
        sent_msg = await interaction.followup.send(view=view, wait=True)

    if sent_msg is None and hasattr(interaction, "original_response"):
        try:
            sent_msg = await interaction.original_response()
        except Exception:
            log_ignored(logger, "send_building_site.original_response")
    return sent_msg


# ==============================================================================
# PART B: /craft — 1200x675 WEBP CARD + SELECT/CRAFT/TOGGLE CraftingUI
# ==============================================================================


def normalize_crafting_tab(tab: str | None) -> str:
    value = str(tab or "CRAFTING").strip("[] ").upper()
    return value if value in CRAFTING_TABS else "CRAFTING"


def get_item_count(player: Player, item_name: str) -> int:
    """Return total quantity of an item owned by the player across inventory and equipped slots."""
    qty_inv = int(player.inventory.get(item_name, 0) or 0)
    qty_equip = sum(1 for eq in player.equipped.values() if eq == item_name)
    return qty_inv + qty_equip


def get_available_recipes(player: Player, crafting_db: dict) -> list[tuple[str, dict]]:
    available: list[tuple[str, dict]] = []
    for item_name, recipe in crafting_db.items():
        req_materials = recipe.get("materials", {})
        if any(get_item_count(player, mat) > 0 for mat in req_materials.keys()):
            available.append((item_name, recipe))
    return available


def _expand_material_slots(inventory: dict[str, int], items_db: dict) -> list[dict]:
    slots: list[dict] = []
    for item_name, raw_qty in inventory.items():
        qty = int(raw_qty or 0)
        if qty <= 0:
            continue
        info = items_db.get(item_name, {})
        item_type = str(info.get("type") or "[UNKNOWN]")
        if item_type != "[MATERIAL]":
            continue
        tier = str(info.get("tier") or "[TIER-0]")
        cleaned = clean_item_name(item_name)
        full_stacks, remainder = divmod(qty, MATERIAL_STACK_CAP)
        for _ in range(full_stacks):
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "tier": tier,
                    "type": item_type,
                    "qty": MATERIAL_STACK_CAP,
                    "is_full": True,
                }
            )
        if remainder > 0:
            slots.append(
                {
                    "item_name": item_name,
                    "clean_name": cleaned,
                    "tier": tier,
                    "type": item_type,
                    "qty": remainder,
                    "is_full": False,
                }
            )
    return slots


def build_crafting_snapshot(
    player: Player,
    items_db: dict,
    crafting_db: dict,
    *,
    tab: str = "CRAFTING",
    selected_recipe: str | None = None,
    status_note: str | None = None,
) -> dict:
    active_tab = normalize_crafting_tab(tab)
    available = get_available_recipes(player, crafting_db)
    available_names = [name for name, _ in available]

    if selected_recipe in available_names:
        resolved_recipe = selected_recipe
    elif available_names:
        resolved_recipe = available_names[0]
    else:
        resolved_recipe = None

    recipe_index: list[dict] = []
    selected_detail: dict | None = None
    for item_name, recipe in available:
        req_materials = recipe.get("materials", {})
        mat_rows = []
        can_craft = True
        for mat_name, req_qty in req_materials.items():
            req_i = int(req_qty or 0)
            owned_i = get_item_count(player, mat_name)
            ok = owned_i >= req_i
            if not ok:
                can_craft = False
            mat_rows.append(
                {
                    "item_name": mat_name,
                    "clean_name": clean_item_name(mat_name),
                    "required": req_i,
                    "owned": owned_i,
                    "ok": ok,
                }
            )

        info = items_db.get(item_name, {})
        tier = str(info.get("tier") or "[TIER-0]")
        recipe_index.append(
            {
                "item_name": item_name,
                "clean_name": clean_item_name(item_name),
                "tier": tier,
                "can_craft": can_craft,
                "selected": (item_name == resolved_recipe),
            }
        )

        if item_name == resolved_recipe:
            stats = dict(info.get("stats") or {})
            selected_detail = {
                "item_name": item_name,
                "clean_name": clean_item_name(item_name),
                "type": str(info.get("type") or "[UNKNOWN]"),
                "slot": str(info.get("slot") or "") or None,
                "tier": tier,
                "icon": _resolve_item_icon(info),
                "description": str(recipe.get("description") or info.get("description") or "No description available."),
                "stats": stats,
                "result_amount": int(recipe.get("result_amount", 1)),
                "materials": mat_rows,
                "can_craft": can_craft,
            }

    return {
        "user_id": str(player.user_id),
        "nickname": str(player.nickname),
        "tab": active_tab,
        "selected_recipe": resolved_recipe,
        "selected_detail": selected_detail,
        "recipe_index": recipe_index,
        "material_slots": _expand_material_slots(player.inventory, items_db),
        "status_note": str(status_note).strip() if status_note and str(status_note).strip() else None,
    }


def _draw_craft_tabs(canvas: Image.Image, active_tab: str, status_note: str | None) -> None:
    f_tab = load_mono_font(12, bold=True)
    x0, y0, pill_w, pill_h, gap = 68.0, 104.0, 152.0, 34.0, 12.0
    for idx, tab in enumerate(CRAFTING_TABS):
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
        draw_text_vc(draw, (px0 + px1) / 2.0, y0 + pill_h / 2.0, f"[{tab}]", f_tab, COL_INK if is_active else COL_MUTED, anchor="mm")

    if status_note:
        pill_x0, pill_x1 = 412.0, 1132.0
        draw_chamfer_panel(
            canvas,
            (pill_x0, y0, pill_x1, y0 + pill_h),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_MODULE_BG,
            outline=with_alpha(COL_EMERALD, 195),
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        nf, nt = fit_text(draw, status_note, pill_x1 - pill_x0 - 28.0, lambda sz: load_mono_font(sz, bold=True), 12, 10)
        draw_text_vc(draw, (pill_x0 + pill_x1) / 2.0, y0 + pill_h / 2.0, nt, nf, COL_EMERALD, anchor="mm")


def render_crafting_card(snapshot: dict) -> bytes:
    """Render the /craft station card (1200x675 WebP) for [CRAFTING] or [MATERIAL]."""
    active_tab = normalize_crafting_tab(snapshot.get("tab"))
    detail = snapshot.get("selected_detail")
    strip_col = (
        _resolve_tier_color(detail.get("tier"), detail.get("type"))
        if active_tab == "CRAFTING" and isinstance(detail, dict)
        else COL_NEUTRAL_FRAME
    )

    canvas = _get_hub_plate(CRAFT_CARD_W, CRAFT_CARD_H, "hub_plate_675")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([34, 46, 40, 628], fill=strip_col)

    _paste_centered(
        canvas,
        get_glow_dot_sprite(5.0, COL_NEUTRAL_INK, glow_radius_1x=0.0, glow_alpha=0, blur_1x=0.0, pad_1x=10),
        78,
        66,
    )
    draw = ImageDraw.Draw(canvas)
    draw_text_vc(draw, 98, 66, "[CRAFTING STATION]", load_display_font(26, semibold=False), COL_INK, anchor="lm")
    nick_font, nick_txt = fit_text(draw, _clean_nick(snapshot.get("nickname")), 500, lambda sz: load_mono_font(sz, bold=True), 16, 12)
    draw_text_vc(draw, 1132, 66, nick_txt, nick_font, COL_NEUTRAL_INK, anchor="rm")
    draw.line([(68, 94), (1132, 94)], fill=COL_BORDER_SOFT, width=1)

    _draw_craft_tabs(canvas, active_tab, snapshot.get("status_note"))

    if active_tab == "CRAFTING":
        recipe_index = list(snapshot.get("recipe_index") or [])
        if not detail or not recipe_index:
            draw_chamfer_panel(
                canvas,
                (68, 158, 1132, 620),
                scale=1,
                supersample=2,
                bev_1x=10,
                fill=COL_SUBROW_BG,
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.2,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 600, 376, "[EMPTY]", load_mono_font(20, bold=True), COL_DIM, anchor="mm")
            draw_text_vc(
                draw,
                600,
                408,
                "No blueprints revealed from current materials.",
                load_mono_font(13, bold=False),
                COL_MUTED,
                anchor="mm",
            )
            return render_webp_bytes(canvas, quality=90)

        # Top blueprint hero (x:68..1132, y:154..314)
        tier = str(detail.get("tier") or "[TIER-0]")
        t_col = _resolve_tier_color(tier, detail.get("type"))
        draw_chamfer_panel(
            canvas,
            (68, 154, 1132, 314),
            scale=1,
            supersample=2,
            bev_1x=10,
            fill=COL_MODULE_BG,
            outline=with_alpha(t_col, 165),
            outline_w_1x=1.4,
        )
        # Icon frame
        draw_chamfer_panel(
            canvas,
            (88, 174, 200, 286),
            scale=1,
            supersample=2,
            bev_1x=9,
            fill=COL_SUBROW_BG,
            outline=with_alpha(t_col, 195),
            outline_w_1x=1.4,
        )
        _draw_icon_aa(canvas, str(detail.get("icon") or "crosshair"), 144, 230, 50, t_col)

        # Tier pill top-right
        draw_chamfer_panel(
            canvas,
            (956, 172, 1110, 208),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_SUBROW_BG,
            outline=with_alpha(t_col, 205),
            outline_w_1x=1.2,
        )
        _paste_centered(canvas, get_tier_pip_sprite(t_col, True), 980, 190)
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 1044, 190, tier, load_mono_font(13, bold=True), t_col, anchor="mm")

        # Title + qty + badges
        res_qty = int(detail.get("result_amount", 1) or 1)
        hero_title = f"{detail['clean_name']}" + (f"  x{res_qty}" if res_qty > 1 else "")
        nf, nt = fit_text(draw, hero_title, 700, lambda sz: load_display_font(sz, semibold=False), 30, 16)
        draw_text_vc(draw, 224, 192, nt, nf, COL_INK, anchor="lm")

        bx = 224.0
        f_badge = load_mono_font(11, bold=True)
        badges = [str(detail.get("type") or "[UNKNOWN]")]
        if detail.get("slot"):
            badges.append(str(detail["slot"]))
        for btxt in badges:
            bw = max(78.0, float(draw.textlength(btxt, font=f_badge)) + 22.0)
            draw_chamfer_panel(
                canvas,
                (bx, 218, bx + bw, 244),
                scale=1,
                supersample=2,
                bev_1x=5,
                fill=COL_SUBROW_BG,
                outline=COL_BORDER_SOFT,
                outline_w_1x=1.0,
            )
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, bx + bw / 2.0, 231, btxt, f_badge, COL_NEUTRAL_INK, anchor="mm")
            bx += bw + 10.0

        # Inline stats on the right of badges
        stats = detail.get("stats") if isinstance(detail.get("stats"), dict) else {}
        stat_x = bx + 10.0
        f_stat = load_mono_font(12, bold=True)
        if stats.get("ATK"):
            txt = f"[ATK] {fmt_num(stats['ATK'])}"
            draw_text_vc(draw, stat_x, 231, txt, f_stat, COL_ATK_RED, anchor="lm")
            stat_x += float(draw.textlength(txt, font=f_stat)) + 16.0
        if stats.get("DEF"):
            txt = f"[DEF] {fmt_num(stats['DEF'])}"
            draw_text_vc(draw, stat_x, 231, txt, f_stat, COL_DEF_BLUE, anchor="lm")
            stat_x += float(draw.textlength(txt, font=f_stat)) + 16.0
        if stats.get("EFFECT"):
            eff = str(stats["EFFECT"])
            ecol = COL_HP_ICE if "HP" in eff.upper() else COL_INK
            ef, et = fit_text(draw, f"[EFFECT] {eff}", max(80.0, 1106.0 - stat_x), lambda sz: load_mono_font(sz, bold=True), 12, 10)
            draw_text_vc(draw, stat_x, 231, et, ef, ecol, anchor="lm")

        # Description
        f_desc = load_display_font(16, semibold=True)
        desc_lines = _wrap_text(draw, str(detail.get("description") or ""), f_desc, 882.0, max_lines=2)
        for idx, line in enumerate(desc_lines):
            draw_text_vc(draw, 224, 266 + idx * 22, line, f_desc, COL_MUTED, anchor="lm")

        # Bottom-left: [REQUIRED MATERIALS] (x:68..748, y:330..620)
        draw_chamfer_panel(
            canvas,
            (68, 330, 748, 620),
            scale=1,
            supersample=2,
            bev_1x=9,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 92, 356, "[REQUIRED MATERIALS]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")
        draw.line([(92, 374), (724, 374)], fill=COL_BORDER_SOFT, width=1)

        mat_rows = list(detail.get("materials") or [])
        for idx, mrow in enumerate(mat_rows[:4]):
            ry0 = 388.0 + idx * 44.0
            ry1 = ry0 + 36.0
            ym = (ry0 + ry1) / 2.0
            ok = bool(mrow.get("ok"))
            st_col = COL_EMERALD if ok else COL_CRIMSON
            draw_chamfer_panel(
                canvas,
                (90, ry0, 726, ry1),
                scale=1,
                supersample=2,
                bev_1x=6,
                fill=COL_MODULE_BG,
                outline=with_alpha(st_col, 130),
                outline_w_1x=1.1,
            )
            _paste_centered(canvas, get_tier_pip_sprite(st_col, ok), 110, ym)
            draw = ImageDraw.Draw(canvas)
            m_name = str(mrow.get("clean_name") or clean_item_name(mrow.get("item_name")))
            m_col = COL_ESSENCE_TEAL if mrow.get("item_name") == "[ESSENCE]" else COL_INK
            mf, mt = fit_text(draw, m_name, 330, lambda sz: load_display_font(sz, semibold=True), 16, 11)
            draw_text_vc(draw, 130, ym, mt, mf, m_col, anchor="lm")

            owned_i = int(mrow.get("owned", 0) or 0)
            req_i = int(mrow.get("required", 0) or 0)
            tag_txt = "[OK]" if ok else f"[MISSING -{req_i - owned_i}]"
            draw_text_vc(draw, 580, ym, f"{owned_i} / {req_i}", load_mono_font(13, bold=True), COL_NEUTRAL_INK, anchor="rm")
            draw_text_vc(draw, 710, ym, tag_txt, load_mono_font(11, bold=True), st_col, anchor="rm")

        can_craft = bool(detail.get("can_craft"))
        bar_col = COL_EMERALD if can_craft else COL_CRIMSON
        bar_txt = "[READY TO CRAFT]" if can_craft else "[INSUFFICIENT MATERIALS]"
        draw_chamfer_panel(
            canvas,
            (90, 568, 726, 604),
            scale=1,
            supersample=2,
            bev_1x=6,
            fill=COL_MODULE_BG,
            outline=with_alpha(bar_col, 190),
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 408, 586, bar_txt, load_mono_font(12, bold=True), bar_col, anchor="mm")

        # Bottom-right: [BLUEPRINTS] list (x:766..1132, y:330..620)
        draw_chamfer_panel(
            canvas,
            (766, 330, 1132, 620),
            scale=1,
            supersample=2,
            bev_1x=9,
            fill=COL_SUBROW_BG,
            outline=COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(draw, 788, 356, "[BLUEPRINTS]", load_mono_font(12, bold=True), COL_MUTED, anchor="lm")
        draw_text_vc(draw, 1110, 356, f"{len(recipe_index)}", load_mono_font(12, bold=True), COL_NEUTRAL_INK, anchor="rm")
        draw.line([(788, 374), (1110, 374)], fill=COL_BORDER_SOFT, width=1)

        sel_idx = next((i for i, r in enumerate(recipe_index) if r.get("selected")), 0)
        window_size = 6
        start = max(0, min(sel_idx - 2, len(recipe_index) - window_size))
        window = recipe_index[start: start + window_size]

        for idx, rec in enumerate(window):
            ry0 = 386.0 + idx * 34.0
            ry1 = ry0 + 29.0
            ym = (ry0 + ry1) / 2.0
            is_sel = bool(rec.get("selected"))
            ready = bool(rec.get("can_craft"))
            draw_chamfer_panel(
                canvas,
                (784, ry0, 1114, ry1),
                scale=1,
                supersample=2,
                bev_1x=5,
                fill=COL_MODULE_BG if is_sel else with_alpha(COL_MODULE_BG, 130),
                outline=COL_NEUTRAL_FRAME if is_sel else COL_BORDER_SOFT,
                outline_w_1x=1.3 if is_sel else 0.9,
            )
            _paste_centered(canvas, get_tier_pip_sprite(COL_EMERALD if ready else COL_DIM, ready), 800, ym)
            draw = ImageDraw.Draw(canvas)
            rf, rt = fit_text(
                draw,
                str(rec.get("clean_name") or clean_item_name(rec.get("item_name"))),
                215,
                lambda sz: load_display_font(sz, semibold=True),
                13,
                10,
            )
            draw_text_vc(draw, 816, ym, rt, rf, COL_INK if is_sel else COL_NEUTRAL_INK, anchor="lm")
            draw_text_vc(draw, 1102, ym, str(rec.get("tier") or "[TIER-0]"), load_mono_font(10, bold=True), _resolve_tier_color(rec.get("tier")), anchor="rm")

        extra = len(recipe_index) - len(window)
        if extra > 0:
            draw = ImageDraw.Draw(canvas)
            draw_text_vc(draw, 949, 602, f"+{extra} MORE", load_mono_font(11, bold=True), COL_MUTED, anchor="mm")

    else:
        # [MATERIAL] tab: 18-slot mirror (cap x9)
        slots = list(snapshot.get("material_slots") or [])
        used = len(slots)
        is_full = used >= MATERIAL_MAX_SLOTS
        bar_col = COL_CRIMSON if is_full else COL_NEUTRAL_INK

        draw_chamfer_panel(
            canvas,
            (68, 154, 1132, 212),
            scale=1,
            supersample=2,
            bev_1x=8,
            fill=COL_MODULE_BG,
            outline=with_alpha(COL_CRIMSON, 170) if is_full else COL_BORDER_SOFT,
            outline_w_1x=1.2,
        )
        draw = ImageDraw.Draw(canvas)
        draw_text_vc(
            draw,
            88,
            183,
            f"{used} / {MATERIAL_MAX_SLOTS} SLOTS  •  CAP x{MATERIAL_STACK_CAP}",
            load_mono_font(13, bold=True),
            COL_CRIMSON if is_full else COL_INK,
            anchor="lm",
        )
        draw_skew_bar(
            canvas,
            408,
            170,
            700,
            26,
            max(0.0, min(1.0, used / MATERIAL_MAX_SLOTS)),
            bar_col,
            scale=1,
            supersample=2,
            segments=MATERIAL_MAX_SLOTS,
            gap_1x=4.0,
            skew_1x=6.0,
            glow_alpha=45 if is_full else 0,
        )

        gx0, gy0, total_w, total_h = 68.0, 228.0, 1064.0, 392.0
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
            draw_text_vc(draw, gx0 + total_w / 2.0, gy0 + total_h / 2.0 + 20, "No materials in inventory.", load_mono_font(13, bold=False), COL_MUTED, anchor="mm")
        else:
            cols, rows = 3, 6
            gap_x, gap_y = 14.0, 12.0
            cell_w = (total_w - gap_x * (cols - 1)) / cols
            cell_h = (total_h - gap_y * (rows - 1)) / rows
            f_tier = load_mono_font(11, bold=True)
            f_qty = load_mono_font(12, bold=True)
            f_empty = load_mono_font(11, bold=True)

            for idx in range(MATERIAL_MAX_SLOTS):
                r, c = divmod(idx, cols)
                cx0 = gx0 + c * (cell_w + gap_x)
                cy0 = gy0 + r * (cell_h + gap_y)
                cx1, cy1 = cx0 + cell_w, cy0 + cell_h
                cy_mid = (cy0 + cy1) / 2.0
                if idx < len(slots):
                    entry = slots[idx]
                    t_col = _resolve_tier_color(entry.get("tier"), entry.get("type"))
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
                    draw = ImageDraw.Draw(canvas)
                    rx = cx1 - 14.0
                    if entry.get("is_full"):
                        w_full = draw.textbbox((0, 0), "[FULL]", font=f_tier)[2]
                        draw_text_vc(draw, rx, cy_mid, "[FULL]", f_tier, COL_CRIMSON, anchor="rm")
                        rx -= w_full + 10.0
                    q_txt = f"x{int(entry.get('qty', 1))}"
                    w_q = draw.textbbox((0, 0), q_txt, font=f_qty)[2]
                    draw_text_vc(draw, rx, cy_mid, q_txt, f_qty, COL_INK, anchor="rm")
                    rx -= w_q + 10.0
                    nf, nt = fit_text(
                        draw,
                        str(entry.get("clean_name") or clean_item_name(entry.get("item_name"))),
                        max(60.0, rx - (cx0 + 36) - 6.0),
                        lambda sz: load_display_font(sz, semibold=True),
                        15,
                        11,
                    )
                    draw_text_vc(draw, cx0 + 36, cy_mid, nt, nf, COL_INK, anchor="lm")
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

    return render_webp_bytes(canvas, quality=90)


def build_crafting_fallback_text(snapshot: dict) -> str:
    active_tab = normalize_crafting_tab(snapshot.get("tab"))
    lines = [f"**[CRAFTING STATION]** — `[{active_tab}]` — {_clean_nick(snapshot.get('nickname'))}"]
    if snapshot.get("status_note"):
        lines.append(str(snapshot["status_note"]))

    if active_tab == "CRAFTING":
        detail = snapshot.get("selected_detail")
        if not detail:
            lines.append("[EMPTY] No blueprints revealed from current materials.")
            return "\n".join(lines)
        lines.append(f"**{detail['clean_name']}** x{detail['result_amount']} `{detail['tier']}` `{detail['type']}`")
        lines.append(str(detail.get("description") or ""))
        for m in detail.get("materials") or []:
            tag = "[OK]" if m["ok"] else f"[MISSING -{m['required'] - m['owned']}]"
            lines.append(f"- {m['clean_name']} `{m['owned']} / {m['required']}` {tag}")
        lines.append("[READY TO CRAFT]" if detail.get("can_craft") else "[INSUFFICIENT MATERIALS]")
    else:
        slots = list(snapshot.get("material_slots") or [])
        lines.append(f"`{len(slots)} / {MATERIAL_MAX_SLOTS}` SLOTS (CAP x{MATERIAL_STACK_CAP})")
        if not slots:
            lines.append("[EMPTY]")
        else:
            for s in slots:
                full_tag = " [FULL]" if s.get("is_full") else ""
                lines.append(f"- `{s['tier']}` **{s['clean_name']}** x{s['qty']}{full_tag}")
    return "\n".join(lines)


def build_craft_confirmation_view(
    item_name: str,
    item_type: str,
    result_amount: int,
    materials: dict[str, int],
    *,
    owner_id: str,
) -> TacticalPanelView:
    mat_lines = "\n".join(f"- -{fmt_num(q)}x {clean_item_name(m)}" for m, q in materials.items())
    body = f"**+{fmt_num(result_amount)}x {clean_item_name(item_name)}** `{item_type}`"
    sections = [f"**[MATERIAL]**\n{mat_lines}"] if mat_lines else None
    return TacticalPanelView(
        title="[CRAFTING COMPLETE]",
        body=body,
        sections=sections,
        accent_color=ACCENT_GOLD,
        owner_id=owner_id,
        timeout=120.0,
    )


async def execute_craft(
    interaction: discord.Interaction,
    user_id: str,
    item_name: str,
    recipe: dict,
    items_db: dict,
) -> tuple[bool, dict | None]:
    """Atomically craft an item under player_<id> lock; sends error outside lock and returns result."""
    blocked_player: Player | None = None
    err_msg: str | None = None
    item_type = str(items_db.get(item_name, {}).get("type") or "[UNKNOWN]")
    result_amount = int(recipe.get("result_amount", 1))
    player: Player | None = None

    async with get_entity_lock(f"player_{user_id}"):
        player = await Player.create(user_id)
        if (
            not getattr(player, "is_registered", False)
            or (interaction.guild_id and player.home_guild_id and str(player.home_guild_id) != str(interaction.guild_id))
            or player.is_dead
            or player.is_down
        ):
            blocked_player = player
        else:
            missing = []
            for mat_name, req_qty in recipe["materials"].items():
                total_qty = get_item_count(player, mat_name)
                if total_qty < int(req_qty):
                    missing.append(f"{int(req_qty) - total_qty}x {clean_item_name(mat_name)}")

            if missing:
                err_msg = f"❌ Insufficient materials for **{clean_item_name(item_name)}**! Missing: {', '.join(missing)}."
            else:
                consumed_from_inv: dict[str, int] = {}
                consumed_from_equip: list[tuple[str, str]] = []

                for mat_name, req_qty in recipe["materials"].items():
                    req_i = int(req_qty)
                    qty_inv = int(player.inventory.get(mat_name, 0) or 0)
                    take_from_inv = min(qty_inv, req_i)
                    if take_from_inv > 0:
                        player.remove_item(mat_name, take_from_inv)
                        consumed_from_inv[mat_name] = take_from_inv

                    rem_needed = req_i - take_from_inv
                    if rem_needed > 0:
                        for slot, equip_item in list(player.equipped.items()):
                            if equip_item == mat_name and rem_needed > 0:
                                player.equipped[slot] = None
                                consumed_from_equip.append((slot, mat_name))
                                rem_needed -= 1

                if not player.add_item(item_name, item_type, result_amount):
                    for mat_name, qty_taken in consumed_from_inv.items():
                        mat_type = str(items_db.get(mat_name, {}).get("type") or "[MATERIAL]")
                        player.add_item(mat_name, mat_type, qty_taken)
                    for slot, mat_name in consumed_from_equip:
                        player.equipped[slot] = mat_name
                    err_msg = "❌ Your inventory is full! Free up slots with `/discard` or deposit items in `/storage` before crafting."
                else:
                    await player.save()

    if blocked_player is not None:
        await check_player_can_act(interaction, blocked_player)
        return False, None

    if err_msg:
        await interaction.response.send_message(err_msg, ephemeral=True)
        return False, None

    record_telemetry_event(
        "ITEM_CRAFTED",
        user_id,
        {
            "item_name": item_name,
            "item_type": item_type,
            "amount": result_amount,
            "materials_used": dict(recipe["materials"]),
        },
        guild_id=str(interaction.guild_id) if interaction.guild_id else None,
    )
    return True, {
        "item_name": item_name,
        "item_type": item_type,
        "result_amount": result_amount,
        "materials": dict(recipe["materials"]),
        "player": player,
    }


class CraftingUI(_OwnedLayoutView):
    """Components V2 /craft view: 1 recipe Select + 1 [CRAFT] button + [CRAFTING]/[MATERIAL] toggles."""

    def __init__(
        self,
        user_id: str,
        items_db: dict,
        crafting_db: dict,
        current_page: int = 0,
        *,
        player: Player | None = None,
        current_tab: str = "CRAFTING",
        selected_recipe: str | None = None,
        filename: str | None = CRAFT_CARD_FILENAME,
        fallback_text: str | None = None,
        status_note: str | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(owner_id=user_id, timeout=timeout)
        self.user_id = str(user_id)
        self.items_db = items_db
        self.crafting_db = crafting_db
        self.current_page = int(current_page)
        self.current_tab = normalize_crafting_tab(current_tab)
        self.selected_recipe = selected_recipe
        self._filename = filename
        self._fallback_text = fallback_text
        self._status_note = status_note

        self.recipe_select: discord.ui.Select | None = None
        self.craft_button: discord.ui.Button | None = None
        self.btn_crafting: discord.ui.Button | None = None
        self.btn_material: discord.ui.Button | None = None

        self.populate_items(player)

    def get_available_recipes(self, player: Player):
        return get_available_recipes(player, self.crafting_db)

    def populate_items(self, player: Player | None) -> None:
        self.clear_items()
        children: list[discord.ui.Item] = []

        if self._fallback_text is not None or not self._filename:
            fb = self._fallback_text if (self._fallback_text and self._fallback_text.strip()) else "**[CRAFTING STATION]**"
            children.append(discord.ui.TextDisplay(fb))
        else:
            children.append(
                discord.ui.MediaGallery(
                    discord.MediaGalleryItem(f"attachment://{self._filename}", description=f"[CRAFTING STATION] [{self.current_tab}]")
                )
            )
            if self._status_note and self._status_note.strip():
                children.append(discord.ui.TextDisplay(self._status_note.strip()))

        self.btn_crafting = discord.ui.Button(
            label="[CRAFTING]",
            style=discord.ButtonStyle.primary if self.current_tab == "CRAFTING" else discord.ButtonStyle.secondary,
        )
        self.btn_crafting.callback = self._on_tab_crafting

        self.btn_material = discord.ui.Button(
            label="[MATERIAL]",
            style=discord.ButtonStyle.primary if self.current_tab == "MATERIAL" else discord.ButtonStyle.secondary,
        )
        self.btn_material.callback = self._on_tab_material

        self.recipe_select = None
        self.craft_button = None

        if self.current_tab == "CRAFTING" and player is not None:
            snapshot = build_crafting_snapshot(
                player,
                self.items_db,
                self.crafting_db,
                tab=self.current_tab,
                selected_recipe=self.selected_recipe,
                status_note=self._status_note,
            )
            self.selected_recipe = snapshot["selected_recipe"]
            recipe_index = snapshot["recipe_index"]
            detail = snapshot["selected_detail"]

            if recipe_index:
                options = [
                    discord.SelectOption(
                        label=rec["clean_name"][:100],
                        value=rec["item_name"],
                        description=f"{rec['tier']} · {'[OK]' if rec['can_craft'] else '[MISSING]'}"[:100],
                        default=(rec["item_name"] == self.selected_recipe),
                    )
                    for rec in recipe_index[:25]
                ]
                self.recipe_select = discord.ui.Select(
                    placeholder="Select blueprint...",
                    min_values=1,
                    max_values=1,
                    options=options,
                )
                self.recipe_select.callback = self._on_select_recipe
                children.append(discord.ui.ActionRow(self.recipe_select))

            can_craft = bool(detail and detail.get("can_craft"))
            self.craft_button = discord.ui.Button(
                label="[CRAFT]",
                style=discord.ButtonStyle.success if can_craft else discord.ButtonStyle.secondary,
                disabled=not can_craft,
            )
            self.craft_button.callback = self._on_craft
            children.append(discord.ui.ActionRow(self.craft_button, self.btn_crafting, self.btn_material))
        else:
            children.append(discord.ui.ActionRow(self.btn_crafting, self.btn_material))

        self.container = discord.ui.Container(*children, accent_color=ACCENT_NEUTRAL)
        self.add_item(self.container)

    async def _rerender_and_edit(
        self,
        interaction: discord.Interaction,
        player: Player,
        *,
        tab: str,
        selected_recipe: str | None,
        status_note: str | None = None,
    ) -> None:
        snapshot = build_crafting_snapshot(
            player,
            self.items_db,
            self.crafting_db,
            tab=tab,
            selected_recipe=selected_recipe,
            status_note=status_note,
        )
        try:
            card_bytes = await run_render_job(render_crafting_card, snapshot, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering /craft card (tab=%s) for user %s", tab, self.user_id)
            card_bytes = None

        fallback_text = None if card_bytes is not None else build_crafting_fallback_text(snapshot)
        new_view = CraftingUI(
            self.user_id,
            self.items_db,
            self.crafting_db,
            self.current_page,
            player=player,
            current_tab=tab,
            selected_recipe=snapshot["selected_recipe"],
            filename=CRAFT_CARD_FILENAME if card_bytes is not None else None,
            fallback_text=fallback_text,
            status_note=status_note,
        )
        attachments = [discord.File(io.BytesIO(card_bytes), filename=CRAFT_CARD_FILENAME)] if card_bytes is not None else []
        await interaction.edit_original_response(attachments=attachments, view=new_view)
        self.stop()

    async def _on_select_recipe(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        if self.recipe_select is None:
            return
        chosen = _selected_value(interaction, self.recipe_select, self.selected_recipe or "")
        await interaction.response.defer()
        player = await Player.create(self.user_id)
        if not await check_player_can_act(interaction, player):
            return
        await self._rerender_and_edit(interaction, player, tab="CRAFTING", selected_recipe=chosen)

    async def _on_tab_crafting(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer()
        player = await Player.create(self.user_id)
        if not await check_player_can_act(interaction, player):
            return
        await self._rerender_and_edit(interaction, player, tab="CRAFTING", selected_recipe=self.selected_recipe)

    async def _on_tab_material(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer()
        player = await Player.create(self.user_id)
        if not await check_player_can_act(interaction, player):
            return
        await self._rerender_and_edit(interaction, player, tab="MATERIAL", selected_recipe=self.selected_recipe)

    async def _on_craft(self, interaction: discord.Interaction) -> None:
        if not await self.interaction_check(interaction):
            return
        item_name = self.selected_recipe
        if not item_name or item_name not in self.crafting_db:
            await interaction.response.send_message("❌ Select a valid blueprint first.", ephemeral=True)
            return

        recipe = self.crafting_db[item_name]
        ok, res = await execute_craft(interaction, self.user_id, item_name, recipe, self.items_db)
        if not ok or res is None:
            return

        await interaction.response.defer()
        status_note = f"CRAFTED +{fmt_num(res['result_amount'])}x {clean_item_name(item_name)}"
        await self._rerender_and_edit(
            interaction,
            res["player"],
            tab="CRAFTING",
            selected_recipe=item_name,
            status_note=status_note,
        )
        confirm_view = build_craft_confirmation_view(
            res["item_name"],
            res["item_type"],
            res["result_amount"],
            res["materials"],
            owner_id=self.user_id,
        )
        await interaction.followup.send(view=confirm_view, ephemeral=True)

    async def refresh_ui(self, interaction: discord.Interaction, *, status_note: str | None = None) -> None:
        player = await Player.create(self.user_id)
        await self._rerender_and_edit(
            interaction,
            player,
            tab=self.current_tab,
            selected_recipe=self.selected_recipe,
            status_note=status_note,
        )


class CraftButton(discord.ui.Button):
    """Compatibility button shim keeping legacy callers working on V2 confirmation."""

    def __init__(self, item_name: str, recipe: dict, items_db: dict, user_id: str, row: int = 2):
        super().__init__(style=discord.ButtonStyle.success, label=f"[CRAFT] {clean_item_name(item_name)}"[:80], row=row)
        self.item_name = item_name
        self.recipe = recipe
        self.items_db = items_db
        self.user_id = str(user_id)

    async def callback(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This crafting station is currently in use!", ephemeral=True)

        ok, res = await execute_craft(interaction, self.user_id, self.item_name, self.recipe, self.items_db)
        if not ok or res is None:
            return

        if not interaction.response.is_done():
            await interaction.response.defer()
        try:
            if self.view is not None and hasattr(self.view, "refresh_ui"):
                await self.view.refresh_ui(interaction)
        except Exception:
            log_ignored(logger, "CraftButton.refresh_ui")

        confirm_view = build_craft_confirmation_view(
            res["item_name"],
            res["item_type"],
            res["result_amount"],
            res["materials"],
            owner_id=self.user_id,
        )
        await interaction.followup.send(view=confirm_view, ephemeral=True)


async def send_crafting_card(
    interaction: discord.Interaction,
    player: Player,
    items_db: dict,
    crafting_db: dict,
    *,
    tab: str = "CRAFTING",
    selected_recipe: str | None = None,
) -> None:
    """Render and send /craft card via followup.send (interaction must already be deferred)."""
    active_tab = normalize_crafting_tab(tab)
    snapshot = build_crafting_snapshot(
        player,
        items_db,
        crafting_db,
        tab=active_tab,
        selected_recipe=selected_recipe,
    )
    try:
        card_bytes = await run_render_job(render_crafting_card, snapshot, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering /craft card for user %s", player.user_id)
        card_bytes = None

    fallback_text = None if card_bytes is not None else build_crafting_fallback_text(snapshot)
    view = CraftingUI(
        str(player.user_id),
        items_db,
        crafting_db,
        0,
        player=player,
        current_tab=active_tab,
        selected_recipe=snapshot["selected_recipe"],
        filename=CRAFT_CARD_FILENAME if card_bytes is not None else None,
        fallback_text=fallback_text,
    )
    if card_bytes is not None:
        await interaction.followup.send(
            file=discord.File(io.BytesIO(card_bytes), filename=CRAFT_CARD_FILENAME),
            view=view,
            ephemeral=True,
        )
    else:
        await interaction.followup.send(view=view, ephemeral=True)


# ==============================================================================
# PART C: /quest — ZERO-PILLOW V2 TacticalPanelView
# ==============================================================================


def get_quest_restock_label() -> str:
    """Return human-formatted quest restock interval read live from config."""
    interval_sec = int(get_config().get("quest_restock_interval_sec", 10800))
    return format_duration_human(interval_sec)


async def get_world_max_quest_stock(guild_id: str) -> int:
    """
    Calculate dynamic maximum stock per quest based on active World population:
    1 copy per 5 active players (max Party size), minimum 1 copy.
    """
    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT count(*) FROM players WHERE (home_guild_id = ? OR home_guild_id IS NULL) AND status != 'DEAD'",
            (str(guild_id),),
        ) as cur:
            row = await cur.fetchone()
            player_count = row[0] if row else 1
    return max(1, math.ceil(player_count / 5))


class PendingQuestView(TacticalPanelView):
    """V2 TacticalPanelView for party-shared pending contracts."""

    def __init__(
        self,
        user_id: str,
        guild_id: str,
        quest_name: str,
        quests_db: dict,
        *,
        shared_by: str = "Ally",
        max_stock: int = 1,
    ):
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)
        self.quest_name = quest_name
        self.quests_db = quests_db
        self.shared_by = str(shared_by or "Ally")
        self.max_stock = max(1, int(max_stock))

        self.btn_accept = discord.ui.Button(label="[ACCEPT]", style=discord.ButtonStyle.success)
        self.btn_accept.callback = self._on_accept
        self.btn_reject = discord.ui.Button(label="[DECLINE]", style=discord.ButtonStyle.danger)
        self.btn_reject.callback = self._on_reject

        super().__init__(
            title="[PENDING CONTRACT] — [PARTY]",
            body=f"**{self.shared_by}** accepted **{self.quest_name}** and extended it to your [PARTY].\nConfirm your participation below.",
            footer="Rewards are split among participating members.",
            accent_color=ACCENT_AMBER,
            action_rows=[[self.btn_accept, self.btn_reject]],
            owner_id=self.user_id,
            timeout=180.0,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        return await check_player_can_act(interaction)

    async def _on_accept(self, interaction: discord.Interaction):
        if not await self.interaction_check(interaction):
            return
        async with open_db(DB_FILE) as db:
            await db.execute(
                "UPDATE player_quests SET status = 1 WHERE user_id = ? AND quest_name = ?",
                (self.user_id, self.quest_name),
            )
            await db.commit()

        await interaction.response.edit_message(
            view=QuestBoardUI(self.user_id, self.guild_id, self.quests_db, mode="HOME", max_stock=self.max_stock)
        )
        await interaction.followup.send(f"Accepted contract **{self.quest_name}**.", ephemeral=True)

    async def _on_reject(self, interaction: discord.Interaction):
        if not await self.interaction_check(interaction):
            return
        async with open_db(DB_FILE) as db:
            await db.execute(
                "DELETE FROM player_quests WHERE user_id = ? AND quest_name = ?",
                (self.user_id, self.quest_name),
            )
            await db.commit()

        await interaction.response.edit_message(
            view=QuestBoardUI(self.user_id, self.guild_id, self.quests_db, mode="HOME", max_stock=self.max_stock)
        )
        await interaction.followup.send(f"Declined contract **{self.quest_name}**.", ephemeral=True)


class AcceptQuestSelect(discord.ui.Select):
    """Select menu to atomically claim a quest copy and forward to active party members."""

    def __init__(self, options_list: list[dict]):
        options = [
            discord.SelectOption(
                label=opt["name"][:100],
                description=(opt["desc"][:95] + "...") if len(opt["desc"]) > 95 else opt["desc"],
            )
            for opt in options_list[:25]
        ]
        super().__init__(placeholder="Select a contract to accept...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        chosen_quest = self.values[0]
        user_id = str(interaction.user.id)
        guild_id = str(interaction.guild_id)

        player = await Player.create(user_id)
        if not await check_player_can_act(interaction, player):
            return

        party_id = getattr(player, "party_id", None)
        nickname = getattr(player, "nickname", "Unknown")

        error = None
        share_note = ""
        async with get_entity_lock(f"quest_{guild_id}"):
            async with transaction() as db:
                async with db.execute(
                    "SELECT status FROM player_quests WHERE user_id = ? AND quest_name = ? AND status IN (0, 1)",
                    (user_id, chosen_quest),
                ) as cur_dup:
                    already_held = await cur_dup.fetchone()

                async with db.execute(
                    "SELECT amount FROM guild_quests WHERE guild_id = ? AND quest_name = ?",
                    (guild_id, chosen_quest),
                ) as cursor:
                    row = await cursor.fetchone()

                if already_held:
                    error = "❌ You already hold this contract (Active or Pending). Do not be greedy!"
                elif not row or int(row["amount"] or 0) <= 0:
                    error = "❌ Out of stock! Someone else claimed the last posting. Wait for the next restock."
                else:
                    await db.execute(
                        "UPDATE guild_quests SET amount = amount - 1 WHERE guild_id = ? AND quest_name = ?",
                        (guild_id, chosen_quest),
                    )
                    await db.execute(
                        "INSERT OR REPLACE INTO player_quests (user_id, quest_name, progress, status, shared_by) VALUES (?, ?, 0, 1, ?)",
                        (user_id, chosen_quest, nickname),
                    )
                    if party_id:
                        await db.execute(
                            """
                            INSERT OR IGNORE INTO player_quests (user_id, quest_name, progress, status, shared_by)
                            SELECT user_id, ?, 0, 0, ? FROM players WHERE party_id = ? AND user_id != ? AND status != 'DEAD'
                            """,
                            (chosen_quest, nickname, party_id, user_id),
                        )
                        share_note = "\nThe contract has been forwarded to your [PARTY]."

        if error:
            return await interaction.response.send_message(error, ephemeral=True)

        await interaction.response.send_message(f"You accepted the contract: **{chosen_quest}**.{share_note}", ephemeral=True)


class QuestBoardUI(TacticalPanelView):
    """V2 TacticalPanelView for /quest with dynamic config-driven restock interval."""

    def __init__(
        self,
        user_id: str,
        guild_id: str,
        quests_db: dict,
        *,
        mode: str = "HOME",
        max_stock: int = 1,
        available_rows: list[dict] | None = None,
        active_rows: list[dict] | None = None,
    ):
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)
        self.quests_db = quests_db
        self.mode = str(mode or "HOME").upper()
        self.max_stock = max(1, int(max_stock))
        restock_label = get_quest_restock_label()

        self.btn_available = discord.ui.Button(
            label="[AVAILABLE]",
            style=discord.ButtonStyle.success if self.mode == "AVAILABLE" else discord.ButtonStyle.secondary,
        )
        self.btn_available.callback = self._on_available

        self.btn_progress = discord.ui.Button(
            label="[IN PROGRESS]",
            style=discord.ButtonStyle.primary if self.mode == "ACTIVE" else discord.ButtonStyle.secondary,
        )
        self.btn_progress.callback = self._on_progress

        self.accept_select: AcceptQuestSelect | None = None
        action_rows: list = [[self.btn_available, self.btn_progress]]
        sections: list[str] = []
        accent_color = ACCENT_NEUTRAL

        if self.mode == "AVAILABLE":
            title = "[QUEST BOARD] — [AVAILABLE]"
            accent_color = ACCENT_GOLD
            rows = list(available_rows or [])
            if not rows:
                body = f"No contracts currently posted.\n[STOCK] Cap **{self.max_stock}x** · Restock **+1** every **{restock_label}**"
            else:
                body = f"[STOCK] Cap **{self.max_stock}x** per contract · Restock **+1** every **{restock_label}**"
                select_options: list[dict] = []
                for row in rows:
                    q_name = str(row["quest_name"])
                    q_amount = int(row["amount"] or 0)
                    q_data = self.quests_db.get(q_name, {})
                    if not q_data:
                        continue
                    desc = str(q_data.get("description") or "")
                    reward_exp = fmt_num(q_data.get("reward_exp", 0))
                    reward_ess = fmt_num(q_data.get("reward_essence", q_data.get("reward_gold", 0)))
                    cap_display = max(q_amount, self.max_stock)
                    stock_bar = render_bar(q_amount, cap_display, 8)
                    sections.append(
                        f"**{q_name}** · `{stock_bar}` `{q_amount}/{cap_display}`\n"
                        f"{desc}\n"
                        f"`[OBJECTIVE]` `{fmt_num(q_data.get('req_amount', 0))}x {q_data.get('req_target', '')}`\n"
                        f"`[REWARD]` `{reward_exp}` [EXP] · `{reward_ess}` [ESSENCE]"
                    )
                    select_options.append({"name": q_name, "desc": f"(x{q_amount}) {desc}"})
                if select_options:
                    self.accept_select = AcceptQuestSelect(select_options)
                    action_rows.append([self.accept_select])
            footer = "Share contracts with your [PARTY] to coordinate stock."

        elif self.mode == "ACTIVE":
            title = "[QUEST BOARD] — [ACTIVE]"
            rows = list(active_rows or [])
            if not rows:
                body = "[EMPTY] No active contracts assigned."
            else:
                body = "Active contract tracking:"
                for row in rows:
                    q_name = str(row["quest_name"])
                    progress = int(row["progress"] or 0)
                    q_data = self.quests_db.get(q_name, {})
                    desc = str(q_data.get("description") or "")
                    req_amount = int(q_data.get("req_amount", 0))
                    bar_prog = render_bar(progress, req_amount, 10)
                    sections.append(f"**{q_name}**\n{desc}\n`[PROGRESS]` `{bar_prog}` `{progress} / {req_amount}`")
            footer = "Complete objectives to claim rewards."

        else:
            title = "[QUEST BOARD]"
            body = f"Select a ledger view below.\n[STOCK] Cap **{self.max_stock}x** per contract · Restock **+1** every **{restock_label}**"
            footer = "Dynamic stock scales with active World population."

        super().__init__(
            title=title,
            body=body,
            sections=sections or None,
            footer=footer,
            accent_color=accent_color,
            action_rows=action_rows,
            owner_id=self.user_id,
            timeout=180.0,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        return await check_player_can_act(interaction)

    async def _on_available(self, interaction: discord.Interaction):
        if not await self.interaction_check(interaction):
            return
        self.quests_db = load_json(QUESTS_FILE)
        max_stock = await get_world_max_quest_stock(self.guild_id)
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT quest_name, amount FROM guild_quests WHERE guild_id = ? AND amount > 0",
                (self.guild_id,),
            ) as cursor:
                available = await cursor.fetchall()
        rows = [{"quest_name": r["quest_name"], "amount": r["amount"]} for r in available]
        view = QuestBoardUI(
            self.user_id,
            self.guild_id,
            self.quests_db,
            mode="AVAILABLE",
            max_stock=max_stock,
            available_rows=rows,
        )
        await interaction.response.edit_message(view=view)

    async def _on_progress(self, interaction: discord.Interaction):
        if not await self.interaction_check(interaction):
            return
        self.quests_db = load_json(QUESTS_FILE)
        max_stock = await get_world_max_quest_stock(self.guild_id)
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT quest_name, shared_by FROM player_quests WHERE user_id = ? AND status = 0 LIMIT 1",
                (self.user_id,),
            ) as cur_pend:
                pending = await cur_pend.fetchone()

            if pending:
                view = PendingQuestView(
                    self.user_id,
                    self.guild_id,
                    pending["quest_name"],
                    self.quests_db,
                    shared_by=pending["shared_by"] or "Ally",
                    max_stock=max_stock,
                )
                return await interaction.response.edit_message(view=view)

            async with db.execute(
                "SELECT quest_name, progress FROM player_quests WHERE user_id = ? AND status = 1",
                (self.user_id,),
            ) as cursor:
                active = await cursor.fetchall()

        rows = [{"quest_name": r["quest_name"], "progress": r["progress"]} for r in active]
        view = QuestBoardUI(
            self.user_id,
            self.guild_id,
            self.quests_db,
            mode="ACTIVE",
            max_stock=max_stock,
            active_rows=rows,
        )
        await interaction.response.edit_message(view=view)
