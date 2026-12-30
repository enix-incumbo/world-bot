import discord
from discord import app_commands
from discord.ext import commands

from core.config import load_json
from core.database import open_db
from core.paths import CRAFTING_FILE, DB_FILE, ITEMS_FILE
from models.player import Player
from services.hub_ui import CraftButton, CraftingUI, get_item_count, send_crafting_card

__all__ = ["CraftButton", "CraftingSystem", "CraftingUI", "get_item_count", "setup"]


class CraftingSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="craft", description="Open the [CRAFTING_STATION] interface")
    async def craft_slash(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet! Use `/initialize` first.", ephemeral=True)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT is_completed FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                (str(interaction.guild_id), "[CRAFTING_STATION]"),
            ) as cursor:
                row = await cursor.fetchone()
                if not row or not row["is_completed"]:
                    return await interaction.response.send_message(
                        "❌ **MISSING STRUCTURE:** `[CRAFTING_STATION]` has not been completed in this World yet!",
                        ephemeral=True,
                    )

        await interaction.response.defer(ephemeral=True)
        items_db = load_json(ITEMS_FILE)
        crafting_db = load_json(CRAFTING_FILE)
        await send_crafting_card(interaction, player, items_db, crafting_db)


async def setup(bot: commands.Bot):
    await bot.add_cog(CraftingSystem(bot))
