"""[PLAYERAGENCY] base engine & [STRUGGLE] (Burning Stimulation) mechanics.

All mutations on a Player instance assume the caller already holds `player_<user_id>` lock
(except the high-level menu actions at the bottom, which acquire it themselves).
Discord role helpers and awakening climax MUST be called outside player locks and transactions.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Literal

import discord

from core.config import get_config, load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, ITEMS_FILE
from core.telemetry import record_telemetry_event
from models.enemy import Enemy
from models.player import Player

logger = logging.getLogger(__name__)

AGENCY_ROLE_NAME = "[PLAYERAGENCY]"
VALID_STATS = ("ATK", "DEF", "HP")
RESPEC_HP_PER_POINT = 30  # 1 ATK <-> 1 DEF <-> 30 HP (3 PWR each)

_MAX_TRACKER_KEYS = 2048
_ENEMY_RECHARGE_TRACKER: OrderedDict[tuple[str, str], float] = OrderedDict()

# Bridge discord.py's async Gateway cache lag after Guild.create_role() (REST returns Role before GUILD_ROLE_CREATE)
_RECENT_ROLE_TTL_SEC = 15.0
_RECENT_AGENCY_ROLES: dict[str, tuple[int, float, object]] = {}


def _get_recent_agency_role(
    guild: discord.Guild,
    guild_id_str: str,
    expected_role_id: str | None = None,
):
    now = time.monotonic()
    for stale_gid in [k for k, (_, ts, _) in _RECENT_AGENCY_ROLES.items() if now - ts > _RECENT_ROLE_TTL_SEC]:
        _RECENT_AGENCY_ROLES.pop(stale_gid, None)
    entry = _RECENT_AGENCY_ROLES.get(guild_id_str)
    if entry is None:
        return None
    cached_guild_obj_id, ts, cached_role = entry
    if cached_guild_obj_id != id(guild) or now - ts > _RECENT_ROLE_TTL_SEC:
        return None
    if expected_role_id and str(getattr(cached_role, "id", "")) != expected_role_id:
        return None
    return cached_role


async def _fetch_agency_role_from_api(guild: discord.Guild, stored_role_id: str | None = None):
    fetch_roles = getattr(guild, "fetch_roles", None)
    if not callable(fetch_roles):
        return None
    try:
        api_roles = await fetch_roles()
    except (discord.Forbidden, discord.HTTPException):
        log_ignored(logger, "agency_role.fetch_roles")
        return None
    if stored_role_id:
        for role in api_roles or ():
            if str(getattr(role, "id", "")) == stored_role_id:
                return role
    for role in api_roles or ():
        if getattr(role, "name", None) == AGENCY_ROLE_NAME:
            return role
    return None


def clear_enemy_recharge_tracker(instance_id: str) -> None:
    """Drop all per-player recharge budget entries for a defeated or cleared enemy instance."""
    target = str(instance_id)
    for key in [k for k in _ENEMY_RECHARGE_TRACKER if k[0] == target]:
        _ENEMY_RECHARGE_TRACKER.pop(key, None)


# ==============================================================================
# STATE MUTATORS (CALL ONLY UNDER player_<user_id> LOCK)
# ==============================================================================


def awaken_player_agency_state(player: Player, trigger: str = "level_2") -> bool:
    """Unlock base [PLAYERAGENCY] and ignite initial [STRUGGLE] spark.

    Returns True only when transitioning from locked to unlocked.
    """
    if player.agency_unlocked:
        return False

    cfg = get_config()
    base_cap = float(cfg.get("struggle_base_cap", 15.0))
    initial_pct = float(cfg.get("struggle_unlock_initial_pct", 0.60))

    player.agency_unlocked = 1
    player.agency_key = "BASE"
    player.agency_mode = "AUTO"
    player.struggle_current = round(base_cap * initial_pct, 1)
    player.agency_temp_focus = None

    record_telemetry_event(
        "AGENCY_AWAKENED",
        player.user_id,
        {"level": int(player.level), "agency_key": "BASE", "trigger": str(trigger)},
        guild_id=player.home_guild_id,
    )
    return True


def confiscate_player_agency_state(player: Player) -> bool:
    """Confiscate [PLAYERAGENCY] on [GIVE UP] ([DEAD]).

    Returns True if the player previously held an unlocked agency.
    """
    if not player.agency_unlocked:
        return False

    agency_key = str(player.agency_key or "BASE")
    player.agency_unlocked = 0
    player.agency_mode = "AUTO"
    player.struggle_current = 0.0
    player.agency_temp_focus = None

    record_telemetry_event(
        "AGENCY_CONFISCATED",
        player.user_id,
        {"agency_key": agency_key},
        guild_id=player.home_guild_id,
    )
    return True


# ==============================================================================
# DISCORD ROLE & AWAKENING CLIMAX HELPERS (OUTSIDE LOCKS & TRANSACTIONS!)
# ==============================================================================


async def _resolve_guild_member(guild: discord.Guild, user_id: str):
    try:
        uid_int = int(user_id)
    except (TypeError, ValueError):
        return None

    member = None
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        member = get_member(uid_int)
    if member is None:
        fetch_member = getattr(guild, "fetch_member", None)
        if callable(fetch_member):
            try:
                member = await fetch_member(uid_int)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
    return member


def _find_role_by_name(guild: discord.Guild, role_name: str):
    for role in getattr(guild, "roles", ()) or ():
        if getattr(role, "name", None) == role_name:
            return role
    return None


async def ensure_and_assign_agency_role(guild: discord.Guild | None, user_id: str) -> None:
    """Ensure [PLAYERAGENCY] role exists in this guild and assign it silently to the member."""
    if guild is None:
        return
    get_role = getattr(guild, "get_role", None)
    create_role = getattr(guild, "create_role", None)
    roles = getattr(guild, "roles", None)
    if not (callable(get_role) or callable(create_role) or roles is not None):
        return

    guild_id_str = str(getattr(guild, "id", ""))
    role = None
    async with get_entity_lock(f"agency_role_{guild_id_str or 'unknown'}"):
        stored_role_id: str | None = None
        if guild_id_str:
            try:
                async with open_db(DB_FILE) as db:
                    async with db.execute(
                        "SELECT agency_role_id FROM worlds WHERE guild_id = ?",
                        (guild_id_str,),
                    ) as cur:
                        row = await cur.fetchone()
                        if row and row["agency_role_id"]:
                            stored_role_id = str(row["agency_role_id"])
            except Exception:
                log_ignored(logger, "ensure_and_assign_agency_role.read_db")

        if stored_role_id and callable(get_role):
            try:
                role = get_role(int(stored_role_id))
            except (TypeError, ValueError):
                role = None
            if role is not None and guild_id_str:
                _RECENT_AGENCY_ROLES.pop(guild_id_str, None)

        if role is None and stored_role_id and guild_id_str:
            role = _get_recent_agency_role(guild, guild_id_str, stored_role_id)

        if role is None:
            role = _find_role_by_name(guild, AGENCY_ROLE_NAME)

        if role is None:
            role = await _fetch_agency_role_from_api(guild, stored_role_id)

        if role is None and callable(create_role):
            try:
                role = await create_role(name=AGENCY_ROLE_NAME, reason="[PLAYERAGENCY] awakened")
            except (discord.Forbidden, discord.HTTPException):
                log_ignored(logger, "ensure_and_assign_agency_role.create_role")
                return
            if role is not None and guild_id_str:
                _RECENT_AGENCY_ROLES[guild_id_str] = (id(guild), time.monotonic(), role)

        if role is None:
            return

        resolved_role_id = str(getattr(role, "id", ""))
        if guild_id_str and resolved_role_id and resolved_role_id != stored_role_id:
            try:
                async with open_db(DB_FILE) as db:
                    await db.execute(
                        "UPDATE worlds SET agency_role_id = ? WHERE guild_id = ?",
                        (resolved_role_id, guild_id_str),
                    )
                    await db.commit()
            except Exception:
                log_ignored(logger, "ensure_and_assign_agency_role.update_db")

    member = await _resolve_guild_member(guild, user_id)
    if member is None:
        return
    add_roles = getattr(member, "add_roles", None)
    if not callable(add_roles):
        return
    member_roles = getattr(member, "roles", None)
    if member_roles and role in member_roles:
        return

    try:
        await add_roles(role, reason="[PLAYERAGENCY] awakened")
    except discord.NotFound:
        if guild_id_str:
            _RECENT_AGENCY_ROLES.pop(guild_id_str, None)
        log_ignored(logger, "ensure_and_assign_agency_role.add_roles_not_found")
    except (discord.Forbidden, discord.HTTPException):
        log_ignored(logger, "ensure_and_assign_agency_role.add_roles")


async def revoke_agency_role(guild: discord.Guild | None, user_id: str) -> None:
    """Remove the [PLAYERAGENCY] role from a member on confiscation."""
    if guild is None:
        return
    get_role = getattr(guild, "get_role", None)
    roles = getattr(guild, "roles", None)
    if not (callable(get_role) or roles is not None):
        return

    guild_id_str = str(getattr(guild, "id", ""))
    stored_role_id: str | None = None
    if guild_id_str:
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT agency_role_id FROM worlds WHERE guild_id = ?",
                    (guild_id_str,),
                ) as cur:
                    row = await cur.fetchone()
                    if row and row["agency_role_id"]:
                        stored_role_id = str(row["agency_role_id"])
        except Exception:
            log_ignored(logger, "revoke_agency_role.read_db")

    role = None
    if stored_role_id and callable(get_role):
        try:
            role = get_role(int(stored_role_id))
        except (TypeError, ValueError):
            role = None
        if role is not None and guild_id_str:
            _RECENT_AGENCY_ROLES.pop(guild_id_str, None)

    if role is None and stored_role_id and guild_id_str:
        role = _get_recent_agency_role(guild, guild_id_str, stored_role_id)

    if role is None:
        role = _find_role_by_name(guild, AGENCY_ROLE_NAME)

    if role is None:
        role = await _fetch_agency_role_from_api(guild, stored_role_id)

    if role is None:
        return

    member = await _resolve_guild_member(guild, user_id)
    if member is None:
        return
    remove_roles = getattr(member, "remove_roles", None)
    if not callable(remove_roles):
        return
    member_roles = getattr(member, "roles", None)
    if member_roles is not None and role not in member_roles:
        return

    try:
        await remove_roles(role, reason="[PLAYERAGENCY] confiscated on [GIVE UP]")
    except discord.NotFound:
        if guild_id_str:
            _RECENT_AGENCY_ROLES.pop(guild_id_str, None)
        log_ignored(logger, "revoke_agency_role.remove_roles_not_found")
    except (discord.Forbidden, discord.HTTPException):
        log_ignored(logger, "revoke_agency_role.remove_roles")


async def trigger_awakening_climax(
    sendable,
    trigger: Literal["level_2", "forced_down"],
    nickname: str,
    *,
    ephemeral: bool = True,
) -> None:
    """Lazy-call Worker 3's Narrator C2 awakening card without creating import/merge coupling."""
    try:
        from services.agency_ui import send_awakening_climax
    except ImportError:
        return
    try:
        await send_awakening_climax(sendable, trigger, nickname, ephemeral=ephemeral)
    except Exception:
        log_ignored(logger, "trigger_awakening_climax")


