"""Comprehensive test suite for Track 2 Telemetry, Playtest Report v2.0, and Boot Zombie Cleanup."""
import asyncio
import json
import sys
import time
from types import SimpleNamespace

import discord
import pytest

import core.tasks
import core.telemetry
import services.agency as agency_mod
import services.combat as combat_mod
import services.dungeon as dungeon_mod
import services.exploration as exploration_mod
import services.playtest_report as report_mod
from cogs.combat import Combat
from cogs.crafting import CraftButton, CraftingUI
from cogs.exploration import ExplorePartyView, ExploreSoloView
from cogs.npc import NpcDialogueSelect, NpcSystem
from cogs.pet_sanctuary import PetSanctuaryCog
from cogs.player import PlayerSetup
from cogs.world import WorldSystem
from core.config import get_config, load_json
from core.paths import CRAFTING_FILE, ENEMIES_FILE, ITEMS_FILE, LEVELS_FILE, NPCS_FILE, PETS_FILE
from core.telemetry import (
    _ACTIVE_PLAYTESTS,
    _COMBAT_ENGAGEMENTS,
    set_active_playtest_session,
    track_combat_engagement,
)
from models.dungeon import DungeonInstance
from models.pet import PlayerPet
from models.player import Player
from services.agency import (
    awaken_player_agency_state,
    burn_struggle,
    confiscate_player_agency_state,
    recharge_from_combat,
    recharge_from_down_rise,
    toggle_agency_mode,
)
from services.combat import EnemyBattleView, cleanup_expired_wild_enemies_on_boot, record_hit
from services.down import DownStruggleView
from services.dungeon import (
    DungeonAcceptView,
    DungeonChestView,
    process_dungeon_room,
    unlock_dungeon_room_choices,
)
from services.expedition import ExpeditionDisasterView, _next_stage
from services.expedition import _finish as finish_expedition
from services.exploration import _cleanup_exploration_thread, _run_exploration_lifecycle
from services.pet_duel import run_pet_duel_simulation
from tests.conftest import FOREST_ID, GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

SESSION_ID = "PT_TEST_V2"


async def _noop_sleep(_s=0):
    return None


@pytest.fixture(autouse=True)
async def _isolate_reports_and_state(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "PLAYTESTS_DIR", str(tmp_path))
    monkeypatch.setattr(report_mod, "ARCHIVE_DIR", str(tmp_path / "archive"))
    agency_mod._ENEMY_RECHARGE_TRACKER.clear()
    _COMBAT_ENGAGEMENTS.clear()
    yield
    await _settle()
    agency_mod._ENEMY_RECHARGE_TRACKER.clear()
    _COMBAT_ENGAGEMENTS.clear()


async def _settle():
    while core.tasks._BACKGROUND_TASKS:
        await asyncio.gather(*core.tasks._BACKGROUND_TASKS)


async def _sql_settled(sql, statement: str, args: tuple = ()) -> list:
    await _settle()
    return sql(statement, args)


def _start_session(sql, session_id: str = SESSION_ID, guild_id: str = GUILD_ID, name: str = "Test_v2"):
    now = time.time()
    sql(
        "INSERT INTO playtest_sessions (session_id, session_name, guild_id, started_at, ended_at, is_active) "
        "VALUES (?, ?, ?, ?, NULL, 1)",
        (session_id, name, guild_id, now - 600),
    )
    set_active_playtest_session(guild_id, session_id)


def _insert_event(sql, event_type: str, user_id: str = "1", payload: dict | None = None, session_id: str = SESSION_ID, ts: float | None = None):
    sql(
        "INSERT INTO telemetry_events (session_id, event_type, user_id, payload_json, timestamp) VALUES (?, ?, ?, ?, ?)",
        (session_id, event_type, str(user_id), json.dumps(payload or {}), time.time() if ts is None else ts),
    )


def _events(sql, event_type: str | None = None) -> list[tuple[str, str, dict]]:
    if event_type:
        rows = sql("SELECT event_type, user_id, payload_json FROM telemetry_events WHERE event_type = ? ORDER BY event_id ASC", (event_type,))
    else:
        rows = sql("SELECT event_type, user_id, payload_json FROM telemetry_events ORDER BY event_id ASC")
    return [(r[0], r[1], json.loads(r[2] or "{}")) for r in rows]


def _with_message(i, *channels, guild=None):
    i.message = FakeMessage(777, FakeChannel(FOREST_ID))
    i.message.embeds = [discord.Embed()]
    i.message.embeds[0].add_field(name="x", value="x")
    i.client = FakeBot(*channels)
    if guild is not None:
        i.guild = guild
    return i


# ==============================================================================
# 1. EMPTY REPORT SCHEMA v2.0 & NO FALSE ALERTS
# ==============================================================================


