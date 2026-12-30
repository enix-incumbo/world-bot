"""Alerts, playtests and leaderboard of one server must not leak into the others."""
import asyncio
import io
import json
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import core.tasks
import core.telemetry
from cogs.feedback_engine import FeedbackEngineCog
from cogs.world import WorldSystem
from core.locks import get_entity_lock
from core.telemetry import get_active_playtest_session, record_telemetry_event, sync_active_playtest_sessions_from_db
from services import anomalies, playtest_report
from services.anomalies import dispatch_anomaly
from services.social_ui import (
    LEADERBOARD_CARD_FILENAME,
    SOCIAL_CARD_H,
    SOCIAL_CARD_W,
    build_leaderboard_fallback_text,
    collect_leaderboard_data,
)
from tests.conftest import GUILD_ID
from tests.fakes import FakeBot, FakeChannel

OTHER_ID = "1001"


@pytest.fixture
def servers(monkeypatch, tmp_path):
    """A bot in two servers. `servers.alerts(guild_id)` lists the titles sent to that server's #dev-anomalies."""
    bot = FakeBot()
    bot.guilds = [SimpleNamespace(id=int(g), name=f"Server {g}") for g in (GUILD_ID, OTHER_ID)]
    bot.get_guild = lambda guild_id: next((g for g in bot.guilds if g.id == guild_id), None)
    channels = {g.id: FakeChannel(str(g.id + 50)) for g in bot.guilds}

    async def dev_channel(guild):
        return channels[guild.id]

    monkeypatch.setattr(anomalies, "ensure_dev_anomalies_channel", dev_channel)
    monkeypatch.setattr("cogs.feedback_engine.ensure_dev_anomalies_channel", dev_channel)
    monkeypatch.setattr(playtest_report, "PLAYTESTS_DIR", str(tmp_path))
    monkeypatch.setattr(playtest_report, "ARCHIVE_DIR", str(tmp_path / "archive"))
    bot.alerts = lambda guild_id: [m.embed for m in channels[int(guild_id)].sent]
    return bot


@pytest.fixture
def admin(interaction, servers):
    """An administrator of one of the two servers."""

    def factory(guild_id=GUILD_ID, user_id="1"):
        i = interaction(user_id)
        i.guild_id, i.guild = int(guild_id), servers.get_guild(int(guild_id))
        i.user.guild_permissions = SimpleNamespace(administrator=True)
        return i

    return factory


def alert(bot, guild, error="ValueError: boom", origin="/slay"):
    return dispatch_anomaly(bot, guild, "SLASH_COMMAND_FAILURE", origin, None, "forest", error)


async def settle():
    """Wait for the telemetry written in background."""
    while core.tasks._BACKGROUND_TASKS:
        await asyncio.gather(*core.tasks._BACKGROUND_TASKS)


# --- Alerts ------------------------------------------------------------------------------------------------


async def test_an_alert_without_server_reaches_nobody_but_is_recorded(servers, sql, caplog):
    await alert(servers, None)
    assert servers.alerts(GUILD_ID) == servers.alerts(OTHER_ID) == []
    assert sql("SELECT error_message FROM anomalies_log") == [("ValueError: boom",)]
    assert "ValueError: boom" in caplog.text, "the console must show it too"


async def test_an_alert_goes_only_to_its_server(servers, caplog):
    await alert(servers, servers.guilds[0])
    assert (len(servers.alerts(GUILD_ID)), len(servers.alerts(OTHER_ID))) == (1, 0)
    assert "ValueError: boom" in caplog.text


