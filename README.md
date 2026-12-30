# `(...)` — Multiplayer Co-op RPG & Uncanny Meta-ARG Discord Bot

A data-driven multiplayer cooperative RPG and uncanny terminal Meta-ARG bot built with **`discord.py >= 2.6`** (including Discord Components V2 `LayoutView`), **`aiosqlite`** (SQLite WAL mode), and **`Pillow`** (dynamic `.webp` card rendering).

Each Discord server operates as an autonomous **World** (`--WORLD 1--`) with shared world progression, civic construction, tactical class combat, permadeath stakes, private exploration/dungeon threads, rapid boss lair assaults, a real-time roguelite **Pet Sanctuary Survivor** engine, an interactive ARG NPC (**Aria**), and a built-in playtest telemetry & self-healing Watchdog suite.

---

## Core Feature Matrix

| Pillar | Highlights |
|---|---|
| **World & HUB Lifecycle** | Auto-provisions `--WORLD 1--` with `#heart` (10,000 HP world core), `#hub`, `#dev-anomalies`, progressive unlock of `#forest` (collective poll) and `#cave` (6-hour Mass Expedition). |
| **Player Classes & Combat** | 4 classes (`WARRIOR`, `WIZARD`, `GUARDIAN`, `HEALER`) with dedicated class skills (`/slay`, `/bolt`, `/taunt`, `/heal`), auto-attack battle embeds, proportional `%`-damage EXP/`[ESSENCE]` splits, and 3 enemy tiers (`Wild/Dungeon`, `World Raid Boss`, `Assault Lair Boss`). |
| **High-Stakes Permadeath & Multi-World Lock** | Players hitting `0 HP` drop `[DOWN]` and must choose `[STRUGGLE]` (willpower recovery to `1 HP`) or `[GIVE UP]` (permanent `[DEAD]` status revoking World access). Players are bound to one `home_guild_id`. |
| **Civic Construction & Economy** | Server-wide Hub projects (`[QUEST_BOARD]`, `[CRAFTING_STATION]`, `[GAMBLING_STATION]`, `[STORAGE]`) unlocked via collective donations; gathering (`/gather`, `/search`), crafting (`/craft`), coin-flip gambling (`/coin_flip`), and personal vault (`/storage`). |
| **Party & Shared Quests** | Cooperative `[PARTY]` system with shared kill/gather quests, split rewards, group explorations, dungeons, and lair assaults. |
| **Exploration, Dungeons & Expeditions** | 2-hour private `/explore` threads (30% Day / 50% Night CET Dungeon discovery), multi-room `dungeons.json` crawler (`safe`, `combat`, `chest`, `mini-boss`, `exit`), and 6-hour server-wide `/expedition` events. |
| **Rapid Lair Assaults (`/assault`)** | 5–10 minute Solo/Party instanced raids in wild zones: Phase 1 Entrance Guards -> Phase 2 Lair Boss with active 15s strikes, `/taunt` interception, minion auras (`DEF_SHIELD` / `REGEN`), and an end-of-raid Damage Chart. |
| **Pet Sanctuary Survivor & Purifications** | Private `#sanctuary-<nick>` hub thread, real-time Components V2 roguelite survivor runs (`10:00` swarm + Stage Boss), Level-Up card drafts, Soul Dust upgrades, Void Gacha (`/pet_gacha`), PvP Pet Duels (`/pet_duel`), and collective **World Purification** global buffs. |
| **Meta-ARG NPC (`Aria`)** | Uncanny guide arrival sequence in `#hub`, private dialogue threads via `/interact`, dynamic channel-aware branches, and a public panic/blacklist incident if a player attacks her. |
| **Telemetry & Self-Healing Watchdog** | Zero-overhead async telemetry bus (`/playtest start/end/status`, `/feedback`, `/dev_note`, `/export_telemetry`), automated balance KPI warnings, and a 60s Watchdog that reports stuck locks and heals zombie instances. |

---

## Quickstart & Setup

