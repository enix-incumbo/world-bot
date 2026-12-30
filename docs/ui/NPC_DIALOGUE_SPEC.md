# UI Spec — Generic NPC Dialogue Box (`NPC_DIALOGUE_SPEC`)

> Version: `1.0 (Approved — ready for implementation)`
> Art consistency: [STYLE_BIBLE.md](STYLE_BIBLE.md) (Section 0 — Manifesto & Creator Artistic Authority).
> **Initial Golden Reference:** [npc_dialogue_golden_ref_v1.webp](references/npc_dialogue_golden_ref_v1.webp)
> **Atmospheric backdrop:** `assets/ui/frames/npc_dialogue_backdrop.webp`

---

## 1. Vision & Creator Rules

Single reusable frame for **all NPC dialogues** in the **`(...)`** bot, both for public cutscenes (e.g., Aria's arrival in `#hub`) and private conversations (`/interact`).

- **2-panel vertically joined structure ("L"-shaped silhouette):**
  1. **Top (left-aligned):** `1:1` square (`232×232` outer, `220×220` inner) on pure black (`#05070B` / `#000000`) with the **stylized FULL-COLOR anime/manga portrait** of the speaking NPC (or the neutral `[???]` emblem when identity is still unknown).
  2. **Bottom, flush with the square:** wide horizontal rectangle (`1128×206` outer) with **pure black background**, **continuous neutral border** (`#526280` outer + subtle `#1F2739` inner bevel and thin `#242E42` seam line beneath the portrait), **pixelated white text** (`#EEF2FF`) in the direct format `CHARACTER: text` (max 3–4 lines), and a pixelated `▸` arrow in the bottom-right corner (shown only when `has_next=True`).
- **Strict minimalism:** zero fake-hacker text (`SYS.LOG`, `DATA`, `REG.00`, barcodes, clocks, timestamps), zero neon class colors, zero buttons baked inside the image.

---

## 2. NPC Portrait Visual Canon (`512×512 .webp`, full color on `#000000`)

- **Aria (`[GUIDE]`):** long blonde hair, blue eyes, fair-rosy skin, dark neutral hoodie/jacket, young and flustered expression. Final assets in `assets/npcs/`:
  - `assets/npcs/aria_neutral.webp` (`512×512 .webp`)
  - `assets/npcs/aria_panic.webp` (`512×512 .webp`)
  - `assets/npcs/aria_smug.webp` (`512×512 .webp`)
  - `assets/npcs/aria_sad.webp` (`512×512 .webp`)
- **Unknown / unrevealed entity (`???`):** neutral procedural `[???]` emblem in `VT323` (`48 px`) inside a subtle diamond frame on pure black (no external asset needed).

---

## 3. Coordinate Blueprint (`1200 × 500 px`, `2.4:1`)

Kept compact so it fills the width cleanly on Discord Desktop and Mobile while preserving strong readability of the pixelated font:

```text
+---------------------------------------------------------------------------------------------------+
|  +-----------------+                                                                              |
|  |  1:1 PORTRAIT   |                                                                              |
|  |  220 x 220 px   |   (open space above the dialogue box: lets the backdrop breathe)             |
|  | x:42..262       |                                                                              |
|  | y:38..258       |                                                                              |
|  +-----------------+----------------------------------------------------------------------------+ |
|  |  x:36..1164, y:262..468 (1128 x 206 px) — PURE BLACK BACKGROUND (#05070B)                    | |
|  |  ARIA: W-wah!! You're already here?! Those tags floating above your                          | |
|  |  heads... you're [PLAYERS], aren't you?!                                                     | |
|  |                                                                                         ▸    | |
|  +----------------------------------------------------------------------------------------------+ |
+---------------------------------------------------------------------------------------------------+
```

- **Canvas:** `1200 × 500 px` (backdrop `assets/ui/frames/npc_dialogue_backdrop.webp` fitted via `ImageOps.fit`).
- **Outer "L" polygon:** `(36,32) → (268,32) → (268,262) → (1164,262) → (1164,468) → (36,468)`.
- **Neutral outer border:** `#526280` (`3px`), inner bevel `#1F2739` (`1.5px`), horizontal seam line `#242E42` from `(42, 262)` to `(262, 262)`.
- **Text area:** `x: 72..1100`, `y: 288..444` (max 3–4 lines).
- **Pixelated `▸` arrow:** centered around `(1132, 444)` (only when `has_next=True`).

---

## 4. Pixelated Typography (Open-Source, SIL OFL)

- **Final font:** **`VT323`** (`assets/fonts/VT323-Regular.ttf`): `42 px` for dialogue body and speaker prefix (`CHARACTER: `), `48 px` for the `[???]` emblem. Crisp `[PLAYERS]` square brackets and retro Undertale/Deltarune-style legibility.

---

## 5. Discord Interaction Model (Components V2 `LayoutView` — Zero Spam, Forward-Only)

- **Single message updated *in place*:** every step edits the same message (`edit_message` with new `attachments=[discord.File(...)]`), so old lines never clutter the channel.
- **Forward-only stepping (`[NEXT ▸]`):** **never** any "Back" button.
- **Public cutscenes in `#hub` (e.g., Aria's arrival):** any registered player can press `[NEXT ▸]` to advance the shared scene (protected by a per-`guild_id` lock against simultaneous double-clicks).
- **Private conversations (`/interact`):** only the thread owner can press `[NEXT ▸]`; on the last line of the NPC reply, dialogue choices appear beneath the same frame.

---

## 6. Performance & RAM Targets (Wispbyte)

- **Cached pre-baked static plate (`@lru_cache(maxsize=2)`):** `1200×500` RGBA (`~2.4 MB` RAM), with backdrop + soft shadow + black "L" polygon + neutral border ready.
- **Fast WebP encoding:** `quality=92, method=0`.
- **Estimated target:** `~40–70 ms` per line (warm), `~25–45 KB` per file sent to Discord.

---

## 7. Dedicated Narrator Frame (`Option C2` — Approved)

Clean separation between **spoken NPC voice** ("L"-shape with `1:1` portrait) and **out-of-character narration** (`speaker == ""`).

- **Geometry (`1200 × 500 px`, same height as the NPC box → zero layout jump):**
  - Centered pure-black `#05070B` rectangle (`x: 36..1164, y: 142..358`, `1128×216 px`), **no portrait** and **no leading `*` asterisk**.
  - Neutral `#526280` border (`3px`), inner `#1F2739` bevel (`2px`), and two subtle centered horizontal micro-lines above/below (`x: 540..660`, `y: 114` and `386`).
- **Selective typography (single baseline `anchor="ls"`):**
  - **Base narration:** **`Chakra Petch Italic`** (`29 px`, `assets/fonts/ChakraPetch-Italic.ttf`, `#C4D0E3`).
  - **Exceptions in upright white `VT323` `#EEF2FF` (`42 px`):**
    1. Square-bracket tags (`[HUB]`, `[PLAYERS]`, `[GUIDE]`, `[FOREST]`, ...).
    2. Slash commands (`/help`, `/interact`, ...).
    3. System values/stats (`100%`, `0.0 HP`, `25 EXP`, ...).
    4. Real NPC names (`Aria`), player nicknames (`extra_terms`), Pets (`Ember Hound`, ...), Enemies/Bosses, and catalog Items (single-word items and zones `Hub`/`Forest`/`Cave`/`Heart`/`Sanctuary`/`Essence` matched only when capitalized to avoid false positives like `"stone floor"`).
    5. Optional manual override via inline backticks (`` `...` ``).
- **Performance:** pre-baked static plate in `@lru_cache(maxsize=2)` (`~2.4 MB` RGBA), `~45–65 ms` warm, `~35–42 KB` `.webp`.
