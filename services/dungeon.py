"""Dungeon rooms, chests and invitations."""
import asyncio
import json
import logging
import random
import time

import discord
from discord.ext import commands

from core.config import load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, DUNGEONS_FILE, ENEMIES_FILE, ITEMS_FILE
from core.telemetry import record_telemetry_event
from core.ui_render import fmt_num
from models.dungeon import DungeonInstance
from models.enemy import Enemy
from models.player import Player
from services.adventure_ui import (
    ACCENT_DUNGEON_CHEST,
    ACCENT_DUNGEON_SAFE,
    AdventureActionView,
    build_dungeon_bypassed_details,
    build_dungeon_chest_loot_copy,
    build_dungeon_entered_details,
    build_dungeon_room_cleared_copy,
    build_dungeon_room_copy,
    build_dungeon_wip_v2,
    edit_adventure_interaction,
    edit_adventure_message_safe,
    render_adventure_narrator_card,
    send_hybrid_narrator_message,
)
from services.combat import send_enemy_battle_card
from services.down import check_player_can_act
from services.spawning import roll_enemy_rarity_and_stats
from services.ui_v2 import ACCENT_ALIVE, ACCENT_DEAD, ACCENT_DOWN, NARRATOR_CARD_FILENAME, HybridNarratorView

logger = logging.getLogger(__name__)

# ==============================================================================
# DUNGEON CRAWLER UI ENGINE (safe, combat, chest, mini-boss, exit)
# ==============================================================================


class DungeonRoomView(AdventureActionView):
    """Persistent navigation buttons for a Dungeon room built from dungeons.json."""

    def __init__(
        self,
        thread_id: str,
        choices: list[dict],
        *,
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_DUNGEON_SAFE,
    ):
        self.thread_id = str(thread_id)
        self.choices = choices or []

        buttons: list[discord.ui.Button] = []
        for choice in self.choices:
            next_room = str(choice["next_room"])
            btn = discord.ui.Button(
                label=str(choice["label"])[:80],
                style=discord.ButtonStyle.secondary,
                custom_id=f"dchoice:{self.thread_id}:{next_room}"[:100],
            )
            btn.callback = self.make_choice_callback(next_room)
            buttons.append(btn)

        rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)] if buttons else None
        super().__init__(
            filename,
            description="[DUNGEON]",
            details_text=details_text or "## [DUNGEON]\nSelect your next route.",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=rows,
            timeout=None,
        )

    def _is_open_room(self, instance: DungeonInstance) -> bool:
        """Whether these doors belong to the room the group is in now, and can be used."""
        floors = load_json(DUNGEONS_FILE).get(instance.dungeon_type, {}).get("floors", {})
        room = floors.get(str(instance.current_floor), {}).get(instance.current_room_name, {})
        same_doors = [c["next_room"] for c in room.get("choices", [])] == [c["next_room"] for c in self.choices]
        return same_doors and (instance.room_cleared or room.get("room_type", "safe").lower() == "safe")

    def make_choice_callback(self, next_room_name: str):
        async def callback(interaction: discord.Interaction):
            user_id = str(interaction.user.id)
            player = await Player.create(user_id)
            if not await check_player_can_act(interaction, player):
                return

            async with get_entity_lock(f"dungeon_{self.thread_id}"):
                instance = await DungeonInstance.create(self.thread_id)
                refusal = None
                if not instance.is_registered:
                    refusal = "❌ This Dungeon instance has ended!"
                elif user_id not in instance.allowed_players:
                    refusal = "❌ You are not part of this expedition!"
                elif not self._is_open_room(instance):
                    refusal = "❌ Your group has already left this room!"
                else:
                    instance.move_to_room(next_room_name)
                    await instance.save()

            if refusal:
                return await interaction.response.send_message(refusal, ephemeral=True)

            for child in self.children:
                child.disabled = True
            self.stop()
            try:
                await edit_adventure_interaction(interaction, self)
            except Exception:
                log_ignored(logger, "make_choice_callback")
            await process_dungeon_room(interaction.client, interaction.channel, instance.allowed_players, instance)

        return callback


