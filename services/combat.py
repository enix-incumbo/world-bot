"""Damage, kills, rewards and the battle message of an enemy."""
import json
import logging
import random
import time
from types import SimpleNamespace

import discord
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import BOSSES_FILE, DB_FILE, ENEMIES_FILE, ITEMS_FILE, RARITIES_FILE
from core.telemetry import record_cooldown_friction, record_telemetry_event, track_combat_engagement
from core.ui import EMOJI_BOSS, EMOJI_ESSENCE, EMOJI_EXP, EMOJI_HP, EMOJI_WILD_ENEMY, get_health_color, get_uncanny_footer, render_bar
from core.ui_render import fmt_num
from models.dungeon import DungeonInstance
from models.enemy import Enemy
from models.player import Player
from services.agency import (
    apply_combat_defense,
    apply_combat_offense,
    can_burn_cooldown,
    clear_enemy_recharge_tracker,
    recharge_from_combat,
    try_burn_auto_attack_limit,
    try_burn_cooldown,
)
from services.combat_ui import build_enemy_tactical_components, build_raidboss_tactical_view
from services.down import check_player_can_act, send_down_prompt
from services.purification import get_world_purification_bonuses
from services.ui_v2 import v2_edit_or_replace

logger = logging.getLogger(__name__)

# Throttling registry for battle embed edits (prevents HTTP 429 under 20-30 concurrent players)
_LAST_EMBED_EDIT: dict[str, float] = {}


async def notify_dungeon_enemy_killed(bot: commands.Bot, enemy: Enemy):
    """If the defeated enemy belonged to a Dungeon room (combat or mini-boss), unlock room navigation."""
    dungeon_thread_id = getattr(enemy, "dungeon_thread_id", None)
    if not dungeon_thread_id:
        return

    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT count(*) FROM active_enemies WHERE dungeon_thread_id = ? AND hp_current > 0 AND instance_id != ?",
            (dungeon_thread_id, enemy.instance_id),
        ) as cur:
            remaining = (await cur.fetchone())[0]

    if remaining > 0:
        return

    instance = await DungeonInstance.create(str(dungeon_thread_id))
    if not instance.is_registered:
        return

    instance.room_cleared = 1
    await instance.save()

    try:
        from services.dungeon import unlock_dungeon_room_choices
        await unlock_dungeon_room_choices(bot, instance)
    except Exception:
        logger.exception("Error unlocking dungeon room post-combat")


async def _build_raidboss_embed(enemy: Enemy, action_note: str | None = None) -> discord.Embed:
    """Build the 3-field World Raid Boss embed (preserving 🎯 LOCKED AGGRO)."""
    bosses_db = load_json(BOSSES_FILE)
    base_info = bosses_db.get(enemy.nickname, {})
    rarity_str = getattr(enemy, "rarity", "Common")
    target_name = "None (All K.O.!)"
    if enemy.boss_target_id:
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT nickname FROM players WHERE user_id = ?", (enemy.boss_target_id,)) as cursor:
                nick_row = await cursor.fetchone()
                if nick_row:
                    target_name = nick_row["nickname"]

    desc_prefix = f"> {action_note}\n\n" if action_note else f"> *{base_info.get('description', '')}*\n\n"
    bar_boss = render_bar(enemy.hp_current, enemy.hp_max, 14)
    embed = discord.Embed(
        title=f"{EMOJI_BOSS} [RAID ANOMALY] // {enemy.nickname} [{rarity_str}] {EMOJI_BOSS}",
        description=f"{desc_prefix}⚠️ **WORLD THREAT:** Normal strikes bounce off its shell. Use class skills, taunt deflection, and coordinated healing.",
        color=0x9B59B6,
    )
    embed.add_field(name="BOSS VITALITY", value=f"❤️ {bar_boss} `{enemy.hp_current} / {enemy.hp_max} HP`", inline=False)
    embed.add_field(name="PARAMETERS", value=f"⚔️ **ATK:** `{enemy.atk}` • 🛡️ **DEF:** `{enemy.defense}`", inline=True)
    embed.add_field(
        name="🎯 LOCKED AGGRO",
        value=f"👤 **{target_name}**\n⏳ Next Periodic Strike: <t:{int(enemy.boss_next_attack)}:R>",
        inline=False,
    )
    embed.set_footer(text=get_uncanny_footer("THE TERMINAL MONITORS THE RAID PULSE"))
    return embed


async def _persist_spawn_message_id(enemy: Enemy, updated_msg: discord.Message | None) -> None:
    """Persist a replacement spawn_message_id without calling enemy.save() outside lock."""
    if updated_msg is None or getattr(updated_msg, "id", None) is None:
        return
    new_id = str(updated_msg.id)
    if new_id == str(getattr(enemy, "spawn_message_id", "") or ""):
        return
    enemy.spawn_message_id = new_id
    async with open_db(DB_FILE) as db:
        await db.execute(
            "UPDATE active_enemies SET spawn_message_id = ? WHERE instance_id = ?",
            (new_id, str(enemy.instance_id)),
        )
        await db.commit()