async def test_empty_session_report_v2_schema_and_no_false_alerts(sql, tmp_path):
    _start_session(sql)
    report, latest_path, archive_path = await report_mod.generate_playtest_report(GUILD_ID, SESSION_ID)

    assert report["report_metadata"]["engine_version"] == "2.0-TELEMETRY"
    assert report["balance_alerts"] == []
    assert report["combat_analytics"]["average_enemy_pwr_fought"] == 0.0
    assert report["combat_analytics"]["enemy_pwr_vs_player_pwr_buckets"] == {
        "<0.75x": 0,
        "0.75-1.0x": 0,
        ">=1.0x": 0,
    }
    assert report["agency_analytics"]["unique_agency_users"] == 0
    assert report["agency_analytics"]["recharges_skipped_by_reason"] == {
        "weak_mob": 0,
        "enemy_budget_exhausted": 0,
        "down_below_40pct": 0,
        "at_cap": 0,
    }
    assert report["assault_analytics"]["assault_mobs_killed"] == 0
    assert report["assault_analytics"]["mobs_killed_by_lair"] == {}
    assert report["assault_analytics"]["mobs_killed_by_phase"] == {}
    assert report["assault_analytics"]["total_mob_exp_awarded"] == 0.0
    prog = report["progression_and_world_analytics"]
    assert prog["player_level_ups"] == 0
    assert prog["dungeon_events"] == {
        "ENTER": 0,
        "ROOM_CLEAR": 0,
        "MINI_BOSS_KILL": 0,
        "CHEST": 0,
        "EXIT": 0,
        "TIMEOUT_EXPIRED": 0,
    }
    assert prog["explorations_ended"] == {"DUNGEON_FOUND": 0, "TRAIL_LOOT": 0, "CANCELLED": 0}
    assert prog["expedition_events"] == {
        "START": 0,
        "STAGE_ADVANCE": 0,
        "DISASTER_REACT": 0,
        "VICTORY": 0,
        "DEFEAT": 0,
    }
    assert (tmp_path / f"latest_playtest_report_{GUILD_ID}.json").exists()
    assert latest_path.endswith(f"latest_playtest_report_{GUILD_ID}.json")
    assert "archive" in archive_path


# ==============================================================================
# 2. COMBAT PWR TELEMETRY, DEDUP & BUCKETS
# ==============================================================================


async def test_combat_pwr_backwards_compat_live_emission_and_buckets(make_player, make_enemy, make_cog, interaction, sql):
    await make_player("1", class_name="WARRIOR", bonus_atk=10, level=2, hp_max=120.0, hp_current=120.0)
    await make_player("2", class_name="WARRIOR", bonus_atk=2, level=1, hp_max=100.0, hp_current=100.0)
    await make_enemy("wild_a", hp_max=100.0, hp_current=100.0, atk=10.0, defense=0.0)
    _start_session(sql)

    # Backwards-compatible call without enemy_pwr/player_pwr omits keys cleanly
    track_combat_engagement("legacy_1", "LegacyMob", "Common", "1", 10.0, "AUTO_ATTACK", is_kill=True)
    await _settle()
    legacy_hit = _events(sql, "COMBAT_HIT")[-1][2]
    assert "enemy_pwr" not in legacy_hit and "player_pwr" not in legacy_hit

    # Live emission via EnemyBattleView._strike
    view = EnemyBattleView("", "wild_a", "Wild Wolf")
    await view._strike("1")
    # Live emission via Combat._resolve_skill
    cog = make_cog(Combat)
    await cog._resolve_skill(interaction("2"), "wild_a", "slay", time.time(), 2.0, lambda t, d: f"{t}:{d}")
    await _settle()

    auto_hit = _events(sql, "COMBAT_HIT")[-1][2]
    skill_hit = _events(sql, "SKILL_USE")[-1][2]
    assert auto_hit["enemy_pwr"] > 0 and auto_hit["player_pwr"] > 0
    assert skill_hit["enemy_pwr"] > 0 and skill_hit["player_pwr"] > 0

    # Dedup verification: average_enemy_pwr_fought deduplicates by instance_id; buckets dedup by (instance_id, user_id)
    sid2 = "PT_BUCKETS"
    _start_session(sql, session_id=sid2, name="Buckets")
    # Same instance "m1" hit twice by user "1" -> ratio 0.70 (<0.75x) counted ONCE; user "2" hits "m1" -> ratio 0.75 (0.75-1.0x)
    _insert_event(sql, "COMBAT_HIT", "1", {"instance_id": "m1", "damage": 5, "enemy_pwr": 70.0, "player_pwr": 100.0}, session_id=sid2)
    _insert_event(sql, "SKILL_USE", "1", {"instance_id": "m1", "damage": 10, "attack_source": "SLAY", "enemy_pwr": 70.0, "player_pwr": 100.0}, session_id=sid2)
    _insert_event(sql, "COMBAT_HIT", "2", {"instance_id": "m1", "damage": 5, "enemy_pwr": 70.0, "player_pwr": 93.3}, session_id=sid2)
    # "m2": ratio == 1.00 (>=1.0x)
    _insert_event(sql, "COMBAT_HIT", "1", {"instance_id": "m2", "damage": 5, "enemy_pwr": 100.0, "player_pwr": 100.0}, session_id=sid2)
    # "m3": MOB_KILLED only, ratio == 0.99 (0.75-1.0x)
    _insert_event(sql, "MOB_KILLED", "1", {"instance_id": "m3", "mob_name": "Boar", "rarity": "Common", "enemy_pwr": 99.0, "player_pwr": 100.0}, session_id=sid2)

    report, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid2)
    ca = report["combat_analytics"]
    # (70 + 100 + 99) / 3 = 89.7
    assert ca["average_enemy_pwr_fought"] == 89.7
    assert ca["enemy_pwr_vs_player_pwr_buckets"] == {
        "<0.75x": 1,
        "0.75-1.0x": 2,
        ">=1.0x": 1,
    }


# ==============================================================================
# 3. AGENCY TELEMETRY & SESSION-ONLY ALERTS
# ==============================================================================


