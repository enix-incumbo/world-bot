"""Tests for Tier 3.4 Social UI: /leaderboard and /party Pillow cards (1200x675 .webp) & V2 views."""
import ast
import asyncio
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import cogs.party as party_cog
import cogs.world as world_cog
import core.paths
import core.ui_render as ui_render
import services.down as down_svc
import services.social_ui as social_ui
from cogs.party import Party, PartyInviteView, PartyNameModal
from cogs.world import WorldSystem
from core.locks import get_entity_lock
from core.ui_render import (
    COL_ASH,
    COL_CRIMSON,
    COL_EMERALD,
    SECONDARY_PLATE_CACHE_MAX,
    clear_plate_cache,
)
from models.player import Player
from services.social_ui import (
    LEADERBOARD_CARD_FILENAME,
    PARTY_CARD_FILENAME,
    SOCIAL_CARD_H,
    SOCIAL_CARD_W,
    build_leaderboard_fallback_text,
    build_party_fallback_text,
    collect_leaderboard_data,
    collect_party_data,
    render_leaderboard_card,
    render_party_card,
)
from services.ui_v2 import SingleCardView, TacticalPanelView
from tests.conftest import FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

_V2_FLAG = 1 << 15
_BANNED_EMOJIS = ("⚔️", "🛡️", "❤️", "💀", "⚡", "🐾", "🏆", "💎", "🎯", "🔥", "👑", "👤", "🎉", "📩", "🎊", "🗺️", "🌍", "👥", "🦇")
_BANNED_TOKENS = ("SYS.LOG", "REG.00-149", "SYS.VESSEL", "[DATA]", "WORLD REGISTRY", "FRAGMENTATION", "SUPREME", "COMMANDER")


def _extract_payload(
    view: discord.ui.LayoutView,
    *,
    file_bytes: bytes | None = None,
    filename: str = LEADERBOARD_CARD_FILENAME,
) -> dict:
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
    assert "buildings" not in text.lower(), f"Forbidden buildings reference in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"
    assert not re.search(r"\[LVL\]\s+0\d", text), f"Leading zero in level in {text!r}"


def _assert_v2_clean(
    view: discord.ui.LayoutView,
    *,
    file_bytes: bytes | None = None,
    filename: str = LEADERBOARD_CARD_FILENAME,
) -> str:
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


@pytest.fixture(autouse=True)
def _clean_plate_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# 1. LAYERING & SHARED SINGLE PLATE CACHE
# ==============================================================================


def test_social_ui_layering_no_local_lru_and_single_shared_plate():
    src = Path(core.paths.BASE_DIR, "services", "social_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.split(".")[0] in {"cogs", "functools"}:
                bad_imports.append(f"{node.lineno}: from {mod}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"cogs", "functools"}:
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
    for required in ("get_cached_plate", "fmt_num", "fit_text", "draw_skew_bar"):
        assert required in used_names

    lb_raw = render_leaderboard_card({"world_name": "Alpha", "players": [], "worlds": []})
    assert len(ui_render._PLATE_CACHE) == 1
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX
    snap = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}

    pt_raw = render_party_card({"party_name": "Vanguard", "members": []})
    assert len(ui_render._PLATE_CACHE) == 1
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snap

    for raw in (lb_raw, pt_raw):
        with Image.open(io.BytesIO(raw)) as img:
            assert (img.format, img.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))


# ==============================================================================
# 2. LEADERBOARD COLLECTOR, CARD & FALLBACK
# ==============================================================================