# ==============================================================================
# COOLDOWN COST & BURNING HELPERS
# ==============================================================================


def compute_cooldown_cost(remaining_sec: float, weight_mult: float = 1.0) -> float:
    """Compute internal [STRUGGLE] cost to bypass a remaining cooldown duration."""
    if remaining_sec <= 0.0:
        return 0.0
    cfg = get_config()
    cost_min = float(cfg.get("struggle_cd_cost_min", 6.0))
    cost_per_min = float(cfg.get("struggle_cd_cost_per_min", 0.75))
    return round(
        max(cost_min, (float(remaining_sec) / 60.0) * cost_per_min) * max(0.1, float(weight_mult)),
        1,
    )


def can_burn_cooldown(player: Player, remaining_sec: float, weight_mult: float = 1.0) -> bool:
    """Read-only check: can this player afford to burn the remaining cooldown?"""
    if not player.agency_unlocked:
        return False
    if remaining_sec <= 0.0:
        return True
    cost = compute_cooldown_cost(remaining_sec, weight_mult)
    return float(player.struggle_current) + 1e-9 >= cost


def burn_struggle(player: Player, cost: float, reason: str) -> bool:
    """Atomically deduct [STRUGGLE] from an unlocked player (caller holds player lock)."""
    if not player.agency_unlocked:
        return False
    cost_val = float(cost)
    if cost_val <= 0.0:
        return False
    current = float(player.struggle_current)
    if current + 1e-9 < cost_val:
        return False

    player.struggle_current = round(max(0.0, current - cost_val), 2)
    player.struggle_burned_total = round(float(player.struggle_burned_total) + cost_val, 2)

    record_telemetry_event(
        "STRUGGLE_BURNED",
        player.user_id,
        {
            "reason": reason,
            "cost": round(cost_val, 2),
            "remaining": player.struggle_current,
            "burned_total": player.struggle_burned_total,
            "cap": player.get_struggle_cap(),
        },
        guild_id=player.home_guild_id,
    )
    return True


