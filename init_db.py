import logging
import os
import sqlite3
import time

from core.paths import DB_FILE

logger = logging.getLogger(__name__)


SCHEMA_VERSION = 2

# MIGRATIONS[n] is the SQL script that upgrades a database from version n to n + 1. When the schema changes:
# update the CREATE TABLE below, add the script here and increase SCHEMA_VERSION.
MIGRATIONS: dict[int, str] = {
    1: """
    ALTER TABLE players ADD COLUMN agency_unlocked INTEGER DEFAULT 0;
    ALTER TABLE players ADD COLUMN agency_key TEXT DEFAULT 'BASE';
    ALTER TABLE players ADD COLUMN agency_mode TEXT DEFAULT 'AUTO';
    ALTER TABLE players ADD COLUMN struggle_current REAL DEFAULT 0.0;
    ALTER TABLE players ADD COLUMN struggle_burned_total REAL DEFAULT 0.0;
    ALTER TABLE players ADD COLUMN bonus_def INTEGER DEFAULT 0;
    ALTER TABLE players ADD COLUMN bonus_hp INTEGER DEFAULT 0;
    ALTER TABLE players ADD COLUMN peak_hp_pct_since_down REAL DEFAULT 1.0;
    ALTER TABLE players ADD COLUMN agency_temp_focus TEXT DEFAULT NULL;
    ALTER TABLE worlds ADD COLUMN agency_role_id TEXT DEFAULT NULL
    """,
}


def _set_aside(db_file: str) -> str:
    """Rename a database (with its WAL files) so that a new one can be created. Nothing is deleted."""
    backup = f"{db_file}.old-{time.strftime('%Y%m%d-%H%M%S')}"
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_file + suffix):
            os.replace(db_file + suffix, backup + suffix)
    return backup


