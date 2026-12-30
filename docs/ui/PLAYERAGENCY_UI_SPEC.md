# UI Spec — `[PLAYERAGENCY]` Menu & Awakening Climax (`PLAYERAGENCY_UI_SPEC`)

> Version: `1.1 (Tier 0.1 — Unified Select Menu + 2 Buttons)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [PROFILE_CARD_SPEC.md](PROFILE_CARD_SPEC.md) • [NPC_DIALOGUE_SPEC.md](NPC_DIALOGUE_SPEC.md)
> Implementation: [agency_ui.py](../../services/agency_ui.py)

---

## 1. Iron Rule: Zero Digits on `[STRUGGLE]`

The `[PLAYERAGENCY]` menu translates the internal state returned by `services.agency.get_agency_view_state(player)` (Contract A) into a **100% perceptual** view:
- **Never show** numeric quantities, costs, caps, remainders, or percentages for `[STRUGGLE]` on the card, buttons, `Select` option `placeholder` / `label` / `description` fields, fallback `TextDisplay` text, or ephemeral feedback messages.
- Zero `:` inside `[...]` in every control and ephemeral message.
- The only digits allowed on the screen are the vessel stats (`[PWR]`, `[ATK]`, `[DEF]`, `[HP] max`), formatted without ugly `.0` suffixes.

---

## 2. Color Tokens Used (`core/ui_render.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_AGENCY_FRAME` | `#9EAECC` | Header left bar, `[PLAYERAGENCY]` title, `[MANUAL]` state, lit cap ticks |
| `COL_STRUGGLE_CORE` | `#FFF4E2` | White-hot core of the `[STRUGGLE]` bar and ignition point |
| `COL_STRUGGLE_EMBER` | `#F2A66C` | Minimal ember glow and low-energy fill |
| `COL_STRUGGLE_DIM` | `#5C4A3E` | Dormant conductor track and ticks |

---

## 3. Card Blueprint (`1200 × 675 px`, `16:9`, `.webp`)

```text
+---------------------------------------------------------------------------------------------------+
|  +---------------------------------------------------------------------------------------------+  |
|  | [PLAYERAGENCY]                                                                   [AUTO]     |  |
|  | KAIROS                                                                                      |  |
|  +---------------------------------------------------------------------------------------------+  |
|  +---------------------------------------------------------------------------------------------+  |
|  | [STRUGGLE]                                                                                  |  |
|  |                                                                                             |  |
|  |    ┌---   [//// //// //// //// .... ....]   ---┐    (width/segments = cap_tier_ratio)       |  |
|  |                                                                                             |  |
|  |    · · · · · · · · · · · · · · · · · · · ·          (perceptual rail: zero numbers)         |  |
|  +---------------------------------------------------------------------------------------------+  |
|  +------------------------------------------+  +-----------------------------------------------+  |
|  | [FOCUS]                                  |  | [MODE]                                        |  |
|  | [ATK]                           ◆ ◆ ◆    |  | ● [AUTO]                                      |  |
|  +------------------------------------------+  +-----------------------------------------------+  |
|  +---------------------------------------------------------------------------------------------+  |
|  | [ [PWR] 184 ]     [ ⚔ [ATK] 18 ]     [ 🛡 [DEF] 12 ]     [ [HP] 160 ]                        |  |
|  +---------------------------------------------------------------------------------------------+  |
+---------------------------------------------------------------------------------------------------+
```

- **Perceptual `[STRUGGLE]` mapping:**
  - `cap_tier_ratio` (`0.0..1.0`) controls **centered width** (`56%..100%` of `964 px`), **segment count** (`10..22`), and **lit ticks** along the lower rail (`y: 334`).
  - `fill_ratio` (`0.0..1.0`) controls **fill**, **ember → white-hot gradient** (`COL_STRUGGLE_EMBER` → `COL_STRUGGLE_CORE`), **soft outer glow**, and **ignition point** on the right edge.
- **`[FOCUS]`:** semantic label in stat color (`[ATK]` red, `[DEF]` blue, `[HP]` ice) + **diamond pips** only (zero numbers), or `[NONE]` with `3` dim diamonds.
- **`[MODE]`:** circular indicator + `[AUTO]` (ember) or `[MANUAL]` (neutral).
- **Vessel Stats Strip:** 4 equal modules `[PWR]`, `[ATK]`, `[DEF]`, `[HP]`.