def try_burn_cooldown(
    player: Player,
    remaining_sec: float,
    reason: str,
    weight_mult: float = 1.0,
) -> bool:
    """Attempt to burn a remaining cooldown immediately (caller holds player lock)."""
    if not player.agency_unlocked or remaining_sec <= 0.0:
        return False
    return burn_struggle(player, compute_cooldown_cost(remaining_sec, weight_mult), reason)


def try_burn_auto_attack_limit(player: Player) -> bool:
    """Attempt to burn past an enemy's max_auto_attacks cap (caller holds player lock)."""
    cost = float(get_config().get("struggle_auto_attack_cost", 4.0))
    return burn_struggle(player, cost, "auto_attack_limit")


# ==============================================================================
# COMBAT OFFENSE & DEFENSE (CALL UNDER player_<user_id> LOCK)
# ==============================================================================


def _consume_focus_charge(player: Player, expected_stat: str) -> bool:
    focus = player.agency_temp_focus
    if not isinstance(focus, dict):
        return False
    if str(focus.get("stat", "")).upper() != expected_stat:
        return False
    try:
        charges = int(focus.get("charges", 0))
    except (TypeError, ValueError):
        player.agency_temp_focus = None
        return False
    if charges <= 0:
        player.agency_temp_focus = None
        return False

    new_charges = charges - 1
    player.agency_temp_focus = {"stat": expected_stat, "charges": new_charges} if new_charges > 0 else None
    return True


