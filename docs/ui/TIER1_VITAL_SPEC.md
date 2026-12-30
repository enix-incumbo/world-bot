# UI Spec — Tier 1A Vital Cards (`[DOWN]`, `[RESURGENCE]`, `[DEAD]`, `#heart`)

> Version: `1.0 (Tier 1A — Vital Pillow Cards & Components V2)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [PLAYERAGENCY_UI_SPEC.md](PLAYERAGENCY_UI_SPEC.md)
> Implementation: [vital_cards.py](../../services/vital_cards.py) • [down.py](../../services/down.py) • [world.py](../../cogs/world.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Dry minimalism:** zero fake-terminal text (`SYS.LOG`, `DATA`, `REG.00-149`, decorative barcodes, fake clocks, decorative `+` cross next to HP).
- **Zero emojis:** no decorative emojis on cards, buttons, or fallback text (`🔥`, `⬛`, `💀`, `⚡`, `❤️`, `⚠️`).
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[DOWN]`, `[RESURGENCE]`, `[ALIVE]`, `[DEAD]`, `[STRUGGLE]`, `[GIVE UP]`, `[HP]`, `[HEART OF THE WORLD]`, `[STABLE]`, `[CRITICAL]`, `[COLLAPSED]`, `[PLAYERAGENCY]`.
- **Number formatting:** all values pass through `core.ui_render.fmt_num` (zero ugly `.0` suffixes). Explicit exception: `1.0` HP on `[RESURGENCE]` when the player revives with `1.0` HP.

---

## 2. Color Tokens (`core/ui_render.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Fallback base when backdrop is unavailable |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Main `45°` chamfered panel |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | Inner vital / willpower bar module |
| `COL_BORDER` | `#2B354C` | Main panel border |
| `COL_BORDER_SOFT` | `#222C41` | Hairline dividers and inner module borders |
| `COL_NEUTRAL_FRAME` | `#526280` | Neutral `#heart` sidebar in `[STABLE]` state |
| `COL_INK` | `#EEF2FF` | Primary text, hero title, numeric values |
| `COL_NEUTRAL_INK` | `#C2CEE0` | Nickname, secondary subtitles, `[PLAYERAGENCY] confiscated.` strip |
| `COL_MUTED` | `#8A96B0` | Narrative micro-text and server name on `#heart` |
| `COL_CRIMSON` | `#E74C3C` | `[DOWN]` accent, `[STRUGGLE]` bar, `#heart` `[CRITICAL]` state |
| `COL_EMERALD` | `#2ECC71` | `[RESURGENCE]` accent and `[ALIVE]` pill |
| `COL_HP_ICE` | `#8CE0FF` | `[HP]` bar and value (`[RESURGENCE]` and `#heart` `[STABLE]`) |
| `COL_ASH` | `#94A3B8` | `[DEAD]` state, `0 HP` flatline, `#heart` `[COLLAPSED]` |
| `COL_STRUGGLE_EMBER` | `#F2A66C` | Optional `Burning...` cue on `[RESURGENCE]` |

---

## 3. Card Specifications (`Pillow`, `.webp`, `quality=90`)

### 3.1 `[DOWN]` — `1200 × 500 px` (`down.webp`)
```text
+---------------------------------------------------------------------------------------------------+
| | ● [DOWN]                                                                               KAIROS   |
| | ---------------------------------------------------------------------------------------------   |
| | DON'T GIVE UP JUST NOW.                                                                         |
| | Your vessel collapsed. Refuse the end or abandon this reality.                                  |
| |  +-------------------------------------------------------------------------------------------+  |
| |  | [STRUGGLE]                                                                        1 / 3   |  |
| |  | [//// //// //// .... .... .... .... .... ....]          (draw_skew_bar, COL_CRIMSON)      |  |
| |  +-------------------------------------------------------------------------------------------+  |
+---------------------------------------------------------------------------------------------------+
```
- **Slanted willpower bar:** `draw_skew_bar` with `segments = max(3, min(12, req_clicks * 3))`, `COL_CRIMSON` fill, glow off at `0` clicks.
- **Nickname:** always uppercase and fitted via `fit_text(...)` (safe up to 24+ characters).

### 3.2 `[RESURGENCE]` — `1200 × 500 px` (`resurgence.webp`)
- Left accent bar `COL_EMERALD`, header `● [RESURGENCE]` + `[ALIVE]` pill.
- Hero: uppercase nickname + italic subtitle `Refused the end.`
- `[HP]` module: value `1.0 / {hp_max} HP` (`COL_HP_ICE`) + `draw_skew_bar` (`COL_HP_ICE`, 16 segments).
- Optional `Burning...` cue (`COL_STRUGGLE_EMBER` + glow dot) visible only when `burning=True` (active `[STRUGGLE]` recharge on revival).