class DungeonChestView(AdventureActionView):
    """Persistent button view handling a 'chest' room in a Dungeon."""

    def __init__(
        self,
        thread_id: str,
        *,
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_DUNGEON_CHEST,
    ):
        self.thread_id = str(thread_id)

        self.btn_open = discord.ui.Button(
            label="[OPEN CHEST]",
            style=discord.ButtonStyle.success,
            custom_id=f"dchest:{self.thread_id}"[:100],
        )
        self.btn_open.callback = self.btn_open_chest

        super().__init__(
            filename,
            description="[DUNGEON] CHEST",
            details_text=details_text or "## [DUNGEON] CHEST",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[[self.btn_open]],
            timeout=None,
        )

    async def btn_open_chest(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        opener = await Player.create(user_id)
        if not await check_player_can_act(interaction, opener):
            return

        await interaction.response.defer()

        refusal: str | None = None
        already_cleared = False
        report_lines: list[str] = []
        room_data: dict = {}
        async with get_entity_lock(f"dungeon_{self.thread_id}"):
            fresh_inst = await DungeonInstance.create(self.thread_id)
            if not fresh_inst.is_registered:
                refusal = "❌ This Dungeon instance has ended!"
            elif user_id not in fresh_inst.allowed_players:
                refusal = "❌ You are not part of this expedition!"
            elif fresh_inst.room_cleared:
                already_cleared = True
            else:
                dungeons_db = load_json(DUNGEONS_FILE)
                room_data = (
                    dungeons_db.get(fresh_inst.dungeon_type, {})
                    .get("floors", {})
                    .get(str(fresh_inst.current_floor), {})
                    .get(fresh_inst.current_room_name, {})
                )

                items_db = load_json(ITEMS_FILE)
                chest_cfg = room_data.get("chest_loot", {})
                ess_min = int(chest_cfg.get("essence_min", 5))
                ess_max = int(chest_cfg.get("essence_max", 15))
                drops_cfg = chest_cfg.get("drops", [])

                fresh_inst.room_cleared = 1
                await fresh_inst.save()

                for uid in fresh_inst.allowed_players:
                    async with get_entity_lock(f"player_{uid}"):
                        p = await Player.create(uid)
                        if not p.is_registered or not p.is_alive:
                            continue

                        player_loot = []
                        ess_gain = random.randint(ess_min, max(ess_min, ess_max))
                        if ess_gain > 0:
                            p.add_item("[ESSENCE]", "[ESSENCES]", ess_gain)
                            player_loot.append(f"+{ess_gain} [ESSENCE]")

                        for d in drops_cfg:
                            if random.randint(1, 100) <= d.get("chance", 0):
                                item_name = d["item"]
                                qty = random.randint(d.get("min_amount", 1), d.get("max_amount", 1))
                                item_type = items_db.get(item_name, {}).get("type", "[MATERIAL]")
                                if p.add_item(item_name, item_type, qty):
                                    player_loot.append(f"+{qty}x {item_name}")
                                else:
                                    player_loot.append(f"{item_name} (Inventory Full)")

                        await p.save()
                        loot_str = ", ".join(player_loot) if player_loot else "No items"
                        report_lines.append(f"- **{p.nickname}**: {loot_str}")

        if refusal:
            return await interaction.followup.send(refusal, ephemeral=True)

        if already_cleared:
            self.btn_open.disabled = True
            self.stop()
            try:
                await edit_adventure_message_safe(interaction.message, self, channel=interaction.channel)
            except Exception:
                log_ignored(logger, "btn_open_chest")
            return

        self.btn_open.disabled = True
        self.btn_open.label = "[CHEST OPENED]"
        self.btn_open.style = discord.ButtonStyle.secondary
        self.stop()
        try:
            await edit_adventure_message_safe(interaction.message, self, channel=interaction.channel)
        except Exception:
            log_ignored(logger, "btn_open_chest")

        record_telemetry_event(
            "DUNGEON_EVENT",
            user_id,
            {
                "event": "CHEST",
                "thread_id": self.thread_id,
                "dungeon_type": fresh_inst.dungeon_type,
                "floor": int(fresh_inst.current_floor),
                "room": fresh_inst.current_room_name,
                "party_size": len(fresh_inst.allowed_players),
            },
            guild_id=str(interaction.guild_id) if interaction.guild_id else fresh_inst.guild_id,
        )

        narrator_text, details_text, fallback_text = build_dungeon_chest_loot_copy(report_lines)
        card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=("ESSENCE",))

        thread = interaction.channel
        if room_data.get("choices"):
            nav_view = DungeonRoomView(
                self.thread_id,
                room_data["choices"],
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=ACCENT_DUNGEON_CHEST,
            )
            await send_hybrid_narrator_message(thread, nav_view, card_bytes)
        else:
            loot_view = HybridNarratorView(
                NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                description="[CHEST UNLOCKED]",
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=ACCENT_DUNGEON_CHEST,
                timeout=None,
            )
            await send_hybrid_narrator_message(thread, loot_view, card_bytes)