async def test_leaderboard_collector_and_card_edge_cases(make_player, sql):
    other_gid = "1001"
    sql("INSERT INTO worlds (guild_id, cave_unlocked) VALUES (?, 1)", (other_gid,))
    sql("INSERT INTO worlds (guild_id, cave_unlocked) VALUES (?, 0)", ("1002",))

    # 10 active players in current guild (only Top 8 returned), 1 DEAD, 1 in other guild
    for idx in range(1, 11):
        nick = ("X" * 24) if idx == 10 else f"Hero{idx}"
        await make_player(
            str(idx),
            nickname=nick,
            class_name=("WARRIOR", "WIZARD", "GUARDIAN", "HEALER")[idx % 4],
            level=idx,
            bonus_atk=idx * 2,
            home_guild_id=GUILD_ID,
        )
    await make_player("98", nickname="FallenHero", status="DEAD", level=50, home_guild_id=GUILD_ID)
    await make_player("99", nickname="Outsider", level=99, home_guild_id=other_gid)

    bot = FakeBot()
    bot.get_guild = lambda gid: SimpleNamespace(id=gid, name=f"World {gid}") if gid in (int(GUILD_ID), int(other_gid)) else None

    data = await collect_leaderboard_data(GUILD_ID, guild_name="Main World", bot=bot)
    assert len(data["players"]) == 8
    assert data["players"][0]["user_id"] == "10"
    assert all(p["user_id"] not in ("98", "99") for p in data["players"])

    # Worlds comparison has NO buildings key/text anywhere
    assert len(data["worlds"]) == 3
    for w in data["worlds"]:
        assert "buildings" not in w
        assert set(w.keys()) >= {"alive", "fallen", "zones", "name"}
    other_w = next(w for w in data["worlds"] if w["guild_id"] == other_gid)
    assert other_w["alive"] == 1 and other_w["fallen"] == 0 and other_w["zones"] == "FOREST + CAVE"

    cur_w = next(w for w in data["worlds"] if w["guild_id"] == GUILD_ID)
    assert cur_w["is_current"] is True and cur_w["alive"] == 10 and cur_w["fallen"] == 1

    # Render card with 8 players + 3 worlds and verify WebP + semantic pixels
    raw_full = render_leaderboard_card(data)
    with Image.open(io.BytesIO(raw_full)) as img:
        assert (img.format, img.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))
        assert _count_close_pixels(img, COL_EMERALD) > 40
        assert _count_close_pixels(img, COL_ASH) > 40

    # Render card with 7 worlds (>6 triggers "+1 MORE WORLDS") and 1 player
    many_worlds = [
        {"guild_id": str(i), "name": f"Realm {i}", "is_current": i == 0, "alive": i + 1, "fallen": i, "zones": "FOREST" if i % 2 else "FOREST + CAVE"}
        for i in range(7)
    ]
    raw_many = render_leaderboard_card(
        {
            "world_name": "Realm 0",
            "players": [{"rank": 1, "nickname": "A" * 24, "class_name": "WIZARD", "level": 5, "power": 120.0}],
            "worlds": many_worlds,
        }
    )
    with Image.open(io.BytesIO(raw_many)) as img_many:
        assert (img_many.format, img_many.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))

    # Clean fallback text (no leading zero on level, no .0, no buildings, no emoji)
    fb_data = {
        "world_name": "Main World",
        "players": [{"rank": 1, "nickname": "Hero", "class_name": "GUARDIAN", "level": 5, "power": 120.0}],
        "worlds": data["worlds"],
    }
    fb = build_leaderboard_fallback_text(fb_data)
    _assert_section0_clean(fb)
    assert "[LVL] 5" in fb and "[PWR] 120" in fb and "120.0" not in fb
    assert "Alive `10`" in fb and "Fallen `1`" in fb and "Zones `FOREST + CAVE`" in fb


# ==============================================================================
# 3. PARTY COLLECTOR, CARD & FALLBACK
# ==============================================================================


