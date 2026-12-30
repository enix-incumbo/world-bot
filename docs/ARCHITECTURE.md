# System Architecture & Technical Reference

This document describes the runtime architecture, module responsibilities, concurrency/locking conventions, persistence model, combat math, and self-healing subsystems of the bot.

---

## 1. Boot Lifecycle & Startup Flow

```mermaid
flowchart TD
    A["py main.py"] --> B["load_dotenv() + DISCORD_TOKEN check"]
    B --> C["WorldBot.setup_hook()"]
    C --> D["init_db() — WAL mode + 24 tables + versioned migrations"]
    D --> E["PLAYTEST MODE ON warning, if enabled"]
    E --> F["Attach global interaction_check & on_error"]
    F --> G["Load all 16 Cogs in cogs/\nsetup() registers ForestUnlockView, BuildingView, SanctuaryDashboardView\nExpedition.cog_load() restores expeditions"]
    G --> H["Gateway Ready -> on_ready()"]
    H --> I["Sync app_commands per guild"]
    H --> J["Cog on_ready() recovery:\nCombat, Player, NPC, Exploration, PetSanctuary, World"]
    J --> K["Background tasks.loop active:\nCombat, World, Quest, Assault, Expedition, PetSanctuary, Watchdog\n(the Watchdog first restores the open playtest sessions)"]
```

1. **Entry Point (`main.py`):** Loads `.env` via `python-dotenv`, validates `DISCORD_TOKEN` (exiting cleanly with code `1` if absent), initializes `WorldBot` with the default intents plus members and message content. A server that adds the bot later gets its commands and its World from the `on_guild_join` listeners of `main.py` and `world.py`.
2. **Global Interaction Guard (`WorldBot.global_interaction_check`):** Intercepts every slash command before execution and runs `services.down.check_player_can_act(...)`:
   - Allows unregistered users **only** on `/initialize`, `/reset_enemy`, `/raidboss`.
   - Enforces `[WORLD LOCK]` (`player.home_guild_id == interaction.guild_id`).
   - Blocks `[DEAD]` (Permadeath) and `[DOWN]` (prompts `[STRUGGLE]` / `[GIVE UP]`) players on all gameplay commands while allowing `/feedback`, `/dev_note`, `/export_telemetry`, and `/playtest *` (`bypass_down_and_dead=True`).
3. **Global Error Routing:** Uncaught slash command errors (`WorldBot.global_tree_error`), View component errors (`discord.ui.View.on_error`, `discord.ui.LayoutView.on_error`), and Modal errors (`discord.ui.Modal.on_error`), hooked by `FeedbackEngineCog._install_global_ui_error_hooks()`, are automatically sent to `services/anomalies.py` (`dispatch_anomaly`), logged to `anomalies_log`, printed in the console, and posted to the `#dev-anomalies` channel of the affected server only. An equal alert is shown at most once every 10 minutes (`ALERT_REPEAT_SEC`), with the number of hidden repetitions; alerts without a known server reach only the console and the table.

---

## 2. Core Modules

| File | Role & Key Exports |
|---|---|
| `main.py` | `WorldBot` subclass, dynamic Cog loader (`cogs/*.py`), guild slash-command sync, global interaction check and tree error handler. |
| `init_db.py` | Synchronous idempotent SQLite bootstrapper (`init_db(db_file=DB_FILE)`). Enables `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=10000`, creates all **24 tables**, and applies the scripts in `MIGRATIONS` up to `SCHEMA_VERSION`. A database older than schema versions is renamed to `<name>.old-<date>`, never deleted. |

The code is divided in four layers. Each one uses only those below it: `cogs/` -> `services/` -> `models/` -> `core/`. Cogs never import each other; what two cogs share belongs to `services/`. `tests/test_architecture.py` checks these rules.

### Shared helpers (`core/`)