def apply_combat_offense(
    player: Player,
    raw_damage: float,
    *,
    allow_auto_flare: bool = True,
) -> tuple[float, bool, float]:
    """Apply active Focus (ATK/HP Vital Surge) or AUTO offensive flare.

    Returns (new_raw_damage, triggered, hp_healed).
    """
    dmg = float(raw_damage)
    if not player.agency_unlocked or not player.is_alive:
        return dmg, False, 0.0

    cfg = get_config()
    if _consume_focus_charge(player, "ATK"):
        mult = float(cfg.get("struggle_manual_focus_atk_mult", 1.35))
        return round(dmg * mult, 2), True, 0.0

    if _consume_focus_charge(player, "HP"):
        heal_pct = float(cfg.get("struggle_manual_focus_hp_heal_pct", 0.10))
        heal_amt = round(max(0.1, float(player.hp_max) * heal_pct), 1)
        hp_before = float(player.hp_current)
        player.heal(heal_amt)
        healed = round(max(0.0, float(player.hp_current) - hp_before), 1)
        return dmg, True, healed

    if allow_auto_flare and str(player.agency_mode or "AUTO").upper() == "AUTO":
        cost = float(cfg.get("struggle_auto_flare_atk_cost", 3.0))
        if burn_struggle(player, cost, "auto_flare_atk"):
            mult = float(cfg.get("struggle_auto_flare_atk_mult", 1.25))
            return round(dmg * mult, 2), True, 0.0

    return dmg, False, 0.0


