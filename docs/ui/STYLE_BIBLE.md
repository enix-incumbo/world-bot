# Style Bible — UI & Art Direction

> Reference document for all custom UI of the **`(...)`** Discord bot.
> Version: `0.7 (Minimal & Creator Artistic Authority — Table A [PLAYERAGENCY])`
> **Initial Golden Reference:** [profile_golden_ref_try1.webp](references/profile_golden_ref_try1.webp)

---

## 0. Manifesto & Creator Artistic Authority

This section captures the game creator's **definitive style and taste** in direct language. It is the primary reference for anyone — human or AI agent — designing new screens or reviewing the bot's aesthetics.

- **Absolute minimalism, nothing "lame":** the UI must be dry, clean, sharp, and credible. Do not add fake-hacker filler text (`SYS.LOG`, `DATA`, `SYS.VESSEL`, `REG.00-149`, decorative barcodes, fake clocks), nor grandiose titles (`[EQUIPMENT MATRIX]` becomes `[EQUIPMENT]`, `[ACTIVE PET]` becomes `[PET]`). No kitschy icons or effects (no `+` cross next to HP, no fake frost/ice on bars, no pointless boxes like `SKILL`). If an element does not genuinely serve the player, leave it out.
- **Personal identity and a sense of "emptiness":** in `/profile`, the only character image must be the player's live Discord PFP (`1:1`, always updated when they change it). **Classes have no color** — they must stay cold and neutral, like a container that is still "empty". Likewise, **`[LVL]`**, **`[PWR]`**, and **`[LOCKED]`** stay neutral, with no special treatment.
- **Color used surgically and semantically:** color appears only where it communicates something specific. `[ALIVE]` stays green (`#2ECC71`), `[HP]` is flat, minimal **ice blue** (`#8CE0FF`), `[ATK]` is **red** (`#F05252`, including icon and values), `[DEF]` is **blue** (`#4B8EFF`, including icon and value), `[ESSENCE]` is **teal** (`#2DD4BF`), `[EXP]` is understated **chalk silver** (`#CED6E2`), and items/Pets display the real colors of their Tier or rarity.
- **Consistent grammar for square brackets and numbers:** system categories, states, class names, and equipment slots go in square brackets (`[LVL]`, `[PWR]`, `[HP]`, `[EXP]`, `[ATK]`, `[DEF]`, `[ESSENCE]`, `[ALIVE]`, `[LOCKED]`, `[CLASS]`, `[WARRIOR]`, `[PARTY]`, `[EQUIPMENT]`, `[MAIN-HAND]`..`[FEET]`, `[PET]`), clean with no `//` or redundant colons. **Concrete item names** (like `STONE SWORD` or `WOODEN SHIELD`) stay clean without brackets. **Levels never have a leading zero** (`5`, `9`, `3`, never `05` or `09`).
- **Binding for all future screens:** every new bot UI (`Pet Sanctuary`, combat, `[DOWN]`, dungeons, gacha, leaderboards, etc.) inherits this same dry, dark, minimal voice — without ever reintroducing previously discarded elements.

---

## 1. Vision & Visual Identity

**Option C — Dark-Cyber-Fantasy Anime / Manga × Clean Terminal Aesthetic**

The aesthetic stays clean, sharp, and stripped of ornament:
- **Dark Anime / Manga Tactical RPG** *(inspiration: Arknights, Persona, NieR)*: clean dark lineart, high-contrast cel-shading, geometric tactical panels with `45°` chamfered corners, near-invisible micro-grid.
- **Strict minimalism:** zero superfluous decoration (no decorative crosses next to HP, no fake frost/ice effects, no pseudo-terminal text).
- **Essential labels in square brackets:** all system categories, equipment slots, and tagged values use `[]` (`[LVL]`, `[HP]`, `[EXP]`, `[ESSENCE]`, `[ALIVE]`, `[CLASS]`, `[WARRIOR]`/`[WIZARD]`/`[GUARDIAN]`/`[HEALER]`, `[PARTY]`, `[LOCKED]`, `[PWR]`, `[ATK]`, `[DEF]`, `[EQUIPMENT]`, `[MAIN-HAND]`..`[FEET]`, `[PET]`). Levels never have a leading zero (`5`, `9`, `3` — never `05` or `09`). **Concrete item names** (e.g., `STONE SWORD`, `WOODEN SHIELD`) stay clean without brackets.
- **NO fake/pseudo-terminal flavor text:** no `SYS.LOG`, `[DATA] COLLECTED`, `SYS.VESSEL // ID-...`, `REG.00-149`, decorative barcodes, or fake clocks.
- **"Neutral / Empty Vessel" Principle:** **`CLASS`** values have no signature color. Player identity is neutral/cold (`#526280` / `#64748B` / `#C2CEE0`), like a container that is still "empty". `LV.` and `PWR` also stay completely neutral.

