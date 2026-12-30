# Data Catalogs & SQLite Database Reference

This reference documents all **24 SQLite tables** initialized by `init_db.py`, all **21 JSON configuration/content files**, cross-file integrity rules, and current playtest vs. production tuning settings.

---

## 1. SQLite Database Schema (`database.db`)

SQLite operates in `WAL` journal mode (`synchronous=NORMAL`, `busy_timeout=10000`). The current schema version is **`SCHEMA_VERSION = 2`** (stored in `PRAGMA user_version`), with `MIGRATIONS[1]` automatically upgrading `v1 → v2` databases (adding the `[PLAYERAGENCY]` / `[STRUGGLE]` and `bonus_def`/`bonus_hp` columns on `players`, plus `agency_role_id` on `worlds`). To change the schema further: update the `CREATE TABLE` in `init_db.py`, add `MIGRATIONS[n]` (from `n` to `n + 1`), and increment `SCHEMA_VERSION`.

| # | Table | Primary Key | Key Columns & Purpose |
|---|---|---|---|
| 1 | `players` | `user_id` | Core player record: `nickname`, `class_name`, `hp_current`, `hp_max`, `equipped` (JSON 7-slot map), `inventory` (JSON `{item: qty}`), `storage` (JSON `{item: qty}`), `target`, `level`, `exp_current`, `bonus_atk`, `bonus_def`, `bonus_hp`, `pending_level_ups` (rewards still to be chosen), `party_id`, `home_guild_id`, `status` (`ALIVE`/`DOWN`/`DEAD`), `struggle_clicks`, `agency_unlocked`, `agency_key`, `agency_mode`, `struggle_current`, `struggle_burned_total`, `peak_hp_pct_since_down`, `agency_temp_focus` (JSON), cooldown timestamps (`*_last_used`), and thread links (`active_explore_thread_id`, `sanctuary_thread_id`, `sanctuary_message_id`, `active_assault_thread_id`). |
| 2 | `active_enemies` | `instance_id` | Live combat entities: `nickname`, `rarity` (default `'Common'`), `hp_current`, `hp_max`, `atk`, `def`, `taunted_by`, `taunt_expire`, `is_boss` (`0`=wild/dungeon/guard, `1`=Raid Boss, `2`=Assault Boss), `boss_next_attack`, `boss_target_id`, `spawn_channel_id`, `spawn_message_id`, `spawn_time`, `despawn_at` (`NULL`: never leaves on its own), `guild_id`, `dungeon_thread_id`. |
| 3 | `parties` | `party_id` | Active player parties (`party_name` UNIQUE, `leader_id`, `active_dungeon_thread_id`, `guild_id`). |
| 4 | `worlds` | `guild_id` | Per-server World state: `category_id`, `heart_channel_id`, `heart_message_id`, `hub_channel_id`, `heart_hp_current`/`max`, `created_at`, `forest_unlock_done`, `cave_unlocked`, `expedition_active`, `aria_intro_done` (`1`=started, `2`=finished), `quests_restocked_at`, `help_unlocked` (written by Aria's arrival, not read by the code yet), `aria_attacked_state`, `forest_join_users_json` (JSON list), `agency_role_id`. |
| 5 | `enemy_attack_logs` | `(instance_id, user_id)` | Tracks physical auto-attack uses (`attacks_used`; the maximum is `max_auto_attacks` in `enemies.json`). |
| 6 | `server_buildings` | `(guild_id, building_name)` | Hub civic construction progress (`current_progress`, `is_completed`, `building_message_id`). |
| 7 | `guild_quests` | `(guild_id, quest_name)` | Available contract stock on each World's `[QUEST_BOARD]` (`amount`). |
| 8 | `player_quests` | `(user_id, quest_name)` | Active/completed player quests (`progress`, `status`: `0`=pending party invite, `1`=active, `2`=completed, `shared_by`). |
| 9 | `unlocked_npcs` | `(guild_id, npc_name)` | NPCs unlocked in a World (e.g., `[GUIDE]` after Aria's intro sequence). |
| 10 | `npc_threads` | `(guild_id, user_id, npc_name)` | Private `/interact` dialogue thread mapping (`thread_id`, `dialogue_state`). |
| 11 | `dungeon_instances` | `thread_id` | Active Dungeon crawls (`dungeon_type`, `current_floor`, `current_room_name`, `path_history` JSON, `guild_id`, `allowed_players` JSON, `room_cleared`, `expire_time`). |
| 12 | `expedition_instances` | `guild_id` | Active 6-hour Mass Expeditions (`channel_id`, `status` `RECRUITING`/`ACTIVE`/`ENDED`, `start_time`, `end_time`, `current_stage`, `stage_end`, `participants` JSON list, `stage_data` JSON: enemy, reactions, what is already on Discord). |
| 13 | `player_pets` | `(user_id, pet_id)` | Owned Pets per player (`level`, `upgrades_json` `{hp,atk,def,ticker,biomagnet}`, `is_active`, `soul_dust`). |
| 14 | `active_pet_runs` | `thread_id` | Live 10-minute Survivor runs (`user_id`, `guild_id`, `pet_id`, `stage_id`, `run_seconds`, `pet_hp_current`/`max`, `kills_count`, `soul_dust_earned`, `exp_current`, `run_level`, `active_perks_json`, `pending_choices_json`, `is_paused`, `pause_start_time`, `afk_warned`, `boss_active`, `boss_hp_current`/`max`, `boss_elapsed_sec`, `run_message_id`, `last_log`, `last_tick_time`, `afk_warning_message_id`). |
| 15 | `world_purifications` | `(guild_id, stage_id)` | Collective server Pet Survivor clears (`clears_count`, `is_unlocked`). |
| 16 | `playtest_sessions` | `session_id` | Playtest session registry, one active session per World (`session_name`, `guild_id`, `started_at`, `ended_at`, `is_active`). |
| 17 | `telemetry_events` | `event_id` | Fire-and-forget async event buffer (`session_id`, `event_type`, `user_id`, `payload_json`, `timestamp`). |
| 18 | `anomalies_log` | `anomaly_id` | Logged runtime/UI/Watchdog errors (`session_id`, `category`, `component_origin`, `user_id`, `error_message`, `traceback_short`, `timestamp`). |
| 19 | `playtest_feedbacks` | `feedback_id` | Qualitative tester feedback & admin dev notes (`session_id`, `is_dev_note`, `user_id`, `category`, `rating`, `notes`, `player_context_json`, `timestamp`). |
| 20 | `active_assaults` | `thread_id` | Active `/assault` instances (`guild_id`, `zone`, `lair_id`, `mode`, `phase`, `leader_id`, `participants_json`, `damage_map_json`, `mob_damage_map_json`, `boss_instance_id`, `started_at`, `expire_time`, `total_power`, `recommended_power`). |
| 21 | `npc_blacklist` | `(guild_id, npc_name, user_id)` | Players blacklisted by an NPC after attacking them (`timestamp`). |
| 22 | `enemy_damage_logs` | `(instance_id, user_id)` | Cumulative damage per player on wild/event/dungeon mobs (`damage`) for proportional EXP/`[ESSENCE]` splits. |
| 23 | `active_wild_events` | `thread_id` | Active public wild `[EVENT]` threads (`guild_id`, `channel_id`, `zone`, `event_id`, `event_name`, `mob_name`, `participants_json`, `started_at`, `expire_time`, `announce_message_id`). |
| 24 | `active_explorations` | `thread_id` | Active 2-hour `/explore` sessions persisted for restart recovery (`guild_id`, `channel_id`, `zone`, `party_id`, `participants_json`, `started_at`, `event_time`, `expire_time`, `event_triggered`). |

---

## 2. Data-Driven JSON Catalogs (21 Files)

All game content and balancing live in 21 JSON files loaded via `core.config.load_json(...)`: the two config files in the project root, the others in `data/`:

| File | Purpose & Top-Level Structure |
|---|---|
| `config.playtest.json` | Values applied over `config.json` only when effective `playtest_mode` is `true` (from `config.json` or `PLAYTEST_MODE` env override): numbers only, never content. |
| `config.json` | Global cooldowns, durations, chances, DEF cap, and `[STRUGGLE]`/cost tuning (66 keys synced 1:1 with `core.config.DEFAULT_CONFIG`). |
| `classes.json` | 4 playable classes (`WARRIOR`, `WIZARD`, `GUARDIAN`, `HEALER`): `emoji`, `description`, `hp_max`, `hp_per_level`, `starting_weapon`. Skills are in the code. |
| `levels.json` | EXP needed to leave each level, from 1 (`10`) to 10 (`200`). The HP gained is `hp_per_level` in `classes.json`; the reward to choose (+2 ATK, +10 HP or +200 `[ESSENCE]`) is in `LevelUpView` (`cogs/player.py`). |
| `items.json` | Master catalog of all 50 items: 25 `[MATERIAL]`, 12 `[ARMOR]`, 9 `[WEAPON]`, 3 `[CONSUMABLE]`, 1 `[ESSENCES]`. Fields: `type`, `tier`, `description`, `stats` (`ATK`/`DEF`, or `EFFECT` such as `+50 HP`) and `slot`: `[MAIN-HAND]` for weapons; `[HEAD]`, `[BODY]`, `[ARMS]`, `[LEGS]`, `[FEET]` or `[OFF-HAND]` for armor. |
| `rarities.json` | Weighted enemy rarity tiers (`Common`, `Uncommon`, `Rare`, `Epic`, `Legendary`) with `chance`, `hp_mod`, `atk_mod`, `def_mod`, `exp_mod` (also used for `[ESSENCE]`). `chance` is a weight, not a percentage: 60/40/22/10/1. |
| `enemies.json` | All 13 wild, Dungeon, and Assault Minion enemies: `description`, `hp_max`, `atk`, `def`, `max_auto_attacks`, `exp_drop`, `essence_drop`, `drops`, `allowed_zones`, `dungeon_only`, `assault_only`. Only the 6 wild ones have `spawn_rate_seconds` and `despawn_timer_seconds`. |
| `bosses.json` | World Raid Bosses (`[RAIDBOSS] The World Devourer`, `[RAIDBOSS] Corrupted Iron Sentinel`) with `description`, `hp_max`, `atk`, `def`, `attack_cooldown`. No EXP or drops yet: a kill gives the default reward. |
| `buildings.json` | 4 Hub civic structures (`[QUEST_BOARD]`, `[CRAFTING_STATION]`, `[GAMBLING_STATION]`, `[STORAGE]`): `material_required`, `amount_required`, `description`. |
| `crafting.json` | 22 recipes keyed by output item ID (must exist in `items.json`): `materials` (`{material_id: qty}`), `result_amount`, `description`. |
| `gathering.json` | The item given by `/gather` in each zone: `forest` `[WOOD]`, `cave` `[STONE]`. |
| `search_pool.json` | Per-zone finds of `/search`: `empty_message` and `drops` (`item`, `chance`, `min_amount`, `max_amount`). `cave` has no drops yet. |
| `quests.json` | Public & party contracts (`Wolf Cull`, `Stone Supply`): `description`, `req_type` (`kill`/`gather`), `req_target`, `req_amount`, `reward_exp`, `reward_essence`. |
| `events.json` | Public wild `[EVENT]` swarms under `wild_cluster_events` (3 in `forest`, 1 in `cave`): `event_id`, `title`, `thread_name`, `emoji`, `description` and `mob_name` from `enemies.json`. |
| `assaults.json` | Per-zone `/assault` lairs (`wolf_den`, `colossal_beehive`, `crimson_bat_roost`): `recommended_power`, `phase_1_guards`, `phase_2_boss` (`hp_solo`, `hp_party_base`, `hp_per_extra_member`, `atk`, `def`, `attack_interval_sec`, `minions` with `DEF_SHIELD`/`REGEN` auras), `rewards` (`boss_exp`, `total_essence_pool_solo`/`party`, `exclusive_drops`). |
| `dungeons.json` | Multi-floor room graphs keyed by zone (`forest` -> `Ancient Arboreal Ruins`). Each room defines `room_type` (`safe`, `combat`, `chest`, `mini-boss`, `exit`), `enemy`/`chest_loot`/`clear_reward`, and `choices`. |
| `expeditions.json` | 6-stage Mass Expedition script (`forest` -> unlocks `cave`) mixing `assault`, `disaster`, and `final_boss` stages. The number of stages is the length of this list. |
| `npcs.json` | NPC dialogue state machines (`[GUIDE]` — Aria) with `dialogue_nodes`, `required_channel` filters, and special action hooks. |
| `pets.json` | 10 collectible Pets across `[TIER-SUPER]`, `[TIER-MEGA]`, `[TIER-GIGA]`, `[TIER-ULTRA]` (5, 2, 2 and 1): `is_starter`, `element`, `archetype`, `weapon_name`, `weapon_desc`, `base_stats`, `targets_per_hit`, `aoe_multiplier`, `combat_verbs`, optional `passive_lifesteal_max_hp_pct`. The 4 starters are Ember Hound, Tide Turtle, Terra Golem and Lightning Hawk (ID `PET_GALE_SPRITE`). |
| `pet_skills.json` | 7 stackable in-run Survivor perks (`[SWORD_ORBIT]`, `[THUNDER_HASTE]`, `[CRYSTAL_HEART]`, `[VITAL_REGEN]`, `[VOID_MAGNET]`, `[BURNING_DEATH]`, `[STONE_PLATING]`). |
| `pet_stages.json` | 3 Survivor Stages (`STAGE_1` `[Shadow Glade]`, `STAGE_2` `[Root Depths]`, `STAGE_3` `[Abyssal Core]`) with `duration_sec`, timed `waves`, `boss` escalation parameters, and `purification` global bonuses, reached after 10, 15 and 20 collective clears. |

### Cross-File Integrity Rules
When adding new content to JSON files, preserve these foreign-key invariants:
1. Every item ID in `crafting.json`, `gathering.json`, `search_pool.json`, `buildings.json`, `quests.json` (`gather`), `enemies.json`, `bosses.json`, `assaults.json`, `dungeons.json`, and `expeditions.json` **must exist in `items.json`**.
2. Every enemy name in `events.json`, `quests.json` (`kill`), `assaults.json` (`phase_1_guards`, `minions`), `dungeons.json`, and `expeditions.json` **must exist in `enemies.json`**.
3. `load_json()` gives everybody the same in-memory copy and reads the file again only when it changes: never modify what it returns. A file with a typo keeps its last good version.
4. Every key added to `config.json` should also be added with its production default to `DEFAULT_CONFIG` in `core/config.py`.
5. Note on `#cave` Dungeons: `dungeons.json` currently defines floors for `forest` only. `cogs/exploration.py` automatically checks whether a zone has charted floors before rolling Dungeon discoveries, safely falling back to trail rewards in `#cave` until cave dungeon floors are authored.

---

## 3. Configuration & Balance Tuning Guide (Playtest vs. Production)

### Values to change before opening the bot to others

To facilitate solo/small-group testing without editing Python code, a few numeric values in `config.json` and `buildings.json` are currently tuned to **accelerated playtest values** while `core.config.DEFAULT_CONFIG` holds standard production defaults:

| Setting | File | Current Value (Playtest) | Production Default (`DEFAULT_CONFIG` / Typical) | Notes |
|---|---|---|---|---|
| `playtest_mode` | `config.json` | `true` | `false` | Overridable via `PLAYTEST_MODE` env var (`1/true/yes/on` or `0/false/no/off`) before `config.playtest.json` is applied. |
| `forest_unlock_req_players` | `config.json` | `1` | `5` | Number of players needed to press `Join` on the HUB poll to unlock `#forest`. |
| `pet_gacha_cost_essence` | `config.json` | `5` | `250` | `[ESSENCE]` cost per `/pet_gacha` summon at `[GAMBLING_STATION]`. |
| `[QUEST_BOARD]` cost | `buildings.json` | `2 [WOOD]` | `50–100 [WOOD]` (recommended for 10–20 players) | Unlocks `/quest`. |
| `[CRAFTING_STATION]` cost | `buildings.json` | `2 [WOOD]` | `50–100 [WOOD]` (recommended for 10–20 players) | Unlocks `/craft`. |
| `[GAMBLING_STATION]` cost | `buildings.json` | `50 [ESSENCE]` | `150–300 [ESSENCE]` (recommended for 10–20 players) | Unlocks `/coin_flip` & `/pet_gacha`. |
| `[STORAGE]` cost | `buildings.json` | `10 [WOOD]` | `50–100 [WOOD]` (recommended for 10–20 players) | Unlocks `/storage`. |

These values apply with `playtest_mode` on or off. All other 63 keys in `config.json` match `core.config.DEFAULT_CONFIG`.

### Playtest mode (`config.playtest.json`)
During the playtest phase, `config.json` has `"playtest_mode": true` while `DEFAULT_CONFIG["playtest_mode"]` stays `False`. Setting the `PLAYTEST_MODE` environment variable (`1/true/yes/on` or `0/false/no/off`) overrides `config.json` in `get_config()` before `config.playtest.json` is applied. In `pytest`, `tests/conftest.py` forces `PLAYTEST_MODE=false` for deterministic runs unless a test is marked `@pytest.mark.repo_playtest_config`.

When effective `playtest_mode` is `true`, these 22 values replace the normal ones. They change numbers only: `tests/test_playtest_mode.py` checks that the expedition keeps the same stages.

| Setting | `config.json` | Playtest |
|---|---|---|
| `gather_cooldown_sec` | `3600` | `60` |
| `search_cooldown_sec` | `1200` | `60` |
| `explore_duration_sec` | `7200` | `300` |
| `explore_cooldown_sec` | `3600` | `60` |
| `explore_event_min_sec` | `900` | `30` |
| `explore_event_max_sec` | `5400` | `60` |
| `explore_dungeon_chance_day` | `0.3` | `1.0` |
| `explore_dungeon_chance_night` | `0.5` | `1.0` |
| `assault_cooldown_sec` | `2400` | `60` |
| `forest_unlock_req_players` | `1` | `1` |
| `quest_restock_interval_sec` | `10800` | `180` |
| `expedition_unlock_hours` | `48` | `0` |
| `expedition_join_window_sec` | `600` | `60` |
| `expedition_duration_sec` | `21600` | `720` |
| `expedition_min_scaling_players` | `5` | `1` |
| `expedition_damage_multiplier` | `1.0` | `0.3` |
| `slay_cooldown_sec` | `300` | `15` |
| `bolt_cooldown_sec` | `600` | `15` |
| `taunt_cooldown_sec` | `300` | `15` |
| `heal_cooldown_sec` | `600` | `15` |
| `hub_heal_cooldown_sec` | `3600` | `30` |
| `wild_event_interval_sec` | `600` | `180` |

### DEF Cap & `[STRUGGLE]` / `[PLAYERAGENCY]` Tuning (26 Keys)
All 26 keys below match identically between `config.json` and `core.config.DEFAULT_CONFIG`.

| Setting | Default | Description |
|---|---|---|
| `max_player_def_mitigation_pct` | `75.0` | Hard cap on percentage damage mitigation from player DEF (incl. flares). |
| `struggle_base_cap` | `15.0` | Starting maximum `[STRUGGLE]` capacity upon awakening. |
| `struggle_max_cap` | `100.0` | Absolute ceiling for maximum `[STRUGGLE]` capacity after growth. |
| `struggle_cap_growth_scale` | `3.5` | Scaling factor for capacity growth: `base + floor(scale * sqrt(burned_total))`. |
| `struggle_unlock_initial_pct` | `0.60` | Fraction of `struggle_base_cap` granted when `[PLAYERAGENCY]` awakens. |
| `struggle_pwr_min_ratio` | `0.75` | Minimum `enemy_pwr / player_pwr` ratio required to gain combat `[STRUGGLE]`. |
| `struggle_combat_base_gain` | `2.0` | Base combat `[STRUGGLE]` gain scaled by damage share and PWR ratio. |
| `struggle_combat_kill_bonus` | `1.5` | Extra `[STRUGGLE]` awarded on a qualifying killing blow. |
| `struggle_combat_max_gain_per_enemy` | `8.0` | Max `[STRUGGLE]` a player can recharge from a single enemy instance. |
| `struggle_down_min_hp_pct` | `0.40` | Min peak HP fraction since last `[DOWN]` required to recharge on revival. |
| `struggle_down_recharge_pct` | `0.55` | Fraction of current cap recharged when rising from `[DOWN]` above threshold. |
| `struggle_cd_cost_min` | `6.0` | Minimum `[STRUGGLE]` cost to burn through any remaining cooldown. |
| `struggle_cd_cost_per_min` | `0.75` | Per-minute `[STRUGGLE]` cost to bypass remaining cooldown duration. |
| `struggle_auto_attack_cost` | `4.0` | `[STRUGGLE]` cost to bypass an enemy's `max_auto_attacks` cap. |
| `struggle_auto_flare_atk_cost` | `3.0` | Cost of an automatic offensive flare in `AUTO` mode. |
| `struggle_auto_flare_atk_mult` | `1.25` | Raw damage multiplier applied by an `AUTO` offensive flare. |
| `struggle_auto_flare_def_cost` | `3.0` | Cost of an automatic defensive flare in `AUTO` mode. |
| `struggle_auto_flare_def_reduction` | `0.25` | Incoming raw damage reduction fraction from an `AUTO` defensive flare. |
| `struggle_auto_flare_def_min_hp_pct` | `0.15` | Estimated hit HP fraction (or lethal) triggering `AUTO` defensive flare. |
| `struggle_manual_focus_cost` | `8.0` | `[STRUGGLE]` cost to activate a manual `[FOCUS]` buff (ATK/DEF/HP). |
| `struggle_manual_focus_charges` | `3` | Number of charges granted per manual `[FOCUS]` activation. |
| `struggle_manual_focus_atk_mult` | `1.35` | Raw damage multiplier applied per `ATK` `[FOCUS]` charge. |
| `struggle_manual_focus_def_reduction` | `0.35` | Incoming raw damage reduction fraction per `DEF` `[FOCUS]` charge. |
| `struggle_manual_focus_hp_heal_pct` | `0.10` | Fraction of max HP healed per `HP` `[FOCUS]` charge on attack. |
| `struggle_perm_boost_cost` | `25.0` | `[STRUGGLE]` cost for a permanent Forge stat boost (`+ATK`/`+DEF`/`+HP`). |
| `struggle_respec_cost` | `15.0` | `[STRUGGLE]` cost to reallocate stats via `[RESPEC]` at equal `[PWR]`. |

### When a change takes effect
- `config.json` and the catalogs are read again as soon as the file changes, without a restart.
- `wild_event_tick_sec` and `pet_run_tick_sec` set the speed of a loop, read only when the bot starts.
- Two keys are not read by the game: the stages come from `expeditions.json`, not from `expedition_stage_count`; the length of a Survivor Run comes from `duration_sec` in `pet_stages.json`, not from `pet_run_duration_sec`.
- Several texts have fixed durations and percentages ("2 hours", "6 hours", "10:00", "30%"): they do not follow the configuration.
