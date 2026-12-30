# UI Spec — `/profile` Card (Phase 0 / Try #6)

> Data reference verified against actual code: `cogs/player.py:profile_slash` and `models/player.py:Player`.
> Version: `0.7 (Dynamic — [LOCKED] → [PLAYERAGENCY] above [CLASS])`

---

## 1. 1:1 Mapping of Real `/profile` Data

| Data | Code Source | Card Rendering |
|---|---|---|
| `display_avatar` | `interaction.user.display_avatar.replace(static_format="png", size=512)` | **ONLY character image** (`304×304`, `1:1`, `45°` mask, neutral `#526280` border). LRU cache keyed on `avatar.url`. |
| `status` | `player.status` (`ALIVE` / `DOWN` / `DEAD`) | **Full medium-large box** under the PFP dedicated to `● [ALIVE]` / `[DOWN]` / `[DEAD]` (same green `#2ECC71` for `[ALIVE]`). |
| `[LOCKED]` / `[PLAYERAGENCY]` | `player.agency_unlocked` (`0`/`1`) | Box `(54, 474, 374, 516)` rendered **dynamically** (removed from the pre-baked static plate): when locked it shows neutral `[LOCKED]` (`#8A96B0`), when unlocked it shows `[PLAYERAGENCY]` (`#EEF2FF`) with a light-neutral frame (`#9EAECC`, zero Pantheon colors). |
| `class_name` | `player.class_name` | Compact `[CLASS]` row matching `[PARTY]` and `[LOCKED]`, with value in **`[]`** (`[WARRIOR]`, `[WIZARD]`, etc.) and **no color** (neutral `#C2CEE0`). |
| `party_id` / `party_name` | `player.party_id` + `parties` lookup | Compact `[PARTY]` row (`IRON VANGUARD` or `[NONE]`). |
| `nickname` | `player.nickname` (max 24 chars) | Main header in `Chakra Petch Bold` (auto-fit if long). |
| `level` | `player.level` | Neutral badge **`[LVL] X`** (no leading zero: `5`, `9`, never `05`/`09`). |
| `power` | `player.get_power(items_db)` | **Neutral badge identical to `[LVL]`** (`[PWR] XXX`, no special color). |
| `pending_level_ups` | `player.pending_level_ups` | Subtle pill `▲ LVL UP (N)` next to `[PWR]` if `> 0`. |
| `essence` | `player.inventory.get("[ESSENCE]", 0)` | `[ESSENCE]` counter + diamond in **teal (`#2DD4BF`)**. |
| `hp_current / hp_max` | `player.hp_current`, `player.hp_max` | Slanted segmented `[HP]` bar in **ice blue (`#8CE0FF`)**, minimal, **no `+` cross**. |
| `exp_current / req_exp` | `player.exp_current`, `player.get_required_exp()` | Slanted segmented `[EXP]` bar in **matte chalk silver (`#CED6E2`)**. |
| `total_atk`, `bonus_atk` | `player.get_total_atk(items_db)`, `player.bonus_atk` | Stat module in **red (`#F05252`)**: sword icon, **`[ATK]`**, and values `XX (+Y)`. |
| `total_def`, `bonus_def` | `int(player.get_total_def(items_db))`, `player.bonus_def` | Stat module in **blue (`#4B8EFF`)**: shield icon, **`[DEF]`**, value `XX`, and `(+Y)` suffix only when `bonus_def > 0` and it fits inside the box (`<= 774 px`). |
| `target` | `player.target` + `active_enemies` lookup | Stat module with **crosshair** icon: `TARGET: <name> [RARITY]` (smart-truncated) or `[NONE]`. |
| `equipped` (7 slots) | `[MAIN-HAND]`, `[OFF-HAND]`, `[HEAD]`, `[BODY]`, `[ARMS]`, `[LEGS]`, `[FEET]` | **`[EQUIPMENT]`** section with 7 consistent icons, categories in **`[]`** without colons (`[MAIN-HAND]`..`[FEET]`), item names **without brackets**, and **1 single pip** in the real `[TIER-0..4]` color. |
| `active_pet` | `PlayerPet.get_active_pet(player.user_id)` | **`[PET]`** section: `172×172` thumbnail, name, real Tier color badge + **`[LVL] X`** (no leading zero), Element & `Soul Dust`. |