---

## 4. Discord Components V2 Interaction (`AgencyMenuView`, `timeout=180`)

All `/profile` ↔ `[PLAYERAGENCY]` navigation happens **in place** on the single ephemeral message via `edit_original_response` (`defer()` → `try/except` only around the `Pillow` render → `edit_original_response` outside `try/except`).

| Row | Controls (Section 0 grammar — zero `:` in `[]`, zero digits) | Enabled condition |
|---|---|---|
| **Container** | `MediaGallery(attachment://playeragency.webp)` (fallback: zero-digit `TextDisplay`) | Always |
| **Row 1 (`ActionRow` — 1 `Select`)** | **Default (`respec_open=False`):** `Select(placeholder="[PLAYERAGENCY] — SELECT ACTION", disabled=not can_act)` with all 7 options always visible: `[FOCUS] ATK`, `[FOCUS] DEF`, `[FOCUS] HP`, `[FORGE] +ATK`, `[FORGE] +DEF`, `[FORGE] +HP`, `[RESPEC]` — each with a zero-digit perceptual `description` (`"Active"` / `"Ready"` / `"Dormant"`).<br>**In-place `[RESPEC]` submenu (`respec_open=True`):** `Select(placeholder="[RESPEC]", disabled=not can_act)` with `[SRC] → [DST]` options filtered on `respec_sources` + `[BACK]` option (`description="Return to actions"`). | `Select` enabled when alive (`can_act=True`); `[RESPEC]` submenu active only when alive, `can_respec`, and `respec_sources` is non-empty (otherwise falls back to the default 7-option view). |
| **Row 2 (`ActionRow` — 2 Buttons)** | `[AUTO]` / `[MANUAL]`, `[PROFILE]` | Mode toggle enabled when alive (`can_act=True`); `[PROFILE]` always enabled. |

- **`Dormant` selection / race-condition handling:** if the player selects a `Dormant` option (or state changes before confirmation), the menu refreshes *in place* (resetting the `Select`) and sends a dry zero-digit ephemeral `followup` (`"Not enough [STRUGGLE]."` or `"No allocatable stats to [RESPEC]."`).
- **Safe `[RESPEC]` exit:** selecting `[BACK]` returns *in place* to the main 7-option menu without consuming `[STRUGGLE]`.

- If `player.agency_unlocked` reverts to `0` (e.g. confiscation on `[GIVE UP]`), the interaction automatically redirects to the locked `/profile` (zero buttons).
- `services/agency_ui.py` does not import `services/profile_card.py` at module level (only a lazy import inside the `[PROFILE]` callback), preventing circular imports.

---

## 5. Narrator `C2` Mini-Climax (`send_awakening_climax` — Contract B)

Reuses `render_npc_dialogue_card(DialogueBeat(speaker="", text=..., portrait=None, highlight_terms=(nickname,)), has_next=False)` (`1200 × 500 px .webp`, **zero new assets**), wrapped in `AwakeningClimaxView` (V2 `LayoutView` without a `NEXT` button, zero `content=`, zero `embed=`):
- **`level_2`:** `Something beneath the shell ignites. The lock breaks — {nickname} can feel [PLAYERAGENCY] answering.`
- **`forced_down`:** `{nickname} refused to stop without a conductor. The vessel cracks open anyway — [PLAYERAGENCY] awakens.`
- If the `Pillow` render fails, sends a V2 `LayoutView` with a `TextDisplay` containing the same narrative text. Never raises exceptions to the caller.

---

## 6. Performance & RAM (Wispbyte)

- **Dedicated static plate:** `_get_agency_base_plate` with `@lru_cache(maxsize=2)` (`1200×675` RGBA, `~3.2 MB` per entry), separate from the backdrop cache in `core/ui_render.py`.
- **Non-blocking rendering:** always via `run_render_job(..., max_seconds=8.0)` (concurrency semaphore of `2`).
- **Encoding:** `WEBP` (`quality=92, method=0`).
