"""End-to-end checks of a few commands, using the real database code and a fake Discord interaction."""
import pytest

from cogs.combat import Combat
from cogs.gambling import Gambling
from cogs.gathering import Gathering
from cogs.inventory import Inventory
from models.player import Player
from services.down import check_player_can_act
from tests.conftest import COMMON_ENEMY, FOREST_ID, HUB_ID
from tests.fakes import AlreadyResponded


async def test_gather_gives_material_then_enters_cooldown(make_player, interaction):
    await make_player("1")
    cog = Gathering(bot=None)

    await cog.gather_slash.callback(cog, first := interaction())
    assert "successfully harvested" in first.text
    assert (await Player.create("1")).inventory == {"[WOOD]": 1}

    await cog.gather_slash.callback(cog, second := interaction())
    assert "exhausted" in second.text
    assert (await Player.create("1")).inventory == {"[WOOD]": 1}


async def test_gather_is_refused_in_the_hub(make_player, interaction):
    await make_player("1")
    cog = Gathering(bot=None)
    await cog.gather_slash.callback(cog, i := interaction(channel_id=HUB_ID, channel_name="hub"))
    assert "SAFE ZONE" in i.text
    assert (await Player.create("1")).gather_last_used == 0


async def test_equip_returns_the_previous_weapon(make_player, interaction):
    await make_player("1", inventory={"[STONE_SWORD]": 1}, equipped={"[MAIN-HAND]": "[WOODEN_SWORD]"})
    cog = Inventory(bot=None)
    await cog.equip_slash.callback(cog, interaction(), "[STONE_SWORD]")
    player = await Player.create("1")
    assert player.equipped["[MAIN-HAND]"] == "[STONE_SWORD]"
    assert player.inventory == {"[WOODEN_SWORD]": 1}


async def test_potion_heals_and_is_consumed(make_player, interaction):
    await make_player("1", hp_current=20.0, inventory={"[HEALTH_POTION]": 1})
    cog = Inventory(bot=None)
    await cog.use_slash.callback(cog, interaction(), "[HEALTH_POTION]")
    player = await Player.create("1")
    assert (player.hp_current, player.inventory) == (70.0, {})


async def test_coin_flip_requires_its_building(make_player, interaction):
    await make_player("1", inventory={"[ESSENCE]": 100})
    cog = Gambling(bot=None)
    await cog.coin_flip_slash.callback(cog, i := interaction(), "50")
    assert "MISSING STRUCTURE" in i.text
    assert (await Player.create("1")).inventory == {"[ESSENCE]": 100}


@pytest.mark.parametrize(
    ("attrs", "allowed"),
    [({}, True), ({"status": "DEAD"}, False), ({"hp_current": 0.0}, False), ({"home_guild_id": "999"}, False)],
    ids=["alive", "dead", "down", "other world"],
)
async def test_action_guard(make_player, interaction, attrs, allowed):
    await make_player("1", **attrs)
    i = interaction()
    assert await check_player_can_act(i) is allowed
    assert bool(i.sent) is not allowed


async def test_action_guard_refuses_unregistered_users(interaction):
    i = interaction("404")
    assert not await check_player_can_act(i)
    assert "/initialize" in i.text


async def test_fake_interaction_rejects_a_double_response(interaction):
    i = interaction()
    await i.response.send_message("one")
    with pytest.raises(AlreadyResponded):
        await i.response.send_message("two")


# --- Combat skills: refusals -------------------------------------------------------------------------------

SKILLS = {"slay": "WARRIOR", "bolt": "WIZARD", "heal": "HEALER", "taunt": "GUARDIAN"}
IN_HUB = {
    "slay": "Weapons are sheathed here", "bolt": "Weapons are sheathed here", "taunt": "Weapons are sheathed here", "heal": "Use `/hub_heal`",
    "target": "No hostile targets", "enemy": "cannot be summoned here", "raidboss": "cannot enter this sanctuary",
}


@pytest.fixture
def use(make_cog, interaction):
    async def run(command, target="wild_1", **where):
        cog = make_cog(Combat)
        await getattr(cog, f"{command}_slash").callback(cog, i := interaction("1", **where), target)
        assert len(i.sent) == 1, "exactly one answer"
        return i.text

    return run


@pytest.mark.parametrize("command", IN_HUB)
async def test_no_fighting_in_the_hub(command, use, make_player, make_enemy, sql):
    await make_player("1", class_name=SKILLS.get(command, "WARRIOR"), hp_current=50)
    await make_enemy("wild_1")
    text = await use(command, channel_id=HUB_ID, channel_name="hub")
    assert "SAFE ZONE" in text and IN_HUB[command] in text
    assert sql("SELECT hp_current FROM active_enemies") == [(100,)] and (await Player.create("1")).hp_current == 50


@pytest.mark.parametrize("command", SKILLS)
async def test_skills_need_their_class(command, use, make_player, make_enemy):
    unregistered = await use(command)
    assert "not registered" in unregistered or command == "taunt" and "Exclusive skill" in unregistered
    await make_player("1", class_name="WARRIOR" if command != "slay" else "HEALER")
    await make_enemy("wild_1")
    text = await use(command)
    assert f"**[{SKILLS[command]}]**" in text and ("Only the" in text or "Exclusive skill" in text)


@pytest.mark.parametrize("command", [*SKILLS, "target"])
async def test_skills_need_a_target_of_this_world(command, use, make_player, make_enemy):
    await make_player("1", class_name=SKILLS.get(command, "WARRIOR"))
    await make_enemy("wild_1", guild_id="1001")
    assert {
        "slay": "No active enemy found", "bolt": "No active enemy found", "taunt": "Enemy not found", "heal": "Player not found",
        "target": "does not exist or is no longer active",
    }[command] in await use(command)


async def test_a_nickname_prefers_the_enemy_of_this_channel(use, make_player, make_enemy, sql):
    await make_player("1")
    await make_enemy("wild_far", spawn_channel_id="9")
    await make_enemy("wild_near", spawn_channel_id=FOREST_ID)
    await use("slay", COMMON_ENEMY.lower())
    assert sql("SELECT instance_id FROM active_enemies WHERE hp_current < 100") == [("wild_near",)]
