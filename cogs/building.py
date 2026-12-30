import logging

import discord
from discord import app_commands
from discord.ext import commands

from core.config import load_json
from core.database import open_db
from core.logs import log_ignored
from core.paths import BUILDINGS_FILE, DB_FILE
from core.ui import EMOJI_HUB
from models.player import Player
from services.hub_ui import BuildingView, send_building_site

logger = logging.getLogger(__name__)

__all__ = ["BuildingSystem", "BuildingView", "setup"]


class BuildingSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="build", description="Start or inspect a public World construction project in the HUB")
    @app_commands.describe(building="The architectural project to construct")
    async def build_slash(self, interaction: discord.Interaction, building: str):
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (str(interaction.guild_id),)) as cursor:
                row = await cursor.fetchone()
                if not row or str(interaction.channel_id) != str(row["hub_channel_id"]):
                    return await interaction.response.send_message(
                        f"❌ **WRONG ZONE:** Construction sites can only be opened inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB}.",
                        ephemeral=True,
                    )

        buildings_db = load_json(BUILDINGS_FILE)
        b_data = buildings_db.get(building)
        if not b_data:
            return await interaction.response.send_message(f"❌ The project **'{building}'** does not exist.", ephemeral=True)

        required_mat = b_data.get("material_required")
        max_amount = int(b_data.get("amount_required", 1))
        guild_id_str = str(interaction.guild_id)
        player = await Player.create(str(interaction.user.id))
        qty_owned = int(player.inventory.get(required_mat, 0))

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                (guild_id_str, building),
            ) as cursor:
                row = await cursor.fetchone()
                progress = int(row["current_progress"] or 0) if row else 0
                is_completed = int(row["is_completed"] or 0) if row else 0
                existing_msg_id = row["building_message_id"] if row else None

        if is_completed:
            return await interaction.response.send_message(f"✅ **{building}** has already been built in this World!", ephemeral=True)

        missing = max(0, max_amount - progress)

        # If a site is already pinned in #hub, direct the player to the pinned message
        if existing_msg_id:
            try:
                existing_msg = await interaction.channel.fetch_message(int(existing_msg_id))
            except discord.NotFound:
                existing_msg = None
                existing_msg_id = None
            except discord.HTTPException as exc:
                if getattr(exc, "status", None) == 404:
                    existing_msg = None
                    existing_msg_id = None
                else:
                    raise
            if existing_msg:
                if not existing_msg.pinned:
                    try:
                        await existing_msg.pin()
                    except Exception:
                        log_ignored(logger, "build_slash")
                return await interaction.response.send_message(
                    f"📌 **Construction site already active in the HUB!**\n"
                    f"Project **{building}** is already open and pinned in this channel: {existing_msg.jump_url}\n\n"
                    f"• 🏗️ **Current progress:** `{progress} / {max_amount}` {required_mat} *(Missing: `{missing}x {required_mat}`)*\n"
                    f"• 🎒 **Available in your inventory:** `{qty_owned}x {required_mat}`",
                    ephemeral=True,
                )

        await interaction.response.defer()
        sent_msg = await send_building_site(interaction, guild_id_str, building, b_data, progress)

        if sent_msg is not None:
            try:
                await sent_msg.pin()
            except Exception:
                log_ignored(logger, "build_slash")

        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO server_buildings (guild_id, building_name, current_progress, is_completed, building_message_id)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(guild_id, building_name) DO UPDATE SET
                    building_message_id = excluded.building_message_id
                WHERE is_completed = 0
                """,
                (guild_id_str, building, progress, str(sent_msg.id) if sent_msg is not None else None),
            )
            await db.commit()

    @build_slash.autocomplete("building")
    async def build_autocomplete(self, interaction: discord.Interaction, current: str):
        buildings_db = load_json(BUILDINGS_FILE)
        player = await Player.create(str(interaction.user.id))
        inv = getattr(player, "inventory", {})
        choices = []
        for name, b_data in buildings_db.items():
            if current.lower() in name.lower():
                mat = b_data.get("material_required", "")
                req = b_data.get("amount_required", 0)
                owned = inv.get(mat, 0)
                label = f"{name} — Cost: {req} {mat} (Owned: {owned})"
                choices.append(app_commands.Choice(name=label[:100], value=name))
        return choices[:25]


async def setup(bot: commands.Bot):
    # Register persistent V2 views for all buildings defined in buildings.json
    buildings_db = load_json(BUILDINGS_FILE)
    for b_name, b_data in buildings_db.items():
        bot.add_view(
            BuildingView(
                guild_id=None,
                building_name=b_name,
                required_mat=b_data.get("material_required", "[WOOD]"),
                max_amount=int(b_data.get("amount_required", 1)),
            )
        )
    await bot.add_cog(BuildingSystem(bot))