async def test_party_collector_and_card_states(make_player, sql):
    sql("INSERT INTO parties (party_id, party_name, leader_id, guild_id) VALUES ('p1', 'Iron Vanguard', '2', ?)", (GUILD_ID,))
    await make_player("1", nickname="StrongMember", class_name="WIZARD", level=9, bonus_atk=15, hp_max=100, hp_current=75, party_id="p1")
    await make_player("2", nickname="Z" * 24, class_name="GUARDIAN", level=5, hp_max=120, hp_current=120, party_id="p1")
    await make_player("3", nickname="DownedAlly", class_name="HEALER", level=3, hp_max=80, hp_current=0, status="DOWN", party_id="p1")

    assert await collect_party_data("missing") is None
    data = await collect_party_data("p1")
    assert data is not None
    assert data["member_count"] == 3 and data["max_members"] == 5
    # Leader sorted first regardless of lower power
    assert data["members"][0]["user_id"] == "2" and data["members"][0]["is_leader"] is True
    assert data["members"][1]["user_id"] == "1" and data["members"][1]["status"] == "ALIVE"
    assert data["members"][2]["user_id"] == "3" and data["members"][2]["status"] == "DOWN"

    raw_3 = render_party_card(data)
    with Image.open(io.BytesIO(raw_3)) as img3:
        assert (img3.format, img3.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))
        assert _count_close_pixels(img3, COL_EMERALD) > 25
        assert _count_close_pixels(img3, COL_CRIMSON) > 25

    # 1-member party (4 open slots) and 5-member full party
    raw_1 = render_party_card(
        {
            "party_name": "Solo Squad",
            "member_count": 1,
            "max_members": 5,
            "total_power": 110.0,
            "members": [{"nickname": "Lead", "class_name": "WARRIOR", "level": 5, "power": 110.0, "hp_current": 100, "hp_max": 100, "status": "ALIVE", "is_leader": True}],
        }
    )
    raw_5 = render_party_card(
        {
            "party_name": "Full Five",
            "member_count": 5,
            "max_members": 5,
            "total_power": 600.0,
            "members": [
                {
                    "nickname": f"Member{i}" if i > 0 else "L" * 24,
                    "class_name": "WARRIOR",
                    "level": i + 1,
                    "power": 120.0,
                    "hp_current": 0 if i == 4 else 90,
                    "hp_max": 100,
                    "status": "DEAD" if i == 4 else "DOWN" if i == 3 else "ALIVE",
                    "is_leader": i == 0,
                }
                for i in range(5)
            ],
        }
    )
    for raw in (raw_1, raw_5):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))

    fb = build_party_fallback_text(data)
    _assert_section0_clean(fb)
    assert "[PARTY] Iron Vanguard" in fb
    assert "[LEADER]" in fb
    assert "[LVL] 5" in fb and "[LVL] 3" in fb
    assert "[ALIVE]" in fb and "[DOWN]" in fb


# ==============================================================================
# 4. END-TO-END /leaderboard & /party V2 FLOWS + FALLBACKS
# ==============================================================================


