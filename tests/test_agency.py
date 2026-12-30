"""QA, Security & Architecture test suite for Tavolo A: [PLAYERAGENCY] Base & [STRUGGLE]."""
import asyncio
import io
import json
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters as http_handle_message_parameters
from discord.webhook.async_ import handle_message_parameters as wh_handle_message_parameters
from PIL import Image

import services.agency as agency_mod
import services.agency_ui as agency_ui
import services.profile_card as profile_card
from cogs.assault import AssaultCog, AssaultLobbyView
from cogs.combat import Combat
from cogs.exploration import Exploration, ExplorePartyView, ExploreSoloView
from cogs.gathering import Gathering
from cogs.inventory import Inventory
from cogs.player import LevelUpView, PlayerSetup
from cogs.world import WorldSystem
from core.config import get_config, load_json
from core.paths import ASSAULTS_FILE, BOSSES_FILE, CLASSES_FILE, ENEMIES_FILE, ITEMS_FILE, LEVELS_FILE
from init_db import SCHEMA_VERSION, init_db
from models.enemy import Enemy, compute_entity_power
from models.player import Player
from services.agency import (
    AGENCY_ROLE_NAME,
    apply_combat_defense,
    apply_combat_offense,
    apply_permanent_stat_boost,
    apply_stat_respec,
    ensure_and_assign_agency_role,
    get_agency_view_state,
    recharge_from_combat,
    revoke_agency_role,
    set_manual_focus,
    toggle_agency_mode,
)
from services.agency_ui import (
    AGENCY_CARD_H,
    AGENCY_CARD_W,
    AWAKENING_FILENAME,
    AgencyMenuView,
    AwakeningClimaxView,
    _get_agency_base_plate,
    _resolve_agency_backdrop_path,
    build_agency_fallback_text,
    render_agency_card,
    send_awakening_climax,
)
from services.anomalies import find_lock_guild
from services.combat import EnemyBattleView
from services.down import DownStruggleView
from services.profile_card import (
    CARD_H,
    CARD_W,
    PROFILE_CARD_FILENAME,
    ProfileCardView,
    _get_profile_base_plate,
    collect_profile_data,
    render_profile_card,
    resolve_backdrop_path,
)
from tests.conftest import FOREST_ID, GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage


@pytest.fixture(autouse=True)
def _reset_agency_caches():
    agency_mod._ENEMY_RECHARGE_TRACKER.clear()
    agency_mod._RECENT_AGENCY_ROLES.clear()
    yield
    agency_mod._ENEMY_RECHARGE_TRACKER.clear()
    agency_mod._RECENT_AGENCY_ROLES.clear()


def _extract_v2_payload(params) -> dict:
    if params.payload is not None:
        return params.payload
    for part in params.multipart:
        if part.get("name") == "payload_json":
            return json.loads(part["value"])
    raise AssertionError("No JSON payload found in handle_message_parameters output")


class _FakeHttpErrorResponse:
    def __init__(self, status: int, reason: str):
        self.status = status
        self.reason = reason


class _FakeNotFound(discord.NotFound):
    def __init__(self):
        super().__init__(_FakeHttpErrorResponse(404, "Not Found"), "Unknown Role")


class _FakeForbidden(discord.Forbidden):
    def __init__(self):
        super().__init__(_FakeHttpErrorResponse(403, "Forbidden"), "Missing Permissions")


class _FakeRole:
    def __init__(self, role_id: int, name: str):
        self.id = role_id
        self.name = name

    def __eq__(self, other):
        return isinstance(other, _FakeRole) and self.id == other.id

    def __hash__(self):
        return hash(self.id)


class _LaggyGuild:
    """Guild fake matching discord.py 2.7.1: create_role() does NOT populate guild._roles synchronously."""

    def __init__(
        self,
        guild_id: int,
        member_ids: tuple[int, ...] = (1, 2),
        *,
        with_fetch_roles: bool = False,
        forbid_create: bool = False,
        forbid_add: bool = False,
        forbid_remove: bool = False,
        gateway_delay_sec: float | None = None,
    ):
        self.id = guild_id
        self.name = f"World-{guild_id}"
        self.text_channels: list = []
        self.categories: list = []
        self._roles: dict[int, _FakeRole] = {}
        self._server_roles: dict[int, _FakeRole] = {}
        self.created_count = 0
        self.add_calls: list[tuple[int, int]] = []
        self.remove_calls: list[tuple[int, int]] = []
        self.forbid_create = forbid_create
        self.forbid_add = forbid_add
        self.forbid_remove = forbid_remove
        self.not_found_role_ids: set[int] = set()
        self.gateway_delay_sec = gateway_delay_sec
        self.members = {
            uid: SimpleNamespace(
                id=uid,
                roles=[],
                add_roles=self._make_add_roles(uid),
                remove_roles=self._make_remove_roles(uid),
            )
            for uid in member_ids
        }
        if with_fetch_roles:
            self.fetch_roles = self._fetch_roles

    def _make_add_roles(self, uid: int):
        async def _add(role, reason=None):
            if self.forbid_add:
                raise _FakeForbidden()
            if role.id in self.not_found_role_ids:
                raise _FakeNotFound()
            self.add_calls.append((uid, role.id))
            if role not in self.members[uid].roles:
                self.members[uid].roles.append(role)

        return _add

    def _make_remove_roles(self, uid: int):
        async def _rem(role, reason=None):
            if self.forbid_remove:
                raise _FakeForbidden()
            if role.id in self.not_found_role_ids:
                raise _FakeNotFound()
            self.remove_calls.append((uid, role.id))
            if role in self.members[uid].roles:
                self.members[uid].roles.remove(role)

        return _rem

    @property
    def roles(self) -> list[_FakeRole]:
        return list(self._roles.values())

    def get_role(self, role_id: int) -> _FakeRole | None:
        return self._roles.get(role_id)

    def get_member(self, user_id: int):
        return self.members.get(user_id)

    async def _fetch_roles(self) -> list[_FakeRole]:
        return list(self._server_roles.values())

    async def create_role(self, *, name: str, reason: str | None = None) -> _FakeRole:
        if self.forbid_create:
            raise _FakeForbidden()
        await asyncio.sleep(0.015)
        self.created_count += 1
        role = _FakeRole(self.id * 100 + self.created_count, name)
        self._server_roles[role.id] = role
        if self.gateway_delay_sec is not None:
            async def _deliver_gateway_event():
                await asyncio.sleep(self.gateway_delay_sec)
                self._roles[role.id] = role

            asyncio.create_task(_deliver_gateway_event())
        return role


def _with_message(i, *channels, guild=None):
    i.message = FakeMessage(1, None)
    i.message.embeds = [discord.Embed()]
    i.message.embeds[0].add_field(name="x", value="x")
    i.client = FakeBot(*channels)
    if guild is not None:
        i.guild = guild
    return i


# ==============================================================================
# 1. MIGRATION & CORE MODELS
# ==============================================================================


