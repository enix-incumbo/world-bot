# AGENTS.md — Entry Point & Agent Router

Quick guide for anyone (human or AI agent) planning, modifying, or delivering work on the **`(...)`** Discord bot (`discord.py 2.7.1`, `aiosqlite` in WAL mode, **Python 3.13** on Wispbyte).

> **Guiding principle:** these rules do **not** forbid working on any module. They define the pipeline and guardrails for making changes safely without introducing deadlocks, data loss, multi-server regressions, mis-scaled images, or post-restart breakage on Discord.

---

## Which guide should you follow? (Read before planning)

| Task type | Required document |
|---|---|
| **Design, UI, images, assets, fonts, `Pillow` cards, Components V2 (`LayoutView`)** | [AGENTS_DESIGN.md](AGENTS_DESIGN.md) |
| **Backend, gameplay, cogs/services/models/core, SQLite, locks, loops, multi-server, JSON** | [AGENTS_BACKEND.md](AGENTS_BACKEND.md) |
| **Cross-cutting tasks** *(e.g. a new UI card connected to cogs, DB, or commands)* | **Both** |

---

## Universal Rules (Apply to everyone)

- **Target runtime:** the bot is **not** launched locally against Discord; it runs only on **Wispbyte (Linux, Python 3.13)**. Local validation happens offline via `ruff` and `pytest` (temporary DB, zero network connections).
- **Layering:** always respect the one-way import direction `cogs/` → `services/` → `models/` → `core/` (**never** `cogs` → `cogs`).
- **Paths & catalogs:** resolve every file and asset via `core.paths.project_path(...)`. Do not leave temporary or debug `*.json` files in the root or in `data/` (`tests/test_catalogs.py` scans all of them). In `core/paths.py`, use `*_FILE` **only** for JSON catalogs and `*_DIR` for directories/assets.
- **Required local verification before hand-off:** use `.venv\Scripts\python.exe` as the first choice (`py` only if `.venv` does not exist, to avoid using a global Python different from the virtualenv):
  ```powershell
  .venv\Scripts\python.exe -m ruff check .
  .venv\Scripts\python.exe -m pytest
  ```
  Both must exit with code `0`. **Do not** delete or weaken existing tests.
- **Automatic deploy to Wispbyte (`main`):** every `git push` to `main` automatically triggers `git pull`, `pip install -U --prefix .local -r requirements.txt`, and an **immediate bot restart** on Wispbyte (preserving `.env` and `database.db`). Push to `main` **only** when checks (`ruff` + `pytest`) are green and the change is ready; use a separate branch for WIP work.

---

## Reviewer Hand-off

At the end of every change to code, data, assets, or configuration (not for simple questions or analyses), include this block in your summary to facilitate review by the **Code & Architecture Gatekeeper**:

```markdown
### Review Hand-off
- **Goal & files touched:** <brief list>
- **Risk level:** <🔴 / 🟠 / 🟡 / 🟢>
- **Invariants involved:** <none | locks / transactions / init_db / custom_id / loops / multi-server / JSON / requirements / UI V2 / assets & RAM>
- **Verification results:** `ruff check .` (<pass/fail>) • `pytest` (<N passed>)
- **Wispbyte / Discord notes:** <new dependencies, DB migrations, size/format of new assets, button backward compatibility, recommended manual checks>
```
