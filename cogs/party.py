import io
import logging
import uuid

import discord
from discord import app_commands
from discord.ext import commands

from core.config import load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.paths import DB_FILE, ITEMS_FILE
from core.ui import clean_name
from core.ui_render import run_render_job
from models.player import Player, remove_from_party
from services.down import check_player_can_act
from services.social_ui import (
    PARTY_CARD_FILENAME,
    build_party_created_view,
    build_party_view,
    collect_party_data,
    is_player_blocked,
    render_party_card,
)
from services.social_ui import PartyInviteView as PartyInviteView

logger = logging.getLogger(__name__)


class PartyNameModal(discord.ui.Modal, title="Create Your [PARTY]"):
    party_name = discord.ui.TextInput(
        label="[PARTY] Name",
        placeholder="Enter a memorable name...",
        min_length=1,
        max_length=32,
    )

    async def on_submit(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)
        new_name, problem = clean_name(self.party_name.value)
        if problem:
            return await interaction.response.send_message(f"❌ You cannot use this name. {problem}", ephemeral=True)

        blocked_player = None
        already_in_party = False
        name_taken = None
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            if is_player_blocked(player, interaction.guild_id):
                blocked_player = player
            elif player.party_id:
                already_in_party = True
            else:
                if interaction.guild_id and not player.home_guild_id:
                    player.home_guild_id = guild_id_str
                async with transaction() as db:
                    async with db.execute("SELECT party_id FROM parties WHERE party_name = ? COLLATE NOCASE", (new_name,)) as cursor:
                        name_taken = await cursor.fetchone()
                    if not name_taken:
                        new_id = str(uuid.uuid4())
                        await db.execute(
                            "INSERT INTO parties (party_id, party_name, leader_id, guild_id) VALUES (?, ?, ?, ?)",
                            (new_id, new_name, user_id, guild_id_str),
                        )
                        player.party_id = new_id
                        await player.save(db)

        if blocked_player is not None:
            await check_player_can_act(interaction, blocked_player)
            return

        if already_in_party:
            return await interaction.response.send_message(
                "❌ You already belong to a `[PARTY]`! Use `/party_leave` first.",
                ephemeral=True,
            )

        if name_taken:
            return await interaction.response.send_message(
                f"❌ A `[PARTY]` named **'{new_name}'** already exists. Choose another name.",
                ephemeral=True,
            )

        await interaction.response.send_message(
            view=build_party_created_view(new_name, leader_nickname=player.nickname)
        )


class Party(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="party", description="Create a new [PARTY] or inspect your current roster")
    async def party_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        player = await Player.create(user_id)

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You must register with `/initialize` before using parties.", ephemeral=True)

        party_id = getattr(player, "party_id", None)

        if not party_id:
            await interaction.response.send_modal(PartyNameModal())
            return

        await interaction.response.defer()
        items_db = load_json(ITEMS_FILE)
        party_data = await collect_party_data(party_id, items_db=items_db)

        if not party_data:
            async with get_entity_lock(f"player_{user_id}"):
                fresh = await Player.create(user_id)
                if fresh.party_id == party_id:
                    fresh.party_id = None
                    await fresh.save()
            return await interaction.followup.send("❌ Your `[PARTY]` no longer exists.", ephemeral=True)

        try:
            card_bytes = await run_render_job(render_party_card, party_data, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering [PARTY] card for %s", party_id)
            card_bytes = None

        view = build_party_view(party_data, card_bytes)
        send_kwargs: dict = {"view": view}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=PARTY_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)

    @app_commands.command(name="party_invite", description="Invite a player to join your [PARTY]")
    @app_commands.describe(player="The player to invite")
    async def party_invite_slash(self, interaction: discord.Interaction, player: str):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)
        inviter = await Player.create(user_id)

        if not getattr(inviter, "is_registered", False):
            return await interaction.response.send_message("❌ You must register with `/initialize`.", ephemeral=True)

        party_id = getattr(inviter, "party_id", None)
        if not party_id:
            return await interaction.response.send_message(
                "❌ You must belong to a `[PARTY]` to invite others! Use `/party` to form one.",
                ephemeral=True,
            )

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT count(*) FROM players WHERE party_id = ?", (inviter.party_id,)) as cursor:
                count = (await cursor.fetchone())[0]
                if count >= 5:
                    return await interaction.response.send_message("❌ Your party has already reached the maximum of 5 members!", ephemeral=True)

            async with db.execute(
                "SELECT user_id, party_id FROM players WHERE nickname = ? COLLATE NOCASE AND (home_guild_id = ? OR home_guild_id IS NULL) AND status != 'DEAD'",
                (player, guild_id_str),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    target_id = row["user_id"]
                    target_party = row["party_id"]
                else:
                    return await interaction.response.send_message(f"❌ Player **{player}** was not found in this World.", ephemeral=True)

            if target_id == user_id:
                return await interaction.response.send_message("❌ You cannot invite yourself!", ephemeral=True)

            if target_party == party_id:
                return await interaction.response.send_message(f"❌ **{player}** is already in your `[PARTY]`!", ephemeral=True)

            async with db.execute("SELECT party_name FROM parties WHERE party_id = ?", (party_id,)) as cursor:
                p_row = await cursor.fetchone()
                party_name = p_row["party_name"] if p_row else "Unknown"

        view = PartyInviteView(user_id, target_id, party_id, party_name, inviter_name=inviter.nickname)
        await interaction.response.send_message(view=view)

    @party_invite_slash.autocomplete("player")
    async def party_invite_autocomplete(self, interaction: discord.Interaction, current: str):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)
        options = []
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT nickname FROM players WHERE user_id != ? AND status != 'DEAD' AND (home_guild_id = ? OR home_guild_id IS NULL)",
                (user_id, guild_id_str),
            ) as cursor:
                rows = await cursor.fetchall()
                for r in rows:
                    nick = r["nickname"]
                    if nick and current.lower() in nick.lower():
                        options.append(app_commands.Choice(name=f"👤 {nick}", value=nick))
        return options[:25]

    @app_commands.command(name="party_leave", description="Leave your current [PARTY]")
    async def party_leave_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)

            if not getattr(player, "is_registered", False):
                return await interaction.response.send_message("❌ You must register with `/initialize`.", ephemeral=True)

            party_id = getattr(player, "party_id", None)
            if not party_id:
                return await interaction.response.send_message("❌ You are not in a party!", ephemeral=True)

            player.party_id = None
            async with transaction() as db:
                async with db.execute("SELECT party_name FROM parties WHERE party_id = ?", (party_id,)) as cursor:
                    p_row = await cursor.fetchone()
                party_name = p_row["party_name"] if p_row else "Unknown"
                await player.save(db)
                new_leader = await remove_from_party(db, user_id, party_id)
                async with db.execute("SELECT 1 FROM parties WHERE party_id = ?", (party_id,)) as cursor:
                    still_exists = await cursor.fetchone()

        if not still_exists:
            msg = f"👋 You left the `[PARTY]`. Since you were the last remaining member, **{party_name}** has been disbanded."
        elif new_leader:
            msg = f"👋 You left the `[PARTY]` **{party_name}**. Leadership passed to **{new_leader}**."
        else:
            msg = f"👋 You left the `[PARTY]` **{party_name}**."
        await interaction.response.send_message(msg)


async def setup(bot: commands.Bot):
    await bot.add_cog(Party(bot))