**Explicitly excluded:**
- `+` cross next to the HP number.
- `SKILL` (no skill box on the card).
- `SYS.LOG // [DATA] COLLECTED`, `SYS.VESSEL // ID-...`, `REG.00-149`, decorative barcodes, footer timestamps/clocks.
- Any signature Class color or special accent on `[PWR]`.
- Decorative effects / fake frost on the `[HP]` bar.
- `LV.` wording and leading zeros on levels (`05`, `09`).

---

## 2. Coordinate Blueprint (`1200 × 675 px`, `16:9`)

```text
+---------------------------------------------------------------------------------------------------+
|  +---------------------------+  +---------------------------------------------------------------+ |
|  | LEFT COL. (x:34..394)     |  | HEADER TOP-RIGHT (x:418..1166, y:34..134)                     | |
|  | y:34..641                 |  |   KAIROS                                                      | |
|  |  +---------------------+  |  |   [LVL] 5  [PWR] 184                     [ESSENCE] ◆ 1,240    | |
|  |  |  DISCORD PFP LIVE   |  |  +---------------------------------------------------------------+ |
|  |  |   (304 x 304, 1:1)  |  |  +---------------------------------------------------------------+ |
|  |  |  x:62..366, y:48..352  |  | VITALS & STATS (x:418..1166, y:150..292)                      | |
|  |  +---------------------+  |  |   [HP]  [////////////////////....]   140 / 160  (ICE BLUE)    | |
|  |  +---------------------+  |  |   [EXP] [//////////////..........]    68 / 100  (SILVER)      | |
|  |  |      ● [ALIVE]      |  |  |   [⚔ [ATK] 18 (+4)] [🛡 [DEF] 12] [◎ TARGET: WILD WOLF [RARE]] | |
|  |  |   (y:366..460)      |  |  +---------------------------------------------------------------+ |
|  |  +---------------------+  |  +-----------------------------+ +-------------------------------+ |
|  |  +---------------------+  |  | [EQUIPMENT]                 | | [PET]                         | |
|  |  |      [LOCKED]       |  |  | x:418..826, y:308..641      | | x:842..1166, y:308..641       | |
|  |  +---------------------+  |  |  ⚔ [MAIN-HAND] name     (●) | |       +-----------+           | |
|  |  +---------------------+  |  |  🛡 [OFF-HAND]  name     (●) | |       | Pet Thumb |           | |
|  |  | [CLASS]   [WARRIOR] |  |  |  ⛑ [HEAD]      name     (●) | |       | 172 x 172 |           | |
|  |  +---------------------+  |  |  🦺 [BODY]      name     (●) | |       +-----------+           | |
|  |  +---------------------+  |  |  🧤 [ARMS]      name     (●) | |       EMBER HOUND             | |
|  |  | [PARTY]  IRON VANG. |  |  |  👖 [LEGS]      name     (●) | |     [TIER-SUPER] · [LVL] 3    | |
|  |  +---------------------+  |  |  👢 [FEET]      name     (●) | |       Fire · ◆ 145 Soul Dust  | |
|  +---------------------------+  +-----------------------------+ +-------------------------------+ |
+---------------------------------------------------------------------------------------------------+
```

---

## 3. Summary of Revisions Try #5 → v0.7
1. **`[LOCKED]`** box (centered, neutral) moved **above `[CLASS]`** (final left-column order: `PFP` → `● [ALIVE]` → `[LOCKED]`/`[PLAYERAGENCY]` → `[CLASS]` → `[PARTY]`).
2. **Table A Dynamic Behavior (`v0.7`):** `[LOCKED]` removed from `_get_profile_base_plate`; `collect_profile_data` exposes `agency_unlocked`, `agency_key`, and `bonus_def`; `render_profile_card` dynamically toggles between `[LOCKED]` and `[PLAYERAGENCY]` and displays `(+bonus_def)` on `[DEF]` when `> 0`.
3. **Components V2 Navigation (`ProfileCardView` — Contract C):** backward-compatible signature `(nickname, filename=..., *, user_id=None, agency_unlocked=False)`. Only when `agency_unlocked=True` and `user_id` is set does the `ActionRow` with the `[PLAYERAGENCY]` button (`timeout=180`) appear below the `Container`, opening the dedicated menu *in place* (lazy import of `services.agency_ui`, zero cycles).
