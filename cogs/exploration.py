import io
import json
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock, lock_players
from core.paths import DB_FILE, DUNGEONS_FILE
from core.tasks import run_in_background
from core.telemetry import record_cooldown_friction, record_telemetry_event
from core.ui import EMOJI_FOREST, EMOJI_HEART, EMOJI_HUB, normalize_zone_name
from models.dungeon import DungeonInstance
from models.player import Player
from services.adventure_ui import (
    AdventureActionView,
    build_explore_cancelled_details,
    build_explore_party_copy,
    build_explore_solo_copy,
    build_explore_started_details,
    edit_adventure_interaction,
    render_adventure_narrator_card,
)
from services.agency import can_burn_cooldown, try_burn_cooldown
from services.down import check_player_can_act
from services.dungeon import DungeonAcceptView, DungeonChestView, DungeonRoomView
from services.exploration import _cleanup_exploration_thread, _hard_cutoff_watcher_by_id, _run_exploration_lifecycle, process_exploration
from services.purification import get_world_purification_bonuses
from services.ui_v2 import ACCENT_ALIVE, ACCENT_AMBER, ACCENT_DEAD, ACCENT_NEUTRAL, NARRATOR_CARD_FILENAME

logger = logging.getLogger(__name__)


async def get_explore_cooldown(guild_id: str) -> float:
    """Seconds between two explorations, reduced by the World's purification bonuses."""
    bonuses = await get_world_purification_bonuses(guild_id)
    return max(60, get_config()["explore_cooldown_sec"] - int(bonuses.get("explore_cooldown_reduction_sec", 0)))


def explore_refusal(
    player: Player,
    cooldown: float,
    guild: discord.Guild | None,
    now: float,
    *,
    allow_burn_preview: bool = False,
) -> str | None:
    """
    Explain why a player cannot explore now, or return None. Every participant is checked when the prompt opens
    or is joined, and again under their lock when the exploration starts.
    """
    if not player.is_alive:
        return f"❌ **{player.nickname}** cannot explore while `[DOWN]` or `[DEAD]`!"
    if player.active_explore_thread_id and guild:
        thread = guild.get_thread(int(player.active_explore_thread_id))
        if thread and not thread.archived:
            return f"❌ **{player.nickname}** already has an active Exploration or Dungeon running in <#{thread.id}>!"
    ready_at = player.explore_last_used + cooldown
    if now < ready_at:
        rem = ready_at - now
        if allow_burn_preview and can_burn_cooldown(player, rem):
            return None
        record_cooldown_friction("explore", player.user_id, rem)
        return f"⏳ **{player.nickname}** is still recovering from the last exploration and can explore again <t:{int(ready_at)}:R>."
    return None


