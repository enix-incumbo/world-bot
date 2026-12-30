"""Survivor stages cleared together by a World, and the permanent bonuses they unlock."""
import logging

from core.config import load_json
from core.database import open_db
from core.logs import log_ignored
from core.paths import DB_FILE, PET_STAGES_FILE

logger = logging.getLogger(__name__)


async def ensure_world_stages_initialized(guild_id: str):
    """Ensure all stages defined in pet_stages.json exist in world_purifications for this World."""
    if not guild_id:
        return
    stages_db = load_json(PET_STAGES_FILE)
    if not stages_db:
        return

    async with open_db(DB_FILE) as db:
        for stage_id, s_data in stages_db.items():
            default_unl = 1 if s_data.get("unlocked_by_default", False) else 0
            await db.execute(
                """
                INSERT OR IGNORE INTO world_purifications (guild_id, stage_id, clears_count, is_unlocked)
                VALUES (?, ?, 0, ?)
                """,
                (str(guild_id), stage_id, default_unl),
            )
            if default_unl:
                await db.execute(
                    "UPDATE world_purifications SET is_unlocked = 1 WHERE guild_id = ? AND stage_id = ?",
                    (str(guild_id), stage_id),
                )
        await db.commit()


async def build_purification_block(guild_id: str) -> tuple[str, list[tuple[str, dict, int, int, bool]]]:
    """
    Build the text block for the World Purification Registry
    and return stage details: (stage_id, stage_data, clears, req_clears, is_unlocked).
    """
    await ensure_world_stages_initialized(guild_id)
    stages_db = load_json(PET_STAGES_FILE)
    if not stages_db:
        return "No stages configured.", []

    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT stage_id, clears_count, is_unlocked FROM world_purifications WHERE guild_id = ?",
            (str(guild_id),),
        ) as cur:
            rows = await cur.fetchall()

    db_map = {r["stage_id"]: (int(r["clears_count"] or 0), bool(r["is_unlocked"])) for r in rows}

    ordered_stages = sorted(stages_db.items(), key=lambda x: x[1].get("stage_number", 99))
    stage_tuples = []
    focus_stage = None

    for s_id, s_data in ordered_stages:
        clears, is_unl = db_map.get(s_id, (0, bool(s_data.get("unlocked_by_default", False))))
        req = int(s_data.get("purification", {}).get("required_clears", 10))
        stage_tuples.append((s_id, s_data, clears, req, is_unl))
        if is_unl and clears < req and focus_stage is None:
            focus_stage = (s_id, s_data, clears, req)

    if focus_stage is None and stage_tuples:
        last_s = stage_tuples[-1]
        focus_stage = (last_s[0], last_s[1], last_s[2], last_s[3])

    s_id, s_data, clears, req = focus_stage
    s_num = s_data.get("stage_number", 1)
    s_name = s_data.get("name", s_id)
    ratio = max(0.0, min(1.0, clears / max(1, req)))
    filled = int(round(ratio * 10))
    bar = "█" * filled + "░" * (10 - filled)
    rewards = s_data.get("purification", {}).get("reward_descriptions", [])
    rewards_str = "\n".join(f"  • {r}" for r in rewards) if rewards else "  • No additional bonuses."

    box = (
        "```text\n"
        "╔═══════════════════════════════════════════════════════════════════╗\n"
        f"  🌍 WORLD PURIFICATION REGISTRY // STAGE {s_num}: {s_name}\n"
        f"  Server Collective Progress: [{bar}] {clears} / {req} Collective Clears\n"
        "  \n"
        "  PERMANENT GLOBAL UNLOCKS ON COMPLETION:\n"
        f"{rewards_str}\n"
        "╚═══════════════════════════════════════════════════════════════════╝\n"
        "```"
    )
    return box, stage_tuples


async def get_world_purification_bonuses(guild_id: str | None, db_file: str = DB_FILE) -> dict:
    """
    Dynamically compute all cumulative global World bonuses unlocked through
    Stage Purification (cross-referencing pet_stages.json and world_purifications).
    """
    totals = {
        "gather_cooldown_reduction_sec": 0,
        "search_cooldown_reduction_sec": 0,
        "explore_cooldown_reduction_sec": 0,
        "essence_drop_multiplier_bonus": 0.0,
        "exp_drop_multiplier_bonus": 0.0,
        "search_chance_flat_bonus": 0,
        "gather_extra_amount_chance": 0,
    }
    if not guild_id:
        return totals

    stages_db = load_json(PET_STAGES_FILE)
    if not stages_db:
        return totals

    try:
        async with open_db(db_file) as db:
            async with db.execute(
                "SELECT stage_id, clears_count FROM world_purifications WHERE guild_id = ?",
                (str(guild_id),),
            ) as cur:
                rows = await cur.fetchall()

        clears_map = {r["stage_id"]: int(r["clears_count"] or 0) for r in rows}
        for stage_id, s_data in stages_db.items():
            purif = s_data.get("purification", {})
            req_clears = int(purif.get("required_clears", 10))
            if clears_map.get(stage_id, 0) >= req_clears:
                bonuses = purif.get("bonuses", {})
                for key, val in bonuses.items():
                    if isinstance(val, (int, float)):
                        totals[key] = totals.get(key, 0) + val
    except Exception:
        log_ignored(logger, "get_world_purification_bonuses")

    return totals
