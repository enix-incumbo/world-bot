# Project Status

Updated December 25, 2026, version `v0.4` (+ Table A `[PLAYERAGENCY]` Base). This file must be updated with every new version. Technical details live in [ARCHITECTURE.md](ARCHITECTURE.md) and [DATA_AND_DATABASE.md](DATA_AND_DATABASE.md).

## At a Glance

- **Core gameplay systems are in place.** The refactoring is complete.
- **Dynamic `/profile` v0.7 UI implemented and optimized** (pre-baked `Pillow` `1×` + `2×` sprites → `.webp`, parallel fetch, Components V2 `LayoutView` with `Chakra Petch` + `JetBrains Mono`, dynamic `[LOCKED]`/`[PLAYERAGENCY]` slot and `(+bonus_def)`).
- **NPC Dialogue Box `v1.0` + Narrator `C2` Frame implemented** (`services/npc_dialogue.py`, `1200×500 .webp`, `VT323` + `Chakra Petch Italic` with automatic entity/tag highlighting, 4 color `512×512` portraits of Aria + `[???]`, forward-only `NEXT ▸` *in place* in `#hub` and `/interact`). Needs testing on Discord alongside `v0.4`.
- **Table A — `[PLAYERAGENCY]` Base & `[STRUGGLE]` (*Burning Stimulation*) implemented** (`SCHEMA_VERSION = 2`, `services/agency.py`, `services/agency_ui.py`): dual awakening (Lv. 2 and `[DOWN]` Lv. 1 on the 3rd click) with Narrator `C2` card and `[PLAYERAGENCY]` Discord role, transparent `*(Burning...)*` burn across all 10 limits/cooldowns (2-phase lobby on `/explore` and `/assault`), zero-digit perceptual menu `1200×675 .webp` (`[AUTO]`/`[MANUAL]`, `[FOCUS]`, Forge, equal-`[PWR]` `[RESPEC]`), 75% `DEF` hard cap, and confiscation on `[GIVE UP]`. Needs testing on Discord.
- **Still missing:** complete design of remaining screens, narrative writing, Pantheon/transmutation/`[SWITCH]`, and multi-player balancing.

| | |
|---|---|
| Codebase | 16 cogs, 42 commands (counting `/playtest` subcommands individually), 24 tables, 21 JSON files |
| Checks | 278 tests and `ruff`, run by GitHub on every pull request and on `main` |
| Hosting | Wispbyte, Python 3.13. The bot only runs there, never on the local PC |
| Database | Playtest data only, schema version 2 (automatic `v1 → v2` migration), no automatic backups |
| Target | Fewer than 10 servers and more than 50 active players; possibly a public bot someday |

## Systems

"Works" means it behaved well during the author's playtests conducted prior to `v0.4`. Since then the code has been split into modules and re-verified only with automated tests.

| System | Status | What's missing |
|---|---|---|
| World, registration, Aria, Forest unlock | Works | Copy and narrative |
| Combat, classes, `[DOWN]`, and permadeath | Works | Test `/heal` on another player |
| `[PLAYERAGENCY]` base & `[STRUGGLE]` (Table A) | Implemented, verified with automated tests | Test on Discord (Lv. 2 / `[DOWN]` Lv. 1 awakening, Discord role, perceptual menu, burn, confiscation) |
| Raid bosses | Works | `bosses.json` defines no rewards: winners receive defaults (25 EXP, 1-2 `[ESSENCE]`, per rarity) |
| Inventory, storage, crafting, buildings, quests | Works | Building costs still at test values; only 2 quests |
| Gathering (`/gather`, `/search`) | Works | `/search` in the cave does not find anything yet |
| Explorations and dungeons | Works | Only the forest has a dungeon; the cave only yields rewards |
| Assaults | Works | Test killing the boss with `/slay` or `/bolt` |
| Expedition | Partially tested, including mid-run restart | Test full run through to the cave |
| Sanctuary, Survivor, gacha | Works | Gacha cost still at test value |
| Party and pet duels | Fixed, verified only with automated tests | Test with a second player |
| Leaderboard, playtest, anomalies | Works | Test `/playtest start` and `end` separately per server |

## To Test on Discord

Only what changed in the code. Check off successful items with an `x`.

