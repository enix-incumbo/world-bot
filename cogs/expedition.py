"""
Mass /expedition: a recruitment, then one stage after the other in #forest, up to the unlock of #cave.

The whole state lives in `expedition_instances`; nothing waits in memory. A loop checks the deadlines, so after a
restart the expedition continues from its current stage. Every step is saved first and shown on Discord afterwards:
what could not be shown is tried again at the next check.
"""
import io
import json
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.config import get_config
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE
from core.tasks import PARALLEL_TASKS, for_each, keep_running
from core.ui import EMOJI_FOREST, normalize_zone_name
from models.player import Player
from services.adventure_ui import build_expedition_recruit_copy, render_adventure_narrator_card
from services.down import check_player_can_act
from services.expedition import (
    ExpeditionDisasterView,
    ExpeditionRecruitView,
    advance_expedition,
    format_expedition_roster,
    get_stages,
    load_expedition,
    resume_expeditions,
    save_expedition,
)
from services.ui_v2 import NARRATOR_CARD_FILENAME, format_duration_human

logger = logging.getLogger(__name__)


class Expedition(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.expedition_loop.start()

    async def cog_load(self):
        """Runs before the bot connects, so the loop and the watchdog only see the extended deadlines."""
        await resume_expeditions()
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT guild_id FROM expedition_instances") as cur:
                guild_ids = [row["guild_id"] for row in await cur.fetchall()]
        for guild_id in guild_ids:
            exp = await load_expedition(guild_id)
            if exp["status"] == "RECRUITING":
                self.bot.add_view(ExpeditionRecruitView(guild_id, len(exp["participants"])))
            elif exp["status"] == "ACTIVE" and get_stages()[exp["current_stage"] - 1]["type"] == "disaster":
                self.bot.add_view(ExpeditionDisasterView(guild_id, exp["current_stage"], get_stages()[exp["current_stage"] - 1]))

    def cog_unload(self):
        self.expedition_loop.cancel()

    async def _tick(self, row):
        await advance_expedition(self.bot, row["guild_id"])

    @tasks.loop(seconds=10)
    @keep_running
    async def expedition_loop(self):
        await self.bot.wait_until_ready()
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT guild_id FROM expedition_instances") as cur:
                rows = await cur.fetchall()
        await for_each(rows, self._tick, limit=PARALLEL_TASKS)

    @app_commands.command(name="expedition", description="Launch a Mass Expedition in forest to unlock new zones")
    async def expedition_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)
        player = await Player.create(user_id)

        if not await check_player_can_act(interaction, player):
            return

        cfg = get_config()
        unlock_hours = float(cfg["expedition_unlock_hours"])

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM worlds WHERE guild_id = ?", (guild_id_str,)) as cur:
                world_row = await cur.fetchone()

        if not world_row:
            return await interaction.response.send_message("❌ World not initialized in this server!", ephemeral=True)

        ready_ts = float(world_row["created_at"] or 0) + unlock_hours * 3600
        if time.time() < ready_ts:
            unlock_human = format_duration_human(unlock_hours * 3600)
            return await interaction.response.send_message(
                f"⏳ **TOO EARLY:** The World's outer boundaries are still unstable. "
                f"`/expedition` unlocks **{unlock_human} after World creation** (<t:{int(ready_ts)}:R>).",
                ephemeral=True,
            )

        category = discord.utils.get(interaction.guild.categories, id=int(world_row["category_id"])) if world_row["category_id"] else None
        search_channels = category.text_channels if category else interaction.guild.text_channels
        forest_channel = next((c for c in search_channels if normalize_zone_name(c.name) == "forest"), None)

        if not forest_channel:
            return await interaction.response.send_message(
                f"❌ Zone {EMOJI_FOREST} `forest` {EMOJI_FOREST} must be unlocked before launching a `/expedition`!",
                ephemeral=True,
            )

        # One row per World: of two commands sent together, only one inserts it
        deadline = time.time() + float(cfg["expedition_join_window_sec"])
        async with transaction() as db:
            cursor = await db.execute(
                "INSERT OR IGNORE INTO expedition_instances (guild_id, channel_id, status, stage_end, participants) "
                "VALUES (?, ?, 'RECRUITING', ?, ?)",
                (guild_id_str, str(forest_channel.id), deadline, json.dumps([user_id])),
            )
            created = cursor.rowcount == 1
        if not created:
            return await interaction.response.send_message("⚠️ A `/expedition` is already underway in this World!", ephemeral=True)

        roster = await format_expedition_roster([user_id])
        narrator_text, details_text, fallback_text = build_expedition_recruit_copy(
            player.nickname,
            forest_channel.id,
            deadline,
            roster,
            1,
            cfg=cfg,
            include_everyone=True,
        )

        try:
            await interaction.response.defer()
            card_bytes = await render_adventure_narrator_card(
                narrator_text,
                highlight_terms=(player.nickname, "FOREST", "CAVE"),
            )
            view = ExpeditionRecruitView(
                guild_id_str,
                1,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
            )
            send_kwargs: dict = {
                "view": view,
                "allowed_mentions": discord.AllowedMentions(everyone=True),
            }
            if card_bytes is not None:
                send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
            await interaction.followup.send(**send_kwargs)
        except Exception:
            # Nobody saw the call: do not leave an invisible recruitment running
            async with transaction() as db:
                await db.execute("DELETE FROM expedition_instances WHERE guild_id = ? AND status = 'RECRUITING'", (guild_id_str,))
            raise

        try:
            recruit_msg = await interaction.original_response()
            async with get_entity_lock(f"expedition_{guild_id_str}"):
                exp = await load_expedition(guild_id_str)
                if exp and exp["status"] == "RECRUITING":
                    exp["stage_data"] = {"channel_id": str(interaction.channel_id), "message_id": recruit_msg.id}
                    async with transaction() as db:
                        await save_expedition(db, exp)
            if interaction.channel_id != forest_channel.id:
                await forest_channel.send(
                    f"A `/expedition` has been called. Join the muster in <#{interaction.channel_id}> before <t:{int(deadline)}:R>."
                )
        except Exception:
            log_ignored(logger, "expedition_slash")


async def setup(bot: commands.Bot):
    await bot.add_cog(Expedition(bot))