| Module | Contents |
|---|---|
| `paths.py` | `project_path()`, `DB_FILE`, every catalog path (`*_FILE`), and static asset directories (`FONTS_DIR`, `UI_FRAMES_DIR`, `PET_ASSETS_DIR`, `NPC_ASSETS_DIR`). |
| `config.py` | `DEFAULT_CONFIG` (66 keys), `load_json()` with its cache, `get_config()` with playtest mode. |
| `database.py` | `open_db()`, `transaction()`, connection reuse. |
| `locks.py` | `TrackedEntityLock` registry: `get_entity_lock`, `lock_players`, `get_stuck_entity_locks`. |
| `tasks.py` | `keep_running`, `for_each`, `run_in_background`, `PARALLEL_TASKS`. |
| `telemetry.py` | Playtest events: `record_telemetry_event`, `record_cooldown_friction`, `track_combat_engagement`. |
| `ui.py` | Custom emojis (`EMOJI_*`), `render_bar`, `get_health_color`, `get_uncanny_footer`, name helpers. |
| `ui_render.py` | Pillow rendering primitives, `STYLE_BIBLE.md` design tokens (including `[PLAYERAGENCY]` / `[STRUGGLE]` palette), font caches (`Chakra Petch`, `Chakra Petch Italic`, `JetBrains Mono`, `VT323`), separate bounded backdrop/thumb caches (`ImageOps.fit`), cached `2×`-antialiased sprites, per-loop render semaphore (`run_render_job`), and URL-keyed avatar LRU cache. |
| `logs.py` | `log_ignored`. |

### Data objects (`models/`)

| Module | Contents |
|---|---|
| `base.py` | `TrackedRow`: saves only the changed columns. |
| `player.py` | `Player` (stats, `bonus_def`/`bonus_hp`, `[STRUGGLE]`/Agency fields & cap, 7 equipment slots, inventory, storage, quests), `remove_from_party`, `is_nickname_taken`. |
| `pet.py` | `PlayerPet` (`get_active_pet()`, `unlock_or_duplicate()`, `get_effective_stats()`). |
| `enemy.py` | `Enemy` (`is_boss`, `get_power()`, `take_damage()`, `take_true_damage()`, attack logs) and `compute_entity_power()`. |
| `dungeon.py` | `DungeonInstance`. |

### Game rules (`services/`)

A service also contains the panels it posts by itself, such as the battle message of an enemy.

| Module | Contents |
|---|---|
| `down.py` | `check_player_can_act()`, `DownStruggleView`, `build_down_embed()`. |
| `spawning.py` | `roll_enemy_rarity_and_stats()`. |
| `combat.py` | `EnemyBattleView`, damage records, kills, `%`-damage rewards (`settle_kill`), enemy messages. |
| `assault.py` | Course of an `/assault`: guards, Lair Boss, `finish_assault()`. |
| `dungeon.py` | Dungeon rooms, chests and invitations. |
| `exploration.py` | Course of an `/explore` thread and its cutoff. |
| `expedition.py` | Course of a World expedition: `advance_expedition()`, its stages and buttons. |
| `sanctuary.py` | Sanctuary thread, dashboard, Soul Forge, starter pet. |
| `survivor.py` | Survivor Run stats, live screen, `start_pet_survivor_run()`, `finish_pet_run()`. |
| `pet_duel.py` | `/pet_duel` challenge and simulation. |
| `purification.py` | World Purification progress and bonuses. |
| `anomalies.py` | `dispatch_anomaly()`, `#dev-anomalies` channels. |
| `agency.py` | Base `[PLAYERAGENCY]` & `[STRUGGLE]` engine: awakening/confiscation state mutators, cooldown & auto-attack limit burning, `AUTO`/`MANUAL` combat offense & defense hooks, anti-farming combat/down recharge, Focus/Forge/Respec atomic actions, and guild-scoped `[PLAYERAGENCY]` Discord role lifecycle (`agency_role_<guild_id>` lock + Gateway-lag mini-cache). |
| `agency_ui.py` | Perceptual `[PLAYERAGENCY]` menu (`1200×675 .webp`, `@lru_cache(maxsize=2)` base plate, zero `[STRUGGLE]` digits), ephemeral in-place Components V2 `AgencyMenuView`, and Narrator `C2` awakening climax (`AwakeningClimaxView` / `send_awakening_climax`). |
| `profile_card.py` | Dynamic `/profile` card (`Pillow` pre-baked `1×` plate + `2×` sprites → `.webp`, live Discord PFP cached by `avatar.url`, dynamic `[LOCKED]`/`[PLAYERAGENCY]` slot and `bonus_def`) and Components V2 `ProfileCardView` (with optional `[PLAYERAGENCY]` button & V2 fallback). |
| `npc_dialogue.py` | Reusable Undertale/Deltarune-inspired NPC Dialogue Box + dedicated Narrator `C2` box (`1200×500 .webp`, `VT323` + `Chakra Petch Italic` with automatic catalog entity highlighting, color portraits in `assets/npcs/` + `[???]` fallback) and forward-only Components V2 views (`NpcCutsceneView`/`NpcCutsceneNextButton`, `NpcDialogueBoxView`, `NpcInteractStepView`). |
| `playtest_report.py` | `generate_playtest_report()`. |