async def test_agency_events_end_to_end_and_analytics(make_player, make_enemy, make_cog, interaction, sql):
    levels_db = load_json(LEVELS_FILE)
    enemies_db = load_json(ENEMIES_FILE)
    items_db = load_json(ITEMS_FILE)
    _start_session(sql)

    # Awakening via level_2
    await make_player("1", level=1, exp_current=levels_db["1"])
    p_cog = make_cog(PlayerSetup)
    await p_cog.level_up_slash.callback(p_cog, interaction("1"))

    # Awakening via forced_down (3rd click)
    await make_player("2", level=1, hp_current=0.0, status="DOWN", struggle_clicks=2)
    await DownStruggleView("2").btn_struggle(interaction("2"))

    # Mode toggle AUTO -> MANUAL -> AUTO
    await toggle_agency_mode("1")
    await toggle_agency_mode("1")

    # STRUGGLE_RECHARGE_SKIPPED: weak_mob
    p1 = await Player.create("1")
    p1.struggle_current = 5.0
    p1.struggle_burned_total = 200.0
    await p1.save()
    wolf_data = enemies_db["Wild Wolf"]
    wolf = await make_enemy("wolf_w", nickname="Wild Wolf", hp_max=wolf_data["hp_max"], hp_current=wolf_data["hp_max"], atk=wolf_data["atk"], defense=wolf_data["def"])
    assert recharge_from_combat(p1, wolf, 10.0, items_db, is_kill=True) == 0.0

    # STRUGGLE_RECHARGED (combat) -> then enemy_budget_exhausted
    boar_data = enemies_db["Armored Boar"]
    boar = await make_enemy("boar_b", nickname="Armored Boar", hp_max=boar_data["hp_max"], hp_current=boar_data["hp_max"], atk=boar_data["atk"] * 2, defense=boar_data["def"] * 2)
    gained = 0.0
    for _ in range(8):
        gained += recharge_from_combat(p1, boar, boar.hp_max, items_db, is_kill=True)
    assert gained > 0.0

    # STRUGGLE_RECHARGE_SKIPPED: at_cap (combat)
    p1.struggle_current = p1.get_struggle_cap()
    boar2 = await make_enemy("boar_cap", nickname="Armored Boar", hp_max=boar_data["hp_max"], hp_current=boar_data["hp_max"], atk=boar_data["atk"] * 2, defense=boar_data["def"] * 2)
    assert recharge_from_combat(p1, boar2, boar2.hp_max, items_db, is_kill=True) == 0.0

    # STRUGGLE_RECHARGED (down_rise), at_cap (down_rise), down_below_40pct
    p1.struggle_current = 0.0
    p1.peak_hp_pct_since_down = 0.85
    assert recharge_from_down_rise(p1) > 0.0
    p1.struggle_current = p1.get_struggle_cap()
    p1.peak_hp_pct_since_down = 1.0
    assert recharge_from_down_rise(p1) == 0.0
    p1.peak_hp_pct_since_down = 0.25
    assert recharge_from_down_rise(p1) == 0.0

    await _settle()
    report, _, _ = await report_mod.generate_playtest_report(GUILD_ID, SESSION_ID)
    aa = report["agency_analytics"]
    assert aa["awakenings_total"] == 2
    assert aa["awakenings_by_trigger"] == {"level_2": 1, "forced_down": 1}
    assert aa["mode_toggles_total"] == 2
    assert aa["mode_toggles_to"] == {"AUTO": 1, "MANUAL": 1}
    assert aa["recharges_by_source"]["combat"] >= 1
    assert aa["recharges_by_source"]["down_rise"] == 1
    assert aa["recharges_skipped_by_reason"]["weak_mob"] == 1
    assert aa["recharges_skipped_by_reason"]["enemy_budget_exhausted"] >= 1
    assert aa["recharges_skipped_by_reason"]["at_cap"] == 2
    assert aa["recharges_skipped_by_reason"]["down_below_40pct"] == 1
    assert aa["unique_agency_users"] == 2
    assert report["progression_and_world_analytics"]["player_level_ups"] == 1