async def send_enemy_battle_card(
    target,
    enemy: Enemy,
    *,
    bot,
    subtitle: str | None = None,
    ephemeral: bool = False,
    context_tag: str | None = None,
    footer: str | None = None,
):
    """Send a zero-Pillow Archetype C Components V2 enemy or World Raid Boss card."""
    is_world_raidboss = int(getattr(enemy, "is_boss", 0)) == 1
    if is_world_raidboss:
        view = await build_raidboss_tactical_view(enemy, subtitle=subtitle, footer=footer)
    else:
        view = EnemyBattleV2View(
            enemy.instance_id,
            enemy.nickname,
            enemy=enemy,
            subtitle=subtitle,
            context_tag=context_tag,
            footer=footer,
        )

    is_interaction = hasattr(target, "response") and hasattr(target, "followup")
    if is_interaction:
        if target.response.is_done():
            return await target.followup.send(view=view, ephemeral=ephemeral)
        await target.response.send_message(view=view, ephemeral=ephemeral)
        orig_fn = getattr(target, "original_response", None)
        return await orig_fn() if callable(orig_fn) else None

    return await target.send(view=view)


async def update_enemy_embed_message(
    bot: commands.Bot,
    enemy: Enemy,
    attacker_nick: str | None = None,
    damage_dealt: float = 0.0,
    skill_name: str | None = None,
):
    """Update an active enemy's live V2 tactical card with rate-limit throttling."""
    if not enemy.spawn_channel_id or not enemy.spawn_message_id:
        return

    now = time.time()
    if enemy.is_alive:
        last_edit = _LAST_EMBED_EDIT.get(enemy.instance_id, 0.0)
        if now - last_edit < 1.2:
            return
        _LAST_EMBED_EDIT[enemy.instance_id] = now
    else:
        _LAST_EMBED_EDIT.pop(enemy.instance_id, None)

    try:
        channel_id = int(enemy.spawn_channel_id)
        message_id = int(enemy.spawn_message_id)
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        if not channel:
            return
        try:
            message = await channel.fetch_message(message_id)
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) != 404:
                raise
            message = None

        is_world_raidboss = int(getattr(enemy, "is_boss", 0)) == 1

        if not enemy.is_alive:
            desc = f"**{attacker_nick or 'A hero'}** dealt the finishing blow"
            if skill_name:
                desc += f" with `{skill_name}`"
            desc += "."

            if is_world_raidboss:
                view = await build_raidboss_tactical_view(
                    enemy,
                    action_note=desc,
                    state="terminated",
                    footer="Target eliminated",
                )
            else:
                view = EnemyBattleV2View(
                    enemy.instance_id,
                    enemy.nickname,
                    enemy=enemy,
                    state="terminated",
                    action_note=desc,
                    button_disabled=True,
                    button_label="[TERMINATED]",
                    footer="Target eliminated",
                )
            await v2_edit_or_replace(
                message,
                view,
                channel=channel,
                delete_legacy_on_replace=True,
            )
        else:
            action_str = (
                f"**{attacker_nick}** deals **{fmt_num(damage_dealt)} damage** with `{skill_name}`."
                if skill_name and attacker_nick
                else "The clash continues."
            )

            # World Raid Boss (is_boss == 1): ZERO buttons, preserves [LOCKED AGGRO]
            if is_world_raidboss:
                view = await build_raidboss_tactical_view(enemy, action_note=action_str)
            else:
                view = EnemyBattleV2View(
                    enemy.instance_id,
                    enemy.nickname,
                    enemy=enemy,
                    action_note=action_str,
                )
            updated_msg = await v2_edit_or_replace(
                message,
                view,
                channel=channel,
                delete_legacy_on_replace=True,
            )
            await _persist_spawn_message_id(enemy, updated_msg)
    except Exception:
        log_ignored(logger, "update_enemy_embed_message")


async def record_wild_enemy_damage(instance_id: str, user_id: str, damage: float, thread_id: str | None = None):
    """Track per-player damage on wild/event/dungeon enemies and enroll players into active [EVENT] threads."""
    if damage <= 0 or not instance_id or not user_id:
        return
    async with open_db(DB_FILE) as db:
        await db.execute(
            """
            INSERT INTO enemy_damage_logs (instance_id, user_id, damage)
            VALUES (?, ?, ?)
            ON CONFLICT(instance_id, user_id) DO UPDATE SET damage = damage + excluded.damage
            """,
            (str(instance_id), str(user_id), float(damage)),
        )
        if str(instance_id).startswith("event_") and thread_id:
            async with db.execute(
                "SELECT participants_json FROM active_wild_events WHERE thread_id = ?",
                (str(thread_id),),
            ) as cur:
                row = await cur.fetchone()
            if row:
                try:
                    parts = json.loads(row["participants_json"] or "[]")
                except Exception:
                    parts = []
                if str(user_id) not in parts:
                    parts.append(str(user_id))
                    await db.execute(
                        "UPDATE active_wild_events SET participants_json = ? WHERE thread_id = ?",
                        (json.dumps(parts), str(thread_id)),
                    )
        await db.commit()