A few functions import another service when they run, because the two need each other: `combat` -> `assault` / `dungeon` (a kill opens the next phase or room, which spawns enemies), `sanctuary` -> `survivor`, `agency` -> `agency_ui` (lazy awakening climax), and `profile_card` <-> `agency_ui` (lazy in-place navigation between `/profile` and `[PLAYERAGENCY]`).

---

## 3. Modular Cogs (`cogs/`)

| Cog File | Primary Responsibilities | Background Tasks / Listeners | Notes |
|---|---|---|---|
| `world.py` | Auto-provisions `--WORLD 1--` (`#heart`, `#hub`), spawns periodic wild mobs in `#forest`/`#cave`, runs public `[EVENT]` swarm threads, `/leaderboard`. | `wild_enemy_loop` (60s), `wild_event_combat_loop` (dynamic `wild_event_tick_sec`), `on_ready`, `on_guild_join` | — |
| `player.py` | `/initialize`, `/profile`, `/hub_heal`, `/level_up`, `/help`, Forest unlock collective poll (`ForestUnlockView`), Aria's arrival event (`aria_fall_delay_sec`, 20s). | `on_ready` (re-registers `DownStruggleView` for `[DOWN]` players, repeats an interrupted Aria introduction) | — |
| `combat.py` | Class skills (`/slay`, `/bolt`, `/taunt`, `/heal`), `/target`, Admin spawns (`/enemy`, `/raidboss`, `/reset_enemy`), Raid Boss periodic attacks. | `raidboss_ai_loop` (15s), `on_ready` (re-registers `EnemyBattleView`) | — |
| `assault.py` | `/assault` 2-phase instanced Lair Raids (Solo/Party, 10m cutoff, Phase 1 Guards -> Phase 2 Boss + Minion auras `DEF_SHIELD`/`REGEN`, Damage Chart). | `assault_monitor_loop` (5s) | — |
| `exploration.py` | `/explore` (2h private thread, CET Day/Night Dungeon rolls, restart-safe `active_explorations`), multi-room Dungeon Crawler. | `on_ready` (recovers `dungeon_instances`, `active_explorations`) | — |
| `expedition.py` | `/expedition` (recruitment, then a 6h Mass Expedition in stages, unlocking `#cave`). State and deadlines live in `expedition_instances`. | `expedition_loop` (10s), `cog_load` (extends deadlines, re-registers buttons) | — |
| `pet_sanctuary.py` | `/sanctuary`, `/pet_gacha`, `/pet_duel`, persistent Sanctuary Dashboard, Soul Forge upgrades, Components V2 (`LayoutView`) 10-minute Survivor runs, AFK auto-pause/cancel, World Purification milestones. | `survivor_ticker_loop` (dynamic `pet_run_tick_sec`), `on_ready` (re-registers `ActiveRunControlView`) | — |
| `building.py` | `/build` persistent Hub civic construction (`BuildingView` with `1x`, `2x`, `5x`, `ALL` contributions). | Static persistent views registered in `setup()` | Reads `buildings.json`, writes `server_buildings` |
| `crafting.py` | `/craft` interactive recipe selector (requires `[CRAFTING_STATION]`). | — | Reads `crafting.json` & `items.json` |
| `gambling.py` | `/coin_flip` Heads/Tails wagering (requires `[GAMBLING_STATION]`). | — | Emits `RESOURCE_FLOW` telemetry |
| `gathering.py` | `/gather` & `/search` wild zone resource collection with World Purification cooldown/yield modifiers. | — | Calls `Player.progress_quest("gather", ...)` |
| `inventory.py` | `/inventory`, `/storage`, `/equip`, `/use`, `/discard`, `/info` (7 equipment slots; limits in section 6). | — | Uses `DEFAULT_EQUIP_SLOTS` from `models/player.py` |
| `npc.py` | `/interact` private NPC dialogue threads (created on `#hub` with `invitable=False`), dynamic zone-aware branches, Aria attack panic & blacklist protocol. | `on_ready` (re-registers `NpcInteractionView`) | Reads `npcs.json` |
| `party.py` | `/party`, `/party_invite`, `/party_leave` (max 5 members, leader handoff on departure). | — | Shared by `quest.py`, `exploration.py`, `assault.py` |
| `quest.py` | `/quest` public & shared party contracts (`[QUEST_BOARD]`). | `quest_restock_loop` (60s; restocks each World every `quest_restock_interval_sec`, one copy per quest up to 1 every 5 living players) | Syncs with `Player.progress_quest()` |
| `feedback_engine.py` | `/playtest start/end/status`, `/export_telemetry`, `/feedback`, `/dev_note`, JSON analytics generator with KPI balance warnings, `#dev-anomalies` alerting, self-healing Watchdog. | `watchdog_loop` (60s) | — |

