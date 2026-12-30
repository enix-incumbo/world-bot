# UI Spec — Live Tactical Combat V2 (`Tier 2.3`)

> Version: `1.0 (Live Tactical V2 Zero-Pillow — Wild, [EVENT] & World Raid Boss)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority)
> Implementation: [combat_ui.py](../../services/combat_ui.py) • [combat.py](../../services/combat.py) • [cogs/combat.py](../../cogs/combat.py) • [cogs/world.py](../../cogs/world.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Dry minimalism:** zero fake-terminal text (`SYS.LOG`, `[DATA]`, `REG.00-149`, `SYS.VESSEL`, `SYNCHRONIZED-[MEMORY]`, `get_uncanny_footer`) across all new V2 views.
- **Zero decorative emojis:** no emojis in tactical titles, stat fields, or V2 button labels (`[ATTACK]`, `[TERMINATED]`, `[JOIN EVENT]`, `[FLEE EVENT]`).
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[HP]`, `[ATK]`, `[DEF]`, `[PWR]`, `[LOCKED AGGRO]`, `[RAID BOSS]`, `[WILD]`, `[SWARM]`, `[ENCOUNTER]`, `[EVENT]`, `[TERMINATED]`, `[FLED]`, `[RESTORATION]`, `[TAUNT]`, `[DOWN]`, `[EXP]`, `[ESSENCE]`.
- **Number formatting:** all numeric values pass through `core.ui_render.fmt_num` (zero ugly `.0` suffixes).

---

## 2. Components V2 Archetypes

### 2.1 Archetype C — Live Tactical V2 (Zero-Pillow)
Used for **all** high-frequency combat screens:
- `/enemy` (`[ENCOUNTER]`) and wild spawn/despawn (`[WILD]` / `[FLED]`).
- `/raidboss` (`[RAID BOSS]`) and periodic `raidboss_ai_loop` refreshes.
- `/heal` (`[RESTORATION]`).
- Swarm mobs inside `[EVENT]` threads (`[SWARM]`), pinned control panel (`[FLEE EVENT]`), swarm round log (`[SWARM] <title>`), and `[EVENT]` closing panel.
- Live updates for `EnemyBattleV2View.attack_button` and `update_enemy_embed_message`.

Tactical structure of an enemy (`build_enemy_tactical_view`):
- Title `## <tag> <name> [<rarity>]` (for `is_boss == 1`, avoids duplicating if the name already starts with `[RAIDBOSS]`).
- Note/subtitle and, for active `is_boss == 1`, notice about class skills (`/taunt`, `/heal`).
- Stat module:
  - `[HP]` `` `<bar>` `` `` `<hp_current> / <hp_max>` `` (or `0 / <hp_max>` on `[TERMINATED]`, `FLED` on `[FLED]`).
  - `[ATK]` `` `<atk>` `` • `[DEF]` `` `<def>` `` • `[PWR]` `` `<pwr>` ``
  - Optional concise line for the counterattack suffered by the player.
- `[LOCKED AGGRO]` section (active `is_boss == 1` only): target name + `<t:<ts>:R>`.
- Minimal footer (`-# ...`).

**World Raid Boss Invariant (`is_boss == 1`):**
- Always displays `[LOCKED AGGRO]` while alive.
- **ZERO buttons / `ActionRow`s** in every state (alive, terminated, periodic updates, and kill).

### 2.2 Archetype B — `HybridNarratorView` (Narrator C2 `1200×500` `.webp`)
Used **exclusively** for two rare, high-impact narrative events:
1. Opening announcement of an `[EVENT]` thread in wild zones (with persistent button `wild_ev_join_{tid}`).
2. Final elimination announcement of a World Raid Boss (`is_boss == 1`, zero buttons).

On `Pillow` render error or timeout, falls back to a clean `TextDisplay` with no `file` and without raising exceptions.

---

## 3. Persistence, Throttling & Compatibility

- **`custom_id` preserved identically:**
  - `enemy_atk:{instance_id}` (truncated to `100` chars) — registered by `Combat.on_ready()` via `EnemyBattleV2View`.
  - `wild_ev_join_{thread_id}` — registered by `WorldSystem.on_ready()` via `WildEventAnnouncementView` (zero Pillow).
  - `wild_ev_flee_{thread_id}` — registered by `WorldSystem.on_ready()` via `WildEventThreadControlView` (zero Pillow).
- **Throttling:** `_LAST_EMBED_EDIT` (`1.2s`) unchanged for live edits on living enemies; no throttling on kill/despawn.
- **V1 → V2 recovery:** all updates to existing messages pass through `v2_edit_or_replace(..., delete_legacy_on_replace=True)`. If a message is replaced, `active_enemies.spawn_message_id` is updated with a targeted SQL `UPDATE` (never `enemy.save()` outside the lock).
- **Player KO:** displays `DownStruggleV2View` via `send_down_prompt` (on both `EnemyBattleV2View` and `EnemyBattleView`).
- **Wave 5 backward compatibility:** `EnemyBattleView` (V1) stays temporarily exported in `services/combat.py` (sharing `_execute_strike`) for `dungeon.py`, `expedition.py`, and `assault.py`.
