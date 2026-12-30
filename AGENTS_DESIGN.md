# AGENTS_DESIGN.md — Design, UI, Images & Rendering Pipeline

Operational guide for anyone (human or AI agent) working on **UI, `Pillow` cards, Discord Components V2 (`LayoutView`), fonts, icons, and visual assets** in the **`(...)`** Discord bot (`discord.py 2.7.1`, `Pillow`, **Python 3.13** on Wispbyte).

> **Guiding principle:** these rules do **not** limit creativity or the number of images (the bot can handle hundreds). They define how to integrate them without bloating Git/Wispbyte, exhausting RAM, or breaking Discord. For universal rules and the Hand-off format, see [AGENTS.md](AGENTS.md).

---

## Phase 0 — Design Orientation (Before planning)

Read the relevant documents before proposing layouts, generating assets, or writing UI code:

| Document | When to read it |
|---|---|
| `docs/ui/STYLE_BIBLE.md` | **Always:** especially **Section 0 — Manifesto & Creator Artistic Authority** (absolute minimalism, no fake-hacker text like `SYS.LOG`/`DATA`/`REG.00-149`, neutral Classes/`[LVL]`/`[PWR]`, exact semantic colors, `[]` grammar, and levels without leading zeros). |
| `docs/ui/PROFILE_CARD_SPEC.md` (or another spec in `docs/ui/`) | When implementing or modifying a specific screen (e.g. `/profile`). |
| `docs/STATUS.md` | Current status of screens and open manual tests on Discord. |

---

## Quick Risk-Level Map (Design & UI)

| Level | Main areas / files | Typical impact if done wrong |
|---|---|---|
| **🔴 Critical** | Synchronous `Pillow` / HTTP renders on the event loop, RAM spikes from concurrent 2× renders or unbounded backdrop caches (`core/ui_render.py`, `services/profile_card.py`) | Bot stalled for all servers, OOM/crash on Wispbyte. |
| **🟠 High** | Persistent Views (`custom_id`), `LayoutView` V2 (`discord.py 2.7.1`), `requirements.txt` (`Pillow`), high-frequency loops (Survivor 3.8s / Combat) | Broken buttons after restart, Discord `400` errors, failed deploy on Wispbyte/CI, `429` rate limits. |
| **🟡 Medium** | `assets/` (image and font size/format), `core/paths.py` (`*_DIR`), `ImageOps.fit`, number/long-text formatting, `try/except` in `cogs/*.py` | Git repo bloated by raw files, distorted images, ugly `.0` decimals or poorly truncated text, hidden errors. |
| **🟢 Low** | Drafts/specs in `docs/ui/`, minor visual adjustments consistent with the Style Bible, new UI tests | Minimal impact. |

---

## Phase 1 — Design, Asset & Performance Rules

### 1. Scalability for Hundreds of Images (Git & Wispbyte)
The bot is designed to support hundreds of assets: always distinguish between **what is shown on its own** and **what is composited by `Pillow`**.

- **Static images shown on their own** (enemies, bosses, zone banners, NPC/Aria expressions, buildings, live Survivor screens):
  - **Destination:** dedicated public asset repo / **GitHub Pages / CDN** via **static HTTPS URL**.
  - **Benefit:** **0 MB** on Wispbyte, **0%** CPU/RAM on the bot.
  - **Never** use Discord attachment URLs as permanent assets (they expire after ~24h).
- **Images composited locally by `Pillow` (`assets/`):**
  - Keep in the repository *only* the assets that must be blended in RAM onto dynamic cards (backdrops, Pet thumbnails, local icons).
  - **Never commit raw `2048×2048` 1–2 MB files:** always resize and convert to **`.webp`** (quality ~82–85, ~30–80 KB) at the resolution actually used:
    - `1:1` portraits/thumbnails: **`512×512`**.
    - `16:9` backdrops: max **`1600×900`**–`1920×1080` (no baked-in text or internal boxes).
    - `3:1` banners: **`1200×400`**.
- **`.ttf` fonts:** always bundled in `assets/fonts/` and loaded via `core.paths.FONTS_DIR` (`project_path(...)`) to ensure identical rendering between Windows and Wispbyte Linux.
- **Constants in `core/paths.py`:** use **`*_DIR`** suffixes for asset directories (e.g. `PET_ASSETS_DIR`, `UI_FRAMES_DIR`). **Never `*_FILE`**, which in `tests/test_catalogs.py` is reserved for the 21 JSON catalogs.