**Solo**
- [ ] At startup, the console prints `PLAYTEST MODE ON` (enabled by default during playtest / controllable via `PLAYTEST_MODE`) and `Database upgraded to schema version 2` (on the existing DB) with no errors.
- [ ] `/profile`: verify the `.webp` card (`Chakra Petch` / `JetBrains Mono`), live Discord PFP (and PFP change), `[ALIVE]`, `[LOCKED]` (Lv. 1, zero buttons) → `[PLAYERAGENCY]` (Lv. 2+, button below the card), `(+bonus_def)`, `[CLASS]`, `[PARTY]`, `[EQUIPMENT]`, and `[PET]`.
- [ ] `[PLAYERAGENCY]` — Awakening & Climax: verify both `/level_up` → Lv. 2 and `[DOWN]` at Lv. 1 (1st/2nd clicks stay locked; 3rd click awakens) with ephemeral Narrator `C2` card (`awakening.webp`) and silent creation/assignment of the `[PLAYERAGENCY]` Discord role.
- [ ] `[PLAYERAGENCY]` — *In-place* perceptual menu: verify `/profile` ↔ `[PLAYERAGENCY]` navigation, readability of the white-hot ember bar on desktop and mobile, zero `[STRUGGLE]` digits, `[AUTO]`/`[MANUAL]` toggle, `[FOCUS]` ATK/DEF/HP, Forge `[+ATK]`/`[+DEF]`/`[+HP]`, and opening the `[RESPEC]` Select menu.
- [ ] `[PLAYERAGENCY]` — Burn & Confiscation: verify `*(Burning...)*` on cooldowns / `max_auto_attacks`, no-cost `Cancel` on `/explore` and `/assault` lobbies, and role removal + `*confiscated.*` on `[GIVE UP]` (`[DEAD]`).
- [ ] NPC Dialogues (`#hub` Aria arrival + `/interact [GUIDE]`): verify the **Narrator `C2`** frame (italic + upright `VT323` on names/tags/values) followed by the `1200×500` L-shaped box with color portraits of Aria (`panic`/`neutral`/`smug`/`sad`) + `[???]`, forward-only *in-place* stepping (`NEXT ▸`), and the final `[FOREST]` poll opening.
- [ ] `/profile`: also verify the new `PET_EMBER_HOUND.webp` thumbnail (`512×512`, `33.2 KB`).
- [ ] Buttons on old messages still work.
- [ ] Survivor: cards appear at every stage and the final summary stays visible.
- [ ] Full solo expedition through to unlocking `#cave`.
- [ ] Assault with the boss killed by `/slay` or `/bolt`: rewards arrive only once.
- [ ] `/playtest start` and `/playtest end`: report is generated.

**With a second player**
- [ ] Party: invite, explore together, leader leaves.
- [ ] `/heal` on another player.
- [ ] `/pet_duel` with a wager.

## Before Opening to Others

| Item | Where | Now | Target |
|---|---|---|---|
| Playtest mode | `config.json` (+ `PLAYTEST_MODE` env on Wispbyte) | `true` (repo and Wispbyte) | `false` (in `config.json` or via `PLAYTEST_MODE=false`) |
| Gacha cost | `config.json` | 5 | 250 |
| Players to unlock the forest | `config.json` | 1 | 5 |
| Building costs | `data/buildings.json` | 2, 2, and 10 wood, 50 essence | 50-100 wood, 150-300 essence |
| Expedition scaling base | `expedition_min_scaling_players` in `config.json` | 5 | Raise: it is the endgame challenge |
| Database backup | — | None | Decide once data is live |

## Known Limits

- Several messages have hardcoded durations and percentages ("2 hours", "6 hours", "30%"): in playtest mode they do not match the actual values.
- `expedition_stage_count` and `pet_run_duration_sec` are in `config.json`, but the game does not read them: stages in `expeditions.json` and duration in `pet_stages.json` apply instead.
- `worlds.help_unlocked` is saved but never read: `/help` works even before Aria arrives.
- `wild_event_tick_sec` and `pet_run_tick_sec` only change after a restart. All other values apply immediately.

## Decisions Made

- Systems first, then design and aesthetics. Narrative is written by the game's author.
- The expedition is the final challenge to expand the world: 5 baseline players is too low. Playtest mode eases it only through numbers, without removing stages or content.
- The leaderboard compares worlds without counting buildings.
- No automatic backups for now.

## History

| Version | Date | What changed |
|---|---|---|
| `v0-prima-del-refactoring` | December 12, 2026 | Original version |
| `v0.1` | December 23, 2026 | [Phase 0](https://github.com/Turbyy/world-bot/pull/1): baseline tests, visible console errors, reliable paths |
| `v0.2` | December 23, 2026 | [Phase 1](https://github.com/Turbyy/world-bot/pull/2): saves, locks, and rewards safe for concurrent players |
| `v0.3` | December 23, 2026 | [Phase 2](https://github.com/Turbyy/world-bot/pull/3): exploits and double-clicks blocked, expedition resumes after restart, versioned database schema |
| `v0.4` | December 23, 2026 | [Phase 3](https://github.com/Turbyy/world-bot/pull/4): isolated servers, load handling, playtest mode. [Phases 4 & 5](https://github.com/Turbyy/world-bot/pull/5): code split into modules, automated checks |
| `v0.4 + UI & Table A` | December 25, 2026 | `/profile` v0.7 UI (`Pillow` `.webp` + Components V2), NPC Dialogue Box `v1.0` + Narrator `C2`, and Table A (`[PLAYERAGENCY]` Base & `[STRUGGLE]`, schema `v2`, 278 tests) |

## Next Steps

The first three follow the decisions already made; the fourth and fifth are proposals.

1. Test `v0.4` on Discord using the checklist above.
2. Design and aesthetics for panels and messages, including hardcoded duration copy.
3. Narrative, written by the author.
4. Cave content: search and dungeon. Then quests and raid boss rewards.
5. Multi-player balancing and final tuning values.
