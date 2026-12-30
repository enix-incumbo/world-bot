"""The expedition must survive restarts, keep its enemies and punish everybody exactly once per stage."""
import asyncio
import json
import time
from types import SimpleNamespace

import discord
import pytest

import services.expedition as expedition
from cogs.combat import Combat
from cogs.expedition import Expedition
from cogs.feedback_engine import FeedbackEngineCog
from cogs.world import WorldSystem
from models.enemy import Enemy
from models.player import Player
from services.expedition import ExpeditionDisasterView, ExpeditionRecruitView, advance_expedition, get_stages, resume_expeditions
from tests.conftest import FOREST_ID, GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage


class ForestChannel(FakeChannel):
    purged = 0

    async def purge(self, limit):
        self.purged += 1


@pytest.fixture
def forest():
    return ForestChannel(FOREST_ID)


@pytest.fixture
def bot(forest):
    return FakeBot(forest, FakeChannel(HUB_ID))


@pytest.fixture
def recruit(sql):
    """Save a recruitment whose time is over, ready to depart."""

    def factory(*participants, deadline=1):
        sql(
            "INSERT INTO expedition_instances (guild_id, channel_id, stage_end, participants) VALUES (?, ?, ?, ?)",
            (GUILD_ID, FOREST_ID, deadline, json.dumps(participants)),
        )

    return factory


@pytest.fixture
def end_stage(sql, bot):
    async def run():
        sql("UPDATE expedition_instances SET stage_end = 1")
        await advance_expedition(bot, GUILD_ID)

    return run


def state(sql, column="current_stage"):
    rows = sql(f"SELECT {column} FROM expedition_instances")
    return rows[0][0] if rows else None


