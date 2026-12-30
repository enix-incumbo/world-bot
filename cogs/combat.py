import io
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
from core.paths import BOSSES_FILE, DB_FILE, ENEMIES_FILE, ITEMS_FILE
from core.tasks import PARALLEL_TASKS, for_each, keep_running
from core.ui import EMOJI_EXP, EMOJI_HUB, EMOJI_STATUS_KO, get_class_emoji
from models.enemy import Enemy
from models.player import Player
from services.agency import (
    apply_combat_defense,
    apply_combat_offense,
    clear_enemy_recharge_tracker,
    recharge_from_combat,
)
from services.combat import (
    EnemyBattleV2View,
    _persist_spawn_message_id,
    notify_enemy_killed,
    record_hit,
    resolve_skill_cooldown,
    send_enemy_battle_card,
    settle_kill,
    skill_refusal,
    update_enemy_embed_message,
)
from services.combat_ui import (
    build_heal_tactical_view,
    build_raidboss_kill_narrator_v2,
    build_raidboss_tactical_view,
)
from services.spawning import roll_enemy_rarity_and_stats
from services.ui_v2 import NARRATOR_CARD_FILENAME, v2_edit_or_replace

logger = logging.getLogger(__name__)


async def refuse_in_hub(interaction: discord.Interaction, reason: str) -> bool:
    """Answer with the SAFE ZONE message if the command was used in the [HUB]."""
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (str(interaction.guild_id),)) as cursor:
            row = await cursor.fetchone()
    if not row or str(interaction.channel_id) != str(row["hub_channel_id"]):
        return False
    await interaction.response.send_message(f"❌ **SAFE ZONE:** You are inside the {EMOJI_HUB} **[HUB]** {EMOJI_HUB}. {reason}", ephemeral=True)
    return True


async def find_enemy(interaction: discord.Interaction, target: str):
    """Find an enemy of this World by ID or name; those in the current channel come first."""
    channel_id = str(interaction.channel_id)
    async with open_db(DB_FILE) as db:
        async with db.execute(
            """
            SELECT instance_id, nickname, rarity, hp_current, hp_max FROM active_enemies
            WHERE (guild_id = ? OR guild_id IS NULL)
              AND (dungeon_thread_id IS NULL OR dungeon_thread_id = ?)
              AND (instance_id = ? OR nickname COLLATE NOCASE = ?)
            ORDER BY CASE WHEN spawn_channel_id = ? OR dungeon_thread_id = ? THEN 0 ELSE 1 END
            """,
            (str(interaction.guild_id), channel_id, target, target, channel_id, channel_id),
        ) as cursor:
            return await cursor.fetchone()


