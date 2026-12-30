import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.paths import DB_FILE, GATHERING_FILE, SEARCH_FILE
from core.telemetry import record_cooldown_friction, record_telemetry_event
from core.ui import EMOJI_FOREST, EMOJI_GATHER_AXE, EMOJI_HUB, EMOJI_STORAGE, normalize_zone_name
from models.player import Player
from services.agency import can_burn_cooldown, try_burn_cooldown
from services.purification import get_world_purification_bonuses


class Gathering(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="gather", description="Harvest raw base resources from the surrounding wild zone")
    async def gather_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)

        # Hard block inside Threads (no cooldown consumed)
        if isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message(
                "❌ **ACTION BLOCKED IN THREADS:** You cannot harvest resources inside a private or combat Thread! "
                "Return to the main wild zone channels (`#forest`, `#cave`). *(No cooldown consumed)*",
                ephemeral=True,
            )

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT hub_channel_id, expedition_active FROM worlds WHERE guild_id = ?",
                (guild_id_str,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    if str(interaction.channel_id) == str(row["hub_channel_id"]):
                        return await interaction.response.send_message(
                            f"❌ **SAFE ZONE:** You are inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB}. Nothing can be harvested here; resources lie in the wild zones.",
                            ephemeral=True,
                        )
                    if int(row["expedition_active"] or 0) == 1 and normalize_zone_name(interaction.channel.name) == "forest":
                        return await interaction.response.send_message(
                            f"⚠️ **EXPEDITION IN PROGRESS:** The {EMOJI_FOREST} `forest` {EMOJI_FOREST} zone is currently locked for a mass `/expedition`! Normal gathering is suspended.",
                            ephemeral=True,
                        )

        channel_name = normalize_zone_name(interaction.channel.name)
        gathering_db = load_json(GATHERING_FILE)
        item_to_gather = gathering_db.get(channel_name)

        if not item_to_gather:
            return await interaction.response.send_message(
                "❌ You look around, but there is nothing to mine or chop in this zone. *(No cooldown consumed)*",
                ephemeral=True,
            )

        bonuses = await get_world_purification_bonuses(guild_id_str)
        base_cd = int(get_config().get("gather_cooldown_sec", 3600))
        cooldown = max(60, base_cd - int(bonuses.get("gather_cooldown_reduction_sec", 0)))
        extra_chance = int(bonuses.get("gather_extra_amount_chance", 0))
        amount_gathered = 2 if (extra_chance > 0 and random.randint(1, 100) <= extra_chance) else 1
        now = time.time()

        refusal = None
        burned = False
        quest_msg = ""
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            last_used = float(getattr(player, "gather_last_used", 0) or 0)
            rem_sec = (last_used + cooldown) - now
            needs_burn = rem_sec > 0

            if needs_burn and not can_burn_cooldown(player, rem_sec):
                ready_ts = int(last_used + cooldown)
                record_cooldown_friction("gather", user_id, rem_sec)
                refusal = f"⏳ You are exhausted from your previous harvest. You can gather again <t:{ready_ts}:R>."
            else:
                success = player.add_item(item_to_gather, "[MATERIAL]", amount_gathered)
                if not success and amount_gathered > 1:
                    amount_gathered = 1
                    success = player.add_item(item_to_gather, "[MATERIAL]", 1)

                if not success:
                    refusal = (
                        f"❌ Your material bag is full (18/18 slots)! Use `/discard` or deposit items into {EMOJI_STORAGE} `/storage` inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB}."
                    )
                else:
                    if needs_burn:
                        burned = try_burn_cooldown(player, rem_sec, "gather")
                    player.gather_last_used = now
                    quest_msg = await player.progress_quest("gather", item_to_gather, amount_gathered)
                    await player.save()
                    record_telemetry_event("RESOURCE_FLOW", user_id, {"resource": item_to_gather, "amount": amount_gathered, "direction": "EARN", "source": "GATHER"})

        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        await player.pay_party_members()
        gather_emoji = EMOJI_GATHER_AXE if channel_name == "forest" else "🪓"
        bonus_tag = " *(World Purification Bonus!)*" if amount_gathered > 1 else ""
        burning_cue = " *(Burning...)*" if burned else ""
        await interaction.response.send_message(
            f"{gather_emoji} You successfully harvested **+{amount_gathered} {item_to_gather}** from the surroundings!{bonus_tag}{burning_cue}{quest_msg}",
            ephemeral=True,
        )

    @app_commands.command(name="search", description="Scavenge the area for loose materials and hidden finds")
    async def search_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)

        # Hard block inside Threads (no cooldown consumed)
        if isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message(
                "❌ **ACTION BLOCKED IN THREADS:** You cannot use `/search` inside a private or combat Thread! "
                "Return to the main wild zone channels (`#forest`, `#cave`). *(No cooldown consumed)*",
                ephemeral=True,
            )

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT hub_channel_id, expedition_active FROM worlds WHERE guild_id = ?",
                (guild_id_str,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    if str(interaction.channel_id) == str(row["hub_channel_id"]):
                        return await interaction.response.send_message(
                            f"❌ **SAFE ZONE:** The {EMOJI_HUB} **[HUB]** {EMOJI_HUB} has already been picked clean. Head into the wilds to scavenge materials.",
                            ephemeral=True,
                        )
                    if int(row["expedition_active"] or 0) == 1 and normalize_zone_name(interaction.channel.name) == "forest":
                        return await interaction.response.send_message(
                            f"⚠️ **EXPEDITION IN PROGRESS:** The {EMOJI_FOREST} `forest` {EMOJI_FOREST} zone is currently locked for a mass `/expedition`! Normal scavenging is suspended.",
                            ephemeral=True,
                        )

        channel_name = normalize_zone_name(interaction.channel.name)
        search_db = load_json(SEARCH_FILE)
        if channel_name not in search_db:
            return await interaction.response.send_message(
                "❌ You scan the surroundings, but this channel offers no searchable spots. "
                "Use `/search` in `#forest` or `#cave`! *(No cooldown consumed)*",
                ephemeral=True,
            )

        zone_data = search_db.get(channel_name, {})
        possible_drops = zone_data.get("drops", [])
        empty_msg = zone_data.get("empty_message", "You rummage around, finding nothing of interest.")

        # Do not consume cooldown if the zone has no configured searchable drops yet
        if not possible_drops:
            return await interaction.response.send_message(
                f"🔍 {empty_msg} *(No searchable resources in this zone yet — no cooldown consumed)*",
                ephemeral=True,
            )

        bonuses = await get_world_purification_bonuses(guild_id_str)
        base_cd = int(get_config().get("search_cooldown_sec", 1200))
        cooldown = max(60, base_cd - int(bonuses.get("search_cooldown_reduction_sec", 0)))
        chance_bonus = int(bonuses.get("search_chance_flat_bonus", 0))
        now = time.time()

        found_items: list[str] = []
        refusal = None
        burned = False

        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            last_used = float(getattr(player, "search_last_used", 0) or 0)
            rem_sec = (last_used + cooldown) - now

            if rem_sec > 0:
                burned = try_burn_cooldown(player, rem_sec, "search")
                if not burned:
                    ready_ts = int(last_used + cooldown)
                    record_cooldown_friction("search", user_id, rem_sec)
                    refusal = f"⏳ You are still recovering from your last search. Try again <t:{ready_ts}:R>."

            if not refusal:
                for drop in possible_drops:
                    chance = min(100, int(drop.get("chance", 0)) + chance_bonus)
                    roll = random.randint(1, 100)

                    if roll <= chance:
                        amount = random.randint(int(drop.get("min_amount", 1)), int(drop.get("max_amount", 1)))
                        item_name = drop.get("item")

                        if player.add_item(item_name, "[MATERIAL]", amount):
                            found_items.append(f"**+{amount} {item_name}**")
                            record_telemetry_event("RESOURCE_FLOW", user_id, {"resource": item_name, "amount": amount, "direction": "EARN", "source": "SEARCH"})

                player.search_last_used = now
                await player.save()

        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        burning_cue = " *(Burning...)*" if burned else ""
        if found_items:
            loot_text = "\n".join(found_items)
            await interaction.response.send_message(f"🔍 You thoroughly searched the area and found:{burning_cue}\n{loot_text}", ephemeral=True)
        else:
            await interaction.response.send_message(f"🔍 {empty_msg}{burning_cue}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Gathering(bot))