def titles(channel):
    out = []
    for m in channel.sent:
        # Plain-text damage reports (_send_report) have neither embed nor view
        if m.view is None and m.embed is None:
            continue
        assert m.embed is None and m.content is None
        assert isinstance(m.view, discord.ui.LayoutView)
        displays = [i.content for i in m.view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        heading = next((line for d in displays for line in d.splitlines() if line.startswith("##")), None)
        if heading:
            out.append(heading)
        elif displays:
            out.append(displays[0].splitlines()[0])
    return out


async def test_the_whole_expedition_unlocks_the_cave(make_player, recruit, end_stage, bot, forest, sql):
    await make_player("1", hp_max=5000, hp_current=5000)
    recruit("1")
    await advance_expedition(bot, GUILD_ID)
    assert state(sql) == 1 and sql("SELECT expedition_active FROM worlds") == [(1,)] and forest.purged == 1
    for number in range(2, len(get_stages()) + 1):
        await end_stage()
        assert state(sql) == number
        assert sql("SELECT count(*) FROM active_enemies") == [(int(get_stages()[number - 1]["type"] != "disaster"),)]
    await end_stage()
    assert sql("SELECT expedition_active, cave_unlocked FROM worlds") == [(0, 1)] and state(sql) is None
    assert "CAVE DISCOVERED" in titles(forest)[-1] and forest.purged == 1


async def test_nothing_happens_before_the_deadline(make_player, recruit, bot, forest, sql):
    await make_player("1")
    recruit("1", deadline=time.time() + 60)
    await advance_expedition(bot, GUILD_ID)
    assert state(sql, "status") == "RECRUITING" and not forest.sent
    sql("UPDATE expedition_instances SET stage_end = 1")
    for _ in range(3):
        await advance_expedition(bot, GUILD_ID)
    assert state(sql) == 1 and len(titles(forest)) == 3


async def test_a_surviving_horde_hurts_everybody_once(make_player, recruit, end_stage, bot, forest, sql):
    for uid in ("1", "2"):
        await make_player(uid)
    recruit("1", "2")
    await advance_expedition(bot, GUILD_ID)
    sql("UPDATE expedition_instances SET stage_end = 1")
    await asyncio.gather(*(advance_expedition(bot, GUILD_ID) for _ in range(3)))
    assert state(sql) == 2 and sql("SELECT hp_current FROM players") == [(75.0,), (75.0,)]


async def test_a_defeated_horde_does_no_harm(make_player, recruit, end_stage, bot, sql):
    await make_player("1")
    recruit("1")
    await advance_expedition(bot, GUILD_ID)
    sql("DELETE FROM active_enemies")
    await end_stage()
    assert (await Player.create("1")).hp_current == 100


async def test_expedition_enemies_outlast_every_despawn_check(make_player, make_cog, recruit, bot, sql):
    await make_player("1")
    recruit("1")
    await advance_expedition(bot, GUILD_ID)
    sql("UPDATE active_enemies SET spawn_time = 1")
    guild = SimpleNamespace(id=int(GUILD_ID), text_channels=[], get_channel=lambda cid: None)
    bot.get_guild = lambda gid: guild
    await make_cog(WorldSystem, bot).wild_enemy_loop()
    await make_cog(FeedbackEngineCog, bot).watchdog_loop()
    assert sql("SELECT count(*) FROM active_enemies") == [(1,)] and state(sql) == 1


async def test_wild_enemies_still_leave_when_their_time_is_over(make_enemy, make_cog, bot, sql):
    await make_enemy("old", spawn_time=1, despawn_at=2)
    await make_enemy("new", spawn_time=1, despawn_at=time.time() + 60)
    await make_enemy("summoned")
    guild = SimpleNamespace(id=int(GUILD_ID), text_channels=[], get_channel=lambda cid: None)
    bot.get_guild = lambda gid: guild
    await make_cog(WorldSystem, bot).wild_enemy_loop()
    assert sql("SELECT instance_id FROM active_enemies ORDER BY 1") == [("new",), ("summoned",)]


# --- Disasters ---------------------------------------------------------------------------------------------


@pytest.fixture
def disaster(make_player, recruit, end_stage, bot, sql):
    async def start(*participants):
        recruit(*participants)
        await advance_expedition(bot, GUILD_ID)
        sql("DELETE FROM active_enemies")
        await end_stage()
        assert state(sql) == 2
        return ExpeditionDisasterView(GUILD_ID, 2, get_stages()[1])

    return start


async def test_a_party_reacts_once_even_with_simultaneous_clicks(make_player, disaster, end_stage, interaction, sql):
    for uid in ("1", "2"):
        await make_player(uid, party_id="p", inventory={"[LEAF]": 1})
    await make_player("3")
    view = await disaster("1", "2", "3")
    clicks = [interaction("1"), interaction("2")]
    await asyncio.gather(*(view.children[0].callback(i) for i in clicks))
    assert sum("already reacted" in i.text for i in clicks) == 1
    assert sql("SELECT hp_current FROM players ORDER BY user_id") == [(95.0,), (95.0,), (100.0,)]
    assert sorted([(await Player.create(uid)).inventory.get("[LEAF]", 0) for uid in ("1", "2")]) == [0, 1]
    await end_stage()
    assert sql("SELECT hp_current FROM players ORDER BY user_id") == [(95.0,), (95.0,), (65.0,)]


async def test_old_disaster_buttons_do_nothing(make_player, disaster, end_stage, interaction):
    await make_player("1")
    view = await disaster("1")
    await end_stage()
    hp = (await Player.create("1")).hp_current
    await view.children[1].callback(i := interaction("1"))
    assert "already over" in i.text and (await Player.create("1")).hp_current == hp


# --- Restarts and Discord failures -------------------------------------------------------------------------


async def test_a_restart_resumes_the_current_stage(make_player, make_cog, disaster, interaction, bot, sql):
    await make_player("1")
    await disaster("1")
    sql("UPDATE expedition_instances SET stage_end = 1, end_time = 2")
    views = []
    bot.add_view = views.append
    cog = make_cog(Expedition, bot)
    await cog.cog_load()
    await cog.expedition_loop()
    await make_cog(FeedbackEngineCog, bot).watchdog_loop()
    assert state(sql) == 2 and 290 < state(sql, "stage_end") - time.time() <= 300
    assert state(sql, "end_time") > state(sql, "stage_end")
    assert all(view.is_persistent() for view in views)
    await views[0].children[1].callback(interaction("1"))
    assert (await Player.create("1")).hp_current < 100


async def test_a_restart_during_the_recruitment_keeps_it_open(make_player, make_cog, recruit, interaction, bot, sql):
    for uid in ("1", "2"):
        await make_player(uid)
    recruit("1")
    views = []
    bot.add_view = views.append
    await make_cog(Expedition, bot).cog_load()
    i = interaction("2")
    i.message = FakeMessage(1, None)
    i.message.embeds = [discord.Embed().add_field(name="x", value="x")]
    await views[0].btn_join_exp.callback(i)
    assert views[0].is_persistent() and state(sql, "status") == "RECRUITING" and json.loads(state(sql, "participants")) == ["1", "2"]


async def test_an_orphaned_lock_on_the_forest_is_released(sql):
    sql("UPDATE worlds SET expedition_active = 1")
    await resume_expeditions()
    assert sql("SELECT expedition_active FROM worlds") == [(0,)]


async def test_what_discord_refused_is_shown_later(make_player, recruit, bot, forest, monkeypatch, sql):
    await make_player("1")
    recruit("1")
    send, calls = forest.send, []

    async def flaky_send(*args, **kwargs):
        calls.append(1)
        if len(calls) in (2, 3):
            raise RuntimeError("Discord is down")
        return await send(*args, **kwargs)

    forest.send = flaky_send
    for _ in range(4):
        await advance_expedition(bot, GUILD_ID)
    assert state(sql) == 1 and len(titles(forest)) == 3 and forest.purged == 1
    assert sql("SELECT spawn_message_id IS NOT NULL FROM active_enemies") == [(1,)]


async def test_the_expedition_ends_even_without_its_channel(make_player, recruit, sql):
    await make_player("1", hp_max=5000, hp_current=5000)
    recruit("1")
    for _ in range(len(get_stages()) + 1):
        sql("UPDATE expedition_instances SET stage_end = 1")
        await advance_expedition(FakeBot(), GUILD_ID)
    assert state(sql) is None and sql("SELECT expedition_active, cave_unlocked FROM worlds") == [(0, 1)]


async def test_an_annihilated_expedition_fails(make_player, recruit, end_stage, bot, forest, sql):
    await make_player("1")
    recruit("1")
    await advance_expedition(bot, GUILD_ID)
    sql("UPDATE players SET status = 'DEAD', hp_current = 0")
    await end_stage()
    assert "FAILED" in titles(forest)[-1] and sql("SELECT expedition_active, cave_unlocked FROM worlds") == [(0, 0)]


async def test_a_long_report_is_split(forest):
    lines = [f"• **Player{n}**: `-25 HP` (❤️ `75/100`)" for n in range(120)]
    await expedition._send_report(forest, "Title", lines)
    assert all(len(m.content) <= 2000 for m in forest.sent)
    assert "\n".join(m.content for m in forest.sent).splitlines() == ["Title", *lines]


# --- The command and the recruitment -----------------------------------------------------------------------


async def test_two_calls_open_one_recruitment(make_player, make_cog, interaction, bot, sql):
    calls = []
    for uid in ("1", "2"):
        await make_player(uid)
        i = interaction(uid)
        i.guild.categories, i.guild.text_channels = [], [SimpleNamespace(id=int(FOREST_ID), name="forest")]

        async def original_response():
            return FakeMessage(77, None)

        i.original_response = original_response
        calls.append(i)
    cog = make_cog(Expedition, bot)
    await asyncio.gather(*(cog.expedition_slash.callback(cog, i) for i in calls))
    assert sum("already underway" in i.text for i in calls) == 1 and state(sql, "status") == "RECRUITING"
    call = next(m for i in calls for m in i.sent if m.view)
    assert call.allowed_mentions.everyone is True and json.loads(state(sql, "stage_data"))["message_id"] == 77


async def test_launching_early_twice_departs_once(make_player, recruit, interaction, bot, forest, sql):
    await make_player("1")
    recruit("1", deadline=time.time() + 60)
    clicks = [interaction("1", client=bot), interaction("1", client=bot)]
    for i in clicks:
        i.user.guild_permissions = SimpleNamespace(administrator=False)
    await asyncio.gather(*(ExpeditionRecruitView(GUILD_ID).btn_start_now.callback(i) for i in clicks))
    await asyncio.sleep(0.3)
    assert sum("already departed" in i.text for i in clicks) == 1
    assert state(sql) == 1 and forest.purged == 1


async def test_expedition_enemies_can_be_fought_after_a_restart(make_player, make_cog, recruit, bot, sql):
    await make_player("1")
    recruit("1")
    await advance_expedition(bot, GUILD_ID)
    views = []
    bot.add_view = views.append
    await make_cog(Combat, bot).on_ready()
    enemy_id = sql("SELECT instance_id FROM active_enemies")[0][0]
    assert len(views) == 1 and (await Enemy.create(enemy_id)).despawn_at is None
