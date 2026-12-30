"""Duels between the pets of two players."""
import asyncio
import logging
import random

import discord

from core.config import get_config
from core.database import transaction
from core.locks import get_entity_lock, lock_players
from core.logs import log_ignored
from core.telemetry import record_telemetry_event
from core.ui import EMOJI_ESSENCE, get_uncanny_footer, render_bar
from models.pet import PlayerPet
from models.player import Player
from services.down import check_player_can_act

logger = logging.getLogger(__name__)

# ==============================================================================
# SOLEMN [CHALLENGER] DUEL PROTOCOL (/pet_duel)
# ==============================================================================


class PetDuelChallengeView(discord.ui.View):
    """Handles acceptance or decline of the Solemn Duel Protocol within 120 seconds."""
    def __init__(self, challenger1_id: str, challenger2_id: str, essence_wager: int, guild_id: str):
        timeout_sec = get_config().get("pet_duel_timeout_sec", 120)
        super().__init__(timeout=timeout_sec)
        self.challenger1_id = str(challenger1_id)
        self.challenger2_id = str(challenger2_id)
        self.essence_wager = int(essence_wager)
        self.guild_id = str(guild_id)
        self.accepted = False
        self.message: discord.Message | None = None

    async def on_timeout(self):
        if self.accepted:
            return
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                embed = self.message.embeds[0]
                embed.title = "⌛ [DUEL ENGAGEMENT PROTOCOL // EXPIRED]"
                embed.description += "\n\n❌ **TIMED OUT (120s):** `[CHALLENGER-2]` did not respond in time. No `[ESSENCE]` was deducted."
                embed.color = 0x2A2B2E
                await self.message.edit(embed=embed, view=self)
            except Exception:
                log_ignored(logger, "on_timeout")

    @discord.ui.button(label="[Accept Duel]", style=discord.ButtonStyle.danger, emoji="⚔️")
    async def btn_accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) != self.challenger2_id:
            return await interaction.response.send_message("❌ Only the designated `[CHALLENGER-2]` can accept this protocol!", ephemeral=True)

        if not await check_player_can_act(interaction):
            return

        error = None
        async with lock_players(self.challenger1_id, self.challenger2_id):
            p1 = await Player.create(self.challenger1_id)
            p2 = await Player.create(self.challenger2_id)
            pet1 = await PlayerPet.get_active_pet(self.challenger1_id)
            pet2 = await PlayerPet.get_active_pet(self.challenger2_id)

            if self.accepted:
                error = "❌ This challenge has already been answered!"
            elif not p1.is_alive or not p2.is_alive:
                error = "❌ One of the `[CHALLENGER]` participants is not alive (`[DOWN]` or `[DEAD]`)."
            elif not pet1 or not pet2:
                error = "❌ Both `[CHALLENGER]` players must have an active Pet in their Sanctuary!"
            elif p1.inventory.get("[ESSENCE]", 0) < self.essence_wager:
                error = f"❌ `[CHALLENGER-1]` no longer has the agreed `{self.essence_wager} [ESSENCE]`!"
            elif p2.inventory.get("[ESSENCE]", 0) < self.essence_wager:
                error = f"❌ You do not have `{self.essence_wager} [ESSENCE]` to accept!"
            else:
                self.accepted = True
            if not error and self.essence_wager > 0:
                p1.remove_item("[ESSENCE]", self.essence_wager)
                p2.remove_item("[ESSENCE]", self.essence_wager)
                async with transaction() as db:
                    await p1.save(db)
                    await p2.save(db)

        if error:
            return await interaction.response.send_message(error, ephemeral=True)

        for child in self.children:
            child.disabled = True

        # The wagers are already taken: fight the duel even if Discord refuses the answer
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            log_ignored(logger, "btn_accept")
        await run_pet_duel_simulation(interaction.message, p1, p2, pet1, pet2, self.essence_wager)

    @discord.ui.button(label="[Decline]", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def btn_decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = str(interaction.user.id)
        if uid not in (self.challenger1_id, self.challenger2_id):
            return await interaction.response.send_message("❌ You are not involved in this protocol!", ephemeral=True)
        if self.accepted:
            return await interaction.response.send_message("❌ This challenge has already been answered!", ephemeral=True)

        self.accepted = True
        for child in self.children:
            child.disabled = True

        role_label = "[CHALLENGER-1]" if uid == self.challenger1_id else "[CHALLENGER-2]"
        embed = interaction.message.embeds[0]
        embed.title = "🚫 [DUEL ENGAGEMENT PROTOCOL // CANCELLED]"
        embed.description += f"\n\n🛑 `{role_label}` <@{uid}> declined/revoked the challenge. No wager deducted."
        embed.color = 0xE74C3C
        await interaction.response.edit_message(embed=embed, view=self)


async def run_pet_duel_simulation(
    message: discord.Message,
    p1: Player,
    p2: Player,
    pet1: PlayerPet,
    pet2: PlayerPet,
    wager: int,
):
    """Run an automated turn-based duel between two [CHALLENGER] Pets, live-editing the embed."""
    info1 = pet1.get_static_info()
    info2 = pet2.get_static_info()
    st1 = pet1.get_effective_stats()
    st2 = pet2.get_effective_stats()

    hp1, max1 = float(st1["hp"]), float(st1["hp"])
    hp2, max2 = float(st2["hp"]), float(st2["hp"])

    # Initiative based on ticker interval (lower ticker acts faster)
    cd1 = float(st1["ticker"])
    cd2 = float(st2["ticker"])
    next1 = cd1
    next2 = cd2

    combat_log = ["⚡ **PROTOCOL ENGAGED:** Both Pets enter the resonance arena!"]
    turn = 0

    def render_duel_embed(finished: bool = False, winner_label: str | None = None) -> discord.Embed:
        b1 = render_bar(hp1, max1, 12)
        b2 = render_bar(hp2, max2, 12)
        log_text = "\n".join(combat_log[-6:])
        title = "🏆 [DUEL PROTOCOL // FINAL OUTCOME]" if finished else "⚔️ [DUEL PROTOCOL // CLASH IN PROGRESS]"
        color = 0xF1C40F if finished else 0x9B59B6

        desc = (
            f"**Total Pot:** `{wager * 2} [ESSENCE]` *(Wager: {wager} each)*\n\n"
            f"🔹 **`[CHALLENGER-1]` {p1.nickname}** — {info1.get('emoji', '🐾')} **{info1.get('name', pet1.pet_id)}** `[Lv.{pet1.level}]`\n"
            f"❤️ {b1} `{round(hp1, 1)} / {max1} HP` *(ATK: {st1['atk']} • DEF: {st1['def']}% • Ticker: {st1['ticker']}s)*\n\n"
            f"🔸 **`[CHALLENGER-2]` {p2.nickname}** — {info2.get('emoji', '🐾')} **{info2.get('name', pet2.pet_id)}** `[Lv.{pet2.level}]`\n"
            f"❤️ {b2} `{round(hp2, 1)} / {max2} HP` *(ATK: {st2['atk']} • DEF: {st2['def']}% • Ticker: {st2['ticker']}s)*\n\n"
            f"```text\n{log_text}\n```"
        )
        if finished and winner_label:
            desc += f"\n{winner_label}"
        emb = discord.Embed(title=title, description=desc, color=color)
        emb.set_footer(text=get_uncanny_footer("SOLEMN CHALLENGER DUEL PROTOCOL"))
        return emb

    try:
        await message.edit(embed=render_duel_embed(False), view=None)
    except Exception:
        log_ignored(logger, "run_pet_duel_simulation")

    while hp1 > 0 and hp2 > 0 and turn < 40:
        turn += 1
        await asyncio.sleep(2.4)

        # Resolve 2 exchanges per visual update so duels last ~12-18s without rate-limit spam
        for _ in range(2):
            if hp1 <= 0 or hp2 <= 0:
                break
            escalation = 1.0 + max(0, turn - 6) * 0.15
            if next1 <= next2:
                next2 -= next1
                next1 = cd1
                raw_dmg = st1["atk"] * escalation * random.uniform(0.92, 1.12)
                dmg = max(1.0, round(raw_dmg * ((100.0 - st2["def"]) / 100.0), 1))
                hp2 = max(0.0, round(hp2 - dmg, 1))
                verb = random.choice(info1.get("combat_verbs", ["strikes"]))
                combat_log.append(f"[CHALLENGER-1] {info1.get('name')} {verb} (-{dmg} HP)!")
            else:
                next1 -= next2
                next2 = cd2
                raw_dmg = st2["atk"] * escalation * random.uniform(0.92, 1.12)
                dmg = max(1.0, round(raw_dmg * ((100.0 - st1["def"]) / 100.0), 1))
                hp1 = max(0.0, round(hp1 - dmg, 1))
                verb = random.choice(info2.get("combat_verbs", ["strikes"]))
                combat_log.append(f"[CHALLENGER-2] {info2.get('name')} {verb} (-{dmg} HP)!")

        if hp1 > 0 and hp2 > 0:
            try:
                await message.edit(embed=render_duel_embed(False))
            except Exception:
                log_ignored(logger, "run_pet_duel_simulation")

    if hp1 >= hp2:
        winner_player, winner_role = p1, "[CHALLENGER-1]"
        winner_pet_name = info1.get("name", pet1.pet_id)
    else:
        winner_player, winner_role = p2, "[CHALLENGER-2]"
        winner_pet_name = info2.get("name", pet2.pet_id)

    pot = wager * 2
    if pot > 0:
        async with get_entity_lock(f"player_{winner_player.user_id}"):
            fresh_winner = await Player.create(winner_player.user_id)
            fresh_winner.add_item("[ESSENCE]", "[ESSENCES]", pot)
            await fresh_winner.save()
        reward_str = (
            f"🏅 **OFFICIAL WINNER:** `{winner_role}` **{winner_player.nickname}** with **{winner_pet_name}**!\n"
            f"{EMOJI_ESSENCE} **Pot Credited:** `+{pot} [ESSENCE]`!"
        )
    else:
        reward_str = (
            f"🏅 **OFFICIAL WINNER:** `{winner_role}` **{winner_player.nickname}** with **{winner_pet_name}**! "
            "*(Honor Duel — zero wager)*"
        )

    combat_log.append(f"🏆 VICTORY RECORDED FOR {winner_role} ({winner_player.nickname})!")
    loser_player = p2 if winner_player is p1 else p1
    duel_guild_id = (
        winner_player.home_guild_id
        or p1.home_guild_id
        or (str(message.guild.id) if getattr(message, "guild", None) else None)
    )
    record_telemetry_event(
        "PET_DUEL_END",
        winner_player.user_id,
        {
            "winner_id": str(winner_player.user_id),
            "loser_id": str(loser_player.user_id),
            "winner_pet": str(pet1.pet_id if winner_player is p1 else pet2.pet_id),
            "loser_pet": str(pet2.pet_id if winner_player is p1 else pet1.pet_id),
            "wager": int(wager),
            "pot": int(pot),
            "turns": int(turn),
            "is_honor_duel": wager == 0,
        },
        guild_id=duel_guild_id,
    )
    try:
        await message.edit(embed=render_duel_embed(True, reward_str))
    except Exception:
        log_ignored(logger, "run_pet_duel_simulation")
