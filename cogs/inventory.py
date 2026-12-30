import discord
from discord import app_commands
from discord.ext import commands

from core.config import load_json
from core.locks import get_entity_lock
from core.paths import ITEMS_FILE
from core.ui import EMOJI_ESSENCE, EMOJI_HP
from models.player import Player
from services.inventory_ui import (
    send_inventory_card,
    send_item_info_card,
    send_storage_card,
    verify_storage_access,
)

_verify_storage_access = verify_storage_access


class Inventory(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="inventory", description="Open your interactive inventory and equipment panel")
    async def inventory_slash(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet! Use `/initialize` first.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        items_db = load_json(ITEMS_FILE)
        await send_inventory_card(interaction, player, items_db, tab="INVENTORY")

    @app_commands.command(name="storage", description="Open your personal [STORAGE] vault in the HUB (Requires [STORAGE])")
    async def storage_slash(self, interaction: discord.Interaction):
        ok, err_msg = await _verify_storage_access(interaction)
        if not ok:
            return await interaction.response.send_message(err_msg, ephemeral=True)

        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet! Use `/initialize` first.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        items_db = load_json(ITEMS_FILE)
        await send_storage_card(interaction, player, items_db, tab="STANDARD")

    @app_commands.command(name="equip", description="[EQUIP] a Weapon or Armor piece from your inventory")
    @app_commands.describe(item="The name of the item to equip")
    async def equip_slash(self, interaction: discord.Interaction, item: str):
        user_id = str(interaction.user.id)
        items_db = load_json(ITEMS_FILE)

        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)

            if not getattr(player, "is_registered", False):
                return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)

            if item not in player.inventory:
                return await interaction.response.send_message(f"❌ You do not have **'{item}'** in your inventory!", ephemeral=True)

            item_info = items_db.get(item, {})
            item_type = item_info.get("type", "")
            item_slot = item_info.get("slot", "")

            if item_type not in ("[WEAPON]", "[ARMOR]") or not item_slot:
                return await interaction.response.send_message(f"❌ **'{item}'** does not have a valid equipment slot!", ephemeral=True)

            # Remove the new item first to free its slot before returning the old equipped item
            player.remove_item(item, 1)

            old_item = player.equipped.get(item_slot)
            if old_item:
                old_type = items_db.get(old_item, {}).get("type", "[UNKNOWN]")
                if not player.add_item(old_item, old_type, 1):
                    player.add_item(item, item_type, 1)
                    return await interaction.response.send_message("❌ Insufficient inventory space to swap equipment!", ephemeral=True)

            player.equipped[item_slot] = item
            await player.save()

        await interaction.response.send_message(f"⚔️ Successfully equipped **{item}** in slot `{item_slot}`!", ephemeral=True)

    @equip_slash.autocomplete("item")
    async def equip_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return []
        items_db = load_json(ITEMS_FILE)

        return [
            app_commands.Choice(name=name, value=name)
            for name in player.inventory.keys()
            if current.lower() in name.lower() and items_db.get(name, {}).get("type") in ("[WEAPON]", "[ARMOR]")
        ][:25]

    @app_commands.command(name="discard", description="Permanently discard items or materials from your inventory")
    @app_commands.describe(item="The item or material to discard", amount="Quantity to discard (Default: 1)")
    async def discard_slash(self, interaction: discord.Interaction, item: str, amount: int = 1):
        if amount < 1:
            return await interaction.response.send_message("❌ Discard quantity must be at least 1!", ephemeral=True)

        items_db = load_json(ITEMS_FILE)
        item_type = items_db.get(item, {}).get("type", "")
        if item_type == "[ESSENCES]" or item == "[ESSENCE]":
            return await interaction.response.send_message(f"❌ You cannot discard your {EMOJI_ESSENCE} **[ESSENCE]**!", ephemeral=True)

        user_id = str(interaction.user.id)
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            owned = player.inventory.get(item, 0)
            if owned < amount:
                return await interaction.response.send_message(
                    f"❌ You do not have `{amount}x {item}` in your inventory (Owned: `{owned}`)!",
                    ephemeral=True,
                )

            player.remove_item(item, amount)
            await player.save()

        await interaction.response.send_message(f"🗑️ Permanently discarded **-{amount}x {item}** from your inventory.", ephemeral=True)

    @discard_slash.autocomplete("item")
    async def discard_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return []
        items_db = load_json(ITEMS_FILE)

        return [
            app_commands.Choice(name=f"{name} (x{qty})"[:100], value=name)
            for name, qty in player.inventory.items()
            if qty > 0 and name != "[ESSENCE]" and items_db.get(name, {}).get("type") != "[ESSENCES]" and current.lower() in name.lower()
        ][:25]

    @app_commands.command(name="use", description="[USE] a consumable item from your inventory")
    @app_commands.describe(item="The name of the consumable item to use")
    async def use_slash(self, interaction: discord.Interaction, item: str):
        user_id = str(interaction.user.id)
        items_db = load_json(ITEMS_FILE)

        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)

            if not getattr(player, "is_registered", False):
                return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)

            if item not in player.inventory:
                return await interaction.response.send_message(f"❌ You do not have **'{item}'** in your inventory!", ephemeral=True)

            item_info = items_db.get(item, {})
            if item_info.get("type") != "[CONSUMABLE]":
                return await interaction.response.send_message("❌ You can only consume `[CONSUMABLE]` items!", ephemeral=True)

            effect = item_info.get("stats", {}).get("EFFECT", "")
            heal_amount = int(effect.split()[0].replace("+", "")) if "+" in effect and "HP" in effect else 0

            if heal_amount > 0:
                player.heal(heal_amount)
                effect_msg = f"{EMOJI_HP} You used {item} and restored **{heal_amount} HP**! (Current health: {player.hp_current}/{player.hp_max})"
            else:
                effect_msg = f"✨ You used {item} successfully."

            player.remove_item(item, 1)
            await player.save()

        await interaction.response.send_message(f"🧪 **Item Consumed:**\n{effect_msg}", ephemeral=True)

    @use_slash.autocomplete("item")
    async def use_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return []
        items_db = load_json(ITEMS_FILE)

        return [
            app_commands.Choice(name=name, value=name)
            for name in player.inventory.keys()
            if current.lower() in name.lower() and items_db.get(name, {}).get("type") == "[CONSUMABLE]"
        ][:25]

    @app_commands.command(name="info", description="Inspect details of an item you own")
    @app_commands.describe(item="The name of the item to inspect")
    async def info_slash(self, interaction: discord.Interaction, item: str):
        player = await Player.create(str(interaction.user.id))

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)

        if item not in player.inventory and item not in player.equipped.values() and item not in player.storage:
            return await interaction.response.send_message(f"❌ You do not own **'{item}'**!", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        items_db = load_json(ITEMS_FILE)
        await send_item_info_card(interaction, player, item, items_db)

    @info_slash.autocomplete("item")
    async def info_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return []

        all_items = list(player.inventory.keys()) + list(player.storage.keys()) + [v for v in player.equipped.values() if v]
        return [app_commands.Choice(name=name, value=name) for name in set(all_items) if current.lower() in name.lower()][:25]


async def setup(bot: commands.Bot):
    await bot.add_cog(Inventory(bot))