def skill_refusal(player: Player, skill: str, now: float, *, allow_burn_preview: bool = False) -> str | None:
    """
    Explain why a player cannot use a class skill now, or return None. Check it once to answer early and again
    under the player's lock right before using the skill: two commands sent together must not both pass.
    """
    if not player.is_alive:
        return f"❌ You cannot use `/{skill}` in your current state!"
    ready_at = getattr(player, f"{skill}_last_used") + int(get_config()[f"{skill}_cooldown_sec"])
    if now < ready_at:
        rem = ready_at - now
        if allow_burn_preview and can_burn_cooldown(player, rem):
            return None
        record_cooldown_friction(skill, player.user_id, rem)
        return f"⏳ `/{skill}` is on **Cooldown**! Ready <t:{int(ready_at)}:R>."
    return None


def resolve_skill_cooldown(player: Player, skill: str, now: float) -> tuple[str | None, bool]:
    """Check a class skill cooldown under the player's lock, burning [STRUGGLE] if on CD and affordable.

    Returns (refusal_message_or_none, did_burn_cooldown).
    """
    if not player.is_alive:
        return f"❌ You cannot use `/{skill}` in your current state!", False
    ready_at = getattr(player, f"{skill}_last_used") + int(get_config()[f"{skill}_cooldown_sec"])
    if now < ready_at:
        rem = ready_at - now
        if try_burn_cooldown(player, rem, f"skill_{skill}"):
            return None, True
        record_cooldown_friction(skill, player.user_id, rem)
        return f"⏳ `/{skill}` is on **Cooldown**! Ready <t:{int(ready_at)}:R>.", False
    return None, False


async def cleanup_expired_wild_enemies_on_boot(now: float | None = None) -> list[dict]:
    """Atomically purge expired wild enemies (despawn_at IS NOT NULL AND despawn_at < now) on boot."""
    cutoff = time.time() if now is None else float(now)
    expired_rows: list[dict] = []

    async with transaction() as db:
        async with db.execute(
            """
            SELECT instance_id, nickname, rarity, hp_max, atk, def, guild_id, spawn_channel_id, spawn_message_id
            FROM active_enemies
            WHERE despawn_at IS NOT NULL AND despawn_at < ?
            """,
            (cutoff,),
        ) as cur:
            expired_rows = [dict(r) for r in await cur.fetchall()]

        if expired_rows:
            ids = [str(r["instance_id"]) for r in expired_rows]
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"DELETE FROM active_enemies WHERE instance_id IN ({placeholders})", chunk)
                await db.execute(f"DELETE FROM enemy_attack_logs WHERE instance_id IN ({placeholders})", chunk)
                await db.execute(f"DELETE FROM enemy_damage_logs WHERE instance_id IN ({placeholders})", chunk)
                await db.execute(f"UPDATE players SET target = NULL WHERE target IN ({placeholders})", chunk)

    for row in expired_rows:
        eid = str(row["instance_id"])
        _LAST_EMBED_EDIT.pop(eid, None)
        clear_enemy_recharge_tracker(eid)

    if expired_rows:
        logger.info("Boot zombie cleanup removed %d expired wild enemy instance(s).", len(expired_rows))
    return expired_rows


async def record_hit(
    enemy: Enemy,
    user_id: str,
    damage: float,
    source: str,
    enemy_pwr: float | None = None,
    player_pwr: float | None = None,
):
    """Log one player's damage on an enemy, used to share the rewards and for playtest telemetry."""
    if not enemy.instance_id.startswith("assault_"):
        await record_wild_enemy_damage(enemy.instance_id, user_id, damage, enemy.dungeon_thread_id)
    elif enemy.dungeon_thread_id:
        from services.assault import record_assault_damage
        await record_assault_damage(str(enemy.dungeon_thread_id), enemy.instance_id, user_id, damage)

    track_combat_engagement(
        instance_id=enemy.instance_id,
        mob_name=enemy.nickname,
        rarity=enemy.rarity,
        user_id=user_id,
        damage=damage,
        attack_source=source,
        is_kill=not enemy.is_alive,
        is_boss=bool(enemy.is_boss),
        enemy_pwr=enemy_pwr,
        player_pwr=player_pwr,
        guild_id=enemy.guild_id,
    )


