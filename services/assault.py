"""Course of an /assault: guards, Lair Boss, victory and defeat."""
import asyncio
import io
import json
import logging
import random
import time

import discord
from discord.ext import commands

from core.config import load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock, lock_players
from core.logs import log_ignored
from core.paths import ASSAULTS_FILE, DB_FILE, ENEMIES_FILE, ITEMS_FILE, RARITIES_FILE
from core.tasks import run_in_background
from core.telemetry import record_telemetry_event
from core.ui_render import run_render_job
from models.enemy import Enemy
from models.player import Player
from services.assault_ui import (
    ASSAULT_CHART_FILENAME,
    build_assault_defeat_view,
    build_assault_phase2_intro_view,
    build_assault_victory_view,
    render_assault_damage_chart,
)
from services.combat import reward_kill, send_enemy_battle_card, update_enemy_embed_message
from services.purification import get_world_purification_bonuses

logger = logging.getLogger(__name__)

# How long a finished assault thread stays readable before being deleted
VICTORY_THREAD_CLOSE_SEC = 45
DEFEAT_THREAD_CLOSE_SEC = 20


def format_mm_ss(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    m, s = divmod(seconds, 60)
    return f"{m:02d}:{s:02d}"


def get_lair_config(zone: str, lair_id: str) -> dict | None:
    assaults_db = load_json(ASSAULTS_FILE)
    return assaults_db.get(zone, {}).get(lair_id)


async def record_assault_damage(thread_id: str, enemy_instance_id: str, attacker_id: str, damage: float):
    """
    Atomically track damage dealt by each participant:
    1) Per individual mob (to distribute EXP proportionally to % damage dealt to that mob)
    2) Across the entire Assault (for the final DAMAGE CHART and [ESSENCE] pool split)
    """
    if not thread_id or damage <= 0:
        return
    tid = str(thread_id)
    uid = str(attacker_id)
    eid = str(enemy_instance_id)

    async with transaction() as db:
        async with db.execute(
            "SELECT damage_map_json, mob_damage_map_json FROM active_assaults WHERE thread_id = ?",
            (tid,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return

        dmg_map = json.loads(row["damage_map_json"] or "{}")
        mob_dmg_map = json.loads(row["mob_damage_map_json"] or "{}")

        dmg_map[uid] = round(float(dmg_map.get(uid, 0.0)) + float(damage), 2)
        per_mob = mob_dmg_map.get(eid, {})
        per_mob[uid] = round(float(per_mob.get(uid, 0.0)) + float(damage), 2)
        mob_dmg_map[eid] = per_mob

        await db.execute(
            "UPDATE active_assaults SET damage_map_json = ?, mob_damage_map_json = ? WHERE thread_id = ?",
            (json.dumps(dmg_map), json.dumps(mob_dmg_map), tid),
        )


async def process_assault_enemy_death(killer_player: Player, enemy: Enemy) -> tuple[float, str, str, str]:
    """
    Handle rewards when a mob or boss dies inside an /assault:
    - ZERO [ESSENCE] dropped by individual mobs (all [ESSENCE] sits in the Phase 2 victory pool).
    - EXP is split proportionally to each participant's % damage on that mob.
    - Base material drops go exclusively to the Last-Hitter (killer_player).
    Returns (killer_exp_share, loot_inline, loot_embed, quest_msg).
    """
    enemies_db = load_json(ENEMIES_FILE)
    rarities_db = load_json(RARITIES_FILE)

    thread_id = str(getattr(enemy, "dungeon_thread_id", "") or "")
    base_info = enemies_db.get(enemy.nickname, {})
    rarity_data = rarities_db.get(getattr(enemy, "rarity", "Common"), {})

    guild_id_ref = getattr(killer_player, "home_guild_id", None) or getattr(enemy, "guild_id", None)
    purif_bonuses = await get_world_purification_bonuses(guild_id_ref)
    exp_purif_mult = 1.0 + float(purif_bonuses.get("exp_drop_multiplier_bonus", 0.0))

    # For the Lair Boss, EXP and exclusive drops are awarded in finish_assault (Damage Chart)
    if enemy.instance_id.startswith("assault_boss_"):
        _, _, quest_msg = await reward_kill(killer_player.user_id, enemy)
        return 0.0, "", "", quest_msg

    exp_base = float(base_info.get("exp_drop", 2.0))
    total_mob_exp = round(exp_base * float(rarity_data.get("exp_mod", 1.0)) * exp_purif_mult, 2)

    mob_dmg_shares: dict[str, float] = {}
    lair_id = "unknown"
    zone = "forest"
    phase = 1

    if thread_id:
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT lair_id, zone, phase, mob_damage_map_json FROM active_assaults WHERE thread_id = ?",
                (thread_id,),
            ) as cur:
                a_row = await cur.fetchone()
            if a_row:
                lair_id = a_row["lair_id"]
                zone = a_row["zone"]
                phase = int(a_row["phase"] or 1)
                all_mob_dmg = json.loads(a_row["mob_damage_map_json"] or "{}")
                mob_dmg_shares = all_mob_dmg.get(enemy.instance_id, {})

    killer_uid = str(killer_player.user_id)
    total_mob_dmg = sum(float(v) for v in mob_dmg_shares.values())
    ratios = {str(uid): float(dmg) / total_mob_dmg for uid, dmg in mob_dmg_shares.items()} if total_mob_dmg > 0 else {killer_uid: 1.0}
    ratios.setdefault(killer_uid, 0.0)
    killer_exp_gained = 0.0
    exp_distribution_notes = []
    loot_obtained = []
    quest_msg = ""

    for uid, ratio in ratios.items():
        is_killer = uid == killer_uid
        exp_share = round(total_mob_exp * ratio, 2)
        if exp_share <= 0 and not is_killer:
            continue
        # Base material drops and quest progress go exclusively to the Last-Hitter
        drops = base_info.get("drops", []) if is_killer else ()
        try:
            player, loot, player_quest_msg = await reward_kill(uid, enemy, exp_share, drops=drops, count_for_quests=is_killer)
        except Exception:
            logger.exception("Could not reward player %s for enemy %s", uid, enemy.instance_id)
            continue
        if player.is_registered and exp_share > 0:
            exp_distribution_notes.append(f"{player.nickname}: +{exp_share} EXP ({int(round(ratio * 100))}%)")
        if is_killer:
            killer_exp_gained = exp_share
            quest_msg = player_quest_msg
            for item_name, qty in loot:
                loot_obtained.append(f"{qty}x {item_name}" if qty > 1 else item_name)
                record_telemetry_event(
                    "RESOURCE_FLOW",
                    uid,
                    {"resource": item_name, "amount": qty, "direction": "EARN", "source": "ASSAULT_MOB_DROP"},
                )

    record_telemetry_event(
        "ASSAULT_MOB_KILL",
        killer_player.user_id,
        {
            "thread_id": thread_id,
            "lair_id": lair_id,
            "zone": zone,
            "phase": phase,
            "mob_name": enemy.nickname,
            "exp_total": total_mob_exp,
            "loot_last_hit": loot_obtained,
        },
    )

    exp_split_str = f" *(Proportional EXP: {', '.join(exp_distribution_notes)})*" if len(exp_distribution_notes) > 1 else ""
    loot_inline = f" | 🎯 Last-Hit Loot ({killer_player.nickname}): {', '.join(loot_obtained)}{exp_split_str}" if loot_obtained else exp_split_str
    loot_embed = f"\n🎯 **Last-Hit Loot ({killer_player.nickname}):** {', '.join(loot_obtained)}" if loot_obtained else ""
    if exp_split_str:
        loot_embed += f"\n📊 {exp_split_str}"

    return killer_exp_gained, loot_inline, loot_embed, quest_msg


async def notify_assault_enemy_killed(bot: commands.Bot, enemy: Enemy, killer_player: Player | None = None):
    """
    Called after killing an enemy inside an /assault:
    1) Phase 2 Lair Boss -> End the Assault in VICTORY and render the DAMAGE CHART.
    2) Phase 2 Support Minion -> Reduce or break the Boss's defensive shield / regen aura.
    3) Final Phase 1 Entrance Guard -> Automatically launch Phase 2 (Boss + 2 Minions).
    """
    thread_id = str(getattr(enemy, "dungeon_thread_id", "") or "")
    if not thread_id:
        return

    # Case 1: Lair Boss defeated -> VICTORY
    if enemy.instance_id.startswith("assault_boss_"):
        await finish_assault(bot, thread_id, outcome="VICTORY", last_hitter=killer_player)
        return

    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT * FROM active_assaults WHERE thread_id = ?", (thread_id,)) as cur:
            a_row = await cur.fetchone()
        if not a_row:
            return
        assault_data = dict(a_row)

    lair_cfg = get_lair_config(assault_data["zone"], assault_data["lair_id"])
    if not lair_cfg:
        return

    # Case 2: Phase 2 support minion defeated -> weaken or shatter Boss aura
    if enemy.instance_id.startswith("assault_minion_"):
        boss_id = assault_data.get("boss_instance_id")
        p2_cfg = lair_cfg.get("phase_2_boss", {})
        minion_cfgs = p2_cfg.get("minions", [])
        m_cfg = minion_cfgs[0] if minion_cfgs else {}
        aura_type = m_cfg.get("boss_aura_type", "DEF_SHIELD")
        aura_val = float(m_cfg.get("boss_aura_value", 10))
        base_boss_def = float(p2_cfg.get("def", 3))

        # Count under the boss lock: with two minions killed together, the last count must also be the last saved
        async with get_entity_lock(f"enemy_{boss_id}"):
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT count(*) FROM active_enemies WHERE dungeon_thread_id = ? AND instance_id LIKE 'assault_minion_%' AND hp_current > 0 AND instance_id != ?",
                    (thread_id, enemy.instance_id),
                ) as cur:
                    rem_minions = (await cur.fetchone())[0]
            if boss_id and aura_type == "DEF_SHIELD":
                boss_enemy = await Enemy.create(boss_id)
                if boss_enemy.is_registered and boss_enemy.is_alive:
                    boss_enemy.defense = round(base_boss_def + (rem_minions * aura_val), 1)
                    await boss_enemy.save()

        if boss_id and aura_type == "DEF_SHIELD":
            try:
                await update_enemy_embed_message(bot, boss_enemy)
            except Exception:
                log_ignored(logger, "notify_assault_enemy_killed")

        try:
            thread = bot.get_channel(int(thread_id)) or await bot.fetch_channel(int(thread_id))
            if thread:
                if aura_type == "DEF_SHIELD":
                    new_def = round(base_boss_def + (rem_minions * aura_val), 1)
                    if rem_minions > 0:
                        await thread.send(
                            f"🛡️ **[BOSS SHIELD WEAKENED]** A **{enemy.nickname}** has fallen! "
                            f"**{p2_cfg.get('name')}** drops to **`{new_def} DEF`** ({rem_minions} minion remaining)!"
                        )
                    else:
                        await thread.send(
                            f"💥 **[BOSS SHIELD SHATTERED!]** All **{enemy.nickname}** units have been eliminated! "
                            f"**{p2_cfg.get('name')}** is now unshielded (**`{new_def} DEF`**)!"
                        )
                elif aura_type == "REGEN":
                    if rem_minions > 0:
                        await thread.send(
                            f"🌿 **[REGEN AURA HALVED]** A **{enemy.nickname}** has been defeated! "
                            f"Boss regeneration drops to **`+{int(rem_minions * aura_val)} HP/cycle`**!"
                        )
                    else:
                        await thread.send(
                            f"💥 **[REGEN AURA BROKEN!]** All **{enemy.nickname}** units have been eliminated! "
                            f"**{p2_cfg.get('name')}** can no longer regenerate HP!"
                        )
        except Exception:
            log_ignored(logger, "notify_assault_enemy_killed")
        return

    # Case 3: Phase 1 guard defeated -> launch Phase 2 when all guards are gone
    if int(assault_data.get("phase", 1)) == 1:
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT count(*) FROM active_enemies WHERE dungeon_thread_id = ? AND hp_current > 0 AND instance_id != ?",
                (thread_id, enemy.instance_id),
            ) as cur:
                rem_guards = (await cur.fetchone())[0]

        if rem_guards == 0:
            await start_assault_phase_2(bot, thread_id)


