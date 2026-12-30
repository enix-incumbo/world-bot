"""The end of an /assault: rewards are paid at once and exactly once, the thread is closed later."""
import asyncio
import json
import time

import pytest

from cogs.assault import AssaultCog
from cogs.combat import Combat
from core.config import load_json
from core.paths import ASSAULTS_FILE
from models.enemy import Enemy
from models.player import Player
from services import assault
from services.assault import finish_assault
from tests.conftest import GUILD_ID
from tests.fakes import FakeBot, FakeChannel

THREAD = "700"
ZONE, LAIR = next((zone, lair) for zone, lairs in load_json(ASSAULTS_FILE).items() for lair in lairs)


@pytest.fixture
def make_assault(make_player, sql):
    async def factory(thread_id=THREAD, users=("1", "2"), expire_in=600.0):
        for uid in users:
            await make_player(uid, class_name="WARRIOR", bonus_atk=500, active_assault_thread_id=thread_id, target=f"assault_boss_{thread_id}")
        sql(
            """INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, damage_map_json, boss_instance_id, started_at, expire_time)
               VALUES (?, ?, ?, ?, 'PARTY', 2, ?, ?, ?, ?, ?)""",
            (thread_id, GUILD_ID, ZONE, LAIR, json.dumps(users), json.dumps(dict.fromkeys(users, 50)), f"assault_boss_{thread_id}", time.time(), time.time() + expire_in),
        )
        return FakeChannel(thread_id)

    return factory


async def test_victory_pays_at_once_and_closes_the_thread_later(make_assault, sql, monkeypatch):
    thread = await make_assault()
    monkeypatch.setattr(assault, "VICTORY_THREAD_CLOSE_SEC", 0.2, raising=False)
    await asyncio.wait_for(finish_assault(FakeBot(thread), THREAD, "VICTORY"), 5)

    for uid in ("1", "2"):
        player = await Player.create(uid)
        assert player.inventory["[ESSENCE]"] > 0 and player.exp_current > 0
        assert (player.active_assault_thread_id, player.target) == (None, None)
    assert sql("SELECT count(*) FROM active_assaults") == [(0,)]
    assert thread.sent and not thread.deleted, "players need time to read the summary"
    await asyncio.sleep(0.4)
    assert thread.deleted


async def test_two_simultaneous_endings_pay_once(make_assault):
    thread = await make_assault(users=("1",))
    bot = FakeBot(thread)
    await asyncio.wait_for(asyncio.gather(*(finish_assault(bot, THREAD, "VICTORY") for _ in range(3))), 5)
    assert len(thread.sent) == 1


async def test_a_crash_while_paying_loses_nothing(make_assault, sql, monkeypatch):
    bot = FakeBot(await make_assault())
    original = Player.save

    async def save(self, *args, **kwargs):
        if self.user_id == "2":
            raise RuntimeError("crash")
        await original(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Player, "save", save)
        with pytest.raises(RuntimeError):
            await finish_assault(bot, THREAD, "VICTORY")
    assert (await Player.create("1")).exp_current == 0
    assert sql("SELECT count(*) FROM active_assaults") == [(1,)]

    await asyncio.wait_for(finish_assault(bot, THREAD, "VICTORY"), 5)
    assert (await Player.create("1")).exp_current > 0


async def test_killing_the_boss_with_a_skill_answers_the_player(make_assault, make_enemy, make_cog, interaction):
    thread = await make_assault()
    boss = await make_enemy(f"assault_boss_{THREAD}", is_boss=2, hp_current=5, dungeon_thread_id=THREAD, spawn_channel_id=THREAD)
    cog = make_cog(Combat, FakeBot(thread))
    i = interaction("1", channel_id=THREAD)
    await asyncio.wait_for(cog.slay_slash.callback(cog, i, boss.instance_id), 5)
    assert "eliminated" in i.text
    assert not (await Enemy.create(boss.instance_id)).is_registered
    assert (await Player.create("2")).inventory["[ESSENCE]"] > 0


async def test_monitor_ends_every_expired_assault_in_one_pass(make_assault, make_cog, sql):
    threads = [await make_assault("701", ("1",), expire_in=-1), await make_assault("702", ("2",), expire_in=-1)]
    await asyncio.wait_for(make_cog(AssaultCog, FakeBot(*threads)).assault_monitor_loop(), 5)
    assert sql("SELECT count(*) FROM active_assaults") == [(0,)]
