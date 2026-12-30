"""Smaller gameplay problems found while reviewing the bot, each reproduced here."""
import sqlite3
import time
from types import SimpleNamespace

import discord
import pytest

import cogs.player as player_module
import init_db as schema
from cogs.combat import Combat
from cogs.crafting import CraftingUI
from cogs.feedback_engine import FeedbackEngineCog
from cogs.player import PlayerSetup
from cogs.quest import QuestSystem
from core.config import load_json
from core.paths import CRAFTING_FILE, ITEMS_FILE, QUESTS_FILE
from models.enemy import Enemy
from models.player import Player
from services.combat import EnemyBattleView
from tests.conftest import COMMON_ENEMY, GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

# --- Guardian ----------------------------------------------------------------------------------------------


async def test_a_fallen_guardian_stops_absorbing_attacks(make_player, make_enemy, interaction):
    await make_player("1", class_name="GUARDIAN", hp_current=0, status="DOWN", struggle_clicks=2)
    await make_player("2", class_name="WARRIOR")
    await make_enemy("wild_1", atk=10, taunted_by="1", taunt_expire=time.time() + 100)
    i = interaction("2")
    i.message, i.client = FakeMessage(1, None), FakeBot()
    await EnemyBattleView("", "wild_1", COMMON_ENEMY).attack_button(i)
    assert (await Player.create("1")).struggle_clicks == 2, "a fallen Guardian keeps the progress towards standing up"
    assert (await Player.create("2")).hp_current == 90


async def test_a_raid_boss_ignores_a_fallen_guardian(make_player, make_enemy, make_cog):
    await make_player("1", class_name="GUARDIAN", hp_current=0, status="DOWN", struggle_clicks=2)
    await make_player("2")
    await make_enemy("boss_1", atk=10, is_boss=1, boss_target_id="2", boss_next_attack=1, spawn_channel_id="700", spawn_message_id="1", taunted_by="1", taunt_expire=time.time() + 100)
    await make_cog(Combat, FakeBot(FakeChannel("700"))).raidboss_ai_loop()
    assert (await Player.create("1")).struggle_clicks == 2 and (await Player.create("2")).hp_current < 100
    assert (await Enemy.create("boss_1")).taunted_by is None


# --- Aria --------------------------------------------------------------------------------------------------


@pytest.fixture
def aria(monkeypatch):
    """Run Aria's introduction without its pauses."""
    hub = FakeChannel(HUB_ID)
    bot = FakeBot(hub)
    bot.get_guild = lambda gid: SimpleNamespace(id=gid, get_channel=bot.get_channel)
    original_sleep = player_module.asyncio.sleep

    async def no_sleep(seconds):
        await original_sleep(0)

    monkeypatch.setattr(player_module.asyncio, "sleep", no_sleep)

    async def settle():
        for task in list(player_module.asyncio.all_tasks()):
            if task is not player_module.asyncio.current_task():
                await task

    return bot, hub, settle


async def test_aria_starts_again_after_a_restart(make_cog, aria, sql):
    bot, hub, settle = aria
    sql("UPDATE worlds SET aria_intro_done = 1")
    cog = make_cog(PlayerSetup, bot)
    await cog.on_ready()
    await cog.on_ready()  # Reconnections fire it again
    await settle()
    assert sum(1 for m in hub.sent if m.view) == 1 and sql("SELECT aria_intro_done FROM worlds") == [(2,)]
    await cog.on_ready()
    await settle()
    assert sum(1 for m in hub.sent if m.view) == 1


# --- Quests ------------------------------------------------------------------------------------------------


async def test_quest_restock_survives_a_restart(make_cog, sql):
    quest = next(iter(load_json(QUESTS_FILE)))
    sql("INSERT INTO guild_quests (guild_id, quest_name, amount) VALUES (?, ?, 0)", (GUILD_ID, quest))
    amount = "SELECT amount FROM guild_quests WHERE quest_name = ?"
    sql("UPDATE worlds SET quests_restocked_at = ?", (time.time() - 100_000,))
    await make_cog(QuestSystem).quest_restock_loop()
    assert sql(amount, (quest,)) == [(1,)]
    await make_cog(QuestSystem).quest_restock_loop()
    assert sql(amount, (quest,)) == [(1,)], "a restart does not restock early"


# --- Crafting ----------------------------------------------------------------------------------------------


