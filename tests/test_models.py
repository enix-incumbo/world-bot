"""Current behaviour of the core models, to be preserved during the refactoring."""
import sqlite3

from init_db import SCHEMA_VERSION, init_db
from models.enemy import Enemy, compute_entity_power
from models.player import Player


async def test_player_round_trip(make_player):
    await make_player("1", inventory={"[WOOD]": 3}, storage={"[STONE]": 2}, bonus_atk=4, target="wild_1", exp_current=2.5)
    loaded = await Player.create("1")
    assert loaded.is_registered
    assert (loaded.inventory, loaded.storage) == ({"[WOOD]": 3}, {"[STONE]": 2})
    assert (loaded.bonus_atk, loaded.target, loaded.exp_current) == (4, "wild_1", 2.5)


async def test_unknown_player_is_not_registered():
    assert not (await Player.create("404")).is_registered


async def test_enemy_round_trip_and_removal_on_death():
    enemy = Enemy("wild_1")
    enemy.nickname, enemy.hp_max, enemy.hp_current, enemy.defense = "Wild Wolf", 20.0, 20.0, 10.0
    await enemy.save()

    loaded = await Enemy.create("wild_1")
    assert loaded.is_registered and loaded.take_damage(10) == 9.0 and loaded.hp_current == 11.0

    loaded.hp_current = 0
    await loaded.save()
    assert not (await Enemy.create("wild_1")).is_registered


def test_inventory_limits():
    player = Player("1")
    assert player.add_item("[WOOD]", "[MATERIAL]", 18 * 9)
    assert not player.add_item("[STONE]", "[MATERIAL]", 1), "18 material slots of 9 are full"
    assert player.add_item("[WOODEN_SWORD]", "[WEAPON]", 12)
    assert not player.add_item("[BREAD]", "[CONSUMABLE]", 1), "12 standard slots are full"
    assert player.add_item("[ESSENCE]", "[ESSENCES]", 10_000), "Essence has no weight"


def test_remove_item_never_goes_negative():
    player = Player("1")
    player.add_item("[WOOD]", "[MATERIAL]", 2)
    assert not player.remove_item("[WOOD]", 3)
    assert player.remove_item("[WOOD]", 2)
    assert "[WOOD]" not in player.inventory


def test_damage_knocks_down_and_healing_revives():
    player = Player("1")
    assert player.take_damage(50, defense=20) == 40.0
    assert player.is_alive
    player.take_damage(1000)
    assert player.is_down and not player.is_alive and player.hp_current == 0.0
    player.heal(10)
    assert player.is_alive and player.hp_current == 10.0


def test_healing_does_not_exceed_max_hp():
    player = Player("1")
    player.heal(500)
    assert player.hp_current == player.hp_max


def test_equipment_counts_towards_stats():
    player = Player("1")
    player.bonus_atk = 2
    player.equip_item("[WOODEN_SWORD]", "[MAIN-HAND]")
    player.equip_item("[WOODEN_SHIELD]", "[OFF-HAND]")
    assert (player.get_total_atk(), player.get_total_def()) == (8.0, 2.0)


