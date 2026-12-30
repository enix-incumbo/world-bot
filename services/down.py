"""Who can act: [DOWN], [STRUGGLE], [DEAD] and the World Lock."""
from __future__ import annotations

import io
import logging

import discord

from core.config import get_config
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.paths import DB_FILE
from core.ui import EMOJI_STATUS_KO, get_uncanny_footer, render_bar
from core.ui_render import run_render_job
from models.player import Player, remove_from_party
from services.agency import (
    awaken_player_agency_state,
    confiscate_player_agency_state,
    ensure_and_assign_agency_role,
    recharge_from_down_rise,
    revoke_agency_role,
    trigger_awakening_climax,
)
from services.vital_cards import (
    DEAD_CARD_FILENAME,
    DOWN_CARD_FILENAME,
    RESURGENCE_CARD_FILENAME,
    build_dead_fallback_text,
    build_down_fallback_text,
    build_resurgence_fallback_text,
    render_dead_card,
    render_down_card,
    render_resurgence_card,
)

logger = logging.getLogger(__name__)

_ACCENT_DOWN = 0xE74C3C  # status-down (#E74C3C), avoids circular import with services.ui_v2

# ==============================================================================
# [DOWN] // [STRUGGLE] vs [GIVE UP] ([DEAD]) SYSTEM & MULTI-WORLD GUARD
# ==============================================================================


def build_down_embed(player: Player) -> discord.Embed:
    """Temporary legacy V1 embed builder kept for Wave 4-5 callers until Wave 7A."""
    req_clicks = int(get_config().get("struggle_required_clicks", 3))
    clicks = int(getattr(player, "struggle_clicks", 0))
    bar = render_bar(clicks, req_clicks, 9, fill="🔥", empty="⬛")
    embed = discord.Embed(
        title=f"{EMOJI_STATUS_KO} [CRITICAL STATUS // DOWN]",
        description=(
            "### **DON'T GIVE UP JUST NOW.**\n\n"
            "> *Your body has collapsed to the ground. Your vision blurs as your vital code flickers at the edge of the void.*\n"
            "> *This world seeks true players. Refuse the end or abandon this reality forever.*"
        ),
        color=0xE74C3C,
    )
    embed.add_field(
        name="WILLPOWER IMPULSE",
        value=f"{bar} `{clicks} / {req_clicks} [STRUGGLE]`",
        inline=False,
    )
    embed.set_footer(text=get_uncanny_footer(f"SUBJECT: {getattr(player, 'nickname', 'UNKNOWN').upper()} // STATUS: CRITICAL"))
    return embed


async def _defer_component_if_supported(interaction: discord.Interaction) -> None:
    """Defer component clicks before locks/DB/Pillow so Discord never times out at 3s (10062)."""
    if interaction.response.is_done():
        return
    if callable(getattr(interaction, "edit_original_response", None)) or getattr(interaction, "message", None) is not None:
        await interaction.response.defer()


async def _apply_down_v2_update(
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    *,
    file_bytes: bytes | None = None,
    filename: str = DOWN_CARD_FILENAME,
) -> None:
    """Edit the interacted message as Components V2, recovering gracefully from legacy V1 HTTP 400/404."""
    msg = getattr(interaction, "message", None)
    is_ephemeral = bool(getattr(getattr(msg, "flags", None), "ephemeral", False))
    attachments = [discord.File(io.BytesIO(file_bytes), filename=filename)] if file_bytes is not None else []
    edit_original = getattr(interaction, "edit_original_response", None)

    if interaction.response.is_done() and callable(edit_original):
        try:
            await edit_original(view=view, attachments=attachments)
            return
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) not in (400, 404):
                raise
            logger.warning(
                "Down V2 edit_original_response failed (HTTP %s); falling back to replacement message",
                getattr(exc, "status", "?"),
            )
    elif not interaction.response.is_done():
        try:
            await interaction.response.edit_message(view=view, attachments=attachments)
            return
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) not in (400, 404):
                raise
            logger.warning(
                "Down V2 edit_message failed (HTTP %s); falling back to replacement message",
                getattr(exc, "status", "?"),
            )
            try:
                await interaction.response.defer()
            except discord.HTTPException:
                pass

    if is_ephemeral:
        send_kwargs: dict = {"view": view, "ephemeral": True}
        if file_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(file_bytes), filename=filename)
        await interaction.followup.send(**send_kwargs)
        return

    from services.ui_v2 import v2_edit_or_replace

    await v2_edit_or_replace(
        msg,
        view,
        channel=getattr(interaction, "channel", None),
        file_bytes=file_bytes,
        filename=filename,
        delete_legacy_on_replace=True,
    )


