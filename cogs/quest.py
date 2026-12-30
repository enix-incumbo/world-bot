import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.config import get_config, load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.paths import DB_FILE, QUESTS_FILE
from core.tasks import for_each, keep_running
from core.ui import EMOJI_HUB
from models.player import Player
from services.hub_ui import (
    AcceptQuestSelect,
    PendingQuestView,
    QuestBoardUI,
    get_world_max_quest_stock,
)

__all__ = [
    "AcceptQuestSelect",
    "PendingQuestView",
    "QuestBoardUI",
    "QuestSystem",
    "get_world_max_quest_stock",
    "setup",
]


class QuestSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.quest_restock_loop.start()

    def cog_unload(self):
        self.quest_restock_loop.cancel()

    async def _restock_world(self, row, quests_db):
        """Add one copy of each quest to a World, up to its dynamic max_stock, and remember when."""
        guild_id_str = str(row["guild_id"])
        max_stock = await get_world_max_quest_stock(guild_id_str)
        async with get_entity_lock(f"quest_{guild_id_str}"):
            async with open_db(DB_FILE) as db:
                for q_name in quests_db.keys():
                    async with db.execute(
                        "SELECT amount FROM guild_quests WHERE guild_id = ? AND quest_name = ?",
                        (guild_id_str, q_name),
                    ) as c_q:
                        q_row = await c_q.fetchone()
                        if q_row is None:
                            await db.execute(
                                "INSERT INTO guild_quests (guild_id, quest_name, amount) VALUES (?, ?, ?)",
                                (guild_id_str, q_name, max_stock),
                            )
                        elif int(q_row["amount"] or 0) < max_stock:
                            await db.execute(
                                "UPDATE guild_quests SET amount = amount + 1 WHERE guild_id = ? AND quest_name = ?",
                                (guild_id_str, q_name),
                            )
                await db.execute("UPDATE worlds SET quests_restocked_at = ? WHERE guild_id = ?", (time.time(), guild_id_str))
                await db.commit()

    @tasks.loop(seconds=60)
    @keep_running
    async def quest_restock_loop(self):
        """
        Check every minute which Worlds have passed the restock interval (default 3h in config.json).
        Their quest stock grows by +1 up to their dynamic max_stock. The time is saved, so restarts do not delay it.
        """
        await self.bot.wait_until_ready()
        interval = int(get_config().get("quest_restock_interval_sec", 10800))
        quests_db = load_json(QUESTS_FILE)

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT guild_id FROM worlds WHERE quests_restocked_at <= ?", (time.time() - interval,)) as cur:
                worlds = await cur.fetchall()

        await for_each(worlds, self._restock_world, quests_db)

    @app_commands.command(name="quest", description="Open the public [QUEST_BOARD] (Requires [QUEST_BOARD])")
    async def quest_slash(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered!", ephemeral=True)

        guild_id = str(interaction.guild_id)
        quests_db = load_json(QUESTS_FILE)
        max_stock = await get_world_max_quest_stock(guild_id)

        async with get_entity_lock(f"quest_{guild_id}"):
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT is_completed FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                    (guild_id, "[QUEST_BOARD]"),
                ) as cursor:
                    row = await cursor.fetchone()
                is_built = bool(row and row["is_completed"])

                for q_name in quests_db if is_built else ():
                    async with db.execute(
                        "SELECT amount FROM guild_quests WHERE guild_id = ? AND quest_name = ?",
                        (guild_id, q_name),
                    ) as c_q:
                        if not await c_q.fetchone():
                            await db.execute(
                                "INSERT INTO guild_quests (guild_id, quest_name, amount) VALUES (?, ?, ?)",
                                (guild_id, q_name, max_stock),
                            )
                await db.commit()

        if not is_built:
            return await interaction.response.send_message(
                f"❌ **MISSING STRUCTURE:** Complete `[QUEST_BOARD]` inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB} first!",
                ephemeral=True,
            )

        view = QuestBoardUI(
            str(interaction.user.id),
            guild_id,
            quests_db,
            mode="HOME",
            max_stock=max_stock,
        )
        await interaction.response.send_message(view=view, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(QuestSystem(bot))