def _build_raid_enemy(instance_id: str, thread_id: str, guild_id: str, name: str, rarity: str, hp: float, atk: float, defense: float, is_boss: int = 0) -> Enemy:
    """Prepare an enemy belonging to an /assault thread, without saving it."""
    enemy = Enemy(instance_id)
    enemy.nickname, enemy.rarity, enemy.is_boss = name, rarity, is_boss
    enemy.hp_max = enemy.hp_current = hp
    enemy.atk, enemy.defense = atk, defense
    enemy.spawn_channel_id = enemy.dungeon_thread_id = thread_id
    enemy.spawn_time = time.time()
    enemy.guild_id = guild_id
    return enemy


async def _show_raid_enemy(
    bot: commands.Bot,
    thread: discord.Thread,
    enemy: Enemy,
    *,
    subtitle: str | None = None,
    context_tag: str | None = None,
    footer: str | None = None,
):
    """Post an already saved enemy via Wave 4B V2 card. If Discord refuses, the raid goes on: skills still reach it."""
    try:
        message = await send_enemy_battle_card(
            thread,
            enemy,
            bot=bot,
            subtitle=subtitle,
            context_tag=context_tag,
            footer=footer,
        )
        if message is not None and getattr(message, "id", None) is not None:
            enemy.spawn_message_id = str(message.id)
            await enemy.save()
    except Exception:
        log_ignored(logger, "_show_raid_enemy")