---

## 4. Concurrency, Locking & SQLite Safety

### Standardized Database Access (`core.database.open_db`)
All database I/O uses `async with open_db(DB_FILE) as db:`, which gives exclusive use of a connection and guarantees:
- Finished connections are reused (up to `MAX_IDLE_CONNECTIONS`): opening one costs ten times more than a query
- Uncommitted changes are undone at the end of the block; a connection that raised an error is closed, never reused
- Connection timeout `15.0s`
- `db.row_factory = aiosqlite.Row`
- `PRAGMA busy_timeout = 10000;` (paired with WAL mode from `init_db.py`)

### Multi-Table Changes (`core.database.transaction`)
`async with transaction() as db:` saves several changes together: it commits at the end and undoes everything on error. Registration, donations, healing, party changes, quest completion, group explorations, assault start/end, expedition stages, giving up, Survivor Run payouts and duel wagers use it.
- Take entity locks and load the objects **before** opening it, then pass the connection: `await player.save(db)`.
- Inside it, never open another writing connection (`save()` without `db`, `dispatch_anomaly()`) and never call Discord: every other writer is waiting.
- After a rollback, discard the objects saved in it and load them again.

### Column-Level Saves (`models.base.TrackedRow`)
`Player.save()` and `Enemy.save()` write only the columns changed since the object was loaded, so an older copy cannot undo changes made elsewhere. A row deleted in the meantime (a dead enemy) is not recreated. A column is still saved whole: two changes to the same `inventory` need the player's lock.

### Tracked Entity Locks (`core/locks.py`)
In-memory `asyncio.Lock` wrappers (`TrackedEntityLock`) serialize concurrent mutations per domain entity and record `acquired_at`:
- `player_<user_id>` — player HP, inventory, cooldowns, status, Pet upgrades
- `enemy_<instance_id>` — enemy HP, taunt, attack logs
- `dungeon_<thread_id>` — Dungeon room traversal & chest unlock
- `petrun_<thread_id>` — Survivor tick & Level-Up card picks
- `petscreen_<thread_id>` — the message of a Survivor run, held only while editing it
- `quest_<guild_id>` — public quest board stock
- `expedition_<guild_id>` — expedition stage, roster and reactions
- `forest_unlock_<guild_id>` — votes of the poll that opens `#forest`
- `aria_intro_<guild_id>` — Aria's arrival, so that it plays once
- `agency_role_<guild_id>` — creation and DB sync of the `[PLAYERAGENCY]` role