def test_init_db_v1_to_v2_migration_preserves_data_and_rejects_v3(tmp_path: Path):
    v1_db = tmp_path / "v1.db"
    fresh_db = tmp_path / "fresh.db"

    conn = sqlite3.connect(v1_db)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE players (
            user_id TEXT PRIMARY KEY,
            nickname TEXT,
            class_name TEXT,
            hp_current REAL,
            hp_max REAL,
            equipped TEXT,
            inventory TEXT,
            target TEXT,
            level INTEGER DEFAULT 1,
            slay_last_used REAL DEFAULT 0,
            taunt_last_used REAL DEFAULT 0,
            bolt_last_used REAL DEFAULT 0,
            heal_last_used REAL DEFAULT 0,
            party_id TEXT DEFAULT NULL,
            exp_current REAL DEFAULT 0,
            bonus_atk INTEGER DEFAULT 0,
            gather_last_used REAL DEFAULT 0,
            search_last_used REAL DEFAULT 0,
            explore_last_used REAL DEFAULT 0,
            hub_heal_last_used REAL DEFAULT 0,
            home_guild_id TEXT DEFAULT NULL,
            status TEXT DEFAULT 'ALIVE',
            struggle_clicks INTEGER DEFAULT 0,
            storage TEXT DEFAULT '{}',
            active_explore_thread_id TEXT DEFAULT NULL,
            sanctuary_thread_id TEXT DEFAULT NULL,
            sanctuary_message_id TEXT DEFAULT NULL,
            assault_last_used REAL DEFAULT 0,
            active_assault_thread_id TEXT DEFAULT NULL,
            pending_level_ups INTEGER DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE worlds (
            guild_id TEXT PRIMARY KEY,
            category_id TEXT,
            heart_channel_id TEXT,
            heart_message_id TEXT,
            hub_channel_id TEXT,
            heart_hp_current REAL DEFAULT 10000,
            heart_hp_max REAL DEFAULT 10000,
            created_at REAL DEFAULT 0,
            forest_unlock_done INTEGER DEFAULT 0,
            cave_unlocked INTEGER DEFAULT 0,
            expedition_active INTEGER DEFAULT 0,
            aria_intro_done INTEGER DEFAULT 0,
            help_unlocked INTEGER DEFAULT 0,
            aria_attacked_state INTEGER DEFAULT 0,
            forest_join_users_json TEXT DEFAULT '[]',
            quests_restocked_at REAL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT INTO players (user_id, nickname, class_name, hp_current, hp_max, equipped, inventory, level, bonus_atk) "
        "VALUES ('99', 'Kairos', 'WARRIOR', 92.5, 120.0, '{}', '{\"[ESSENCE]\": 50}', 2, 3)"
    )
    conn.execute("INSERT INTO worlds (guild_id, heart_hp_current, heart_hp_max) VALUES ('1000', 8750, 10000)")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    init_db(str(v1_db))
    init_db(str(v1_db))  # idempotent
    init_db(str(fresh_db))

    cm = sqlite3.connect(v1_db)
    cm.row_factory = sqlite3.Row
    cf = sqlite3.connect(fresh_db)
    try:
        assert cm.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
        for table in ("players", "worlds"):
            assert [r[1] for r in cm.execute(f"PRAGMA table_info({table})")] == [
                r[1] for r in cf.execute(f"PRAGMA table_info({table})")
            ]
        p_row = dict(cm.execute("SELECT * FROM players WHERE user_id = '99'").fetchone())
        assert (p_row["nickname"], p_row["hp_current"], p_row["bonus_atk"]) == ("Kairos", 92.5, 3)
        assert (p_row["agency_unlocked"], p_row["agency_key"], p_row["agency_mode"]) == (0, "BASE", "AUTO")
        assert (p_row["struggle_current"], p_row["struggle_burned_total"]) == (0.0, 0.0)
        assert (p_row["bonus_def"], p_row["bonus_hp"], p_row["peak_hp_pct_since_down"]) == (0, 0, 1.0)
        assert p_row["agency_temp_focus"] is None

        w_row = dict(cm.execute("SELECT * FROM worlds WHERE guild_id = '1000'").fetchone())
        assert (w_row["heart_hp_current"], w_row["agency_role_id"]) == (8750, None)

        # Future v3 database must be refused loudly
        cm.execute("PRAGMA user_version = 3")
        cm.commit()
    finally:
        cm.close()
        cf.close()

    with pytest.raises(RuntimeError, match="schema version 3"):
        init_db(str(v1_db))


def test_enemy_get_power_real_catalogs_and_lv2_threshold():
    classes_db = load_json(CLASSES_FILE)
    items_db = load_json(ITEMS_FILE)
    enemies_db = load_json(ENEMIES_FILE)
    bosses_db = load_json(BOSSES_FILE)
    min_ratio = float(get_config()["struggle_pwr_min_ratio"])

    lv2_powers: list[float] = []
    for cls_name, c_info in classes_db.items():
        p = Player(f"lv2_{cls_name}")
        p.class_name = cls_name
        p.level = 2
        p.hp_max = float(c_info["hp_max"] + c_info["hp_per_level"])
        p.hp_current = p.hp_max
        weapon = c_info["starting_weapon"]
        slot = items_db[weapon]["slot"]
        p.equip_item(weapon, slot)
        lv2_powers.append(p.get_power(items_db))

    min_lv2_pwr = min(lv2_powers)
    max_lv2_pwr = max(lv2_powers)

    def _pwr(entry: dict) -> float:
        return compute_entity_power(entry["hp_max"], entry["atk"], entry["def"])

    # Low-tier mobs must stay below 0.75x even against the lowest-PWR Lv. 2 class
    for low_mob in ("Wild Wolf", "Giant Bee"):
        assert _pwr(enemies_db[low_mob]) / min_lv2_pwr < min_ratio

    # Mid/high mobs & Raid Bosses must qualify for recharge even against the highest-PWR Lv. 2 class
    for qual_mob in ("Armored Boar", "Weaver Spider", "Bark Sentinel", "Ancient Root Bear"):
        assert _pwr(enemies_db[qual_mob]) / max_lv2_pwr >= min_ratio

    for boss_data in bosses_db.values():
        assert _pwr(boss_data) / max_lv2_pwr >= min_ratio


def test_player_def_hard_cap_75_pct_even_at_def_150():
    player = Player("1")
    player.hp_max = 100.0
    player.hp_current = 100.0
    player.bonus_def = 150
    assert player.get_total_def() == 150.0
    assert player.take_damage(100.0, defense=player.get_total_def()) == 25.0
    assert player.hp_current == 75.0


# ==============================================================================
# 2. AWAKENING, MASK & CONFISCATION
# ==============================================================================


async def test_level_up_to_lv2_awakens_agency_assigns_role_and_sends_c2_climax(make_player, make_cog, interaction, sql):
    levels_db = load_json(LEVELS_FILE)
    guild = _LaggyGuild(int(GUILD_ID), member_ids=(1,), gateway_delay_sec=0.05)
    await make_player("1", nickname="Kairos", class_name="WARRIOR", level=1, exp_current=levels_db["1"])

    cog = make_cog(PlayerSetup)
    i = interaction("1")
    i.guild = guild
    await cog.level_up_slash.callback(cog, i)

    player = await Player.create("1")
    assert (player.level, player.agency_unlocked, player.agency_key, player.agency_mode) == (2, 1, "BASE", "AUTO")
    assert player.struggle_current == 9.0
    assert guild.created_count == 1
    assert len(guild.add_calls) == 1
    stored = sql("SELECT agency_role_id FROM worlds WHERE guild_id = ?", (GUILD_ID,))[0][0]
    assert stored == str(guild.add_calls[0][1])

    followups = [m for m in i.sent if m.kind == "followup" and isinstance(m.view, AwakeningClimaxView)]
    assert len(followups) == 1
    f_msg = followups[0]
    assert isinstance(f_msg.view, AwakeningClimaxView)
    assert isinstance(f_msg.view, discord.ui.LayoutView)
    assert f_msg.content is None and f_msg.embed is None and f_msg.ephemeral is True
    assert isinstance(f_msg.file, discord.File) and f_msg.file.filename == AWAKENING_FILENAME
    with Image.open(io.BytesIO(f_msg.file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (1200, 500))

    # Subsequent /level_up to Lv. 3 must not re-send awakening climax or reset struggle
    player.exp_current = levels_db["2"]
    player.struggle_current = 4.0
    await player.save()
    i2 = interaction("1")
    i2.guild = guild
    await cog.level_up_slash.callback(cog, i2)
    assert [m for m in i2.sent if m.kind == "followup" and isinstance(m.view, AwakeningClimaxView)] == []
    assert (await Player.create("1")).struggle_current == 4.0


async def test_down_lv1_does_not_unlock_before_3rd_click_and_give_up_stays_locked(make_player, interaction):
    guild = _LaggyGuild(int(GUILD_ID), member_ids=(1,))
    await make_player("1", nickname="Kairos", level=1, hp_current=0.0, status="DOWN", agency_unlocked=0)
    view = DownStruggleView("1")

    for expected_clicks in (1, 2):
        i = interaction("1")
        i.guild = guild
        await view.btn_struggle(i)
        p = await Player.create("1")
        assert (p.struggle_clicks, p.status, p.agency_unlocked) == (expected_clicks, "DOWN", 0)
        assert guild.created_count == 0
        assert [m for m in i.sent if m.kind == "followup"] == []

    # [GIVE UP] after 2nd click keeps agency locked and creates no role
    i_giveup = interaction("1")
    i_giveup.guild = guild
    await view.btn_give_up(i_giveup)
    p_dead = await Player.create("1")
    assert (p_dead.status, p_dead.agency_unlocked) == ("DEAD", 0)
    assert guild.created_count == 0
    assert isinstance(i_giveup.sent[0].view, discord.ui.LayoutView) and i_giveup.sent[0].embed is None
    dead_texts = [item.content for item in i_giveup.sent[0].view.walk_children() if isinstance(item, discord.ui.TextDisplay)]
    assert not any("confiscated" in txt.lower() for txt in dead_texts)


async def test_down_lv1_3rd_click_forces_awakening_with_role_and_c2_climax(make_player, interaction):
    guild = _LaggyGuild(int(GUILD_ID), member_ids=(1,))
    await make_player("1", nickname="Kairos", level=1, hp_current=0.0, status="DOWN", struggle_clicks=2, agency_unlocked=0)
    view = DownStruggleView("1")

    i = interaction("1")
    i.guild = guild
    await view.btn_struggle(i)

    p = await Player.create("1")
    assert (p.status, p.hp_current, p.struggle_clicks) == ("ALIVE", 1.0, 0)
    assert (p.agency_unlocked, p.agency_key, p.agency_mode) == (1, "BASE", "AUTO")
    assert (p.struggle_current, p.peak_hp_pct_since_down) == (9.0, 0.0)
    assert guild.created_count == 1 and len(guild.add_calls) == 1

    followups = [m for m in i.sent if m.kind == "followup"]
    assert len(followups) == 1
    assert isinstance(followups[0].view, AwakeningClimaxView)
    assert followups[0].content is None and followups[0].embed is None and followups[0].ephemeral is True
    with Image.open(io.BytesIO(followups[0].file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (1200, 500))


# ==============================================================================
# 3. BURNING & FULL COVERAGE OF ALL 10 LIMITS
# ==============================================================================


async def test_burn_cooldown_class_skills_cap_growth_and_heal_down_guard(make_player, make_enemy, make_cog, interaction):
    now = time.time()
    cog = make_cog(Combat)
    await make_enemy("wild_1", hp_max=500.0, hp_current=500.0, atk=1.0, defense=0.0)

    # /slay on cooldown -> burns with Burning... cue and zero leaked struggle cost
    await make_player("1", class_name="WARRIOR", bonus_atk=10, slay_last_used=now, agency_unlocked=1, struggle_current=15.0)
    i_slay = interaction("1")
    await cog.slay_slash.callback(cog, i_slay, "wild_1")
    p1 = await Player.create("1")
    assert "Burning..." in i_slay.text
    assert p1.struggle_current < 15.0 and p1.struggle_burned_total > 0.0
    assert p1.get_struggle_cap() > 15.0

    # Insufficient struggle -> normal refusal, 0 spent
    p1.struggle_current = 1.0
    p1.slay_last_used = time.time()
    await p1.save()
    i_ref = interaction("1")
    await cog.slay_slash.callback(cog, i_ref, "wild_1")
    assert "Cooldown" in i_ref.text and "Burning..." not in i_ref.text
    assert (await Player.create("1")).struggle_current == 1.0

    # /bolt on cooldown -> burns
    await make_player("2", class_name="WIZARD", bonus_atk=10, bolt_last_used=now, agency_unlocked=1, struggle_current=15.0)
    i_bolt = interaction("2")
    await cog.bolt_slash.callback(cog, i_bolt, "wild_1")
    assert "Burning..." in i_bolt.text and (await Player.create("2")).struggle_current < 15.0

    # /taunt on cooldown -> burns
    await make_player("3", class_name="GUARDIAN", taunt_last_used=now, agency_unlocked=1, struggle_current=15.0)
    i_taunt = interaction("3")
    await cog.taunt_slash.callback(cog, i_taunt, "wild_1")
    assert "Burning..." in i_taunt.text and (await Player.create("3")).struggle_current < 15.0

    # /heal on [DOWN] target while on CD must NEVER burn [STRUGGLE]
    await make_player("4", class_name="HEALER", heal_last_used=now, agency_unlocked=1, struggle_current=15.0)
    await make_player("5", nickname="FallenAlly", hp_current=0.0, status="DOWN")
    i_heal_down = interaction("4")
    await cog.heal_slash.callback(cog, i_heal_down, "FallenAlly")
    assert "cannot be healed" in i_heal_down.text
    assert (await Player.create("4")).struggle_current == 15.0

    # /heal on ALIVE target while on CD -> burns
    await make_player("6", nickname="AliveAlly", hp_max=100.0, hp_current=40.0)
    i_heal_ok = interaction("4")
    await cog.heal_slash.callback(cog, i_heal_ok, "AliveAlly")
    heal_msg = i_heal_ok.sent[-1]
    assert heal_msg.embed is None and heal_msg.content is None
    assert isinstance(heal_msg.view, discord.ui.LayoutView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
        for item in heal_msg.view.walk_children()
    )
    assert (await Player.create("4")).struggle_current < 15.0
    assert (await Player.create("6")).hp_current == 55.0


async def test_burn_cooldown_gathering_search_hub_heal_and_full_bag_guard(make_player, make_cog, interaction):
    now = time.time()
    g_cog = make_cog(Gathering)
    p_cog = make_cog(PlayerSetup)

    # /gather with full material bag (18 slots of 9 [WOOD] = 162) on CD must NEVER burn [STRUGGLE]
    await make_player("1", gather_last_used=now, agency_unlocked=1, struggle_current=60.0, inventory={"[WOOD]": 18 * 9})
    i_full = interaction("1", channel_id=FOREST_ID, channel_name="forest")
    await g_cog.gather_slash.callback(g_cog, i_full)
    assert "bag is full" in i_full.text.lower()
    assert (await Player.create("1")).struggle_current == 60.0

    # /gather with free slot on CD -> burns
    await make_player("2", gather_last_used=now, agency_unlocked=1, struggle_current=60.0)
    i_gather = interaction("2", channel_id=FOREST_ID, channel_name="forest")
    await g_cog.gather_slash.callback(g_cog, i_gather)
    assert "Burning..." in i_gather.text
    assert (await Player.create("2")).struggle_current < 60.0

    # /search on CD -> burns
    await make_player("3", search_last_used=now, agency_unlocked=1, struggle_current=60.0)
    i_search = interaction("3", channel_id=FOREST_ID, channel_name="forest")
    await g_cog.search_slash.callback(g_cog, i_search)
    assert "Burning..." in i_search.text
    assert (await Player.create("3")).struggle_current < 60.0

    # /hub_heal on CD -> burns & full heals + updates peak_hp_pct_since_down
    await make_player(
        "4",
        hp_max=100.0,
        hp_current=20.0,
        peak_hp_pct_since_down=0.2,
        hub_heal_last_used=now,
        agency_unlocked=1,
        struggle_current=60.0,
    )
    i_hub = interaction("4", channel_id=HUB_ID, channel_name="hub")
    await p_cog.hub_heal_slash.callback(p_cog, i_hub)
    p4 = await Player.create("4")
    hub_msg = i_hub.sent[-1]
    assert hub_msg.embed is None and hub_msg.content is None
    assert isinstance(hub_msg.view, discord.ui.LayoutView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
        for item in hub_msg.view.walk_children()
    )
    assert (p4.hp_current, p4.peak_hp_pct_since_down) == (100.0, 1.0)
    assert p4.struggle_current < 60.0


async def test_burn_max_auto_attacks_anti_double_drain_and_attacker_save(make_player, make_enemy, interaction, sql):
    # Wild Wolf has max_auto_attacks == 3; player already used 3 attacks
    await make_enemy("wolf_1", nickname="Wild Wolf", hp_max=500.0, hp_current=500.0, atk=1.0, defense=0.0)
    await make_player("1", bonus_atk=10, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    sql("INSERT INTO enemy_attack_logs (instance_id, user_id, attacks_used) VALUES ('wolf_1', '1', 3)")

    view = EnemyBattleView("", "wolf_1", "Wild Wolf")
    i = _with_message(interaction("1"))
    await view.attack_button(i)

    # Anti-double-drain: paid ONLY auto_attack_limit (4.0), NOT also auto_flare_atk (3.0)
    # Note: hp_max=500 qualifies for +0.1 combat recharge (15.0 - 4.0 + 0.1 = 11.1), while burned_total proves exact spend.
    p1 = await Player.create("1")
    assert p1.struggle_burned_total == pytest.approx(4.0, abs=0.01)
    assert p1.struggle_current == pytest.approx(11.1, abs=0.01)
    assert (await Enemy.create("wolf_1")).hp_current == 490.0  # base 10 ATK, not 12.5!

    # Attacker state must also be persisted when counterattack deflects to a taunting Guardian
    await make_player("2", class_name="GUARDIAN", hp_max=200.0, hp_current=200.0)
    e = await Enemy.create("wolf_1")
    e.apply_taunt("2", time.time() + 300)
    await e.save()

    i2 = _with_message(interaction("1"))
    await view.attack_button(i2)
    p1_after_taunt = await Player.create("1")
    assert p1_after_taunt.struggle_burned_total == pytest.approx(8.0, abs=0.01)
    assert (await Player.create("2")).hp_current < 200.0

    # Attacker state must also be persisted on finishing kill
    e = await Enemy.create("wolf_1")
    e.hp_current = 5.0
    await e.save()
    i3 = _with_message(interaction("1"))
    await view.attack_button(i3)
    p1_after_kill = await Player.create("1")
    assert p1_after_kill.struggle_burned_total == pytest.approx(12.0, abs=0.01)
    assert not (await Enemy.create("wolf_1")).is_registered


# ==============================================================================
# 4. ANTI-EXPLOIT & CONCURRENCY SUITE
# ==============================================================================


async def test_two_step_lobbies_explore_and_assault_cancel_spends_zero_launch_burns(
    make_player, make_cog, interaction, monkeypatch, sql
):
    now = time.time()
    started_explorations: list[list[str]] = []

    async def fake_exploration(bot, channel, players, zone_name, party_id=None):
        started_explorations.append(sorted(players))

    monkeypatch.setattr("cogs.exploration.process_exploration", fake_exploration)

    # --- /explore Solo: open lobby -> Cancel (0 spent) -> Accept (burns atomically) ---
    await make_player("1", explore_last_used=now, agency_unlocked=1, struggle_current=60.0)
    exp_cog = make_cog(Exploration)
    i_open = interaction("1")
    await exp_cog.explore_slash.callback(exp_cog, i_open)
    open_msg = i_open.sent[-1]
    assert open_msg.embed is None and open_msg.content is None
    assert isinstance(open_msg.view, ExploreSoloView)
    assert (await Player.create("1")).struggle_current == 60.0

    i_cancel = _with_message(interaction("1"))
    await open_msg.view.btn_cancel.callback(i_cancel)
    assert (await Player.create("1")).struggle_current == 60.0

    solo_view = ExploreSoloView("1")
    i_accept = _with_message(interaction("1"))
    await solo_view.btn_accept.callback(i_accept)
    await asyncio.sleep(0)
    assert (await Player.create("1")).struggle_current < 60.0
    solo_msg = i_accept.sent[0]
    assert solo_msg.embed is None and solo_msg.content is None
    assert isinstance(solo_msg.view, discord.ui.LayoutView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
        for item in solo_msg.view.walk_children()
    )
    assert started_explorations == [["1"]]

    # --- /explore Party: Join is read-only, Start burns for CD members ---
    sql("INSERT INTO parties (party_id, party_name, leader_id) VALUES ('p1', 'Vanguard', '10')")
    await make_player("10", party_id="p1", explore_last_used=now, agency_unlocked=1, struggle_current=60.0)
    await make_player("11", party_id="p1", explore_last_used=now, agency_unlocked=1, struggle_current=60.0)
    p_view = ExplorePartyView("10", "Player10", "p1")
    await p_view.btn_join.callback(_with_message(interaction("11")))
    assert (await Player.create("10")).struggle_current == 60.0
    assert (await Player.create("11")).struggle_current == 60.0
    i_pstart = _with_message(interaction("10"))
    await p_view.btn_accept.callback(i_pstart)
    await asyncio.sleep(0)
    assert (await Player.create("10")).struggle_current < 60.0
    assert (await Player.create("11")).struggle_current < 60.0
    p_msg = i_pstart.sent[0]
    assert p_msg.embed is None and p_msg.content is None
    assert isinstance(p_msg.view, discord.ui.LayoutView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
        for item in p_msg.view.walk_children()
    )

    # --- /assault: open lobby & Join (Party) are read-only, Cancel spends 0, Start burns atomically ---
    zone, lairs = next(iter(load_json(ASSAULTS_FILE).items()))
    lair_id = next(iter(lairs))
    sql("INSERT INTO parties (party_id, party_name, leader_id) VALUES ('p2', 'Raiders', '20')")
    await make_player("20", party_id="p2", assault_last_used=now, agency_unlocked=1, struggle_current=60.0)
    await make_player("21", party_id="p2", assault_last_used=now, agency_unlocked=1, struggle_current=60.0)

    a_cog = make_cog(AssaultCog)
    i_aopen = interaction("20", channel_id=FOREST_ID, channel_name=zone)

    async def _orig_resp():
        return FakeMessage(901, i_aopen.channel)

    i_aopen.original_response = _orig_resp
    await a_cog.assault_slash.callback(a_cog, i_aopen, lair_id)
    assert isinstance(i_aopen.sent[0].view, AssaultLobbyView)
    assert (await Player.create("20")).struggle_current == 60.0

    lobby = i_aopen.sent[0].view
    await lobby.btn_join_party.callback(_with_message(interaction("21")))
    assert (await Player.create("21")).struggle_current == 60.0

    await lobby.btn_cancel.callback(_with_message(interaction("20")))
    assert (await Player.create("20")).struggle_current == 60.0
    assert (await Player.create("21")).struggle_current == 60.0

    # Launch a fresh lobby -> burns for both participants outside transaction()
    lobby2 = AssaultLobbyView("20", GUILD_ID, zone, lair_id, "p2")
    lobby2.joined_ids = ["20", "21"]
    i_astart = _with_message(interaction("20"))
    i_astart.guild = None
    threads: list[FakeChannel] = []

    async def fake_create_thread(**kwargs):
        ch = FakeChannel(str(800 + len(threads)))
        threads.append(ch)
        return ch

    i_astart.channel.create_thread = fake_create_thread
    await lobby2.btn_start.callback(i_astart)
    assert len(threads) == 1
    assert (await Player.create("20")).struggle_current < 60.0
    assert (await Player.create("21")).struggle_current < 60.0
    assert "Burning..." in i_astart.text


async def test_down_loop_1hp_anti_exploit_and_all_heal_sources_restore_peak(make_player, make_cog, interaction):
    levels_db = load_json(LEVELS_FILE)
    # 1) Fall from 100% HP (peak == 1.0 >= 0.40) and rise -> recharges +55% cap and resets peak to 0.0
    await make_player(
        "1",
        hp_max=100.0,
        hp_current=0.0,
        status="DOWN",
        struggle_clicks=2,
        agency_unlocked=1,
        struggle_current=0.0,
        peak_hp_pct_since_down=1.0,
    )
    view = DownStruggleView("1")
    await view.btn_struggle(interaction("1"))
    p = await Player.create("1")
    assert (p.status, p.hp_current, p.peak_hp_pct_since_down) == ("ALIVE", 1.0, 0.0)
    assert p.struggle_current == pytest.approx(round(15.0 * 0.55, 2), abs=0.01)

    # 2) Immediately fall DOWN again from 1 HP and rise -> 0 recharge!
    before = p.struggle_current
    p.take_damage(5.0)
    p.struggle_clicks = 2
    await p.save()
    await view.btn_struggle(interaction("1"))
    p_loop = await Player.create("1")
    assert p_loop.struggle_current == before
    assert p_loop.peak_hp_pct_since_down == 0.0

    # 3) All 4 heal sources lift peak_hp_pct_since_down >= 0.40
    # 3a) /hub_heal
    p_cog = make_cog(PlayerSetup)
    await make_player("2", hp_max=100.0, hp_current=1.0, peak_hp_pct_since_down=0.0)
    await p_cog.hub_heal_slash.callback(p_cog, interaction("2", channel_id=HUB_ID, channel_name="hub"))
    assert (await Player.create("2")).peak_hp_pct_since_down >= 0.40

    # 3b) /level_up (GUARDIAN hp_per_level == 40 on 100 hp_max -> 41/140 = 0.2929, start at 20 -> 60/140 = 0.4286)
    await make_player("3", class_name="GUARDIAN", level=1, exp_current=levels_db["1"], hp_max=100.0, hp_current=20.0, peak_hp_pct_since_down=0.0)
    await p_cog.level_up_slash.callback(p_cog, interaction("3"))
    assert (await Player.create("3")).peak_hp_pct_since_down >= 0.40

    # 3c) LevelUpView.btn_hp (+10 HP on 50/100 -> 60/110 = 0.5455 >= 0.40)
    await make_player("4", hp_max=100.0, hp_current=50.0, pending_level_ups=1, peak_hp_pct_since_down=0.0)
    lv_view = LevelUpView("4")
    await lv_view.btn_hp.callback(interaction("4"))
    p4 = await Player.create("4")
    assert p4.peak_hp_pct_since_down >= 0.40 and p4.bonus_hp == 10

    # 3d) /use [HEALTH_POTION] (+50 HP on 1/100 -> 51/100 = 0.51 >= 0.40)
    inv_cog = make_cog(Inventory)
    await make_player("5", hp_max=100.0, hp_current=1.0, peak_hp_pct_since_down=0.0, inventory={"[HEALTH_POTION]": 1})
    await inv_cog.use_slash.callback(inv_cog, interaction("5"), "[HEALTH_POTION]")
    assert (await Player.create("5")).peak_hp_pct_since_down >= 0.40


async def test_combat_recharge_anti_farming_cap_per_instance_and_low_pwr_zero(make_player, make_enemy):
    enemies_db = load_json(ENEMIES_FILE)
    items_db = load_json(ITEMS_FILE)
    max_per_enemy = float(get_config()["struggle_combat_max_gain_per_enemy"])

    # Lv. 2 Warrior hitting Wild Wolf -> 0 recharge
    p_lv2 = await make_player(
        "1",
        class_name="WARRIOR",
        level=2,
        hp_max=120.0,
        hp_current=120.0,
        equipped={"[MAIN-HAND]": "[WOODEN_SWORD]"},
        agency_unlocked=1,
        struggle_current=0.0,
        struggle_burned_total=200.0,  # large cap so cap doesn't hide per-enemy cap
    )
    wolf_data = enemies_db["Wild Wolf"]
    wolf = await make_enemy("wolf_low", nickname="Wild Wolf", hp_max=wolf_data["hp_max"], hp_current=wolf_data["hp_max"], atk=wolf_data["atk"], defense=wolf_data["def"])
    assert recharge_from_combat(p_lv2, wolf, 10.0, items_db, is_kill=True) == 0.0

    # 6 repeated hits + kill on Armored Boar -> strictly capped at struggle_combat_max_gain_per_enemy (8.0)
    boar_data = enemies_db["Armored Boar"]
    boar = await make_enemy(
        "boar_cap",
        nickname="Armored Boar",
        hp_max=boar_data["hp_max"],
        hp_current=boar_data["hp_max"],
        atk=boar_data["atk"] * 2,
        defense=boar_data["def"] * 2,
    )
    total_gained = 0.0
    for hit_idx in range(6):
        total_gained = round(
            total_gained + recharge_from_combat(p_lv2, boar, boar.hp_max, items_db, is_kill=(hit_idx == 5)),
            2,
        )
    assert 0.0 < total_gained <= max_per_enemy
    assert recharge_from_combat(p_lv2, boar, boar.hp_max, items_db, is_kill=True) == 0.0


async def test_focus_forge_and_respec_anti_exploit_pwr_parity_and_bounds(make_player):
    # GUARDIAN with 0 bonus stats must NEVER convert base class HP into ATK/DEF
    await make_player("1", class_name="GUARDIAN", hp_max=200.0, hp_current=200.0, agency_unlocked=1, struggle_current=90.0)
    p1 = await Player.create("1")
    st0 = get_agency_view_state(p1)
    assert st0["respec_sources"] == () and st0["can_respec"] is False
    ok_base, _ = await apply_stat_respec("1", "HP", "ATK")
    assert ok_base is False and (await Player.create("1")).struggle_current == 90.0

    # Permanent Forge (+1 ATK, +1 DEF, +10 HP)
    ok_a, p_a = await apply_permanent_stat_boost("1", "ATK")
    ok_d, p_d = await apply_permanent_stat_boost("1", "DEF")
    ok_h, p_h = await apply_permanent_stat_boost("1", "HP")
    assert ok_a and ok_d and ok_h
    assert (p_h.bonus_atk, p_h.bonus_def, p_h.bonus_hp, p_h.hp_max) == (1, 1, 10, 210.0)

    # Give bonus_hp = 30 to test exact PWR parity (1 ATK <-> 1 DEF <-> 30 HP = 3.0 PWR each)
    p_h.bonus_hp = 30
    p_h.hp_max = 230.0
    p_h.hp_current = 230.0
    p_h.struggle_current = 90.0
    await p_h.save()
    pwr_before = p_h.get_power()

    ok_r1, p_r1 = await apply_stat_respec("1", "HP", "ATK")
    assert ok_r1 and (p_r1.bonus_hp, p_r1.bonus_atk, p_r1.hp_max) == (0, 2, 200.0)
    assert p_r1.get_power() == pwr_before

    ok_r2, p_r2 = await apply_stat_respec("1", "ATK", "DEF")
    assert ok_r2 and (p_r2.bonus_atk, p_r2.bonus_def) == (1, 2)
    assert p_r2.get_power() == pwr_before

    # Never allow negative bonus stats or hp_max < 10
    p_r2.bonus_hp = 30
    p_r2.hp_max = 30.0
    p_r2.hp_current = 30.0
    await p_r2.save()
    ok_floor, _ = await apply_stat_respec("1", "HP", "ATK")
    assert ok_floor is False  # 30 - 30 = 0 < 10.0 floor

    # Manual Focus (ATK x1.35, DEF -35%, HP Vital Surge 10% heal) consumes exactly 3 charges
    p_f = await Player.create("1")
    p_f.hp_max = 100.0
    p_f.hp_current = 50.0
    p_f.peak_hp_pct_since_down = 0.0
    p_f.struggle_current = 40.0
    await p_f.save()

    ok_fa, p_fa = await set_manual_focus("1", "ATK")
    assert ok_fa and p_fa.agency_temp_focus == {"stat": "ATK", "charges": 3}
    for _ in range(3):
        dmg, trig, healed = apply_combat_offense(p_fa, 10.0)
        assert (dmg, trig, healed) == (13.5, True, 0.0)
    assert p_fa.agency_temp_focus is None

    ok_fh, p_fh = await set_manual_focus("1", "HP")
    assert ok_fh
    dmg, trig, healed = apply_combat_offense(p_fh, 10.0)
    assert (dmg, trig, healed) == (10.0, True, 10.0)
    assert p_fh.hp_current == 60.0 and p_fh.peak_hp_pct_since_down == 0.6

    ok_fd, p_fd = await set_manual_focus("1", "DEF")
    assert ok_fd
    eff_in, trig_d = apply_combat_defense(p_fd, 20.0, 0.0)
    assert (eff_in, trig_d) == (13.0, True)


async def test_auto_defense_flare_all_4_sources_manual_hold_and_down_dead_guards(
    make_player, make_enemy, make_cog, interaction, sql
):
    now = time.time()

    # 1) EnemyBattleView counterattack (AUTO triggers on >= 15% hp_max hit)
    await make_player("1", hp_max=100.0, hp_current=100.0, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    await make_enemy("e_cnt", nickname="Wild Wolf", hp_max=500.0, hp_current=500.0, atk=20.0, defense=0.0)
    view = EnemyBattleView("", "e_cnt", "Wild Wolf")
    await view.attack_button(_with_message(interaction("1")))
    p1 = await Player.create("1")
    # 20 * 0.75 = 15.0 damage -> 85.0 HP; spent 3.0 offense + 3.0 defense = 6.0 -> 9.0 remaining
    assert p1.hp_current == 85.0 and p1.struggle_current == pytest.approx(9.0, abs=0.01)

    # 2) Combat._tick_raid_boss (raidboss_ai_loop)
    rb_chan = FakeChannel(FOREST_ID)
    rb_chan.guild = SimpleNamespace(id=int(GUILD_ID))
    c_cog = make_cog(Combat, FakeBot(rb_chan))
    await make_player("2", hp_max=100.0, hp_current=100.0, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    await make_enemy(
        "rb_1",
        nickname="[RAIDBOSS] The World Devourer",
        hp_max=2000.0,
        hp_current=2000.0,
        atk=30.0,
        defense=3.0,
        is_boss=1,
        boss_next_attack=now - 5,
        boss_target_id="2",
        spawn_channel_id=FOREST_ID,
        spawn_message_id="999",
    )
    await c_cog._tick_raid_boss({"instance_id": "rb_1"}, now, load_json(BOSSES_FILE), load_json(ITEMS_FILE))
    p2 = await Player.create("2")
    assert p2.hp_current == 77.5 and p2.struggle_current == pytest.approx(12.0, abs=0.01)
    assert any("Burning..." in (m.content or "") for m in rb_chan.sent)

    # 3) AssaultCog._monitor_assault (assault_monitor_loop Phase 2)
    a_thread = FakeChannel("710")
    a_cog = make_cog(AssaultCog, FakeBot(a_thread))
    await make_player("3", hp_max=100.0, hp_current=100.0, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    await make_enemy(
        "aboss_1",
        nickname="Alpha Wolf",
        hp_max=500.0,
        hp_current=500.0,
        atk=20.0,
        defense=0.0,
        is_boss=2,
        boss_next_attack=now - 5,
        dungeon_thread_id="710",
    )
    zone, lairs = next(iter(load_json(ASSAULTS_FILE).items()))
    lair_id = next(iter(lairs))
    assault_row = {
        "thread_id": "710",
        "guild_id": GUILD_ID,
        "zone": zone,
        "lair_id": lair_id,
        "mode": "SOLO",
        "phase": 2,
        "leader_id": "3",
        "participants_json": json.dumps(["3"]),
        "boss_instance_id": "aboss_1",
        "started_at": now - 60,
        "expire_time": now + 300,
    }
    await a_cog._monitor_assault(assault_row, now)
    p3 = await Player.create("3")
    assert p3.hp_current == 85.0 and p3.struggle_current == pytest.approx(12.0, abs=0.01)
    assert any("Burning..." in (m.content or "") for m in a_thread.sent)

    # 4) WorldSystem._tick_wild_event (wild_event_combat_loop)
    ev_thread = FakeChannel("720")
    ev_guild = SimpleNamespace(
        id=int(GUILD_ID),
        get_thread=lambda tid: ev_thread if tid == 720 else None,
        get_channel=lambda cid: None,
    )
    w_bot = FakeBot(ev_thread)
    w_bot.get_guild = lambda gid: ev_guild if gid == int(GUILD_ID) else None
    w_cog = make_cog(WorldSystem, w_bot)
    await make_player("4", hp_max=100.0, hp_current=100.0, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    await make_enemy("ev_mob_1", nickname="Wild Wolf", hp_max=100.0, hp_current=100.0, atk=20.0, defense=0.0, dungeon_thread_id="720")
    ev_row = {
        "thread_id": "720",
        "guild_id": GUILD_ID,
        "channel_id": FOREST_ID,
        "zone": "forest",
        "event_id": "wolf_pack",
        "event_name": "Wolf Pack",
        "mob_name": "Wild Wolf",
        "participants_json": json.dumps(["4"]),
        "started_at": now - 30,
        "expire_time": now + 300,
        "announce_message_id": None,
    }
    await w_cog._tick_wild_event(ev_row, now, load_json(ENEMIES_FILE), load_json(ITEMS_FILE), 1)
    p4 = await Player.create("4")
    assert p4.hp_current == 85.0 and p4.struggle_current == pytest.approx(12.0, abs=0.01)
    assert any(
        m.embed is None
        and m.content is None
        and isinstance(m.view, discord.ui.LayoutView)
        and any(
            isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
            for item in m.view.walk_children()
        )
        for m in ev_thread.sent
    )

    # MANUAL holds energy (zero auto defense or auto offense burn); toggle_agency_mode flips AUTO <-> MANUAL
    await make_player("5", hp_max=100.0, hp_current=100.0, agency_unlocked=1, agency_mode="AUTO", struggle_current=15.0)
    p_man, new_mode = await toggle_agency_mode("5")
    assert new_mode == "MANUAL" and p_man.agency_mode == "MANUAL"
    assert apply_combat_offense(p_man, 10.0) == (10.0, False, 0.0)
    assert apply_combat_defense(p_man, 50.0, 0.0) == (50.0, False)
    assert p_man.struggle_current == 15.0

    # [DOWN] / [DEAD] guard: never burns struggle or consumes Focus charges
    for st in ("DOWN", "DEAD"):
        p_ko = await make_player(
            f"ko_{st}",
            hp_max=100.0,
            hp_current=0.0,
            status=st,
            agency_unlocked=1,
            agency_mode="AUTO",
            struggle_current=12.0,
            agency_temp_focus={"stat": "DEF", "charges": 3},
        )
        assert apply_combat_defense(p_ko, 40.0, 0.0) == (40.0, False)
        assert (p_ko.struggle_current, p_ko.agency_temp_focus["charges"]) == (12.0, 3)
        p_ko.agency_temp_focus = {"stat": "ATK", "charges": 3}
        assert apply_combat_offense(p_ko, 20.0) == (20.0, False, 0.0)
        assert (p_ko.struggle_current, p_ko.agency_temp_focus["charges"]) == (12.0, 3)


async def test_concurrent_double_clicks_boost_respec_and_slay_never_negative(make_player, make_enemy, make_cog, interaction):
    # Simultaneous permanent boosts with struggle for only 1 (25.0)
    await make_player("1", agency_unlocked=1, struggle_current=25.0)
    r_boost = await asyncio.gather(apply_permanent_stat_boost("1", "ATK"), apply_permanent_stat_boost("1", "DEF"))
    p1 = await Player.create("1")
    assert sorted(ok for ok, _ in r_boost) == [False, True]
    assert p1.struggle_current == 0.0 and (p1.bonus_atk + p1.bonus_def) == 1

    # Simultaneous respecs with struggle for only 1 (15.0)
    await make_player("2", bonus_atk=2, agency_unlocked=1, struggle_current=15.0)
    r_respec = await asyncio.gather(apply_stat_respec("2", "ATK", "DEF"), apply_stat_respec("2", "ATK", "DEF"))
    p2 = await Player.create("2")
    assert sorted(ok for ok, _ in r_respec) == [False, True]
    assert p2.struggle_current == 0.0 and (p2.bonus_atk, p2.bonus_def) == (1, 1)

    # Simultaneous /slay while on CD with struggle for only 1 burn
    await make_enemy("e_race", hp_max=500.0, hp_current=500.0, defense=0.0)
    await make_player(
        "3",
        class_name="WARRIOR",
        bonus_atk=10,
        slay_last_used=time.time(),
        agency_unlocked=1,
        agency_mode="MANUAL",
        struggle_current=6.0,
    )
    cog = make_cog(Combat)
    both = [interaction("3"), interaction("3")]
    await asyncio.gather(*(cog.slay_slash.callback(cog, i, "e_race") for i in both))
    p3 = await Player.create("3")
    assert p3.struggle_current >= 0.0
    assert sorted("Cooldown" in i.text for i in both) == [False, True]
    assert (await Enemy.create("e_race")).hp_current == 480.0


async def test_role_gateway_lag_race_multiserver_recreation_confiscation_and_403_resilience(
    make_player, interaction, sql
):
    sql("INSERT INTO worlds (guild_id, hub_channel_id) VALUES ('2000', '3000')")

    # 1) Realistic discord.py 2.7.1 Gateway lag race: create_role does NOT populate guild._roles synchronously
    g1 = _LaggyGuild(int(GUILD_ID), member_ids=(1, 2), gateway_delay_sec=0.08)
    await asyncio.gather(
        ensure_and_assign_agency_role(g1, "1"),
        ensure_and_assign_agency_role(g1, "2"),
    )
    assert g1.created_count == 1
    assert [r.id for r in g1.members[1].roles] == [int(GUILD_ID) * 100 + 1]
    assert [r.id for r in g1.members[2].roles] == [int(GUILD_ID) * 100 + 1]

    # 2) Multi-server isolation (guild 2000 creates its own role and DB entry)
    g2 = _LaggyGuild(2000, member_ids=(1, 2), with_fetch_roles=True)
    await asyncio.gather(
        ensure_and_assign_agency_role(g2, "1"),
        ensure_and_assign_agency_role(g2, "2"),
    )
    assert g2.created_count == 1
    r1_db = sql("SELECT agency_role_id FROM worlds WHERE guild_id = ?", (GUILD_ID,))[0][0]
    r2_db = sql("SELECT agency_role_id FROM worlds WHERE guild_id = '2000'")[0][0]
    assert r1_db != r2_db

    # 3) Admin deletes role -> NotFound evicts cache -> next call recreates and updates DB
    deleted_id = int(r1_db)
    g1.not_found_role_ids.add(deleted_id)
    g1._roles.pop(deleted_id, None)
    g1._server_roles.pop(deleted_id, None)
    g1.members[1].roles.clear()
    await ensure_and_assign_agency_role(g1, "1")  # hits cache -> 404 -> evicts
    assert GUILD_ID not in agency_mod._RECENT_AGENCY_ROLES
    await ensure_and_assign_agency_role(g1, "1")  # recreates
    assert g1.created_count == 2
    new_r1_db = sql("SELECT agency_role_id FROM worlds WHERE guild_id = ?", (GUILD_ID,))[0][0]
    assert new_r1_db == str(int(GUILD_ID) * 100 + 2)

    # 4) Watchdog lock guild routing
    assert await find_lock_guild("agency_role_12345") == "12345"

    # 5) Confiscation on [GIVE UP]: clears state, marks embed_dead, revokes Discord role
    await make_player(
        "1",
        status="DOWN",
        hp_current=0.0,
        agency_unlocked=1,
        struggle_current=10.0,
        agency_temp_focus={"stat": "ATK", "charges": 2},
    )
    new_role = _FakeRole(int(new_r1_db), AGENCY_ROLE_NAME)
    g1._roles[new_role.id] = new_role
    g1.members[1].roles = [new_role]
    d_view = DownStruggleView("1")
    i_giveup = interaction("1")
    i_giveup.guild = g1
    await d_view.btn_give_up(i_giveup)

    p_dead = await Player.create("1")
    assert (p_dead.status, p_dead.agency_unlocked, p_dead.struggle_current, p_dead.agency_temp_focus) == (
        "DEAD",
        0,
        0.0,
        None,
    )
    assert isinstance(i_giveup.sent[0].view, discord.ui.LayoutView) and i_giveup.sent[0].embed is None
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "[PLAYERAGENCY] confiscated." in item.content
        for item in i_giveup.sent[0].view.walk_children()
    )
    assert (1, new_role.id) in g1.remove_calls
    assert g1.members[1].roles == []

    # 6) 403 Forbidden resilience on create_role / add_roles / remove_roles
    g_forbid = _LaggyGuild(3000, member_ids=(1,), forbid_create=True, forbid_add=True, forbid_remove=True)
    await ensure_and_assign_agency_role(g_forbid, "1")
    g_forbid._roles[99] = _FakeRole(99, AGENCY_ROLE_NAME)
    g_forbid.members[1].roles = [g_forbid._roles[99]]
    await ensure_and_assign_agency_role(g_forbid, "1")
    await revoke_agency_role(g_forbid, "1")


# ==============================================================================
# 5. UI V2, PERCEPTUAL RENDER & ZERO-NUMBER LEAK
# ==============================================================================


async def test_profile_locked_vs_unlocked_v2_serialization_and_bonus_def(make_player):
    await make_player("1", nickname="Kairos", level=1, agency_unlocked=0, bonus_def=0)
    d_locked = await collect_profile_data(await Player.create("1"), GUILD_ID)
    assert d_locked["agency_unlocked"] is False
    w_locked = render_profile_card(d_locked)

    p = await Player.create("1")
    p.level = 2
    p.agency_unlocked = 1
    p.bonus_def = 4
    await p.save()
    d_unlocked = await collect_profile_data(await Player.create("1"), GUILD_ID)
    assert (d_unlocked["agency_unlocked"], d_unlocked["bonus_def"]) == (True, 4)
    w_unlocked = render_profile_card(d_unlocked)

    assert w_locked != w_unlocked
    for raw in (w_locked, w_unlocked):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (CARD_W, CARD_H))

    # V2 serialization: locked (1 component, 0 buttons) vs unlocked (2 components, [PLAYERAGENCY] button)
    flags = discord.MessageFlags(ephemeral=True)
    v_locked = ProfileCardView("Kairos", user_id="1", agency_unlocked=False)
    p_locked = _extract_v2_payload(
        wh_handle_message_parameters(view=v_locked, file=discord.File(io.BytesIO(w_locked), filename=PROFILE_CARD_FILENAME), flags=flags)
    )
    assert p_locked["flags"] & (1 << 15)
    assert "content" not in p_locked and "embeds" not in p_locked
    assert len(p_locked["components"]) == 1

    v_unlocked = ProfileCardView("Kairos", user_id="1", agency_unlocked=True)
    p_unlocked = _extract_v2_payload(
        wh_handle_message_parameters(view=v_unlocked, file=discord.File(io.BytesIO(w_unlocked), filename=PROFILE_CARD_FILENAME), flags=flags)
    )
    assert p_unlocked["flags"] & (1 << 15)
    assert "content" not in p_unlocked and "embeds" not in p_unlocked
    assert len(p_unlocked["components"]) == 2
    assert p_unlocked["components"][1]["components"][0]["label"] == "[PLAYERAGENCY]"


async def test_agency_menu_ui_zero_number_leak_grammar_navigation_and_v2_fallbacks(make_player, interaction, monkeypatch):
    # 1) Cache bounds & immutability
    assert _get_agency_base_plate.cache_info().maxsize <= 2
    assert _get_profile_base_plate.cache_info().maxsize <= 2
    plate_snap = _get_agency_base_plate(_resolve_agency_backdrop_path()).tobytes()
    p_plate_snap = _get_profile_base_plate(resolve_backdrop_path("profile_backdrop")).tobytes()

    await make_player(
        "42",
        nickname="Kairos",
        class_name="WARRIOR",
        level=3,
        agency_unlocked=1,
        struggle_current=80.0,
        struggle_burned_total=36.0,
        bonus_atk=2,
        agency_temp_focus={"stat": "ATK", "charges": 3},
    )
    state = get_agency_view_state(await Player.create("42"))
    card_bytes = render_agency_card("Kairos", state)
    with Image.open(io.BytesIO(card_bytes)) as im:
        assert (im.format, im.size) == ("WEBP", (AGENCY_CARD_W, AGENCY_CARD_H))
    assert _get_agency_base_plate(_resolve_agency_backdrop_path()).tobytes() == plate_snap
    assert _get_profile_base_plate(resolve_backdrop_path("profile_backdrop")).tobytes() == p_plate_snap

    # 2) Zero-digit leak, Style Bible Sezione 0 grammar (no ':' inside '[...]'), and 2-ActionRow Select layout
    fb_text = build_agency_fallback_text("Kairos", state)
    assert not re.search(r"\d", fb_text), f"Digit leaked in fallback text: {fb_text!r}"

    expected_action_labels = [
        "[FOCUS] ATK",
        "[FOCUS] DEF",
        "[FOCUS] HP",
        "[FORGE] +ATK",
        "[FORGE] +DEF",
        "[FORGE] +HP",
        "[RESPEC]",
    ]

    def _assert_clean_text(val: str, context: str) -> None:
        assert not re.search(r"\d", val), f"Digit leaked in {context}: {val!r}"
        assert not re.search(r"\[[^\]]*:[^\]]*\]", val), f"Colon inside [] in {context}: {val!r}"

    def _assert_clean_components(items):
        for item in items:
            for key in ("label", "placeholder"):
                val = item.get(key)
                if val is not None:
                    _assert_clean_text(str(val), key)
            for opt in item.get("options", []):
                _assert_clean_text(str(opt.get("label", "")), "option.label")
                if opt.get("description") is not None:
                    _assert_clean_text(str(opt.get("description")), "option.description")
            if "components" in item:
                _assert_clean_components(item["components"])

    for respec_open in (False, True):
        for fb in (None, fb_text):
            av = AgencyMenuView("42", "Kairos", state, respec_open=respec_open, fallback_text=fb, can_act=True)
            atts = [] if fb else [discord.File(io.BytesIO(card_bytes), filename=agency_ui.AGENCY_CARD_FILENAME)]
            payload = _extract_v2_payload(wh_handle_message_parameters(view=av, attachments=atts))
            http_handle_message_parameters(view=av, attachments=[] if fb else [discord.File(io.BytesIO(card_bytes), filename=agency_ui.AGENCY_CARD_FILENAME)])
            assert payload["flags"] & (1 << 15)
            assert "content" not in payload and "embeds" not in payload
            assert len(payload["components"]) == 3  # Container + exactly 2 ActionRows

            row1 = payload["components"][1]["components"]
            row2 = payload["components"][2]["components"]
            assert len(row1) == 1 and row1[0]["type"] == 3  # Select
            assert len(row2) == 2 and all(btn["type"] == 2 for btn in row2)  # 2 Buttons
            assert row2[0]["label"] in ("[AUTO]", "[MANUAL]")
            assert row2[1]["label"] == "[PROFILE]"

            select_comp = row1[0]
            opts = select_comp["options"]
            if not respec_open:
                assert select_comp["placeholder"] == "[PLAYERAGENCY] — SELECT ACTION"
                assert [o["label"] for o in opts] == expected_action_labels
                assert all(o.get("description") in {"Active", "Ready", "Dormant"} for o in opts)
                assert opts[0]["description"] == "Active"  # ATK focus active
                assert opts[1]["description"] == "Ready"
                assert opts[3]["description"] == "Ready"
                assert opts[6]["description"] == "Ready"
            else:
                assert select_comp["placeholder"] == "[RESPEC]"
                assert opts[-1]["label"] == "[BACK]"
                assert opts[-1]["description"] == "Return to actions"
                assert [o["label"] for o in opts[:-1]] == ["[ATK] → [DEF]", "[ATK] → [HP]"]

            _assert_clean_components(payload["components"])

    # can_act=False keeps all 7 options visible while disabling Select and mode toggle (not [PROFILE])
    av_disabled = AgencyMenuView("42", "Kairos", state, respec_open=True, can_act=False)
    assert av_disabled.respec_open is False
    p_dis = _extract_v2_payload(
        wh_handle_message_parameters(
            view=av_disabled,
            attachments=[discord.File(io.BytesIO(card_bytes), filename=agency_ui.AGENCY_CARD_FILENAME)],
        )
    )
    assert len(p_dis["components"]) == 3
    assert p_dis["components"][1]["components"][0]["disabled"] is True
    assert len(p_dis["components"][1]["components"][0]["options"]) == 7
    assert p_dis["components"][2]["components"][0]["disabled"] is True
    assert p_dis["components"][2]["components"][1].get("disabled", False) is False
    _assert_clean_components(p_dis["components"])

    # 3) Non-owner rejection on ProfileCardView and AgencyMenuView
    pv = ProfileCardView("Kairos", user_id="42", agency_unlocked=True)
    i_other = interaction("99")
    await pv._open_agency_menu(i_other)
    assert "does not belong" in i_other.text

    av_own = AgencyMenuView("42", "Kairos", state)
    i_other2 = interaction("99")
    assert await av_own.interaction_check(i_other2) is False
    assert "does not belong" in i_other2.text

    # 4) Live in-place navigation: Profile -> Agency -> Toggle -> Focus -> Forge -> Respec -> Back -> Respec -> Profile
    edits: list[dict] = []

    def _make_nav_inter(data=None):
        inter = interaction("42")
        inter.user.display_avatar = None
        inter.data = data or {}

        async def _edit_orig(**kw):
            _extract_v2_payload(
                wh_handle_message_parameters(view=kw["view"], attachments=kw.get("attachments", discord.utils.MISSING))
            )
            edits.append(kw)

        inter.edit_original_response = _edit_orig
        return inter

    await pv._open_agency_menu(_make_nav_inter())
    assert isinstance(edits[-1]["view"], AgencyMenuView)
    await edits[-1]["view"]._on_toggle_mode(_make_nav_inter())
    assert edits[-1]["view"].state["mode"] == "MANUAL"

    await edits[-1]["view"]._on_select_action(_make_nav_inter(data={"values": ["focus:DEF"]}))
    assert edits[-1]["view"].state["active_focus"] == "DEF"
    assert edits[-1]["view"].respec_open is False

    bonus_before = (await Player.create("42")).bonus_atk
    await edits[-1]["view"]._on_select_action(_make_nav_inter(data={"values": ["forge:ATK"]}))
    assert (await Player.create("42")).bonus_atk == bonus_before + 1

    await edits[-1]["view"]._on_select_action(_make_nav_inter(data={"values": ["respec"]}))
    assert edits[-1]["view"].respec_open is True
    await edits[-1]["view"]._on_select_respec(_make_nav_inter(data={"values": [agency_ui._RESPEC_BACK_VALUE]}))
    assert edits[-1]["view"].respec_open is False

    await edits[-1]["view"]._on_select_action(_make_nav_inter(data={"values": ["respec"]}))
    assert edits[-1]["view"].respec_open is True
    await edits[-1]["view"]._on_select_respec(_make_nav_inter(data={"values": ["ATK:DEF"]}))
    assert edits[-1]["view"].respec_open is False

    # Return to /profile with simulated Pillow failure -> fallback V2 MUST preserve [PLAYERAGENCY] button
    monkeypatch.setattr(profile_card, "render_profile_card", lambda data, av: (_ for _ in ()).throw(RuntimeError("boom")))
    await edits[-1]["view"]._on_back_profile(_make_nav_inter())
    fb_profile_view = edits[-1]["view"]
    assert isinstance(fb_profile_view, ProfileCardView)
    assert edits[-1]["attachments"] == []
    assert len(fb_profile_view.children) == 2

    # 5) Dormant selections & race condition followups (zero digits, zero ':' in [])
    await make_player("43", nickname="Low", class_name="WARRIOR", level=2, agency_unlocked=1, struggle_current=0.0, bonus_atk=0)
    low_state = get_agency_view_state(await Player.create("43"))
    av_low = AgencyMenuView("43", "Low", low_state)
    p_low = _extract_v2_payload(
        wh_handle_message_parameters(
            view=av_low,
            attachments=[discord.File(io.BytesIO(card_bytes), filename=agency_ui.AGENCY_CARD_FILENAME)],
        )
    )
    low_opts = p_low["components"][1]["components"][0]["options"]
    assert len(low_opts) == 7
    assert all(o["description"] == "Dormant" for o in low_opts)

    def _make_inter_for(uid: str, values: list[str]):
        inter = interaction(uid)
        inter.user.display_avatar = None
        inter.data = {"values": values}

        async def _edit_orig(**kw):
            _extract_v2_payload(
                wh_handle_message_parameters(view=kw["view"], attachments=kw.get("attachments", discord.utils.MISSING))
            )
            edits.append(kw)

        inter.edit_original_response = _edit_orig
        return inter

    for val, expected_msg in (
        ("focus:ATK", "Not enough [STRUGGLE]."),
        ("forge:ATK", "Not enough [STRUGGLE]."),
        ("respec", "No allocatable stats to [RESPEC]."),
    ):
        inter = _make_inter_for("43", [val])
        await av_low._on_select_action(inter)
        assert edits[-1]["view"].respec_open is False
        followups = [m for m in inter.sent if m.kind == "followup"]
        assert len(followups) == 1 and followups[0].ephemeral is True
        assert followups[0].content == expected_msg
        _assert_clean_text(followups[0].content, "followup")

    # Allocatable stats present, insufficient struggle -> [RESPEC] returns Not enough [STRUGGLE].
    await make_player("44", nickname="Race", class_name="WARRIOR", level=2, agency_unlocked=1, struggle_current=20.0, bonus_atk=1)
    race_state = get_agency_view_state(await Player.create("44"))
    av_race = AgencyMenuView("44", "Race", race_state, respec_open=True)
    p_race_drop = await Player.create("44")
    p_race_drop.struggle_current = 0.0
    await p_race_drop.save()

    inter_respec_open = _make_inter_for("44", ["respec"])
    await av_race._on_select_action(inter_respec_open)
    assert edits[-1]["view"].respec_open is False
    fu_open = [m for m in inter_respec_open.sent if m.kind == "followup"]
    assert len(fu_open) == 1 and fu_open[0].ephemeral is True
    assert fu_open[0].content == "Not enough [STRUGGLE]."
    _assert_clean_text(fu_open[0].content, "followup")

    inter_respec_exec = _make_inter_for("44", ["ATK:DEF"])
    await av_race._on_select_respec(inter_respec_exec)
    assert edits[-1]["view"].respec_open is False
    fu_exec = [m for m in inter_respec_exec.sent if m.kind == "followup"]
    assert len(fu_exec) == 1 and fu_exec[0].ephemeral is True
    assert fu_exec[0].content == "Not enough [STRUGGLE]."
    _assert_clean_text(fu_exec[0].content, "followup")

    # 6) send_awakening_climax fallback V2 when Pillow fails (never raises, sends LayoutView TextDisplay without file)
    monkeypatch.setattr(agency_ui, "render_npc_dialogue_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    sent_climax: list[dict] = []

    class _FakeFollowup:
        async def send(self, **kw):
            fl = discord.MessageFlags(ephemeral=bool(kw.get("ephemeral", False)))
            payload = _extract_v2_payload(
                wh_handle_message_parameters(view=kw["view"], file=kw.get("file", discord.utils.MISSING), flags=fl)
            )
            assert payload["flags"] & (1 << 15) and payload["flags"] & (1 << 6)
            assert "content" not in payload and "embeds" not in payload
            sent_climax.append(kw)

    await send_awakening_climax(_FakeFollowup(), "forced_down", "Kairos", ephemeral=True)
    assert len(sent_climax) == 1 and "file" not in sent_climax[0]
    assert isinstance(sent_climax[0]["view"], AwakeningClimaxView)