async def start_assault_phase_2(bot: commands.Bot, thread_id: str):
    """Launch Assault Phase 2: spawn the Lair Boss and its support minions."""
    tid = str(thread_id)
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT * FROM active_assaults WHERE thread_id = ?", (tid,)) as cur:
            row = await cur.fetchone()
    if not row:
        return
    assault_data = dict(row)
    boss_inst_id = f"assault_boss_{tid}"

    lair_cfg = get_lair_config(assault_data["zone"], assault_data["lair_id"])
    if not lair_cfg:
        return

    participants = json.loads(assault_data.get("participants_json") or "[]")
    party_size = max(1, len(participants))
    mode = assault_data.get("mode", "SOLO")
    guild_id_str = str(assault_data["guild_id"])

    p2_cfg = lair_cfg.get("phase_2_boss", {})
    boss_name = p2_cfg.get("name", "[ASSAULT-BOSS]")
    if mode == "SOLO" or party_size == 1:
        boss_hp_max = float(p2_cfg.get("hp_solo", 95))
    else:
        boss_hp_max = float(p2_cfg.get("hp_party_base", 140)) + max(0, party_size - 2) * float(p2_cfg.get("hp_per_extra_member", 45))

    boss_atk = float(p2_cfg.get("atk", 8))
    base_boss_def = float(p2_cfg.get("def", 3))
    atk_interval = int(p2_cfg.get("attack_interval_sec", 15))

    minion_cfgs = p2_cfg.get("minions", [])
    m_cfg = minion_cfgs[0] if minion_cfgs else {}
    minion_name = m_cfg.get("mob_name", "Guard")
    minion_count = int(m_cfg.get("count", 2))
    minion_hp = float(m_cfg.get("hp", 20))
    minion_atk = float(m_cfg.get("atk", 4))
    minion_def = float(m_cfg.get("def", 0))
    aura_type = m_cfg.get("boss_aura_type", "DEF_SHIELD")
    aura_val = float(m_cfg.get("boss_aura_value", 10))
    aura_desc = m_cfg.get("aura_description", "Support aura active on the Boss")

    initial_boss_def = round(base_boss_def + (minion_count * aura_val if aura_type == "DEF_SHIELD" else 0.0), 1)
    now = time.time()
    rem_sec = max(0, assault_data["expire_time"] - now)

    minions = [
        _build_raid_enemy(f"assault_minion_{tid}_{idx}", tid, guild_id_str, minion_name, "Guard", minion_hp, minion_atk, minion_def)
        for idx in range(1, minion_count + 1)
    ]
    # is_boss = 2: unlimited auto-attacks, periodic strikes handled by assault_monitor_loop
    boss_enemy = _build_raid_enemy(boss_inst_id, tid, guild_id_str, boss_name, "Lair Boss", boss_hp_max, boss_atk, initial_boss_def, is_boss=2)
    boss_enemy.boss_target_id = random.choice(participants) if participants else None
    boss_enemy.boss_next_attack = now + atk_interval

    # The phase change and its enemies are saved together, before any message: a raid must never be left without its boss
    async with transaction() as db:
        cur = await db.execute(
            "UPDATE active_assaults SET phase = 2, boss_instance_id = ? WHERE thread_id = ? AND phase = 1",
            (boss_inst_id, tid),
        )
        if not cur.rowcount:
            return
        for enemy in (*minions, boss_enemy):
            await enemy.save(db)

    try:
        thread = bot.get_channel(int(tid)) or await bot.fetch_channel(int(tid))
    except Exception:
        log_ignored(logger, "start_assault_phase_2")
        return

    phase2_view = build_assault_phase2_intro_view(
        lair_cfg,
        assault_data["lair_id"],
        boss_name,
        minion_name,
        minion_count,
        atk_interval,
        aura_desc,
        rem_sec,
        expire_time=float(assault_data["expire_time"]),
    )
    try:
        await thread.send(view=phase2_view)
    except Exception:
        log_ignored(logger, "start_assault_phase_2")

    for idx, minion in enumerate(minions, start=1):
        await _show_raid_enemy(
            bot,
            thread,
            minion,
            subtitle=f"Aura Link: {aura_desc}",
            context_tag=f"[SUPPORT MINION #{idx}]",
        )

    await _show_raid_enemy(
        bot,
        thread,
        boss_enemy,
        subtitle=f"Strikes every {atk_interval}s (Next <t:{int(boss_enemy.boss_next_attack)}:R>). Aura: {aura_desc}",
        context_tag="[LAIR LORD]",
        footer="Phase 2 • Lair Lord",
    )