**Fixed elements:**
- **Slanted segmented progress bars:** drawn procedurally by `Pillow` for pixel-perfect precision.
- **Consistent micro-icons:**
  - 7 equipment slot icons: `MAIN-HAND` (sword), `OFF-HAND` (shield), `HEAD` (helm), `BODY` (chestplate), `ARMS` (gauntlets), `LEGS` (greaves), `FEET` (boots).
  - 3 stat icons: `ATK` (sword), `DEF` (shield), `TARGET` (crosshair).
- **True color pips for Tier/Rarity:** every equipment row and Pet badge reflects the true color of its tier/rarity.

---

## 2. Official Color Palette (Design Tokens)

### Surfaces & Base Typography (Neutral)
| Token | Hex | Usage |
|---|---|---|
| `void-obsidian` | `#090B10` | Primary card background |
| `backing-plate` | `#0D111A` | Opaque backing behind transparent avatars/PFPs |
| `terminal-slate` | `#0F141F` | Main panels (`rgba(15,20,31,224)`) |
| `elevated-module` | `#171E2E` | Stat cells, equipment rows, `LV.` / `PWR` badges |
| `hairline-border` | `#2B354C` | Thin geometric borders (`1px–2px`), dividers |
| `neutral-frame` | `#526280` | PFP frame border and neutral structural accents (no class color) |
| `primary-ink` | `#EEF2FF` | Primary text, nicknames, numeric values |
| `neutral-ink` | `#C2CEE0` | `[CLASS]` value and secondary neutral accents |
| `muted-ink` | `#8A96B0` | Secondary labels, slots |

### Semantic Accents
| Token | Hex | Usage |
|---|---|---|
| `hp-ice` | `#8CE0FF` | `[HP]` bar and `[HP]` label — flat, minimal **ice blue** *(zero decorative effects / no cross; muted `#94A3B8` only at `0 HP`)* |
| `exp-silver` | `#CED6E2` | `[EXP]` bar and `[EXP]` label *(matte chalk silver, clearly distinct from `[HP]`, `[DEF]`, and `[ESSENCE]`)* |
| `atk-red` | `#F05252` | Sword icon, `[ATK]` label, and ATK values (including bonus) |
| `def-blue` | `#4B8EFF` | Shield icon, `[DEF]` label, and DEF value |
| `essence-teal` | `#2DD4BF` | Teal for `[ESSENCE]`, crystal, and counter |
| `status-alive` | `#2ECC71` | Exclusively `ALIVE` vital state |
| `status-down` | `#E74C3C` | Exclusively `DOWN` vital state |
| `status-dead` | `#94A3B8` | Exclusively `DEAD` vital state |
| `agency-frame` | `#9EAECC` | Light-neutral frame of the unlocked base `[PLAYERAGENCY]` box in `/profile` (no Pantheon color) |
| `struggle-core` | `#FFF4E2` | Incandescent white-hot core of the perceptual `[STRUGGLE]` bar |
| `struggle-ember` | `#F2A66C` | Minimal ember glow around `[STRUGGLE]` burn |
| `struggle-dim` | `#5C4A3E` | Dormant track and ticks of the `[STRUGGLE]` conductor |

> **Strict color rules:**
> - **Classes (`WARRIOR`, `GUARDIAN`, `WIZARD`, `HEALER`):** **no color**, always neutral.
> - **`[LVL]` and `[PWR]`:** **no special color**, identical to each other and neutral. Level numbers (player and pet) never have a leading zero.
> - **`[LOCKED]`:** neutral box identical to `[CLASS]` and `[PARTY]`, centered neutral slate-gray text.
> - **`[PLAYERAGENCY]` (base form):** light-neutral frame (`#9EAECC`) and `#EEF2FF` text — still zero Pantheon colors.
> - **`[STRUGGLE]`:** 100% perceptual (white-hot/ember glow `#FFF4E2` / `#F2A66C` over `#5C4A3E` track). **Never digits, costs, or percentages** visible to the player.
> - **`[HP]`:** **ice blue** (`#8CE0FF`, minimal, no `+` cross).
> - **`[ATK]`:** **red** (`#F05252`, label + values).
> - **`[DEF]`:** **blue** (`#4B8EFF`, label + value).
> - **`[ESSENCE]`:** **teal** (`#2DD4BF`).

