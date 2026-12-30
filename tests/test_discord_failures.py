"""Discord can refuse any call at any time: rewards and raids must survive it."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

from cogs.assault import AssaultLobbyView
from cogs.combat import Combat
from core.config import load_json
from core.paths import ASSAULTS_FILE, PETS_FILE
from models.pet import PlayerPet
from models.player import Player
from services import pet_duel
from services.assault import start_assault_phase_2
from services.combat import EnemyBattleV2View
from services.pet_duel import PetDuelChallengeView
from tests.conftest import GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

ZONE, LAIRS = next(iter(load_json(ASSAULTS_FILE).items()))
LAIR_ID = next(iter(LAIRS))


async def refuse(*args, **kwargs):
    raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown interaction")


@pytest.mark.parametrize("refused", [("defer",), ("followup",), ("defer", "followup")])
async def test_a_kill_is_paid_even_if_discord_refuses_the_answer(make_player, make_enemy, make_cog, interaction, monkeypatch, refused):
    notified = []

    async def notify(bot, enemy, killer):
        notified.append(enemy.instance_id)

    monkeypatch.setattr("cogs.combat.notify_enemy_killed", notify)
    await make_player("1", bonus_atk=500)
    await make_enemy("wild_1")
    i = interaction("1")
    if "defer" in refused:
        i.response.defer = refuse
    if "followup" in refused:
        i.followup.send = refuse
    cog = make_cog(Combat)
    await cog.slay_slash.callback(cog, i, "wild_1")
    assert (await Player.create("1")).exp_current > 0 and notified == ["wild_1"]


async def test_phase_2_has_its_boss_even_if_discord_refuses_the_messages(make_player, sql):
    await make_player("1", active_assault_thread_id="700")
    sql(
        "INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, participants_json, started_at, expire_time) VALUES ('700', ?, ?, ?, '[\"1\"]', 1, 9e9)",
        (GUILD_ID, ZONE, LAIR_ID),
    )
    thread = FakeChannel("700")
    thread.send = refuse
    await start_assault_phase_2(FakeBot(thread), "700")
    assert sql("SELECT phase FROM active_assaults") == [(2,)]
    assert sql("SELECT count(*) FROM active_enemies WHERE instance_id = 'assault_boss_700'") == [(1,)]
    assert sql("SELECT count(*) > 0 FROM active_enemies WHERE instance_id LIKE 'assault_minion_%'") == [(True,)]


async def test_every_guard_exists_before_the_first_one_is_shown(make_player, interaction, sql):
    """Otherwise killing the first guard at once would look like clearing them all and start phase 2."""
    await make_player("1")
    seen = []
    thread = FakeChannel("700")
    plain_send = thread.send

    async def send(content=None, **kwargs):
        view = kwargs.get("view")
        if isinstance(view, discord.ui.LayoutView):
            assert kwargs.get("embed") is None and content is None
        if isinstance(view, EnemyBattleV2View):
            seen.append(sql("SELECT count(*) FROM active_enemies")[0][0])
        return await plain_send(content, **kwargs)

    async def create_thread(**kwargs):
        return thread

    thread.send = send
    i = interaction("1")
    i.message, i.client, i.guild = FakeMessage(1, None), FakeBot(thread), None
    i.channel.create_thread = create_thread
    await AssaultLobbyView("1", GUILD_ID, ZONE, LAIR_ID, None).btn_start.callback(i)
    assert len(seen) > 1 and set(seen) == {len(seen)}


async def test_a_duel_is_fought_even_if_discord_refuses_the_answer(make_player, interaction, monkeypatch):
    """The wagers are already taken: skipping the duel would lose them."""

    async def instant(seconds):
        pass

    monkeypatch.setattr(pet_duel, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": instant}))
    for uid in ("1", "2"):
        await make_player(uid, inventory={"[ESSENCE]": 50})
        await PlayerPet.unlock_or_duplicate(uid, next(iter(load_json(PETS_FILE))))
    i = interaction("2")
    i.message, i.response.edit_message = FakeMessage(1, None), refuse
    await PetDuelChallengeView("1", "2", 20, GUILD_ID).btn_accept.callback(i)
    assert sorted([(await Player.create(uid)).inventory["[ESSENCE]"] for uid in ("1", "2")]) == [30, 70]
