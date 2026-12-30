"""Events recorded while a World runs a /playtest."""
import json
import logging
import time

from core.database import open_db
from core.logs import log_ignored
from core.paths import DB_FILE
from core.tasks import run_in_background

logger = logging.getLogger(__name__)

# ==============================================================================
# NON-BLOCKING ASYNC TELEMETRY BUS (ACTIVE ONLY DURING /playtest start)
# ==============================================================================

_ACTIVE_PLAYTESTS: dict[str, str] = {}  # guild_id -> session_id: each World runs its own playtest
_COMBAT_ENGAGEMENTS: dict[str, dict] = {}


def set_active_playtest_session(guild_id: str, session_id: str | None):
    if session_id:
        _ACTIVE_PLAYTESTS[str(guild_id)] = session_id
    else:
        _ACTIVE_PLAYTESTS.pop(str(guild_id), None)
    if not _ACTIVE_PLAYTESTS:
        _COMBAT_ENGAGEMENTS.clear()


def get_active_playtest_session(guild_id: str | int | None) -> str | None:
    return _ACTIVE_PLAYTESTS.get(str(guild_id))


async def sync_active_playtest_sessions_from_db():
    """Restore the open playtest session of every World into memory."""
    _ACTIVE_PLAYTESTS.clear()
    try:
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT guild_id, session_id FROM playtest_sessions WHERE is_active = 1 ORDER BY started_at") as cur:
                _ACTIVE_PLAYTESTS.update({str(row["guild_id"]): row["session_id"] for row in await cur.fetchall()})
    except Exception:
        log_ignored(logger, "sync_active_playtest_sessions_from_db")


async def _async_insert_telemetry(sessions: dict[str, str], guild_id: str | None, event_type: str, user_id: str, payload: dict, ts: float):
    try:
        async with open_db(DB_FILE) as db:
            if guild_id is None:
                # A player belongs to a single World
                async with db.execute("SELECT home_guild_id FROM players WHERE user_id = ?", (user_id,)) as cur:
                    row = await cur.fetchone()
                guild_id = row["home_guild_id"] if row else None
            session_id = sessions.get(str(guild_id))
            if not session_id:
                return
            await db.execute(
                """
                INSERT INTO telemetry_events (session_id, event_type, user_id, payload_json, timestamp)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, event_type, user_id, json.dumps(payload, ensure_ascii=False), ts),
            )
            await db.commit()
    except Exception:
        log_ignored(logger, "_async_insert_telemetry")


def record_telemetry_event(event_type: str, user_id: str = "SYSTEM", payload: dict | None = None, guild_id: str | None = None):
    """
    Record a telemetry event in background, in the playtest of the player's World. Events of no player need a `guild_id`.
    If no World started a session via `/playtest start`, returns immediately at zero cost.
    """
    if not _ACTIVE_PLAYTESTS or (guild_id is not None and str(guild_id) not in _ACTIVE_PLAYTESTS):
        return
    run_in_background(
        _async_insert_telemetry(dict(_ACTIVE_PLAYTESTS), guild_id, event_type, str(user_id or "SYSTEM"), payload or {}, time.time()),
        f"telemetry {event_type}",
    )


def record_cooldown_friction(command_name: str, user_id: str, remaining_seconds: float, extra: dict | None = None):
    """
    Record a command attempt blocked by cooldown.
    The > 10s real-friction threshold is tracked both here and in report analytics.
    """
    if not _ACTIVE_PLAYTESTS:
        return
    rem = round(float(remaining_seconds), 2)
    data = {
        "command": command_name,
        "remaining_sec": rem,
        "is_real_friction_gt_10s": rem > 10.0,
    }
    if extra:
        data.update(extra)
    record_telemetry_event("COOLDOWN_BLOCKED", user_id, data)


def track_combat_engagement(
    instance_id: str,
    mob_name: str,
    rarity: str,
    user_id: str,
    damage: float,
    attack_source: str,
    is_kill: bool = False,
    is_boss: bool = False,
    enemy_pwr: float | None = None,
    player_pwr: float | None = None,
    guild_id: str | None = None,
):
    """
    Compute Active TTK (excluding idle gaps > 45s while waiting on skill cooldowns)
    and effective Hit Count required to defeat an enemy.
    """
    if not _ACTIVE_PLAYTESTS or (guild_id is not None and str(guild_id) not in _ACTIVE_PLAYTESTS):
        return

    now = time.time()
    key = str(instance_id or mob_name)
    eng = _COMBAT_ENGAGEMENTS.get(key)
    if not eng:
        eng = {
            "first_hit_ts": now,
            "last_hit_ts": now,
            "active_ttk_sec": 0.0,
            "hits_count": 0,
            "mob_name": mob_name,
            "rarity": rarity,
            "is_boss": bool(is_boss),
        }
        _COMBAT_ENGAGEMENTS[key] = eng
    else:
        gap = now - eng["last_hit_ts"]
        # Exclude stall windows > 45 seconds (strategic cooldown waiting)
        if 0.0 < gap <= 45.0:
            eng["active_ttk_sec"] += gap
        eng["last_hit_ts"] = now

    if enemy_pwr is not None:
        eng["enemy_pwr"] = round(float(enemy_pwr), 1)

    eng["hits_count"] += 1

    hit_payload = {
        "instance_id": key,
        "mob_name": mob_name,
        "rarity": rarity,
        "is_boss": bool(is_boss),
        "attack_source": attack_source,
        "damage": round(float(damage), 2),
        "hit_number": eng["hits_count"],
    }
    if enemy_pwr is not None:
        hit_payload["enemy_pwr"] = round(float(enemy_pwr), 1)
    if player_pwr is not None:
        hit_payload["player_pwr"] = round(float(player_pwr), 1)

    record_telemetry_event(
        "COMBAT_HIT" if attack_source == "AUTO_ATTACK" else "SKILL_USE",
        user_id,
        hit_payload,
        guild_id=guild_id,
    )

    if is_kill:
        active_ttk = round(max(1.5, eng["active_ttk_sec"]), 2)
        total_hits = eng["hits_count"]
        kill_enemy_pwr = eng.get("enemy_pwr")
        if kill_enemy_pwr is None and enemy_pwr is not None:
            kill_enemy_pwr = round(float(enemy_pwr), 1)
        _COMBAT_ENGAGEMENTS.pop(key, None)
        kill_payload = {
            "instance_id": key,
            "mob_name": mob_name,
            "rarity": rarity,
            "is_boss": bool(is_boss),
            "active_ttk_sec": active_ttk,
            "hits_to_kill": total_hits,
            "final_blow_source": attack_source,
        }
        if kill_enemy_pwr is not None:
            kill_payload["enemy_pwr"] = kill_enemy_pwr
        if player_pwr is not None:
            kill_payload["player_pwr"] = round(float(player_pwr), 1)
        record_telemetry_event(
            "MOB_KILLED",
            user_id,
            kill_payload,
            guild_id=guild_id,
        )
