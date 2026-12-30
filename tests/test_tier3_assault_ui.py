"""Tests for Tier 3.3 /assault V2 (TacticalPanelView) and Pillow Damage Chart (1200x675 .webp)."""
import ast
import io
import json
import re
import time
from pathlib import Path

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import core.paths
import core.ui_render as ui_render
import services.assault as assault_svc
import services.assault_ui as assault_ui
import services.ui_v2 as ui_v2
from cogs.assault import AssaultCog, AssaultLobbyView
from core.config import load_json
from core.paths import ASSAULTS_FILE
from core.ui_render import (
    COL_ATK_RED,
    COL_EMERALD,
    COL_ESSENCE_TEAL,
    SECONDARY_PLATE_CACHE_MAX,
    clear_plate_cache,
)
from models.player import Player
from services.assault import finish_assault, start_assault_phase_2
from services.assault_ui import (
    ASSAULT_CHART_FILENAME,
    ASSAULT_CHART_H,
    ASSAULT_CHART_W,
    COL_MVP_GOLD,
    build_assault_cancelled_view,
    build_assault_chart_fallback_text,
    build_assault_defeat_view,
    build_assault_lobby_view,
    build_assault_phase1_intro_view,
    build_assault_phase2_intro_view,
    build_assault_victory_view,
    render_assault_damage_chart,
)
from services.combat import EnemyBattleV2View
from services.down import DownStruggleV2View
from services.ui_v2 import SingleCardView, TacticalPanelView
from tests.conftest import FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

_V2_FLAG = 1 << 15
_ZONE, _LAIRS = next(iter(load_json(ASSAULTS_FILE).items()))
_LAIR_ID = next(iter(_LAIRS))
_LAIR_CFG = _LAIRS[_LAIR_ID]
_BANNED_EMOJIS = ("⚔️", "🛡️", "❤️", "💀", "⚡", "🐾", "🏆", "💎", "🎯", "🔥", "🚨", "⌛", "📊", "👥", "⏱️", "⚠️", "🟢", "🟡", "🔴", "✖️", "🚫")
_BANNED_TOKENS = ("SYS.LOG", "REG.00-149", "SYS.VESSEL", "[DATA]", "SYNCHRONIZED-[MEMORY]")
_ASCII_BOX_CHARS = ("╔", "╗", "╚", "╝", "═", "║")


class _RecordingBot(FakeBot):
    def __init__(self, *channels: FakeChannel):
        super().__init__(*channels)
        self.registered_views: list = []

    def add_view(self, view):
        self.registered_views.append(view)


def _extract_payload(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = ASSAULT_CHART_FILENAME) -> dict:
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


def _assert_section0_clean(text: str) -> None:
    for em in _BANNED_EMOJIS:
        assert em not in text, f"Forbidden emoji {em!r} in {text!r}"
    for tok in _BANNED_TOKENS:
        assert tok not in text, f"Forbidden token {tok!r} in {text!r}"
    for box_ch in _ASCII_BOX_CHARS:
        assert box_ch not in text, f"Forbidden ASCII box char {box_ch!r} in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"


def _assert_v2_clean(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = ASSAULT_CHART_FILENAME) -> str:
    assert isinstance(view, discord.ui.LayoutView)
    payload = _extract_payload(view, file_bytes=file_bytes, filename=filename)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    text = _collect_text(view)
    _assert_section0_clean(text)
    return text


def _count_close_pixels(img: Image.Image, target_rgba: tuple[int, int, int, int], tol: int = 24) -> int:
    rgb = img.convert("RGB")
    tr, tg, tb = target_rgba[:3]
    count = 0
    for r, g, b in rgb.get_flattened_data():
        if abs(r - tr) <= tol and abs(g - tg) <= tol and abs(b - tb) <= tol:
            count += 1
    return count