async def test_agency_alerts_starvation_and_cap_stagnant_session_only(make_player, sql):
    # Put high struggle_burned_total in live DB to prove report NEVER inspects live players table
    await make_player("1", agency_unlocked=1, struggle_burned_total=9999.0)

    # 1) Only at_cap skips must NOT trigger WARN_STRUGGLE_STARVATION
    sid_cap = "PT_AT_CAP"
    _start_session(sql, session_id=sid_cap, name="AtCap")
    for _ in range(6):
        _insert_event(sql, "STRUGGLE_RECHARGE_SKIPPED", "1", {"source": "combat", "reason": "at_cap", "cap": 15.0}, session_id=sid_cap)
    r_cap, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid_cap)
    codes_cap = {a["code"] for a in r_cap["balance_alerts"]}
    assert "WARN_STRUGGLE_STARVATION" not in codes_cap
    assert "WARN_STRUGGLE_CAP_STAGNANT" in codes_cap  # cap flat at 15.0 < max_cap (100.0) across >= 3 events

    # 2) Starvation skips + burn deficit -> WARN_STRUGGLE_STARVATION (HIGH)
    sid_starv = "PT_STARV"
    _start_session(sql, session_id=sid_starv, name="Starv")
    for _ in range(5):
        _insert_event(sql, "STRUGGLE_RECHARGE_SKIPPED", "1", {"source": "combat", "reason": "weak_mob", "cap": 15.0}, session_id=sid_starv)
    _insert_event(sql, "STRUGGLE_RECHARGED", "1", {"source": "combat", "amount": 1.0, "cap": 15.0}, session_id=sid_starv)
    r_starv, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid_starv)
    starv_alert = next(a for a in r_starv["balance_alerts"] if a["code"] == "WARN_STRUGGLE_STARVATION")
    assert starv_alert["severity"] == "HIGH"

    # 3) Cap grows during session -> NO WARN_STRUGGLE_CAP_STAGNANT
    sid_grow = "PT_GROW"
    _start_session(sql, session_id=sid_grow, name="Grow")
    _insert_event(sql, "STRUGGLE_BURNED", "1", {"reason": "skill_slay", "cost": 6.0, "cap": 15.0}, session_id=sid_grow)
    _insert_event(sql, "STRUGGLE_BURNED", "1", {"reason": "skill_slay", "cost": 6.0, "cap": 23.0}, session_id=sid_grow)
    _insert_event(sql, "STRUGGLE_BURNED", "1", {"reason": "skill_slay", "cost": 6.0, "cap": 29.0}, session_id=sid_grow)
    r_grow, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid_grow)
    assert "WARN_STRUGGLE_CAP_STAGNANT" not in {a["code"] for a in r_grow["balance_alerts"]}
    assert r_grow["agency_analytics"]["users_with_cap_growth"] == 1

    # 4) Cap already at struggle_max_cap -> NO WARN_STRUGGLE_CAP_STAGNANT
    max_cap = float(get_config().get("struggle_max_cap", 100.0))
    sid_max = "PT_MAXCAP"
    _start_session(sql, session_id=sid_max, name="MaxCap")
    for _ in range(3):
        _insert_event(sql, "STRUGGLE_BURNED", "1", {"reason": "skill_slay", "cost": 6.0, "cap": max_cap}, session_id=sid_max)
    r_max, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid_max)
    assert "WARN_STRUGGLE_CAP_STAGNANT" not in {a["code"] for a in r_max["balance_alerts"]}

    # 5) Awakened user with 0 burns and >= 3 combat/recharge events -> WARN_STRUGGLE_CAP_STAGNANT
    sid_noburn = "PT_NOBURN"
    _start_session(sql, session_id=sid_noburn, name="NoBurn")
    _insert_event(sql, "AGENCY_AWAKENED", "2", {"level": 2, "trigger": "level_2"}, session_id=sid_noburn)
    for _ in range(3):
        _insert_event(sql, "COMBAT_HIT", "2", {"instance_id": "x1", "damage": 5.0}, session_id=sid_noburn)
    r_nb, _, _ = await report_mod.generate_playtest_report(GUILD_ID, sid_noburn)
    assert "WARN_STRUGGLE_CAP_STAGNANT" in {a["code"] for a in r_nb["balance_alerts"]}


# ==============================================================================
# 4. ASSAULT_MOB_KILL FIX
# ==============================================================================


async def test_assault_analytics_includes_assault_mob_kill(sql):
    _start_session(sql)
    _insert_event(sql, "ASSAULT_START", "1", {"lair_id": "wolf_den", "mode": "PARTY"})
    _insert_event(sql, "ASSAULT_MOB_KILL", "1", {"lair_id": "wolf_den", "phase": 1, "exp_total": 12.5})
    _insert_event(sql, "ASSAULT_MOB_KILL", "2", {"lair_id": "wolf_den", "phase": 2, "exp_total": 8.0})
    _insert_event(sql, "ASSAULT_MOB_KILL", "1", {"lair_id": "spider_pit", "phase": 1, "exp_total": 5.0})
    _insert_event(sql, "ASSAULT_END_VICTORY", "1", {"lair_id": "wolf_den", "duration_sec": 210.0})

    report, _, _ = await report_mod.generate_playtest_report(GUILD_ID, SESSION_ID)
    aa = report["assault_analytics"]
    assert aa["assaults_started"] == 1
    assert aa["assault_mobs_killed"] == 3
    assert aa["mobs_killed_by_lair"] == {"wolf_den": 2, "spider_pit": 1}
    assert aa["mobs_killed_by_phase"] == {"phase_1": 2, "phase_2": 1}
    assert aa["total_mob_exp_awarded"] == 25.5


# ==============================================================================
# 5. ZERO-COST OUTSIDE PLAYTEST & ALL 9 NEW EVENTS
# ==============================================================================


async def test_new_events_zero_cost_outside_playtest(make_player, sql):
    assert not _ACTIVE_PLAYTESTS
    await make_player("1")
    sql("INSERT INTO player_quests (user_id, quest_name, progress, status) VALUES ('1', 'Wolf Cull', 9, 1)")
    p = await Player.create("1")
    await p.progress_quest("kill", "Wild Wolf", 1)
    assert not core.tasks._BACKGROUND_TASKS
    assert sql("SELECT * FROM telemetry_events") == []