async def test_a_repeated_error_is_shown_once_and_counted(servers, sql, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(anomalies.time, "time", lambda: now)
    for _ in range(5):
        await alert(servers, servers.guilds[0])
    await alert(servers, servers.guilds[1])
    await alert(servers, servers.guilds[0], origin="/bolt")
    assert (len(servers.alerts(GUILD_ID)), len(servers.alerts(OTHER_ID))) == (2, 1)
    assert sql("SELECT count(*) FROM anomalies_log") == [(7,)]
    now += anomalies.ALERT_REPEAT_SEC + 1
    await alert(servers, servers.guilds[0])
    assert "4" in servers.alerts(GUILD_ID)[-1].footer.text


@pytest.mark.parametrize("key", ["player_1", "enemy_wild_1", f"quest_{OTHER_ID}", f"forest_unlock_{OTHER_ID}", "petrun_800"])
async def test_a_stuck_lock_is_reported_to_its_server(key, servers, make_cog, make_player, make_enemy, sql):
    await make_player("1", home_guild_id=OTHER_ID)
    await make_enemy("wild_1", guild_id=OTHER_ID)
    sql("INSERT INTO active_pet_runs (thread_id, user_id, guild_id, last_tick_time) VALUES ('800', '1', ?, 9e12)", (OTHER_ID,))
    lock = get_entity_lock(key)
    async with lock:
        lock.acquired_at -= 60
        await make_cog(FeedbackEngineCog, servers).watchdog_loop()
    assert (len(servers.alerts(GUILD_ID)), len(servers.alerts(OTHER_ID))) == (0, 1)


# --- Playtests ---------------------------------------------------------------------------------------------


@pytest.fixture
def playtest(make_cog, servers, admin):
    cog = make_cog(FeedbackEngineCog, servers)

    async def run(action, guild_id=GUILD_ID, *args):
        i = admin(guild_id)
        await getattr(cog, action).callback(cog, i, *args)
        return i

    return run


async def test_two_servers_run_separate_playtests(playtest, make_player, sql, tmp_path):
    await make_player("1")
    await make_player("2", home_guild_id=OTHER_ID)
    await playtest("playtest_start", GUILD_ID, "First")
    await playtest("playtest_start", OTHER_ID, "Second")
    first, second = get_active_playtest_session(GUILD_ID), get_active_playtest_session(OTHER_ID)
    assert first and second and first != second

    record_telemetry_event("QUEST_DONE", "1")
    record_telemetry_event("QUEST_DONE", "2")
    record_telemetry_event("MOB_SPAWN", guild_id=OTHER_ID)
    await settle()
    assert sql("SELECT session_id, count(*) FROM telemetry_events GROUP BY 1 ORDER BY 2") == [(first, 1), (second, 2)]

    await playtest("playtest_end", GUILD_ID)
    assert get_active_playtest_session(GUILD_ID) is None and get_active_playtest_session(OTHER_ID) == second
    report = json.loads((tmp_path / f"latest_playtest_report_{GUILD_ID}.json").read_text(encoding="utf-8"))
    assert report["report_metadata"]["session_name"] == "First" and report["report_metadata"]["total_events_captured"] == 1
    assert "No Playtest" in (await playtest("playtest_end", GUILD_ID)).text


async def test_a_server_never_exports_the_session_of_another(playtest, tmp_path):
    await playtest("playtest_start", OTHER_ID, "Secret")
    i = await playtest("export_telemetry_slash", GUILD_ID)
    assert "Secret" not in i.text
    assert not (tmp_path / f"latest_playtest_report_{OTHER_ID}.json").exists()


async def test_events_outside_a_playtest_are_not_stored(playtest, make_player, sql):
    await make_player("1")
    record_telemetry_event("QUEST_DONE", "1")
    assert not core.tasks._BACKGROUND_TASKS, "no session anywhere: no work at all"
    await playtest("playtest_start", OTHER_ID, "Second")
    record_telemetry_event("QUEST_DONE", "1")
    await settle()
    assert sql("SELECT * FROM telemetry_events") == []


async def test_playtests_survive_a_restart(playtest):
    await playtest("playtest_start", GUILD_ID, "First")
    await playtest("playtest_start", OTHER_ID, "Second")
    before = dict(core.telemetry._ACTIVE_PLAYTESTS)
    core.telemetry._ACTIVE_PLAYTESTS.clear()
    await sync_active_playtest_sessions_from_db()
    assert core.telemetry._ACTIVE_PLAYTESTS == before and len(before) == 2


# --- Leaderboard -------------------------------------------------------------------------------------------


async def test_leaderboard_compares_worlds_without_buildings(servers, admin, make_cog, make_player, sql):
    await make_player("1")
    sql("INSERT INTO worlds (guild_id) VALUES (?)", (OTHER_ID,))
    data = await collect_leaderboard_data(GUILD_ID, guild_name=f"Server {GUILD_ID}", bot=servers)
    other = next(w for w in data["worlds"] if w["guild_id"] == OTHER_ID)
    assert other["name"] == f"Server {OTHER_ID}"
    assert "alive" in other and "fallen" in other and "zones" in other
    assert "buildings" not in other
    fallback = build_leaderboard_fallback_text(data)
    assert f"Server {OTHER_ID}" in fallback and "Alive" in fallback and "Buildings" not in fallback

    cog = make_cog(WorldSystem, servers)
    await cog.leaderboard_slash.callback(cog, i := admin())
    msg = i.sent[-1]
    assert msg.embed is None and msg.content is None
    assert isinstance(msg.view, discord.ui.LayoutView)
    assert msg.file.filename == LEADERBOARD_CARD_FILENAME
    raw_webp = msg.file.fp.read()
    with Image.open(io.BytesIO(raw_webp)) as img:
        assert (img.format, img.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))
    mp = handle_message_parameters(view=msg.view, file=discord.File(io.BytesIO(raw_webp), filename=LEADERBOARD_CARD_FILENAME))
    assert mp.multipart
    payload = json.loads(mp.multipart[0]["value"])
    assert payload["flags"] & (1 << 15) == (1 << 15)
    assert "embeds" not in payload and "content" not in payload