def _sample_chart_data(member_count: int, *, drops: list[str] | None = None) -> dict:
    total = float(member_count * 100)
    pool_ess = 20 if member_count == 1 else 45
    members = []
    for idx in range(member_count):
        share = (100.0 / member_count) if member_count == 1 else round((member_count - idx) * (100.0 / sum(range(1, member_count + 1))), 1)
        dmg = round(total * share / 100.0, 1)
        nick = ("A" * 24) if idx == 0 and member_count == 5 else f"Raider{idx + 1}"
        members.append(
            {
                "rank": idx + 1,
                "user_id": str(idx + 1),
                "nickname": nick,
                "class_name": "WARRIOR",
                "damage": dmg,
                "share_pct": share,
                "essence": max(1, int(round(pool_ess * share / 100.0))),
                "exp": round(12.0 * share / 100.0, 1),
                "is_mvp": idx == 0,
            }
        )
    return {
        "lair_name": _LAIR_CFG["name"],
        "zone": _ZONE,
        "mode": "SOLO" if member_count == 1 else "PARTY",
        "duration_sec": 252,
        "essence_pool": pool_ess,
        "exp_pool": 12.0,
        "total_damage": total,
        "members": members,
        "last_hitter": members[0]["nickname"],
        "boss_drops": drops if drops is not None else ["[ALPHA_WOLF_FANG]", "2x [WOLF_CLAW]"],
    }


@pytest.fixture(autouse=True)
def _clean_plate_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# 1. LAYERING & SHARED PLATE CACHE
# ==============================================================================


def test_assault_ui_layering_no_local_lru_and_shared_plate():
    src = Path(core.paths.BASE_DIR, "services", "assault_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            if root in {"cogs", "functools"} or mod in {"services.assault", "services.combat"}:
                bad_imports.append(f"{node.lineno}: from {mod}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in {"cogs", "functools"} or alias.name in {"services.assault", "services.combat"}:
                    bad_imports.append(f"{node.lineno}: import {alias.name}")
    assert bad_imports == []

    lru_refs = [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == "lru_cache")
        or (isinstance(node, ast.Attribute) and node.attr == "lru_cache")
    ]
    assert lru_refs == []

    used_names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    for required in ("get_cached_plate", "draw_skew_bar", "clean_item_name", "fmt_num"):
        assert required in used_names

    render_assault_damage_chart(_sample_chart_data(1))
    assert len(ui_render._PLATE_CACHE) == 1
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX
    snap = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}

    render_assault_damage_chart(_sample_chart_data(5, drops=[]))
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snap


# ==============================================================================
# 2. PILLOW DAMAGE CHART (1 & 5 PLAYERS) + EDGE CASES
# ==============================================================================


def test_render_assault_damage_chart_1_and_5_players():
    raw_1 = render_assault_damage_chart(_sample_chart_data(1))
    with Image.open(io.BytesIO(raw_1)) as img1:
        assert (img1.format, img1.size) == ("WEBP", (ASSAULT_CHART_W, ASSAULT_CHART_H))
        assert _count_close_pixels(img1, COL_EMERALD) > 150
        assert _count_close_pixels(img1, COL_ESSENCE_TEAL) > 100
        assert _count_close_pixels(img1, COL_MVP_GOLD) > 300

    raw_5 = render_assault_damage_chart(_sample_chart_data(5, drops=[]))
    assert raw_5 != raw_1
    with Image.open(io.BytesIO(raw_5)) as img5:
        assert (img5.format, img5.size) == ("WEBP", (ASSAULT_CHART_W, ASSAULT_CHART_H))
        assert _count_close_pixels(img5, COL_MVP_GOLD) > 300
        assert _count_close_pixels(img5, COL_ATK_RED) > 500

    # Clean fallback text (zero ASCII box borders, cleaned drop names, no .0)
    fb_text = build_assault_chart_fallback_text(_sample_chart_data(5))
    _assert_section0_clean(fb_text)
    assert "[ASSAULT CLEARED]" in fb_text
    assert "[MVP]" in fb_text
    assert "ALPHA WOLF FANG" in fb_text
    assert "2x WOLF CLAW" in fb_text
    assert "12.0" not in fb_text


