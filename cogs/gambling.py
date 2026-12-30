import random

import discord
from discord import app_commands
from discord.ext import commands

from core.database import open_db
from core.locks import get_entity_lock
from core.paths import DB_FILE
from core.telemetry import record_telemetry_event
from core.ui import EMOJI_ESSENCE, get_uncanny_footer
from models.player import Player


class Gambling(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="coin_flip", description="Wager your [ESSENCE] on a coin flip (Requires [GAMBLING_STATION])")
    @app_commands.describe(bet="Amount of [ESSENCE] to wager (1-4000) or 'all' to wager your full balance")
    async def coin_flip_slash(self, interaction: discord.Interaction, bet: str):
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT is_completed FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                (str(interaction.guild_id), "[GAMBLING_STATION]"),
            ) as cursor:
                row = await cursor.fetchone()
                if not row or not row["is_completed"]:
                    return await interaction.response.send_message(
                        "❌ **MISSING STRUCTURE:** `[GAMBLING_STATION]` has not been built in this World yet!",
                        ephemeral=True,
                    )

        user_id = str(interaction.user.id)
        raw_bet = (bet or "").strip().lower()

        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)

            if not getattr(player, "is_registered", False):
                return await interaction.response.send_message("❌ You are not registered yet! Use `/initialize` first.", ephemeral=True)

            owned_essence = int(player.inventory.get("[ESSENCE]", 0))

            if raw_bet in ("all", "max"):
                if owned_essence < 1:
                    return await interaction.response.send_message("❌ You do not own any `[ESSENCE]` to wager!", ephemeral=True)
                wager = min(4000, owned_essence)
            else:
                try:
                    wager = int(raw_bet)
                except ValueError:
                    return await interaction.response.send_message(
                        "❌ Enter a valid integer between `1` and `4000`, or type `all` to wager your entire balance!",
                        ephemeral=True,
                    )
                if wager < 1 or wager > 4000:
                    return await interaction.response.send_message(
                        "❌ Your wager must be strictly between `1` and `4000` `[ESSENCE]` (or `all`).",
                        ephemeral=True,
                    )

            if owned_essence < wager:
                return await interaction.response.send_message(
                    f"❌ Insufficient `[ESSENCE]`! (Current balance: {owned_essence} {EMOJI_ESSENCE})",
                    ephemeral=True,
                )

            player.remove_item("[ESSENCE]", wager)
            record_telemetry_event("RESOURCE_FLOW", user_id, {"resource": "[ESSENCE]", "amount": wager, "direction": "SPEND", "source": "COIN_FLIP"})

            coin_face = random.choice(["HEADS", "TAILS"])
            won = random.choice([True, False])

            if won:
                payout = wager * 2
                player.add_item("[ESSENCE]", "[ESSENCES]", payout)
                record_telemetry_event("RESOURCE_FLOW", user_id, {"resource": "[ESSENCE]", "amount": payout, "direction": "EARN", "source": "COIN_FLIP_WIN"})
                await player.save()

                balance = player.inventory.get("[ESSENCE]", 0)
                embed = discord.Embed(
                    title="🪙 [VOID CASINO // VICTORY CREDITED]",
                    description=(
                        f"**{player.nickname}** tossed a coin into the void, wagering **{wager} [ESSENCE]**.\n\n"
                        f"```text\n"
                        f"╔═════════════════════════════════╗\n"
                        f"║       RESULT: [ ◈ {coin_face:<5} ◈ ]     ║\n"
                        f"╚═════════════════════════════════╝\n"
                        f"```\n"
                        f"🎉 **VICTORY!** Fortune grants you audience. You collect **+{payout} [ESSENCE]**!\n"
                        f"{EMOJI_ESSENCE} **Updated Balance:** `{balance:,} [ESSENCE]`"
                    ),
                    color=0x2ECC71,
                )
                embed.set_footer(text=get_uncanny_footer(f"PLAYER: {player.nickname.upper()} // TRANSACTION SETTLED"))
            else:
                await player.save()
                balance = player.inventory.get("[ESSENCE]", 0)
                embed = discord.Embed(
                    title="🪙 [VOID CASINO // TRIBUTE COLLECTED]",
                    description=(
                        f"**{player.nickname}** tossed a coin into the void, wagering **{wager} [ESSENCE]**.\n\n"
                        f"```text\n"
                        f"╔═════════════════════════════════╗\n"
                        f"║       RESULT: [ ❖ {coin_face:<5} ❖ ]     ║\n"
                        f"╚═════════════════════════════════╝\n"
                        f"```\n"
                        f"💀 **DEFEAT.** The house absorbs your wager without a sound.\n"
                        f"{EMOJI_ESSENCE} **Remaining Balance:** `{balance:,} [ESSENCE]`"
                    ),
                    color=0xE74C3C,
                )
                embed.set_footer(text=get_uncanny_footer("THE HOUSE NEVER FORGETS THE ODDS"))

        await interaction.response.send_message(embed=embed, ephemeral=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(Gambling(bot))