async def notify_enemy_killed(bot: commands.Bot, enemy: Enemy, killer: Player):
    """Let the Assault or Dungeon the enemy belonged to move on."""
    if enemy.instance_id.startswith("assault_"):
        from services.assault import notify_assault_enemy_killed
        await notify_assault_enemy_killed(bot, enemy, killer_player=killer)
    else:
        await notify_dungeon_enemy_killed(bot, enemy)


async def reward_kill(
    user_id: str,
    enemy: Enemy,
    exp: float = 0.0,
    essence: int = 0,
    drops: list[dict] | tuple = (),
    count_for_quests: bool = True,
) -> tuple[Player, list[tuple[str, int]], str]:
    """
    Give one player their share of a kill, under that player's lock only: call it without holding any lock.
    `drops` are catalog entries to roll. Returns (player, [(item, amount), ...], quest_msg).
    """
    items_db = load_json(ITEMS_FILE)
    loot = []
    quest_msg = ""
    async with get_entity_lock(f"player_{user_id}"):
        player = await Player.create(user_id)
        if not player.is_registered:
            return player, loot, quest_msg
        if exp > 0:
            player.add_exp(exp)
        if essence > 0:
            player.add_item("[ESSENCE]", "[ESSENCES]", essence)
        for drop in drops:
            if random.randint(1, 100) <= drop.get("chance", 0):
                qty = random.randint(drop.get("min_amount", 1), drop.get("max_amount", 1))
                if player.add_item(drop["item"], items_db.get(drop["item"], {}).get("type", "[MATERIAL]"), qty):
                    loot.append((drop["item"], qty))
        if player.target in (enemy.instance_id, enemy.nickname):
            player.target = None
        if count_for_quests:
            quest_msg = await player.progress_quest("kill", enemy.nickname, 1)
        await player.save()
    await player.pay_party_members()
    return player, loot, quest_msg


async def settle_kill(killer: Player, enemy: Enemy) -> tuple[float, str, str, str]:
    """
    Pay everyone who contributed to a kill. Call it once, after saving the dead enemy and releasing every lock.
    Returns (killer_exp, loot_inline, loot_embed, quest_msg).
    """
    clear_enemy_recharge_tracker(enemy.instance_id)
    if enemy.instance_id.startswith("assault_"):
        from services.assault import process_assault_enemy_death
        return await process_assault_enemy_death(killer, enemy)
    return await process_enemy_death(killer, enemy)