### 2. `Pillow` Engine, RAM & Event Loop
- **Zero PNGs in high-frequency loops:** live screens like Survivor (edited every 3.8s) or multi-player combat use **only** Components V2 + static URLs + Application Emojis.
- **Non-blocking rendering:** reply immediately with `await interaction.response.defer(...)`, then run rendering off the event loop with `await asyncio.wait_for(asyncio.to_thread(...), timeout=8.0)`.
- **Bound concurrency (Wispbyte RAM protection):** for heavy 2× renders (~13 MB RGBA canvas per call), consider an `asyncio.Semaphore(2)` (or `3`) around `asyncio.to_thread(...)` so 15 simultaneous commands do not exhaust container RAM.
- **Separate, bounded RAM caches:** do not mix large backdrops (~13 MB at 2× RGBA) and small thumbnails (~0.5 MB) in the same `@lru_cache`. Use a small cache for backdrops (`maxsize<=6`) and a separate one for thumbnails/icons (`maxsize<=64`). Always call `.copy()` before mutating an image retrieved from cache.
- **Safe aspect ratio:** use `ImageOps.fit(..., Image.Resampling.LANCZOS)` for portraits, avatars, and thumbnails so any future asset that is not strictly square is never stretched.
- **Live Discord PFP policy (e.g. `/profile`):**
  - Fetch via `user.display_avatar.replace(static_format="png", size=512)` with an HTTP timeout (~4s).
  - Thread-safe LRU cache keyed strictly on **`avatar.url`** (Discord changes the hash in the URL on every PFP change → zero stale avatars).
  - Composite onto an opaque `#0D111A` backing (safety for transparent PNGs) with a `[NO SIGNAL]` graphic fallback on error/timeout.
- **Typography, numbers, and output:**
  - Always format `float` numeric values (e.g. `total_atk`, `power`, `hp`, `exp`) to avoid unwanted `.0` suffixes (`12`, not `12.0`).
  - Use `fit_text(...)` for long nicknames (up to 24 chars), item names, and targets.
  - Optimize the output file size sent to Discord (compressed PNG or WebP where appropriate) for fast mobile loading.

### 3. Discord Components V2 (`discord.py 2.7.1`), Layering & Errors
- **`LayoutView` (Components V2):** can **never** be sent in the same message alongside `content=` or `embed=`.
- **Separate render errors from network errors:** in the cog, keep **only** image generation (`render_*`) inside the fallback `try/except`. Execute `await interaction.followup.send(...)` outside that `try`: if Discord fails (`404`/network), do not log a false render error or attempt a duplicate send. If the `Pillow` render actually fails, send the fallback embed and consider reporting via `dispatch_anomaly` to `#dev-anomalies`.
- **Persistent Views (`timeout=None`):** do not change or rename existing `custom_id` values without a backward-compatibility plan. Every new persistent view must be re-registered in `setup()`/`on_ready()`/`cog_load()` and documented in `docs/ARCHITECTURE.md`.
- **UI Layering:**
  - `core/ui_render.py`: design tokens, `Pillow` primitives, font/asset/avatar caches (zero imports from `models`, `services`, `cogs`).
  - `services/<card_name>.py`: data collection (filtered by `guild_id` if querying DB), image builder, and `LayoutView`.
  - `cogs/*.py`: thin command that defers, calls the service, and sends the file/view.
- **Python dependencies:** every new graphics library (e.g. `Pillow`) must be pinned in `requirements.txt` to a version compatible with Python 3.13 on Wispbyte.

---

## Phase 2 — UI Verification & Testing (Before hand-off)

1. Always run the mandatory checks listed in [AGENTS.md](AGENTS.md) (`.venv\Scripts\python.exe -m ruff check .` and `.venv\Scripts\python.exe -m pytest`, both exit code `0`).
2. Add targeted tests for every new card or UI helper:
   - Actual format and dimensions of the generated image.
   - Edge cases: `ALIVE`/`DOWN`/`DEAD` states, missing or corrupt avatar, missing Pet/item asset, long nickname (24 chars), integer/decimal values without ugly `.0` suffixes.
   - Avatar cache keyed on `avatar.url` (repeated hit + refresh on URL change + fallback on error).
   - Components V2 payload (`isinstance(view, discord.ui.LayoutView)`, `content is None`, `embed is None`).
   - `guild_id` isolation if the data collector queries shared tables such as `active_enemies`.
3. Update `docs/ui/*`, `docs/ARCHITECTURE.md`, and `docs/STATUS.md` when adding screens, fonts, or structural assets.
4. Include the **Review Hand-off** block described in [AGENTS.md](AGENTS.md) (specifying size/format of any new assets in `assets/`).
