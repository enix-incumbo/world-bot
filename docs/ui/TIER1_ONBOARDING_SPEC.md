# UI Spec — Tier 1B Onboarding, Level-Up, `#forest`, `/hub_heal`, `/help`

> Version: `1.0 (Tier 1B — Onboarding, Level-Up & Core Utility V2)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [NPC_DIALOGUE_SPEC.md](NPC_DIALOGUE_SPEC.md) (Narrator `C2` Box)
> Implementation: [onboarding_ui.py](../../services/onboarding_ui.py) • [player.py](../../cogs/player.py) • [sanctuary.py](../../services/sanctuary.py) • [pet_sanctuary.py](../../cogs/pet_sanctuary.py)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Dry minimalism:** zero fake-terminal text (`SYS.LOG`, `DATA`, `REG.00-149`, `SYSTEM INDEX`, `get_uncanny_footer`), zero grandiose titles (`STEP 2/2 🐾` removed), zero casual tone.
- **Zero decorative emojis:** no emojis on cards, buttons, or V2 text (`🎊`, `🎉`, `🎁`, `🐾`, `🏥`, `📟`, `🏛️`, `🌲`, `🔥`, `💧`, `🪨`, `⚡`).
- **Clean `[]` grammar:** zero `:` inside `[...]`; `[CLASS]` (never `[CLASS.]`); `[LVL]` without leading zeros (`2`, `5`, `9` — never `02`, `05`, `09`).
- **Surgical semantic colors:**
  - `[LVL]` and `[CLASS]`: strictly neutral (`#526280` / `#C2CEE0` / `#EEF2FF`), no class colors.
  - `[HP]`: flat, minimal **ice blue** (`#8CE0FF`, zero decorative `+` cross).
  - `[ATK]`: **red** (`#F05252`).
  - `[ESSENCE]`: **teal** (`#2DD4BF`).
- **Clean numbers:** every value passes through `core.ui_render.fmt_num` (zero ugly `.0` suffixes).
- **Narrator `C2` text:** every string passed to `render_narrator_card_safe` is a single paragraph without `\n` (the `VT323`/`Chakra Petch Italic` wrapper does not split on newlines).

---

## 2. Color Tokens (`core/ui_render.py` & `services/ui_v2.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Fallback base when backdrop is unavailable |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Main `45°` chamfered panel (`/level_up`) |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | `[LVL]` box, `[CLASS]` pill, `[REWARD]` strip |
| `COL_SUBROW_BG` | `rgba(19,25,39,228)` | Reward option cells (`[ATK]`, `[HP]`, `[ESSENCE]`) |
| `COL_BORDER` | `#2B354C` | Main panel border |
| `COL_BORDER_SOFT` | `#222C41` | Hairline dividers and cell borders |
| `COL_NEUTRAL_FRAME` | `#526280` | Neutral sidebar, `[LVL]` frame, and `[CLASS]` pill (`ACCENT_NEUTRAL`) |
| `COL_INK` | `#EEF2FF` | Nickname, level number, hero titles |
| `COL_NEUTRAL_INK` | `#C2CEE0` | `[LEVEL UP]` header tag, neutral `[CLASS]`, counters |
| `COL_MUTED` | `#8A96B0` | Secondary labels |
| `COL_HP_ICE` | `#8CE0FF` | `+[HP]` bonus and `[HP] +10` cell (no `+` cross) |
| `COL_ATK_RED` | `#F05252` | Sword icon, `[ATK]`, and `+2` |
| `COL_ESSENCE_TEAL` | `#2DD4BF` | Diamond icon, `[ESSENCE]`, and `+200` |
| `ACCENT_ALIVE` | `#2ECC71` | Starter pact confirmation, `#forest` unlocked, `/hub_heal` |

---

## 3. Screen Specifications

### 3.1 `/initialize` Step 1 — Class Selection (`HybridNarratorView`)
- **Card:** Narrator `C2` box (`1200×500 .webp`, `narrator.webp`) with text `SELECT. NOW, MAKE YOUR CHOICE.`
- **Details:** `Vessel: **{nickname}**` (concise and neutral).
- **Controls:** `ClassSelectView(HybridNarratorView)` (`timeout=180`, `owner_id=user_id`) with a clean `Select` (`placeholder="Select your class..."`, emoji-free options).
- **Fallback:** minimal `TextDisplay` if `render_narrator_card_safe` returns `None`.

### 3.2 `/initialize` Step 2 & `/sanctuary` Without a Pet — Starter Companion (`HybridNarratorView`)
- **Shared view:** `StarterPetSelectView(HybridNarratorView)` (`timeout=300`, `owner_id=user_id`).
- **Dry tone:** removed `STEP 2/2 🐾` and casual phrasing; from `/initialize` it shows `[CLASS]`, `[HP]`, `[MAIN-HAND]` (and `[SKILL] /slay` for `WARRIOR`) plus run duration from `format_duration_human(get_config()['pet_run_duration_sec'])`; from `/sanctuary` it shows the 4 starter roster without emojis.
- **Clean Select:** no emojis in options (`label=name`, `description="{element} | HP {hp} · ATK {atk} · DEF {def} · {ticker}s"`).
- **Pact confirmation:** `HybridNarratorView` (`ACCENT_ALIVE`) with Narrator `C2` card, `[TIER-*]`/element/archetype/technique details, and `<#thread.id>` link.