async def process_enemy_death(killer: Player, enemy: Enemy) -> tuple[float, str, str, str]:
    """
    Distribute EXP and [ESSENCE] proportionally to each contributor's % damage dealt,
    and award physical material drops exclusively to the Last-Hitter (killer).
    """
    enemies_db = load_json(ENEMIES_FILE)
    bosses_db = load_json(BOSSES_FILE)
    rarities_db = load_json(RARITIES_FILE)

    base_info = enemies_db.get(enemy.nickname) or bosses_db.get(enemy.nickname, {})
    rarity_data = rarities_db.get(getattr(enemy, "rarity", "Common"), {})

    guild_id_ref = getattr(killer, "home_guild_id", None) or getattr(enemy, "guild_id", None)
    purif_bonuses = await get_world_purification_bonuses(guild_id_ref)
    exp_purif_mult = 1.0 + float(purif_bonuses.get("exp_drop_multiplier_bonus", 0.0))
    ess_purif_mult = 1.0 + float(purif_bonuses.get("essence_drop_multiplier_bonus", 0.0))

    exp_base = base_info.get("exp_drop", 25.0 if getattr(enemy, "is_boss", 0) else 0.0)
    total_exp_pool = round(exp_base * float(rarity_data.get("exp_mod", 1.0)) * exp_purif_mult, 2)

    base_essence = base_info.get("essence_drop", random.randint(1, 2))
    raw_essence = float(base_essence) * float(rarity_data.get("exp_mod", 1.0)) * ess_purif_mult
    total_essence_pool = int(raw_essence) + (1 if random.random() < (raw_essence - int(raw_essence)) else 0)

    # Read and clear damage logs for this enemy instance
    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT user_id, damage FROM enemy_damage_logs WHERE instance_id = ?",
            (str(enemy.instance_id),),
        ) as cur:
            dmg_rows = await cur.fetchall()
        await db.execute(
            "DELETE FROM enemy_damage_logs WHERE instance_id = ?",
            (str(enemy.instance_id),),
        )
        await db.commit()

    dmg_map = {str(r["user_id"]): float(r["damage"]) for r in dmg_rows if float(r["damage"]) > 0}
    killer_uid = str(killer.user_id)
    if not dmg_map:
        dmg_map = {killer_uid: max(1.0, float(getattr(enemy, "hp_max", 1.0)))}
    elif killer_uid not in dmg_map:
        dmg_map[killer_uid] = 1.0

    total_dmg = sum(dmg_map.values())
    killer_exp_earned = 0.0
    loot_obtained = []
    quest_msg = ""
    split_contributions = []

    for uid, d_val in dmg_map.items():
        ratio = d_val / total_dmg
        p_exp = round(total_exp_pool * ratio, 2)
        if len(dmg_map) == 1:
            p_ess = total_essence_pool
        else:
            raw_p_ess = float(total_essence_pool) * ratio
            p_ess = int(raw_p_ess) + (1 if random.random() < (raw_p_ess - int(raw_p_ess)) else 0)

        # Physical drops go 100% exclusively to the Last-Hitter
        drops = base_info.get("drops", []) if uid == killer_uid else ()
        try:
            player, loot, player_quest_msg = await reward_kill(uid, enemy, p_exp, p_ess, drops)
        except Exception:
            logger.exception("Could not reward player %s for enemy %s", uid, enemy.instance_id)
            continue
        if not player.is_registered:
            continue

        if p_ess > 0:
            record_telemetry_event("RESOURCE_FLOW", uid, {"resource": "[ESSENCE]", "amount": p_ess, "direction": "EARN", "source": "MOB_DROP"})
        split_contributions.append(f"• **{player.nickname}** (`{int(round(ratio * 100))}%` DMG): `+{p_exp} EXP`, `+{p_ess} [ESSENCE]`")
        if uid == killer_uid:
            killer_exp_earned = p_exp
            quest_msg = player_quest_msg
            if p_ess > 0:
                loot_obtained.append(f"{EMOJI_ESSENCE} {p_ess}x [ESSENCE]")
            loot_obtained += [f"{qty}x {item}" if qty > 1 else item for item, qty in loot]

    loot_inline = f" | 🎒 Drop (Last-Hit): {', '.join(loot_obtained)}" if loot_obtained else ""
    loot_embed = f"\n🎒 **Loot (Last-Hit — {killer.nickname}):** {', '.join(loot_obtained)}" if loot_obtained else ""
    if len(dmg_map) > 1 and split_contributions:
        loot_embed += "\n\n📊 **Damage Share (`EXP` & `[ESSENCE]`):**\n" + "\n".join(split_contributions)

    return killer_exp_earned, loot_inline, loot_embed, quest_msg


async def _execute_strike(enemy_instance_id: str, enemy_name: str, attacker_id: str) -> SimpleNamespace:
    """
    Resolve one attack and the counterattack under the enemy lock, without calling Discord.
    `refusal` explains why nothing happened; `gone` and `attacker_down` tell the two special cases apart.
    """
    result = SimpleNamespace(
        refusal=None,
        gone=False,
        attacker_down=False,
        attacker=None,
        damage=0.0,
        target=None,
        damage_taken=0.0,
        burned_offense=False,
        burned_defense=False,
        hp_healed=0.0,
    )
    items_db = load_json(ITEMS_FILE)

    async with get_entity_lock(f"enemy_{enemy_instance_id}"):
        enemy = result.enemy = await Enemy.create(enemy_instance_id)

        if not enemy.is_registered or enemy.hp_max == 0 or not enemy.is_alive:
            result.gone = True
            result.refusal = "❌ **This enemy has already been eliminated!**"
            return result

        # World Raid Bosses (is_boss == 1) reject physical auto-attacks
        if enemy.is_boss == 1:
            result.refusal = "❌ Physical auto-attacks bounce off a World Raid Boss! Use class skills (`/slay`, `/bolt`)!"
            return result

        async with get_entity_lock(f"player_{attacker_id}"):
            attacker = result.attacker = await Player.create(attacker_id)
            if not attacker.is_alive:
                result.attacker_down = True
                return result

            # Only Assault Lair Bosses (is_boss == 2) bypass max_auto_attacks
            burned_limit = False
            if enemy.is_boss != 2:
                max_attacks = int(load_json(ENEMIES_FILE).get(enemy_name, {}).get("max_auto_attacks", 999))
                if await enemy.get_attacks_used(attacker_id) >= max_attacks:
                    burned_limit = try_burn_auto_attack_limit(attacker)
                    if not burned_limit:
                        result.refusal = f"❌ You have exhausted your {max_attacks} auto-attacks against this target! Use tactical skills like `/slay` or `/bolt`."
                        return result

            if enemy.is_boss != 2:
                await enemy.add_attack_used(attacker_id)

            base_atk = attacker.get_total_atk(items_db)
            eff_atk, offense_triggered, hp_healed = apply_combat_offense(
                attacker,
                base_atk,
                allow_auto_flare=not burned_limit,
            )
            result.damage = enemy.take_damage(eff_atk)
            result.burned_offense = bool(burned_limit or offense_triggered)
            result.hp_healed = hp_healed

            player_pwr = attacker.get_power(items_db)
            enemy_pwr = enemy.get_power()
            recharge_from_combat(attacker, enemy, result.damage, items_db, is_kill=not enemy.is_alive)
            await attacker.save()

        await record_hit(enemy, attacker_id, result.damage, "AUTO_ATTACK", enemy_pwr=enemy_pwr, player_pwr=player_pwr)

        # Enemy counterattack
        if enemy.is_alive:
            counter_target_id = await enemy.get_active_taunter(time.time()) or attacker_id
            async with get_entity_lock(f"player_{counter_target_id}"):
                target_player = result.target = await Player.create(counter_target_id)
                hp_before = target_player.hp_current
                def_val = target_player.get_total_def(items_db)
                eff_enemy_atk, def_burned = apply_combat_defense(target_player, enemy.atk, def_val)
                result.damage_taken = target_player.take_damage(eff_enemy_atk, def_val)
                result.burned_defense = def_burned
                await target_player.save()
                if target_player.is_down and hp_before > 0:
                    record_telemetry_event(
                        "PLAYER_DOWN",
                        counter_target_id,
                        {
                            "mob_name": enemy_name,
                            "rarity": enemy.rarity,
                            "damage_taken": result.damage_taken,
                            "was_oneshot": result.damage_taken >= target_player.hp_max,
                        },
                    )
        else:
            clear_enemy_recharge_tracker(enemy.instance_id)

        await enemy.save()
    return result