def _connect(db_file: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


def init_db(db_file: str = DB_FILE):
    """Create the database, or bring an existing one up to SCHEMA_VERSION."""
    conn = _connect(db_file)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    is_empty = conn.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0] == 0

    if version > SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(f"{db_file} has schema version {version}, but this code only knows up to {SCHEMA_VERSION}. Update the bot.")

    if version == 0 and not is_empty:
        # Playtest databases older than schema versions are not converted
        conn.close()
        backup = _set_aside(db_file)
        logger.warning("The database predates schema versions: moved to %s, starting from an empty one", backup)
        conn = _connect(db_file)
    elif 0 < version < SCHEMA_VERSION:
        for step in range(version, SCHEMA_VERSION):
            conn.executescript(f"BEGIN; {MIGRATIONS[step]}; PRAGMA user_version = {step + 1}; COMMIT;")
            logger.info("Database upgraded to schema version %d", step + 1)

    cursor = conn.cursor()

    # 1. Players Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS players (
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
        pending_level_ups INTEGER DEFAULT 0, -- Level-up rewards still to be chosen
        agency_unlocked INTEGER DEFAULT 0,
        agency_key TEXT DEFAULT 'BASE',
        agency_mode TEXT DEFAULT 'AUTO',
        struggle_current REAL DEFAULT 0.0,
        struggle_burned_total REAL DEFAULT 0.0,
        bonus_def INTEGER DEFAULT 0,
        bonus_hp INTEGER DEFAULT 0,
        peak_hp_pct_since_down REAL DEFAULT 1.0,
        agency_temp_focus TEXT DEFAULT NULL
    );
    ''')

    # 2. Active Enemies Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS active_enemies (
        instance_id TEXT PRIMARY KEY,
        nickname TEXT,
        rarity TEXT DEFAULT 'Common',
        hp_current REAL,
        hp_max REAL,
        atk REAL,
        def REAL,
        taunted_by TEXT,
        taunt_expire REAL DEFAULT 0,
        is_boss INTEGER DEFAULT 0,
        boss_next_attack REAL DEFAULT 0,
        boss_target_id TEXT,
        spawn_channel_id TEXT,
        spawn_message_id TEXT,
        spawn_time REAL DEFAULT 0,
        despawn_at REAL DEFAULT NULL, -- NULL: never leaves on its own
        guild_id TEXT DEFAULT NULL,
        dungeon_thread_id TEXT DEFAULT NULL
    );
    ''')

    # 3. Parties Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS parties (
        party_id TEXT PRIMARY KEY,
        party_name TEXT UNIQUE,
        leader_id TEXT,
        active_dungeon_thread_id TEXT DEFAULT NULL,
        guild_id TEXT DEFAULT NULL
    );
    ''')

    # 4. Worlds Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS worlds (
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
        aria_intro_done INTEGER DEFAULT 0, -- 1: started, 2: finished
        help_unlocked INTEGER DEFAULT 0,
        aria_attacked_state INTEGER DEFAULT 0,
        forest_join_users_json TEXT DEFAULT '[]',
        quests_restocked_at REAL DEFAULT 0,
        agency_role_id TEXT DEFAULT NULL
    );
    ''')

    # 5. Auto-Attack Counter Logs
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS enemy_attack_logs (
        instance_id TEXT,
        user_id TEXT,
        attacks_used INTEGER DEFAULT 0,
        PRIMARY KEY (instance_id, user_id)
    );
    ''')

    # 6. Server Buildings Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS server_buildings (
        guild_id TEXT,
        building_name TEXT,
        current_progress INTEGER DEFAULT 0,
        is_completed INTEGER DEFAULT 0,
        building_message_id TEXT DEFAULT NULL,
        PRIMARY KEY (guild_id, building_name)
    );
    ''')

    # 7. Public Guild Quests Stock Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS guild_quests (
        guild_id TEXT,
        quest_name TEXT,
        amount INTEGER DEFAULT 1,
        PRIMARY KEY (guild_id, quest_name)
    );
    ''')

    # 8. Individual & Party Quest Tracking Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS player_quests (
        user_id TEXT,
        quest_name TEXT,
        progress INTEGER DEFAULT 0,
        status INTEGER DEFAULT 1, -- 0: Pending Party Invite, 1: Active, 2: Completed
        shared_by TEXT,
        PRIMARY KEY (user_id, quest_name)
    );
    ''')

    # 9. Unlocked NPCs per World
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS unlocked_npcs (
        guild_id TEXT,
        npc_name TEXT,
        PRIMARY KEY (guild_id, npc_name)
    );
    ''')

    # 10. Private NPC Dialogue Threads
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS npc_threads (
        guild_id TEXT,
        user_id TEXT,
        npc_name TEXT,
        thread_id TEXT,
        dialogue_state TEXT DEFAULT 'start',
        PRIMARY KEY (guild_id, user_id, npc_name)
    );
    ''')

    # 11. Dungeon Instances Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS dungeon_instances (
        thread_id TEXT PRIMARY KEY,
        dungeon_type TEXT,
        current_floor INTEGER DEFAULT 1,
        current_room_name TEXT,
        path_history TEXT,
        guild_id TEXT DEFAULT NULL,
        allowed_players TEXT DEFAULT '[]',
        room_cleared INTEGER DEFAULT 0,
        expire_time REAL DEFAULT 0
    );
    ''')

    # 12. Mass Expedition Instances Table (/expedition)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS expedition_instances (
        guild_id TEXT PRIMARY KEY,
        channel_id TEXT,
        status TEXT DEFAULT 'RECRUITING', -- RECRUITING, then ACTIVE
        start_time REAL DEFAULT 0,
        end_time REAL DEFAULT 0,
        current_stage INTEGER DEFAULT 0,
        stage_end REAL DEFAULT 0, -- When the recruitment or the current stage ends
        participants TEXT DEFAULT '[]',
        stage_data TEXT DEFAULT '{}'
    );
    ''')

    # 13. Player Pet Collection (PET SANCTUARY ENGINE)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS player_pets (
        user_id TEXT,
        pet_id TEXT,
        level INTEGER DEFAULT 1,
        upgrades_json TEXT DEFAULT '{}',
        is_active INTEGER DEFAULT 0,
        soul_dust INTEGER DEFAULT 0,
        PRIMARY KEY (user_id, pet_id)
    );
    ''')

    # 14. Active Pet Survivor Runs (10m Live Ticker)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS active_pet_runs (
        thread_id TEXT PRIMARY KEY,
        user_id TEXT,
        guild_id TEXT,
        pet_id TEXT,
        stage_id TEXT,
        run_seconds INTEGER DEFAULT 0,
        pet_hp_current REAL,
        pet_hp_max REAL,
        kills_count INTEGER DEFAULT 0,
        soul_dust_earned INTEGER DEFAULT 0,
        exp_current REAL DEFAULT 0,
        run_level INTEGER DEFAULT 1,
        active_perks_json TEXT DEFAULT '[]',
        pending_choices_json TEXT DEFAULT '[]',
        is_paused INTEGER DEFAULT 0,
        pause_start_time REAL DEFAULT 0,
        afk_warned INTEGER DEFAULT 0,
        boss_active INTEGER DEFAULT 0,
        boss_hp_current REAL DEFAULT 0,
        boss_hp_max REAL DEFAULT 0,
        boss_elapsed_sec INTEGER DEFAULT 0,
        run_message_id TEXT DEFAULT NULL,
        last_log TEXT DEFAULT '',
        last_tick_time REAL DEFAULT 0,
        afk_warning_message_id TEXT DEFAULT NULL
    );
    ''')

    # 15. Collective World Purification Milestones
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS world_purifications (
        guild_id TEXT,
        stage_id TEXT,
        clears_count INTEGER DEFAULT 0,
        is_unlocked INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, stage_id)
    );
    ''')

    # 16. Playtest Sessions Registry (ULTIMATE FEEDBACK-ENGINE)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS playtest_sessions (
        session_id TEXT PRIMARY KEY,
        session_name TEXT,
        guild_id TEXT,
        started_at REAL,
        ended_at REAL,
        is_active INTEGER DEFAULT 1
    );
    ''')

    # 17. Raw Telemetry Event Buffer
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS telemetry_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        event_type TEXT,
        user_id TEXT,
        payload_json TEXT,
        timestamp REAL
    );
    ''')

    # 18. UI/UX & System Anomaly Log
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS anomalies_log (
        anomaly_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        category TEXT,
        component_origin TEXT,
        user_id TEXT,
        error_message TEXT,
        traceback_short TEXT,
        timestamp REAL
    );
    ''')

    # 19. Qualitative Feedback & Developer Notes
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS playtest_feedbacks (
        feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        is_dev_note INTEGER DEFAULT 0,
        user_id TEXT,
        category TEXT,
        rating INTEGER,
        notes TEXT,
        player_context_json TEXT,
        timestamp REAL
    );
    ''')

    # 20. Active Rapid Assaults Table (/assault 5-10m)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS active_assaults (
        thread_id TEXT PRIMARY KEY,
        guild_id TEXT,
        zone TEXT,
        lair_id TEXT,
        mode TEXT DEFAULT 'SOLO',
        phase INTEGER DEFAULT 1,
        leader_id TEXT,
        participants_json TEXT DEFAULT '[]',
        damage_map_json TEXT DEFAULT '{}',
        mob_damage_map_json TEXT DEFAULT '{}',
        boss_instance_id TEXT DEFAULT NULL,
        started_at REAL DEFAULT 0,
        expire_time REAL DEFAULT 0,
        total_power REAL DEFAULT 0,
        recommended_power REAL DEFAULT 0
    );
    ''')

    # 21. NPC Blacklist (Players who attacked Aria / NPCs)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS npc_blacklist (
        guild_id TEXT,
        npc_name TEXT,
        user_id TEXT,
        timestamp REAL DEFAULT 0,
        PRIMARY KEY (guild_id, npc_name, user_id)
    );
    ''')

    # 22. Per-Enemy Damage Logs (Proportional % EXP & [ESSENCE] Split)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS enemy_damage_logs (
        instance_id TEXT,
        user_id TEXT,
        damage REAL DEFAULT 0,
        PRIMARY KEY (instance_id, user_id)
    );
    ''')

    # 23. Active Public Wild [EVENTS] Threads in #forest and #cave
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS active_wild_events (
        thread_id TEXT PRIMARY KEY,
        guild_id TEXT,
        channel_id TEXT,
        zone TEXT,
        event_id TEXT,
        event_name TEXT,
        mob_name TEXT,
        participants_json TEXT DEFAULT '[]',
        started_at REAL DEFAULT 0,
        expire_time REAL DEFAULT 0,
        announce_message_id TEXT DEFAULT NULL
    );
    ''')

    # 24. Active 2-Hour Explorations Table (Restart Recovery for /explore)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS active_explorations (
        thread_id TEXT PRIMARY KEY,
        guild_id TEXT,
        channel_id TEXT,
        zone TEXT,
        party_id TEXT DEFAULT NULL,
        participants_json TEXT DEFAULT '[]',
        started_at REAL DEFAULT 0,
        event_time REAL DEFAULT 0,
        expire_time REAL DEFAULT 0,
        event_triggered INTEGER DEFAULT 0
    );
    ''')

    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    conn.close()
    logger.info("Database ready: %s", db_file)


if __name__ == "__main__":
    init_db()
