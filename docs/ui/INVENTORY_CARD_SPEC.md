# UI Spec — Tier 2.1 Cards (`/inventory`, `/storage`, `/info`)

> Version: `1.0 (Tier 2.1 — Inventory, Storage & Item Info Pillow Cards + Components V2)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [PROFILE_CARD_SPEC.md](PROFILE_CARD_SPEC.md)
> Implementation: [inventory_ui.py](../../services/inventory_ui.py) • [inventory.py](../../cogs/inventory.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Absolute minimalism:** zero filler or pseudo-terminal text (`SYS.LOG`, `STORAGE SYSTEM`, `EQUIPMENT MATRIX`, `CURRENCY REGISTRY`, `REG.00-149`, `DATA`, decorative barcodes, fake clocks).
- **Zero emojis in cards, Selects, and V2 fallbacks:** no decorative emojis in `inventory.webp`, `storage.webp`, `item_info.webp`, `Select` options, or fallback `TextDisplay` text.
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[INVENTORY]`, `[EQUIPMENT]`, `[MATERIAL]`, `[CURRENCIES]`, `[STANDARD]`, `[STORAGE]`, `[DEPOSIT]`, `[WITHDRAW]`, `[MAIN-HAND]`..`[FEET]`, `[ATK]`, `[DEF]`, `[EFFECT]`, `[PROPERTIES]`, `[DESCRIPTION]`, `[OWNED]`, `[EQUIPPED]`, `[ESSENCE]`, `[FULL]`, `[EMPTY]`, `[SOUL-BOUND]`, `[TIER-0..4]`, `[TIER-X]`.
- **Clean item names:** all concrete names pass through `core.ui_render.clean_item_name(...)` (no square brackets or underscores, uppercase; e.g., `STONE SWORD`, `ANCIENT ROOT BLADE`).
- **Number formatting:** all stat values pass through `core.ui_render.fmt_num(...)` (zero ugly `.0` suffixes).

---

## 2. Color Tokens (`core/ui_render.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Fallback base when backdrop is unavailable |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Outer panel and `45°` chamfered containers |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | Slot cells, tab pills, stat and summary modules |
| `COL_SUBROW_BG` | `rgba(19,25,39,228)` | Equipment slot rows and sub-cells |
| `COL_BORDER` | `#2B354C` | Main panel border |
| `COL_BORDER_SOFT` | `#222C41` | Hairline dividers and dimmed cells |
| `COL_NEUTRAL_FRAME` | `#526280` | Active tab borders and neutral structural accents |
| `COL_INK` | `#EEF2FF` | Item names, primary values, nickname |
| `COL_NEUTRAL_INK` | `#C2CEE0` | Neutral labels, slots, secondary counters |
| `COL_MUTED` | `#8A96B0` | Micro-labels, inactive tabs, description text |
| `COL_DIM` | `#56627A` | Empty slots (`[EMPTY]`), inactive markers |
| `COL_ATK_RED` | `#F05252` | `sword` icon, `[ATK]` label, and ATK values |
| `COL_DEF_BLUE` | `#4B8EFF` | `shield` icon, `[DEF]` label, and DEF values |
| `COL_HP_ICE` | `#8CE0FF` | HP-related `[EFFECT]` values |
| `COL_ESSENCE_TEAL` | `#2DD4BF` | `diamond` icon, `[ESSENCE]`, and `[ESSENCES]` currencies |
| `COL_EMERALD` | `#2ECC71` | Operation confirmation (`status_note`) on `/storage` |
| `COL_CRIMSON` | `#E74C3C` | Full capacity bar (`12/12` or `18/18`) |
| `TIER_COLORS` | `[TIER-0..4]` | True pip and accent color of each item (`[TIER-X]` → teal) |

---

## 3. Card Specifications (`Pillow`, `.webp`, `quality=90`)

