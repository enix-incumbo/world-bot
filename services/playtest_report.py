"""JSON report of a playtest, with balance warnings."""
import asyncio
import datetime
import json
import os
import time

from core.config import get_config
from core.database import open_db
from core.paths import DB_FILE, project_path

PLAYTESTS_DIR = project_path("playtests")
ARCHIVE_DIR = os.path.join(PLAYTESTS_DIR, "archive")

# ==============================================================================
# ANALYTICS ENGINE & JSON PLAYTEST REPORT GENERATOR
# ==============================================================================


async def generate_playtest_report(guild_id: str, session_id: str | None = None) -> tuple[dict, str, str]:
    """
    Compile the full analytics report of a World's playtest, by default its latest one (Active TTK, 10-20 player Mob Contention Index,
    KPI Balance Warnings, Assault & Pet Survivor telemetry) and export both
    `playtests/latest_playtest_report_<guild_id>.json` and an archived timestamped copy.
    Returns (report_dict, latest_path, archive_path).
    """
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    async with open_db(DB_FILE) as db:
        if session_id:
            async with db.execute("SELECT * FROM playtest_sessions WHERE session_id = ? AND guild_id = ?", (session_id, guild_id)) as cur:
                session_row = await cur.fetchone()
        else:
            async with db.execute("SELECT * FROM playtest_sessions WHERE guild_id = ? ORDER BY started_at DESC LIMIT 1", (guild_id,)) as cur:
                session_row = await cur.fetchone()

        if session_row:
            s_id = session_row["session_id"]
            s_name = session_row["session_name"] or s_id
            started_at = float(session_row["started_at"] or time.time())
            ended_at = float(session_row["ended_at"] or time.time())
        else:
            s_id = "MANUAL_EXPORT"
            s_name = "Manual_Export_Session"
            started_at = time.time() - 600
            ended_at = time.time()

        duration_min = round(max(0.5, (ended_at - started_at) / 60.0), 1)
        duration_hours = max(0.1, duration_min / 60.0)

        async with db.execute("SELECT * FROM telemetry_events WHERE session_id = ? ORDER BY timestamp ASC", (s_id,)) as cur:
            events_rows = await cur.fetchall()

        async with db.execute("SELECT * FROM anomalies_log WHERE session_id = ? ORDER BY timestamp ASC", (s_id,)) as cur:
            anomalies_rows = await cur.fetchall()

        async with db.execute(
            "SELECT * FROM playtest_feedbacks WHERE session_id = ? OR (? = 'MANUAL_EXPORT') ORDER BY timestamp ASC",
            (s_id, s_id),
        ) as cur:
            feedback_rows = await cur.fetchall()

    # --- 1. Aggregate Combat, Economy, Cooldowns, Assaults, and Survivor ---
    testers_set = set()
    total_battles = 0
    player_downs = 0
    ttk_by_enemy: dict[str, list[float]] = {}
    hits_by_enemy: dict[str, list[int]] = {}
    battles_by_enemy: dict[str, int] = {}
    downs_by_enemy: dict[str, int] = {}
    enemy_rarity_map: dict[str, str] = {}
    oneshot_enemies: set[str] = set()

    auto_attack_dmg = 0.0
    skill_dmg = 0.0
    skill_dmg_by_name: dict[str, float] = {}

    cd_rejections_gt_10s: dict[str, int] = {}

    essence_earned = 0
    essence_spent = 0
    wood_gathered = 0
    stone_gathered = 0
    building_donations: dict[str, int] = {}
    mob_spawns_count = 0

    survivor_runs_started = 0
    survivor_durations_min: list[float] = []
    survivor_boss_encounters = 0
    survivor_boss_victories = 0
    survivor_boss_by_stage: dict[str, dict[str, int]] = {}
    perk_picks: dict[str, int] = {}

    assaults_started = 0
    assault_solo_runs = 0
    assault_party_runs = 0
    assault_lair_stats: dict[str, dict[str, int]] = {}
    assault_win_durations_by_lair: dict[str, list[float]] = {}
    assault_all_durations: list[float] = []
    assault_defeat_causes: dict[str, int] = {"WIPE": 0, "TIMEOUT": 0}
    assault_boss_active_dmg = 0.0
    assault_taunt_interceptions = 0
    assault_mobs_killed = 0
    assault_mobs_killed_by_lair: dict[str, int] = {}
    assault_mobs_killed_by_phase: dict[str, int] = {}
    assault_mob_exp_total = 0.0

    # Combat PWR tracking (dedup by instance_id / (instance_id, user_id))
    enemy_pwr_by_instance: dict[str, float] = {}
    seen_pwr_pairs: set[tuple[str, str]] = set()
    enemy_pwr_vs_player_pwr_buckets: dict[str, int] = {"<0.75x": 0, "0.75-1.0x": 0, ">=1.0x": 0}
    pwr_fallback_idx = 0

    # Agency & [STRUGGLE] tracking (session-only observables)
    user_active_agency_users: set[str] = set()
    awakened_users: set[str] = set()
    user_cap_history: dict[str, list[float]] = {}
    user_burns_count: dict[str, int] = {}
    user_combat_hits: dict[str, int] = {}
    user_recharge_attempts: dict[str, int] = {}

    agency_awakenings_total = 0
    agency_awakenings_by_trigger: dict[str, int] = {"level_2": 0, "forced_down": 0}
    agency_confiscations_total = 0
    agency_mode_toggles_total = 0
    agency_mode_toggles_to: dict[str, int] = {"AUTO": 0, "MANUAL": 0}
    struggle_burns_count = 0
    total_struggle_burned = 0.0
    struggle_burns_by_reason: dict[str, int] = {}
    struggle_burned_amount_by_reason: dict[str, float] = {}
    struggle_recharges_count = 0
    total_struggle_recharged = 0.0
    struggle_recharges_by_source: dict[str, int] = {"combat": 0, "down_rise": 0}
    struggle_recharge_amount_by_source: dict[str, float] = {}
    struggle_recharges_skipped_total = 0
    struggle_recharges_skipped_by_reason: dict[str, int] = {
        "weak_mob": 0,
        "enemy_budget_exhausted": 0,
        "down_below_40pct": 0,
        "at_cap": 0,
    }
    max_observed_cap = 0.0

    # Progression & World events tracking
    player_level_ups = 0
    level_ups_by_level: dict[str, int] = {}
    quests_completed = 0
    quests_completed_by_name: dict[str, int] = {}
    items_crafted_total = 0
    crafting_actions = 0
    items_crafted_by_name: dict[str, int] = {}
    dungeon_events: dict[str, int] = {
        "ENTER": 0,
        "ROOM_CLEAR": 0,
        "MINI_BOSS_KILL": 0,
        "CHEST": 0,
        "EXIT": 0,
        "TIMEOUT_EXPIRED": 0,
    }
    explorations_ended: dict[str, int] = {
        "DUNGEON_FOUND": 0,
        "TRAIL_LOOT": 0,
        "CANCELLED": 0,
    }
    expedition_events: dict[str, int] = {
        "START": 0,
        "STAGE_ADVANCE": 0,
        "DISASTER_REACT": 0,
        "VICTORY": 0,
        "DEFEAT": 0,
    }
    pet_gacha_pulls = 0
    pet_gacha_duplicates = 0
    pet_gacha_by_tier: dict[str, int] = {}
    pet_duels_completed = 0
    pet_duel_total_wager_pot = 0
    npc_interactions_total = 0
    npc_interactions_by_npc: dict[str, int] = {}
    npc_interactions_by_action: dict[str, int] = {}

    def _record_combat_pwr(p_data: dict, user_key: str) -> None:
        nonlocal pwr_fallback_idx
        e_pwr_raw = p_data.get("enemy_pwr")
        if e_pwr_raw is None:
            return
        e_pwr = float(e_pwr_raw)
        inst_id = str(p_data.get("instance_id") or "")
        if inst_id:
            if inst_id not in enemy_pwr_by_instance:
                enemy_pwr_by_instance[inst_id] = e_pwr
        else:
            pwr_fallback_idx += 1
            enemy_pwr_by_instance[f"__unknown_{pwr_fallback_idx}"] = e_pwr

        p_pwr_raw = p_data.get("player_pwr")
        if p_pwr_raw is not None and float(p_pwr_raw) > 0:
            p_pwr = float(p_pwr_raw)
            if inst_id:
                pair_key = (inst_id, str(user_key))
                if pair_key in seen_pwr_pairs:
                    return
                seen_pwr_pairs.add(pair_key)
            ratio = e_pwr / max(1.0, p_pwr)
            if ratio < 0.75:
                enemy_pwr_vs_player_pwr_buckets["<0.75x"] += 1
            elif ratio < 1.0:
                enemy_pwr_vs_player_pwr_buckets["0.75-1.0x"] += 1
            else:
                enemy_pwr_vs_player_pwr_buckets[">=1.0x"] += 1

    def _record_cap(user_key: str, cap_raw) -> None:
        nonlocal max_observed_cap
        if cap_raw is None or not user_key or user_key == "SYSTEM":
            return
        cap_val = float(cap_raw)
        user_cap_history.setdefault(user_key, []).append(cap_val)
        if cap_val > max_observed_cap:
            max_observed_cap = cap_val

    for r in events_rows:
        uid = r["user_id"]
        if uid and uid != "SYSTEM":
            testers_set.add(uid)
        etype = r["event_type"]
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except Exception:
            payload = {}

        if etype == "COMBAT_HIT":
            dmg = float(payload.get("damage", 0.0))
            auto_attack_dmg += dmg
            if uid and uid != "SYSTEM":
                user_combat_hits[uid] = user_combat_hits.get(uid, 0) + 1
            _record_combat_pwr(payload, str(uid or "SYSTEM"))
        elif etype == "SKILL_USE":
            dmg = float(payload.get("damage", 0.0))
            sname = payload.get("attack_source", "SKILL")
            if dmg > 0:
                skill_dmg += dmg
                skill_dmg_by_name[sname] = skill_dmg_by_name.get(sname, 0.0) + dmg
            if uid and uid != "SYSTEM":
                user_combat_hits[uid] = user_combat_hits.get(uid, 0) + 1
            _record_combat_pwr(payload, str(uid or "SYSTEM"))
        elif etype == "MOB_KILLED":
            total_battles += 1
            m_name = payload.get("mob_name", "Enemy")
            m_rar = payload.get("rarity", "Common")
            label = f"{m_name} [{m_rar}]"
            enemy_rarity_map[label] = m_rar
            battles_by_enemy[label] = battles_by_enemy.get(label, 0) + 1
            ttk_by_enemy.setdefault(label, []).append(float(payload.get("active_ttk_sec", 5.0)))
            hits_by_enemy.setdefault(label, []).append(int(payload.get("hits_to_kill", 1)))
            _record_combat_pwr(payload, str(uid or "SYSTEM"))
        elif etype == "PLAYER_DOWN":
            player_downs += 1
            m_name = payload.get("mob_name", "Enemy")
            m_rar = payload.get("rarity", "Common")
            label = f"{m_name} [{m_rar}]"
            enemy_rarity_map[label] = m_rar
            downs_by_enemy[label] = downs_by_enemy.get(label, 0) + 1
            battles_by_enemy[label] = battles_by_enemy.get(label, 0) + 1
            if payload.get("was_oneshot"):
                oneshot_enemies.add(label)
        elif etype == "MOB_SPAWN":
            mob_spawns_count += int(payload.get("count", 1))
        elif etype == "COOLDOWN_BLOCKED":
            rem = float(payload.get("remaining_sec", 0.0))
            if rem > 10.0:
                cmd = payload.get("command", "unknown")
                cd_rejections_gt_10s[cmd] = cd_rejections_gt_10s.get(cmd, 0) + 1
        elif etype == "RESOURCE_FLOW":
            res = payload.get("resource", "")
            amt = int(payload.get("amount", 0))
            flow = payload.get("direction", "EARN")
            if res == "[ESSENCE]":
                if flow == "EARN":
                    essence_earned += amt
                elif flow == "SPEND":
                    essence_spent += amt
            elif res == "[WOOD]" and flow == "EARN":
                wood_gathered += amt
            elif res == "[STONE]" and flow == "EARN":
                stone_gathered += amt
            if payload.get("source") == "BUILDING_DONATION":
                building_donations[res] = building_donations.get(res, 0) + amt
        elif etype == "SURVIVOR_START":
            survivor_runs_started += 1
        elif etype == "SURVIVOR_PERK_PICK":
            pk = str(payload.get("perk_id", "")).strip("[]")
            if pk:
                perk_picks[pk] = perk_picks.get(pk, 0) + 1
        elif etype == "SURVIVOR_END":
            sec = float(payload.get("run_seconds", 0))
            survivor_durations_min.append(round(sec / 60.0, 2))
            st_id = payload.get("stage_id", "STAGE_1")
            if payload.get("boss_reached"):
                survivor_boss_encounters += 1
                st_entry = survivor_boss_by_stage.setdefault(st_id, {"attempts": 0, "wins": 0})
                st_entry["attempts"] += 1
                if payload.get("reason") == "VICTORY":
                    survivor_boss_victories += 1
                    st_entry["wins"] += 1
        elif etype == "ASSAULT_START":
            assaults_started += 1
            mode = str(payload.get("mode", "SOLO")).upper()
            if mode == "PARTY":
                assault_party_runs += 1
            else:
                assault_solo_runs += 1
            lid = str(payload.get("lair_id", "unknown_lair"))
            l_entry = assault_lair_stats.setdefault(lid, {"attempts": 0, "wins": 0})
            l_entry["attempts"] += 1
        elif etype == "ASSAULT_BOSS_ACTION":
            dmg = float(payload.get("damage_dealt", payload.get("damage", 0.0)) or 0.0)
            intercepted = bool(payload.get("intercepted_by_taunt", payload.get("taunt_intercepted", False)))
            assault_boss_active_dmg += dmg
            if intercepted:
                assault_taunt_interceptions += 1
        elif etype == "ASSAULT_END_VICTORY":
            lid = str(payload.get("lair_id", "unknown_lair"))
            dur = float(payload.get("duration_sec", 0.0))
            assault_all_durations.append(dur)
            assault_win_durations_by_lair.setdefault(lid, []).append(dur)
            l_entry = assault_lair_stats.setdefault(lid, {"attempts": 0, "wins": 0})
            if l_entry["attempts"] == 0:
                l_entry["attempts"] = 1
            l_entry["wins"] += 1
        elif etype == "ASSAULT_MOB_KILL":
            assault_mobs_killed += 1
            lid = str(payload.get("lair_id", "unknown_lair"))
            phase_key = f"phase_{int(payload.get('phase', 1) or 1)}"
            assault_mobs_killed_by_lair[lid] = assault_mobs_killed_by_lair.get(lid, 0) + 1
            assault_mobs_killed_by_phase[phase_key] = assault_mobs_killed_by_phase.get(phase_key, 0) + 1
            assault_mob_exp_total += float(payload.get("exp_total", 0.0) or 0.0)
        elif etype == "ASSAULT_END_DEFEAT":
            lid = str(payload.get("lair_id", "unknown_lair"))
            dur = float(payload.get("duration_sec", 0.0))
            assault_all_durations.append(dur)
            cause = str(payload.get("cause") or payload.get("reason") or "WIPE").upper()
            assault_defeat_causes[cause] = assault_defeat_causes.get(cause, 0) + 1
            l_entry = assault_lair_stats.setdefault(lid, {"attempts": 0, "wins": 0})
            if l_entry["attempts"] == 0:
                l_entry["attempts"] = 1
        elif etype == "AGENCY_AWAKENED":
            agency_awakenings_total += 1
            trig = str(payload.get("trigger", "level_2"))
            agency_awakenings_by_trigger[trig] = agency_awakenings_by_trigger.get(trig, 0) + 1
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
                awakened_users.add(uid)
        elif etype == "AGENCY_CONFISCATED":
            agency_confiscations_total += 1
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
        elif etype == "AGENCY_MODE_TOGGLE":
            agency_mode_toggles_total += 1
            to_mode = str(payload.get("to_mode") or payload.get("mode") or "AUTO").upper()
            agency_mode_toggles_to[to_mode] = agency_mode_toggles_to.get(to_mode, 0) + 1
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
        elif etype == "STRUGGLE_BURNED":
            struggle_burns_count += 1
            cost = float(payload.get("cost", 0.0) or 0.0)
            total_struggle_burned += cost
            reason = str(payload.get("reason", "unknown"))
            struggle_burns_by_reason[reason] = struggle_burns_by_reason.get(reason, 0) + 1
            struggle_burned_amount_by_reason[reason] = struggle_burned_amount_by_reason.get(reason, 0.0) + cost
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
                user_burns_count[uid] = user_burns_count.get(uid, 0) + 1
                _record_cap(uid, payload.get("cap"))
        elif etype == "STRUGGLE_RECHARGED":
            struggle_recharges_count += 1
            amt = float(payload.get("amount", 0.0) or 0.0)
            total_struggle_recharged += amt
            src = str(payload.get("source", "combat"))
            struggle_recharges_by_source[src] = struggle_recharges_by_source.get(src, 0) + 1
            struggle_recharge_amount_by_source[src] = struggle_recharge_amount_by_source.get(src, 0.0) + amt
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
                user_recharge_attempts[uid] = user_recharge_attempts.get(uid, 0) + 1
                _record_cap(uid, payload.get("cap"))
        elif etype == "STRUGGLE_RECHARGE_SKIPPED":
            struggle_recharges_skipped_total += 1
            reason = str(payload.get("reason", "unknown"))
            struggle_recharges_skipped_by_reason[reason] = struggle_recharges_skipped_by_reason.get(reason, 0) + 1
            if uid and uid != "SYSTEM":
                user_active_agency_users.add(uid)
                user_recharge_attempts[uid] = user_recharge_attempts.get(uid, 0) + 1
                _record_cap(uid, payload.get("cap"))
        elif etype == "PLAYER_LEVEL_UP":
            player_level_ups += 1
            lvl_key = str(payload.get("new_level", "unknown"))
            level_ups_by_level[lvl_key] = level_ups_by_level.get(lvl_key, 0) + 1
        elif etype == "DUNGEON_EVENT":
            sub = str(payload.get("event", "UNKNOWN")).upper()
            dungeon_events[sub] = dungeon_events.get(sub, 0) + 1
        elif etype == "EXPLORATION_END":
            out = str(payload.get("outcome", "UNKNOWN")).upper()
            explorations_ended[out] = explorations_ended.get(out, 0) + 1
        elif etype == "EXPEDITION_EVENT":
            sub = str(payload.get("event", "UNKNOWN")).upper()
            expedition_events[sub] = expedition_events.get(sub, 0) + 1
        elif etype == "QUEST_COMPLETED":
            quests_completed += 1
            qname = str(payload.get("quest_name", "unknown"))
            quests_completed_by_name[qname] = quests_completed_by_name.get(qname, 0) + 1
        elif etype == "ITEM_CRAFTED":
            crafting_actions += 1
            amt = int(payload.get("amount", 1) or 1)
            items_crafted_total += amt
            iname = str(payload.get("item_name", "unknown"))
            items_crafted_by_name[iname] = items_crafted_by_name.get(iname, 0) + amt
        elif etype == "PET_GACHA_PULL":
            pet_gacha_pulls += 1
            if payload.get("is_duplicate"):
                pet_gacha_duplicates += 1
            tier = str(payload.get("tier", "UNKNOWN"))
            pet_gacha_by_tier[tier] = pet_gacha_by_tier.get(tier, 0) + 1
        elif etype == "PET_DUEL_END":
            pet_duels_completed += 1
            pet_duel_total_wager_pot += int(payload.get("pot", 0) or 0)
        elif etype == "NPC_INTERACTION":
            npc_interactions_total += 1
            npc_name = str(payload.get("npc_name", "UNKNOWN"))
            action = str(payload.get("action", "UNKNOWN")).upper()
            npc_interactions_by_npc[npc_name] = npc_interactions_by_npc.get(npc_name, 0) + 1
            npc_interactions_by_action[action] = npc_interactions_by_action.get(action, 0) + 1

    avg_ttk_map = {k: round(sum(v) / len(v), 1) for k, v in ttk_by_enemy.items() if v}
    avg_hits_map = {k: int(round(sum(v) / len(v))) for k, v in hits_by_enemy.items() if v}
    avg_enemy_pwr_fought = (
        round(sum(enemy_pwr_by_instance.values()) / len(enemy_pwr_by_instance), 1)
        if enemy_pwr_by_instance
        else 0.0
    )

    total_recharge_events = struggle_recharges_count + struggle_recharges_skipped_total
    recharge_skip_rate_pct = (
        round((struggle_recharges_skipped_total / total_recharge_events) * 100.0, 1)
        if total_recharge_events > 0
        else 0.0
    )
    burn_to_recharge_ratio = (
        round(total_struggle_burned / total_struggle_recharged, 2)
        if total_struggle_recharged > 0
        else (round(total_struggle_burned, 2) if total_struggle_burned > 0 else 0.0)
    )
    cap_grew_users = sum(1 for caps in user_cap_history.values() if len(caps) >= 2 and max(caps) > min(caps))

    total_offense = auto_attack_dmg + skill_dmg
    if total_offense > 0:
        auto_share = round((auto_attack_dmg / total_offense) * 100.0, 1)
        skill_share = round((skill_dmg / total_offense) * 100.0, 1)
    else:
        auto_share = 0.0
        skill_share = 0.0

    # --- 2. Automated Balance KPI Warnings ---
    balance_alerts = []

    # 2.1 WARN_LETHALITY_SPIKE (Common / Uncommon mobs with >40% death rate or oneshot)
    for label, d_count in downs_by_enemy.items():
        rar = enemy_rarity_map.get(label, "Common")
        encounters = max(1, battles_by_enemy.get(label, d_count))
        death_rate = d_count / encounters
        if rar in ("Common", "Uncommon") and (death_rate > 0.40 or label in oneshot_enemies):
            pct_str = f"{int(round(death_rate * 100))}%"
            balance_alerts.append({
                "severity": "HIGH" if death_rate > 0.60 or label in oneshot_enemies else "MEDIUM",
                "code": "WARN_LETHALITY_SPIKE",
                "metric": f"{label} death_rate",
                "value": pct_str,
                "message": f"⚠️ [{label}] abnormal lethality rate ({pct_str}). Base damage is too high for a {rar} mob.",
            })

    # 2.2 WARN_COMBAT_SPONGE (Active TTK > 50s or Hit Count > 12 on Common mobs)
    for label, avg_hits in avg_hits_map.items():
        rar = enemy_rarity_map.get(label, "Common")
        avg_ttk = avg_ttk_map.get(label, 0.0)
        if rar == "Common" and (avg_hits > 12 or avg_ttk > 50.0):
            balance_alerts.append({
                "severity": "MEDIUM",
                "code": "WARN_COMBAT_SPONGE",
                "metric": f"{label} active_ttk_and_hits",
                "value": f"{avg_hits} hits / {avg_ttk}s",
                "message": f"⚠️ [{label}] combat sponge ({avg_hits} effective hits, Active TTK: {avg_ttk}s). Consider reducing HP.",
            })

    # 2.3 WARN_SKILL_RATIO (Class skills < 10% of damage output with at least 3 battles)
    if total_battles >= 3 and total_offense > 0 and skill_share < 10.0:
        balance_alerts.append({
            "severity": "MEDIUM",
            "code": "WARN_SKILL_RATIO",
            "metric": "class_skill_damage_share",
            "value": f"{skill_share}%",
            "message": f"⚠️ Class skills underutilized: only {skill_share}% of offensive output versus auto-attacks.",
        })

    # 2.4 WARN_COOLDOWN_FRICTION (Only attempts with > 10s remaining cooldown)
    for cmd_name, rej_count in cd_rejections_gt_10s.items():
        if rej_count >= 3:
            balance_alerts.append({
                "severity": "HIGH" if rej_count >= 10 else "MEDIUM",
                "code": "WARN_COOLDOWN_FRICTION",
                "metric": f"filtered_{cmd_name}_rejections_gt_10s",
                "value": rej_count,
                "message": f"⚠️ Real Cooldown Friction: {rej_count} attempts on /{cmd_name} with >10s remaining cooldown.",
            })

    # 2.5 WARN_ECONOMY_DEFICIT (Essence spent > 3x earned)
    if essence_spent > 0 and essence_spent > max(10, essence_earned * 3):
        balance_alerts.append({
            "severity": "MEDIUM",
            "code": "WARN_ECONOMY_DEFICIT",
            "metric": "essence_sink_to_faucet_ratio",
            "value": f"{essence_spent} spent vs {essence_earned} earned",
            "message": "⚠️ Essence Deficit: Gambling Station sink exceeds mob/quest faucet by more than 3x.",
        })

    # 2.6 WARN_SURVIVOR_BOSS_WALL (Win rate < 15% or > 85% across >= 3 attempts)
    for st_id, stats in survivor_boss_by_stage.items():
        att = stats["attempts"]
        wins = stats["wins"]
        if att >= 3:
            win_rate = (wins / att) * 100.0
            if win_rate < 15.0 or win_rate > 85.0:
                balance_alerts.append({
                    "severity": "HIGH" if win_rate < 15.0 else "LOW",
                    "code": "WARN_SURVIVOR_BOSS_WALL",
                    "metric": f"{st_id}_boss_win_rate",
                    "value": f"{wins}/{att} ({round(win_rate, 1)}%)",
                    "message": f"⚠️ Boss {st_id}: {wins} clears out of {att} attempts ({round(win_rate, 1)}%). Review boss scaling.",
                })

    # 2.7 WARN_ASSAULT_WALL, WARN_ASSAULT_TRIVIAL & WARN_ASSAULT_TIMEOUT
    for lid, l_stats in assault_lair_stats.items():
        att = l_stats["attempts"]
        wins = l_stats["wins"]
        if att >= 3:
            win_rate = (wins / att) * 100.0
            if win_rate < 25.0:
                balance_alerts.append({
                    "severity": "HIGH",
                    "code": "WARN_ASSAULT_WALL",
                    "metric": f"{lid}_win_rate",
                    "value": f"{wins}/{att} ({round(win_rate, 1)}%)",
                    "message": f"⚠️ Lair [{lid}] shows critical failure rate ({round(100.0 - win_rate, 1)}%). Check recommended_power vs Phase 2 damage/aura.",
                })
        win_durs = assault_win_durations_by_lair.get(lid, [])
        if win_durs:
            avg_w_dur = sum(win_durs) / len(win_durs)
            if avg_w_dur < 150.0 and player_downs == 0:
                balance_alerts.append({
                    "severity": "MEDIUM",
                    "code": "WARN_ASSAULT_TRIVIAL",
                    "metric": f"{lid}_avg_win_duration_sec",
                    "value": f"{round(avg_w_dur, 1)}s",
                    "message": f"⚠️ Lair [{lid}] cleared too quickly ({round(avg_w_dur, 1)}s avg) with zero downs. Consider raising guard HP or minion aura.",
                })

    total_assault_defeats = sum(assault_defeat_causes.values())
    timeout_defeats = assault_defeat_causes.get("TIMEOUT", 0)
    if total_assault_defeats > 0 and (timeout_defeats / total_assault_defeats) > 0.40:
        timeout_pct = round((timeout_defeats / total_assault_defeats) * 100.0, 1)
        balance_alerts.append({
            "severity": "MEDIUM",
            "code": "WARN_ASSAULT_TIMEOUT",
            "metric": "assault_timeout_defeat_share",
            "value": f"{timeout_defeats}/{total_assault_defeats} ({timeout_pct}%)",
            "message": f"⚠️ Over 40% ({timeout_pct}%) of /assault defeats occur via 10m TIMEOUT: players survive but lack Phase 2 DPS.",
        })

    # 2.8 WARN_STRUGGLE_STARVATION (strictly from session-observable events; excludes at_cap skips)
    starvation_skips = struggle_recharges_skipped_total - struggle_recharges_skipped_by_reason.get("at_cap", 0)
    non_cap_attempts = struggle_recharges_count + starvation_skips
    skip_ratio_triggered = non_cap_attempts >= 5 and (starvation_skips / non_cap_attempts) >= 0.60
    burn_deficit_triggered = (
        struggle_burns_count >= 5
        and total_struggle_burned > 0
        and (total_struggle_recharged == 0.0 or total_struggle_burned > total_struggle_recharged * 2.5)
    )
    if skip_ratio_triggered or burn_deficit_triggered:
        high_sev = (
            (total_struggle_recharged == 0.0 and struggle_burns_count >= 5)
            or (non_cap_attempts >= 5 and (starvation_skips / non_cap_attempts) >= 0.75)
        )
        starv_pct = round((starvation_skips / non_cap_attempts) * 100.0, 1) if non_cap_attempts > 0 else 0.0
        balance_alerts.append({
            "severity": "HIGH" if high_sev else "MEDIUM",
            "code": "WARN_STRUGGLE_STARVATION",
            "metric": "struggle_recharge_starvation",
            "value": f"{starvation_skips}/{non_cap_attempts} skipped ({starv_pct}%), {round(total_struggle_burned, 1)} burned vs {round(total_struggle_recharged, 1)} recharged",
            "message": "⚠️ [STRUGGLE] starvation detected: players are burning significantly more than they recharge or most non-cap recharges are skipped.",
        })

    # 2.9 WARN_STRUGGLE_CAP_STAGNANT (strictly from session-observable events)
    struggle_max_cap = float(get_config().get("struggle_max_cap", 100.0))
    stagnant_cap_users = {
        uid
        for uid, caps in user_cap_history.items()
        if len(caps) >= 3 and max(caps) <= min(caps) and max(caps) < struggle_max_cap
    }
    awakened_no_burn_users = {
        uid
        for uid in awakened_users
        if user_burns_count.get(uid, 0) == 0
        and (user_combat_hits.get(uid, 0) + user_recharge_attempts.get(uid, 0)) >= 3
    }
    stagnant_users = stagnant_cap_users | awakened_no_burn_users
    if stagnant_users and cap_grew_users == 0:
        balance_alerts.append({
            "severity": "MEDIUM",
            "code": "WARN_STRUGGLE_CAP_STAGNANT",
            "metric": "struggle_cap_growth_users",
            "value": f"{len(stagnant_users)} stagnant user(s), 0 cap growth",
            "message": "⚠️ [STRUGGLE] cap remained stagnant for active [PLAYERAGENCY] users during the session. Review burn economy or incentives.",
        })

    # --- 3. Multi-Player Projection Model (10-20 Player Cohort, avg 15) ---
    active_testers = max(1, len(testers_set))
    mob_requests_per_tester_hour = (total_battles / active_testers) / duration_hours
    effective_spawns_per_hour = max(12.0, mob_spawns_count / duration_hours)
    avg_max_hits_per_mob = 3.0
    contention_index = round((15.0 * mob_requests_per_tester_hour) / (effective_spawns_per_hour * avg_max_hits_per_mob), 2)

    if contention_index < 0.45:
        contention_status = f"LOW (Index: {contention_index}) // Abundant wild mobs relative to 15-player demand"
    elif contention_index <= 1.25:
        contention_status = f"HEALTHY (Index: {contention_index}) // Active wild-mob competition without saturation"
    elif contention_index <= 2.0:
        contention_status = f"FRANTIC (Index: {contention_index}) // Heavy kill-racing; consider slightly faster spawns"
    else:
        contention_status = f"STARVED (Index: {contention_index}) // Wild-mob bottleneck for a 15-20 player cohort"

    all_ttks = [val for sublist in ttk_by_enemy.values() for val in sublist]
    avg_single_ttk = (sum(all_ttks) / len(all_ttks)) if all_ttks else 25.0
    est_boss_ttk_group = round(max(15.0, avg_single_ttk * 1.4), 1)

    wood_per_hour_15p = round(((wood_gathered / active_testers) / duration_hours) * 15.0, 1)
    essence_per_hour_15p = round(((essence_earned / active_testers) / duration_hours) * 15.0, 1)

    # --- 4. Anomalies, Pet Survivor, Assaults & Qualitative Feedback ---
    anomalies_events = [
        {
            "category": a["category"],
            "origin": a["component_origin"],
            "user_id": a["user_id"],
            "error": a["error_message"],
        }
        for a in anomalies_rows
    ]

    total_runs_for_perks = max(1, survivor_runs_started)
    perk_pick_rates = {k: round(min(100.0, (cnt / total_runs_for_perks) * 100.0), 1) for k, cnt in perk_picks.items()}
    avg_surv_min = round(sum(survivor_durations_min) / len(survivor_durations_min), 2) if survivor_durations_min else 0.0

    completion_rate_by_lair = {}
    for lid, l_stats in assault_lair_stats.items():
        att = max(1, l_stats["attempts"])
        wins = l_stats["wins"]
        completion_rate_by_lair[lid] = f"{round((wins / att) * 100.0, 1)}% ({wins}/{att})"
    avg_assault_dur = round(sum(assault_all_durations) / len(assault_all_durations), 1) if assault_all_durations else 0.0

    tester_ratings = []
    feedback_entries = []
    dev_observations = []

    for f in feedback_rows:
        if int(f["is_dev_note"] or 0) == 1:
            dev_observations.append(f["notes"])
        else:
            try:
                ctx = json.loads(f["player_context_json"] or "{}")
            except Exception:
                ctx = {}
            r_val = int(f["rating"] or 3)
            tester_ratings.append(r_val)
            feedback_entries.append({
                "user": ctx.get("nickname", f["user_id"]),
                "category": f["category"],
                "rating": r_val,
                "notes": f["notes"],
            })

    avg_rating = round(sum(tester_ratings) / len(tester_ratings), 2) if tester_ratings else 0.0
    iso_now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    report = {
        "report_metadata": {
            "engine_version": "2.0-TELEMETRY",
            "session_name": s_name,
            "duration_minutes": duration_min,
            "active_testers_count": len(testers_set),
            "total_events_captured": len(events_rows),
            "generated_at": iso_now,
        },
        "balance_alerts": balance_alerts,
        "multiplayer_projections": {
            "projected_cohort_range": "10-20 players",
            "mob_contention_status": contention_status,
            "estimated_boss_ttk_group_seconds": est_boss_ttk_group,
            "projected_15p_hourly_flows": {
                "wood_per_hour": wood_per_hour_15p,
                "essence_per_hour": essence_per_hour_15p,
                "tester_donations_recorded": building_donations,
            },
        },
        "anomalies_summary": {
            "total_anomalies_count": len(anomalies_events),
            "events": anomalies_events,
        },
        "combat_analytics": {
            "total_battles": total_battles,
            "player_downs": player_downs,
            "active_ttk_seconds_by_enemy": avg_ttk_map,
            "average_hits_to_kill": avg_hits_map,
            "average_enemy_pwr_fought": avg_enemy_pwr_fought,
            "enemy_pwr_vs_player_pwr_buckets": enemy_pwr_vs_player_pwr_buckets,
            "skill_vs_auto_attack_ratio": {
                "auto_attacks_share": auto_share,
                "class_skill_share": skill_share,
            },
        },
        "agency_analytics": {
            "unique_agency_users": len(user_active_agency_users),
            "awakenings_total": agency_awakenings_total,
            "awakenings_by_trigger": agency_awakenings_by_trigger,
            "confiscations_total": agency_confiscations_total,
            "mode_toggles_total": agency_mode_toggles_total,
            "mode_toggles_to": agency_mode_toggles_to,
            "burns_count": struggle_burns_count,
            "total_struggle_burned": round(total_struggle_burned, 2),
            "burns_by_reason": struggle_burns_by_reason,
            "struggle_burned_by_reason": {k: round(v, 2) for k, v in struggle_burned_amount_by_reason.items()},
            "recharges_count": struggle_recharges_count,
            "total_struggle_recharged": round(total_struggle_recharged, 2),
            "recharges_by_source": struggle_recharges_by_source,
            "recharge_amount_by_source": {k: round(v, 2) for k, v in struggle_recharge_amount_by_source.items()},
            "recharges_skipped_total": struggle_recharges_skipped_total,
            "recharges_skipped_by_reason": struggle_recharges_skipped_by_reason,
            "burn_to_recharge_ratio": burn_to_recharge_ratio,
            "recharge_skip_rate_pct": recharge_skip_rate_pct,
            "max_observed_cap": max_observed_cap,
            "users_with_cap_growth": cap_grew_users,
        },
        "assault_analytics": {
            "assaults_started": assaults_started,
            "solo_vs_party_ratio": {
                "solo_runs": assault_solo_runs,
                "party_runs": assault_party_runs,
            },
            "completion_rate_by_lair": completion_rate_by_lair,
            "average_duration_seconds": avg_assault_dur,
            "defeat_causes": assault_defeat_causes,
            "boss_active_damage_dealt": round(assault_boss_active_dmg, 1),
            "taunt_interceptions": assault_taunt_interceptions,
            "assault_mobs_killed": assault_mobs_killed,
            "mobs_killed_by_lair": assault_mobs_killed_by_lair,
            "mobs_killed_by_phase": assault_mobs_killed_by_phase,
            "total_mob_exp_awarded": round(assault_mob_exp_total, 2),
        },
        "progression_and_world_analytics": {
            "player_level_ups": player_level_ups,
            "level_ups_by_level": level_ups_by_level,
            "quests_completed": quests_completed,
            "quests_completed_by_name": quests_completed_by_name,
            "items_crafted_total": items_crafted_total,
            "crafting_actions": crafting_actions,
            "items_crafted_by_name": items_crafted_by_name,
            "dungeon_events": dungeon_events,
            "explorations_ended": explorations_ended,
            "expedition_events": expedition_events,
            "pet_gacha_pulls": pet_gacha_pulls,
            "pet_gacha_duplicates": pet_gacha_duplicates,
            "pet_gacha_by_tier": pet_gacha_by_tier,
            "pet_duels_completed": pet_duels_completed,
            "pet_duel_total_wager_pot": pet_duel_total_wager_pot,
            "npc_interactions_total": npc_interactions_total,
            "npc_interactions_by_npc": npc_interactions_by_npc,
            "npc_interactions_by_action": npc_interactions_by_action,
        },
        "economy_flow": {
            "essence_earned": essence_earned,
            "essence_spent": essence_spent,
            "wood_gathered": wood_gathered,
            "stone_gathered": stone_gathered,
        },
        "pet_survivor_analytics": {
            "runs_started": survivor_runs_started,
            "average_survival_minutes": avg_surv_min,
            "boss_encounters": survivor_boss_encounters,
            "boss_victories": survivor_boss_victories,
            "perk_pick_rates": perk_pick_rates,
        },
        "qualitative_feedback": {
            "average_tester_rating": avg_rating,
            "feedback_entries": feedback_entries,
            "developer_observations": dev_observations,
        },
    }

    latest_path = os.path.join(PLAYTESTS_DIR, f"latest_playtest_report_{guild_id}.json")
    safe_s_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in s_name)[:40]
    ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = os.path.join(ARCHIVE_DIR, f"report_{guild_id}_{safe_s_name}_{ts_tag}.json")

    def write_reports():
        for path in (latest_path, archive_path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2, ensure_ascii=False)

    await asyncio.to_thread(write_reports)

    return report, latest_path, archive_path