async def _handle_struggle_click(user_id: str, interaction: discord.Interaction) -> None:
    uid = str(user_id)
    if str(interaction.user.id) != uid:
        await interaction.response.send_message("❌ You cannot struggle on someone else's behalf!", ephemeral=True)
        return

    await _defer_component_if_supported(interaction)

    req_clicks = int(get_config().get("struggle_required_clicks", 3))
    outcome = "progress"
    forced_awaken = False
    recharged = 0.0

    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if player.is_dead:
            outcome = "dead"
        elif player.is_alive:
            outcome = "alive"
        else:
            player.struggle_clicks = int(getattr(player, "struggle_clicks", 0)) + 1
            if player.struggle_clicks >= req_clicks:
                player.status = "ALIVE"
                player.hp_current = 1.0
                player.struggle_clicks = 0
                if not player.agency_unlocked:
                    forced_awaken = awaken_player_agency_state(player, trigger="forced_down")
                    player.peak_hp_pct_since_down = 0.0
                else:
                    recharged = recharge_from_down_rise(player)
                outcome = "rose"
            await player.save()

    from services.ui_v2 import ACCENT_ALIVE, ACCENT_DEAD, SingleCardView

    if outcome == "dead":
        view = SingleCardView(
            fallback_text="**[DEAD]**\n*You have already surrendered.*",
            accent_color=ACCENT_DEAD,
            timeout=None,
        )
        await _apply_down_v2_update(interaction, view)
        return

    if outcome == "alive":
        view = SingleCardView(
            fallback_text="**[ALIVE]**\n*You are already back on your feet.*",
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
        await _apply_down_v2_update(interaction, view)
        return

    if outcome == "rose":
        burning = recharged > 0
        try:
            card_bytes = await run_render_job(
                render_resurgence_card,
                player.nickname,
                player.hp_max,
                max_seconds=8.0,
            ) if not burning else await run_render_job(
                lambda n, hm: render_resurgence_card(n, hm, burning=True),
                player.nickname,
                player.hp_max,
                max_seconds=8.0,
            )
        except Exception:
            logger.exception("Error rendering [RESURGENCE] card for user %s", uid)
            card_bytes = None

        view = SingleCardView(
            RESURGENCE_CARD_FILENAME,
            description=f"[RESURGENCE] {player.nickname}",
            meta_text="*Burning...*" if (card_bytes is not None and burning) else None,
            fallback_text=None if card_bytes is not None else build_resurgence_fallback_text(
                player.nickname,
                player.hp_max,
                burning=burning,
            ),
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
        await _apply_down_v2_update(interaction, view, file_bytes=card_bytes, filename=RESURGENCE_CARD_FILENAME)

        if forced_awaken:
            await ensure_and_assign_agency_role(interaction.guild, uid)
            await trigger_awakening_climax(
                interaction.followup,
                "forced_down",
                player.nickname,
                ephemeral=True,
            )
        return

    try:
        card_bytes = await run_render_job(
            render_down_card,
            player.nickname,
            player.struggle_clicks,
            req_clicks,
            max_seconds=8.0,
        )
    except Exception:
        logger.exception("Error rendering [DOWN] card for user %s", uid)
        card_bytes = None

    view = DownStruggleV2View(
        uid,
        clicks=player.struggle_clicks,
        req_clicks=req_clicks,
        filename=DOWN_CARD_FILENAME,
        description=f"[DOWN] {player.nickname}",
        fallback_text=None if card_bytes is not None else build_down_fallback_text(
            player.nickname,
            player.struggle_clicks,
            req_clicks,
        ),
    )
    await _apply_down_v2_update(interaction, view, file_bytes=card_bytes, filename=DOWN_CARD_FILENAME)


async def _handle_give_up_click(user_id: str, interaction: discord.Interaction) -> None:
    uid = str(user_id)
    if str(interaction.user.id) != uid:
        await interaction.response.send_message("❌ This choice does not belong to you.", ephemeral=True)
        return

    await _defer_component_if_supported(interaction)

    already_dead = False
    was_confiscated = False
    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if player.is_dead:
            already_dead = True
        else:
            player.status = "DEAD"
            player.hp_current = 0.0
            player.target = None
            old_party_id = player.party_id
            player.party_id = None
            was_confiscated = confiscate_player_agency_state(player)
            async with transaction() as db:
                await player.save(db)
                if old_party_id:
                    await remove_from_party(db, uid, old_party_id)

    if already_dead:
        msg = "You have already been declared **[DEAD]**."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return

    from services.ui_v2 import ACCENT_DEAD, SingleCardView

    try:
        card_bytes = await run_render_job(
            lambda n, conf: render_dead_card(n, confiscated=conf),
            player.nickname,
            was_confiscated,
            max_seconds=8.0,
        )
    except Exception:
        logger.exception("Error rendering [DEAD] card for user %s", uid)
        card_bytes = None

    view = SingleCardView(
        DEAD_CARD_FILENAME,
        description=f"[DEAD] {player.nickname} — CONNECTION SEVERED",
        meta_text="[PLAYERAGENCY] confiscated." if (card_bytes is not None and was_confiscated) else None,
        fallback_text=None if card_bytes is not None else build_dead_fallback_text(
            player.nickname,
            confiscated=was_confiscated,
        ),
        accent_color=ACCENT_DEAD,
        timeout=None,
    )
    await _apply_down_v2_update(interaction, view, file_bytes=card_bytes, filename=DEAD_CARD_FILENAME)

    # Revoke view and send permissions across World channels, and revoke [PLAYERAGENCY] role if confiscated
    if interaction.guild:
        categories = getattr(interaction.guild, "categories", None)
        get_member = getattr(interaction.guild, "get_member", None)
        if categories is not None and callable(get_member):
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT category_id FROM worlds WHERE guild_id = ?", (str(interaction.guild.id),)) as cur:
                    w_row = await cur.fetchone()
            if w_row and w_row["category_id"]:
                cat_id = int(w_row["category_id"])
                category = discord.utils.get(categories, id=cat_id)
                member = get_member(interaction.user.id)
                if category and member:
                    overwrite = discord.PermissionOverwrite(view_channel=False, send_messages=False, read_messages=False)
                    try:
                        await category.set_permissions(member, overwrite=overwrite)
                        for ch in category.channels:
                            await ch.set_permissions(member, overwrite=overwrite)
                    except discord.Forbidden:
                        pass

        if was_confiscated:
            await revoke_agency_role(interaction.guild, uid)


class DownStruggleV2View(discord.ui.LayoutView):
    """Persistent Components V2 [DOWN] prompt preserving down:struggle:{uid} and down:giveup:{uid}."""

    def __init__(
        self,
        user_id: str,
        *,
        clicks: int = 0,
        req_clicks: int = 3,
        filename: str = DOWN_CARD_FILENAME,
        description: str | None = None,
        meta_text: str | None = None,
        fallback_text: str | None = None,
        disabled: bool = False,
    ):
        super().__init__(timeout=None)
        self.user_id = str(user_id)
        req = max(1, int(req_clicks))
        cur = max(0, int(clicks))

        self.btn_struggle_item = discord.ui.Button(
            label=f"[STRUGGLE] ({cur}/{req})" if cur > 0 else "[STRUGGLE]",
            style=discord.ButtonStyle.danger,
            custom_id=f"down:struggle:{self.user_id}",
            disabled=disabled,
        )
        self.btn_struggle_item.callback = self.btn_struggle

        self.btn_give_up_item = discord.ui.Button(
            label="[GIVE UP]",
            style=discord.ButtonStyle.secondary,
            custom_id=f"down:giveup:{self.user_id}",
            disabled=disabled,
        )
        self.btn_give_up_item.callback = self.btn_give_up

        children: list[discord.ui.Item] = []
        if fallback_text is not None or not filename:
            text = fallback_text if (fallback_text and fallback_text.strip()) else "[DOWN]"
            children.append(discord.ui.TextDisplay(text))
        else:
            media_item = (
                discord.MediaGalleryItem(f"attachment://{filename}", description=description)
                if description
                else discord.MediaGalleryItem(f"attachment://{filename}")
            )
            children.append(discord.ui.MediaGallery(media_item))
        if meta_text and meta_text.strip():
            children.append(discord.ui.TextDisplay(meta_text))
        children.append(discord.ui.ActionRow(self.btn_struggle_item, self.btn_give_up_item))
        self.container = discord.ui.Container(*children, accent_color=_ACCENT_DOWN)
        self.add_item(self.container)

    async def btn_struggle(self, interaction: discord.Interaction):
        await _handle_struggle_click(self.user_id, interaction)

    async def btn_give_up(self, interaction: discord.Interaction):
        await _handle_give_up_click(self.user_id, interaction)


class DownStruggleView(discord.ui.View):
    """Temporary legacy V1 wrapper kept for Wave 4-5 callers until Wave 7A."""

    def __init__(self, user_id: str):
        super().__init__(timeout=None)
        self.user_id = str(user_id)

        self.btn_struggle_item = discord.ui.Button(
            label="[STRUGGLE]",
            style=discord.ButtonStyle.danger,
            custom_id=f"down:struggle:{self.user_id}",
        )
        self.btn_struggle_item.callback = self.btn_struggle
        self.add_item(self.btn_struggle_item)

        self.btn_give_up_item = discord.ui.Button(
            label="[GIVE UP]",
            style=discord.ButtonStyle.secondary,
            custom_id=f"down:giveup:{self.user_id}",
        )
        self.btn_give_up_item.callback = self.btn_give_up
        self.add_item(self.btn_give_up_item)

    async def btn_struggle(self, interaction: discord.Interaction):
        await _handle_struggle_click(self.user_id, interaction)

    async def btn_give_up(self, interaction: discord.Interaction):
        await _handle_give_up_click(self.user_id, interaction)


async def send_down_prompt(
    sendable,
    player: Player,
    *,
    ephemeral: bool = False,
    bot=None,
    mention_text: str | None = None,
):
    """Render the [DOWN] Pillow card and send a persistent DownStruggleV2View."""
    is_interaction = hasattr(sendable, "response") and hasattr(sendable, "followup")
    if is_interaction and not sendable.response.is_done():
        await sendable.response.defer(ephemeral=ephemeral)

    req_clicks = int(get_config().get("struggle_required_clicks", 3))
    clicks = int(getattr(player, "struggle_clicks", 0))
    nickname = str(getattr(player, "nickname", None) or "UNKNOWN")

    try:
        card_bytes = await run_render_job(
            render_down_card,
            nickname,
            clicks,
            req_clicks,
            max_seconds=8.0,
        )
    except Exception:
        logger.exception("Error rendering [DOWN] card for user %s", player.user_id)
        card_bytes = None

    view = DownStruggleV2View(
        str(player.user_id),
        clicks=clicks,
        req_clicks=req_clicks,
        filename=DOWN_CARD_FILENAME,
        description=f"[DOWN] {nickname}",
        meta_text=mention_text,
        fallback_text=None if card_bytes is not None else build_down_fallback_text(nickname, clicks, req_clicks),
    )
    if bot is not None and hasattr(bot, "add_view"):
        bot.add_view(view)

    send_kwargs: dict = {"view": view}
    if card_bytes is not None:
        send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=DOWN_CARD_FILENAME)

    if is_interaction:
        send_kwargs["ephemeral"] = ephemeral
        return await sendable.followup.send(**send_kwargs)

    if ephemeral and not isinstance(sendable, discord.abc.Messageable):
        send_kwargs["ephemeral"] = True
    return await sendable.send(**send_kwargs)


async def check_player_can_act(
    interaction: discord.Interaction,
    player: Player | None = None,
    allow_unregistered: bool = False,
    bypass_down_and_dead: bool = False,
) -> bool:
    """
    Validate that the interacting user can execute a gameplay action:
    1) Registered via /initialize
    2) Acting inside their bound home_guild_id ([WORLD LOCK])
    3) Not [DEAD] (Permadeath) unless bypass_down_and_dead=True
    4) Not [DOWN] (prompts 'DON'T GIVE UP JUST NOW.') unless bypass_down_and_dead=True
    Returns True if allowed, or False after sending the blocking response.
    """
    if player is None:
        player = await Player.create(str(interaction.user.id))

    if not getattr(player, "is_registered", False):
        if allow_unregistered:
            return True
        msg = "❌ You are not initialized yet! Run `/initialize` first to register as a player."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return False

    # 1. Multi-World Lock: a registered player cannot act in another server's World
    if interaction.guild_id:
        current_guild_id = str(interaction.guild_id)
        if not player.home_guild_id:
            player.home_guild_id = current_guild_id
            await player.save()
        elif str(player.home_guild_id) != current_guild_id:
            msg = "❌ **[WORLD LOCK]:** You are already bound to another World! You cannot play across multiple servers simultaneously (except during special Invasion events)."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return False

    if bypass_down_and_dead:
        return True

    # 2. Permadeath [DEAD] check
    if player.is_dead:
        msg = "💀 **[STATUS: DEAD]** // You surrendered. You no longer have access to any features in this World."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return False

    # 3. [DOWN] check -> prompt STRUGGLE / GIVE UP (Components V2)
    if player.is_down:
        if player.status != "DOWN":
            player.status = "DOWN"
            player.struggle_clicks = 0
            await player.save()
        await send_down_prompt(interaction, player, ephemeral=True)
        return False

    return True