class EnemyBattleV2View(discord.ui.LayoutView):
    """Persistent zero-Pillow Archetype C Components V2 view for an active enemy instance."""

    def __init__(
        self,
        enemy_instance_id: str,
        enemy_name: str,
        *,
        enemy: Enemy | None = None,
        subtitle: str | None = None,
        action_note: str | None = None,
        target_player_summary: str | None = None,
        context_tag: str | None = None,
        footer: str | None = None,
        state: str = "active",
        button_disabled: bool = False,
        button_label: str = "[ATTACK]",
    ):
        super().__init__(timeout=None)
        self.enemy_instance_id = str(enemy_instance_id)
        self.enemy_name = str(enemy_name)

        self.btn_attack = discord.ui.Button(
            label=button_label,
            style=discord.ButtonStyle.secondary if button_disabled else discord.ButtonStyle.danger,
            custom_id=f"enemy_atk:{self.enemy_instance_id}"[:100],
            disabled=button_disabled,
        )
        self.btn_attack.callback = self.attack_button

        children, accent = build_enemy_tactical_components(
            enemy,
            nickname=enemy.nickname if enemy is not None else self.enemy_name,
            instance_id=self.enemy_instance_id,
            subtitle=subtitle,
            action_note=action_note,
            target_player_summary=target_player_summary,
            context_tag=context_tag,
            footer=footer,
            state=state,
            action_rows=[discord.ui.ActionRow(self.btn_attack)],
        )
        self.container = discord.ui.Container(*children, accent_color=accent)
        self.add_item(self.container)
        if button_disabled:
            self.stop()

    async def _strike(self, attacker_id: str) -> SimpleNamespace:
        return await _execute_strike(self.enemy_instance_id, self.enemy_name, attacker_id)

    async def attack_button(self, interaction: discord.Interaction):
        attacker_id = str(interaction.user.id)
        player_check = await Player.create(attacker_id)
        if not await check_player_can_act(interaction, player_check):
            return

        await interaction.response.defer()
        hit = await self._strike(attacker_id)
        enemy, attacker = hit.enemy, hit.attacker

        if hit.attacker_down:
            await check_player_can_act(interaction, attacker)
            return

        if hit.gone:
            self.stop()
            dead_view = EnemyBattleV2View(
                self.enemy_instance_id,
                self.enemy_name,
                enemy=enemy if (enemy is not None and getattr(enemy, "hp_max", 0) > 0) else None,
                state="terminated",
                action_note="Target has already been eliminated.",
                button_disabled=True,
                button_label="[TERMINATED]",
                footer="Target offline",
            )
            try:
                await v2_edit_or_replace(
                    interaction.message,
                    dead_view,
                    channel=getattr(interaction, "channel", None),
                    delete_legacy_on_replace=True,
                )
            except Exception:
                log_ignored(logger, "attack_button")

        if hit.refusal:
            return await interaction.followup.send(hit.refusal, ephemeral=True)

        offense_cue = " *(Burning...)*" if hit.burned_offense else ""
        defense_cue = " *(Burning...)*" if hit.burned_defense else ""

        if not enemy.is_alive:
            self.stop()
            exp_earned, _, loot_embed, quest_msg = await settle_kill(attacker, enemy)
            _LAST_EMBED_EDIT.pop(self.enemy_instance_id, None)
            async with open_db(DB_FILE) as db:
                await db.execute(
                    "UPDATE players SET target = NULL WHERE target = ? OR target = ?",
                    (self.enemy_instance_id, self.enemy_name),
                )
                await db.commit()

            defeated_view = EnemyBattleV2View(
                self.enemy_instance_id,
                self.enemy_name,
                enemy=enemy,
                state="terminated",
                action_note=(
                    f"**{attacker.nickname}** delivered the finishing blow.{offense_cue}\n"
                    f"**+{fmt_num(exp_earned)} [EXP]**{loot_embed}{quest_msg}"
                ),
                button_disabled=True,
                button_label="[TERMINATED]",
                footer=f"Decisive blow: {attacker.nickname}",
            )
            try:
                await v2_edit_or_replace(
                    interaction.message,
                    defeated_view,
                    channel=getattr(interaction, "channel", None),
                    delete_legacy_on_replace=True,
                )
            except Exception:
                log_ignored(logger, "attack_button")

            await notify_enemy_killed(interaction.client, enemy, attacker)
            return

        target_player, damage_dealt, damage_taken = hit.target, hit.damage, hit.damage_taken
        now = time.time()
        should_edit = (now - _LAST_EMBED_EDIT.get(self.enemy_instance_id, 0.0)) >= 1.2
        if should_edit:
            _LAST_EMBED_EDIT[self.enemy_instance_id] = now

        taunt_text = (
            f"\n**[TAUNT]** Guardian **{target_player.nickname}** intercepts for **{fmt_num(damage_taken)} damage**.{defense_cue}"
            if target_player.user_id != attacker_id
            else f"\nCounterattack hits **{target_player.nickname}** for **{fmt_num(damage_taken)} damage**.{defense_cue}"
        )

        if should_edit:
            target_summary = (
                f"**[HP]** {target_player.nickname} "
                f"`{render_bar(target_player.hp_current, target_player.hp_max, 10)}` "
                f"`{fmt_num(target_player.hp_current)} / {fmt_num(target_player.hp_max)}`"
            )
            updated_view = EnemyBattleV2View(
                self.enemy_instance_id,
                self.enemy_name,
                enemy=enemy,
                action_note=f"**{attacker.nickname}** deals **{fmt_num(damage_dealt)} damage**.{offense_cue}{taunt_text}",
                target_player_summary=target_summary,
            )
            try:
                edited_msg = await v2_edit_or_replace(
                    interaction.message,
                    updated_view,
                    channel=getattr(interaction, "channel", None),
                    delete_legacy_on_replace=True,
                )
                await _persist_spawn_message_id(enemy, edited_msg)
            except Exception:
                log_ignored(logger, "attack_button")
        else:
            await interaction.followup.send(
                f"You strike **{self.enemy_name}** for **{fmt_num(damage_dealt)} damage**.{offense_cue} "
                f"([HP] `{fmt_num(enemy.hp_current)} / {fmt_num(enemy.hp_max)}`){taunt_text}",
                ephemeral=True,
            )

        if target_player.is_down and target_player.user_id == attacker_id:
            await send_down_prompt(interaction, target_player, ephemeral=True, bot=interaction.client)