async def unlock_dungeon_room_choices(bot: commands.Bot, instance: DungeonInstance):
    """Called automatically by combat.py when all enemies in a combat/mini-boss room are defeated."""
    dungeons_db = load_json(DUNGEONS_FILE)
    dungeon_data = dungeons_db.get(instance.dungeon_type, {})
    floor_data = dungeon_data.get("floors", {}).get(str(instance.current_floor), {})
    room_data = floor_data.get(instance.current_room_name, {})

    if not room_data:
        return

    ev_subtype = "MINI_BOSS_KILL" if str(room_data.get("room_type", "")).lower() == "mini-boss" else "ROOM_CLEAR"
    record_telemetry_event(
        "DUNGEON_EVENT",
        instance.allowed_players[0] if instance.allowed_players else "SYSTEM",
        {
            "event": ev_subtype,
            "thread_id": str(instance.thread_id),
            "dungeon_type": instance.dungeon_type,
            "floor": int(instance.current_floor),
            "room": instance.current_room_name,
            "enemy": room_data.get("enemy"),
        },
        guild_id=instance.guild_id,
    )

    try:
        thread = bot.get_channel(int(instance.thread_id))
        if not thread:
            thread = await bot.fetch_channel(int(instance.thread_id))
    except Exception:
        return

    if not thread:
        return

    room_name = room_data.get("room_name", "Room")
    narrator_text, details_text, fallback_text = build_dungeon_room_cleared_copy(room_name)
    card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(room_name,))

    if room_data.get("choices"):
        view = DungeonRoomView(
            instance.thread_id,
            room_data["choices"],
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=ACCENT_ALIVE,
        )
        await send_hybrid_narrator_message(thread, view, card_bytes)
    else:
        view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[ROOM CLEARED] {room_name}",
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
        await send_hybrid_narrator_message(thread, view, card_bytes)


async def spawn_dungeon_room_enemy(
    bot: commands.Bot,
    thread: discord.Thread,
    instance: DungeonInstance,
    enemy_name: str,
    is_miniboss: bool = False,
) -> bool:
    """Spawn a room monster or mini-boss for the current Dungeon room via send_enemy_battle_card."""
    enemies_db = load_json(ENEMIES_FILE)
    base_info = enemies_db.get(enemy_name)
    if not base_info:
        return False

    rarity, hp_max, atk, defense = roll_enemy_rarity_and_stats(base_info)
    if is_miniboss:
        # Mini-Bosses never roll below their JSON base stats
        hp_max = max(hp_max, int(base_info.get("hp_max", 150)))
        atk = max(atk, int(base_info.get("atk", 12)))
        defense = max(defense, int(base_info.get("def", 5)))

    salt = random.randint(1000, 9999)
    instance_id = f"dng_{thread.id}_{int(time.time())}_{salt}"

    enemy = await Enemy.create(instance_id)
    enemy.nickname = enemy_name
    enemy.rarity = rarity
    enemy.hp_max = hp_max
    enemy.hp_current = hp_max
    enemy.atk = atk
    enemy.defense = defense
    enemy.is_boss = 0
    enemy.spawn_channel_id = str(thread.id)
    enemy.spawn_time = time.time()
    enemy.guild_id = str(thread.guild.id)
    enemy.dungeon_thread_id = str(thread.id)
    await enemy.save()

    subtitle = f"{base_info.get('description', 'A hostile blocks the passage.')}\nPassage sealed until this threat is eliminated."
    msg = await send_enemy_battle_card(
        thread,
        enemy,
        bot=bot,
        subtitle=subtitle,
        context_tag="[MINI-BOSS]" if is_miniboss else "[GUARDIAN]",
        footer=f"Room {instance.current_room_name}",
    )
    if msg is not None and getattr(msg, "id", None) is not None:
        enemy.spawn_message_id = str(msg.id)
        await enemy.save()
    return True