**Lock rules**
1. Acquire the outer entity (`enemy_*`, `dungeon_*`, `petrun_*`) before `player_*`; `expedition_*` comes before all of them.
2. To hold several players at once, use only `lock_players(*ids)`, which always acquires in the same order. Never wait for another player's lock while holding one.
3. No Discord calls while holding a lock other players may be waiting for. *(Some commands still answer while holding the lock of the player who used them.)*
4. Kill rewards: save the dead enemy, release every lock, then call `services.combat.settle_kill()`, which pays the contributors one at a time. After `Player.progress_quest()`, release the lock and call `pay_party_members()`.
5. Checks made before a lock only give an early answer. Repeat them on freshly loaded data under the lock (`skill_refusal`, `explore_refusal`, `assault_refusal`): two clicks sent together both pass the first check.

A lock held `> 15s` is reported by `watchdog_loop` to its own World, never forced open: its owner is still running. Unused locks disappear by themselves (`WeakValueDictionary`).

### Background Loops
Every `tasks.loop` body has `@keep_running` under it, because discord.py stops a loop for good at the first unhandled exception. Loops over several entities use `for_each(items, handler, ...)`, so an error on one entity does not affect the others; `limit=PARALLEL_TASKS` handles up to 10 together, so a slow Discord answer does not hold back the other Worlds. Survivor screens are refreshed in background, one update at a time per run: the last state always appears and never covers the final report (`petscreen_<thread_id>` lock). One-off delayed work (such as closing a finished assault thread) goes through `run_in_background()`.

---

## 5. Persistent UI View Registry

All long-lived interactive views use `timeout=None` and deterministic `custom_id`s so Discord buttons and dropdowns survive bot restarts cleanly:

| View Class | Module | `custom_id` Pattern | Re-Registration Point |
|---|---|---|---|
| `ForestUnlockView` | `cogs/player.py` | `"btn_forest_unlock"` | `cogs/player.py:setup()` |
| `BuildingView` | `cogs/building.py` | `f"build:{building_name}:{1\|2\|5\|ALL}"` | `cogs/building.py:setup()` (all buildings from `buildings.json`) |
| `SanctuaryDashboardView` | `services/sanctuary.py` | `"sanctuary:start_run"`, `"sanctuary:upgrade_pet"`, `"sanctuary:switch_pet"`, `"sanctuary:refresh"` | `cogs/pet_sanctuary.py:setup()` (resolves owner via `players.sanctuary_thread_id`) |
| `ActiveRunControlView` | `services/survivor.py` | `f"petrun:perk:{tid}:{idx}:{perk_id}"`, `f"petrun:retreat:{tid}"` | `PetSanctuaryCog.on_ready()` from `active_pet_runs` |
| `EnemyBattleView` | `services/combat.py` | `f"enemy_atk:{instance_id}"` | `Combat.on_ready()` from `active_enemies WHERE is_boss != 1` |
| `DownStruggleView` | `services/down.py` | `f"down:struggle:{uid}"`, `f"down:giveup:{uid}"` | `PlayerSetup.on_ready()` from `players WHERE status = 'DOWN'` |
| `NpcInteractionView` | `cogs/npc.py` | `f"npc_sel:{guild_id}:{uid}:{npc_name}"` | `NpcSystem.on_ready()` from `npc_threads` *(Components V2 `LayoutView`)* |
| `NpcCutsceneNextButton` | `services/npc_dialogue.py` | `f"npcdlg:next:{scene}:{gid}:{step}"` | `cogs/player.py:setup()` via `bot.add_dynamic_items(...)` |
| `DungeonAcceptView` | `services/dungeon.py` | `f"daccept:enter:{tid}"`, `f"daccept:ignore:{tid}"` | `Exploration.on_ready()` from `active_explorations` |
| `DungeonChestView` | `services/dungeon.py` | `f"dchest:{tid}"` | `Exploration.on_ready()` from `dungeon_instances` |
| `ExpeditionRecruitView` | `services/expedition.py` | `f"exp:join:{guild_id}"`, `f"exp:launch:{guild_id}"` | `Expedition.cog_load()` from `expedition_instances` |
| `ExpeditionDisasterView` | `services/expedition.py` | `f"exp:react:{guild_id}:{stage}:{choice_id}"` | `Expedition.cog_load()` from `expedition_instances` |
| `DungeonRoomView` | `services/dungeon.py` | `f"dchoice:{tid}:{next_room}"` | `Exploration.on_ready()` from `dungeon_instances` |
| `WildEventAnnouncementView` | `cogs/world.py` | `f"wild_ev_join_{tid}"` | `WorldSystem.on_ready()` from `active_wild_events` |
| `WildEventThreadControlView` | `cogs/world.py` | `f"wild_ev_flee_{tid}"` | `WorldSystem.on_ready()` from `active_wild_events` |

