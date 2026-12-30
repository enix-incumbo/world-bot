# UI Spec — `/assault` V2 & Final Damage Chart (Tier 3.3)

> Version: `1.0 (Tier 3.3 — /assault TacticalPanelView V2 + Pillow Damage Chart 1200×675 .webp)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [INVENTORY_CARD_SPEC.md](INVENTORY_CARD_SPEC.md)
> Implementation: [assault_ui.py](../../services/assault_ui.py) • [assault.py](../../services/assault.py) • [cogs/assault.py](../../cogs/assault.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Absolute minimalism:** zero filler or pseudo-terminal text (`SYS.LOG`, `REG.00-149`, `DATA`, `SYNCHRONIZED-[MEMORY]`).
- **Zero decorative emojis:** no emojis in `assault_chart.webp`, `TacticalPanelView` panels, enemy cards, or V2 fallbacks.
- **Zero ASCII boxes:** `╔═══╗`, `╚═══╝`, `═`, `║` permanently removed from the final report and fallbacks.
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[ASSAULT]`, `[PHASE 1]`, `[PHASE 2]`, `[LAIR GUARD #N]`, `[SUPPORT MINION #N]`, `[LAIR LORD]`, `[SOLO]`, `[PARTY]`, `[READY]`, `[HIGH RISK]`, `[EXTREME DANGER]`, `[CANCELLED]`, `[WIPE]`, `[TIMEOUT]`, `[ASSAULT CLEARED]`, `[MVP]`, `[ESSENCE]`, `[EXP]`, `[PWR]`, `[LVL]`, `[LAST-HIT DROPS]`, `[DOWN]`, `[DAMAGE CONTRIBUTION]`, `[NO DAMAGE DATA]`.
- **Clean item names:** always passed through `core.ui_render.clean_item_name(...)` (e.g., `2x [WOLF_CLAW]` → `2x WOLF CLAW`, `[ALPHA_WOLF_FANG]` → `ALPHA WOLF FANG`).
- **Numbers and levels:** numeric values formatted via `core.ui_render.fmt_num(...)` (zero ugly `.0` suffixes); levels without leading zeros (`[LVL] 5`, never `[LVL] 05`).

---

## 2. Color Tokens (`core/ui_render.py` & `services/ui_v2.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Fallback base when backdrop is unavailable |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Main `45°` panel |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | KPI modules, member rows, and Last-Hit Drops box |
| `COL_SUBROW_BG` | `rgba(19,25,39,228)` | Empty states and dimmed rows |
| `COL_BORDER` | `#2B354C` | Outer panel border |
| `COL_BORDER_SOFT` | `#222C41` | Secondary borders and hairline dividers |
| `COL_NEUTRAL_FRAME` | `#526280` | Neutral sidebars on non-MVP rows |
| `COL_INK` | `#EEF2FF` | Primary text, nicknames, numeric values |
| `COL_NEUTRAL_INK` | `#C2CEE0` | Secondary metadata, mode/zone tags |
| `COL_MUTED` | `#8A96B0` | Micro-labels, no-rare-drop state |
| `COL_DIM` | `#56627A` | Empty placeholders |
| `COL_EMERALD` | `#2ECC71` | Victory band/accent (`[ASSAULT CLEARED]`, `[READY]`) |
| `COL_ESSENCE_TEAL` | `#2DD4BF` | `[ESSENCE]` pool and per-member `[ESSENCE]` gains |
| `COL_EXP_SILVER` | `#CED6E2` | Boss `[EXP]` and per-member `[EXP]` gains |
| `COL_ATK_RED` | `#F05252` | Slanted `draw_skew_bar` damage bars for non-MVP members and `TOTAL DAMAGE` module |
| `TIER_COLORS["[TIER-4]"]` | `#F5B942` | Border, `[MVP]` badge, and slanted damage bar for the top contributor (`#1`) |
| `COL_CRIMSON` | `#E74C3C` | Defeat (`[WIPE]`/`[TIMEOUT]`) and `[EXTREME DANGER]` state |

---

## 3. Zero-Pillow Screens (`TacticalPanelView` Archetype C)

All live and status screens use **zero Pillow** (`services.ui_v2.TacticalPanelView`, never `content=` or `embed=`):