### 3.1 `/inventory` — `1200 × 675 px` (`inventory.webp`)
- **Header:** neutral sidebar, current tab title (`[INVENTORY]`, `[EQUIPMENT]`, `[MATERIAL]`, `[CURRENCIES]`), nickname on the right (`fit_text`), 4-tab pill strip with active tab highlighted.
- **`[INVENTORY]` (12 standard slots):** `draw_skew_bar` capacity bar (`segments=12`, `{used} / 12 SLOTS`, `COL_CRIMSON` when `>= 12`) + `2 × 6` grid of `45°` cells with tier pip (`get_tier_pip_sprite`), vector icon (`draw_icon`), `clean_item_name`, `x{qty}` (when `> 1`), and tier tag. `[EMPTY]` empty state when `used == 0`; dimmed empty cells when `0 < used < 12`.
- **`[EQUIPMENT]` (7 slots):** 3-module strip (`[ATK]` in `COL_ATK_RED` with `sword` icon, `[DEF]` in `COL_DEF_BLUE` with `shield` icon, neutral `[EQUIPPED] N / 7`) + 7 rows `[MAIN-HAND]`..`[FEET]` with slot icon, clean name or `[EMPTY]`, colored inline ATK/DEF bonuses, tier tag, and tier pip.
- **`[MATERIAL]` (18 slots, cap `x9`):** `draw_skew_bar` capacity bar (`segments=18`, `CAP x9`, `{used} / 18 SLOTS`, `COL_CRIMSON` when `>= 18`) + `3 × 6` grid of `45°` cells with tier pip, `clean_item_name`, `x{qty}`, and `[FULL]` badge when `qty >= 9`. `[EMPTY]` empty state when `used == 0`.
- **`[CURRENCIES]`:** hero `[ESSENCE]` module with `COL_ESSENCE_TEAL` sidebar and `diamond` icon, balance formatted with thousands separator, and secondary panel for other `[ESSENCES]` currencies or minimal `[SOUL-BOUND]` note.

### 3.2 `/storage` — `1200 × 675 px` (`storage.webp`)
- **Header:** neutral sidebar, `[STORAGE]` title, nickname on the right, `[STANDARD]` / `[MATERIAL]` pill strip, optional `status_note` pill (`COL_EMERALD`) after a deposit/withdrawal.
- **`[STANDARD]` (12 slots):** `draw_skew_bar` capacity bar (`segments=12`, `{used} / 12 SLOTS`), `BAG {inv_standard_used}/12` counter, `2 × 6` grid.
- **`[MATERIAL]` (18 slots, cap `x9`):** `draw_skew_bar` capacity bar (`segments=18`, `CAP x9`, `{used} / 18 SLOTS`), `BAG {inv_material_used}/18` counter, `3 × 6` grid.

### 3.3 `/info` — `1200 × 500 px` (`item_info.webp`)
```text
+---------------------------------------------------------------------------------------------------+
| | +-----------+                                                                                   |
| | |           |  ANCIENT ROOT BLADE                                            ● [TIER-2]         |
| | |  [ICON]   |  [WEAPON]  [MAIN-HAND]                                                            |
| | +-----------+                                                                                   |
| | +---------------------------------------------------------------------------------------------+ |
| | | [DESCRIPTION]                                                                               | |
| | | A living blade wrapped in petrified roots, unearthed in the depths of the Arboreal Ruins.   | |
| | +---------------------------------------------------------------------------------------------+ |
| | +-------------------------+  +-------------------------+  +-----------------------------------+ |
| | | ⚔ [ATK]              18 |  | 🛡 [DEF]               2 |  | [OWNED]         [EQUIPPED]        | |
| | +-------------------------+  +-------------------------+  | BAG x1          STORAGE x0        | |
| |                                                           +-----------------------------------+ |
+---------------------------------------------------------------------------------------------------+
```
- **Sidebar and tier pill:** real color from `TIER_COLORS` (teal for `[ESSENCES]`/`[TIER-X]`, `COL_ASH` fallback).
- **Slot/type icon box:** anti-aliased vector icon via `draw_icon`.
- **`[DESCRIPTION]` panel:** safe multi-line wrapping (`max_lines=3`) with `fit_text` on the last line.
- **Bottom-left modules:**
  - `[WEAPON]` / `[ARMOR]` or items with `ATK`/`DEF` → `[ATK]` (`COL_ATK_RED`, `sword`) and `[DEF]` (`COL_DEF_BLUE`, `shield`) modules, numbers via `fmt_num`.
  - Consumables with `EFFECT` → `[EFFECT]` module (`COL_HP_ICE` if it contains `"HP"`, otherwise `COL_INK`).
  - Other custom stats → up to 2 `[KEY]` modules.
  - No stats → `[PROPERTIES]` module (`RAW RESOURCE · STACK CAP x9` for `[MATERIAL]`, `ZERO WEIGHT · SOUL-BOUND` for `[ESSENCES]`, `NO COMBAT STATS` fallback).