---

## 6. Combat & Progression Formulas

- **Damage Mitigation (`Player.take_damage` / `Enemy.take_damage`):**
  ```text
  effective_damage = max(0.1, round(raw_damage * max(0.0, (100 - DEF) / 100), 1))
  ```
  Player `DEF` mitigation is capped at `max_player_def_mitigation_pct` (`75.0%` by default). `/bolt` uses `Enemy.take_true_damage()`, which ignores `DEF`.
- **Player Total Stats (`models.Player`):**
  - `ATK = bonus_atk + sum(equipped_item.stats.ATK)`; classes have no ATK of their own, only a starting weapon
  - `DEF = bonus_def + sum(equipped_item.stats.DEF)`
  - `Power = round(level * 20 + ATK * 3 + DEF * 3 + hp_max / 10, 1)`, used by `/leaderboard`, `/assault`, and `[STRUGGLE]` combat recharge
- **Enemy Combat Power (`models.enemy.compute_entity_power` / `Enemy.get_power`):**
  - `Enemy Power = round(ATK * 6 + DEF * 4 + hp_max * 0.45, 1)`
- **Base `[PLAYERAGENCY]` & `[STRUGGLE]` (`services/agency.py`):**
  - Unlocked at `/level_up` → Lv. 2 or on the 3rd `[STRUGGLE]` click when rising from `[DOWN]` at Lv. 1; confiscated on `[GIVE UP]` (`[DEAD]`), which also revokes the guild's `[PLAYERAGENCY]` Discord role.
  - Dynamic cap: `min(struggle_max_cap, struggle_base_cap + floor(struggle_cap_growth_scale * sqrt(struggle_burned_total)))` (defaults: `15.0` → `100.0`, initial spark `60%` = `9.0`). Never shown as digits in UI.
  - Recharge: combat requires `enemy_power / player_power >= 0.75` and is capped per `(enemy.instance_id, user_id)` (`8.0`); rising from `[DOWN]` recharges `55%` of cap only if `peak_hp_pct_since_down >= 0.40`, then resets peak to `0.0`.
  - Menu actions: `FOCUS` (`3` charges, cost `8.0`: `ATK` `×1.35`, `DEF` `-35%`, `HP` Vital Surge `10% hp_max` heal), permanent `FORGE` (cost `25.0`: `+1 ATK`, `+1 DEF`, or `+10 HP`), and `RESPEC` (cost `15.0`: `1 ATK ↔ 1 DEF ↔ 30 HP` at `3.0 PWR` parity, restricted strictly to allocatable `bonus_atk`/`bonus_def`/`bonus_hp` with `hp_max >= 10`).
