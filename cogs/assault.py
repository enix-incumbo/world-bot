import json
import logging
import random
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock, lock_players
from core.logs import log_ignored
from core.paths import ASSAULTS_FILE, DB_FILE, ENEMIES_FILE
from core.tasks import PARALLEL_TASKS, for_each, keep_running
from core.telemetry import record_cooldown_friction, record_telemetry_event
from core.ui import normalize_zone_name
from core.ui_render import fmt_num
from models.enemy import Enemy
from models.player import Player
from services.agency import apply_combat_defense, can_burn_cooldown, try_burn_cooldown
from services.assault import _build_raid_enemy, _show_raid_enemy, finish_assault, get_lair_config
from services.assault_ui import (
    build_assault_cancelled_view,
    build_assault_lobby_payload,
    build_assault_phase1_intro_view,
)
from services.down import check_player_can_act, send_down_prompt
from services.ui_v2 import TacticalPanelView

logger = logging.getLogger(__name__)


def assault_refusal(
    player: Player,
    cooldown_sec: float,
    now: float,
    *,
    allow_burn_preview: bool = False,
) -> str | None:
    """Explain why a player cannot join a raid now, or return None."""
    if not player.is_alive:
        return f"❌ **{player.nickname}** is unable to fight (`[DOWN]` or `[DEAD]`)."
    if player.active_assault_thread_id or player.active_explore_thread_id:
        return f"❌ **{player.nickname}** is already busy in another assault or exploration!"
    ready_at = player.assault_last_used + cooldown_sec
    if now < ready_at:
        if allow_burn_preview and can_burn_cooldown(player, ready_at - now):
            return None
        return f"⏳ **{player.nickname}** is on `/assault` cooldown! Ready <t:{int(ready_at)}:R>."
    return None