class ExploreSoloView(AdventureActionView):
    def __init__(
        self,
        user_id: str,
        *,
        zone_name: str = "wild",
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_AMBER,
    ):
        self.user_id = str(user_id)
        self.zone_name = zone_name

        self.btn_accept = discord.ui.Button(label="[ACCEPT]", style=discord.ButtonStyle.success)
        self.btn_accept.callback = self._on_accept
        self.btn_cancel = discord.ui.Button(label="[CANCEL]", style=discord.ButtonStyle.danger)
        self.btn_cancel.callback = self._on_cancel

        super().__init__(
            filename,
            description=f"[EXPLORATION] {str(zone_name).upper()}",
            details_text=details_text or f"## [EXPLORATION] {str(zone_name).upper()}",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[[self.btn_accept, self.btn_cancel]],
            timeout=60,
        )

    async def _on_accept(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This exploration prompt is not yours!", ephemeral=True)

        if not await check_player_can_act(interaction, await Player.create(self.user_id)):
            return
        cooldown, now = await get_explore_cooldown(str(interaction.guild_id)), time.time()
        burned = False
        async with get_entity_lock(f"player_{self.user_id}"):
            player = await Player.create(self.user_id)
            refusal = explore_refusal(player, cooldown, interaction.guild, now, allow_burn_preview=True)
            if not refusal:
                rem = (player.explore_last_used + cooldown) - now
                if rem > 0:
                    burned = try_burn_cooldown(player, rem, "explore")
                    if not burned:
                        refusal = explore_refusal(player, cooldown, interaction.guild, now, allow_burn_preview=False)
            if not refusal:
                player.explore_last_used = now
                async with transaction() as db:
                    await player.save(db)
        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        zone = self.zone_name if self.zone_name != "wild" else getattr(interaction.channel, "name", "wild")
        self.update_details(
            build_explore_started_details(zone, mode="SOLO", burned=burned),
            accent_color=ACCENT_ALIVE,
            disable_buttons=True,
        )
        self.stop()
        run_in_background(
            process_exploration(interaction.client, interaction.channel, [self.user_id], interaction.channel.name),
            name=f"explore-{self.user_id}",
        )
        await edit_adventure_interaction(interaction, self)

    async def _on_cancel(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This exploration prompt is not yours!", ephemeral=True)

        zone = self.zone_name if self.zone_name != "wild" else getattr(interaction.channel, "name", "wild")
        self.update_details(
            build_explore_cancelled_details(zone, is_party=False),
            accent_color=ACCENT_DEAD,
            disable_buttons=True,
        )
        self.stop()
        record_telemetry_event(
            "EXPLORATION_END",
            self.user_id,
            {
                "outcome": "CANCELLED",
                "zone": normalize_zone_name(getattr(interaction.channel, "name", "") or "unknown"),
                "mode": "SOLO",
                "party_size": 1,
            },
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
        )
        await edit_adventure_interaction(interaction, self)


class ExplorePartyView(AdventureActionView):
    def __init__(
        self,
        leader_id: str,
        leader_name: str,
        party_id: str,
        *,
        zone_name: str = "wild",
        pings: str = "",
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
    ):
        self.leader_id = str(leader_id)
        self.leader_name = leader_name
        self.party_id = party_id
        self.zone_name = zone_name
        self.pings = pings
        self.joined_players = {str(leader_id): leader_name}

        self.btn_join = discord.ui.Button(label="[JOIN]", style=discord.ButtonStyle.primary)
        self.btn_join.callback = self._on_join
        self.btn_accept = discord.ui.Button(label="[START EXPLORATION]", style=discord.ButtonStyle.success)
        self.btn_accept.callback = self._on_accept
        self.btn_cancel = discord.ui.Button(label="[CANCEL]", style=discord.ButtonStyle.danger)
        self.btn_cancel.callback = self._on_cancel

        super().__init__(
            filename,
            description=f"[EXPLORATION] {str(zone_name).upper()}",
            details_text=details_text or f"## [EXPLORATION] {str(zone_name).upper()}",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[[self.btn_join, self.btn_accept, self.btn_cancel]],
            timeout=60,
        )

    def build_joined_list(self) -> str:
        return "\n".join(f"- {name}" for name in self.joined_players.values())

    async def _on_join(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        if user_id in self.joined_players:
            return await interaction.response.send_message("❌ You have already joined this exploration!", ephemeral=True)

        player = await Player.create(user_id)
        if not await check_player_can_act(interaction, player):
            return

        if getattr(player, "party_id", None) != self.party_id:
            return await interaction.response.send_message("❌ You do not belong to this [PARTY]!", ephemeral=True)

        cooldown = await get_explore_cooldown(str(interaction.guild_id))
        if refusal := explore_refusal(player, cooldown, interaction.guild, time.time(), allow_burn_preview=True):
            return await interaction.response.send_message(refusal, ephemeral=True)

        self.joined_players[user_id] = player.nickname
        zone = self.zone_name if self.zone_name != "wild" else getattr(interaction.channel, "name", "wild")
        _, details_text, _ = build_explore_party_copy(
            zone,
            self.leader_name,
            list(self.joined_players.values()),
            pings=self.pings,
        )
        self.update_details(details_text)
        await edit_adventure_interaction(interaction, self)

    async def _on_accept(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.leader_id:
            return await interaction.response.send_message("❌ Only the exploration host can launch it!", ephemeral=True)

        cooldown, now = await get_explore_cooldown(str(interaction.guild_id)), time.time()
        any_burned = False
        async with lock_players(*self.joined_players):
            players = [await Player.create(uid) for uid in self.joined_players]
            refusals = {
                p.user_id: explore_refusal(p, cooldown, interaction.guild, now, allow_burn_preview=True)
                for p in players
            }
            # Members who left the party or cannot explore any more stay behind; without the host nobody leaves
            explorers = [p for p in players if not refusals[p.user_id] and p.party_id == self.party_id]
            host_goes = any(p.user_id == self.leader_id for p in explorers)
            if host_goes:
                for p in explorers:
                    rem = (p.explore_last_used + cooldown) - now
                    if rem > 0 and try_burn_cooldown(p, rem, "explore"):
                        any_burned = True
                    p.explore_last_used = now
                async with transaction() as db:
                    for p in explorers:
                        await p.save(db)
        if not host_goes:
            refusal = refusals[self.leader_id] or "❌ You do not belong to this [PARTY] any more!"
            return await interaction.response.send_message(refusal, ephemeral=True)

        zone = self.zone_name if self.zone_name != "wild" else getattr(interaction.channel, "name", "wild")
        self.update_details(
            build_explore_started_details(zone, mode="PARTY", explorer_count=len(explorers), burned=any_burned),
            accent_color=ACCENT_ALIVE,
            disable_buttons=True,
        )
        self.stop()
        run_in_background(
            process_exploration(
                interaction.client,
                interaction.channel,
                [p.user_id for p in explorers],
                interaction.channel.name,
                party_id=self.party_id,
            ),
            name=f"explore-party-{self.party_id}",
        )
        await edit_adventure_interaction(interaction, self)

    async def _on_cancel(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.leader_id:
            return await interaction.response.send_message("❌ Only the exploration host can cancel it!", ephemeral=True)

        zone = self.zone_name if self.zone_name != "wild" else getattr(interaction.channel, "name", "wild")
        self.update_details(
            build_explore_cancelled_details(zone, is_party=True),
            accent_color=ACCENT_DEAD,
            disable_buttons=True,
        )
        self.stop()
        record_telemetry_event(
            "EXPLORATION_END",
            self.leader_id,
            {
                "outcome": "CANCELLED",
                "zone": normalize_zone_name(getattr(interaction.channel, "name", "") or "unknown"),
                "mode": "PARTY",
                "party_size": len(self.joined_players),
            },
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
        )
        await edit_adventure_interaction(interaction, self)


class Exploration(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._recovered_on_ready = False

    @commands.Cog.listener()
    async def on_ready(self):
        """Recover persistent Dungeon views and active /explore timers after a restart."""
        if self._recovered_on_ready:
            return
        self._recovered_on_ready = True

        now = time.time()
        dungeons_db = load_json(DUNGEONS_FILE)

        # 1. Re-register active Dungeon instances & expire stale ones
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT thread_id FROM dungeon_instances") as cur:
                    d_rows = await cur.fetchall()

            for r in d_rows:
                tid = str(r["thread_id"])
                inst = await DungeonInstance.create(tid)
                if not inst.is_registered:
                    continue
                if inst.expire_time > 0 and inst.expire_time <= now:
                    await _cleanup_exploration_thread(self.bot, tid)
                    continue

                room_data = (
                    dungeons_db.get(inst.dungeon_type, {})
                    .get("floors", {})
                    .get(str(inst.current_floor), {})
                    .get(inst.current_room_name, {})
                )
                room_type = room_data.get("room_type", "safe").lower()
                if room_type == "chest" and not inst.room_cleared:
                    self.bot.add_view(DungeonChestView(tid))
                elif room_data.get("choices") and (room_type == "safe" or inst.room_cleared):
                    self.bot.add_view(DungeonRoomView(tid, room_data["choices"]))

                if inst.expire_time > now:
                    run_in_background(_hard_cutoff_watcher_by_id(self.bot, tid, None, inst.expire_time - now), name=f"cutoff-{tid}")
        except Exception:
            logger.exception("Error recovering dungeon_instances on_ready")

        # 2. Resume or clean up active /explore threads
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT * FROM active_explorations") as cur:
                    e_rows = await cur.fetchall()

            for r in e_rows:
                tid = str(r["thread_id"])
                exp_ts = float(r["expire_time"] or 0.0)
                if exp_ts <= now:
                    await _cleanup_exploration_thread(self.bot, tid, party_id=r["party_id"])
                    continue

                try:
                    parts = [str(u) for u in json.loads(r["participants_json"] or "[]")]
                except Exception:
                    parts = []

                ev_triggered = bool(int(r["event_triggered"] or 0))
                if ev_triggered:
                    # Re-register DungeonAcceptView in case a Dungeon offer prompt was waiting for a click
                    self.bot.add_view(DungeonAcceptView(tid, r["zone"], allowed_players=parts, expire_time=exp_ts))

                run_in_background(
                    _run_exploration_lifecycle(
                        bot=self.bot,
                        thread_id=tid,
                        zone_name=r["zone"] or "forest",
                        party_id=r["party_id"],
                        players=parts,
                        event_time=float(r["event_time"] or now),
                        expire_time=exp_ts,
                        event_triggered=ev_triggered,
                    ),
                    name="exploration-lifecycle",
                )
        except Exception:
            logger.exception("Error recovering active_explorations on_ready")

    @app_commands.command(name="explore", description="Explore the current wild zone to find loot or Dungeons")
    async def explore_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)

        # Reject running /explore inside a thread before touching cooldowns
        if isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message(
                "❌ **INVALID ZONE:** You cannot start `/explore` inside a Thread! "
                "Run `/explore` directly in a main wild zone channel (`#forest` or `#cave`). *(No cooldown consumed)*",
                ephemeral=True,
            )

        player = await Player.create(user_id)
        if not await check_player_can_act(interaction, player):
            return

        # 1. Safe zone and active mass expedition guard
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT hub_channel_id, heart_channel_id, expedition_active FROM worlds WHERE guild_id = ?",
                (guild_id_str,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    current_channel = str(interaction.channel_id)
                    if current_channel == str(row["hub_channel_id"]):
                        return await interaction.response.send_message(
                            f"❌ **Nothing to explore here:** You are inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB}, a safe zone.",
                            ephemeral=True,
                        )
                    if current_channel == str(row["heart_channel_id"]):
                        return await interaction.response.send_message(
                            f"❌ **Nothing to explore here:** The {EMOJI_HEART} **[HEART]** {EMOJI_HEART} sanctuary is protected.",
                            ephemeral=True,
                        )
                    if int(row["expedition_active"] or 0) == 1 and normalize_zone_name(interaction.channel.name) == "forest":
                        return await interaction.response.send_message(
                            f"⚠️ **EXPEDITION IN PROGRESS:** {EMOJI_FOREST} `forest` {EMOJI_FOREST} is currently occupied by a mass `/expedition`!",
                            ephemeral=True,
                        )

        # 2. Already exploring, or still on cooldown (read-only preview: never burns in lobby)
        cooldown = await get_explore_cooldown(guild_id_str)
        if refusal := explore_refusal(player, cooldown, interaction.guild, time.time(), allow_burn_preview=True):
            return await interaction.response.send_message(refusal, ephemeral=True)

        party_id = getattr(player, "party_id", None)
        clean_zone = normalize_zone_name(interaction.channel.name)
        cfg = get_config()

        if not party_id:
            await interaction.response.defer()
            narrator_text, details_text, fallback_text = build_explore_solo_copy(clean_zone, cfg=cfg)
            card_bytes = await render_adventure_narrator_card(
                narrator_text,
                highlight_terms=(clean_zone.upper(),),
                max_seconds=8.0,
            )
            view = ExploreSoloView(
                user_id,
                zone_name=clean_zone,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
            )
            send_kwargs: dict = {"view": view}
            if card_bytes is not None:
                send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
            await interaction.followup.send(**send_kwargs)
        else:
            await interaction.response.defer()
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT user_id, nickname FROM players WHERE party_id = ? AND status != 'DEAD'",
                    (party_id,),
                ) as cursor:
                    members = await cursor.fetchall()

            pings = " ".join(f"<@{m['user_id']}>" for m in members if m["user_id"] != user_id)
            narrator_text, details_text, fallback_text = build_explore_party_copy(
                clean_zone,
                player.nickname,
                [player.nickname],
                pings=pings,
                cfg=cfg,
            )
            card_bytes = await render_adventure_narrator_card(
                narrator_text,
                highlight_terms=(player.nickname, clean_zone.upper()),
                max_seconds=8.0,
            )
            view = ExplorePartyView(
                leader_id=user_id,
                leader_name=player.nickname,
                party_id=party_id,
                zone_name=clean_zone,
                pings=pings,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
            )
            send_kwargs = {"view": view}
            if card_bytes is not None:
                send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
            await interaction.followup.send(**send_kwargs)


async def setup(bot: commands.Bot):
    await bot.add_cog(Exploration(bot))