def apply_combat_defense(
    player: Player,
    raw_damage: float,
    base_def: float,
) -> tuple[float, bool]:
    """Apply active DEF Focus or AUTO defensive flare (only on significant/lethal hits).

    Returns (new_raw_damage, triggered).
    """
    dmg = float(raw_damage)
    if not player.agency_unlocked or not player.is_alive:
        return dmg, False

    cfg = get_config()
    if _consume_focus_charge(player, "DEF"):
        red = float(cfg.get("struggle_manual_focus_def_reduction", 0.35))
        return round(max(0.0, dmg * (1.0 - red)), 2), True

    if str(player.agency_mode or "AUTO").upper() == "AUTO":
        max_def = float(cfg.get("max_player_def_mitigation_pct", 75.0))
        eff_def = min(float(base_def), max_def)
        est_dmg = max(0.1, round(dmg * max(0.0, (100.0 - eff_def) / 100.0), 1))
        min_hp_pct = float(cfg.get("struggle_auto_flare_def_min_hp_pct", 0.15))
        is_significant = est_dmg >= float(player.hp_max) * min_hp_pct or est_dmg >= float(player.hp_current)
        if is_significant:
            cost = float(cfg.get("struggle_auto_flare_def_cost", 3.0))
            if burn_struggle(player, cost, "auto_flare_def"):
                red = float(cfg.get("struggle_auto_flare_def_reduction", 0.25))
                return round(max(0.0, dmg * (1.0 - red)), 2), True

    return dmg, False


# ==============================================================================
# RECHARGE SOURCES (CALL UNDER player_<user_id> LOCK)
# ==============================================================================


