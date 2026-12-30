"""What keeps the bot responsive with many servers and players."""
import asyncio
import gc
import json
import os

import pytest

import core.database
import core.locks
import core.tasks
from cogs.pet_sanctuary import PetSanctuaryCog
from core.config import load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.tasks import for_each
from models.pet import PlayerPet
from services.survivor import finish_pet_run
from tests.conftest import GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage
from tests.test_multiplayer_flows import PET_ID, STAGE_ID


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.json"

    def write(text):
        path.write_text(text, encoding="utf-8")
        write.stamp += 1
        os.utime(path, (write.stamp, write.stamp))

    write.stamp = 1_000_000
    write.path = str(path)
    return write


def test_a_catalog_is_read_again_only_when_it_changes(catalog):
    catalog('{"a": 1}')
    first = load_json(catalog.path)
    assert load_json(catalog.path) is first
    catalog('{"a": 2}')
    assert load_json(catalog.path) == {"a": 2}


def test_a_typo_keeps_the_last_good_catalog(catalog, caplog):
    catalog('{"a": 1}')
    load_json(catalog.path)
    catalog('{"a": ')
    assert load_json(catalog.path) == load_json(catalog.path) == {"a": 1}
    assert caplog.text.count("JSON catalog is corrupt") == 1


def test_unused_locks_are_forgotten():
    lock = get_entity_lock("enemy_x")
    assert get_entity_lock("enemy_x") is lock
    del lock
    gc.collect()
    assert "enemy_x" not in core.locks._ENTITY_LOCKS


async def test_a_lock_in_use_is_never_replaced():
    running, most = 0, 0

    async def work():
        nonlocal running, most
        async with get_entity_lock("enemy_x"):
            running += 1
            most = max(most, running)
            gc.collect()
            await asyncio.sleep(0)
            running -= 1

    await asyncio.gather(*(work() for _ in range(5)))
    assert most == 1


async def test_for_each_respects_its_limit():
    running, most, done = 0, 0, []

    async def handler(item):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        if item == 2:
            raise RuntimeError("one broken item")
        done.append(item)

    await for_each(range(9), handler, limit=3)
    assert most == 3 and sorted(done) == [0, 1, 3, 4, 5, 6, 7, 8]


# --- Survivor ----------------------------------------------------------------------------------------------


class RunChannel(FakeChannel):
    """A Survivor thread that records what its message shows. Edits wait while `gate` is closed."""

    def __init__(self, channel_id):
        super().__init__(channel_id)
        self.gate = asyncio.Event()
        self.gate.set()
        self.shown = []
        self.waiting = 0

    def get_partial_message(self, message_id):
        channel = self

        class Message(FakeMessage):
            async def edit(self, **kwargs):
                channel.waiting += 1
                await channel.gate.wait()
                channel.waiting -= 1
                channel.shown.append(kwargs["view"])

            async def delete(self, delay=None):
                pass

        return Message(message_id, channel)

    async def fetch_message(self, message_id):
        return self.get_partial_message(message_id)


@pytest.fixture
def runs(make_player, sql, make_cog):
    async def factory(count):
        channels = [RunChannel(str(800 + n)) for n in range(count)]
        for n, channel in enumerate(channels):
            await make_player(str(n + 1))
            await PlayerPet.unlock_or_duplicate(str(n + 1), PET_ID)
            sql(
                "INSERT INTO active_pet_runs (thread_id, user_id, guild_id, pet_id, stage_id, run_seconds, pet_hp_current, pet_hp_max, run_message_id, "
                "last_tick_time) VALUES (?, ?, ?, ?, ?, 60, 5000, 5000, '1', 1)",
                (str(channel.id), str(n + 1), GUILD_ID, PET_ID, STAGE_ID),
            )
        return make_cog(PetSanctuaryCog, FakeBot(*channels)), channels

    return factory


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


def buttons(view):
    return [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]


async def test_a_slow_screen_does_not_stop_any_run(runs, sql):
    cog, (slow, fast) = await runs(2)
    slow.gate.clear()
    async with asyncio.timeout(5):
        for _ in range(3):
            sql("UPDATE active_pet_runs SET is_paused = 0, exp_current = 0, last_tick_time = 1")
            await cog.survivor_ticker_loop()
    assert [r[0] >= 78 for r in sql("SELECT run_seconds FROM active_pet_runs")] == [True, True]
    await until(lambda: fast.shown)
    assert slow.waiting == 1 and slow.shown == [], "one update at a time for each run"
    slow.gate.set()
    await until(lambda: not core.tasks._BACKGROUND_TASKS)


async def test_the_level_up_cards_always_appear(runs, sql):
    cog, (channel,) = await runs(1)
    channel.gate.clear()
    await cog.survivor_ticker_loop()
    await until(lambda: channel.waiting == 1)
    sql("UPDATE active_pet_runs SET exp_current = 1e6, is_paused = 0")
    await cog.survivor_ticker_loop()  # Pauses on the cards while the previous screen is still being sent
    assert sql("SELECT is_paused FROM active_pet_runs") == [(1,)]
    channel.gate.set()
    choices = json.loads(sql("SELECT pending_choices_json FROM active_pet_runs")[0][0])
    await until(lambda: channel.shown and any(choices[0] in b for b in buttons(channel.shown[-1])))
    await until(lambda: not core.tasks._BACKGROUND_TASKS)


async def test_a_late_update_never_covers_the_final_report(runs):
    cog, (channel,) = await runs(1)
    channel.gate.clear()
    await cog.survivor_ticker_loop()
    await until(lambda: channel.waiting == 1)
    end = asyncio.create_task(finish_pet_run(cog.bot, "800", "ABORT"))
    await asyncio.sleep(0.1)
    await cog.survivor_ticker_loop()
    channel.gate.set()
    await end
    await until(lambda: not core.tasks._BACKGROUND_TASKS)
    assert type(channel.shown[-1]).__name__ == "RunReportView"


# --- Database connections ----------------------------------------------------------------------------------


async def test_connections_are_reused_but_never_shared():
    async with open_db() as first:
        async with open_db() as second:
            assert first is not second
    async with open_db() as again:
        assert again in (first, second)


async def test_uncommitted_changes_do_not_leak_into_the_next_use(sql):
    async with open_db() as db:
        await db.execute("UPDATE worlds SET cave_unlocked = 1")
    assert len(core.database._IDLE_CONNECTIONS) == 1
    async with transaction() as again:
        assert again is db
    assert sql("SELECT cave_unlocked FROM worlds") == [(0,)]


async def test_a_connection_that_failed_is_not_reused():
    with pytest.raises(RuntimeError):
        async with open_db():
            raise RuntimeError("crash")
    assert core.database._IDLE_CONNECTIONS == []


async def test_a_reused_connection_sees_the_changes_of_others(sql):
    for value in (1, 2):
        sql("UPDATE worlds SET heart_hp_current = ?", (value,))
        async with open_db() as db:
            async with db.execute("SELECT heart_hp_current FROM worlds") as cur:
                assert (await cur.fetchone())[0] == value


async def test_idle_connections_are_limited():
    async def use():
        async with open_db():
            await asyncio.sleep(0.05)

    await asyncio.gather(*(use() for _ in range(15)))
    assert len(core.database._IDLE_CONNECTIONS) == core.database.MAX_IDLE_CONNECTIONS