async def _delete_thread_later(thread: discord.Thread, delay: float):
    await asyncio.sleep(delay)
    try:
        await thread.delete()
    except Exception:
        log_ignored(logger, "finish_assault")


def _split_victory_rewards(players: dict[str, Player], participants: list[str], assault_data: dict, rewards_cfg: dict, bonuses: dict, last_hit_uid: str | None) -> dict:
    """Add the victory rewards to the loaded players (without saving them) and return the figures for the report."""
    dmg_map = json.loads(assault_data.get("damage_map_json") or "{}")
    is_solo = assault_data.get("mode", "SOLO") == "SOLO" or len(participants) <= 1
    base_pool = int(rewards_cfg.get("total_essence_pool_solo", 20) if is_solo else rewards_cfg.get("total_essence_pool_party", 45))
    essence_pool = max(1, int(round(base_pool * (1.0 + float(bonuses.get("essence_drop_multiplier_bonus", 0.0))))))
    exp_pool = round(float(rewards_cfg.get("boss_exp", 12.0)) * (1.0 + float(bonuses.get("exp_drop_multiplier_bonus", 0.0))), 2)

    # Damage share across all participants
    total_dmg = sum(float(dmg_map.get(uid, 0.0)) for uid in participants)
    if total_dmg <= 0:
        total_dmg = float(len(participants) or 1)
        shares = {uid: 1.0 / len(participants) for uid in participants}
    else:
        shares = {uid: float(dmg_map.get(uid, 0.0)) / total_dmg for uid in participants}
    ranking = sorted(participants, key=lambda uid: shares[uid], reverse=True)

    # The rounding remainder goes to the top damage dealer
    essence = {uid: int(round(essence_pool * shares[uid])) for uid in ranking}
    if ranking:
        essence[ranking[0]] = max(0, essence[ranking[0]] + essence_pool - sum(essence.values()))

    members = []
    earned = []  # (user_id, resource, amount, source)
    for rank, uid in enumerate(ranking, start=1):
        player = players[uid]
        exp_gain = round(exp_pool * shares[uid], 2)
        if player.is_registered:
            if player.add_item("[ESSENCE]", "[ESSENCES]", essence[uid]):
                earned.append((uid, "[ESSENCE]", essence[uid], "ASSAULT_VICTORY"))
            player.add_exp(exp_gain)

        pct = round(shares[uid] * 100.0, 1)
        name = player.nickname if player.is_registered else f"Player-{uid[-4:]}"
        class_name = str(player.class_name or "UNKNOWN") if player.is_registered else "UNKNOWN"
        dmg_val = round(float(dmg_map.get(uid, 0.0)), 1)
        members.append(
            {
                "rank": rank,
                "user_id": uid,
                "nickname": name,
                "class_name": class_name,
                "damage": dmg_val,
                "share_pct": pct,
                "essence": int(essence[uid]),
                "exp": exp_gain,
                "is_mvp": rank == 1,
            }
        )

    # Exclusive Boss drops awarded to the Last-Hitter
    items_db = load_json(ITEMS_FILE)
    boss_drops = []
    last_hitter = players.get(last_hit_uid or (ranking[0] if ranking else ""))
    if last_hitter and last_hitter.is_registered:
        for drop in rewards_cfg.get("exclusive_drops", []):
            if random.randint(1, 100) <= int(drop.get("chance", 0)):
                item_name = drop["item"]
                qty = random.randint(int(drop.get("min_amount", 1)), int(drop.get("max_amount", 1)))
                if last_hitter.add_item(item_name, items_db.get(item_name, {}).get("type", "[MATERIAL]"), qty):
                    boss_drops.append(f"{qty}x {item_name}")
                    earned.append((last_hitter.user_id, item_name, qty, "ASSAULT_BOSS_DROP"))

    return {
        "essence_pool": essence_pool,
        "exp_pool": exp_pool,
        "total_dmg": total_dmg,
        "shares": shares,
        "members": members,
        "earned": earned,
        "boss_drops": boss_drops,
        "last_hitter": last_hitter,
    }