def recharge_from_combat(
    player: Player,
    enemy: Enemy,
    damage_dealt: float,
    items_db: dict | None = None,
    *,
    is_kill: bool = False,
) -> float:
    """Recharge [STRUGGLE] from meaningful combat, capped per (enemy.instance_id, player.user_id)."""
    if not player.agency_unlocked or (damage_dealt <= 0.0 and not is_kill):
        return 0.0

    cfg = get_config()
    min_ratio = float(cfg.get("struggle_pwr_min_ratio", 0.75))
    player_pwr = max(1.0, float(player.get_power(items_db)))
    enemy_pwr = float(enemy.get_power())
    ratio = enemy_pwr / player_pwr
    if ratio < min_ratio:
        record_telemetry_event(
            "STRUGGLE_RECHARGE_SKIPPED",
            player.user_id,
            {
                "source": "combat",
                "reason": "weak_mob",
                "enemy_pwr": round(enemy_pwr, 1),
                "player_pwr": round(player_pwr, 1),
                "pwr_ratio": round(ratio, 3),
                "mob_name": enemy.nickname,
                "instance_id": str(enemy.instance_id),
            },
            guild_id=player.home_guild_id,
        )
        return 0.0

    max_per_enemy = float(cfg.get("struggle_combat_max_gain_per_enemy", 8.0))
    tracker_key = (str(enemy.instance_id), str(player.user_id))
    already_gained = float(_ENEMY_RECHARGE_TRACKER.get(tracker_key, 0.0))
    remaining_budget = max(0.0, max_per_enemy - already_gained)
    if remaining_budget <= 1e-9:
        record_telemetry_event(
            "STRUGGLE_RECHARGE_SKIPPED",
            player.user_id,
            {
                "source": "combat",
                "reason": "enemy_budget_exhausted",
                "enemy_pwr": round(enemy_pwr, 1),
                "player_pwr": round(player_pwr, 1),
                "pwr_ratio": round(ratio, 3),
                "mob_name": enemy.nickname,
                "instance_id": str(enemy.instance_id),
            },
            guild_id=player.home_guild_id,
        )
        return 0.0

    base_gain = float(cfg.get("struggle_combat_base_gain", 2.0))
    kill_bonus = float(cfg.get("struggle_combat_kill_bonus", 1.5))
    dmg_share = min(1.0, max(0.0, float(damage_dealt)) / max(1.0, float(enemy.hp_max)))
    pwr_mult = min(2.5, ratio)
    raw_gain = (base_gain * dmg_share * pwr_mult) + (kill_bonus * min(1.5, pwr_mult) if is_kill else 0.0)
    allowed_gain = round(min(raw_gain, remaining_budget), 2)
    if allowed_gain <= 0.0:
        return 0.0

    _ENEMY_RECHARGE_TRACKER[tracker_key] = round(already_gained + allowed_gain, 2)
    _ENEMY_RECHARGE_TRACKER.move_to_end(tracker_key)
    while len(_ENEMY_RECHARGE_TRACKER) > _MAX_TRACKER_KEYS:
        _ENEMY_RECHARGE_TRACKER.popitem(last=False)

    cap = player.get_struggle_cap(cfg)
    before = float(player.struggle_current)
    player.struggle_current = round(min(cap, before + allowed_gain), 2)
    added = round(player.struggle_current - before, 2)
    if added > 0.0:
        record_telemetry_event(
            "STRUGGLE_RECHARGED",
            player.user_id,
            {
                "source": "combat",
                "amount": added,
                "current": player.struggle_current,
                "cap": cap,
                "enemy_pwr": round(enemy_pwr, 1),
                "player_pwr": round(player_pwr, 1),
                "pwr_ratio": round(ratio, 3),
                "mob_name": enemy.nickname,
                "instance_id": str(enemy.instance_id),
                "is_kill": bool(is_kill),
            },
            guild_id=player.home_guild_id,
        )
    else:
        record_telemetry_event(
            "STRUGGLE_RECHARGE_SKIPPED",
            player.user_id,
            {
                "source": "combat",
                "reason": "at_cap",
                "current": player.struggle_current,
                "cap": cap,
                "enemy_pwr": round(enemy_pwr, 1),
                "player_pwr": round(player_pwr, 1),
                "pwr_ratio": round(ratio, 3),
                "mob_name": enemy.nickname,
                "instance_id": str(enemy.instance_id),
            },
            guild_id=player.home_guild_id,
        )
    return added


def recharge_from_down_rise(player: Player) -> float:
    """Recharge [STRUGGLE] when rising from [DOWN], only if peak HP reached >= threshold since last down."""
    if not player.agency_unlocked:
        return 0.0

    cfg = get_config()
    min_hp_pct = float(cfg.get("struggle_down_min_hp_pct", 0.40))
    recharge_pct = float(cfg.get("struggle_down_recharge_pct", 0.55))

    peak_hp = float(player.peak_hp_pct_since_down)
    added = 0.0
    if peak_hp >= min_hp_pct:
        cap = player.get_struggle_cap(cfg)
        before = float(player.struggle_current)
        player.struggle_current = round(min(cap, before + round(cap * recharge_pct, 2)), 2)
        added = round(player.struggle_current - before, 2)
        if added > 0.0:
            record_telemetry_event(
                "STRUGGLE_RECHARGED",
                player.user_id,
                {
                    "source": "down_rise",
                    "amount": added,
                    "current": player.struggle_current,
                    "cap": cap,
                    "peak_hp_pct": round(peak_hp, 4),
                },
                guild_id=player.home_guild_id,
            )
        else:
            record_telemetry_event(
                "STRUGGLE_RECHARGE_SKIPPED",
                player.user_id,
                {
                    "source": "down_rise",
                    "reason": "at_cap",
                    "current": player.struggle_current,
                    "cap": cap,
                    "peak_hp_pct": round(peak_hp, 4),
                },
                guild_id=player.home_guild_id,
            )
    else:
        record_telemetry_event(
            "STRUGGLE_RECHARGE_SKIPPED",
            player.user_id,
            {
                "source": "down_rise",
                "reason": "down_below_40pct",
                "peak_hp_pct": round(peak_hp, 4),
                "min_hp_pct": min_hp_pct,
            },
            guild_id=player.home_guild_id,
        )

    player.peak_hp_pct_since_down = 0.0
    return added