async def test_the_crafting_panel_is_updated_after_crafting(make_player, interaction):
    from core.ui_render import clean_item_name
    from services.hub_ui import CRAFT_CARD_FILENAME

    recipes = load_json(CRAFTING_FILE)
    name, recipe = next(iter(recipes.items()))
    player = await make_player("1", inventory=dict(recipe["materials"]))
    view = CraftingUI("1", load_json(ITEMS_FILE), recipes, player=player, selected_recipe=name)
    i = interaction("1")
    i.message = FakeMessage(1, None)
    i.edits = []

    async def _edit_original(**kwargs):
        i.edits.append(kwargs)

    i.edit_original_response = _edit_original
    await view.craft_button.callback(i)
    assert [m.kind for m in i.sent] == ["defer", "followup"] and not i.message.edits
    assert len(i.edits) == 1
    assert isinstance(i.edits[0]["view"], CraftingUI)
    assert "embed" not in i.edits[0] and "content" not in i.edits[0]
    assert i.edits[0]["attachments"][0].filename == CRAFT_CARD_FILENAME
    confirm = i.sent[1]
    assert confirm.ephemeral and confirm.embed is None and confirm.content is None
    assert isinstance(confirm.view, discord.ui.LayoutView)
    confirm_text = "\n".join(item.content for item in confirm.view.walk_children() if isinstance(item, discord.ui.TextDisplay))
    assert "CRAFTING COMPLETE" in confirm_text and clean_item_name(name) in confirm_text
    assert (await Player.create("1")).inventory.get(name, 0) >= 1


# --- The bot as a whole ------------------------------------------------------------------------------------


async def test_autocomplete_never_sends_messages(interaction):
    from main import WorldBot

    i = interaction("99")
    i.type, i.command = discord.InteractionType.autocomplete, None
    assert await WorldBot.global_interaction_check(None, i) is True and not i.sent
    i.type = discord.InteractionType.application_command
    assert await WorldBot.global_interaction_check(None, i) is False and i.sent


async def test_only_players_can_be_mentioned_by_default():
    from main import WorldBot

    mentions = WorldBot().allowed_mentions
    assert (mentions.everyone, mentions.roles, mentions.users) == (False, False, True)


async def test_errors_in_the_survivor_screen_are_reported(make_cog, monkeypatch, interaction):
    reported = []

    async def fake_dispatch(**kwargs):
        reported.append(kwargs["category"])

    for cls in (discord.ui.View, discord.ui.LayoutView, discord.ui.Modal):
        monkeypatch.setattr(cls, "on_error", cls.on_error)
    monkeypatch.setattr("cogs.feedback_engine.dispatch_anomaly", fake_dispatch)
    make_cog(FeedbackEngineCog)
    for view in (discord.ui.View(), discord.ui.LayoutView()):
        await view.on_error(interaction("1"), RuntimeError("x"), discord.ui.Button(label="x"))
    assert reported == ["UI_BUTTON_FAILURE"] * 2


# --- Schema versions ---------------------------------------------------------------------------------------


def run_sql(path, statement):
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(statement).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def test_a_new_database_has_the_current_version(tmp_path):
    path = str(tmp_path / "new.db")
    schema.init_db(path)
    schema.init_db(path)
    assert run_sql(path, "PRAGMA user_version") == [(schema.SCHEMA_VERSION,)] and len(list(tmp_path.glob("*.old-*"))) == 0


def test_a_database_without_version_is_kept_aside(tmp_path):
    path = str(tmp_path / "old.db")
    run_sql(path, "CREATE TABLE players (user_id TEXT)")
    run_sql(path, "INSERT INTO players VALUES ('1')")
    schema.init_db(path)
    backup = next(p for p in tmp_path.glob("old.db.old-*") if not p.name.endswith(("-wal", "-shm")))
    assert run_sql(str(backup), "SELECT * FROM players") == [("1",)] and run_sql(path, "SELECT * FROM players") == []


def test_later_versions_keep_the_data(tmp_path, monkeypatch):
    path = str(tmp_path / "game.db")
    schema.init_db(path)
    run_sql(path, "INSERT INTO worlds (guild_id) VALUES ('1')")
    version = schema.SCHEMA_VERSION
    monkeypatch.setitem(schema.MIGRATIONS, version, "ALTER TABLE worlds ADD COLUMN mood TEXT DEFAULT 'calm'")
    monkeypatch.setattr(schema, "SCHEMA_VERSION", version + 1)
    schema.init_db(path)
    assert run_sql(path, "SELECT guild_id, mood FROM worlds") == [("1", "calm")]
    assert run_sql(path, "PRAGMA user_version") == [(version + 1,)]


def test_a_failed_upgrade_changes_nothing(tmp_path, monkeypatch):
    path = str(tmp_path / "game.db")
    schema.init_db(path)
    version = schema.SCHEMA_VERSION
    monkeypatch.setitem(schema.MIGRATIONS, version, "ALTER TABLE worlds ADD COLUMN mood TEXT; SELECT * FROM missing_table")
    monkeypatch.setattr(schema, "SCHEMA_VERSION", version + 1)
    with pytest.raises(sqlite3.OperationalError):
        schema.init_db(path)
    assert run_sql(path, "PRAGMA user_version") == [(version,)]
    assert "mood" not in [row[1] for row in run_sql(path, "PRAGMA table_info(worlds)")]


def test_a_database_from_the_future_is_refused(tmp_path):
    path = str(tmp_path / "game.db")
    schema.init_db(path)
    run_sql(path, "PRAGMA user_version = 999")
    with pytest.raises(RuntimeError, match="999"):
        schema.init_db(path)