def test_init_db_migrates_v1_to_v2_and_is_idempotent(tmp_path):
    v1_path = tmp_path / "v1.db"
    fresh_path = tmp_path / "fresh.db"

    conn = sqlite3.connect(v1_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE players (
            user_id TEXT PRIMARY KEY,
            nickname TEXT,
            class_name TEXT,
            hp_current REAL,
            hp_max REAL,
            equipped TEXT,
            inventory TEXT,
            target TEXT,
            level INTEGER DEFAULT 1,
            slay_last_used REAL DEFAULT 0,
            taunt_last_used REAL DEFAULT 0,
            bolt_last_used REAL DEFAULT 0,
            heal_last_used REAL DEFAULT 0,
            party_id TEXT DEFAULT NULL,
            exp_current REAL DEFAULT 0,
            bonus_atk INTEGER DEFAULT 0,
            gather_last_used REAL DEFAULT 0,
            search_last_used REAL DEFAULT 0,
            explore_last_used REAL DEFAULT 0,
            hub_heal_last_used REAL DEFAULT 0,
            home_guild_id TEXT DEFAULT NULL,
            status TEXT DEFAULT 'ALIVE',
            struggle_clicks INTEGER DEFAULT 0,
            storage TEXT DEFAULT '{}',
            active_explore_thread_id TEXT DEFAULT NULL,
            sanctuary_thread_id TEXT DEFAULT NULL,
            sanctuary_message_id TEXT DEFAULT NULL,
            assault_last_used REAL DEFAULT 0,
            active_assault_thread_id TEXT DEFAULT NULL,
            pending_level_ups INTEGER DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE worlds (
            guild_id TEXT PRIMARY KEY,
            category_id TEXT,
            heart_channel_id TEXT,
            heart_message_id TEXT,
            hub_channel_id TEXT,
            heart_hp_current REAL DEFAULT 10000,
            heart_hp_max REAL DEFAULT 10000,
            created_at REAL DEFAULT 0,
            forest_unlock_done INTEGER DEFAULT 0,
            cave_unlocked INTEGER DEFAULT 0,
            expedition_active INTEGER DEFAULT 0,
            aria_intro_done INTEGER DEFAULT 0,
            help_unlocked INTEGER DEFAULT 0,
            aria_attacked_state INTEGER DEFAULT 0,
            forest_join_users_json TEXT DEFAULT '[]',
            quests_restocked_at REAL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT INTO players (user_id, nickname, class_name, hp_current, hp_max, equipped, inventory, level) "
        "VALUES ('42', 'Veteran', 'WARRIOR', 85.0, 100.0, '{}', '{}', 4)"
    )
    conn.execute("INSERT INTO worlds (guild_id, heart_hp_current, heart_hp_max) VALUES ('111', 9500, 10000)")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    # Run twice to verify upgrade + idempotency
    init_db(str(v1_path))
    init_db(str(v1_path))
    init_db(str(fresh_path))

    conn_mig = sqlite3.connect(v1_path)
    conn_mig.row_factory = sqlite3.Row
    conn_fresh = sqlite3.connect(fresh_path)
    try:
        assert conn_mig.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
        assert [r[1] for r in conn_mig.execute("PRAGMA table_info(players)")] == [
            r[1] for r in conn_fresh.execute("PRAGMA table_info(players)")
        ]
        assert [r[1] for r in conn_mig.execute("PRAGMA table_info(worlds)")] == [
            r[1] for r in conn_fresh.execute("PRAGMA table_info(worlds)")
        ]

        p_row = dict(conn_mig.execute("SELECT * FROM players WHERE user_id = '42'").fetchone())
        assert (p_row["nickname"], p_row["hp_current"], p_row["level"]) == ("Veteran", 85.0, 4)
        assert p_row["agency_unlocked"] == 0
        assert p_row["agency_key"] == "BASE"
        assert p_row["agency_mode"] == "AUTO"
        assert p_row["struggle_current"] == 0.0
        assert p_row["struggle_burned_total"] == 0.0
        assert p_row["bonus_def"] == 0
        assert p_row["bonus_hp"] == 0
        assert p_row["peak_hp_pct_since_down"] == 1.0
        assert p_row["agency_temp_focus"] is None

        w_row = dict(conn_mig.execute("SELECT * FROM worlds WHERE guild_id = '111'").fetchone())
        assert w_row["heart_hp_current"] == 9500
        assert w_row["agency_role_id"] is None
    finally:
        conn_mig.close()
        conn_fresh.close()


async def test_player_agency_and_struggle_round_trip(make_player):
    await make_player("7")
    player = await Player.create("7")
    player.agency_unlocked = 1
    player.agency_key = "BERSERKER"
    player.agency_mode = "MANUAL"
    player.struggle_current = 12.5
    player.struggle_burned_total = 16.0
    player.bonus_def = 4
    player.bonus_hp = 20
    player.peak_hp_pct_since_down = 0.625
    player.agency_temp_focus = {"kind": "ATK", "charges": 3}
    await player.save()

    reloaded = await Player.create("7")
    assert reloaded.agency_unlocked == 1
    assert reloaded.agency_key == "BERSERKER"
    assert reloaded.agency_mode == "MANUAL"
    assert (reloaded.struggle_current, reloaded.struggle_burned_total) == (12.5, 16.0)
    assert (reloaded.bonus_def, reloaded.bonus_hp) == (4, 20)
    assert reloaded.peak_hp_pct_since_down == 0.625
    assert reloaded.agency_temp_focus == {"kind": "ATK", "charges": 3}

    # In-place mutation of the focus dict must still be persisted by TrackedRow
    reloaded.agency_temp_focus["charges"] -= 1
    await reloaded.save()
    after_mut = await Player.create("7")
    assert after_mut.agency_temp_focus == {"kind": "ATK", "charges": 2}


def test_player_def_mitigation_capped_at_75_pct_and_bonus_def():
    player = Player("1")
    assert player.take_damage(100.0, defense=90.0) == 25.0
    player.hp_current = player.hp_max
    assert player.take_damage(100.0, defense=75.0) == 25.0
    player.hp_current = player.hp_max
    assert player.take_damage(100.0, defense=50.0) == 50.0

    player.equip_item("[WOODEN_SHIELD]", "[OFF-HAND]")
    power_before_bonus = player.get_power()
    player.bonus_def = 5
    assert player.get_total_def() == 7.0
    assert player.get_power() == power_before_bonus + 5.0 * 3.0


def test_struggle_cap_growth_and_bounds():
    player = Player("1")
    player.struggle_burned_total = 0.0
    assert player.get_struggle_cap() == 15.0
    player.struggle_burned_total = 16.0
    assert player.get_struggle_cap() == 29.0
    player.struggle_burned_total = 10_000.0
    assert player.get_struggle_cap() == 100.0


def test_add_max_hp_full_heal_sync_peak_and_dead_guard():
    player = Player("1")
    player.hp_max = 100.0
    player.hp_current = 50.0
    player.peak_hp_pct_since_down = 0.0
    assert player.sync_peak_hp() == 0.5

    # Taking damage never lowers the peak since last down
    player.take_damage(20.0)
    assert player.sync_peak_hp() == 0.5

    # Positive add_max_hp heals delta and tracks bonus_hp
    player.add_max_hp(20.0, heal_delta=True, track_bonus=True)
    assert (player.hp_max, player.hp_current, player.bonus_hp) == (120.0, 50.0, 20)

    # Full heal lifts peak to 1.0
    player.full_heal()
    assert (player.hp_current, player.peak_hp_pct_since_down) == (120.0, 1.0)

    # Respec (negative delta) clamps hp_current and bonus_hp >= 0
    player.add_max_hp(-20.0, track_bonus=True)
    assert (player.hp_max, player.hp_current, player.bonus_hp) == (100.0, 100.0, 0)

    # Floor guard on hp_max >= 10.0
    player.add_max_hp(-500.0, track_bonus=True)
    assert (player.hp_max, player.hp_current, player.bonus_hp) == (10.0, 10.0, 0)

    # Permadeath [DEAD] guard: heal/full_heal/add_max_hp are no-ops
    player.status = "DEAD"
    player.hp_current = 0.0
    player.hp_max = 100.0
    player.heal(50.0)
    player.full_heal()
    player.add_max_hp(25.0, heal_delta=True, track_bonus=True)
    assert (player.status, player.hp_current, player.hp_max, player.bonus_hp) == ("DEAD", 0.0, 100.0, 0)


def test_compute_entity_power_and_enemy_get_power():
    assert compute_entity_power(85.0, 6.0, 4.5) == round(6.0 * 6.0 + 4.5 * 4.0 + 85.0 * 0.45, 1)
    enemy = Enemy("boar_1")
    enemy.hp_max, enemy.atk, enemy.defense = 85.0, 6.0, 4.5
    assert enemy.get_power() == compute_entity_power(85.0, 6.0, 4.5)
