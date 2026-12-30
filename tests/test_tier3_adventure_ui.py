"""Tests for Tier 3.1 & 3.2 Hybrid Narrator C2 UI (/explore, Dungeon Crawler, /expedition)."""
import ast
import io
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import discord
from discord.http import handle_message_parameters
from discord.ui.view import ViewStore
from PIL import Image

import cogs.expedition as exp_cog_mod
import cogs.exploration as explore_cog_mod
import core.paths
import services.adventure_ui as adventure_ui
import services.ui_v2 as ui_v2
from cogs.expedition import Expedition
from cogs.exploration import Exploration, ExplorePartyView, ExploreSoloView
from core.config import load_json
from core.paths import DUNGEONS_FILE, ENEMIES_FILE, EXPEDITIONS_FILE
from models.dungeon import DungeonInstance
from models.enemy import Enemy
from services.adventure_ui import (
    NARRATOR_MAX_CHARS,
    build_dungeon_chest_loot_copy,
    build_dungeon_discovery_copy,
    build_dungeon_room_cleared_copy,
    build_dungeon_room_copy,
    build_expedition_finish_v2,
    build_expedition_intro_v2,
    build_expedition_recruit_copy,
    build_expedition_stage_copy,
    build_explore_party_copy,
    build_explore_solo_copy,
    build_explore_started_details,
    build_explore_thread_active_v2,
    build_explore_trail_loot_v2,
    edit_adventure_interaction,
    get_expedition_duration_text,
    get_explore_config_summary,
    render_adventure_narrator_card,
    sanitize_narrator_text,
)
from services.combat import EnemyBattleV2View
from services.down import DownStruggleV2View
from services.dungeon import (
    DungeonAcceptView,
    DungeonChestView,
    DungeonRoomView,
    process_dungeon_room,
    spawn_dungeon_room_enemy,
    unlock_dungeon_room_choices,
)
from services.expedition import (
    ExpeditionDisasterView,
    ExpeditionRecruitView,
    _finish,
    _show_stage,
    _stop_expedition_views,
    advance_expedition,
    format_damage,
    format_expedition_roster,
    get_stages,
)
from services.npc_dialogue import DIALOGUE_H, DIALOGUE_W
from services.ui_v2 import NARRATOR_CARD_FILENAME, HybridNarratorView
from tests.conftest import FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

_V2_FLAG = 1 << 15
_BANNED_TOKENS = (
    "SYS.LOG",
    "REG.00-149",
    "SYS.VESSEL",
    "[DATA]",
    "SYNCHRONIZED-[MEMORY]",
    "FLOW ANCHOR",
    "WORLD CLOCK SYNCHRONIZED TO CET",
)
_BANNED_EMOJIS = (
    "⚔️", "🛡️", "❤️", "💀", "⚡", "🐾", "🏃", "💨", "🚨", "✨", "💚", "🎯",
    "🗺️", "🧭", "🚩", "🎁", "🔓", "🚪", "🏰", "🦇", "🌲", "☀️", "🌙", "🛎️", "👤", "⏳", "📡",
)


def _extract_payload(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = NARRATOR_CARD_FILENAME) -> dict:
    if file_bytes is not None:
        mp = handle_message_parameters(view=view, file=discord.File(io.BytesIO(file_bytes), filename=filename))
        assert mp.multipart
        return json.loads(mp.multipart[0]["value"])
    mp = handle_message_parameters(view=view)
    assert mp.payload is not None
    return mp.payload


def _collect_text(view: discord.ui.LayoutView) -> str:
    chunks: list[str] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            chunks.append(item.content)
        elif isinstance(item, discord.ui.Button) and item.label:
            chunks.append(item.label)
    return "\n".join(chunks)


def _assert_v2_section0(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None) -> str:
    assert isinstance(view, discord.ui.LayoutView)
    payload = _extract_payload(view, file_bytes=file_bytes)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    text = _collect_text(view)
    for tok in _BANNED_TOKENS:
        assert tok not in text, f"Forbidden token {tok!r} in {text!r}"
    for em in _BANNED_EMOJIS:
        assert em not in text, f"Forbidden emoji {em!r} in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"
    return text


def _http_error(status: int, code: int = 50035, message: str = "Cannot convert V1 embed to V2") -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="Error"), {"code": code, "message": message})


# ==============================================================================
# 1. LAYERING, SANITIZER & REAL PILLOW RENDER / FALLBACK
# ==============================================================================