async def test_quest_completed_emitted_after_transaction_and_not_on_rollback(make_player, sql, monkeypatch):
    _start_session(sql)
    await make_player("1")
    sql("INSERT INTO player_quests (user_id, quest_name, progress, status) VALUES ('1', 'Wolf Cull', 9, 1)")

    # Incomplete progress -> 0 events
    sql("INSERT INTO player_quests (user_id, quest_name, progress, status) VALUES ('1', 'Stone Supply', 0, 1)")
    p = await Player.create("1")
    await p.progress_quest("gather", "[STONE]", 1)
    await _settle()
    assert _events(sql, "QUEST_COMPLETED") == []

    # Verify record_telemetry_event is called AFTER transaction exits (save committed)
    order: list[str] = []
    orig_record = sys.modules["models.player"].record_telemetry_event

    def spy_record(event_type, user_id="SYSTEM", payload=None, guild_id=None):
        order.append(f"event:{event_type}")
        return orig_record(event_type, user_id, payload, guild_id)

    orig_save = Player.save

    async def spy_save(self, db=None):
        order.append("save_in_tx" if db is not None else "save")
        return await orig_save(self, db)

    monkeypatch.setattr("models.player.record_telemetry_event", spy_record)
    monkeypatch.setattr(Player, "save", spy_save)

    await p.progress_quest("kill", "Wild Wolf", 1)
    await _settle()
    assert order == ["save_in_tx", "event:QUEST_COMPLETED"]
    ev = _events(sql, "QUEST_COMPLETED")
    assert len(ev) == 1 and ev[0][2]["quest_name"] == "Wolf Cull"

    # Simulate rollback -> NO event emitted
    await _sql_settled(
        sql,
        "INSERT OR REPLACE INTO player_quests (user_id, quest_name, progress, status) VALUES ('1', 'Wolf Cull', 9, 1)",
    )

    async def failing_save(self, db=None):
        raise RuntimeError("simulated tx failure")

    monkeypatch.setattr(Player, "save", failing_save)
    with pytest.raises(RuntimeError, match="simulated tx failure"):
        await p.progress_quest("kill", "Wild Wolf", 1)
    await _settle()
    assert len(_events(sql, "QUEST_COMPLETED")) == 1


async def test_dungeon_and_exploration_events_and_no_false_timeout_after_exit(make_player, interaction, sql, monkeypatch):
    _start_session(sql)
    await make_player("1")
    monkeypatch.setattr(dungeon_mod.asyncio, "sleep", _noop_sleep)

    # Exploration CANCELLED (solo & party)
    await ExploreSoloView("1").btn_cancel.callback(_with_message(interaction("1")))
    p_view = ExplorePartyView("1", "Player1", "party_1")
    p_view.joined_players["2"] = "Player2"
    await p_view.btn_cancel.callback(_with_message(interaction("1")))

    # Exploration DUNGEON_FOUND & TRAIL_LOOT
    now = time.time()
    for tid, roll_val in (("9001", 0.0), ("9002", 1.0)):
        await _sql_settled(
            sql,
            "INSERT INTO active_explorations (thread_id, guild_id, channel_id, zone, participants_json, started_at, event_time, expire_time, event_triggered) "
            "VALUES (?, ?, ?, 'forest', '[\"1\"]', ?, ?, ?, 0)",
            (tid, GUILD_ID, FOREST_ID, now - 10, now - 1, now + 5),
        )
        ch = FakeChannel(tid)
        bot = FakeBot(ch)
        monkeypatch.setattr(exploration_mod.random, "random", lambda v=roll_val: v)
        monkeypatch.setattr(exploration_mod.asyncio, "sleep", _noop_sleep)
        await _run_exploration_lifecycle(bot, tid, "forest", None, ["1"], now - 1, now + 5, False)

    # Dungeon ENTER -> ROOM_CLEAR -> MINI_BOSS_KILL -> CHEST -> EXIT -> cleanup (no false TIMEOUT_EXPIRED)
    tid_ok = "9100"
    d_ch = FakeChannel(tid_ok)
    d_ch.edit = lambda **kwargs: _noop_sleep()
    bot = FakeBot(d_ch)
    accept = DungeonAcceptView(tid_ok, "forest", allowed_players=["1"], expire_time=now + 600)
    i_enter = _with_message(interaction("1", channel_id=tid_ok), d_ch)
    i_enter.channel = d_ch
    await accept.btn_enter(i_enter)

    inst = await DungeonInstance.create(tid_ok)
    inst.current_room_name = "ROOM_NARROW_PATH"
    await inst.save()
    await unlock_dungeon_room_choices(bot, inst)

    inst.current_room_name = "ROOM_ROOT_VAULT"
    inst.room_cleared = 0
    await inst.save()
    i_chest = _with_message(interaction("1", channel_id=tid_ok), d_ch)
    i_chest.channel = d_ch
    await DungeonChestView(tid_ok).btn_open_chest(i_chest)

    # Mini-boss room clear
    inst_mb = DungeonInstance("9101")
    inst_mb.start_dungeon("forest", "ROOM_ROOT_VAULT", GUILD_ID, ["1"], now + 600)
    inst_mb.current_room_name = "ROOM_BOSS_DEN"
    orig_load_json = dungeon_mod.load_json
    monkeypatch.setattr(
        dungeon_mod,
        "load_json",
        lambda path: {"forest": {"floors": {"1": {"ROOM_BOSS_DEN": {"room_type": "mini-boss", "enemy": "Mini", "choices": []}}}}},
    )
    await unlock_dungeon_room_choices(bot, inst_mb)
    monkeypatch.setattr(dungeon_mod, "load_json", orig_load_json)

    # Exit room -> deletes instance; subsequent cleanup must NOT emit TIMEOUT_EXPIRED
    inst_exit = DungeonInstance("9102")
    inst_exit.start_dungeon("forest", "ENTRANCE", GUILD_ID, ["1"], now + 600)
    inst_exit.current_room_name = "EXIT_ROOM"
    await inst_exit.save()
    monkeypatch.setattr(
        dungeon_mod,
        "load_json",
        lambda path: {"forest": {"floors": {"1": {"EXIT_ROOM": {"room_name": "Exit", "room_type": "exit", "clear_reward": {"exp": 1, "essence": 1}}}}}},
    )
    await process_dungeon_room(bot, FakeChannel("9102"), ["1"], inst_exit)
    await _cleanup_exploration_thread(bot, "9102")

    # Real TIMEOUT_EXPIRED when instance is still registered
    inst_to = DungeonInstance("9103")
    inst_to.start_dungeon("forest", "ENTRANCE", GUILD_ID, ["1"], now - 10)
    await inst_to.save()
    await _cleanup_exploration_thread(bot, "9103")

    await _settle()
    report, _, _ = await report_mod.generate_playtest_report(GUILD_ID, SESSION_ID)
    prog = report["progression_and_world_analytics"]
    assert prog["explorations_ended"]["CANCELLED"] == 2
    assert prog["explorations_ended"]["DUNGEON_FOUND"] == 1
    assert prog["explorations_ended"]["TRAIL_LOOT"] == 1
    assert prog["dungeon_events"] == {
        "ENTER": 1,
        "ROOM_CLEAR": 1,
        "MINI_BOSS_KILL": 1,
        "CHEST": 1,
        "EXIT": 1,
        "TIMEOUT_EXPIRED": 1,
    }


