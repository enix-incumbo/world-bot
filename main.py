import logging
import os
import traceback

from dotenv import load_dotenv

# Load .env before importing project modules, because core/paths.py reads the environment at import time.
# The first two paths are used by the Wispbyte hosting; existing variables are never overwritten.
for _env_path in ("/.env", "/home/container/.env", ".env", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    load_dotenv(_env_path)

import discord
from discord import app_commands
from discord.ext import commands

from core.config import get_config
from core.database import close_idle_connections
from core.logs import log_ignored
from core.paths import project_path
from init_db import init_db
from services.anomalies import dispatch_anomaly
from services.combat import cleanup_expired_wild_enemies_on_boot
from services.down import check_player_can_act

logger = logging.getLogger("world_bot")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

# Names and messages written by players must never notify a whole server; /expedition allows @everyone for its own call
MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


class WorldBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents, allowed_mentions=MENTIONS)
        self._synced_guilds: set[int] = set()
        self._boot_despawned_enemies: list[dict] = []

    async def setup_hook(self):
        # Ensure SQLite schema and version are always up to date
        init_db()
        self._boot_despawned_enemies = await cleanup_expired_wild_enemies_on_boot()
        if get_config()["playtest_mode"]:
            logger.warning("PLAYTEST MODE ON: short timers and an easier expedition (config.playtest.json)")

        # Register global Multi-World Lock and [DOWN]/[STRUGGLE]/[DEAD] guard on all Slash Commands
        self.tree.interaction_check = self.global_interaction_check
        self.tree.on_error = self.global_tree_error

        # Automatically load all Python extension modules inside "cogs/"
        for filename in sorted(os.listdir(project_path("cogs"))):
            if filename.endswith(".py"):
                await self.load_extension(f"cogs.{filename[:-3]}")
                logger.info("Loaded module: %s", filename)

    async def close(self):
        await super().close()
        await close_idle_connections()

    async def global_interaction_check(self, interaction: discord.Interaction) -> bool:
        # Discord also asks this for every letter typed in an option, where no message can be sent
        if interaction.type is discord.InteractionType.autocomplete:
            return True

        cmd_name = interaction.command.name if interaction.command else ""
        parent_name = interaction.command.parent.name if (interaction.command and interaction.command.parent) else ""

        allow_unreg = cmd_name in ("initialize", "reset_enemy", "raidboss")
        # Feedback and playtest commands require initialization (/initialize),
        # but remain accessible even if the player is [DOWN] or [DEAD].
        bypass_down_dead = (cmd_name in ("feedback", "dev_note", "export_telemetry")) or (parent_name == "playtest")

        return await check_player_can_act(
            interaction,
            allow_unregistered=allow_unreg,
            bypass_down_and_dead=bypass_down_dead,
        )

    async def global_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CheckFailure):
            return
        cmd_label = f"/{interaction.command.qualified_name}" if interaction.command else "/unknown_command"
        tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        chan_name = getattr(interaction.channel, "name", str(interaction.channel_id))

        await dispatch_anomaly(
            bot=self,
            guild=interaction.guild,
            category="SLASH_COMMAND_FAILURE",
            component_origin=cmd_label,
            user=interaction.user,
            channel_name=chan_name,
            error_message=f"{type(error).__name__}: {error}",
            traceback_short=tb_str,
        )
        try:
            msg = "⚠️ An error occurred while executing this command. The Watchdog has logged the anomaly."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            log_ignored(logger, "global_tree_error")


bot = WorldBot()


@bot.event
async def on_ready():
    logger.info("Logged in as %s (ID: %s)", bot.user.name, bot.user.id)
    # Instantly synchronize slash commands across all connected guilds (Worlds)
    for guild in bot.guilds:
        if guild.id not in bot._synced_guilds:
            try:
                bot.tree.copy_global_to(guild=guild)
                await bot.tree.sync(guild=guild)
                bot._synced_guilds.add(guild.id)
                logger.info("Slash commands synchronized on: %s (%s)", guild.name, guild.id)
            except Exception:
                logger.exception("Command sync error on %s", guild.name)
    logger.info("Bot is online and ready!")


@bot.event
async def on_guild_join(guild: discord.Guild):
    try:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        bot._synced_guilds.add(guild.id)
        logger.info("Slash commands synchronized on new server: %s (%s)", guild.name, guild.id)
    except Exception:
        logger.exception("Command sync error on new server %s", guild.name)


if __name__ == "__main__":
    discord.utils.setup_logging(level=logging.INFO)
    token = (os.getenv("DISCORD_TOKEN") or "").strip()
    if not token:
        logger.critical("DISCORD_TOKEN environment variable is missing. Set it in .env or your hosting environment.")
        raise SystemExit(1)

    bot.run(token, log_handler=None)
