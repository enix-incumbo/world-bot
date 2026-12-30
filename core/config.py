"""JSON catalogs and game configuration."""
import json
import logging
import os

from core.paths import CONFIG_FILE, PLAYTEST_CONFIG_FILE

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = {
    "playtest_mode": False,
    "gather_cooldown_sec": 3600,
    "search_cooldown_sec": 1200,
    "explore_duration_sec": 7200,
    "explore_cooldown_sec": 3600,
    "explore_event_min_sec": 900,
    "explore_event_max_sec": 5400,
    "explore_dungeon_chance_day": 0.30,
    "explore_dungeon_chance_night": 0.50,
    "assault_cooldown_sec": 2400,
    "assault_duration_sec": 600,
    "forest_unlock_req_players": 5,
    "quest_restock_interval_sec": 10800,
    "expedition_unlock_hours": 48,
    "expedition_join_window_sec": 600,
    "expedition_duration_sec": 21600,
    "expedition_stage_count": 6,
    "expedition_min_scaling_players": 5,
    "expedition_damage_multiplier": 1.0,
    "slay_cooldown_sec": 300,
    "bolt_cooldown_sec": 600,
    "taunt_cooldown_sec": 300,
    "taunt_duration_sec": 300,
    "heal_cooldown_sec": 600,
    "hub_heal_cooldown_sec": 3600,
    "struggle_required_clicks": 3,
    "pet_gacha_cost_essence": 250,
    "pet_run_duration_sec": 600,
    "pet_run_tick_sec": 3.8,
    "pet_afk_warning_sec": 150,
    "pet_afk_cancel_sec": 300,
    "pet_duel_timeout_sec": 120,
    "pet_upgrade_base_cost": 15,
    "pet_upgrade_cost_exponent": 1.4,
    "aria_fall_delay_sec": 20,
    "wild_event_interval_sec": 600,
    "wild_event_duration_sec": 300,
    "wild_event_tick_sec": 15,
    "wild_event_initial_mobs": 3,
    "wild_event_max_mobs": 5,
    "max_player_def_mitigation_pct": 75.0,
    "struggle_base_cap": 15.0,
    "struggle_max_cap": 100.0,
    "struggle_cap_growth_scale": 3.5,
    "struggle_unlock_initial_pct": 0.60,
    "struggle_pwr_min_ratio": 0.75,
    "struggle_combat_base_gain": 2.0,
    "struggle_combat_kill_bonus": 1.5,
    "struggle_combat_max_gain_per_enemy": 8.0,
    "struggle_down_min_hp_pct": 0.40,
    "struggle_down_recharge_pct": 0.55,
    "struggle_cd_cost_min": 6.0,
    "struggle_cd_cost_per_min": 0.75,
    "struggle_auto_attack_cost": 4.0,
    "struggle_auto_flare_atk_cost": 3.0,
    "struggle_auto_flare_atk_mult": 1.25,
    "struggle_auto_flare_def_cost": 3.0,
    "struggle_auto_flare_def_reduction": 0.25,
    "struggle_auto_flare_def_min_hp_pct": 0.15,
    "struggle_manual_focus_cost": 8.0,
    "struggle_manual_focus_charges": 3,
    "struggle_manual_focus_atk_mult": 1.35,
    "struggle_manual_focus_def_reduction": 0.35,
    "struggle_manual_focus_hp_heal_pct": 0.10,
    "struggle_perm_boost_cost": 25.0,
    "struggle_respec_cost": 15.0,
}

# ==============================================================================
# JSON, CONFIG & WORLD PURIFICATION HELPERS
# ==============================================================================

_JSON_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def parse_env_bool(name: str) -> bool | None:
    """Parse a boolean environment variable; return None if unset or unrecognized."""
    raw = os.getenv(name)
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUE_ENV_VALUES:
        return True
    if value in _FALSE_ENV_VALUES:
        return False
    return None


def load_json(filename: str) -> dict:
    """
    Load a JSON catalog, reading the file again only when it changes. Everybody shares the same copy: never modify it.
    A missing file reads as an empty catalog; a corrupt one keeps the last good version.
    """
    cached = _JSON_CACHE.get(filename)
    try:
        info = os.stat(filename)
        stamp = (info.st_mtime_ns, info.st_size)
        if cached and cached[0] == stamp:
            return cached[1]
        with open(filename, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        logger.error("JSON catalog not found: %s", filename)
        return {}
    except json.JSONDecodeError:
        logger.exception("JSON catalog is corrupt: %s", filename)
        data = cached[1] if cached else {}
    _JSON_CACHE[filename] = (stamp, data)
    return data


def get_config() -> dict:
    """Load config.json merged over DEFAULT_CONFIG to prevent KeyError. PLAYTEST_MODE overrides playtest_mode before config.playtest.json is applied."""
    cfg = {**DEFAULT_CONFIG, **load_json(CONFIG_FILE)}
    env_playtest = parse_env_bool("PLAYTEST_MODE")
    if env_playtest is not None:
        cfg["playtest_mode"] = env_playtest
    if cfg["playtest_mode"]:
        cfg.update(load_json(PLAYTEST_CONFIG_FILE))
    return cfg