async def process_dungeon_room(bot: commands.Bot, thread: discord.Thread, players: list[str], instance: DungeonInstance):
    """Render the current Dungeon room and trigger its encounter type (safe, combat, chest, mini-boss, exit)."""
    dungeons_db = load_json(DUNGEONS_FILE)

    dungeon_data = dungeons_db.get(instance.dungeon_type, {})
    floor_data = dungeon_data.get("floors", {}).get(str(instance.current_floor), {})
    room_data = floor_data.get(instance.current_room_name)

    if not room_data:
        return await thread.send(view=build_dungeon_wip_v2(instance.current_room_name))

    room_type = room_data.get("room_type", "safe").lower()
    depth = len(instance.path_history)
    room_name = str(room_data.get("room_name", "Chamber"))

    if room_type in ("combat", "mini-boss"):
        narrator_text, details_text, fallback_text, accent = build_dungeon_room_copy(
            instance.dungeon_type,
            instance.current_floor,
            room_data,
            depth,
        )
        card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(room_name,))
        room_view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[DUNGEON] {room_name}",
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=accent,
            timeout=None,
        )
        await send_hybrid_narrator_message(thread, room_view, card_bytes)
        enemy_name = room_data.get("enemy")
        spawned = False
        if enemy_name:
            spawned = await spawn_dungeon_room_enemy(bot, thread, instance, enemy_name, is_miniboss=(room_type == "mini-boss"))
        if not spawned:
            instance.room_cleared = 1
            await instance.save()
            await unlock_dungeon_room_choices(bot, instance)

    elif room_type == "chest":
        narrator_text, details_text, fallback_text, accent = build_dungeon_room_copy(
            instance.dungeon_type,
            instance.current_floor,
            room_data,
            depth,
        )
        card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(room_name,))
        view = DungeonChestView(
            instance.thread_id,
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=accent,
        )
        await send_hybrid_narrator_message(thread, view, card_bytes)

    elif room_type == "exit":
        clear_reward = room_data.get("clear_reward", {})
        r_exp = float(clear_reward.get("exp", 10.0))
        r_ess = int(clear_reward.get("essence", 20))

        reward_lines = []
        for uid in players:
            async with get_entity_lock(f"player_{uid}"):
                p = await Player.create(str(uid))
                if p.is_registered and p.is_alive:
                    if r_exp > 0:
                        p.add_exp(r_exp)
                    if r_ess > 0:
                        p.add_item("[ESSENCE]", "[ESSENCES]", r_ess)
                    p.active_explore_thread_id = None
                    await p.save()
                    reward_lines.append(f"- **{p.nickname}**: +{fmt_num(r_exp)} [EXP], +{r_ess} [ESSENCE]")

        narrator_text, details_text, fallback_text, accent = build_dungeon_room_copy(
            instance.dungeon_type,
            instance.current_floor,
            room_data,
            depth,
            reward_lines=reward_lines,
        )
        card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(room_name, "EXP", "ESSENCE"))
        exit_view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[DUNGEON] {room_name}",
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=accent,
            timeout=None,
        )
        await send_hybrid_narrator_message(thread, exit_view, card_bytes)
        await instance.delete()
        record_telemetry_event(
            "DUNGEON_EVENT",
            players[0] if players else "SYSTEM",
            {
                "event": "EXIT",
                "thread_id": str(instance.thread_id),
                "dungeon_type": instance.dungeon_type,
                "floor": int(instance.current_floor),
                "room": instance.current_room_name,
                "depth": depth,
                "party_size": len(players),
            },
            guild_id=instance.guild_id,
        )
        await asyncio.sleep(15)
        try:
            await thread.delete()
        except Exception:
            log_ignored(logger, "process_dungeon_room")

    else:
        # "safe" room
        choices = room_data.get("choices") or []
        narrator_text, details_text, fallback_text, accent = build_dungeon_room_copy(
            instance.dungeon_type,
            instance.current_floor,
            room_data,
            depth,
            is_dead_end=not bool(choices),
        )
        card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(room_name,))
        if choices:
            view = DungeonRoomView(
                instance.thread_id,
                choices,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=accent,
            )
            await send_hybrid_narrator_message(thread, view, card_bytes)
        else:
            safe_view = HybridNarratorView(
                NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                description=f"[DUNGEON] {room_name}",
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=accent,
                timeout=None,
            )
            await send_hybrid_narrator_message(thread, safe_view, card_bytes)


