"""Background loops must survive errors: discord.py stops a loop for good at the first unhandled exception."""
import inspect
import sys

import pytest
from discord.ext import tasks

from cogs.assault import AssaultCog
from cogs.combat import Combat
from cogs.feedback_engine import FeedbackEngineCog
from cogs.pet_sanctuary import PetSanctuaryCog
from cogs.quest import QuestSystem
from cogs.world import WorldSystem
from core.config import load_json
from core.paths import BOSSES_FILE
from models.enemy import Enemy
from models.player import Player
from tests.fakes import FakeBot, FakeChannel

BOSS_NAME = next(iter(load_json(BOSSES_FILE)))
COGS = [AssaultCog, Combat, FeedbackEngineCog, PetSanctuaryCog, QuestSystem, WorldSystem]
LOOPS = [(cog, name) for cog in COGS for name, value in inspect.getmembers(cog) if isinstance(value, tasks.Loop)]


def test_every_background_loop_is_covered():
    assert len(LOOPS) == 7


@pytest.mark.parametrize(("cog_class", "loop_name"), LOOPS, ids=[name for _, name in LOOPS])
async def test_a_database_error_does_not_stop_the_loop(cog_class, loop_name, make_cog, monkeypatch, caplog):
    def broken_db(*args, **kwargs):
        raise RuntimeError("database unavailable")

    cog = make_cog(cog_class)
    monkeypatch.setattr(sys.modules[cog_class.__module__], "open_db", broken_db)
    await getattr(cog, loop_name)()
    assert "database unavailable" in caplog.text


async def test_one_broken_boss_does_not_stop_the_others(make_cog, make_player, make_enemy, monkeypatch):
    await make_player("1")
    for enemy_id, channel in (("boss_a", "501"), ("boss_b", "502")):
        await make_enemy(enemy_id, BOSS_NAME, is_boss=1, atk=10, boss_target_id="1", spawn_channel_id=channel, spawn_message_id="1")
    original = Enemy.create.__func__

    async def create(cls, instance_id):
        if instance_id == "boss_a":
            raise RuntimeError("corrupt row")
        return await original(cls, instance_id)

    monkeypatch.setattr(Enemy, "create", classmethod(create))
    await make_cog(Combat, FakeBot(FakeChannel("501"), FakeChannel("502"))).raidboss_ai_loop()
    assert (await Player.create("1")).hp_current < 100


async def test_raid_boss_loop_keeps_damage_dealt_meanwhile(make_cog, make_player, make_enemy):
    await make_player("1")
    await make_enemy("boss_a", BOSS_NAME, is_boss=1, atk=10, boss_target_id="1", spawn_channel_id="501", spawn_message_id="1")

    async def players_hit_the_boss():
        boss = await Enemy.create("boss_a")
        boss.hp_current = 30
        await boss.save()

    await make_cog(Combat, FakeBot(FakeChannel("501", on_fetch=players_hit_the_boss))).raidboss_ai_loop()
    boss = await Enemy.create("boss_a")
    assert boss.hp_current == 30
    assert boss.boss_next_attack > 0
    assert (await Player.create("1")).hp_current == 90


async def test_raid_boss_loop_does_not_resurrect_a_dead_boss(make_cog, make_player, make_enemy):
    await make_player("1")
    await make_enemy("boss_a", BOSS_NAME, is_boss=1, atk=10, boss_target_id="1", spawn_channel_id="501", spawn_message_id="1")

    async def players_kill_the_boss():
        boss = await Enemy.create("boss_a")
        boss.hp_current = 0
        await boss.save()

    await make_cog(Combat, FakeBot(FakeChannel("501", on_fetch=players_kill_the_boss))).raidboss_ai_loop()
    assert not (await Enemy.create("boss_a")).is_registered
    assert (await Player.create("1")).hp_current == 100, "a dead boss does not strike"
