"""Buttons and commands that change several players or tables at once."""
import asyncio
import json
import time

import discord
import pytest
from discord.http import handle_message_parameters

from cogs import feedback_engine
from cogs.assault import AssaultCog, AssaultLobbyView
from cogs.combat import Combat
from cogs.feedback_engine import FeedbackEngineCog
from cogs.party import Party, PartyInviteView, PartyNameModal
from cogs.pet_sanctuary import PetSanctuaryCog
from cogs.quest import AcceptQuestSelect, QuestSystem
from cogs.world import WorldSystem
from core.config import load_json
from core.paths import ASSAULTS_FILE, PET_STAGES_FILE, PETS_FILE
from core.tasks import _BACKGROUND_TASKS
from models.enemy import Enemy
from models.pet import PlayerPet
from models.player import Player
from services import pet_duel
from services.assault import get_lair_config, notify_assault_enemy_killed
from services.combat import EnemyBattleV2View, settle_kill
from services.down import DownStruggleView
from services.pet_duel import PetDuelChallengeView
from services.survivor import finish_pet_run
from tests.conftest import COMMON_ENEMY, FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

PET_ID = next(iter(load_json(PETS_FILE)))
STAGE_ID = next(iter(load_json(PET_STAGES_FILE)))


# --- Attack button -----------------------------------------------------------------------------------------


@pytest.fixture
def attack(interaction):
    async def press(user_id: str, enemy_id: str):
        i = interaction(user_id)
        i.message = FakeMessage(1, None)
        i.client = FakeBot()
        await asyncio.wait_for(EnemyBattleV2View(enemy_id, COMMON_ENEMY).attack_button(i), 5)
        return i

    return press


async def test_attack_and_counterattack(make_player, make_enemy, attack, sql):
    await make_player("1", bonus_atk=10)
    await make_enemy("wild_1", atk=7)
    i = await attack("1", "wild_1")
    assert ((await Enemy.create("wild_1")).hp_current, (await Player.create("1")).hp_current) == (90, 93)
    edit = i.message.edits[-1]
    assert "embed" not in edit and "embeds" not in edit and "content" not in edit
    assert isinstance(edit["view"], discord.ui.LayoutView)
    payload = handle_message_parameters(view=edit["view"]).payload
    assert payload is not None
    assert payload["flags"] & (1 << 15) == (1 << 15)
    assert "embeds" not in payload and "content" not in payload
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "deals **10 damage**" in item.content
        for item in edit["view"].walk_children()
    )
    assert sql("SELECT attacks_used FROM enemy_attack_logs") == [(1,)]
    assert sql("SELECT user_id, damage FROM enemy_damage_logs") == [("1", 10.0)]


async def test_taunting_guardian_takes_the_counterattack(make_player, make_enemy, attack):
    await make_player("1", bonus_atk=10)
    await make_player("2")
    await make_enemy("wild_1", atk=7, taunted_by="2", taunt_expire=time.time() + 60)
    await attack("1", "wild_1")
    assert [(await Player.create(uid)).hp_current for uid in ("1", "2")] == [100, 93]


async def test_killing_blow_pays_and_later_clicks_are_refused(make_player, make_enemy, attack):
    await make_player("1", bonus_atk=500)
    await make_player("2", bonus_atk=500)
    await make_enemy("wild_1")
    first, second = await asyncio.gather(attack("1", "wild_1"), attack("2", "wild_1"))
    exp = [(await Player.create(uid)).exp_current for uid in ("1", "2")]
    assert sorted(e > 0 for e in exp) == [False, True], "only one player lands the killing blow"
    assert "already been eliminated" in first.text + second.text


async def test_raid_boss_refuses_auto_attacks(make_player, make_enemy, attack):
    await make_player("1", bonus_atk=10)
    await make_enemy("boss_1", is_boss=1)
    assert "bounce off" in (await attack("1", "boss_1")).text
    assert (await Enemy.create("boss_1")).hp_current == 100


async def test_bolt_ignores_defense(make_player, make_enemy, make_cog, interaction):
    await make_player("1", class_name="WIZARD", bonus_atk=10)
    await make_enemy("wild_1", defense=50)
    cog = make_cog(Combat)
    await cog.bolt_slash.callback(cog, i := interaction("1"), "wild_1")
    assert (await Enemy.create("wild_1")).hp_current == 70 and "30.0 arcane damage" in i.text


# --- Parties -----------------------------------------------------------------------------------------------


@pytest.fixture
def party(make_player, sql):
    async def factory(party_id: str, *members: str):
        sql("INSERT INTO parties (party_id, party_name, leader_id) VALUES (?, ?, ?)", (party_id, party_id, members[0]))
        for uid in members:
            await make_player(uid, party_id=party_id)

    return factory