def test_adventure_ui_layering_and_no_local_lru_cache():
    src = Path(core.paths.BASE_DIR, "services", "adventure_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_roots = {"cogs", "functools"}
    forbidden_mods = {"services.combat", "services.exploration", "services.dungeon", "services.expedition", "services.down"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod.split(".")[0] not in forbidden_roots, f"Forbidden import from {mod}"
            assert mod not in forbidden_mods, f"Forbidden import from {mod}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots
                assert alias.name not in forbidden_mods


def test_sanitize_narrator_text_strips_discord_markup_and_caps_all_catalog_entries():
    dirty = (
        "> **Alert!** <@123456> <@!999> <#888> @everyone @here "
        "Ends <t:1700000000:R> (`<t:1700000000:T>`) 🚩🌲 "
        + "A very long narrative sentence continues deep into the ancient sunken temple corridor without stopping. " * 3
    )
    cleaned = sanitize_narrator_text(dirty)
    assert len(cleaned) <= NARRATOR_MAX_CHARS
    for forbidden in ("<t:", "<@", "<#", "@everyone", "@here", "`", "**", "🚩", "🌲"):
        assert forbidden not in cleaned

    # Every room description in dungeons.json & every stage/intro in expeditions.json fits <= 180 chars
    for dungeon in load_json(DUNGEONS_FILE).values():
        for rooms in dungeon.get("floors", {}).values():
            for room in rooms.values():
                out = sanitize_narrator_text(room.get("description", ""))
                assert 0 < len(out) <= NARRATOR_MAX_CHARS
    for exp in load_json(EXPEDITIONS_FILE).values():
        assert 0 < len(sanitize_narrator_text(exp.get("intro_narrative", ""))) <= NARRATOR_MAX_CHARS
        for stage in exp.get("stages", []):
            assert 0 < len(sanitize_narrator_text(stage.get("description", ""))) <= NARRATOR_MAX_CHARS


async def test_render_adventure_narrator_card_webp_dimensions_and_fallback(monkeypatch):
    card_bytes = await render_adventure_narrator_card(
        "The squad moves beyond the perimeter of FOREST. <t:1700000000:R> <@42>",
        highlight_terms=("FOREST",),
    )
    assert card_bytes is not None
    with Image.open(io.BytesIO(card_bytes)) as img:
        assert img.format == "WEBP"
        assert img.size == (DIALOGUE_W, DIALOGUE_H)

    def _boom(*args, **kwargs):
        raise RuntimeError("pillow failure")

    monkeypatch.setattr(ui_v2, "render_npc_dialogue_card", _boom)
    assert await render_adventure_narrator_card("Test fallback narrative.") is None

    fb_view, fb_bytes = await build_explore_thread_active_v2("forest", ["1"], int(time.time()) + 300)
    assert fb_bytes is None
    fb_text = _assert_v2_section0(fb_view)
    assert "<@1>" in fb_text and "<t:" in fb_text
    assert not any(isinstance(i, discord.ui.MediaGallery) for i in fb_view.walk_children())


# ==============================================================================
# 2. DYNAMIC CONFIG & SECTION 0 COMPLIANCE
# ==============================================================================


def test_dynamic_config_replaces_hardcoded_durations_and_chances(monkeypatch):
    custom_cfg = {
        "explore_duration_sec": 5400,
        "explore_dungeon_chance_day": 0.15,
        "explore_dungeon_chance_night": 0.72,
        "expedition_duration_sec": 10800,
        "expedition_unlock_hours": 24,
    }
    monkeypatch.setattr(adventure_ui, "get_config", lambda: custom_cfg)

    dur, day_pct, night_pct = get_explore_config_summary()
    assert (dur, day_pct, night_pct) == ("1h 30m", 15, 72)
    assert get_expedition_duration_text() == "3h"

    solo_narr, solo_det, solo_fb = build_explore_solo_copy("forest")
    assert len(solo_narr) <= NARRATOR_MAX_CHARS
    assert "`1h 30m`" in solo_det and "`15%`" in solo_det and "`72%`" in solo_det
    assert "2 hours" not in solo_det.lower() and "30%" not in solo_det and "50%" not in solo_det
    _assert_v2_section0(HybridNarratorView(fallback_text=solo_fb, details_text=solo_det))

    _, party_det, party_fb = build_explore_party_copy("forest", "Hero", ["Hero", "Ally"], pings="<@2>")
    assert "`1h 30m`" in party_det and "`15%`" in party_det and "`72%`" in party_det and "<@2>" in party_det
    _assert_v2_section0(HybridNarratorView(fallback_text=party_fb, details_text=party_det))

    started_det = build_explore_started_details("forest", mode="SOLO", burned=True)
    assert "`1h 30m`" in started_det and "Burning..." in started_det

    _, disc_det, disc_fb = build_dungeon_discovery_copy("forest", ["1", "2"], 23, True, 0.72, time.time() + 600)
    assert "`72%`" in disc_det and "<@1>" in disc_det and "<@2>" in disc_det and "<t:" in disc_det
    _assert_v2_section0(HybridNarratorView(fallback_text=disc_fb, details_text=disc_det))

    _, exp_det, exp_fb = build_expedition_recruit_copy("Lead", FOREST_ID, time.time() + 600, "- **[SOLO]** **Lead**", 1)
    assert "`3h`" in exp_det and "@everyone" in exp_det and "6 Hours" not in exp_det
    _assert_v2_section0(HybridNarratorView(fallback_text=exp_fb, details_text=exp_det))


async def test_dungeon_and_expedition_copy_section0_and_clean_floats(make_player):
    await make_player("1", nickname="Aria", hp_max=100.0, hp_current=80.0)
    await make_player("2", nickname="Tank", party_id="p1", hp_max=120.0, hp_current=0.0, status="DOWN")
    roster = await format_expedition_roster(["1", "2"])
    assert "[ALIVE]" in roster and "[DOWN]" in roster
    assert "80/100 [HP]" in roster and "0/120 [HP]" in roster
    assert "80.0" not in roster and "100.0" not in roster
    assert not re.search(r"\[[^\]]*:[^\]]*\]", roster)

    from models.player import Player
    p1 = await Player.create("1")
    dmg_line = format_damage(p1, 12.0)
    assert "-12 [HP]" in dmg_line and "12.0" not in dmg_line

    # Dungeon room, cleared, chest loot copy
    room_data = {"room_name": "Hall", "room_type": "exit", "description": "A quiet stairway ascends."}
    narr, det, fb, _ = build_dungeon_room_copy("forest", 1, room_data, 4, reward_lines=["- **Aria**: +15 [EXP], +25 [ESSENCE]"])
    assert len(narr) <= NARRATOR_MAX_CHARS
    _assert_v2_section0(HybridNarratorView(fallback_text=fb, details_text=det))

    _, clr_det, clr_fb = build_dungeon_room_cleared_copy("Hall")
    _assert_v2_section0(HybridNarratorView(fallback_text=clr_fb, details_text=clr_det))

    _, ch_det, ch_fb = build_dungeon_chest_loot_copy(["- **Aria**: +10 [ESSENCE]"])
    _assert_v2_section0(HybridNarratorView(fallback_text=ch_fb, details_text=ch_det))

    # Expedition intro, stage, finish views
    intro_v, intro_b = await build_expedition_intro_v2("Grand March", "Beyond the forest edge.", int(time.time()) + 3600, 6, 2, roster, "<@1> <@2>")
    intro_txt = _assert_v2_section0(intro_v, file_bytes=intro_b)
    assert "<t:" in intro_txt and "<@1>" in intro_txt

    stage = get_stages()[1]
    _, st_det, st_fb, _ = build_expedition_stage_copy(2, 6, stage, time.time() + 600, roster, "<@1>")
    st_txt = _assert_v2_section0(HybridNarratorView(fallback_text=st_fb, details_text=st_det))
    assert "[STAGE 2/6]" in st_txt and "<t:" in st_txt

    vic_v, vic_b = await build_expedition_finish_v2(["Aria"], cave_channel_id="777", pings="<@1>")
    assert "CAVE DISCOVERED" in _assert_v2_section0(vic_v, file_bytes=vic_b)

    def_v, def_b = await build_expedition_finish_v2([], pings="<@1>")
    assert "FAILED" in _assert_v2_section0(def_v, file_bytes=def_b)


# ==============================================================================
# 3. PERSISTENT CUSTOM_IDS, VIEWSTORE & COMPATIBILITY
# ==============================================================================


def test_all_seven_persistent_custom_ids_and_viewstore():
    tid, gid = "555", "999"
    choices = [{"label": "North", "next_room": "ROOM_N"}, {"label": "South", "next_room": "ROOM_S"}]
    stage = {"choices": [{"id": "shield", "label": "Shield Wall"}, {"id": "run", "label": "Run"}]}

    accept = DungeonAcceptView(tid, "forest")
    chest = DungeonChestView(tid)
    room = DungeonRoomView(tid, choices)
    recruit = ExpeditionRecruitView(gid, 3)
    disaster = ExpeditionDisasterView(gid, 2, stage)

    views = [accept, chest, room, recruit, disaster]
    for v in views:
        assert isinstance(v, discord.ui.LayoutView)
        assert v.is_persistent() is True
        _assert_v2_section0(v)

    store = ViewStore(SimpleNamespace(connection=None))
    for v in views:
        store.add_view(v)

    registered_ids = {cid for (_, cid) in store._views.get(None, {})}
    expected_ids = {
        f"daccept:enter:{tid}",
        f"daccept:ignore:{tid}",
        f"dchest:{tid}",
        f"dchoice:{tid}:ROOM_N",
        f"dchoice:{tid}:ROOM_S",
        f"exp:join:{gid}",
        f"exp:launch:{gid}",
        f"exp:react:{gid}:2:shield",
        f"exp:react:{gid}:2:run",
    }
    assert expected_ids <= registered_ids

    # .children exposes the ActionRow buttons directly (compatibility for test_exploits.py & test_expedition.py)
    assert len(room.children) == 2 and all(isinstance(b, discord.ui.Button) for b in room.children)
    assert len(disaster.children) == 2 and all(isinstance(b, discord.ui.Button) for b in disaster.children)
    assert hasattr(recruit, "btn_join_exp") and hasattr(recruit, "btn_start_now")

    # Explore lobby attributes preserved
    solo = ExploreSoloView("1")
    party = ExplorePartyView("1", "Lead", "p1")
    assert hasattr(solo, "btn_accept") and hasattr(solo, "btn_cancel")
    assert hasattr(party, "btn_join") and hasattr(party, "btn_accept") and hasattr(party, "btn_cancel")


# ==============================================================================
# 4. /expedition @everyone, ENEMY SPAWN V2, DISASTER KO & V1->V2 RECOVERY
# ==============================================================================


async def test_expedition_slash_preserves_everyone_and_dynamic_unlock(make_player, make_cog, interaction, monkeypatch):
    await make_player("1", nickname="Leader")
    bot = FakeBot()
    cog = make_cog(Expedition, bot)

    monkeypatch.setattr(exp_cog_mod, "get_config", lambda: {
        "expedition_unlock_hours": 12,
        "expedition_join_window_sec": 300,
        "expedition_duration_sec": 7200,
    })

    i = interaction("1")
    i.guild.categories = []
    i.guild.text_channels = [SimpleNamespace(id=int(FOREST_ID), name="forest")]

    async def _orig():
        return FakeMessage(77, None)

    i.original_response = _orig
    await cog.expedition_slash.callback(cog, i)

    sent = next(m for m in i.sent if m.view is not None)
    assert sent.embed is None and sent.content is None
    assert sent.allowed_mentions.everyone is True
    assert isinstance(sent.view, ExpeditionRecruitView)
    txt = _assert_v2_section0(sent.view)
    assert "@everyone" in txt and "`2h`" in txt


async def test_dungeon_and_expedition_enemy_spawns_use_send_enemy_battle_card(make_player, make_enemy):
    enemy_name = next(iter(load_json(ENEMIES_FILE)))
    bot = FakeBot()
    guild = SimpleNamespace(id=int(GUILD_ID))
    thread = FakeChannel("888", guild=guild)
    inst = DungeonInstance("888")
    inst.start_dungeon("forest", "ROOM_NARROW_PATH", GUILD_ID, ["1"], time.time() + 600)

    ok_guard = await spawn_dungeon_room_enemy(bot, thread, inst, enemy_name, is_miniboss=False)
    assert ok_guard is True
    guard_msg = thread.sent[-1]
    assert guard_msg.embed is None and guard_msg.content is None
    assert isinstance(guard_msg.view, EnemyBattleV2View)
    assert "[GUARDIAN]" in _collect_text(guard_msg.view)

    ok_mb = await spawn_dungeon_room_enemy(bot, thread, inst, enemy_name, is_miniboss=True)
    assert ok_mb is True
    mb_msg = thread.sent[-1]
    assert isinstance(mb_msg.view, EnemyBattleV2View)
    assert "[MINI-BOSS]" in _collect_text(mb_msg.view)

    # Expedition stage enemy spawn
    await make_player("1")
    e = await make_enemy("exp_e1", nickname=enemy_name, hp_max=50.0, hp_current=50.0, atk=10.0, defense=2.0)
    exp = {
        "guild_id": GUILD_ID,
        "channel_id": FOREST_ID,
        "current_stage": 1,
        "stage_end": time.time() + 600,
        "end_time": time.time() + 3600,
        "participants": ["1"],
        "stage_data": {"enemy_id": e.instance_id, "responded": [], "shown": ["intro", "stage"]},
    }
    ch = FakeChannel(FOREST_ID)
    await _show_stage(bot, exp, ch)
    exp_enemy_msg = ch.sent[-1]
    assert exp_enemy_msg.embed is None and exp_enemy_msg.content is None
    assert isinstance(exp_enemy_msg.view, EnemyBattleV2View)
    assert "[EXPEDITION]" in _collect_text(exp_enemy_msg.view)
    assert (await Enemy.create(e.instance_id)).spawn_message_id == str(exp_enemy_msg.id if hasattr(exp_enemy_msg, "id") else 9001)


async def test_expedition_disaster_ko_sends_down_struggle_v2_prompt(make_player, interaction, sql):
    await make_player("1", hp_max=10.0, hp_current=10.0)
    now = time.time()
    sql(
        "INSERT INTO expedition_instances (guild_id, channel_id, status, current_stage, stage_end, end_time, participants, stage_data) "
        "VALUES (?, ?, 'ACTIVE', 2, ?, ?, '[\"1\"]', ?)",
        (GUILD_ID, FOREST_ID, now + 600, now + 1200, json.dumps({"responded": [], "shown": ["intro", "stage"]})),
    )
    stage = {"choices": [{"id": "hit", "label": "Take Hit", "damage_min": 50, "damage_max": 50, "result_text": "Braced."}]}
    dv = ExpeditionDisasterView(GUILD_ID, 2, stage)
    i = interaction("1", client=FakeBot())
    await dv.children[0].callback(i)

    down_msgs = [m for m in i.sent if isinstance(m.view, DownStruggleV2View)]
    assert len(down_msgs) == 1
    assert down_msgs[0].ephemeral is True
    assert down_msgs[0].embed is None and down_msgs[0].content is None
    cids = {b.custom_id for b in down_msgs[0].view.walk_children() if isinstance(b, discord.ui.Button)}
    assert cids == {"down:struggle:1", "down:giveup:1"}


async def test_explore_slash_v2_and_trail_loot_and_wip_room(make_player, make_cog, interaction, monkeypatch):
    await make_player("1", nickname="Scout")
    monkeypatch.setattr(explore_cog_mod, "get_config", lambda: {
        "explore_cooldown_sec": 3600,
        "explore_duration_sec": 5400,
        "explore_dungeon_chance_day": 0.25,
        "explore_dungeon_chance_night": 0.65,
    })
    cog = make_cog(Exploration)
    i = interaction("1")

    seen_deferred: list[bool] = []
    orig_render = explore_cog_mod.render_adventure_narrator_card

    async def _check_deferred(*args, **kwargs):
        seen_deferred.append(i.response.is_done())
        assert kwargs.get("max_seconds") == 8.0
        return await orig_render(*args, **kwargs)

    monkeypatch.setattr(explore_cog_mod, "render_adventure_narrator_card", _check_deferred)
    await cog.explore_slash.callback(cog, i)
    assert seen_deferred == [True]
    sent_msg = i.sent[-1]
    assert sent_msg.kind == "followup"
    assert sent_msg.embed is None and sent_msg.content is None
    assert isinstance(sent_msg.view, ExploreSoloView)
    txt = _assert_v2_section0(sent_msg.view)
    assert "`1h 30m`" in txt and "`25%`" in txt and "`65%`" in txt

    # Trail loot V2 view
    tl_v, tl_b = await build_explore_trail_loot_v2("forest", ["1"], 14, False, 0.25, time.time() + 600, ["- **Scout**: +8 [ESSENCE]"])
    tl_txt = _assert_v2_section0(tl_v, file_bytes=tl_b)
    assert "`25%`" in tl_txt and "+8 [ESSENCE]" in tl_txt

    # Uncharted Dungeon room returns clean TacticalPanelView
    ch = FakeChannel("999")
    inst = DungeonInstance("999")
    inst.start_dungeon("forest", "ROOM_MISSING_KEY", GUILD_ID, ["1"], time.time() + 600)
    await process_dungeon_room(FakeBot(ch), ch, ["1"], inst)
    assert ch.sent[0].embed is None
    assert "[END OF TRAIL]" in _assert_v2_section0(ch.sent[0].view)


async def test_edit_adventure_interaction_recovers_from_legacy_v1_400_and_strips_media(interaction):
    ch = FakeChannel("700")
    i = interaction("1")
    i.channel = ch
    i.message = FakeMessage(55, ch)
    i.message.deleted = False

    async def _delete():
        i.message.deleted = True

    i.message.delete = _delete

    async def _fail_edit_message(**kwargs):
        raise _http_error(400)

    i.response.edit_message = _fail_edit_message
    i.message.edit = _fail_edit_message
    view = ExploreSoloView("1", zone_name="forest", filename=NARRATOR_CARD_FILENAME, details_text="## [EXPLORATION] FOREST")
    assert any(isinstance(c, discord.ui.MediaGallery) for c in view.walk_children())

    await edit_adventure_interaction(i, view)
    assert len(ch.sent) == 1
    assert ch.sent[0].view is view
    assert i.message.deleted is True
    # MediaGallery and its attachment:// reference must be stripped before attachment-less fallback send
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in view.walk_children())
    payload = _extract_payload(view)
    assert "attachment://" not in json.dumps(payload)


def test_restored_persistent_views_have_no_narrator_placeholder():
    tid, gid = "321", "654"
    choices = [{"label": "Next", "next_room": "ROOM_NEXT"}]
    stage = {"choices": [{"id": "go", "label": "Go"}]}

    for view in (
        DungeonAcceptView(tid, "forest"),
        DungeonChestView(tid),
        DungeonRoomView(tid, choices),
        ExpeditionRecruitView(gid, 2),
        ExpeditionDisasterView(gid, 2, stage),
    ):
        text = _collect_text(view)
        assert "[NARRATOR]" not in text
        assert not any(isinstance(c, discord.ui.MediaGallery) for c in view.container.children)
        assert not any(isinstance(c, discord.ui.Separator) for c in view.container.children)
    _stop_expedition_views(gid)


async def test_no_live_add_view_and_viewstore_cleanup_on_stop_and_advance(make_player, make_enemy, sql, monkeypatch):
    import services.exploration as exploration_mod

    add_calls: list = []

    class _TrackingBot(FakeBot):
        def add_view(self, view):
            add_calls.append(view)

    await make_player("1", nickname="Hero", hp_max=500.0, hp_current=500.0)
    tid = "777"
    ch = FakeChannel(tid, guild=SimpleNamespace(id=int(GUILD_ID)))
    bot = _TrackingBot(ch)

    # 1) exploration dungeon discovery
    now = time.time()
    sql(
        "INSERT INTO active_explorations (thread_id, guild_id, channel_id, zone, participants_json, started_at, event_time, expire_time, event_triggered) "
        "VALUES (?, ?, ?, 'forest', '[\"1\"]', ?, ?, ?, 0)",
        (tid, GUILD_ID, FOREST_ID, now - 10, now - 1, now + 600),
    )
    monkeypatch.setattr(exploration_mod.random, "random", lambda: 0.0)
    monkeypatch.setattr(exploration_mod.asyncio, "sleep", lambda _: __import__("asyncio").sleep(0))
    await exploration_mod._run_exploration_lifecycle(bot, tid, "forest", None, ["1"], now - 1, now + 1, False)

    # 2) dungeon safe, chest, unlock_dungeon_room_choices
    inst = DungeonInstance(tid)
    inst.start_dungeon("forest", "ENTRANCE", GUILD_ID, ["1"], now + 600)
    await inst.save()
    await process_dungeon_room(bot, ch, ["1"], inst)

    inst.current_room_name = "ROOM_ROOT_VAULT"
    await inst.save()
    await process_dungeon_room(bot, ch, ["1"], inst)

    inst.current_room_name = "ROOM_NARROW_PATH"
    inst.room_cleared = 1
    await inst.save()
    await unlock_dungeon_room_choices(bot, inst)

    # 3) expedition disaster stage
    sql(
        "INSERT INTO expedition_instances (guild_id, channel_id, status, current_stage, stage_end, end_time, participants, stage_data) "
        "VALUES (?, ?, 'ACTIVE', 2, ?, ?, '[\"1\"]', ?)",
        (GUILD_ID, FOREST_ID, now - 1, now + 600, json.dumps({"responded": [], "shown": ["intro"]})),
    )
    forest = FakeChannel(FOREST_ID)
    bot.channels[int(FOREST_ID)] = forest
    stage_exp = {
        "guild_id": GUILD_ID,
        "channel_id": FOREST_ID,
        "current_stage": 2,
        "stage_end": now - 1,
        "end_time": now + 600,
        "participants": ["1"],
        "stage_data": {"responded": [], "shown": ["intro"]},
    }
    await _show_stage(bot, stage_exp, forest)
    assert add_calls == []

    # Verify ViewStore removal when WeakSet stops expired expedition view on advance_expedition
    store = ViewStore(SimpleNamespace(connection=None))
    disaster_view = forest.sent[-1].view
    assert isinstance(disaster_view, ExpeditionDisasterView)
    store.add_view(disaster_view, message_id=55555)
    assert 55555 in store._views

    # Force legacy V1 HTTP 400 on old message edit -> verify delete_legacy_on_replace=True
    legacy_msg = FakeMessage(55555, forest)
    legacy_deleted = []

    async def _fail_edit(**kwargs):
        raise _http_error(400)

    async def _mark_del():
        legacy_deleted.append(True)

    legacy_msg.edit = _fail_edit
    legacy_msg.delete = _mark_del

    async def _fetch(mid):
        return legacy_msg

    forest.fetch_message = _fetch
    sql(
        "UPDATE expedition_instances SET stage_data = ? WHERE guild_id = ?",
        (json.dumps({"channel_id": FOREST_ID, "message_id": 55555, "responded": [], "shown": ["intro", "stage"]}), GUILD_ID),
    )
    await advance_expedition(bot, GUILD_ID)
    assert 55555 not in store._views
    assert disaster_view.is_finished() is True
    assert legacy_deleted == [True]
    _stop_expedition_views(GUILD_ID)


async def test_dungeon_chest_defers_before_lock_and_recovers_legacy_v1_400(make_player, interaction, monkeypatch):
    await make_player("1", nickname="Opener")
    tid = "888"
    ch = FakeChannel(tid)
    inst = DungeonInstance(tid)
    inst.start_dungeon("forest", "ROOM_ROOT_VAULT", GUILD_ID, ["1"], time.time() + 600)
    await inst.save()

    view = DungeonChestView(tid, filename=NARRATOR_CARD_FILENAME, details_text="## [DUNGEON] CHEST")
    store = ViewStore(SimpleNamespace(connection=None))
    store.add_view(view, message_id=12345)

    i = interaction("1", channel_id=tid, client=FakeBot(ch))
    i.channel = ch
    msg = FakeMessage(12345, ch)
    deleted = []

    async def _fail_edit(**kwargs):
        raise _http_error(400)

    async def _del():
        deleted.append(True)

    msg.edit = _fail_edit
    msg.delete = _del
    i.message = msg

    await view.btn_open_chest(i)
    assert i.sent[0].kind == "defer"
    assert view.is_finished() is True
    assert 12345 not in store._views
    assert deleted == [True]
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in view.walk_children())
    assert "attachment://" not in json.dumps(_extract_payload(view))
    # Chest replacement message + loot message posted cleanly
    assert len(ch.sent) == 2


async def test_expedition_finish_renders_once_and_hub_matches_fallback(make_player, monkeypatch):
    forest = FakeChannel(FOREST_ID)
    hub = FakeChannel("9999")
    bot = FakeBot(forest, hub)
    from tests.conftest import HUB_ID
    hub.id = int(HUB_ID)
    bot.channels[int(HUB_ID)] = hub

    calls = 0

    async def _fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        return None if calls == 1 else b"should-not-happen"

    monkeypatch.setattr(adventure_ui, "render_adventure_narrator_card", _fail_once)
    exp = {
        "guild_id": GUILD_ID,
        "channel_id": FOREST_ID,
        "participants": ["1"],
        "stage_data": {"survivors": ["Hero"]},
    }
    await _finish(bot, exp, forest)
    assert calls == 1
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in forest.sent[-1].view.walk_children())
    assert not any(isinstance(c, discord.ui.MediaGallery) for c in hub.sent[-1].view.walk_children())