# ==============================================================================
# 3. VICTORY V2 SingleCardView & FALLBACK ON PILLOW FAILURE
# ==============================================================================


async def test_finish_assault_victory_sends_chart_webp_and_clean_v2_fallback(make_player, sql, monkeypatch):
    for uid in ("1", "2"):
        await make_player(uid, nickname=f"Hero{uid}", class_name="WARRIOR", active_assault_thread_id="750")
    sql(
        """INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, damage_map_json, boss_instance_id, started_at, expire_time)
           VALUES ('750', ?, ?, ?, 'PARTY', 2, '["1", "2"]', '{"1": 120, "2": 80}', 'assault_boss_750', ?, ?)""",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time() - 95, time.time() + 500),
    )
    thread = FakeChannel("750")
    await finish_assault(FakeBot(thread), "750", "VICTORY", last_hitter=await Player.create("1"))

    assert len(thread.sent) == 1
    msg = thread.sent[0]
    assert msg.embed is None and msg.content is None
    assert isinstance(msg.view, SingleCardView)
    assert msg.file.filename == ASSAULT_CHART_FILENAME
    raw_webp = msg.file.fp.read()
    with Image.open(io.BytesIO(raw_webp)) as im:
        assert (im.format, im.size) == ("WEBP", (ASSAULT_CHART_W, ASSAULT_CHART_H))
    _assert_v2_clean(msg.view, file_bytes=raw_webp, filename=ASSAULT_CHART_FILENAME)

    # Fallback when Pillow fails: rewards still paid, SingleCardView TextDisplay without ASCII boxes
    for uid in ("3", "4"):
        await make_player(uid, nickname=f"Fall{uid}", class_name="WARRIOR", active_assault_thread_id="751")
    sql(
        """INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, damage_map_json, boss_instance_id, started_at, expire_time)
           VALUES ('751', ?, ?, ?, 'PARTY', 2, '["3", "4"]', '{"3": 60, "4": 40}', 'assault_boss_751', ?, ?)""",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time() - 45, time.time() + 500),
    )
    monkeypatch.setattr(assault_svc, "render_assault_damage_chart", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("render boom")))
    thread_fb = FakeChannel("751")
    await finish_assault(FakeBot(thread_fb), "751", "VICTORY", last_hitter=await Player.create("3"))

    assert (await Player.create("3")).inventory["[ESSENCE]"] > 0
    assert (await Player.create("4")).inventory["[ESSENCE]"] > 0
    fb_msg = thread_fb.sent[0]
    assert fb_msg.embed is None and fb_msg.content is None
    assert not hasattr(fb_msg, "file")
    assert isinstance(fb_msg.view, SingleCardView)
    fb_text = _assert_v2_clean(fb_msg.view)
    assert "[ASSAULT CLEARED]" in fb_text and "[MVP]" in fb_text and "[ESSENCE]" in fb_text and "[LAST-HIT DROPS]" in fb_text

    # Helper wraps cleanly for both modes
    assert isinstance(build_assault_victory_view(_sample_chart_data(1), None, close_sec=45), SingleCardView)


# ==============================================================================
# 4. ZERO-PILLOW TacticalPanelView & DYNAMIC CONFIG TIMINGS
# ==============================================================================