- **Bottom-right module (`[OWNED]`):** `BAG x{inv_qty}`, `STORAGE x{storage_qty}`, and `[EQUIPPED]` pill if equipped.

---

## 4. Discord Components V2 & Interactive Flows

- **`InventoryCardView` (`_OwnedLayoutView`, `timeout=180`):**
  - `Container` with `MediaGallery(attachment://inventory.webp)` (or `TextDisplay(fallback_text)` on render failure) + **1 single `ActionRow`** with **1 single `discord.ui.Select`** to switch between `[INVENTORY]`, `[EQUIPMENT]`, `[MATERIAL]`, `[CURRENCIES]`.
  - *In-place* update: `await interaction.response.defer()` → `Player.create` + `check_player_can_act` → `try/except` **only** around `run_render_job(...)` → `await interaction.edit_original_response(...)` outside `try/except`.
- **`StorageCardView` (`_OwnedLayoutView`, `timeout=180`):**
  - `Container` with `MediaGallery(attachment://storage.webp)` (or `TextDisplay(fallback_text)`), optional `TextDisplay(status_note)`, and up to 3 `ActionRow`s:
    1. Tab `Select` (`[STANDARD]`, `[MATERIAL]`) → *in-place* update.
    2. `[DEPOSIT]` `Select` (shown if inventory has depositable items in the current tab; always excludes `[ESSENCE]`/`[ESSENCES]`, max 25 options) → opens `StorageTransferModal`.
    3. `[WITHDRAW]` `Select` (shown if storage has withdrawable items in the current tab; always excludes `[ESSENCE]`/`[ESSENCES]`, max 25 options) → opens `StorageTransferModal`.
- **`StorageTransferModal` (`discord.ui.Modal`):**
  - Validates HUB/`[STORAGE]` access and positive integer quantity, acquires `get_entity_lock(f"player_{user_id}")`, reloads `Player`, verifies `check_player_can_act`, applies the transfer, and calls `await player.save()`.
  - Outside the lock: `defer()` → `try/except` only around `run_render_job(render_storage_card, ...)` → `edit_original_response(...)` *in place*.
- **`/info` (`SingleCardView`):**
  - `Container` with `MediaGallery(attachment://item_info.webp)` or `TextDisplay(fallback_text)`.
- **Universal rule:** never pass `content=` or `embed=` alongside `LayoutView`.

---

## 5. RAM & Cache Policy (Wispbyte)

- **Single shared cache:** `services/inventory_ui.py` uses **only** `core.ui_render.get_cached_plate` (**never** local `@lru_cache` or `functools`).
- Occupies at most **2 slots** (`inv_plate_675` shared between `/inventory` and `/storage`, `inv_info_500` for `/info`) in the shared `SECONDARY_PLATE_CACHE_MAX = 4` LRU pool.
- Every render runs off the event loop via `run_render_job(..., max_seconds=8.0)`.
