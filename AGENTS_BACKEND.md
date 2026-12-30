# AGENTS_BACKEND.md — Backend, Gameplay, DB & Concurrency Pipeline

Operational guide for anyone (human or AI agent) modifying **game logic, cogs, services, models, core, SQLite database, locks, loops, multi-server safety, or JSON catalogs** in the **`(...)`** Discord bot (`discord.py 2.7.1`, `aiosqlite` in WAL mode, **Python 3.13** on Wispbyte).

> **Guiding principle:** these rules do **not** forbid working on any module. They define guardrails to prevent deadlocks, data loss, double-click exploits, multi-server leaks, or post-restart breakage. For universal rules and the Hand-off format, see [AGENTS.md](AGENTS.md).

---

## Phase 0 — Backend Orientation (Before planning)

Read only the documents relevant to the task before proposing or writing changes:

| Document | When to read it |
|---|---|
| `docs/STATUS.md` | **Always:** current status of all systems, known limits, and open tests on Discord. |
| `docs/ARCHITECTURE.md` | Changes to layers, locks, transactions, loops, persistent views, formulas, or the Watchdog. |
| `docs/DATA_AND_DATABASE.md` | Changes to `init_db.py`, `data/*.json`, `config*.json`, or balance tuning. |

---

## Quick Risk-Level Map (Backend)

| Level | Main areas / files | Typical impact if done wrong |
|---|---|---|
| **🔴 Critical** | `core/database.py`, `core/locks.py`, `models/base.py`, `init_db.py`, `main.py`, `services/down.py`, `services/combat.py`, `services/assault.py`, `services/expedition.py`, `services/survivor.py` | Deadlocks, data corruption or loss, exploits, global crash, or boot failure. |
| **🟠 High** | Persistent Views (`custom_id` in `cogs/` and `services/`), `tasks.loop` & `core/tasks.py`, multi-server isolation / telemetry (`services/anomalies.py`, `core/telemetry.py`, `cogs/feedback_engine.py`), `requirements.txt` & layering (`tests/test_architecture.py`) | Broken buttons after restart, permanently stopped loops, cross-server leaks, failed deploy on Wispbyte/CI. |
| **🟡 Medium** | `data/*.json`, `config.json`, `config.playtest.json`, `core/config.py`, `core/paths.py`, domain cogs (`building`, `crafting`, `gambling`, `gathering`, `inventory`, `npc`, `party`, `quest`, `player`) | Gameplay bugs, double-clicks, corrupted JSON cache, balance regressions, or Discord rate limits. |
| **🟢 Low** | Narrative text / descriptions, documentation (`docs/`, `README.md`), new tests in `tests/` | Minimal impact (verify JSON keys and `{...}` placeholders). |

---

## Phase 1 — Design Rules & Backend Constraints

### 1. Architecture & Layering
- One-way import direction: `cogs/` → `services/` → `models/` → `core/`.
- **Never `cogs` → `cogs`:** logic shared between two cogs must move into `services/`.
- *Note:* `tests/test_architecture.py` currently checks only top-level `*.py` files (`glob("*.py")`). If you introduce subdirectories inside a layer, extend the test to scan them recursively.

### 2. Concurrency, Locks & Transactions
- **Mandatory lock hierarchy (`core/locks.py`):**
  `expedition_*` → `enemy_*` / `dungeon_*` / `petrun_*` → `player_*`.
- To lock multiple players together, use **only** `lock_players(*ids)` (deterministic order). Never wait for a `player_*` lock while already holding another one.
- **No Discord calls under shared locks:** do not perform network/Discord calls while holding a lock contended by other players (`enemy_*`, `dungeon_*`, `expedition_*`, `quest_*`, etc.), otherwise Discord latency stalls other players and triggers the Watchdog's `LOCK_TIMEOUT` (>15s).
- **Anti-double-click:** checks before acquiring a lock are only for fast responses; always repeat the check (HP, `status`, cooldowns, resources, room/instance state) **inside** the lock against freshly reloaded data.
- **`transaction()` (`BEGIN IMMEDIATE`) transactions:**
  - Acquire locks and load objects **before** opening `transaction()`.
  - Pass the `db` connection to `save(db)`.
  - **Never** call Discord or open another write connection inside a transaction (all other writers remain blocked waiting).
  - After a rollback, discard modified objects and reload them from the DB.
- **Partial saves (`TrackedRow`):** `save()` writes only modified columns, but a JSON column (`inventory`, `storage`, `equipped`) is written as a whole: always mutate it under the `player_<id>` lock.
- **Kill/quest rewards:** save the dead enemy, release all locks, then call `services.combat.settle_kill()` or `player.pay_party_members()`.