async def test_tactical_views_use_dynamic_config_and_lobby_preserves_buttons(make_player, make_cog, interaction, monkeypatch):
    custom_cfg = {"assault_duration_sec": 180, "assault_cooldown_sec": 900}
    monkeypatch.setattr(assault_ui, "get_config", lambda: custom_cfg)

    members = [{"nickname": "Host", "class_name": "WARRIOR", "level": 5, "power": 80.0}]
    lobby_v = build_assault_lobby_view(zone=_ZONE, lair_id=_LAIR_ID, lair_cfg=_LAIR_CFG, members=members, cfg=custom_cfg)
    lobby_txt = _assert_v2_clean(lobby_v)
    assert "3m" in lobby_txt and "15m" in lobby_txt
    assert "10:00" not in lobby_txt and "40m" not in lobby_txt
    assert "[LVL] 5" in lobby_txt and "[LVL] 05" not in lobby_txt

    p1_txt = _assert_v2_clean(build_assault_phase1_intro_view(_LAIR_CFG, _LAIR_ID, ["1"], time.time() + 180, cfg=custom_cfg))
    assert "3m" in p1_txt and "10:00" not in p1_txt

    p2_txt = _assert_v2_clean(build_assault_phase2_intro_view(_LAIR_CFG, _LAIR_ID, "Alpha", "Guard", 2, 15, "Shield", 125))
    assert "2m 5s" in p2_txt

    cancel_txt = _assert_v2_clean(build_assault_cancelled_view(_LAIR_CFG["name"]))
    assert "[CANCELLED]" in cancel_txt

    to_txt = _assert_v2_clean(build_assault_defeat_view(_LAIR_CFG["name"], "TIMEOUT", 20, cfg=custom_cfg))
    assert "[TIMEOUT]" in to_txt and "3m" in to_txt and "10-minute" not in to_txt and "10:00" not in to_txt
    wipe_txt = _assert_v2_clean(build_assault_defeat_view(_LAIR_CFG["name"], "WIPE", 20, cfg=custom_cfg))
    assert "[WIPE]" in wipe_txt and "0 `[ESSENCE]`" in wipe_txt

    # /assault opens AssaultLobbyView directly (no defer), preserves buttons, cancels with self.stop()
    await make_player("1", party_id="p1")
    cog = make_cog(AssaultCog)
    inter = interaction("1", channel_id=FOREST_ID, channel_name=_ZONE)

    async def _orig():
        return FakeMessage(777, inter.channel)

    inter.original_response = _orig
    await cog.assault_slash.callback(cog, inter, _LAIR_ID)
    assert [m.kind for m in inter.sent] == ["send_message"]
    assert inter.sent[0].embed is None and inter.sent[0].content is None
    view = inter.sent[0].view
    assert isinstance(view, AssaultLobbyView) and isinstance(view, TacticalPanelView)
    assert hasattr(view, "btn_start") and hasattr(view, "btn_join_party") and hasattr(view, "btn_cancel")
    _assert_v2_clean(view)

    i_cancel = interaction("1", channel_id=FOREST_ID, channel_name=_ZONE)
    await view.btn_cancel.callback(i_cancel)
    assert view.is_finished() is True
    assert view.btn_start.disabled is True and view.btn_cancel.disabled is True
    assert "[CANCELLED]" in _assert_v2_clean(i_cancel.sent[0].view)


# ==============================================================================
# 5. ZERO PILLOW IN assault_monitor_loop, WAVE 4B SPAWNS & WAVE 3A KO
# ==============================================================================