async def test_leaving_passes_leadership_then_disbands(party, make_cog, interaction, sql):
    await party("p", "1", "2")
    cog = make_cog(Party)
    await cog.party_leave_slash.callback(cog, i := interaction("1"))
    assert "Leadership passed to **Player2**" in i.text and sql("SELECT leader_id FROM parties") == [("2",)]
    await cog.party_leave_slash.callback(cog, i := interaction("2"))
    assert "disbanded" in i.text and sql("SELECT * FROM parties") == []


async def test_a_member_leaving_keeps_the_leader(party, make_cog, interaction, sql):
    await party("p", "1", "2")
    cog = make_cog(Party)
    await cog.party_leave_slash.callback(cog, i := interaction("2"))
    assert "Leadership" not in i.text and sql("SELECT leader_id FROM parties") == [("1",)]


async def test_giving_up_leaves_the_party(party, interaction, sql):
    await party("p", "1", "2")
    i = interaction("1")
    i.guild = None
    await DownStruggleView("1").btn_give_up(i)
    assert (await Player.create("1")).is_dead and sql("SELECT leader_id FROM parties") == [("2",)]


async def test_accepting_an_invite_moves_the_player(party, interaction, sql):
    await party("new", "1")
    await party("old", "2")
    i = interaction("2")
    i.message, i.channel = FakeMessage(1, None), FakeChannel(FOREST_ID)
    i.message.embeds = [discord.Embed()]
    view = PartyInviteView("1", "2", "new", "new")
    await view.btn_accept.callback(i)
    assert (await Player.create("2")).party_id == "new" and sql("SELECT party_id FROM parties") == [("new",)]


async def test_a_full_party_refuses_and_a_name_is_used_once(party, make_player, interaction, sql):
    await party("full", "1", "2", "3", "4", "5")
    await make_player("6")
    await PartyInviteView("1", "6", "full", "full").btn_accept.callback(i := interaction("6"))
    assert "5-member limit" in i.text and (await Player.create("6")).party_id is None

    modal = PartyNameModal()
    modal.party_name._value = "FULL"
    await modal.on_submit(i := interaction("6"))
    assert "already exists" in i.text and (await Player.create("6")).party_id is None
    modal.party_name._value = "Fresh"
    await modal.on_submit(interaction("6"))
    assert (await Player.create("6")).party_id == sql("SELECT party_id FROM parties WHERE party_name = 'Fresh'")[0][0]


async def test_quest_stock_is_claimed_once_and_shared_with_the_party(party, interaction, sql):
    await party("p", "1", "2")
    await party("q", "3")
    sql("INSERT INTO guild_quests (guild_id, quest_name, amount) VALUES (?, 'Q', 1)", (GUILD_ID,))

    async def accept(uid):
        select = AcceptQuestSelect([{"name": "Q", "desc": "d"}])
        select._values = ["Q"]
        await select.callback(i := interaction(uid))
        return i.text

    texts = await asyncio.gather(accept("1"), accept("3"))
    assert sorted("You accepted" in t for t in texts) == [False, True] and any("Out of stock" in t for t in texts)
    assert sql("SELECT amount FROM guild_quests") == [(0,)]
    if "You accepted" in texts[0]:
        assert sql("SELECT user_id, status FROM player_quests ORDER BY user_id") == [("1", 1), ("2", 0)]
        assert "already hold" in await accept("1")


async def test_quest_board_needs_its_building(make_player, make_cog, interaction, sql):
    await make_player("1")
    cog = make_cog(QuestSystem)
    await cog.quest_slash.callback(cog, i := interaction("1"))
    assert "MISSING STRUCTURE" in i.text and sql("SELECT * FROM guild_quests") == []
    sql("INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[QUEST_BOARD]', 1)", (GUILD_ID,))
    await cog.quest_slash.callback(cog, i := interaction("1"))
    msg = i.sent[-1]
    assert msg.embed is None and msg.content is None
    assert isinstance(msg.view, discord.ui.LayoutView)
    payload = handle_message_parameters(view=msg.view).payload
    assert payload is not None and payload["flags"] & (1 << 15) == (1 << 15)
    assert "embeds" not in payload and "content" not in payload
    assert sql("SELECT count(*) > 0 FROM guild_quests") == [(1,)]


# --- Pets --------------------------------------------------------------------------------------------------