async def test_expedition_crafting_gacha_duel_and_npc_events(make_player, make_cog, interaction, sql, monkeypatch):
    _start_session(sql)
    await make_player("1", inventory={"[WOOD]": 10, "[ESSENCE]": 500})
    await make_player("2", inventory={"[ESSENCE]": 500})

    # EXPEDITION_EVENT: START, DISASTER_REACT, STAGE_ADVANCE, VICTORY, DEFEAT
    now = time.time()
    sql(
        "INSERT INTO expedition_instances (guild_id, channel_id, status, current_stage, stage_end, end_time, participants, stage_data) "
        "VALUES (?, ?, 'RECRUITING', 0, ?, ?, '[\"1\"]', '{}')",
        (GUILD_ID, FOREST_ID, now - 1, now + 60),
    )
    from services.expedition import load_expedition
    exp = await load_expedition(GUILD_ID)
    await _next_stage(exp)
    exp["stage_data"]["responded"] = []
    # Force disaster react
    dv = ExpeditionDisasterView(GUILD_ID, exp["current_stage"], {"choices": [{"id": "run", "label": "Run", "damage_min": 1, "damage_max": 1}]})
    await _sql_settled(
        sql,
        "UPDATE expedition_instances SET current_stage = 1, stage_end = ?, stage_data = ? WHERE guild_id = ?",
        (now + 60, json.dumps({"responded": [], "shown": []}), GUILD_ID),
    )
    await dv._react("1", {"id": "run", "damage_min": 1, "damage_max": 1})
    exp = await load_expedition(GUILD_ID)
    exp["stage_data"]["enemy_id"] = None
    await _next_stage(exp)
    ch = FakeChannel(FOREST_ID)
    await finish_expedition(FakeBot(ch), {**exp, "stage_data": {"survivors": ["Player1"]}}, ch)
    await finish_expedition(FakeBot(ch), {**exp, "stage_data": {"survivors": []}}, ch)

    # ITEM_CRAFTED
    await _sql_settled(
        sql,
        "INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[CRAFTING_STATION]', 1)",
        (GUILD_ID,),
    )
    items_db = load_json(ITEMS_FILE)
    crafting_db = load_json(CRAFTING_FILE)
    c_view = CraftingUI("1", items_db, crafting_db)
    btn = CraftButton("[WOODEN_SWORD]", crafting_db["[WOODEN_SWORD]"], items_db, "1", 2)
    c_view.add_item(btn)
    await btn.callback(_with_message(interaction("1")))

    # PET_GACHA_PULL
    await _sql_settled(
        sql,
        "INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[GAMBLING_STATION]', 1)",
        (GUILD_ID,),
    )
    pet_cog = make_cog(PetSanctuaryCog)
    monkeypatch.setattr("cogs.pet_sanctuary.ensure_sanctuary_thread_and_dashboard", lambda *a, **kw: _noop_sleep())
    await pet_cog.pet_gacha_slash.callback(pet_cog, interaction("1"))

    # PET_DUEL_END
    first_pet_id = next(iter(load_json(PETS_FILE)))
    pet1, _ = await PlayerPet.unlock_or_duplicate("1", first_pet_id, make_active_if_first=True)
    pet2, _ = await PlayerPet.unlock_or_duplicate("2", first_pet_id, make_active_if_first=True)
    p1 = await Player.create("1")
    p2 = await Player.create("2")
    import services.pet_duel as duel_mod
    monkeypatch.setattr(duel_mod.asyncio, "sleep", _noop_sleep)
    duel_msg = FakeMessage(555, FakeChannel(HUB_ID))
    duel_msg.guild = SimpleNamespace(id=int(GUILD_ID))
    await run_pet_duel_simulation(duel_msg, p1, p2, pet1, pet2, wager=10)

    # NPC_INTERACTION (OPEN_DIALOGUE, DIALOGUE_CHOICE, CLOSE_DIALOGUE, BLACKLIST_BLOCKED)
    await _sql_settled(sql, "INSERT INTO unlocked_npcs (guild_id, npc_name) VALUES (?, '[GUIDE]')", (GUILD_ID,))
    npc_data = load_json(NPCS_FILE)["[GUIDE]"]
    npc_cog = make_cog(NpcSystem)

    async def _no_card(*a, **kw):
        return None

    monkeypatch.setattr("cogs.npc.run_render_job", _no_card)
    monkeypatch.setattr("cogs.npc.asyncio.sleep", _noop_sleep)

    thread = FakeChannel("9990")

    class _FakeParentChannel(discord.TextChannel):
        def __init__(self):
            self.id = int(HUB_ID)

        async def create_thread(self, **kwargs):
            return thread

    parent = _FakeParentChannel()
    thread.add_user = lambda _u: _noop_sleep()
    i_npc = interaction("1", channel_id=HUB_ID, channel_name="hub")
    i_npc.guild.get_channel = lambda cid: parent
    await npc_cog.interact_slash.callback(npc_cog, i_npc, "[GUIDE]")

    sel_choice = NpcDialogueSelect(GUILD_ID, "1", "[GUIDE]", "start", npc_data["dialogue_nodes"]["start"], "Player1")
    sel_choice._values = ["opt_intro"]
    i_sel = _with_message(interaction("1", channel_id="9990"))
    i_sel.channel = thread
    await sel_choice.callback(i_sel)

    sel_close = NpcDialogueSelect(GUILD_ID, "1", "[GUIDE]", "node_demand", npc_data["dialogue_nodes"]["node_demand"], "Player1")
    sel_close._values = ["demand_2"]
    i_close = _with_message(interaction("1", channel_id="9990"))
    i_close.channel = thread
    await sel_close.callback(i_close)

    await _sql_settled(sql, "INSERT INTO npc_blacklist (guild_id, npc_name, user_id) VALUES (?, '[GUIDE]', '2')", (GUILD_ID,))
    await npc_cog.interact_slash.callback(npc_cog, interaction("2", channel_id=HUB_ID, channel_name="hub"), "[GUIDE]")

    await _settle()
    report, _, _ = await report_mod.generate_playtest_report(GUILD_ID, SESSION_ID)
    prog = report["progression_and_world_analytics"]
    assert prog["expedition_events"]["START"] == 1
    assert prog["expedition_events"]["DISASTER_REACT"] == 1
    assert prog["expedition_events"]["STAGE_ADVANCE"] == 1
    assert prog["expedition_events"]["VICTORY"] == 1
    assert prog["expedition_events"]["DEFEAT"] == 1
    assert prog["crafting_actions"] == 1
    assert prog["items_crafted_total"] == 1
    assert prog["items_crafted_by_name"]["[WOODEN_SWORD]"] == 1
    assert prog["pet_gacha_pulls"] == 1
    assert prog["pet_duels_completed"] == 1
    assert prog["pet_duel_total_wager_pot"] == 20
    assert prog["npc_interactions_total"] == 4
    assert prog["npc_interactions_by_action"]["OPEN_DIALOGUE"] == 1
    assert prog["npc_interactions_by_action"]["DIALOGUE_CHOICE"] == 1
    assert prog["npc_interactions_by_action"]["CLOSE_DIALOGUE"] == 1
    assert prog["npc_interactions_by_action"]["BLACKLIST_BLOCKED"] == 1