async def test_monitor_loop_and_phase2_are_zero_pillow_and_spawn_v2_cards(make_player, make_enemy, sql, monkeypatch, make_cog):
    async def _forbid_pillow(*args, **kwargs):
        raise AssertionError("Pillow MUST NOT be called in assault_monitor_loop or Phase 2 spawns!")

    monkeypatch.setattr(ui_render, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(ui_v2, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(assault_svc, "run_render_job", _forbid_pillow)

    # 1) start_assault_phase_2 posts TacticalPanelView + EnemyBattleV2View with zero bot.add_view
    await make_player("1", active_assault_thread_id="760")
    sql(
        "INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, started_at, expire_time) VALUES ('760', ?, ?, ?, 'SOLO', 1, '[\"1\"]', ?, ?)",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time(), time.time() + 600),
    )
    th_p2 = FakeChannel("760")
    bot_p2 = _RecordingBot(th_p2)
    await start_assault_phase_2(bot_p2, "760")
    assert bot_p2.registered_views == []
    assert isinstance(th_p2.sent[0].view, TacticalPanelView)
    _assert_v2_clean(th_p2.sent[0].view)
    enemy_msgs = [m for m in th_p2.sent[1:]]
    assert len(enemy_msgs) >= 2
    for m in enemy_msgs:
        assert m.embed is None and m.content is None
        assert isinstance(m.view, EnemyBattleV2View)

    # 2) assault_monitor_loop: normal strike (non-KO), TIMEOUT, and WIPE -> ZERO Pillow
    await make_player("2", hp_max=100.0, hp_current=100.0, active_assault_thread_id="761")
    await make_enemy("assault_boss_761", nickname="Alpha", is_boss=2, atk=10.0, boss_next_attack=1.0, dungeon_thread_id="761")
    sql(
        "INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, boss_instance_id, started_at, expire_time) VALUES ('761', ?, ?, ?, 'SOLO', 2, '[\"2\"]', 'assault_boss_761', ?, ?)",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time() - 60, time.time() + 300),
    )
    await make_player("3", hp_max=100.0, hp_current=100.0, active_assault_thread_id="762")
    sql(
        "INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, started_at, expire_time) VALUES ('762', ?, ?, ?, 'SOLO', 1, '[\"3\"]', ?, ?)",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time() - 700, time.time() - 10),
    )
    await make_player("4", hp_max=100.0, hp_current=0.0, status="DOWN", active_assault_thread_id="763")
    sql(
        "INSERT INTO active_assaults (thread_id, guild_id, zone, lair_id, mode, phase, participants_json, started_at, expire_time) VALUES ('763', ?, ?, ?, 'SOLO', 1, '[\"4\"]', ?, ?)",
        (GUILD_ID, _ZONE, _LAIR_ID, time.time() - 30, time.time() + 300),
    )

    th1, th2, th3 = FakeChannel("761"), FakeChannel("762"), FakeChannel("763")
    cog = make_cog(AssaultCog, _RecordingBot(th1, th2, th3))
    await cog.assault_monitor_loop()

    assert (await Player.create("2")).hp_current == 90.0
    assert isinstance(th2.sent[0].view, TacticalPanelView)
    assert "[TIMEOUT]" in _assert_v2_clean(th2.sent[0].view)
    assert isinstance(th3.sent[0].view, TacticalPanelView)
    assert "[WIPE]" in _assert_v2_clean(th3.sent[0].view)


async def test_monitor_assault_ko_sends_down_struggle_v2_prompt(make_player, make_enemy, make_cog):
    await make_player("10", nickname="FallenHero", hp_max=100.0, hp_current=5.0, active_assault_thread_id="770")
    await make_enemy("assault_boss_770", nickname="Alpha Wolf", is_boss=2, atk=50.0, defense=0.0, boss_next_attack=1.0, dungeon_thread_id="770")
    th = FakeChannel("770")
    bot = _RecordingBot(th)
    cog = make_cog(AssaultCog, bot)

    row = {
        "thread_id": "770",
        "guild_id": GUILD_ID,
        "zone": _ZONE,
        "lair_id": _LAIR_ID,
        "mode": "SOLO",
        "phase": 2,
        "leader_id": "10",
        "participants_json": json.dumps(["10"]),
        "boss_instance_id": "assault_boss_770",
        "started_at": time.time() - 30,
        "expire_time": time.time() + 300,
    }
    await cog._monitor_assault(row, time.time())
    assert (await Player.create("10")).is_down
    assert bot.registered_views == []
    down_msgs = [m for m in th.sent if isinstance(m.view, DownStruggleV2View)]
    assert len(down_msgs) == 1
    assert down_msgs[0].embed is None and down_msgs[0].content is None