class Combat(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.raidboss_ai_loop.start()

    def cog_unload(self):
        self.raidboss_ai_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-register persistent EnemyBattleV2View instances for all living non-RaidBoss enemies."""
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT instance_id, nickname FROM active_enemies WHERE hp_current > 0 AND is_boss != 1"
                ) as cur:
                    rows = await cur.fetchall()
            for row in rows:
                self.bot.add_view(EnemyBattleV2View(row["instance_id"], row["nickname"]))
        except Exception:
            log_ignored(logger, "on_ready")

    @tasks.loop(seconds=15)
    @keep_running
    async def raidboss_ai_loop(self):
        await self.bot.wait_until_ready()
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT instance_id FROM active_enemies WHERE is_boss = 1") as cursor:
                bosses = await cursor.fetchall()
        await for_each(bosses, self._tick_raid_boss, time.time(), load_json(BOSSES_FILE), load_json(ITEMS_FILE), limit=PARALLEL_TASKS)

    async def _tick_raid_boss(self, boss_row, now, bosses_db, items_db):
        """Let one World Raid Boss strike if it is time, then refresh its message."""
        instance_id = boss_row["instance_id"]
        enemy = await Enemy.create(instance_id)
        if not enemy.is_registered or not enemy.is_alive:
            return

        try:
            channel = await self.bot.fetch_channel(int(enemy.spawn_channel_id))
            message = await channel.fetch_message(int(enemy.spawn_message_id))
        except Exception:
            log_ignored(logger, "raidboss_ai_loop")
            return

        strike_text = None
        # Reload under the lock: players may have hit or killed the boss while we were waiting for Discord
        async with get_entity_lock(f"enemy_{instance_id}"):
            enemy = await Enemy.create(instance_id)
            if not enemy.is_registered or not enemy.is_alive:
                return

            if now >= enemy.boss_next_attack:
                taunter_id = await enemy.get_active_taunter(now)
                target_id = taunter_id or enemy.boss_target_id
                if target_id:
                    async with get_entity_lock(f"player_{target_id}"):
                        player = await Player.create(target_id)
                        if player.is_alive:
                            def_val = player.get_total_def(items_db)
                            eff_atk, def_burned = apply_combat_defense(player, enemy.atk, def_val)
                            damage = player.take_damage(eff_atk, def_val)
                            await player.save()
                            taunt_prefix = "🛡️ **[TAUNT DEFLECTION]** " if taunter_id else ""
                            burning_cue = " *(Burning...)*" if def_burned else ""
                            down_alert = f"\n{EMOJI_STATUS_KO} **The target has collapsed [DOWN]!**" if player.is_down else ""
                            strike_text = f"⚠️ {taunt_prefix}**{enemy.nickname}** unleashed its fury upon <@{target_id}> dealing **{damage} damage**!{burning_cue}{down_alert}"

                guild_id_str = str(enemy.guild_id or channel.guild.id)
                async with open_db(DB_FILE) as db:
                    async with db.execute(
                        "SELECT user_id FROM players WHERE (home_guild_id = ? OR home_guild_id IS NULL) AND status = 'ALIVE' AND hp_current > 0 ORDER BY RANDOM() LIMIT 1",
                        (guild_id_str,),
                    ) as cursor:
                        new_target_row = await cursor.fetchone()

                enemy.boss_target_id = new_target_row["user_id"] if new_target_row else None
                enemy.boss_next_attack = now + float(bosses_db.get(enemy.nickname, {}).get("attack_cooldown", 1800))
                await enemy.save()

        try:
            if strike_text:
                await channel.send(strike_text)
            raid_view = await build_raidboss_tactical_view(enemy)
            updated_msg = await v2_edit_or_replace(
                message,
                raid_view,
                channel=channel,
                delete_legacy_on_replace=True,
            )
            if (
                updated_msg is not None
                and getattr(updated_msg, "id", None) is not None
                and str(updated_msg.id) != str(enemy.spawn_message_id or "")
            ):
                new_msg_id = str(updated_msg.id)
                enemy.spawn_message_id = new_msg_id
                async with open_db(DB_FILE) as db:
                    await db.execute(
                        "UPDATE active_enemies SET spawn_message_id = ? WHERE instance_id = ?",
                        (new_msg_id, str(instance_id)),
                    )
                    await db.commit()
        except Exception:
            log_ignored(logger, "raidboss_ai_loop")

    async def _resolve_skill(
        self,
        interaction: discord.Interaction,
        enemy_id: str,
        skill: str,
        now: float,
        atk_mult: float,
        describe,
        *,
        true_damage: bool = False,
    ):
        """
        Shared outcome of the damage skills under enemy lock -> player lock.
        `describe(target, damage)` words the public message.
        """
        user_id = str(interaction.user.id)
        items_db = load_json(ITEMS_FILE)
        damage_dealt = 0.0
        burned = False
        enemy_pwr: float | None = None
        player_pwr: float | None = None
        async with get_entity_lock(f"enemy_{enemy_id}"):
            enemy = await Enemy.create(enemy_id)
            refusal = None if enemy.is_registered and enemy.is_alive else "❌ This enemy has already been eliminated!"
            if not refusal:
                async with get_entity_lock(f"player_{user_id}"):
                    player = await Player.create(user_id)
                    refusal, burned_cd = resolve_skill_cooldown(player, skill, now)
                    if not refusal:
                        raw_dmg = player.get_total_atk(items_db) * atk_mult
                        eff_dmg, offense_triggered, _ = apply_combat_offense(
                            player,
                            raw_dmg,
                            allow_auto_flare=not burned_cd,
                        )
                        damage_dealt = enemy.take_true_damage(eff_dmg) if true_damage else enemy.take_damage(eff_dmg)
                        burned = bool(burned_cd or offense_triggered)
                        player_pwr = player.get_power(items_db)
                        enemy_pwr = enemy.get_power()
                        recharge_from_combat(player, enemy, damage_dealt, items_db, is_kill=not enemy.is_alive)
                        setattr(player, f"{skill}_last_used", now)
                        await player.save()
            if not refusal:
                await record_hit(enemy, user_id, damage_dealt, skill.upper(), enemy_pwr=enemy_pwr, player_pwr=player_pwr)
                if not enemy.is_alive:
                    clear_enemy_recharge_tracker(enemy.instance_id)
                await enemy.save()

        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        burning_cue = " *(Burning...)*" if burned else ""
        text = describe(f"**{enemy.nickname} [{enemy.rarity}]**", damage_dealt) + burning_cue
        if enemy.is_alive:
            await interaction.response.send_message(text)
        else:
            # The kill is already saved: even if Discord refuses these answers, pay everyone and let the raid move on
            try:
                # Paying many contributors can exceed the 3 seconds Discord allows for a first answer
                await interaction.response.defer()
            except Exception:
                log_ignored(logger, "_resolve_skill")
            exp_earned, loot_inline, loot_embed, quest_msg = await settle_kill(player, enemy)
            if int(getattr(enemy, "is_boss", 0)) == 1:
                try:
                    kill_view, kill_bytes = await build_raidboss_kill_narrator_v2(
                        enemy,
                        player.nickname,
                        exp_earned,
                        f"{loot_embed}{quest_msg}".strip(),
                        skill_name=f"/{skill}",
                    )
                    send_kwargs: dict = {"view": kill_view}
                    if kill_bytes is not None:
                        send_kwargs["file"] = discord.File(io.BytesIO(kill_bytes), filename=NARRATOR_CARD_FILENAME)
                    await interaction.followup.send(**send_kwargs)
                except Exception:
                    log_ignored(logger, "_resolve_skill")
            else:
                try:
                    await interaction.followup.send(f"{text}\n☠️ **{enemy.nickname} eliminated!** (+{EMOJI_EXP} {exp_earned} EXP){loot_inline}{quest_msg}")
                except Exception:
                    log_ignored(logger, "_resolve_skill")

        await update_enemy_embed_message(self.bot, enemy, attacker_nick=player.nickname, damage_dealt=damage_dealt, skill_name=f"/{skill}")
        if not enemy.is_alive:
            await notify_enemy_killed(self.bot, enemy, player)

    async def _use_attack_skill(
        self,
        interaction: discord.Interaction,
        target: str,
        skill: str,
        class_name: str,
        atk_mult: float,
        describe,
        *,
        true_damage: bool = False,
    ):
        """Check that the player can use an attack skill here, then strike the target."""
        if await refuse_in_hub(interaction, "Weapons are sheathed here and monsters cannot enter."):
            return

        user_id = str(interaction.user.id)
        player = await Player.create(user_id)

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)
        if getattr(player, "class_name", "") != class_name:
            return await interaction.response.send_message(
                f"❌ Only the {get_class_emoji(class_name)} **[{class_name}]** class can use `/{skill}`.",
                ephemeral=True,
            )

        now = time.time()
        if refusal := skill_refusal(player, skill, now, allow_burn_preview=True):
            return await interaction.response.send_message(refusal, ephemeral=True)

        row_enemy = await find_enemy(interaction, target)

        if not row_enemy:
            return await interaction.response.send_message("❌ No active enemy found with that name or ID in this World!", ephemeral=True)

        enemy_id = row_enemy["instance_id"]
        await self._resolve_skill(
            interaction,
            enemy_id,
            skill,
            now,
            atk_mult=atk_mult,
            describe=describe,
            true_damage=true_damage,
        )

    @app_commands.command(name="slay", description="[WARRIOR] Deal [ATK] x 2 physical damage to a [TARGET]")
    @app_commands.describe(target="Select the active enemy to strike")
    async def slay_slash(self, interaction: discord.Interaction, target: str):
        await self._use_attack_skill(
            interaction,
            target,
            "slay",
            "WARRIOR",
            atk_mult=2.0,
            describe=lambda target, damage: f"🔥 You unleashed `/slay` on {target} dealing **{damage} damage**!",
            true_damage=False,
        )

    @app_commands.command(name="bolt", description="[WIZARD] Deal [ATK] x 3 true damage ignoring [DEF] (10m CD)")
    @app_commands.describe(target="Select the enemy to strike with arcane lightning")
    async def bolt_slash(self, interaction: discord.Interaction, target: str):
        await self._use_attack_skill(
            interaction,
            target,
            "bolt",
            "WIZARD",
            atk_mult=3.0,
            describe=lambda target, damage: f"⚡ You cast `/bolt` on {target} dealing **{damage} arcane damage**!",
            true_damage=True,
        )

    @app_commands.command(name="heal", description="[HEALER] Restore 15% Max [HP] to a [TARGET] ally (10m CD)")
    @app_commands.describe(target="The nickname of the player or ally to heal")
    async def heal_slash(self, interaction: discord.Interaction, target: str):
        guild_id_str = str(interaction.guild_id)
        if await refuse_in_hub(interaction, "Use `/hub_heal` to rest here."):
            return

        user_id = str(interaction.user.id)
        player = await Player.create(user_id)

        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)
        if getattr(player, "class_name", "") != "HEALER":
            return await interaction.response.send_message(
                f"❌ Only the {get_class_emoji('HEALER')} **[HEALER]** class can use `/heal`.",
                ephemeral=True,
            )

        now = time.time()
        if refusal := skill_refusal(player, "heal", now, allow_burn_preview=True):
            return await interaction.response.send_message(refusal, ephemeral=True)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT user_id FROM players WHERE nickname COLLATE NOCASE = ? AND (home_guild_id = ? OR home_guild_id IS NULL)",
                (target, guild_id_str),
            ) as cursor:
                row_player = await cursor.fetchone()

        if row_player:
            target_uid = row_player["user_id"]
            burned_cd = False
            async with lock_players(user_id, target_uid):
                player = await Player.create(user_id)
                target_player = player if target_uid == user_id else await Player.create(target_uid)
                if not target_player.is_alive:
                    refusal = f"❌ **{target_player.nickname}** is {EMOJI_STATUS_KO} **[DOWN]** or **[DEAD]** and cannot be healed until they rise!"
                else:
                    refusal, burned_cd = resolve_skill_cooldown(player, "heal", now)
                if not refusal:
                    heal_amount = int(target_player.hp_max * 0.15)
                    target_player.heal(heal_amount)
                    player.heal_last_used = now
                    async with transaction() as db:
                        await player.save(db)
                        await target_player.save(db)

            if refusal:
                return await interaction.response.send_message(refusal, ephemeral=True)

            heal_view = build_heal_tactical_view(
                player.nickname,
                target_player.nickname,
                heal_amount,
                target_player.hp_current,
                target_player.hp_max,
                burned_cd=burned_cd,
            )
            return await interaction.response.send_message(view=heal_view, ephemeral=True)

        return await interaction.response.send_message("❌ Player not found in this World! You can only heal active allies.", ephemeral=True)

    @app_commands.command(name="taunt", description="[GUARDIAN] Provoke an enemy, forcing it to target only you")
    @app_commands.describe(target="Select the active enemy to provoke")
    async def taunt_slash(self, interaction: discord.Interaction, target: str):
        if await refuse_in_hub(interaction, "Weapons are sheathed here and monsters cannot enter."):
            return

        user_id = str(interaction.user.id)
        player = await Player.create(user_id)

        if not getattr(player, "is_registered", False) or getattr(player, "class_name", "") != "GUARDIAN":
            return await interaction.response.send_message(
                f"❌ Exclusive skill for {get_class_emoji('GUARDIAN')} **[GUARDIAN]**.",
                ephemeral=True,
            )

        taunt_duration = int(get_config().get("taunt_duration_sec", 300))
        now = time.time()
        if refusal := skill_refusal(player, "taunt", now, allow_burn_preview=True):
            return await interaction.response.send_message(refusal, ephemeral=True)

        row_enemy = await find_enemy(interaction, target)

        if not row_enemy:
            return await interaction.response.send_message("❌ Enemy not found in this World!", ephemeral=True)

        enemy_id = row_enemy["instance_id"]
        taunt_expiry = now + taunt_duration
        burned_cd = False

        async with get_entity_lock(f"enemy_{enemy_id}"):
            enemy = await Enemy.create(enemy_id)
            refusal = None if enemy.is_registered and enemy.is_alive else "❌ This enemy has already been eliminated!"
            if not refusal:
                async with get_entity_lock(f"player_{user_id}"):
                    player = await Player.create(user_id)
                    refusal, burned_cd = resolve_skill_cooldown(player, "taunt", now)
                    if not refusal:
                        player.taunt_last_used = now
                        await player.save()
            if not refusal:
                enemy.apply_taunt(user_id, taunt_expiry)
                await enemy.save()

        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        burning_cue = " *(Burning...)*" if burned_cd else ""
        await interaction.response.send_message(
            f"🛡️ You provoked **{enemy.nickname} [{getattr(enemy, 'rarity', 'Common')}]**! It will focus its attacks on you until <t:{int(taunt_expiry)}:R>.{burning_cue}",
            ephemeral=True,
        )

    @app_commands.command(name="target", description="Lock onto an active enemy or clear with [NONE]")
    @app_commands.describe(target="Select an enemy to target or [NONE] to clear")
    async def target_slash(self, interaction: discord.Interaction, target: str):
        if await refuse_in_hub(interaction, "No hostile targets exist here."):
            return

        user_id = str(interaction.user.id)
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)

            if not getattr(player, "is_registered", False):
                return await interaction.response.send_message("❌ You are not registered yet! Use `/initialize` first.", ephemeral=True)

            if target.upper() == "NONE" or target == "[NONE]":
                player.target = None
                await player.save()
                return await interaction.response.send_message("🎯 Target lock cleared. **[TARGET: None]**", ephemeral=True)

            row_enemy = await find_enemy(interaction, target)

            if row_enemy:
                player.target = row_enemy["instance_id"]
                await player.save()
                return await interaction.response.send_message(
                    f"🎯 Locked onto enemy: **[{row_enemy['nickname']} - {row_enemy['rarity']}]** (❤️ {row_enemy['hp_current']}/{row_enemy['hp_max']})",
                    ephemeral=True,
                )

        await interaction.response.send_message("❌ That enemy does not exist or is no longer active in this World!", ephemeral=True)

    @target_slash.autocomplete("target")
    @slay_slash.autocomplete("target")
    @bolt_slash.autocomplete("target")
    async def global_target_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        options = []

        if interaction.command.name == "target":
            options.append(app_commands.Choice(name="🚫 [NONE] (Clear Target)", value="NONE"))

        if not getattr(player, "is_registered", False):
            return options

        guild_id_str = str(interaction.guild_id)
        channel_id_str = str(interaction.channel_id)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT instance_id, nickname, rarity, hp_current, hp_max, spawn_channel_id, dungeon_thread_id FROM active_enemies WHERE hp_current > 0 AND (guild_id = ? OR guild_id IS NULL)",
                (guild_id_str,),
            ) as cursor:
                enemies = await cursor.fetchall()

        for n in enemies:
            d_thread = n["dungeon_thread_id"]
            if d_thread and str(d_thread) != channel_id_str:
                continue

            inst_id = n["instance_id"]
            nickname = n["nickname"]
            rarity = n["rarity"]
            hp_c = n["hp_current"]
            hp_m = n["hp_max"]
            chan_id = n["spawn_channel_id"]

            short_id = inst_id.split("_")[-1] if "_" in inst_id else inst_id[-4:]

            chan_info = ""
            if chan_id and interaction.guild:
                ch = interaction.guild.get_channel_or_thread(int(chan_id))
                if ch:
                    chan_info = f" [#{ch.name}]"

            display_name = f"👾 {nickname} [{rarity}]{chan_info} (❤️ {hp_c}/{hp_m}) • ID: {short_id}"

            if current.lower() in display_name.lower() or current.lower() in nickname.lower() or current.lower() in inst_id.lower():
                options.append(app_commands.Choice(name=display_name[:100], value=inst_id))

        return options[:25]

    @taunt_slash.autocomplete("target")
    async def taunt_autocomplete(self, interaction: discord.Interaction, current: str):
        guild_id_str = str(interaction.guild_id)
        channel_id_str = str(interaction.channel_id)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT instance_id, nickname, rarity, hp_current, hp_max, spawn_channel_id, dungeon_thread_id FROM active_enemies WHERE hp_current > 0 AND (guild_id = ? OR guild_id IS NULL)",
                (guild_id_str,),
            ) as cursor:
                enemies = await cursor.fetchall()

        options = []
        for n in enemies:
            d_thread = n["dungeon_thread_id"]
            if d_thread and str(d_thread) != channel_id_str:
                continue

            inst_id = n["instance_id"]
            nickname = n["nickname"]
            rarity = n["rarity"]
            hp_c = n["hp_current"]
            hp_m = n["hp_max"]
            short_id = inst_id.split("_")[-1] if "_" in inst_id else inst_id[-4:]

            display_name = f"👾 {nickname} [{rarity}] (❤️ {hp_c}/{hp_m}) • ID: {short_id}"
            if current.lower() in display_name.lower() or current.lower() in nickname.lower() or current.lower() in inst_id.lower():
                options.append(app_commands.Choice(name=display_name[:100], value=inst_id))

        return options[:25]

    @heal_slash.autocomplete("target")
    async def heal_autocomplete(self, interaction: discord.Interaction, current: str):
        guild_id_str = str(interaction.guild_id)
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT nickname FROM players WHERE hp_current > 0 AND status = 'ALIVE' AND (home_guild_id = ? OR home_guild_id IS NULL)",
                (guild_id_str,),
            ) as cursor:
                players = await cursor.fetchall()

        return [
            app_commands.Choice(name=f"💚 {p['nickname']}", value=p["nickname"])
            for p in players
            if p["nickname"] and current.lower() in p["nickname"].lower()
        ][:25]

    @app_commands.command(name="enemy", description="[ADMIN] Summon a public enemy visible to everyone in chat")
    @app_commands.describe(enemy_type="Choose which enemy to summon")
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def enemy_slash(self, interaction: discord.Interaction, enemy_type: str):
        guild_id_str = str(interaction.guild_id)
        if await refuse_in_hub(interaction, "Monsters cannot be summoned here."):
            return

        enemies_db = load_json(ENEMIES_FILE)
        if enemy_type not in enemies_db:
            return await interaction.response.send_message("❌ That enemy does not exist in `enemies.json`!", ephemeral=True)

        base_info = enemies_db[enemy_type]
        salt = random.randint(1000, 9999)
        instance_id = f"public_{interaction.channel_id}_{int(time.time())}_{salt}"

        rarity, hp_max, atk, defense = roll_enemy_rarity_and_stats(base_info)

        enemy = await Enemy.create(instance_id)
        enemy.nickname = enemy_type
        enemy.rarity = rarity
        enemy.hp_max = hp_max
        enemy.hp_current = hp_max
        enemy.atk = atk
        enemy.defense = defense
        enemy.taunted_by = None
        enemy.taunt_expire = 0
        enemy.guild_id = guild_id_str
        enemy.spawn_channel_id = str(interaction.channel_id)
        await enemy.save()

        msg = await send_enemy_battle_card(
            interaction,
            enemy,
            bot=self.bot,
            subtitle=base_info.get("description"),
            context_tag="[ENCOUNTER]",
            footer=f"Channel #{interaction.channel.name}",
        )
        await _persist_spawn_message_id(enemy, msg)

    @enemy_slash.autocomplete("enemy_type")
    async def enemy_autocomplete(self, interaction: discord.Interaction, current: str):
        enemies_db = load_json(ENEMIES_FILE)
        return [app_commands.Choice(name=name, value=name) for name in enemies_db.keys() if current.lower() in name.lower()][:25]

    @app_commands.command(name="raidboss", description="[ADMIN] Summon a World Raid Boss for an ARG event")
    @app_commands.describe(boss_type="Choose which World Raid Boss to summon")
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def raidboss_slash(self, interaction: discord.Interaction, boss_type: str):
        guild_id_str = str(interaction.guild_id)
        if await refuse_in_hub(interaction, "Monsters cannot enter this sanctuary."):
            return

        bosses_db = load_json(BOSSES_FILE)
        if boss_type not in bosses_db:
            return await interaction.response.send_message("❌ That Raid Boss does not exist in `bosses.json`!", ephemeral=True)

        base_info = bosses_db[boss_type]
        salt = random.randint(1000, 9999)
        instance_id = f"boss_{interaction.channel_id}_{int(time.time())}_{salt}"
        now = time.time()

        rarity, hp_max, atk, defense = roll_enemy_rarity_and_stats(base_info)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT user_id FROM players WHERE (home_guild_id = ? OR home_guild_id IS NULL) AND status = 'ALIVE' AND hp_current > 0 ORDER BY RANDOM() LIMIT 1",
                (guild_id_str,),
            ) as cursor:
                target_row = await cursor.fetchone()

        target_id = target_row["user_id"] if target_row else None

        enemy = await Enemy.create(instance_id)
        enemy.nickname = boss_type
        enemy.rarity = rarity
        enemy.hp_max = hp_max
        enemy.hp_current = hp_max
        enemy.atk = atk
        enemy.defense = defense
        enemy.is_boss = 1
        enemy.boss_target_id = target_id
        enemy.boss_next_attack = now + float(base_info.get("attack_cooldown", 1800))
        enemy.guild_id = guild_id_str
        enemy.spawn_channel_id = str(interaction.channel_id)
        await enemy.save()

        sent_msg = await send_enemy_battle_card(
            interaction,
            enemy,
            bot=self.bot,
            subtitle=base_info.get("description"),
            context_tag="[RAID BOSS]",
        )
        await _persist_spawn_message_id(enemy, sent_msg)

    @raidboss_slash.autocomplete("boss_type")
    async def raidboss_autocomplete(self, interaction: discord.Interaction, current: str):
        bosses_db = load_json(BOSSES_FILE)
        return [app_commands.Choice(name=name, value=name) for name in bosses_db if current.lower() in name.lower()][:25]

    @app_commands.command(name="reset_enemy", description="[ADMIN] Clear all active enemies and Raid Bosses in this World")
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def reset_enemy_slash(self, interaction: discord.Interaction):
        guild_id_str = str(interaction.guild_id)
        async with open_db(DB_FILE) as db:
            await db.execute("DELETE FROM active_enemies WHERE guild_id = ? OR guild_id IS NULL", (guild_id_str,))
            await db.execute("UPDATE players SET target = NULL WHERE home_guild_id = ? OR home_guild_id IS NULL", (guild_id_str,))
            await db.commit()

        await interaction.response.send_message("🧹 **All active enemies and Raid Bosses in this World have been cleared, and player targets reset!**", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Combat(bot))