# ==============================================================================
# CONTRATTO A — UI READ STATE & ATOMIC MENU ACTIONS
# ==============================================================================


def _get_respec_sources(player: Player) -> tuple[str, ...]:
    sources: list[str] = []
    if int(player.bonus_atk) >= 1:
        sources.append("ATK")
    if int(player.bonus_def) >= 1:
        sources.append("DEF")
    if int(player.bonus_hp) >= RESPEC_HP_PER_POINT and float(player.hp_max) - RESPEC_HP_PER_POINT >= 10.0:
        sources.append("HP")
    return tuple(sources)


def get_agency_view_state(player: Player) -> dict:
    """Read-only normalized snapshot for the [PLAYERAGENCY] UI (zero numbers exposed to text)."""
    cfg = get_config()
    unlocked = bool(player.agency_unlocked)
    base_cap = float(cfg.get("struggle_base_cap", 15.0))
    max_cap = float(cfg.get("struggle_max_cap", 100.0))
    cap = player.get_struggle_cap(cfg)
    current = float(player.struggle_current)

    fill_ratio = max(0.0, min(1.0, current / max(1e-9, cap))) if unlocked else 0.0
    if max_cap > base_cap:
        cap_tier_ratio = max(0.0, min(1.0, (cap - base_cap) / (max_cap - base_cap))) if unlocked else 0.0
    else:
        cap_tier_ratio = 1.0 if unlocked else 0.0

    focus = player.agency_temp_focus if isinstance(player.agency_temp_focus, dict) else None
    active_focus: str | None = None
    active_focus_charges = 0
    if focus:
        stat_val = str(focus.get("stat", "")).upper()
        try:
            charges_val = int(focus.get("charges", 0))
        except (TypeError, ValueError):
            charges_val = 0
        if stat_val in VALID_STATS and charges_val > 0:
            active_focus = stat_val
            active_focus_charges = charges_val

    focus_cost = float(cfg.get("struggle_manual_focus_cost", 8.0))
    perm_cost = float(cfg.get("struggle_perm_boost_cost", 25.0))
    respec_cost = float(cfg.get("struggle_respec_cost", 15.0))
    respec_sources = _get_respec_sources(player)

    items_db = load_json(ITEMS_FILE)
    return {
        "unlocked": unlocked,
        "agency_key": str(player.agency_key or "BASE"),
        "mode": str(player.agency_mode or "AUTO"),
        "fill_ratio": round(fill_ratio, 4),
        "cap_tier_ratio": round(cap_tier_ratio, 4),
        "active_focus": active_focus,
        "active_focus_charges": active_focus_charges,
        "can_focus": bool(unlocked and current + 1e-9 >= focus_cost),
        "can_perm_boost": bool(unlocked and current + 1e-9 >= perm_cost),
        "can_respec": bool(unlocked and current + 1e-9 >= respec_cost and respec_sources),
        "respec_sources": respec_sources,
        "stats": {
            "atk": float(player.get_total_atk(items_db)),
            "def": int(player.get_total_def(items_db)),
            "hp_max": float(player.hp_max),
            "power": float(player.get_power(items_db)),
        },
    }