- **Lobby (`AssaultLobbyView`):** inherits from `TacticalPanelView`, no `defer()` call in `/assault` (direct `send_message(view=view)`). Preserves `joined_ids`, `btn_start`, `btn_join_party`, `btn_cancel` attributes. Calls `self.stop()` before every final disabled edit (start/cancel).
- **Phase 1 Intro:** participants, `<t:...:R>` deadline, proportional `[EXP]` and Last-Hit drop rules, objective.
- **Phase 2 Intro:** Boss, minions, attack interval, support aura, dynamic remaining time (`format_duration_human`).
- **Defeat (`[WIPE]` / `[TIMEOUT]`):** `0 [ESSENCE]` penalty, duration read from config, and thread close time.
- **Dynamic durations and cooldowns:** always read from `format_duration_human(get_config()["assault_duration_sec"])` and `format_duration_human(get_config()["assault_cooldown_sec"])`.
- **Enemy spawns (Wave 4B):** guards, minions, and boss (`is_boss=2`) spawned exclusively via `services.combat.send_enemy_battle_card` (`EnemyBattleV2View`, zero `bot.add_view` in live paths).
- **KO in `AssaultCog._monitor_assault` (Wave 3A):** handled via `services.down.send_down_prompt` (`DownStruggleV2View`, without `bot=`).

---

## 4. Pillow Damage Chart Card (`1200 × 675 px`, `assault_chart.webp`, `quality=90`)

```text
+---------------------------------------------------------------------------------------------------+
| | ● [ASSAULT CLEARED]  WILD WOLF DEN                                 [PARTY] · FOREST             |
| |                                                                    CLEAR TIME  04:12            |
| +-----------------------------------------------------------------------------------------------+ |
| | +---------------------------+  +---------------------------+  +-----------------------------+ | |
| | | ◆ [ESSENCE] POOL       45 |  | BOSS [EXP]            +12 |  | ⚔ TOTAL DAMAGE  2 RAIDERS   | | |
| | |                           |  |                           |  |                         185 | | |
| | +---------------------------+  +---------------------------+  +-----------------------------+ | |
| | [DAMAGE CONTRIBUTION]                                                                         | |
| | +-------------------------------------------------------------------------------------------+ | |
| | | #1  [MVP]  ALPHA         [████████████████]   60%  111 DMG   +27 [ESSENCE]   +7.2 [EXP]  | | |
| | +-------------------------------------------------------------------------------------------+ | |
| | | #2         BRAVO         [██████████░░░░░░]   40%   74 DMG   +18 [ESSENCE]   +4.8 [EXP]  | | |
| | +-------------------------------------------------------------------------------------------+ | |
| | +-------------------------------------------------------------------------------------------+ | |
| | | ⌖ [LAST-HIT DROPS]  FINISHING BLOW  ALPHA                                                 | | |
| | |   ALPHA WOLF FANG  ·  2x WOLF CLAW                                                        | | |
| | +-------------------------------------------------------------------------------------------+ | |
+---------------------------------------------------------------------------------------------------+
```

- **1–5 member support:**
  - `1–3` members: row height `66px`, gap `12px` (starting at `y=226`).
  - `4–5` members: row height `56px`, gap `8px` (starting at `y=226`, closing at `y=538 < 552`).
- **Long nicknames:** fitted via `fit_text(...)` up to 24 characters without overlap.
- **Slanted bars:** `draw_skew_bar(..., scale=1, supersample=2, segments=16, gap_1x=3.5, skew_1x=6.0)`.
- **V2 fallback (`SingleCardView`):** if `render_assault_damage_chart` raises an exception, `finish_assault` still completes the atomic payout and sends `SingleCardView` with a clean `TextDisplay` (zero `╔═══╗`, zero `file`, zero `content=`/`embed=`).

---

## 5. RAM & Cache Policy (Wispbyte)

- **Single shared cache:** `services/assault_ui.py` uses **exclusively** `core.ui_render.get_cached_plate("assault_chart_675:...", ...)` (**1 slot** in the `SECONDARY_PLATE_CACHE_MAX = 4` pool).
- **Zero local `@lru_cache`** and zero imports from `functools`, `cogs.*`, `services.assault`, or `services.combat`.
- **Non-blocking rendering:** executed after releasing locks and the DB transaction via `run_render_job(render_assault_damage_chart, chart_data, max_seconds=8.0)`, with `try/except` strictly isolated to the render call alone.