@pytest.fixture
def pet_run(make_player, sql):
    async def factory(**columns):
        await make_player("1")
        await PlayerPet.unlock_or_duplicate("1", PET_ID)
        values = {
            "thread_id": "800", "user_id": "1", "guild_id": GUILD_ID, "pet_id": PET_ID, "stage_id": STAGE_ID, "run_seconds": 60, "pet_hp_current": 100,
            "pet_hp_max": 100, "soul_dust_earned": 40, "active_perks_json": "[]", "pending_choices_json": "[]", "last_tick_time": time.time(), **columns,
        }
        sql(f"INSERT INTO active_pet_runs ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
        return FakeBot(FakeChannel("800"))

    return factory


async def test_pet_run_is_paid_once_and_counts_for_the_world(pet_run, sql):
    bot = await pet_run()
    await asyncio.gather(*(finish_pet_run(bot, "800", "VICTORY") for _ in range(3)))
    bonus = load_json(PET_STAGES_FILE)[STAGE_ID]["boss"]["soul_dust_reward"]
    assert (await PlayerPet.create("1", PET_ID)).soul_dust == 40 + bonus
    assert sql("SELECT clears_count FROM world_purifications WHERE stage_id = ?", (STAGE_ID,)) == [(1,)]


async def test_a_crash_while_closing_a_pet_run_keeps_the_dust(pet_run, sql, monkeypatch):
    bot = await pet_run()

    async def broken_save(self, db=None):
        raise RuntimeError("crash")

    with monkeypatch.context() as m:
        m.setattr(PlayerPet, "save", broken_save)
        with pytest.raises(RuntimeError):
            await finish_pet_run(bot, "800", "DEFEAT")
    assert sql("SELECT soul_dust_earned FROM active_pet_runs") == [(40,)]


async def test_survivor_loop_advances_a_run(pet_run, make_cog, sql):
    bot = await pet_run()
    await make_cog(PetSanctuaryCog, bot).survivor_ticker_loop()
    await asyncio.gather(*_BACKGROUND_TASKS)
    assert sql("SELECT run_seconds > 60 FROM active_pet_runs") == [(1,)]


async def test_duel_takes_both_wagers_or_none(make_player, interaction, monkeypatch):
    duels = []

    async def fake_duel(message, p1, p2, pet1, pet2, wager):
        duels.append(wager)

    monkeypatch.setattr(pet_duel, "run_pet_duel_simulation", fake_duel)
    for uid, essence in (("1", 100), ("2", 30)):
        await make_player(uid, inventory={"[ESSENCE]": essence})
        await PlayerPet.unlock_or_duplicate(uid, PET_ID)

    async def accept(wager):
        i = interaction("2")
        i.message = FakeMessage(1, None)
        await PetDuelChallengeView("1", "2", wager, GUILD_ID).btn_accept.callback(i)
        return i.text, [(await Player.create(uid)).inventory.get("[ESSENCE]", 0) for uid in ("1", "2")]

    text, essence = await accept(50)
    assert "You do not have" in text and essence == [100, 30] and duels == []
    assert await accept(20) == ("", [80, 10]) and duels == [20]


# --- Assaults ----------------------------------------------------------------------------------------------


@pytest.fixture
def shielded_assault(make_player, make_enemy, sql):
    """A phase 2 raid whose Lair Boss is shielded by two minions."""

    async def setup():
        zone, lair_id = next(
            (z, key)
            for z, lairs in load_json(ASSAULTS_FILE).items()
            for key, lair in lairs.items()
            if lair["phase_2_boss"]["minions"][0]["boss_aura_type"] == "DEF_SHIELD"
        )
        await make_player("1", active_assault_thread_id="700", bonus_atk=10)
        await make_player("2", active_assault_thread_id="700")
        sql(
            """INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, boss_instance_id, started_at, expire_time)
               VALUES ('700', ?, ?, ?, 'PARTY', 2, '["1", "2"]', 'assault_boss_700', ?, ?)""",
            (GUILD_ID, zone, lair_id, time.time(), time.time() + 600),
        )
        await make_enemy("assault_boss_700", is_boss=2, defense=99, dungeon_thread_id="700", atk=10)
        minions = [await make_enemy(f"assault_minion_700_{n}", dungeon_thread_id="700") for n in (1, 2)]
        return get_lair_config(zone, lair_id)["phase_2_boss"], minions

    return setup


async def test_boss_shield_falls_when_both_minions_die_together(shielded_assault):
    boss_cfg, minions = await shielded_assault()
    for minion in minions:
        minion.hp_current = 0
        await minion.save()
    await asyncio.gather(*(notify_assault_enemy_killed(FakeBot(FakeChannel("700")), minion) for minion in minions))
    assert (await Enemy.create("assault_boss_700")).defense == boss_cfg["def"]


async def test_assault_mob_exp_is_split_by_damage(shielded_assault, sql):
    _, (minion, _) = await shielded_assault()
    sql("UPDATE active_assaults SET mob_damage_map_json = ?", (json.dumps({minion.instance_id: {"1": 25, "2": 75}}),))
    killer = await Player.create("1")
    exp, _, _, _ = await asyncio.wait_for(settle_kill(killer, minion), 5)
    saved = [(await Player.create(uid)).exp_current for uid in ("1", "2")]
    assert saved[0] == exp > 0 and saved[1] == pytest.approx(exp * 3, abs=0.03)


async def test_assault_monitor_boss_strikes(shielded_assault, make_cog):
    await shielded_assault()
    await make_cog(AssaultCog, FakeBot(FakeChannel("700"))).assault_monitor_loop()
    assert sorted([(await Player.create(uid)).hp_current for uid in ("1", "2")]) == [90, 100]


async def test_starting_an_assault_marks_everyone(make_player, interaction, sql):
    zone, lairs = next(iter(load_json(ASSAULTS_FILE).items()))
    for uid in ("1", "2"):
        await make_player(uid)
    thread = FakeChannel("700")
    i = interaction("1")
    i.message, i.client, i.guild = FakeMessage(1, None), FakeBot(thread), None

    async def create_thread(**kwargs):
        return thread

    i.channel.create_thread = create_thread
    lobby = AssaultLobbyView("1", GUILD_ID, zone, next(iter(lairs)), "p")
    lobby.joined_ids = ["1", "2"]
    await lobby.btn_start.callback(i)
    for uid in ("1", "2"):
        player = await Player.create(uid)
        assert player.active_assault_thread_id == "700" and player.assault_last_used > 0
    assert sql("SELECT participants_json, phase FROM active_assaults") == [('["1", "2"]', 1)]
    assert sql("SELECT count(*) > 0 FROM active_enemies WHERE dungeon_thread_id = '700'") == [(1,)]


# --- World events and watchdog -----------------------------------------------------------------------------


@pytest.fixture
def bot_in_world():
    class Guild(FakeBot):
        id = int(GUILD_ID)
        text_channels = ()
        get_thread = FakeBot.get_channel

        def get_member(self, user_id):
            return None

    def factory(*channels):
        bot = FakeBot(*channels)
        guild = Guild(*channels)
        bot.get_guild = lambda guild_id: guild
        return bot

    return factory


async def test_event_swarm_attacks_participants(make_player, make_enemy, make_cog, bot_in_world, sql):
    await make_player("1")
    await make_enemy("event_1", dungeon_thread_id="600", atk=10)
    sql(
        "INSERT INTO active_wild_events (thread_id, guild_id, mob_name, participants_json, expire_time) VALUES ('600', ?, ?, '[\"1\"]', ?)",
        (GUILD_ID, COMMON_ENEMY, time.time() + 100),
    )
    await make_cog(WorldSystem, bot_in_world(FakeChannel("600"))).wild_event_combat_loop()
    assert (await Player.create("1")).hp_current == 90
    assert sql("SELECT count(*) FROM active_enemies") == [(2,)], "reinforcements arrive"


async def test_ignored_enemies_despawn(make_enemy, make_cog, bot_in_world):
    await make_enemy("wild_1", spawn_time=1.0, despawn_at=2.0)
    await make_cog(WorldSystem, bot_in_world()).wild_enemy_loop()
    assert not (await Enemy.create("wild_1")).is_registered


async def test_watchdog_cleans_every_kind_of_leftover(pet_run, make_enemy, make_cog, sql, monkeypatch, bot_in_world):
    reported = []

    async def fake_dispatch(**kwargs):
        reported.append(kwargs["category"])

    monkeypatch.setattr(feedback_engine, "dispatch_anomaly", fake_dispatch)
    await pet_run(last_tick_time=1)
    await make_enemy("wild_1", spawn_time=1.0, despawn_at=2.0)
    sql("INSERT INTO dungeon_instances (thread_id, dungeon_type, expire_time) VALUES ('1', 'forest', 1)")
    sql("INSERT INTO active_explorations (thread_id, zone, expire_time) VALUES ('2', 'forest', 1)")
    sql("INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, started_at, expire_time) VALUES ('3', ?, 'forest', 'x', 1, 1)", (GUILD_ID,))
    sql("INSERT INTO worlds (guild_id, expedition_active) VALUES ('1001', 1)")
    await make_cog(FeedbackEngineCog, bot_in_world(FakeChannel("800"))).watchdog_loop()
    assert sorted(reported) == [
        "ANOMALY_ZOMBIE_ASSAULT", "ZOMBIE_DUNGEON_INSTANCE", "ZOMBIE_ENEMY_INSTANCE", "ZOMBIE_EXPEDITION_LOCK", "ZOMBIE_EXPLORATION_INSTANCE", "ZOMBIE_PET_RUN",
    ]
    for table in ("active_pet_runs", "active_enemies", "dungeon_instances", "active_explorations", "active_assaults"):
        assert sql(f"SELECT count(*) FROM {table}") == [(0,)], table
    assert (await PlayerPet.create("1", PET_ID)).soul_dust == 40
