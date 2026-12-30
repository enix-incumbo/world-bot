# UI Spec — `/leaderboard` & `/party` (Tier 3.4)

> Version: `1.0 (Tier 3.4 — Pillow 1200×675 .webp Cards + TacticalPanelView V2 for Invites & Party Creation)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Minimalism & Creator Artistic Authority) • [ASSAULT_CHART_SPEC.md](ASSAULT_CHART_SPEC.md)
> Implementation: [social_ui.py](../../services/social_ui.py) • [cogs/party.py](../../cogs/party.py) • [cogs/world.py](../../cogs/world.py) (`leaderboard_slash`)

---

## 1. Section 0 Constraints (`STYLE_BIBLE.md`)

- **Absolute minimalism:** zero filler or fake-terminal text (`SYS.LOG`, `REG.00-149`, `[DATA]`, `[WORLD REGISTRY // LEADERBOARD]`, uncanny footers).
- **Zero decorative emojis:** no emojis in `.webp` cards, `TacticalPanelView` panels, or V2 fallbacks.
- **Clean `[]` grammar:** zero `:` inside `[...]`. Allowed tags: `[LEADERBOARD]`, `[PLAYERS]`, `[WORLDS]`, `[THIS WORLD]`, `[NO ACTIVE PLAYERS]`, `[NO WORLDS]`, `[PARTY]`, `[MEMBERS]`, `[ROSTER]`, `[LEADER]`, `[OPEN SLOT]`, `[CLASS]`, `[LVL]`, `[PWR]`, `[HP]`, `[STATUS]`, `[ALIVE]`, `[DOWN]`, `[DEAD]`, `[ACCEPT]`, `[DECLINE]`, `[ACCEPTED]`, `[DECLINED]`, `[PARTY] CREATED`, `[PARTY] MEMBER JOINED`, `[PARTY] INVITATION`.
- **Neutral identity:** `[CLASS]`, `[LVL]`, `[PWR]`, and `[PARTY]` always stay **neutral** (`#C2CEE0` / `#EEF2FF` / `#526280`). No colors for Classes.
- **Clean levels and numbers:** levels always without leading zeros (`5`, `9`, never `05`, `09`); `[PWR]` and `[HP]` values formatted via `core.ui_render.fmt_num(...)` (zero ugly `.0` suffixes).
- **Semantic color only:** `[ALIVE]` green (`#2ECC71`), `[DOWN]` red (`#E74C3C`), `[DEAD]`/`FALLEN` ash gray (`#94A3B8`), flat ice-blue `[HP]` bar (`#8CE0FF`, muted `#94A3B8` at `0 HP`).
- **World comparison without buildings:** `/leaderboard` compares exclusively `ALIVE`, `FALLEN`, and `ZONES` (`FOREST` / `FOREST + CAVE`). **Zero buildings.**

---

## 2. Color Tokens (`core/ui_render.py` & `services/ui_v2.py`)

| Token | Hex | Usage |
|---|---|---|
| `COL_VOID` | `#090B10` | Background fallback when backdrop is unavailable |
| `COL_PANEL_BG` | `rgba(15,20,31,224)` | Main `45°` chamfered panel |
| `COL_MODULE_BG` | `rgba(23,30,46,235)` | Player/member rows, World cards, neutral KPIs |
| `COL_SUBROW_BG` | `rgba(19,25,39,228)` | `[OPEN SLOT]` slots and empty states |
| `COL_BORDER` | `#2B354C` | Outer panel border |
| `COL_BORDER_SOFT` | `#222C41` | Secondary borders and hairline dividers |
| `COL_NEUTRAL_FRAME` | `#526280` | Sidebar, `[CLASS]` badge, neutral card accent |
| `COL_AGENCY_FRAME` | `#9EAECC` | Light-neutral accent for `#1` Leaderboard and `[LEADER]` Party badge |
| `COL_INK` | `#EEF2FF` | Primary text, nicknames, `[LVL]`, `[PWR]` |
| `COL_NEUTRAL_INK` | `#C2CEE0` | `[CLASS]` values, `[PARTY]`/`[LEADERBOARD]` tags, zones |
| `COL_MUTED` | `#8A96B0` | Column micro-labels, header metadata |
| `COL_DIM` | `#56627A` | Empty placeholders (`[OPEN SLOT]`, `[NO ACTIVE PLAYERS]`) |
| `COL_HP_ICE` | `#8CE0FF` | Mini `[HP]` bar in the `/party` card |
| `COL_EMERALD` | `#2ECC71` | `[ALIVE]` and invite acceptance confirmation |
| `COL_CRIMSON` | `#E74C3C` | `[DOWN]` and invite decline |
| `COL_ASH` | `#94A3B8` | `[DEAD]`, `FALLEN`, and `0` `[HP]` bar |

---

## 3. Pillow Cards (`1200 × 675 px`, `.webp`, `quality=90`)

### A. `leaderboard.webp` (`/leaderboard`)

```text
+---------------------------------------------------------------------------------------------------+
| | [LEADERBOARD]                                                                  TOP 8 PLAYERS    |
| | TEST WORLD                                                                     2 WORLDS         |
| +-----------------------------------------------------------------------------------------------+ |
| | [PLAYERS]                        [CLASS]  [LVL]  [PWR]  | [WORLDS]                            | |
| | #1  PLAYER ONE                  [WARRIOR]   5     180   | +-------------------------------+   | |
| | #2  PLAYER TWO                  [WIZARD]    4     142   | | TEST WORLD       [THIS WORLD] |   | |
| | ... up to 8 players (excludes DEAD & other guild_ids)   | | ● ALIVE 8  ● FALLEN 1 FOREST |   | |
| |                                                         | +-------------------------------+   | |
| |                                                         | | SERVER 1001                   |   | |
| |                                                         | | ● ALIVE 2  ● FALLEN 0 F+CAVE |   | |
| |                                                         | +-------------------------------+   | |
+---------------------------------------------------------------------------------------------------+
```

- Left column: Top 8 active players (`status != 'DEAD'`) filtered by `home_guild_id = guild_id OR home_guild_id IS NULL`, ordered by `(power DESC, level DESC, nickname ASC)`.
- Right column: up to 6 World cards (`ALIVE`, `FALLEN`, `FOREST` or `FOREST + CAVE`). If more than 6 Worlds exist, shows `+{N} MORE WORLDS`.

### B. `party.webp` (`/party`)

```text
+---------------------------------------------------------------------------------------------------+
| | [PARTY]                                               +---------------+   +-------------------+ |
| | IRON VANGUARD                                         | [MEMBERS] 3/5 |   | [PWR]         420 | |
| +-----------------------------------------------------------------------------------------------+ |
| | [ROSTER]                         [CLASS]    [LVL]   [PWR]   [HP]                     [STATUS] | |
| | #1  [LEADER] ALPHA              [WARRIOR]     5      160    [████████░░] 80/100     [● ALIVE] | |
| | #2  BRAVO                       [GUARDIAN]    4      140    [██████████] 120/120    [● ALIVE] | |
| | #3  CHARLIE                     [WIZARD]      3      120    [░░░░░░░░░░] 0/80       [● DOWN]  | |
| | #4  [OPEN SLOT]                                                                               | |
| | #5  [OPEN SLOT]                                                                               | |
+---------------------------------------------------------------------------------------------------+
```

- Neutral header with party name, `N / 5` counter, and neutral total `[PWR]`.
- 5 fixed slots: members ordered with Leader first, then `power DESC`, then `nickname ASC`.
- Long nicknames (up to 24 chars) fitted via `fit_text(...)`.

---

## 4. Zero-Pillow Screens (`TacticalPanelView` V2) & Compatibility

- **`PartyInviteView` (`services/social_ui.py`, re-exported by `cogs/party.py`):**
  - Inherits from `TacticalPanelView` (`timeout=300.0`). Zero `content=` and zero `embed=`: the `<@target_id>` mention lives inside `TextDisplay`.
  - Preserves signature `PartyInviteView(inviter_id, target_id, party_id, party_name, *, inviter_name=None)` and buttons `btn_accept` (`[ACCEPT]`) and `btn_reject` (`[DECLINE]`).
  - On accept or decline, performs a pure V2 `edit_message(view=self)` disabling the buttons and calling `self.stop()` (zero reads of `interaction.message.embeds`).
  - Party-join announcement sent as `TacticalPanelView` (`build_party_joined_view`).
- **Party creation (`PartyNameModal.on_submit`):** replies with `build_party_created_view(...)` (`TacticalPanelView`, zero `embed=`).
- **`/party` without a party:** opens `PartyNameModal` directly without `defer()`.
- **`/party_leave` and ephemeral rejections:** kept as plain text for full backward compatibility with existing tests.

---

## 5. RAM & Cache Policy (Wispbyte)

- **Single shared slot:** `services/social_ui.py` uses exclusively `core.ui_render.get_cached_plate("social_card_675:...", ...)` (only 1 slot in the `SECONDARY_PLATE_CACHE_MAX = 4` pool).
- **Zero local `@lru_cache`** and zero imports from `cogs.*` or `functools`.
- **Non-blocking rendering:** executed via `run_render_job(..., max_seconds=8.0)` after `defer()`, with `try/except` strictly isolated to the render call alone and clean fallback `SingleCardView(None, fallback_text=...)`.