async def test_leaderboard_slash_v2_and_fallback(make_player, make_cog, interaction, monkeypatch):
    await make_player("1", nickname="HeroOne", level=5)
    cog = make_cog(WorldSystem, FakeBot())

    await cog.leaderboard_slash.callback(cog, i := interaction("1"))
    assert i.sent[0].kind == "defer"
    msg = i.sent[-1]
    assert msg.embed is None and msg.content is None
    assert isinstance(msg.view, SingleCardView)
    assert msg.file.filename == LEADERBOARD_CARD_FILENAME
    raw_webp = msg.file.fp.read()
    with Image.open(io.BytesIO(raw_webp)) as im:
        assert (im.format, im.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))
    _assert_v2_clean(msg.view, file_bytes=raw_webp, filename=LEADERBOARD_CARD_FILENAME)

    # Render failure -> clean V2 TextDisplay fallback without file
    monkeypatch.setattr(world_cog, "render_leaderboard_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    await cog.leaderboard_slash.callback(cog, i_fb := interaction("1"))
    fb_msg = i_fb.sent[-1]
    assert fb_msg.embed is None and fb_msg.content is None
    assert not hasattr(fb_msg, "file")
    assert isinstance(fb_msg.view, SingleCardView)
    fb_txt = _assert_v2_clean(fb_msg.view)
    assert "[LEADERBOARD]" in fb_txt and "HeroOne" in fb_txt


async def test_party_slash_modal_card_fallback_and_stale_cleanup(make_player, make_cog, interaction, sql, monkeypatch):
    cog = make_cog(Party, FakeBot())

    # Solo player opens PartyNameModal without deferring
    await make_player("1", nickname="Creator")
    await cog.party_slash.callback(cog, i_modal := interaction("1"))
    assert [m.kind for m in i_modal.sent] == ["send_modal"]
    assert isinstance(i_modal.sent[0].modal, PartyNameModal)

    # Creating a party replies with TacticalPanelView V2 (no embed/content)
    modal = PartyNameModal()
    modal.party_name._value = "Aegis"
    await modal.on_submit(i_created := interaction("1"))
    created_msg = i_created.sent[-1]
    assert created_msg.embed is None and created_msg.content is None
    assert isinstance(created_msg.view, TacticalPanelView)
    created_txt = _assert_v2_clean(created_msg.view)
    assert "[PARTY] CREATED" in created_txt and "Aegis" in created_txt

    # Viewing party sends SingleCardView + party.webp
    await cog.party_slash.callback(cog, i_card := interaction("1"))
    assert i_card.sent[0].kind == "defer"
    card_msg = i_card.sent[-1]
    assert card_msg.embed is None and card_msg.content is None
    assert isinstance(card_msg.view, SingleCardView)
    assert card_msg.file.filename == PARTY_CARD_FILENAME
    raw_webp = card_msg.file.fp.read()
    with Image.open(io.BytesIO(raw_webp)) as im:
        assert (im.format, im.size) == ("WEBP", (SOCIAL_CARD_W, SOCIAL_CARD_H))
    _assert_v2_clean(card_msg.view, file_bytes=raw_webp, filename=PARTY_CARD_FILENAME)

    # Render failure -> clean V2 TextDisplay fallback without file
    monkeypatch.setattr(party_cog, "render_party_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    await cog.party_slash.callback(cog, i_fb := interaction("1"))
    fb_msg = i_fb.sent[-1]
    assert fb_msg.embed is None and fb_msg.content is None
    assert not hasattr(fb_msg, "file")
    assert isinstance(fb_msg.view, SingleCardView)
    fb_txt = _assert_v2_clean(fb_msg.view)
    assert "[PARTY] Aegis" in fb_txt and "[LEADER]" in fb_txt

    # Deleted party -> clears stale party_id on player
    sql("DELETE FROM parties")
    await cog.party_slash.callback(cog, i_stale := interaction("1"))
    assert "no longer exists" in i_stale.text
    assert (await Player.create("1")).party_id is None


async def test_party_invite_slash_and_buttons_are_pure_v2(make_player, make_cog, interaction, sql):
    sql("INSERT INTO parties (party_id, party_name, leader_id, guild_id) VALUES ('inv_p', 'Vanguard', '1', ?)", (GUILD_ID,))
    await make_player("1", nickname="LeaderOne", party_id="inv_p")
    await make_player("2", nickname="RecruitTwo")
    await make_player("3", nickname="StrangerThree")
    cog = make_cog(Party, FakeBot())

    await cog.party_invite_slash.callback(cog, i_inv := interaction("1"), "RecruitTwo")
    inv_msg = i_inv.sent[-1]
    assert inv_msg.embed is None and inv_msg.content is None
    view = inv_msg.view
    assert isinstance(view, PartyInviteView) and isinstance(view, TacticalPanelView)
    assert hasattr(view, "btn_accept") and hasattr(view, "btn_reject")
    inv_txt = _assert_v2_clean(view)
    assert "<@2>" in inv_txt and "LeaderOne" in inv_txt and "Vanguard" in inv_txt

    # Non-target refused
    await view.btn_accept.callback(i_wrong := interaction("3"))
    assert "not for you" in i_wrong.text
    assert view.resolved is False

    # Target accepts -> pure V2 edit + V2 join announcement
    i_acc = interaction("2")
    i_acc.message = FakeMessage(10, None)
    i_acc.channel = FakeChannel(FOREST_ID)
    await view.btn_accept.callback(i_acc)
    assert (await Player.create("2")).party_id == "inv_p"
    assert view.is_finished() is True
    assert view.btn_accept.disabled is True and view.btn_reject.disabled is True
    acc_edit = i_acc.sent[-1]
    assert acc_edit.kind == "edit_message" and acc_edit.embed is None and acc_edit.content is None
    assert "[ACCEPTED]" in _assert_v2_clean(acc_edit.view)
    join_msg = i_acc.channel.sent[-1]
    assert join_msg.embed is None and join_msg.content is None
    assert isinstance(join_msg.view, TacticalPanelView)
    assert "RecruitTwo" in _assert_v2_clean(join_msg.view)

    # Decline flow
    view2 = PartyInviteView("1", "3", "inv_p", "Vanguard", inviter_name="LeaderOne")
    i_rej = interaction("3")
    i_rej.message = FakeMessage(11, None)
    await view2.btn_reject.callback(i_rej)
    assert (await Player.create("3")).party_id is None
    assert view2.is_finished() is True
    rej_edit = i_rej.sent[-1]
    assert rej_edit.kind == "edit_message" and rej_edit.embed is None and rej_edit.content is None
    assert "[DECLINED]" in _assert_v2_clean(rej_edit.view)
    await view2.btn_accept.callback(i_dup := interaction("3"))
    assert "already been handled" in i_dup.text


async def test_party_lock_released_before_down_prompt_and_party_refusal(make_player, interaction, sql, monkeypatch):
    sql("INSERT INTO parties (party_id, party_name, leader_id, guild_id) VALUES ('lk_p', 'Iron', '1', ?)", (GUILD_ID,))
    await make_player("50", nickname="DownInvitee", hp_current=0, status="DOWN")
    await make_player("51", nickname="DownModal", hp_current=0, status="DOWN")
    await make_player("52", nickname="AlreadyIn", party_id="lk_p")

    observed: list[tuple[str, bool]] = []
    real_check = social_ui.check_player_can_act
    real_render_down = down_svc.render_down_card

    async def spy_check(inter, player=None, **kwargs):
        observed.append((f"check_{inter.user.id}", get_entity_lock(f"player_{inter.user.id}").locked()))
        return await real_check(inter, player, **kwargs)

    def spy_render_down(*args, **kwargs):
        uid = args[0] if args else "?"
        observed.append((f"render_{uid}", get_entity_lock("player_50").locked() or get_entity_lock("player_51").locked()))
        return real_render_down(*args, **kwargs)

    monkeypatch.setattr(social_ui, "check_player_can_act", spy_check)
    monkeypatch.setattr(down_svc, "render_down_card", spy_render_down)

    # (a) [DOWN] player clicking PartyInviteView.btn_accept releases lock before check/Pillow
    view = PartyInviteView("1", "50", "lk_p", "Iron")
    await view.btn_accept.callback(interaction("50"))
    assert view.resolved is False
    assert (await Player.create("50")).party_id is None
    assert ("check_50", False) in observed
    assert ("render_DownInvitee", False) in observed

    # (b) [DOWN] player submitting PartyNameModal releases lock before check/Pillow
    modal_down = PartyNameModal()
    modal_down.party_name._value = "Ghost"
    await modal_down.on_submit(interaction("51"))
    assert ("render_DownModal", False) in observed

    # (c) Already-in-party refusal on PartyNameModal releases lock before send_message
    refusal_locked: list[bool] = []
    inter_in = interaction("52")
    real_send = inter_in.response.send_message

    async def spy_send(*args, **kwargs):
        refusal_locked.append(get_entity_lock("player_52").locked())
        return await real_send(*args, **kwargs)

    inter_in.response.send_message = spy_send
    modal_in = PartyNameModal()
    modal_in.party_name._value = "Duplicate"
    await modal_in.on_submit(inter_in)
    assert refusal_locked == [False]
    assert "already belong" in inter_in.text


async def test_party_invite_concurrent_accept_and_reject_allows_one(make_player, interaction, sql):
    sql("INSERT INTO parties (party_id, party_name, leader_id, guild_id) VALUES ('race_p', 'Dawn', '1', ?)", (GUILD_ID,))
    await make_player("1", nickname="LeaderOne", party_id="race_p")
    await make_player("2", nickname="RacerTwo")

    # Concurrent [ACCEPT] + [DECLINE] -> only one wins
    view = PartyInviteView("1", "2", "race_p", "Dawn", inviter_name="LeaderOne")
    i_acc = interaction("2")
    i_acc.message = FakeMessage(20, None)
    i_acc.channel = FakeChannel(FOREST_ID)
    i_rej = interaction("2")
    i_rej.message = FakeMessage(20, None)
    await asyncio.gather(view.btn_accept.callback(i_acc), view.btn_reject.callback(i_rej))

    edits = [m for i in (i_acc, i_rej) for m in i.sent if m.kind == "edit_message"]
    assert len(edits) == 1
    assert "already been handled" in (i_acc.text + i_rej.text)
    if i_acc.sent and i_acc.sent[-1].kind == "edit_message":
        assert (await Player.create("2")).party_id == "race_p"
        assert len(i_acc.channel.sent) == 1
    else:
        assert (await Player.create("2")).party_id is None
        assert len(i_acc.channel.sent) == 0

    # Concurrent double [ACCEPT] -> only one edit and one channel announcement
    await make_player("3", nickname="DoubleThree")
    view2 = PartyInviteView("1", "3", "race_p", "Dawn", inviter_name="LeaderOne")
    i1 = interaction("3")
    i1.message = FakeMessage(21, None)
    shared_ch = FakeChannel(FOREST_ID)
    i1.channel = shared_ch
    i2 = interaction("3")
    i2.message = FakeMessage(21, None)
    i2.channel = shared_ch
    await asyncio.gather(view2.btn_accept.callback(i1), view2.btn_accept.callback(i2))

    edits2 = [m for i in (i1, i2) for m in i.sent if m.kind == "edit_message"]
    assert len(edits2) == 1
    assert len(shared_ch.sent) == 1
    assert "already been handled" in (i1.text + i2.text)
    assert (await Player.create("3")).party_id == "race_p"
