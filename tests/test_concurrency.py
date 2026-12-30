"""Overlapping operations must not lose data, pay twice or block each other."""
import asyncio
import random
import time

import pytest

from cogs import feedback_engine
from cogs.building import BuildingView
from cogs.combat import Combat
from cogs.feedback_engine import FeedbackEngineCog
from core.config import load_json
from core.locks import get_entity_lock
from core.paths import QUESTS_FILE
from models.enemy import Enemy
from models.player import Player
from tests.conftest import GUILD_ID
from tests.fakes import FakeMessage

KILL_QUEST, KILL_QUEST_DATA = next((name, q) for name, q in load_json(QUESTS_FILE).items() if q.get("req_type") == "kill")


@pytest.fixture
def party_quest(make_player, sql):
    """Two party members one kill away from completing the same quest."""

    async def setup():
        sql("INSERT INTO parties (party_id, party_name, leader_id) VALUES ('p', 'Party', '1')")
        for uid in ("1", "2"):
            await make_player(uid, party_id="p")
            sql("INSERT INTO player_quests (user_id, quest_name, progress, status) VALUES (?, ?, ?, 1)", (uid, KILL_QUEST, KILL_QUEST_DATA["req_amount"] - 1))

    return setup


# --- Locks -------------------------------------------------------------------------------------------------


async def test_watchdog_reports_a_long_held_lock_without_opening_it(make_cog, monkeypatch):
    reported = []

    async def fake_dispatch(**kwargs):
        reported.append(kwargs["category"])

    monkeypatch.setattr(feedback_engine, "dispatch_anomaly", fake_dispatch)
    cog = make_cog(FeedbackEngineCog)

    async with get_entity_lock("player_1") as lock:
        lock.acquired_at = time.time() - 60
        await cog.watchdog_loop()
        await cog.watchdog_loop()
        assert reported == ["LOCK_TIMEOUT"], "one report per hold, not one per minute"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(get_entity_lock("player_1").acquire(), 0.05)


async def test_lock_players_never_deadlocks():
    from core.locks import lock_players

    async def use(*ids):
        for _ in range(20):
            async with lock_players(*ids):
                await asyncio.sleep(0)

    await asyncio.wait_for(asyncio.gather(use("1", "2"), use("2", "1"), use("2", "2", "1")), 5)


async def test_transaction_rolls_back_on_error(sql):
    from core.database import transaction

    with pytest.raises(RuntimeError):
        async with transaction() as db:
            await db.execute("UPDATE worlds SET cave_unlocked = 1")
            raise RuntimeError
    assert sql("SELECT cave_unlocked FROM worlds") == [(0,)]


# --- Saves -------------------------------------------------------------------------------------------------


async def test_a_stale_player_copy_does_not_undo_other_changes(make_player):
    await make_player("1")
    stale = await Player.create("1")

    fresh = await Player.create("1")
    fresh.add_exp(5)
    fresh.add_item("[WOOD]", "[MATERIAL]", 3)
    fresh.active_explore_thread_id = "77"
    await fresh.save()

    stale.sanctuary_thread_id = "55"
    await stale.save()

    player = await Player.create("1")
    assert (player.exp_current, player.inventory, player.active_explore_thread_id) == (5, {"[WOOD]": 3}, "77")
    assert player.sanctuary_thread_id == "55"


async def test_consecutive_saves_of_the_same_object_all_count(make_player):
    player = await make_player("1")
    for amount in (1, 2, -3):
        player.exp_current += amount
        await player.save()
        assert (await Player.create("1")).exp_current == player.exp_current


async def test_a_stale_enemy_copy_does_not_heal_or_resurrect_it(make_enemy):
    await make_enemy("wild_1")
    stale = await Enemy.create("wild_1")

    fresh = await Enemy.create("wild_1")
    fresh.take_damage(40)
    await fresh.save()
    stale.boss_next_attack = 123
    await stale.save()
    assert (await Enemy.create("wild_1")).hp_current == 60

    fresh.hp_current = 0
    await fresh.save()
    stale.boss_next_attack = 456
    await stale.save()
    assert not (await Enemy.create("wild_1")).is_registered


# --- Rewards -----------------------------------------------------------------------------------------------