### 3.3 `/level_up` — `1200 × 500 px` Pillow Card (`level_up.webp`) + `LevelUpView` V2
```text
+---------------------------------------------------------------------------------------------------+
| | ● [LEVEL UP]                                                                      [WARRIOR]     |
| | ---------------------------------------------------------------------------------------------   |
| |  +-------------+   KAIROS                                                                       |
| |  |    [LVL]    |   +20 [HP]                                                        MAX 120 HP   |
| |  |      2      |                                                                                |
| |  +-------------+                                                                                |
| |  +-------------------------------------------------------------------------------------------+  |
| |  | [REWARD]                                                                       1 PENDING  |  |
| |  |  +---------------------+   +---------------------+   +---------------------------------+  |  |
| |  |  | ⚔ [ATK]        +2  |   | [HP]            +10 |   | ◆ [ESSENCE]               +200  |  |  |
| |  |  +---------------------+   +---------------------+   +---------------------------------+  |  |
| |  +-------------------------------------------------------------------------------------------+  |
+---------------------------------------------------------------------------------------------------+
```
- **Invariants:**
  - `[LVL]` without leading zero (`2`, `5`, `9`, never `02`/`05`/`09`).
  - `[CLASS]` in a neutral pill (`COL_NEUTRAL_FRAME` / `COL_NEUTRAL_INK`), zero class colors.
  - `+{hp_bonus} [HP]` in `COL_HP_ICE` (`#8CE0FF`), no `+` cross, no `🎊`.
  - `reopened=True` state: `[UNCLAIMED REWARD]` header and bonus line `"Select an unclaimed reward."`.
- **View (`LevelUpView(discord.ui.LayoutView)`, `timeout=300`):**
  - Keeps the `btn_atk`, `btn_hp`, `btn_essence` attributes unchanged on a single `ActionRow` for full compatibility with `tests/test_exploits.py`.
  - `status_display` (`TextDisplay`) updated in place via `edit_message(view=self)` (zero `content=`, zero `embed=`).
  - When `pending_level_ups == 0`, all 3 buttons are disabled.
  - Clean text fallback (zero emojis, zero `SYS.LOG`) if the `Pillow` render fails.

### 3.4 `#forest` Poll & Zone Unlock (`HybridNarratorView`, persistent)
- **`ForestUnlockView(HybridNarratorView)` (`timeout=None`):**
  - Preserves `custom_id="btn_forest_unlock"` on button `self.btn_unlock` (`[JOIN] (count/req)`, zero emojis).
  - Partial updates and final unlock always go through `v2_edit_or_replace(...)` with automatic legacy V1→V2 recovery (`HTTP 400/404`, `delete_legacy_on_replace=True`, `pin_on_replace=True` during sign-up).
  - On unlock (`current_count >= req_players`): `unpin()`, updated Narrator `C2` card, `HybridNarratorView` with `ACCENT_ALIVE`, no buttons, list of `<@uid>` mentions, and `<#id>` channel.

### 3.5 `/hub_heal` (`HybridNarratorView`)
- Narrator `C2` box (`narrator.webp`, `ACCENT_ALIVE`) with hearth-rest text at the `[HUB]`.
- `details_text`: `[HP] {hp_max} / {hp_max} • Next rest <t:{next_ts}:R>` (+ optional `\n*Burning...*` if the cooldown was burned via `[STRUGGLE]`).
- Zero emojis (`🏥` removed), zero `get_uncanny_footer`.

### 3.6 `/help` (`TacticalPanelView` V2, zero-Pillow)
- `title="[HELP]"`, `accent_color=ACCENT_NEUTRAL`, `timeout=None`.
- Zero `SYS.LOG`, zero `SYSTEM INDEX`, zero decorative emojis.
- Concise sections: `[HUB]`, `[FOREST] & [CAVE]`, `[SANCTUARY] & [PARTY]`.
- All durations are dynamically computed via `format_duration_human(get_config()[...])`:
  - `assault_duration_sec`
  - `explore_duration_sec`
  - `pet_run_duration_sec`

---

## 4. RAM, Cache & Persistence Policy (Wispbyte)

- **Single shared cache:** `services/onboarding_ui.py` uses **only** `core.ui_render.get_cached_plate` (**never** local `@lru_cache`).
- Occupies at most **1 slot** (`onboarding_level_up_500`) in the shared `SECONDARY_PLATE_CACHE_MAX = 4` LRU pool.
- Every render runs off the event loop via `run_render_job(..., max_seconds=8.0)` or `render_narrator_card_safe(...)`.
- **`PlayerSetup.on_ready()`:** re-registers `DownStruggleV2View` (from `services.down`) with `clicks` and `req_clicks` for all `[DOWN]` players present in SQLite.