class DungeonAcceptView(AdventureActionView):
    """Persistent discovery prompt allowing explorers to enter or ignore a discovered Dungeon."""

    def __init__(
        self,
        thread_id: str,
        zone_name: str,
        allowed_players: list[str] | None = None,
        expire_time: float = 0.0,
        *,
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_DOWN,
    ):
        self.thread_id = str(thread_id)
        self.zone_name = zone_name
        self.allowed_players = [str(uid) for uid in (allowed_players or [])]
        self.expire_time = float(expire_time or 0.0)

        self.btn_enter_item = discord.ui.Button(
            label="Enter [DUNGEON]",
            style=discord.ButtonStyle.danger,
            custom_id=f"daccept:enter:{self.thread_id}"[:100],
        )
        self.btn_enter_item.callback = self.btn_enter

        self.btn_ignore_item = discord.ui.Button(
            label="Pass By",
            style=discord.ButtonStyle.secondary,
            custom_id=f"daccept:ignore:{self.thread_id}"[:100],
        )
        self.btn_ignore_item.callback = self.btn_ignore

        super().__init__(
            filename,
            description="[DISCOVERY] [DUNGEON]",
            details_text=details_text or "## [DISCOVERY] [DUNGEON]",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[[self.btn_enter_item, self.btn_ignore_item]],
            timeout=None,
        )

    async def _resolve_session_meta(self) -> tuple[list[str], str, float]:
        allowed = list(self.allowed_players)
        zone = self.zone_name
        exp_ts = self.expire_time
        if not allowed or exp_ts <= 0:
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT participants_json, zone, expire_time FROM active_explorations WHERE thread_id = ?",
                    (self.thread_id,),
                ) as cur:
                    row = await cur.fetchone()
            if row:
                try:
                    allowed = [str(u) for u in json.loads(row["participants_json"] or "[]")]
                except Exception:
                    allowed = []
                zone = row["zone"] or zone
                exp_ts = float(row["expire_time"] or 0.0)
        return allowed, zone, exp_ts

    async def btn_enter(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        allowed, zone_name, exp_ts = await self._resolve_session_meta()
        if allowed and user_id not in allowed:
            return await interaction.response.send_message("❌ You are not part of this expedition!", ephemeral=True)

        if exp_ts > 0 and time.time() >= exp_ts:
            for child in self.children:
                child.disabled = True
            self.stop()
            await edit_adventure_interaction(interaction, self)
            return await interaction.followup.send("⌛ This exploration window has already expired!", ephemeral=True)

        player = await Player.create(user_id)
        if not await check_player_can_act(interaction, player):
            return

        already_entered = False
        async with get_entity_lock(f"dungeon_{self.thread_id}"):
            existing_inst = await DungeonInstance.create(self.thread_id)
            if existing_inst.is_registered:
                already_entered = True
            else:
                # Remove active_explorations tracking row now that it has converted to a DungeonInstance
                async with open_db(DB_FILE) as db:
                    await db.execute("DELETE FROM active_explorations WHERE thread_id = ?", (self.thread_id,))
                    await db.commit()

                instance = await DungeonInstance.create(self.thread_id)
                instance.start_dungeon(
                    dungeon_type=zone_name.lower(),
                    starting_room="ENTRANCE",
                    guild_id=str(interaction.guild_id),
                    allowed_players=allowed or [user_id],
                    expire_time=exp_ts,
                )
                await instance.save()

        if already_entered:
            return await interaction.response.send_message("ℹ️ The Dungeon has already been entered!", ephemeral=True)

        self.update_details(
            build_dungeon_entered_details(player.nickname, exp_ts),
            accent_color=ACCENT_DOWN,
            disable_buttons=True,
        )
        self.stop()
        await edit_adventure_interaction(interaction, self)

        record_telemetry_event(
            "DUNGEON_EVENT",
            user_id,
            {
                "event": "ENTER",
                "thread_id": self.thread_id,
                "dungeon_type": instance.dungeon_type,
                "floor": int(instance.current_floor),
                "party_size": len(instance.allowed_players),
            },
            guild_id=str(interaction.guild_id) if interaction.guild_id else instance.guild_id,
        )

        dungeons_db = load_json(DUNGEONS_FILE)
        official_name = dungeons_db.get(zone_name.lower(), {}).get("dungeon_name", f"DUNGEON-{zone_name.upper()}")

        thread = interaction.channel
        try:
            await thread.edit(name=f"🏰 {official_name} (F{instance.current_floor})")
        except Exception:
            log_ignored(logger, "btn_enter")

        await process_dungeon_room(interaction.client, thread, instance.allowed_players, instance)

    async def btn_ignore(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        allowed, _, exp_ts = await self._resolve_session_meta()
        if allowed and user_id not in allowed:
            return await interaction.response.send_message("❌ You are not part of this expedition!", ephemeral=True)

        player = await Player.create(user_id)
        if not await check_player_can_act(interaction, player):
            return

        self.update_details(
            build_dungeon_bypassed_details(player.nickname, exp_ts),
            accent_color=ACCENT_DEAD,
            disable_buttons=True,
        )
        self.stop()
        await edit_adventure_interaction(interaction, self)