async def toggle_agency_mode(user_id: str) -> tuple[Player, str]:
    """Toggle between AUTO and MANUAL modes under the player lock."""
    uid = str(user_id)
    toggled = False
    old_mode = "AUTO"
    new_mode = "AUTO"
    player_guild_id: str | None = None
    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if not player.is_registered or not player.agency_unlocked or not player.is_alive:
            return player, str(player.agency_mode or "AUTO")
        old_mode = str(player.agency_mode or "AUTO").upper()
        new_mode = "MANUAL" if old_mode == "AUTO" else "AUTO"
        player.agency_mode = new_mode
        player_guild_id = player.home_guild_id
        await player.save()
        toggled = True
    if toggled:
        record_telemetry_event(
            "AGENCY_MODE_TOGGLE",
            uid,
            {"from_mode": old_mode, "to_mode": new_mode, "mode": new_mode},
            guild_id=player_guild_id,
        )
    return player, new_mode


async def set_manual_focus(user_id: str, stat: Literal["ATK", "DEF", "HP"]) -> tuple[bool, Player]:
    """Activate a temporary 3-charge Focus on ATK, DEF, or HP (Vital Surge)."""
    uid = str(user_id)
    stat_key = str(stat).upper()
    cfg = get_config()
    cost = float(cfg.get("struggle_manual_focus_cost", 8.0))
    charges = int(cfg.get("struggle_manual_focus_charges", 3))

    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if not player.is_registered or not player.is_alive or not player.agency_unlocked or stat_key not in VALID_STATS:
            return False, player
        if not burn_struggle(player, cost, f"manual_focus_{stat_key.lower()}"):
            return False, player
        player.agency_temp_focus = {"stat": stat_key, "charges": charges}
        await player.save()
        return True, player


async def apply_permanent_stat_boost(user_id: str, stat: Literal["ATK", "DEF", "HP"]) -> tuple[bool, Player]:
    """Apply a permanent stat forge (+1 ATK, +1 DEF, or +10 HP)."""
    uid = str(user_id)
    stat_key = str(stat).upper()
    cost = float(get_config().get("struggle_perm_boost_cost", 25.0))

    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if not player.is_registered or not player.is_alive or not player.agency_unlocked or stat_key not in VALID_STATS:
            return False, player
        if not burn_struggle(player, cost, f"perm_boost_{stat_key.lower()}"):
            return False, player

        if stat_key == "ATK":
            player.bonus_atk = int(player.bonus_atk) + 1
        elif stat_key == "DEF":
            player.bonus_def = int(player.bonus_def) + 1
        else:
            player.add_max_hp(10.0, heal_delta=True, track_bonus=True)

        await player.save()
        return True, player


async def apply_stat_respec(
    user_id: str,
    from_stat: Literal["ATK", "DEF", "HP"],
    to_stat: Literal["ATK", "DEF", "HP"],
) -> tuple[bool, Player]:
    """Convert allocatable permanent stats at PWR parity (1 ATK <-> 1 DEF <-> 30 HP)."""
    uid = str(user_id)
    src = str(from_stat).upper()
    dst = str(to_stat).upper()
    cost = float(get_config().get("struggle_respec_cost", 15.0))

    async with get_entity_lock(f"player_{uid}"):
        player = await Player.create(uid)
        if (
            not player.is_registered
            or not player.is_alive
            or not player.agency_unlocked
            or src not in VALID_STATS
            or dst not in VALID_STATS
            or src == dst
        ):
            return False, player

        if src not in _get_respec_sources(player):
            return False, player

        if not burn_struggle(player, cost, f"respec_{src.lower()}_to_{dst.lower()}"):
            return False, player

        if src == "ATK":
            player.bonus_atk = max(0, int(player.bonus_atk) - 1)
        elif src == "DEF":
            player.bonus_def = max(0, int(player.bonus_def) - 1)
        else:
            player.add_max_hp(-float(RESPEC_HP_PER_POINT), heal_delta=False, track_bonus=True)

        if dst == "ATK":
            player.bonus_atk = int(player.bonus_atk) + 1
        elif dst == "DEF":
            player.bonus_def = int(player.bonus_def) + 1
        else:
            player.add_max_hp(float(RESPEC_HP_PER_POINT), heal_delta=True, track_bonus=True)

        await player.save()
        return True, player