### 3. Database & Migrations (`init_db.py`)
- Every new column or table requires **all three** steps:
  1. Update the `CREATE TABLE` statement in `init_db.py`.
  2. Add the SQL upgrade script in `MIGRATIONS[n]`, where `n` is the **starting version** (migrates from `n` to `n + 1`; e.g., to go from `1` to `2`, use `MIGRATIONS[1]`).
  3. Increment `SCHEMA_VERSION`.
- The bot refuses to start if the DB has a `PRAGMA user_version` higher than `SCHEMA_VERSION`.

### 4. Persistent Views (`custom_id`)
- Do not change or rename existing `custom_id` values without a backward-compatibility/migration plan: buttons on messages already posted on Discord would stop working after a restart.
- Every new persistent view (`timeout=None`) must be re-registered in `setup()`, `on_ready()`, or `cog_load()` and added to the table in `docs/ARCHITECTURE.md`.

### 5. Background Loops & Event Loop
- Decorate the body of every `tasks.loop` with `@keep_running` (`core/tasks.py`), otherwise `discord.py` permanently stops the loop on the first exception.
- To iterate over multiple independent entities (worlds, assaults, runs), use `for_each(..., limit=PARALLEL_TASKS)`.
- For one-shot async work, use `run_in_background()` (`core/tasks.py`), never untracked fire-and-forget tasks.
- Do not block the event loop with synchronous I/O or heavy CPU work (use `asyncio.to_thread` with a timeout).

### 6. Multi-Server, Security & Discord Resilience
- Always isolate queries, alerts (`#dev-anomalies`), `/playtest` sessions, and leaderboards by `guild_id`.
- Do not bypass `WorldBot.global_interaction_check` / `services.down.check_player_can_act` (`[WORLD LOCK]`, `[DOWN]`, `[DEAD]`).
- Preserve `MENTIONS` (`everyone=False, roles=False`) in `main.py` and validate user-supplied names with `core.ui.clean_name()`.
- Preserve Discord error handling (`404`/`429`) and throttling (`_LAST_EMBED_EDIT`, `petscreen_*` lock); do not add auto-attack buttons to the World Raid Boss (`is_boss == 1`).
- Telemetry (`record_telemetry_event`) must remain zero-cost when no `/playtest` session is active.

### 7. JSON Catalogs, Config & Paths
- **`load_json()`** returns a **shared in-RAM copy**: **never mutate it in place**.
- Every new key added to `config.json` must also be added with its production value to `DEFAULT_CONFIG` (`core/config.py`).
- Every new `.json` file must be registered in `core/paths.py` (with the `*_FILE` suffix) and aligned with the count check in `tests/test_catalogs.py`. **Warning:** `test_catalogs.py` scans *every* `*.json` file in the root and in `data/`; even a temporary or debug JSON file left in the root will fail the suite.
- **NON-NEGOTIABLE RULE (Playtest phase):** during the playtest phase keep `"playtest_mode": true` in `config.json` (leaving `DEFAULT_CONFIG["playtest_mode"] = False` in `core/config.py`) with override via the `PLAYTEST_MODE` environment variable (`1/true/yes/on` or `0/false/no/off`, applied in `get_config()` before the `config.playtest.json` overlay). In `pytest`, `tests/conftest.py` forces `PLAYTEST_MODE=false` for all tests except those marked `@pytest.mark.repo_playtest_config`. Only at production release should `"playtest_mode": false` be set (or `PLAYTEST_MODE=false` on Wispbyte).
- Always resolve files via `core.paths.project_path(...)` (the project must work from any `cwd`).
- Known parameters to keep in mind: `expedition_stage_count` and `pet_run_duration_sec` are currently not read by the game; `wild_event_tick_sec` and `pet_run_tick_sec` only take effect after a restart.

### 8. Dependencies (`requirements.txt`)
- Every new Python dependency must be pinned in `requirements.txt` to a version compatible with **Python 3.13** on Wispbyte.

---

## Phase 2 — Backend Verification & Testing (Before hand-off)

1. Always run the mandatory checks listed in [AGENTS.md](AGENTS.md) (`.venv\Scripts\python.exe -m ruff check .` and `.venv\Scripts\python.exe -m pytest`, both exit code `0`).
2. **Do not** delete or weaken existing tests to make the suite pass. Add targeted tests for new logic or edge cases (concurrency, double-click/exploits, Discord errors, multi-server isolation, catalog integrity).
3. Update the documentation in `docs/` (`ARCHITECTURE.md`, `DATA_AND_DATABASE.md`, `STATUS.md`) if you changed the DB schema, catalogs, persistent views, dependencies, or visible behavior.
4. Include the **Review Hand-off** block described in [AGENTS.md](AGENTS.md).