- **Carrying Limits (`Player.add_item` / `Player.add_to_storage`):** 12 standard slots (weapons and armor: 1 per slot; consumables: 99 per slot) and 18 material slots (9 per slot). `[ESSENCE]` takes no space. `[STORAGE]` has the same limits and refuses `[ESSENCE]`.
- **Enemy `is_boss` Modes:**
  - `0` — Standard wild, `[EVENT]`, Dungeon, Expedition, or Assault Guard/Minion enemy. Each player has a limited number of physical auto-attacks per instance (`max_auto_attacks` in `enemies.json`, from 2 to 6; counted in `enemy_attack_logs`). The enemy strikes back after each one, at the taunting Guardian if there is one.
  - `1` — **World Raid Boss** (`/raidboss`). Rejects physical auto-attacks; preserves its 3-field `🎯 LOCKED AGGRO` embed without a battle button; damaged exclusively via class skills (`/slay`, `/bolt`) and tanked via `/taunt`. It strikes every `attack_cooldown` seconds (1800 in `bosses.json`) a target announced in advance (`boss_target_id`). A kill gives the default 25 EXP and 1–2 `[ESSENCE]`, multiplied by rarity: `bosses.json` has no rewards yet.
  - `2` — **Assault Lair Boss** (`/assault` Phase 2). Allows unlimited physical auto-attacks + class skills; strikes a random living participant (or taunting Guardian) every `attack_interval_sec` seconds via `assault_monitor_loop`.
- **Proportional Damage Split:** Wild/event mobs (`enemy_damage_logs`) and Assault mobs/bosses (`active_assaults.mob_damage_map_json` & `damage_map_json`) distribute EXP and `[ESSENCE]` proportionally to each player's `%` of total damage dealt, while material/boss drops go to the Last-Hitter.
- **Assault Rewards:** guards and minions give no `[ESSENCE]`. `finish_assault()` pays the boss EXP, the `[ESSENCE]` pool and the exclusive drops only on victory; a timeout or a wipe gives zero `[ESSENCE]`.
- **World `[EVENT]`:** every `wild_event_tick_sec` each living mob strikes a random participant; reinforcements arrive up to `wild_event_max_mobs`.
- **Expedition:** the HP of a stage enemy is `base_hp_per_player` multiplied by the participants, counted as at least `expedition_min_scaling_players`; penalties and disasters are multiplied by `expedition_damage_multiplier`.
- **Pets (`PlayerPet.get_effective_stats`):** each duplicate gives `+5%` to HP, ATK and DEF. One Soul Forge upgrade gives +18 HP, +3 ATK, +2% DEF (75% at most), -0.10s ticker (0.8s at least) or +15% run EXP, and costs `15 * next_level ^ 1.4` Soul Dust (`pet_upgrade_base_cost`, `pet_upgrade_cost_exponent`).
- **Survivor Run:** the EXP needed for the next run level is `35 * 1.28 ^ (run_level - 1)`; each level pauses the run and offers 3 cards. The Stage Boss arrives after `duration_sec` (600) and grows stronger every `escalation_interval_sec`. The Soul Dust collected is kept whatever the end; a victory adds the boss reward and one World Purification clear.

---

## 7. Telemetry Bus & Self-Healing Watchdog

- **Zero-Overhead Telemetry (`core/telemetry.py`):** `record_telemetry_event()` checks the in-memory `_ACTIVE_PLAYTESTS` (one session per World); when no session is running anywhere, it returns immediately with zero DB writes. When active, inserts run as fire-and-forget `asyncio` tasks.
- **60-Second Self-Healing Watchdog (`cogs/feedback_engine.py`):** Automatically detects, heals, and reports to `#dev-anomalies`:
  1. `LOCK_TIMEOUT` — any `TrackedEntityLock` held `> 15s` (report only, once per hold).
  2. `ZOMBIE_PET_RUN` — `active_pet_runs` exceeding `720s` of run time, or a stale tick `> 180s` while not paused (credits 100% Soul Dust).
  3. `ZOMBIE_DUNGEON_INSTANCE` — `dungeon_instances` past `expire_time + 90s`.
  4. `ZOMBIE_ENEMY_INSTANCE` — `active_enemies` past `despawn_at + 180s` (`NULL` means the enemy never leaves on its own).
  5. `ANOMALY_ZOMBIE_ASSAULT` — `active_assaults` exceeding `720s` or `expire_time + 120s`.
  6. `ZOMBIE_EXPLORATION_INSTANCE` — `active_explorations` past `expire_time + 90s`.
  7. `ZOMBIE_EXPEDITION_INSTANCE` / `ZOMBIE_EXPEDITION_LOCK` — expired `expedition_instances` (`end_time + 180s`) or `worlds.expedition_active = 1` without a matching expedition row.