async def test_crossed_kills_do_not_block_each_other(make_player, make_enemy, make_cog, interaction, sql):
    for uid in ("1", "2"):
        await make_player(uid, class_name="WARRIOR", bonus_atk=100)
    for enemy_id in ("wild_a", "wild_b"):
        await make_enemy(enemy_id, hp_current=10)
        for uid in ("1", "2"):
            sql("INSERT INTO enemy_damage_logs (instance_id, user_id, damage) VALUES (?, ?, 50)", (enemy_id, uid))

    cog = make_cog(Combat)
    first, second = interaction("1"), interaction("2")
    await asyncio.wait_for(
        asyncio.gather(cog.slay_slash.callback(cog, first, "wild_a"), cog.slay_slash.callback(cog, second, "wild_b")), 8
    )
    assert "eliminated" in first.text and "eliminated" in second.text
    assert sql("SELECT count(*) FROM active_enemies") == [(0,)]
    exp = [(await Player.create(uid)).exp_current for uid in ("1", "2")]
    assert min(exp) > 0 and exp[0] == pytest.approx(exp[1], abs=0.05), "both contributed equally to both kills"


async def test_kill_rewards_are_shared_by_damage(make_player, make_enemy, make_cog, interaction, sql, monkeypatch):
    monkeypatch.setattr(random, "randint", lambda low, high: high)
    await make_player("1", class_name="WARRIOR", bonus_atk=5)
    await make_player("2", target="wild_1")
    enemy = await make_enemy("wild_1", hp_current=10)
    sql("INSERT INTO enemy_damage_logs (instance_id, user_id, damage) VALUES ('wild_1', '2', 90)")
    cog = make_cog(Combat)
    await cog.slay_slash.callback(cog, interaction("1"), enemy.instance_id)

    killer, helper = await Player.create("1"), await Player.create("2")
    assert helper.exp_current == pytest.approx(killer.exp_current * 9, rel=0.1) and killer.exp_current > 0
    assert helper.target is None
    assert killer.slay_last_used > 0


async def test_party_quest_is_paid_once(party_quest):
    await party_quest()

    async def kill(uid):
        async with get_entity_lock(f"player_{uid}"):
            player = await Player.create(uid)
            await player.progress_quest("kill", KILL_QUEST_DATA["req_target"])
            await player.save()
        if hasattr(player, "pay_party_members"):
            await player.pay_party_members()

    await asyncio.gather(kill("1"), kill("2"))
    total = sum([(await Player.create(uid)).exp_current for uid in ("1", "2")])
    assert total == KILL_QUEST_DATA["reward_exp"]


async def test_party_quest_reward_waits_for_a_busy_member(party_quest):
    await party_quest()

    async def member_two_gathers():
        async with get_entity_lock("player_2"):
            player = await Player.create("2")
            await asyncio.sleep(0.3)
            player.add_exp(1000)
            await player.save()

    async def member_one_kills():
        await asyncio.sleep(0.05)
        async with get_entity_lock("player_1"):
            player = await Player.create("1")
            await player.progress_quest("kill", KILL_QUEST_DATA["req_target"])
            await player.save()
        if hasattr(player, "pay_party_members"):
            await player.pay_party_members()

    await asyncio.gather(member_two_gathers(), member_one_kills())
    assert (await Player.create("2")).exp_current == 1000 + KILL_QUEST_DATA["reward_exp"] // 2


# --- Operations on several tables --------------------------------------------------------------------------


async def test_donation_is_all_or_nothing(make_player, interaction, sql, monkeypatch):
    await make_player("1", inventory={"[WOOD]": 5})

    async def broken_save(self, *args, **kwargs):
        raise RuntimeError("crash between the two writes")

    view = BuildingView(GUILD_ID, "[STORAGE]", "[WOOD]", 50)
    i = interaction("1")
    i.message = FakeMessage(1, None)
    with monkeypatch.context() as m:
        m.setattr(Player, "save", broken_save)
        with pytest.raises(RuntimeError):
            await view._handle_donation(i, 5)

    assert (await Player.create("1")).inventory == {"[WOOD]": 5}
    assert sum(row[0] for row in sql("SELECT current_progress FROM server_buildings")) == 0