# ==============================================================================
# 6. BOOT ZOMBIE CLEANUP (ATOMIC + SETUP_HOOK ORDER + ONE-SHOT ON_READY)
# ==============================================================================


async def test_boot_zombie_cleanup_atomic_and_preserves_non_expired(make_player, make_enemy, sql):
    now = 10_000.0
    await make_player("1", target="exp_1")
    await make_player("2", target="live_1")
    await make_enemy("exp_1", nickname="Wild Wolf", despawn_at=now - 10, spawn_channel_id=FOREST_ID, spawn_message_id="101")
    await make_enemy("live_1", nickname="Wild Wolf", despawn_at=now + 600, spawn_channel_id=FOREST_ID, spawn_message_id="102")
    await make_enemy("perm_1", nickname="Moss Wraith", despawn_at=None, spawn_channel_id=FOREST_ID, spawn_message_id="103")

    sql("INSERT INTO enemy_attack_logs (instance_id, user_id, attacks_used) VALUES ('exp_1', '1', 3), ('live_1', '2', 1)")
    sql("INSERT INTO enemy_damage_logs (instance_id, user_id, damage) VALUES ('exp_1', '1', 25.0), ('live_1', '2', 10.0)")
    combat_mod._LAST_EMBED_EDIT["exp_1"] = now - 5

    removed = await cleanup_expired_wild_enemies_on_boot(now=now)
    assert [r["instance_id"] for r in removed] == ["exp_1"]
    assert "exp_1" not in combat_mod._LAST_EMBED_EDIT
    assert sql("SELECT instance_id FROM active_enemies ORDER BY instance_id") == [("live_1",), ("perm_1",)]
    assert sql("SELECT instance_id FROM enemy_attack_logs") == [("live_1",)]
    assert sql("SELECT instance_id FROM enemy_damage_logs") == [("live_1",)]
    assert (await Player.create("1")).target is None
    assert (await Player.create("2")).target == "live_1"