### Prerequisites
- **Python 3.11+** (tested on Python 3.15 locally and 3.13 on GitHub, with `discord.py 2.7.1`)
- A Discord Bot application from the [Discord Developer Portal](https://discord.com/developers/applications) with the following **Privileged Gateway Intents** enabled:
  - **Server Members Intent** (`intents.members`)
  - **Message Content Intent** (`intents.message_content`)
- Bot server permissions: `View Channels`, `Manage Channels`, `Manage Roles` (hides the World from `[DEAD]` players and assigns/revokes the `[PLAYERAGENCY]` role), `Manage Threads`, `Send Messages`, `Send Messages in Threads`, `Create Public/Private Threads`, `Embed Links`, `Manage Messages`, `Pin Messages`, `Read Message History`, `Mention Everyone` (only for the `/expedition` call).

### Installation
```powershell
# 1. Create and activate a virtual environment (recommended)
py -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment variables
Copy-Item .env.example .env
# Edit .env and set DISCORD_TOKEN=your_bot_token_here

# 4. Run the bot (database.db is initialized automatically on startup)
py main.py
```

Set `WORLD_BOT_DB` to use a different database file (for example on a staging bot).

### Running the checks
```powershell
pip install -r requirements-dev.txt
py -m ruff check .
py -m pytest
```
The tests use a temporary database and never connect to Discord.

### Playtest mode
During the playtest phase, `"playtest_mode": true` is kept in `config.json` (while `DEFAULT_CONFIG["playtest_mode"]` stays `False`), applying `config.playtest.json` on top of it: short timers and an expedition that a single tester can finish, with every stage still in place. Set `PLAYTEST_MODE=false` (or `true`) in the environment / `.env` to override `config.json` without editing it; the console prints a warning at startup when it is on. In `pytest`, `tests/conftest.py` forces `PLAYTEST_MODE=false` for all tests except those marked `@pytest.mark.repo_playtest_config`. The values are listed in [Data Catalogs & Database Schema](docs/DATA_AND_DATABASE.md#playtest-mode-configplaytestjson).

### First launch

On first launch inside a server, `WorldSystem` automatically creates `--WORLD 1--` (`#heart`, `#hub`) and `#dev-anomalies`, and `WorldBot.on_ready` synchronizes all slash commands to each connected guild.

---

## Slash Command Reference

### Player Commands
| Command | Parameters | Description |
|---|---|---|
| `/initialize` | — | Register as a player, pick a Class, and bind a Starter Pet |
| `/profile` | — | Inspect stats, level, HP/EXP bars, active Pet, and locked target |
| `/hub_heal` | — | Rest in `#hub` to restore 100% HP (1h cooldown) |
| `/level_up` | — | Level up when EXP threshold is met and claim level rewards |
| `/help` | — | Open the system orientation index (also shown by Aria on her arrival) |
| `/inventory` | — | Interactive inventory & equipment manager (12 item slots + 18 material slots) |
| `/storage` | — | Open personal `[STORAGE]` vault in `#hub` |
| `/equip` | `item` | Equip a weapon or armor piece |
| `/use` | `item` | Consume a potion or food item |
| `/discard` | `item`, `amount?` | Permanently discard items from inventory |
| `/info` | `item` | Inspect stats and description of an owned item |
| `/target` | `target` | Lock onto an active enemy or clear target with `[NONE]` |
| `/slay` | `target` | `[WARRIOR]` Deal `ATK × 2` physical damage (5m CD) |
| `/bolt` | `target` | `[WIZARD]` Deal `ATK × 3` true damage ignoring DEF (10m CD) |
| `/taunt` | `target` | `[GUARDIAN]` Force enemy/boss aggro onto yourself (5m CD) |
| `/heal` | `target` | `[HEALER]` Restore 15% Max HP to an ally (10m CD) |
| `/gather` | — | Harvest raw resources in `#forest` or `#cave` |
| `/search` | — | Scavenge loose items and rare finds in wild zones (nothing to find in `#cave` yet) |
| `/build` | `building` | Start or contribute to a Hub civic construction project |
| `/craft` | — | Open `[CRAFTING_STATION]` recipe menu |
| `/quest` | — | Open `[QUEST_BOARD]` public & shared party contracts |
| `/coin_flip` | `bet` | Wager 1–4000 `[ESSENCE]`, or `all` (4000 at most), on Heads/Tails at `[GAMBLING_STATION]` |
| `/party` | — | Create a `[PARTY]` (5 members at most) or view your current party roster |
| `/party_invite` | `player` | Invite a player into your `[PARTY]` |
| `/party_leave` | — | Leave your current `[PARTY]` |
| `/explore` | — | Start a 2-hour Solo or Party exploration in `#forest` / `#cave` |
| `/expedition` | — | Launch a 6-hour server-wide Mass Expedition in `#forest` (48h+ World age) |
| `/assault` | `target` | Launch a 5–10m Solo or Party Lair Assault in `#forest` / `#cave` |
| `/sanctuary` | — | Open or recover your private `#sanctuary-<nick>` Pet Sanctuary |
| `/pet_gacha` | — | Summon a Pet at `[GAMBLING_STATION]` (duplicates fuse into `+1 Lv`) |
| `/pet_duel` | `opponent`, `essence_wager?` | Challenge another player to an automated Pet Duel |
| `/interact` | `npc` | Open a private dialogue thread with an unlocked NPC (e.g., `[GUIDE]`) |
| `/leaderboard` | — | View top players in this World and compare Worlds |
| `/feedback` | `category`, `rating` | Submit structured playtest feedback via modal |

### Administrator & Telemetry Commands
| Command | Parameters | Description |
|---|---|---|
| `/enemy` | `enemy_type` | Summon a public wild enemy in the current channel |
| `/raidboss` | `boss_type` | Summon a World Raid Boss (skill-only encounter) |
| `/reset_enemy` | — | Clear all active enemies and Raid Bosses in this World |
| `/playtest start` | `session_name` | Start a playtest session and activate telemetry recording |
| `/playtest end` | — | Close the active playtest session and generate JSON reports |
| `/playtest status` | — | Show live telemetry, anomaly, and feedback counts |
| `/export_telemetry` | — | Export `playtests/latest_playtest_report_<guild_id>.json` mid-session |
| `/dev_note` | `note` | Record a developer observation directly into the playtest report |

---

## Repository Structure

```text
.
├── main.py                    # Bot entry point (WorldBot), global interaction guard, cog loader
├── init_db.py                 # SQLite WAL schema v2 (24 tables) with version number and migrations
├── config.json                # Durations, chances and costs
├── config.playtest.json       # Easier values used only in playtest mode
├── assets/                    # Bundled fonts/, ui/frames/, pets/, and npcs/ (.webp & .ttf)
├── scripts/                   # Asset conversion helper (convert_asset.py)
├── data/                      # 19 JSON catalogs: items, enemies, pets, dungeons, expeditions...
├── core/                      # Shared helpers: config, database, locks, background tasks, telemetry, UI
├── models/                    # Player, PlayerPet, Enemy, DungeonInstance
├── services/                  # Game rules & UI renderers: combat, assault, dungeon, expedition, Survivor, agency, agency_ui, profile_card, npc_dialogue, anomalies...
├── cogs/                      # 16 Discord Cogs: commands, panels and loops
│   ├── assault.py             # /assault rapid 2-phase Lair Raids & Damage Chart
│   ├── building.py            # /build persistent Hub civic construction projects
│   ├── combat.py              # Class Skills, targeting, Raid Bosses, admin spawns
│   ├── crafting.py            # /craft workstation UI & recipe fulfillment
│   ├── expedition.py          # /expedition (6h Mass Expedition, restart-safe)
│   ├── exploration.py         # /explore (restart-safe), Dungeon Crawler
│   ├── feedback_engine.py     # /playtest, /feedback, /dev_note, JSON analytics, 60s self-healing Watchdog
│   ├── gambling.py            # /coin_flip at [GAMBLING_STATION]
│   ├── gathering.py           # /gather & /search wild resource collection
│   ├── inventory.py           # /inventory, /storage, /equip, /use, /discard, /info
│   ├── npc.py                 # /interact private NPC threads, Aria dialogue tree & panic incident
│   ├── party.py               # /party, /party_invite, /party_leave
│   ├── pet_sanctuary.py       # /sanctuary, /pet_gacha, /pet_duel, Components V2 Survivor ticker & Purifications
│   ├── player.py              # /initialize, /profile, /hub_heal, /level_up, /help, Forest unlock poll
│   ├── quest.py               # /quest public & party contracts + restock loop
│   └── world.py               # World bootstrap, wild mob spawner, public wild [EVENT] swarms, /leaderboard
├── docs/
│   ├── ARCHITECTURE.md        # System architecture, concurrency model, persistence & combat formulas
│   ├── DATA_AND_DATABASE.md   # Complete 24-table SQLite schema, 21 JSON files & balance tuning guide
│   ├── STATUS.md              # Project status: versions, what is still to test, what comes next
│   └── ui/                    # UI specs: STYLE_BIBLE.md, PROFILE_CARD_SPEC.md, NPC_DIALOGUE_SPEC.md, PLAYERAGENCY_UI_SPEC.md
├── tests/                     # pytest suite
├── .github/workflows/         # Runs ruff and pytest on every pull request
├── AGENTS.md                  # Repository entry point & agent guidelines (router)
├── AGENTS_BACKEND.md          # Backend, SQLite, concurrency & JSON guardrails
├── AGENTS_DESIGN.md           # UI, Pillow, asset & Components V2 guardrails
├── pyproject.toml             # ruff and pytest configuration
├── requirements.txt           # Pinned Python dependencies
├── requirements-dev.txt       # Adds the test and lint tools
├── .env.example               # Environment template (DISCORD_TOKEN, optional PLAYTEST_MODE)
└── .gitignore                 # Excludes runtime DB, .env, caches, and playtest JSON dumps
```

---

## Further Documentation
- **[Project Status](docs/STATUS.md)** — Current version, history, open tests, known limits, and next steps. Update it with every version.
- **[Architecture & Runtime Design](docs/ARCHITECTURE.md)** — Startup lifecycle, cog responsibilities, lock ordering, persistent view registry, combat math, and Watchdog recovery.
- **[Data Catalogs & Database Schema](docs/DATA_AND_DATABASE.md)** — All 24 SQLite tables, all 21 JSON schemas, cross-file integrity rules, and playtest vs. production tuning notes.
- **[UI Style Bible](docs/ui/STYLE_BIBLE.md)** — Visual direction, color palette, bundled fonts, `.webp` asset standards, and component architecture.