class AssaultLobbyView(TacticalPanelView):
    """Interactive zero-Pillow V2 pre-raid lobby to launch an /assault SOLO or with Party members."""

    def __init__(self, initiator_id: str, guild_id: str, zone: str, lair_id: str, party_id: str | None):
        self.initiator_id = str(initiator_id)
        self.guild_id = str(guild_id)
        self.zone = zone
        self.lair_id = lair_id
        self.party_id = party_id
        self.joined_ids: list[str] = [str(initiator_id)]
        self.started = False
        self.message: discord.Message | None = None

        self.btn_start = discord.ui.Button(label="[START ASSAULT]", style=discord.ButtonStyle.danger)
        self.btn_start.callback = self._on_start
        self.btn_join_party = discord.ui.Button(label="[JOIN PARTY]", style=discord.ButtonStyle.success)
        self.btn_join_party.callback = self._on_join_party
        self.btn_cancel = discord.ui.Button(label="[CANCEL]", style=discord.ButtonStyle.secondary)
        self.btn_cancel.callback = self._on_cancel

        lair_cfg = get_lair_config(self.zone, self.lair_id) or {}
        initial_payload = build_assault_lobby_payload(
            zone=self.zone,
            lair_id=self.lair_id,
            lair_cfg=lair_cfg,
            members=[],
        )
        super().__init__(
            **initial_payload,
            action_rows=self._current_action_rows(),
            timeout=180.0,
        )

    def _current_action_rows(self) -> list[discord.ui.ActionRow]:
        buttons: list[discord.ui.Item] = [self.btn_start]
        if self.party_id:
            buttons.append(self.btn_join_party)
        buttons.append(self.btn_cancel)
        return [discord.ui.ActionRow(*buttons)]

    def _disable_buttons(self) -> None:
        self.btn_start.disabled = True
        self.btn_join_party.disabled = True
        self.btn_cancel.disabled = True
        self.stop()

    async def refresh_lobby(self) -> None:
        lair_cfg = get_lair_config(self.zone, self.lair_id) or {}
        members: list[dict] = []
        for uid in self.joined_ids:
            p = await Player.create(uid)
            members.append(
                {
                    "user_id": str(uid),
                    "nickname": p.nickname,
                    "class_name": p.class_name,
                    "level": int(p.level),
                    "power": float(p.get_power()),
                }
            )
        payload = build_assault_lobby_payload(
            zone=self.zone,
            lair_id=self.lair_id,
            lair_cfg=lair_cfg,
            members=members,
        )
        children: list[discord.ui.Item] = [
            discord.ui.TextDisplay(f"## {payload['title']}"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(payload["body"]),
        ]
        for sec in payload["sections"]:
            children.append(discord.ui.Separator())
            children.append(discord.ui.TextDisplay(sec))
        children.append(discord.ui.Separator())
        children.append(discord.ui.TextDisplay(f"-# {payload['footer']}"))
        children.extend(self._current_action_rows())

        self.clear_items()
        self.container = discord.ui.Container(*children, accent_color=payload["accent_color"])
        self.add_item(self.container)

    async def _on_start(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.initiator_id:
            return await interaction.response.send_message("❌ Only the Lobby host can launch the assault!", ephemeral=True)
        if self.started:
            return await interaction.response.send_message("❌ This lobby has already been started or cancelled!", ephemeral=True)

        # Reserve the lobby before the first wait, so that a second click stops above
        self.started = True
        try:
            refusal = await self._launch(interaction)
        except Exception:
            self.started = False
            raise
        if refusal:
            self.started = False
            await interaction.followup.send(refusal, ephemeral=True)

    async def _launch(self, interaction: discord.Interaction) -> str | None:
        """Open the raid. Returns the reason if it cannot start; the lobby can then be started again."""
        await interaction.response.defer()
        participants = list(self.joined_ids)
        cfg = get_config()
        cd_sec = float(cfg.get("assault_cooldown_sec", 2400))
        duration_sec = float(cfg.get("assault_duration_sec", 600))
        now = time.time()

        # Early check, before creating the thread. It is repeated below under the locks.
        verified_players: list[Player] = []
        total_power = 0.0

        for uid in participants:
            p = await Player.create(uid)
            if refusal := assault_refusal(p, cd_sec, now, allow_burn_preview=True):
                return refusal
            total_power = round(total_power + p.get_power(), 1)
            verified_players.append(p)

        lair_cfg = get_lair_config(self.zone, self.lair_id)
        if not lair_cfg:
            return "❌ Lair configuration not found."

        # Create temporary private thread inside the current wild zone channel
        leader_p = verified_players[0]
        clean_lair = "".join(c for c in lair_cfg.get("name", self.lair_id).lower() if c.isalnum() or c == " ").strip().replace(" ", "-")[:24]
        clean_nick = "".join(c for c in leader_p.nickname.lower() if c.isalnum())[:12] or "hero"
        thread_name = f"🐾-assault-{clean_lair}-{clean_nick}"[:90]

        channel = interaction.channel
        try:
            thread = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=60,
            )
        except Exception:
            thread = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=60,
            )

        tid = str(thread.id)

        mode = "PARTY" if len(verified_players) > 1 else "SOLO"
        rec_power = float(lair_cfg.get("recommended_power", 55))
        expire_time = now + duration_sec

        enemies_db = load_json(ENEMIES_FILE)
        guards = []
        for g_entry in lair_cfg.get("phase_1_guards", []):
            g_name = g_entry.get("mob_name", "Wild Wolf")
            base_info = enemies_db.get(g_name, {"hp_max": 20, "atk": 3, "def": 0})
            stats = [float(base_info.get(key, default)) for key, default in (("hp_max", 20), ("atk", 3), ("def", 0))]
            for _ in range(int(g_entry.get("count_party", 3) if mode == "PARTY" else g_entry.get("count_solo", 2))):
                guards.append(_build_raid_enemy(f"assault_p1_{tid}_{len(guards) + 1}", tid, self.guild_id, g_name, "Common", *stats))

        # Consume every cooldown and open the raid with all its guards together. If guards appeared one at a time,
        # killing the first one quickly would look like clearing them all and start phase 2.
        any_burned = False
        async with lock_players(*participants):
            fresh_players = [await Player.create(uid) for uid in participants]
            refusal = next(
                filter(None, (assault_refusal(p, cd_sec, now, allow_burn_preview=True) for p in fresh_players)),
                None,
            )
            if not refusal:
                for fresh_p in fresh_players:
                    rem_sec = (fresh_p.assault_last_used + cd_sec) - now
                    if rem_sec > 0 and try_burn_cooldown(fresh_p, rem_sec, "assault"):
                        any_burned = True
                    fresh_p.assault_last_used = now
                    fresh_p.active_assault_thread_id = tid
                async with transaction() as db:
                    for fresh_p in fresh_players:
                        await fresh_p.save(db)
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO active_assaults
                        (thread_id, guild_id, zone, lair_id, mode, phase, leader_id, participants_json,
                         damage_map_json, mob_damage_map_json, boss_instance_id, started_at, expire_time,
                         total_power, recommended_power)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?, '{}', '{}', NULL, ?, ?, ?, ?)
                        """,
                        (
                            tid,
                            self.guild_id,
                            self.zone,
                            self.lair_id,
                            mode,
                            self.initiator_id,
                            json.dumps(participants),
                            now,
                            expire_time,
                            total_power,
                            rec_power,
                        ),
                    )
                    for guard in guards:
                        await guard.save(db)

        if refusal:
            try:
                await thread.delete()
            except Exception:
                log_ignored(logger, "btn_start")
            return refusal

        self._disable_buttons()
        try:
            await interaction.message.edit(view=self)
        except Exception:
            log_ignored(logger, "btn_start")

        # Invited only now: until the raid is saved, the thread could still be deleted
        for p in fresh_players:
            member = interaction.guild.get_member(int(p.user_id)) if interaction.guild else None
            if member:
                try:
                    await thread.add_user(member)
                except Exception:
                    log_ignored(logger, "btn_start")

        record_telemetry_event(
            "ASSAULT_START",
            self.initiator_id,
            {
                "thread_id": tid,
                "lair_id": self.lair_id,
                "zone": self.zone,
                "mode": mode,
                "party_size": len(participants),
                "total_power": total_power,
                "recommended_power": rec_power,
            },
        )

        # Show the Phase 1 Entrance Guards in the thread (zero-Pillow V2)
        phase1_view = build_assault_phase1_intro_view(
            lair_cfg,
            self.lair_id,
            participants,
            expire_time,
            cfg=cfg,
        )
        await thread.send(view=phase1_view)

        for guard_idx, enemy in enumerate(guards, start=1):
            guard_desc = str(enemies_db.get(enemy.nickname, {}).get("description", "A fierce lair guard."))
            await _show_raid_enemy(
                interaction.client,
                thread,
                enemy,
                subtitle=guard_desc,
                context_tag=f"[LAIR GUARD #{guard_idx}]",
            )

        burning_cue = " *(Burning...)*" if any_burned else ""
        await interaction.followup.send(f"**Assault launched.** Enter the thread now: <#{tid}>{burning_cue}", ephemeral=False)

    async def _on_join_party(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        if self.started:
            return await interaction.response.send_message("❌ The assault has already started!", ephemeral=True)
        if uid in self.joined_ids:
            return await interaction.response.send_message("ℹ️ You are already in the assault squad!", ephemeral=True)

        p = await Player.create(uid)
        if not await check_player_can_act(interaction, p):
            return

        if not self.party_id or str(getattr(p, "party_id", "")) != str(self.party_id):
            return await interaction.response.send_message("❌ Only members of the host's Party can join this raid!", ephemeral=True)

        cfg = get_config()
        cd_sec = float(cfg.get("assault_cooldown_sec", 2400))
        now = time.time()
        last_u = float(getattr(p, "assault_last_used", 0) or 0)
        rem_sec = (last_u + cd_sec) - now
        if rem_sec > 0 and not can_burn_cooldown(p, rem_sec):
            rem = int(last_u + cd_sec)
            record_cooldown_friction("assault", uid, rem_sec)
            return await interaction.response.send_message(
                f"⏳ Your `/assault` command is still on cooldown! You can join another assault <t:{rem}:R>.",
                ephemeral=True,
            )

        if getattr(p, "active_assault_thread_id", None) or getattr(p, "active_explore_thread_id", None):
            return await interaction.response.send_message("❌ You are already busy in another assault or exploration!", ephemeral=True)

        # Other members may have joined, or the raid started, while this player was being checked
        if self.started or uid in self.joined_ids or len(self.joined_ids) >= 5:
            return await interaction.response.send_message("❌ You can no longer join this assault!", ephemeral=True)
        self.joined_ids.append(uid)
        await self.refresh_lobby()
        await interaction.response.edit_message(view=self)

    async def _on_cancel(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.initiator_id:
            return await interaction.response.send_message("❌ Only the Lobby host can cancel it.", ephemeral=True)
        if self.started:
            return await interaction.response.send_message("❌ This lobby has already been started or cancelled!", ephemeral=True)
        self.started = True
        self._disable_buttons()
        lair_cfg = get_lair_config(self.zone, self.lair_id) or {}
        cancelled_view = build_assault_cancelled_view(str(lair_cfg.get("name") or self.lair_id))
        await interaction.response.edit_message(view=cancelled_view)


class AssaultCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.assault_monitor_loop.start()

    def cog_unload(self):
        self.assault_monitor_loop.cancel()

    async def _monitor_assault(self, raw_row, now):
        """Check one active raid: timeout, wipe, then the Lair Boss strike."""
        a_data = dict(raw_row)
        tid = str(a_data["thread_id"])
        participants = json.loads(a_data.get("participants_json") or "[]")

        # 1. Hard Cutoff check
        if now >= float(a_data.get("expire_time") or 0):
            await finish_assault(self.bot, tid, outcome="TIMEOUT")
            return

        # 2. Check living participants (status == 'ALIVE' and hp_current > 0)
        living_players: list[Player] = []
        for uid in participants:
            p = await Player.create(str(uid))
            if p.is_alive:
                living_players.append(p)

        if not living_players:
            await finish_assault(self.bot, tid, outcome="WIPE")
            return

        # 3. Phase 2 Boss active strike & minion REGEN aura
        if int(a_data.get("phase") or 1) == 2 and a_data.get("boss_instance_id"):
            boss_id = str(a_data["boss_instance_id"])
            boss = await Enemy.create(boss_id)
            if not boss.is_registered or not boss.is_alive:
                return

            if now >= float(boss.boss_next_attack or 0):
                lair_cfg = get_lair_config(a_data["zone"], a_data["lair_id"]) or {}
                p2_cfg = lair_cfg.get("phase_2_boss", {})
                atk_interval = float(p2_cfg.get("attack_interval_sec", 15))
                minion_cfgs = p2_cfg.get("minions", [])
                m_cfg = minion_cfgs[0] if minion_cfgs else {}
                aura_type = m_cfg.get("boss_aura_type", "DEF_SHIELD")
                aura_val = float(m_cfg.get("boss_aura_value", 4))

                async with open_db(DB_FILE) as db:
                    async with db.execute(
                        "SELECT count(*) FROM active_enemies WHERE dungeon_thread_id = ? AND instance_id LIKE 'assault_minion_%' AND hp_current > 0",
                        (tid,),
                    ) as cur:
                        living_minions = (await cur.fetchone())[0]

                regen_note = ""
                async with get_entity_lock(f"enemy_{boss_id}"):
                    boss = await Enemy.create(boss_id)
                    if not boss.is_registered or not boss.is_alive:
                        return

                    if aura_type == "REGEN" and living_minions > 0 and boss.hp_current < boss.hp_max:
                        heal_amt = round(living_minions * aura_val, 1)
                        boss.hp_current = round(min(boss.hp_max, boss.hp_current + heal_amt), 1)
                        regen_note = f"\n🌿 **[NURSE AURA]** Living `{m_cfg.get('mob_name', 'Minion')}` units restore **+{heal_amt} HP** to the Boss (`{boss.hp_current}/{boss.hp_max} HP`)!"

                    # Pick strike target (respecting Guardian /taunt!)
                    target_player = None
                    was_taunted = False
                    if boss.taunted_by and now < float(boss.taunt_expire or 0):
                        for lp in living_players:
                            if str(lp.user_id) == str(boss.taunted_by):
                                target_player = lp
                                was_taunted = True
                                break

                    if not target_player:
                        target_player = random.choice(living_players)

                    boss.boss_target_id = target_player.user_id
                    boss.boss_next_attack = now + atk_interval
                    await boss.save()

                # Apply Boss strike damage to the selected target
                target_uid = str(target_player.user_id)
                def_burned = False
                async with get_entity_lock(f"player_{target_uid}"):
                    fresh_target = await Player.create(target_uid)
                    hp_before = fresh_target.hp_current
                    def_b = fresh_target.get_total_def()
                    eff_boss_atk, def_burned = apply_combat_defense(fresh_target, boss.atk, def_b)
                    dmg_dealt = fresh_target.take_damage(eff_boss_atk, def_b)
                    await fresh_target.save()

                record_telemetry_event(
                    "ASSAULT_BOSS_ACTION",
                    target_uid,
                    {
                        "thread_id": tid,
                        "lair_id": a_data["lair_id"],
                        "boss_name": boss.nickname,
                        "damage_dealt": dmg_dealt,
                        "intercepted_by_taunt": was_taunted,
                        "target_down": fresh_target.is_down,
                    },
                )

                if fresh_target.is_down and hp_before > 0:
                    record_telemetry_event(
                        "PLAYER_DOWN",
                        target_uid,
                        {
                            "mob_name": boss.nickname,
                            "rarity": "Lair Boss",
                            "damage_taken": dmg_dealt,
                            "was_oneshot": dmg_dealt >= fresh_target.hp_max,
                        },
                    )

                try:
                    thread = self.bot.get_channel(int(tid)) or await self.bot.fetch_channel(int(tid))
                    if thread:
                        taunt_tag = "**[TAUNT INTERCEPT]** " if was_taunted else "**[BOSS STRIKE]** "
                        burning_cue = " *(Burning...)*" if def_burned else ""
                        ko_tag = f"\n**{fresh_target.nickname}** collapsed `[DOWN]`." if fresh_target.is_down else ""
                        await thread.send(
                            f"{taunt_tag}**{boss.nickname}** strikes <@{target_uid}> for **-{fmt_num(dmg_dealt)} [HP]** "
                            f"(`{fmt_num(fresh_target.hp_current)} / {fmt_num(fresh_target.hp_max)}`).{burning_cue}{regen_note}{ko_tag}"
                        )
                        if fresh_target.is_down:
                            await send_down_prompt(
                                thread,
                                fresh_target,
                                ephemeral=False,
                                mention_text=f"<@{target_uid}> collapsed `[DOWN]`.",
                            )
                except Exception:
                    log_ignored(logger, "assault_monitor_loop")

                # Check if everyone fell after this strike
                still_alive = False
                for uid in participants:
                    check_p = await Player.create(str(uid))
                    if check_p.is_alive:
                        still_alive = True
                        break
                if not still_alive:
                    await finish_assault(self.bot, tid, outcome="WIPE")

    @tasks.loop(seconds=5)
    @keep_running
    async def assault_monitor_loop(self):
        """
        Monitor all active /assault raids:
        1) Enforce 10-minute Hard Cutoff -> TIMEOUT (0 Essence).
        2) Check if all participants are [DOWN]/[DEAD] -> WIPE (0 Essence).
        3) In Phase 2, execute the Lair Boss periodic strike every 15s (interceptable via /taunt) and minion REGEN auras.
        """
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_assaults") as cur:
                rows = await cur.fetchall()

        if not rows:
            return

        now = time.time()

        await for_each(rows, self._monitor_assault, now, limit=PARALLEL_TASKS)

    @assault_monitor_loop.before_loop
    async def before_assault_monitor(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="assault", description="Raid a hostile Lair or Nest in a wild zone (Solo or Party, 5-10m)")
    @app_commands.describe(target="Select the Lair or Nest to raid in this zone")
    async def assault_slash(self, interaction: discord.Interaction, target: str):
        user_id = str(interaction.user.id)
        guild_id_str = str(interaction.guild_id)

        # 1. Strict block inside Threads, HUB, Heart, or non-wild channels
        if isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message(
                "❌ **INVALID ZONE:** You cannot start `/assault` inside a Thread! "
                "Run this command directly in a wild zone channel (`#forest`, `#cave`). *(No cooldown consumed)*",
                ephemeral=True,
            )

        zone = normalize_zone_name(interaction.channel.name)
        assaults_db = load_json(ASSAULTS_FILE)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT hub_channel_id, heart_channel_id, expedition_active FROM worlds WHERE guild_id = ?",
                (guild_id_str,),
            ) as cur:
                w_row = await cur.fetchone()
                if w_row:
                    if str(interaction.channel_id) in (str(w_row["hub_channel_id"]), str(w_row["heart_channel_id"])):
                        return await interaction.response.send_message(
                            "❌ **SAFE ZONE:** Hostile lairs and nests are only found in wild zones (`#forest`, `#cave`), never in the HUB or Heart! *(No cooldown consumed)*",
                            ephemeral=True,
                        )
                    if int(w_row["expedition_active"] or 0) == 1 and zone == "forest":
                        return await interaction.response.send_message(
                            "⚠️ **EXPEDITION IN PROGRESS:** `forest` is currently occupied by a mass `/expedition`! Lair assaults are suspended.",
                            ephemeral=True,
                        )

        if zone not in assaults_db:
            return await interaction.response.send_message(
                "❌ No Assault Lairs detected in this channel. Head to `#forest` or `#cave`! *(No cooldown consumed)*",
                ephemeral=True,
            )

        zone_lairs = assaults_db.get(zone, {})
        lair_id = target
        if lair_id not in zone_lairs:
            # Match by partial display name or key
            for k, v in zone_lairs.items():
                if target.lower() in k.lower() or target.lower() in v.get("name", "").lower():
                    lair_id = k
                    break

        if lair_id not in zone_lairs:
            valid_names = ", ".join(f"**{v.get('name')}**" for v in zone_lairs.values())
            return await interaction.response.send_message(
                f"❌ Lair not found in `{zone}`! Available lairs here: {valid_names}. *(No cooldown consumed)*",
                ephemeral=True,
            )

        player = await Player.create(user_id)
        if getattr(player, "active_assault_thread_id", None):
            return await interaction.response.send_message(
                f"⚠️ You are already engaged in an active Assault in <#{player.active_assault_thread_id}>!",
                ephemeral=True,
            )
        if getattr(player, "active_explore_thread_id", None):
            return await interaction.response.send_message(
                f"⚠️ You are already engaged in an Exploration/Dungeon in <#{player.active_explore_thread_id}>!",
                ephemeral=True,
            )

        # 2. Check 40-minute cooldown (read-only preview: never burns in lobby)
        cd_sec = float(get_config().get("assault_cooldown_sec", 2400))
        now = time.time()
        last_used = float(getattr(player, "assault_last_used", 0) or 0)
        rem_sec = (last_used + cd_sec) - now
        if rem_sec > 0 and not can_burn_cooldown(player, rem_sec):
            rem = int(last_used + cd_sec)
            record_cooldown_friction("assault", user_id, rem_sec)
            return await interaction.response.send_message(
                f"⏳ Your strike squad is still recovering from the previous raid. You can launch a new `/assault` <t:{rem}:R>.",
                ephemeral=True,
            )

        view = AssaultLobbyView(
            initiator_id=user_id,
            guild_id=guild_id_str,
            zone=zone,
            lair_id=lair_id,
            party_id=getattr(player, "party_id", None),
        )
        await view.refresh_lobby()
        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()

    @assault_slash.autocomplete("target")
    async def assault_autocomplete(self, interaction: discord.Interaction, current: str):
        if isinstance(interaction.channel, discord.Thread):
            return []
        zone = normalize_zone_name(getattr(interaction.channel, "name", ""))
        assaults_db = load_json(ASSAULTS_FILE)
        zone_lairs = assaults_db.get(zone, {})
        choices = []
        for lair_id, l_data in zone_lairs.items():
            label = f"{l_data.get('emoji', '🐾')} {l_data.get('name', lair_id)} — {l_data.get('difficulty', '')} [Rec. Power: {l_data.get('recommended_power', 55)}]"
            if current.lower() in label.lower() or current.lower() in lair_id.lower():
                choices.append(app_commands.Choice(name=label[:100], value=lair_id))
        return choices[:25]


async def setup(bot: commands.Bot):
    await bot.add_cog(AssaultCog(bot))