### Item Tiers, Enemy Rarities & Pet Tiers
| Tier / Rarity | Hex |
|---|---|
| `[TIER-0]` / `Common` | `#94A3B8` |
| `[TIER-1]` / `Uncommon` | `#2ECC71` |
| `[TIER-2]` / `Rare` / `[TIER-SUPER]` | `#38BDF8` |
| `[TIER-3]` / `Epic` / `[TIER-MEGA]` | `#A855F7` |
| `[TIER-GIGA]` | `#F97316` |
| `[TIER-4]` / `Legendary` / `[TIER-ULTRA]` | `#F5B942` |

---

## 3. Hybrid Technical Architecture

The bot runs on **Wispbyte (Python 3.13)** with **`discord.py 2.7.1`** and follows the layering enforced by `tests/test_architecture.py` (`cogs/` → `services/` → `models/` → `core/`).

1. **Universal Container — Discord Components V2 (`LayoutView`)**
   - `Container`, `Section`, `MediaGallery`, `Thumbnail`, `Separator`, `TextDisplay`, `ActionRow`.
2. **Hybrid Dynamic Cards — Nano Banana 3 Atmospheric Backdrop + Procedural `Pillow` Panels**
   - Nano Banana 3 generates empty atmospheric backdrops (`16:9`) and standalone anime illustrations (Pets, Enemies, Bosses, Aria, Zones, Buildings).
   - `Pillow` draws `45°` panels, neutral borders, slanted segmented bars, consistent vector icons, Tier/Rarity pips, and typography.
   - In-RAM caching of the backdrop and static panels brings production renders below **`100–150 ms`** per call.
3. **Live Discord PFP Policy (for `/profile`)**
   - **EXCLUSIVELY the player's live Discord PFP (`1:1`)** (`display_avatar.replace(static_format="png", size=512)`).
   - LRU cache keyed strictly on **`avatar.url`** (immediate refresh on every PFP change).
   - Opaque `#0D111A` backing + `45°` mask + neutral `#526280` border + `[NO SIGNAL]` fallback.
4. **High-Frequency Live Screens — Zero Pillow Re-Uploads**
   - `ActiveRunControlView` (Survivor, every `3.8s`) and `EnemyBattleView` use Components V2 + static URLs + Application Emojis.
5. **Static Asset Hosting (Dedicated GitHub Repository / GitHub Pages)**
   - Planned layout: `assets/ui/frames/`, `assets/pets/`, `assets/enemies/`, `assets/bosses/`, `assets/npcs/`, `assets/zones/`, `assets/buildings/`, `assets/emojis/`, `assets/fonts/`.

---

## 4. Typography (Bundled Open-Source Fonts)

All open-source `.ttf` fonts are bundled in the repository under `assets/fonts/`:

- **Display / Titles / Nicknames / Numbers:** `Chakra Petch` — `ChakraPetch-Bold.ttf`, `ChakraPetch-SemiBold.ttf`.
- **Narrator `C2` (italic prose):** `Chakra Petch Italic` — `ChakraPetch-Italic.ttf`.
- **`[...]` Tags / Labels / Metadata:** `JetBrains Mono` — `JetBrainsMono-Regular.ttf`, `JetBrainsMono-Bold.ttf`.
- **Terminal / Narrator `C2` Highlights & NPC Dialogues:** `VT323` — `VT323-Regular.ttf`.

---

## 5. Format & Aspect Ratio Standards (Nano Banana 3 → `.webp`)

> **Project standard:** all static and reference assets are saved in **`.webp`** (converted via `scripts/convert_asset.py` with `--preset portrait|backdrop|banner|reference`).

| Asset Category | Target Resolution | Format |
|---|---|---|
| HUD Card Backdrop (`/profile`, Duel, Gacha, Damage Chart) | `1600 × 900 px` | `.webp` (`q=84`) |
| Zone / Event / `#heart` Banner | `1200 × 400 px` | `.webp` (`q=84`) |
| Pet / Enemy / NPC / Icon Portraits | `512 × 512 px` | `.webp` (`q=84`) |
| Application Emojis (micro-UI) | `128 × 128 px` transparent | `.png` / `.webp` |