async def test_setup_hook_runs_cleanup_before_cogs_and_on_ready_edits_silently_once(make_enemy, make_cog, monkeypatch):
    past = time.time() - 120
    await make_enemy("z_ok", nickname="Wild Wolf", despawn_at=past, spawn_channel_id=FOREST_ID, spawn_message_id="501")
    await make_enemy("z_404", nickname="Wild Wolf", despawn_at=past, spawn_channel_id=FOREST_ID, spawn_message_id="502")

    call_order: list[str] = []
    from main import WorldBot

    bot = WorldBot()
    orig_cleanup = sys.modules["main"].cleanup_expired_wild_enemies_on_boot

    async def spy_cleanup(*args, **kwargs):
        call_order.append("cleanup")
        return await orig_cleanup(*args, **kwargs)

    async def spy_load_extension(name):
        if "load_cog" not in call_order:
            call_order.append("load_cog")

    monkeypatch.setattr("main.cleanup_expired_wild_enemies_on_boot", spy_cleanup)
    monkeypatch.setattr(bot, "load_extension", spy_load_extension)

    try:
        await bot.setup_hook()
        assert call_order[:2] == ["cleanup", "load_cog"]
        assert {r["instance_id"] for r in bot._boot_despawned_enemies} == {"z_ok", "z_404"}

        # Set up channel where 501 edits cleanly and 502 raises 404/NotFound (must NOT send chat spam)
        msg_ok = FakeMessage(501, None)
        ch = FakeChannel(FOREST_ID)

        async def _fetch_msg(mid: int):
            if mid == 502:
                raise LookupError("message deleted")
            return msg_ok

        ch.fetch_message = _fetch_msg
        bot.get_channel = lambda cid: ch if cid == int(FOREST_ID) else None

        cog = make_cog(WorldSystem, bot)
        await cog.on_ready()
        await _settle()
        assert len(msg_ok.edits) == 1
        edit_kw = msg_ok.edits[0]
        assert edit_kw.get("embed") is None and edit_kw.get("content") is None
        fled_view = edit_kw["view"]
        assert isinstance(fled_view, discord.ui.LayoutView) and not fled_view.is_dispatchable()
        assert any(
            isinstance(item, discord.ui.TextDisplay) and "[FLED]" in item.content
            for item in fled_view.walk_children()
        )
        assert ch.sent == []  # silent: never spam chat
        assert bot._boot_despawned_enemies == []

        # Second on_ready must be a no-op (one-shot guard)
        await cog.on_ready()
        await _settle()
        assert len(msg_ok.edits) == 1
    finally:
        await bot.close()


async def test_agency_and_combat_telemetry_zero_cost_when_only_other_guild_has_playtest(make_player, make_enemy, sql):
    other_guild = "9999"
    _start_session(sql, session_id="PT_OTHER_GUILD", guild_id=other_guild, name="Other")
    items_db = load_json(ITEMS_FILE)
    enemies_db = load_json(ENEMIES_FILE)

    p = await make_player("1", home_guild_id=GUILD_ID, level=2, agency_unlocked=0, struggle_current=15.0)
    wolf_data = enemies_db["Wild Wolf"]
    boar_data = enemies_db["Armored Boar"]
    wolf = await make_enemy(
        "wolf_other_chk",
        nickname="Wild Wolf",
        guild_id=GUILD_ID,
        hp_max=wolf_data["hp_max"],
        hp_current=wolf_data["hp_max"],
        atk=wolf_data["atk"],
        defense=wolf_data["def"],
    )
    boar = await make_enemy(
        "boar_other_chk",
        nickname="Armored Boar",
        guild_id=GUILD_ID,
        hp_max=boar_data["hp_max"],
        hp_current=boar_data["hp_max"],
        atk=boar_data["atk"] * 2,
        defense=boar_data["def"] * 2,
    )

    # Every agency + combat telemetry call for GUILD_ID must short-circuit at zero cost
    assert awaken_player_agency_state(p, trigger="level_2") is True
    assert not core.tasks._BACKGROUND_TASKS
    assert burn_struggle(p, 5.0, "test_burn") is True
    assert not core.tasks._BACKGROUND_TASKS
    assert recharge_from_combat(p, wolf, 10.0, items_db, is_kill=True) == 0.0
    assert not core.tasks._BACKGROUND_TASKS
    assert recharge_from_combat(p, boar, boar.hp_max, items_db, is_kill=True) > 0.0
    assert not core.tasks._BACKGROUND_TASKS
    p.struggle_current = 0.0
    p.peak_hp_pct_since_down = 0.9
    assert recharge_from_down_rise(p) > 0.0
    assert not core.tasks._BACKGROUND_TASKS
    p.peak_hp_pct_since_down = 0.1
    assert recharge_from_down_rise(p) == 0.0
    assert not core.tasks._BACKGROUND_TASKS
    await p.save()
    await toggle_agency_mode("1")
    assert not core.tasks._BACKGROUND_TASKS
    assert confiscate_player_agency_state(p) is True
    assert not core.tasks._BACKGROUND_TASKS

    await record_hit(boar, "1", 10.0, "AUTO_ATTACK", enemy_pwr=boar.get_power(), player_pwr=p.get_power(items_db))
    assert not core.tasks._BACKGROUND_TASKS
    assert await _sql_settled(sql, "SELECT * FROM telemetry_events") == []