class EnemyBattleView(discord.ui.View):
    """Temporary legacy V1 battle view kept for Wave 5 callers (dungeon/expedition/assault)."""
    def __init__(self, user_id: str, enemy_instance_id: str, enemy_name: str):
        super().__init__(timeout=None)
        self.enemy_instance_id = str(enemy_instance_id)
        self.enemy_name = enemy_name

        self.btn_attack = discord.ui.Button(
            label="Attack ⚔️",
            style=discord.ButtonStyle.danger,
            custom_id=f"enemy_atk:{self.enemy_instance_id}"[:100],
        )
        self.btn_attack.callback = self.attack_button
        self.add_item(self.btn_attack)

    async def _strike(self, attacker_id: str) -> SimpleNamespace:
        return await _execute_strike(self.enemy_instance_id, self.enemy_name, attacker_id)

    async def attack_button(self, interaction: discord.Interaction):
        attacker_id = str(interaction.user.id)
        player_check = await Player.create(attacker_id)
        if not await check_player_can_act(interaction, player_check):
            return

        await interaction.response.defer()
        hit = await self._strike(attacker_id)
        enemy, attacker = hit.enemy, hit.attacker

        if hit.attacker_down:
            await check_player_can_act(interaction, attacker)
            return

        if hit.gone:
            self.btn_attack.disabled = True
            self.btn_attack.label = "Defeated / Removed 💀"
            self.btn_attack.style = discord.ButtonStyle.secondary
            try:
                await interaction.message.edit(view=self)
            except Exception:
                log_ignored(logger, "attack_button")

        if hit.refusal:
            return await interaction.followup.send(hit.refusal, ephemeral=True)

        offense_cue = " *(Burning...)*" if hit.burned_offense else ""
        defense_cue = " *(Burning...)*" if hit.burned_defense else ""

        if not enemy.is_alive:
            self.stop()
            exp_earned, _, loot_embed, quest_msg = await settle_kill(attacker, enemy)
            _LAST_EMBED_EDIT.pop(self.enemy_instance_id, None)
            async with open_db(DB_FILE) as db:
                await db.execute(
                    "UPDATE players SET target = NULL WHERE target = ? OR target = ?",
                    (self.enemy_instance_id, self.enemy_name),
                )
                await db.commit()

            self.btn_attack.disabled = True
            self.btn_attack.label = "Terminated 💀"
            self.btn_attack.style = discord.ButtonStyle.secondary

            embed_defeated = discord.Embed(
                title=f"💀 [TARGET TERMINATED] // {self.enemy_name} [{getattr(enemy, 'rarity', 'Common')}]",
                description=(
                    f"💥 **{attacker.nickname}** delivered the finishing blow!{offense_cue}\n\n"
                    f"☠️ **The target has collapsed.**\n{EMOJI_EXP} **+{exp_earned} EXP**{loot_embed}{quest_msg}"
                ),
                color=0x2A2B2E,
            )
            embed_defeated.add_field(name="TARGET VITALITY", value=f"❤️ {render_bar(0, enemy.hp_max, 12)} `0.0 / {enemy.hp_max} HP`", inline=False)
            embed_defeated.set_footer(text=get_uncanny_footer(f"DECISIVE BLOW: {attacker.nickname.upper()}"))
            try:
                await interaction.message.edit(embed=embed_defeated, view=self)
            except Exception:
                log_ignored(logger, "attack_button")

            await notify_enemy_killed(interaction.client, enemy, attacker)
            return

        target_player, damage_dealt, damage_taken = hit.target, hit.damage, hit.damage_taken
        now = time.time()
        should_edit_embed = (now - _LAST_EMBED_EDIT.get(self.enemy_instance_id, 0.0)) >= 1.2
        if should_edit_embed:
            _LAST_EMBED_EDIT[self.enemy_instance_id] = now

        taunt_text = (
            f"\n🛡️ **[TAUNT DEFLECTION]** The monster is forced to strike Guardian **{target_player.nickname}** for **{damage_taken} damage**!{defense_cue}"
            if target_player.user_id != attacker_id
            else f"\n🐾 The monster counterattacks **{target_player.nickname}** for **{damage_taken} damage**!{defense_cue}"
        )

        if should_edit_embed:
            combat_icon = EMOJI_BOSS if getattr(enemy, "is_boss", 0) else EMOJI_WILD_ENEMY
            embed_upd = discord.Embed(
                title=f"{combat_icon} [BATTLE LOG] // {self.enemy_name} [{getattr(enemy, 'rarity', 'Common')}]",
                description=f"> ⚔️ **{attacker.nickname}** deals **{damage_dealt} damage**!{offense_cue}{taunt_text}",
                color=get_health_color(enemy.hp_current, enemy.hp_max),
            )
            bar_enemy = render_bar(enemy.hp_current, enemy.hp_max, 10)
            bar_player = render_bar(target_player.hp_current, target_player.hp_max, 10)
            embed_upd.add_field(name=f"❤️ [HP] {self.enemy_name}", value=f"{bar_enemy} `{enemy.hp_current} / {enemy.hp_max}`", inline=True)
            embed_upd.add_field(name=f"{EMOJI_HP} [HP] {target_player.nickname}", value=f"{bar_player} `{target_player.hp_current} / {target_player.hp_max}`", inline=True)
            embed_upd.add_field(name="[STATUS] COMBAT", value=f"⚔️ [ATK] ENEMY: `{enemy.atk}` • 🛡️ [DEF] ENEMY: `{enemy.defense}`", inline=False)
            embed_upd.set_footer(text=get_uncanny_footer("ENGAGE ACTIVE // SYNCHRONIZED-[MEMORY]"))
            try:
                await interaction.message.edit(embed=embed_upd, view=self)
            except Exception:
                log_ignored(logger, "attack_button")
        else:
            await interaction.followup.send(
                f"⚔️ You strike **{self.enemy_name}** for **{damage_dealt} damage**!{offense_cue} (❤️ `{enemy.hp_current}/{enemy.hp_max}`){taunt_text}",
                ephemeral=True,
            )

        # Immediately present STRUGGLE / GIVE UP (Components V2) if the attacker went [DOWN]
        if target_player.is_down and target_player.user_id == attacker_id:
            await send_down_prompt(interaction, target_player, ephemeral=True, bot=interaction.client)