### 3.3 `[DEAD]` — `1200 × 500 px` (`dead.webp`)
- Extra dark desaturated veil + left accent bar `COL_ASH`.
- Header: matte `COL_ASH` dot + `[DEAD]` on the left, nickname on the right.
- Hero: `CONNECTION SEVERED` (`COL_ASH`) + subtitle `You chose to surrender. Access to this World has ended.`
- Flatline `[HP]` / `0 HP` module with `draw_skew_bar` at `ratio=0.0` (zero glow, zero specular reflection).
- Optional bottom strip when `confiscated=True`: `[PLAYERAGENCY] confiscated.` in a `COL_ASH` frame.

### 3.4 `[HEART OF THE WORLD]` — `1200 × 400 px` (`heart.webp`, `3:1` banner)
- Vital state thresholds (`ratio = hp_current / hp_max`):
  - `ratio <= 0.0` → `[COLLAPSED]`, color `COL_ASH`, subtitle `The pulse has stopped.`
  - `0.0 < ratio <= 0.30` → `[CRITICAL]`, color `COL_CRIMSON`, subtitle `The core is fracturing. Reality trembles.`
  - `ratio > 0.30` → `[STABLE]`, bar color `COL_HP_ICE`, left border `COL_NEUTRAL_FRAME`, subtitle `The vital core beats at a steady rhythm.`
- Header: dot + `[HEART OF THE WORLD]` on the left; optional server name (`COL_MUTED`) + state pill on the right.
- `[HP]` module: value formatted with thousands separator and no `.0` (e.g. `10,000 / 10,000 HP`) + 20-segment `draw_skew_bar`.

---

## 4. Discord Components V2 & Legacy V1 Migration

- **`DownStruggleV2View(discord.ui.LayoutView)` (`timeout=None`):**
  - Preserves **identical** persistent `custom_id` values: `down:struggle:{uid}` and `down:giveup:{uid}`.
  - Minimal emoji-free button labels: `[STRUGGLE]` (or `[STRUGGLE] ({clicks}/{req})` when `clicks > 0`) and `[GIVE UP]`.
  - `Container(accent_color=ACCENT_DOWN)` with `MediaGallery(attachment://down.webp)` (or fallback `TextDisplay` on render failure), optional `meta_text` (e.g. `<@uid>` mention in swarm events), and an `ActionRow` with the two buttons.
- **`SingleCardView`:** used for `[RESURGENCE]` (`ACCENT_ALIVE`), `[DEAD]` (`ACCENT_DEAD`), and `#heart` (`ACCENT_NEUTRAL` / `ACCENT_DOWN` / `ACCENT_DEAD`).
- **Temporary wrappers (Waves 4–5):** `build_down_embed` and `DownStruggleView` remain available in `services/down.py` until Wave 7A, sharing the same V2 core logic on callbacks.
- **V1 → V2 recovery & anti-timeout `defer()` (3s / `10062`):**
  - `_handle_struggle_click` and `_handle_give_up_click` call `defer()` immediately after the owner check (before locks, DB, and `run_render_job`), then update via `edit_original_response(...)`. On `already_dead`, they reply with `followup.send(..., ephemeral=True)`.
  - `send_down_prompt` on an unanswered `Interaction` calls `response.defer(ephemeral=ephemeral)` before `run_render_job(...)` and sends via `followup.send(...)`.
  - Clicks on old `[DOWN]` embed messages are handled via `_apply_down_v2_update`: on `HTTP 400/404`, falls back to `followup.send(..., ephemeral=True)` for ephemeral messages or `v2_edit_or_replace(..., delete_legacy_on_replace=True)` for public messages (fresh `io.BytesIO` on each attempt and deletion of the old clickable embed).
  - `#heart` is updated via `WorldSystem.refresh_heart_message(...)`: only `HTTP 404` on `fetch_message` triggers recreation (transient errors `429`/`5xx`/`403` are re-raised so `#heart` is never duplicated), using `v2_edit_or_replace(..., delete_legacy_on_replace=True)` and an atomic update of `worlds.heart_message_id` in SQLite.

---

## 5. RAM & Cache Policy (Wispbyte)

- **Single shared cache:** `services/vital_cards.py` uses **only** `core.ui_render.get_cached_plate` (**never** local `@lru_cache`).
- Occupies at most **2 slots** (`vital_500` and `vital_heart_400`) in the shared `SECONDARY_PLATE_CACHE_MAX = 4` LRU pool.
- Every render runs off the event loop via `run_render_job(..., max_seconds=8.0)`.