async def finish_assault(bot: commands.Bot, thread_id: str, outcome: str, last_hitter: Player | None = None):
    """
    Conclude an /assault. Call it without holding any lock; calling it twice is harmless.
    - outcome == 'VICTORY': distribute [ESSENCE] pool & Boss EXP by total % damage share,
      grant exclusive Boss drops to the Last-Hitter, and render the DAMAGE CHART.
    - outcome in ('WIPE', 'TIMEOUT'): ZERO [ESSENCE] gained and close the raid.
    The thread is deleted later by a background task.
    """
    tid = str(thread_id)
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT * FROM active_assaults WHERE thread_id = ?", (tid,)) as cur:
            row = await cur.fetchone()
    if not row:
        return

    participants = [str(uid) for uid in json.loads(row["participants_json"] or "[]")]
    lair_cfg = get_lair_config(row["zone"], row["lair_id"]) or {}
    last_hit_uid = str(last_hitter.user_id) if last_hitter else None
    bonuses = await get_world_purification_bonuses(str(row["guild_id"]))
    victory = None

    # Ending the raid and paying everyone is a single step: either all of it is saved or none
    async with lock_players(*participants, *([last_hit_uid] if last_hit_uid else [])):
        players = {uid: await Player.create(uid) for uid in {*participants, *([last_hit_uid] if last_hit_uid else [])}}
        async with transaction() as db:
            async with db.execute("SELECT * FROM active_assaults WHERE thread_id = ?", (tid,)) as cur:
                row = await cur.fetchone()
            if not row:
                return
            assault_data = dict(row)

            await db.execute("DELETE FROM active_assaults WHERE thread_id = ?", (tid,))
            await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ?", (tid,))
            await db.execute("UPDATE players SET active_assault_thread_id = NULL, target = NULL WHERE active_assault_thread_id = ?", (tid,))
            if outcome == "VICTORY":
                victory = _split_victory_rewards(players, participants, assault_data, lair_cfg.get("rewards", {}), bonuses, last_hit_uid)
                for player in players.values():
                    if player.is_registered:
                        await player.save(db)

    zone = assault_data["zone"]
    lair_id = assault_data["lair_id"]
    mode = assault_data.get("mode", "SOLO")
    started_at = float(assault_data.get("started_at") or time.time())
    duration_sec = max(1, int(round(time.time() - started_at)))
    lair_name = lair_cfg.get("name", lair_id)

    try:
        thread = bot.get_channel(int(tid)) or await bot.fetch_channel(int(tid))
    except Exception:
        thread = None

    if victory:
        for uid, resource, amount, source in victory["earned"]:
            record_telemetry_event("RESOURCE_FLOW", uid, {"resource": resource, "amount": amount, "direction": "EARN", "source": source})

        boss_drops_obtained = victory["boss_drops"]
        lh_player = victory["last_hitter"]
        lh_nick = lh_player.nickname if lh_player else "Hero"
        chart_data = {
            "lair_name": lair_name,
            "zone": zone,
            "mode": mode,
            "duration_sec": duration_sec,
            "essence_pool": victory["essence_pool"],
            "exp_pool": victory["exp_pool"],
            "total_damage": round(victory["total_dmg"], 1),
            "members": victory["members"],
            "last_hitter": lh_nick,
            "boss_drops": boss_drops_obtained,
        }

        record_telemetry_event(
            "ASSAULT_END_VICTORY",
            lh_player.user_id if lh_player else "SYSTEM",
            {
                "thread_id": tid,
                "lair_id": lair_id,
                "zone": zone,
                "mode": mode,
                "party_size": len(participants),
                "duration_sec": duration_sec,
                "total_essence_pool": victory["essence_pool"],
                "total_damage": round(victory["total_dmg"], 1),
                "damage_shares": {u: round(share * 100.0, 1) for u, share in victory["shares"].items()},
                "boss_drops": boss_drops_obtained,
            },
            guild_id=assault_data["guild_id"],
        )

        if thread:
            try:
                chart_bytes = await run_render_job(render_assault_damage_chart, chart_data, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering assault damage chart for thread %s", tid)
                chart_bytes = None

            victory_view = build_assault_victory_view(chart_data, chart_bytes, close_sec=VICTORY_THREAD_CLOSE_SEC)
            send_kwargs: dict = {"view": victory_view}
            if chart_bytes is not None:
                send_kwargs["file"] = discord.File(io.BytesIO(chart_bytes), filename=ASSAULT_CHART_FILENAME)
            try:
                await thread.send(**send_kwargs)
            except Exception:
                log_ignored(logger, "finish_assault")
            run_in_background(_delete_thread_later(thread, VICTORY_THREAD_CLOSE_SEC), f"close assault {tid}")
    else:
        # DEFEAT (WIPE or TIMEOUT) -> ZERO [ESSENCE] GAINED (zero Pillow)
        record_telemetry_event(
            "ASSAULT_END_DEFEAT",
            participants[0] if participants else "SYSTEM",
            {
                "thread_id": tid,
                "lair_id": lair_id,
                "zone": zone,
                "mode": mode,
                "party_size": len(participants),
                "duration_sec": duration_sec,
                "reason": outcome,
                "phase_reached": int(assault_data.get("phase", 1)),
            },
            guild_id=assault_data["guild_id"],
        )

        if thread:
            defeat_view = build_assault_defeat_view(lair_name, outcome, DEFEAT_THREAD_CLOSE_SEC)
            try:
                await thread.send(view=defeat_view)
            except Exception:
                log_ignored(logger, "finish_assault")
            run_in_background(_delete_thread_later(thread, DEFEAT_THREAD_CLOSE_SEC), f"close assault {tid}")
