# UI Spec — Hub Facilities Tier 2.2 (`/build`, `/craft`, `/quest`)

> Version: `1.0 (Tier 2.2 — Hub Facilities Pillow Cards & Components V2)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [INVENTORY_CARD_SPEC.md](INVENTORY_CARD_SPEC.md) • [COMBAT_V2_SPEC.md](COMBAT_V2_SPEC.md)
> Implementation: [hub_ui.py](../../services/hub_ui.py) • [building.py](../../cogs/building.py) • [crafting.py](../../cogs/crafting.py) • [quest.py](../../cogs/quest.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Absolute minimalism:** zero filler or pseudo-terminal text (`SYS.LOG`, `[DATA]`, `REG.00-149`, `get_uncanny_footer`).
- **Zero emojis in new UIs:** no decorative emojis in `build_site.webp`, `crafting.webp`, `/quest` V2 panels, `Select` options, button labels, or fallback `TextDisplay` text.
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[BUILD]`, `[ONLINE]`, `[UNDER CONSTRUCTION]`, `[FACILITY]`, `[PROGRESS]`, `[MATERIAL]`, `[REMAINING]`, `[COMPLETE]`, `[STATUS]`, `[CRAFTING STATION]`, `[CRAFTING]`, `[BLUEPRINTS]`, `[REQUIRED MATERIALS]`, `[READY TO CRAFT]`, `[INSUFFICIENT MATERIALS]`, `[CRAFTING COMPLETE]`, `[QUEST BOARD]`, `[AVAILABLE]`, `[ACTIVE]`, `[IN PROGRESS]`, `[PENDING CONTRACT]`, `[PARTY]`, `[STOCK]`, `[OBJECTIVE]`, `[REWARD]`, `[EXP]`, `[ESSENCE]`, `[ATK]`, `[DEF]`, `[EFFECT]`, `[EMPTY]`, `[FULL]`, `[OK]`, `[ACCEPT]`, `[DECLINE]`, `[CRAFT]`, `[TIER-0..4]`.
- **Clean concrete names:** names of buildings, items, and materials on cards and fallbacks pass through `core.ui_render.clean_item_name(...)`.
- **Number formatting:** numeric values pass through `core.ui_render.fmt_num(...)` (zero ugly `.0` suffixes).

---

## 2. Color Tokens (`core/ui_render.py` + `services/hub_ui.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Fallback base without backdrop |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Outer `45°` chamfered panel |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | Modules, recipe cells, bars, and badges |
| `COL_SUBROW_BG` | `rgba(19,25,39,228)` | Secondary rows, empty cells, inactive tab |
| `COL_BORDER` | `#2B354C` | Main panel border |
| `COL_BORDER_SOFT` | `#222C41` | Hairline dividers and neutral modules |
| `COL_NEUTRAL_FRAME` | `#526280` | Structural frames and neutral active selections |
| `COL_INK` | `#EEF2FF` | Primary text, titles, names |
| `COL_NEUTRAL_INK` | `#C2CEE0` | Neutral labels, secondary counters |
| `COL_MUTED` | `#8A96B0` | Micro-labels, inactive tabs, descriptions |
| `COL_DIM` | `#56627A` | Empty slots (`[EMPTY]`), dimmed elements |
| `COL_ATK_RED` | `#F05252` | `[ATK]` stat in `/craft` preview |
| `COL_DEF_BLUE` | `#4B8EFF` | `[DEF]` stat in `/craft` preview |
| `COL_HP_ICE` | `#8CE0FF` | HP effects in `/craft` preview |
| `COL_ESSENCE_TEAL` | `#2DD4BF` | `[ESSENCE]` as a build or recipe material |
| `COL_EMERALD` | `#2ECC71` | `[ONLINE]` state, `[OK]`, `[READY TO CRAFT]`, craft note |
| `COL_CRIMSON` | `#E74C3C` | Missing materials, `[INSUFFICIENT MATERIALS]`, full slots `18/18` |
| `COL_AMBER` | `#E67E22` | `[UNDER CONSTRUCTION]` state on `/build`, `[PENDING CONTRACT]` invite |
| `TIER_COLORS` | `[TIER-0..4]` | Sidebar accent, pip, and icon frame of the selected recipe |

---

## 3. Card & Components V2 Specifications

### 3.1 `/build` — `1200 × 500 px` (`build_site.webp`) + Persistent `BuildingView`
- **Visual states:**
  - `[UNDER CONSTRUCTION]`: `COL_AMBER` (`#E67E22`) accent, slanted segmented `draw_skew_bar`.
  - `[ONLINE]`: `COL_EMERALD` (`#2ECC71`) accent, `[REMAINING]` module shows `[COMPLETE]`.
