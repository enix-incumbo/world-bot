"""Shared fixtures. The database path is redirected before any project module is imported."""
import json
import os
import sqlite3
import tempfile
from pathlib import Path

_TMP_DIR = tempfile.TemporaryDirectory(prefix="world_bot_tests_", ignore_cleanup_errors=True)
os.environ["WORLD_BOT_DB"] = str(Path(_TMP_DIR.name) / "test.db")

import pytest  # noqa: E402
from discord.ext import tasks  # noqa: E402

from core.config import _JSON_CACHE, load_json  # noqa: E402
from core.database import close_idle_connections  # noqa: E402
from core.locks import _ENTITY_LOCKS  # noqa: E402
from core.paths import DB_FILE, ENEMIES_FILE  # noqa: E402
from core.telemetry import _ACTIVE_PLAYTESTS  # noqa: E402
from init_db import init_db  # noqa: E402
from models.enemy import Enemy  # noqa: E402
from models.player import Player  # noqa: E402
from services.anomalies import _RECENT_ALERTS  # noqa: E402
from services.combat import _LAST_EMBED_EDIT  # noqa: E402
from tests.fakes import FakeBot, FakeInteraction  # noqa: E402

COMMON_ENEMY = next(name for name, e in load_json(ENEMIES_FILE).items() if e.get("exp_drop", 0) > 0)
GUILD_ID = "1000"
HUB_ID = "2000"
FOREST_ID = "2001"


@pytest.fixture(autouse=True)
def database():
    """Give every test an empty database with the real schema, plus one initialized World."""
    assert DB_FILE == os.environ["WORLD_BOT_DB"], "Tests must never touch the real database"
    for suffix in ("", "-wal", "-shm"):
        Path(DB_FILE + suffix).unlink(missing_ok=True)
    init_db()
    conn = sqlite3.connect(DB_FILE)
    conn.execute("INSERT INTO worlds (guild_id, hub_channel_id) VALUES (?, ?)", (GUILD_ID, HUB_ID))
    conn.commit()
    conn.close()
    _ENTITY_LOCKS.clear()
    _LAST_EMBED_EDIT.clear()  # Otherwise a hit on "wild_1" in one test delays the message edits of the next
    _ACTIVE_PLAYTESTS.clear()
    _RECENT_ALERTS.clear()
    yield DB_FILE


@pytest.fixture(autouse=True)
async def close_database(database):
    """The next test deletes the database file: no connection may stay open."""
    yield
    await close_idle_connections()


@pytest.fixture(autouse=True)
def isolate_playtest_mode(request, monkeypatch):
    """Force PLAYTEST_MODE=false for deterministic tests unless marked repo_playtest_config."""
    if request.node.get_closest_marker("repo_playtest_config"):
        monkeypatch.delenv("PLAYTEST_MODE", raising=False)
    else:
        monkeypatch.setenv("PLAYTEST_MODE", "false")


@pytest.fixture(autouse=True)
def catalogs_stay_untouched():
    """load_json() gives everybody the same copy: fail the test whose code modified it."""
    yield
    for path, (_, data) in _JSON_CACHE.items():
        if Path(path).is_relative_to(Path(__file__).parent.parent):
            assert data == json.loads(Path(path).read_text(encoding="utf-8")), f"{Path(path).name} was modified in memory"


@pytest.fixture
def make_player():
    """Create and save a registered player: `await make_player("1", class_name="WIZARD")`."""

    async def factory(user_id: str = "1", **attrs) -> Player:
        player = Player(user_id)
        player.nickname = f"Player{user_id}"
        player.home_guild_id = GUILD_ID
        for name, value in attrs.items():
            assert hasattr(player, name), f"Unknown Player attribute: {name}"
            setattr(player, name, value)
        await player.save()
        return await Player.create(user_id)

    return factory


@pytest.fixture
def interaction():
    """Build a fake Discord interaction, by default in the #forest channel."""

    def factory(user_id: str = "1", channel_id: str = FOREST_ID, channel_name: str = "forest", **kwargs) -> FakeInteraction:
        return FakeInteraction(user_id=user_id, guild_id=GUILD_ID, channel_id=channel_id, channel_name=channel_name, **kwargs)

    return factory


@pytest.fixture
def make_enemy():
    """Create and save an enemy: `await make_enemy("wild_1", hp_current=5)`."""

    async def factory(instance_id: str = "wild_1", nickname: str = COMMON_ENEMY, **attrs) -> Enemy:
        enemy = Enemy(instance_id)
        enemy.nickname, enemy.hp_max, enemy.hp_current, enemy.guild_id = nickname, 100.0, 100.0, GUILD_ID
        for name, value in attrs.items():
            assert hasattr(enemy, name), f"Unknown Enemy attribute: {name}"
            setattr(enemy, name, value)
        await enemy.save()
        return await Enemy.create(instance_id)

    return factory


@pytest.fixture
def make_cog(monkeypatch):
    """Build a cog without starting its background loops; a test runs one iteration with `await cog.some_loop()`."""
    monkeypatch.setattr(tasks.Loop, "start", lambda self, *args, **kwargs: None)
    return lambda cog_class, bot=None: cog_class(bot or FakeBot())


@pytest.fixture
def sql():
    """Run one statement on the test database: `sql("SELECT ...", args)`."""

    def run(statement: str, args: tuple = ()) -> list:
        conn = sqlite3.connect(DB_FILE)
        try:
            rows = conn.execute(statement, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    return run
