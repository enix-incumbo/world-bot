# UI Spec — Adventure Hybrid Narrator C2 (`Tier 3.1 & 3.2`)

> Version: `1.0 (Hybrid Narrator C2 — /explore, Dungeon Crawler, /expedition)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority)
> Implementation: [adventure_ui.py](../../services/adventure_ui.py) • [cogs/exploration.py](../../cogs/exploration.py) • [services/exploration.py](../../services/exploration.py) • [services/dungeon.py](../../services/dungeon.py) • [cogs/expedition.py](../../cogs/expedition.py) • [services/expedition.py](../../services/expedition.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Dry minimalism:** zero fake-terminal text (`SYS.LOG`, `REG.00-149`, `SYS.VESSEL`, `[DATA]`, `SYNCHRONIZED-[MEMORY]`, `FLOW ANCHOR`, `WORLD CLOCK SYNCHRONIZED TO CET`, `get_uncanny_footer`).
- **Zero decorative emojis:** no emojis in V2 titles, detail text, rosters, loot logs, or button labels.
- **Clean `[]` grammar:** zero `:` inside `[...]` (e.g., `**[PARTY]** Name`, not `[PARTY: Name]`).
- **Number and config formatting:** `float` values via `core.ui_render.fmt_num` (zero ugly `.0` suffixes). Durations and odds read dynamically from `get_config()` via `format_duration_human(...)`.

---

## 2. Components V2 Archetypes

### 2.1 Archetype B — `HybridNarratorView` (Narrator C2 `1200×500` `.webp`)
Used for `/explore` (Solo/Party lobby, active thread, Dungeon discovery, trail loot), Dungeon rooms (`safe`, `combat`, `mini-boss`, `chest`, `exit`, room cleared, chest loot), and `/expedition` (recruitment, intro, stage, final outcome):
- **C2 image (`narrator.webp`):** **ONLY 1–3 clean narrative lines `<= 180` characters** sanitized by `sanitize_narrator_text(...)` (strips `<t:...:R>`, `<@uid>`, `<#cid>`, `@everyone`, `@here`, backticks, `>` prefixes, markdown, and non-BMP characters).
- **`details_text` section (`TextDisplay` below `Separator`):** all structured metadata — `<t:...:R>` / `<t:...:T>` timestamps, `<@uid>` / `@everyone` mentions, roster, depth bar, real durations/percentages from `get_config()`, loot lists, and rewards.
- **Resilient fallback:** on `Pillow` render error or timeout, sends a clean `TextDisplay` with no `file` and never propagates the exception.

### 2.2 Archetype C (Zero-Pillow) & Vital Integrations
- **Enemy spawns:** all Dungeon (guardian and mini-boss) and Expedition (assault and final boss) spawns go through `services.combat.send_enemy_battle_card` (`EnemyBattleV2View`, zero Pillow).
- **Disaster KO:** if a player falls `[DOWN]` on an `/expedition` disaster reaction, `services.down.send_down_prompt` (`DownStruggleV2View`, `ephemeral=True`) is sent.
- **Expired stage close:** `advance_expedition` replaces the expired view with `build_expedition_closed_stage_view(...)` (zero buttons) via `v2_edit_or_replace`.

---

## 3. Persistence & Compatibility

| View | Preserved `custom_id` | Module |
|---|---|---|
| `DungeonAcceptView` | `daccept:enter:{tid}` | `services/dungeon.py` |
| `DungeonAcceptView` | `daccept:ignore:{tid}` | `services/dungeon.py` |
| `DungeonChestView` | `dchest:{tid}` | `services/dungeon.py` |
| `DungeonRoomView` | `dchoice:{tid}:{next_room}` | `services/dungeon.py` |
| `ExpeditionRecruitView` | `exp:join:{gid}` | `services/expedition.py` |
| `ExpeditionRecruitView` | `exp:launch:{gid}` | `services/expedition.py` |
| `ExpeditionDisasterView` | `exp:react:{gid}:{stage}:{choice_id}` | `services/expedition.py` |

- **`@everyone` on `/expedition`:** placed inside `details_text` (`TextDisplay`) with `allowed_mentions=discord.AllowedMentions(everyone=True)` (never `content=` alongside `LayoutView`).
- **`ViewStore` lifecycle (zero leaks):** no `bot.add_view(...)` calls in live `send()` paths (only in `Exploration.on_ready` and `Expedition.cog_load`). Every finished/disabled view calls `self.stop()` before the final edit; persistent `/expedition` views are tracked per `guild_id` via `WeakSet` and stopped by `_stop_expedition_views(guild_id)` in `advance_expedition` and `_finish`.
- **No post-restart `[NARRATOR]` placeholder:** when `AdventureActionView` is rebuilt with `filename=None` and `fallback_text=None`, it omits any `TextDisplay("[NARRATOR]")` and leading `Separator`.
- **Non-blocking render & V1→V2 recovery:** `/explore` calls `interaction.response.defer()` before `render_adventure_narrator_card(..., max_seconds=8.0)` and sends via `followup.send`. `edit_adventure_interaction` and `edit_adventure_message_safe` remove `MediaGallery`/`Separator` via `strip_media_gallery()` before any attachment-less `v2_edit_or_replace(..., delete_legacy_on_replace=True)` fallback.
- **Button compatibility (`AdventureActionView`):** exposes buttons on `.children` (for existing tests/callers) while preserving `walk_children()` and `has_components_v2()` over the real `self._children` tree for `ViewStore.add_view` and V2 serialization (`1 << 15`).
- **`/explore` lobby:** preserves constructors, `btn_accept`, `btn_join`, `btn_cancel`, `joined_players`, and updates via `interaction.response.edit_message(view=self)` (with `v2_edit_or_replace` fallback on `HTTPException` 400/404).