- **Card structure:**
  - Header: status glow dot, `[BUILD]` micro-tag, clean structure name (`fit_text`), status pill on the right.
  - `[FACILITY]` panel: wrapped description (`max_lines=3`).
  - `[PROGRESS]` panel: `{progress} / {max_amount} ({pct}%)` + `draw_skew_bar`.
  - 3 bottom modules: `[MATERIAL]`, `[REMAINING]`, `[STATUS]` (last donor `NICK (+qty)` or public note).
- **Persistent view `BuildingView(discord.ui.LayoutView)`:**
  - `timeout=None`, re-registered in `cogs/building.py:setup()` for every project in `data/buildings.json`.
  - **`custom_id` preserved identically:** `build:{building_name}:1`, `build:{building_name}:2`, `build:{building_name}:5`, `build:{building_name}:ALL` (truncated to `100` chars).
  - Minimal emoji-free labels: `[+1]`, `[+2]`, `[+5]`, `[ALL]` (when completed: all disabled, `secondary` style, first button `[ONLINE]`).
  - **Legacy V1 Embed → V2 migration:** `v2_edit_or_replace(..., delete_legacy_on_replace=True, pin_on_replace=not completed_now)`. If the in-place edit fails (`HTTP 400/404`) and posts a replacement message while the structure is still incomplete, updates `server_buildings.building_message_id` with a targeted SQL `UPDATE`. If completed in place, attempts `unpin()`.

### 3.2 `/craft` — `1200 × 675 px` (`crafting.webp`) + `CraftingUI`
- **No more button walls:** replaced by **1 single recipe `Select`** (max 25 options, zero emojis) + **1 single `[CRAFT]` button** + **`[CRAFTING]`** / **`[MATERIAL]`** toggle.
- **`[CRAFTING]` tab:**
  - Header with `[CRAFTING STATION]` title, nickname on the right, `[CRAFTING]` / `[MATERIAL]` pill strip, and optional emerald pill after a successful craft.
  - If no recipe is revealed: centered `[EMPTY]` panel.
  - Otherwise:
    - Hero blueprint (`x=68..1132, y=154..314`): vector icon box with tier border, clean name, `x{result_amount}` badge, type/slot badge, pip and `[TIER-N]` tag, wrapped description, and inline stats (`[ATK]` red, `[DEF]` blue, `[EFFECT]` ice if HP).
    - `[REQUIRED MATERIALS]` panel (left): rows with status pip, clean material name, `{owned} / {required}`, `[OK]` or `[MISSING -{n}]`, and `[READY TO CRAFT]` / `[INSUFFICIENT MATERIALS]` status bar.
    - `[BLUEPRINTS]` panel (right): window of up to 6 revealed recipes centered on the current selection with neutral highlighting.
- **`[MATERIAL]` tab:**
  - Mirror of 18 slots (cap `x9`) with `draw_skew_bar` (`segments=18`, `COL_CRIMSON` when `>= 18`) and `3 × 6` grid with tier pip, clean name, `x{qty}`, and `[FULL]` badge.
- **Craft confirmation:** ephemeral `TacticalPanelView` (`ACCENT_GOLD`, zero emojis, zero `embed=`) with `[CRAFTING COMPLETE]`, crafted item, and consumed materials, after refreshing the panel *in place* via `edit_original_response`.

### 3.3 `/quest` — Zero-Pillow V2 (`TacticalPanelView`)
- **`QuestBoardUI(TacticalPanelView)`:**
  - Modes `HOME`, `AVAILABLE`, `ACTIVE`, with `[AVAILABLE]` and `[IN PROGRESS]` buttons.
  - In `AVAILABLE`, adds `AcceptQuestSelect` (clean `Select`, zero emojis) preserving the `quest_{guild_id}` lock, atomic transaction, and `[PARTY]` sharing.
  - **Dynamic restock duration:** always read from `format_duration_human(int(get_config().get("quest_restock_interval_sec", 10800)))` (never hardcoded `"3h"`).
- **`PendingQuestView(TacticalPanelView)`:**
  - `[PARTY]` invite (`status = 0`) with `accent_color=ACCENT_AMBER` and `[ACCEPT]` / `[DECLINE]` buttons.
  - On click, updates the DB and returns *in place* to `QuestBoardUI` (zero `embed=`, zero `content=`).

---

## 4. RAM, Error & Cache Policy (Wispbyte)

- **Single shared cache:** `services/hub_ui.py` uses **only** `core.ui_render.get_cached_plate` (**never** local `@lru_cache` or `functools`).
- At most **2 slots** in the shared pool (`hub_plate_500`, `hub_plate_675`, within `SECONDARY_PLATE_CACHE_MAX = 4`).
- `Pillow` renders always run off the event loop via `run_render_job(..., max_seconds=8.0)` with `try/except` isolated **only** around the render: Discord HTTP/network errors propagate normally.
- Every attachment uses a fresh `io.BytesIO(card_bytes)`.
- No Discord calls under `get_entity_lock(...)` or inside `transaction()`.
