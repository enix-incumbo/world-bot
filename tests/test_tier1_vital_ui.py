"""Tests for Tier 1A vital Pillow cards ([DOWN]/[RESURGENCE]/[DEAD]/#heart) and Components V2 migration."""
import ast
import io
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import core.paths
import core.ui_render as ui_render
import services.down as down_mod
from cogs.world import WorldSystem
from core.ui_render import SECONDARY_PLATE_CACHE_MAX, clear_plate_cache
from models.player import Player
from services.down import DownStruggleV2View, DownStruggleView, check_player_can_act, send_down_prompt
from services.ui_v2 import SingleCardView
from services.vital_cards import (
    DOWN_CARD_FILENAME,
    HEART_CARD_FILENAME,
    HEART_CARD_H,
    HEART_CARD_W,
    RESURGENCE_CARD_FILENAME,
    VITAL_CARD_H,
    VITAL_CARD_W,
    build_dead_fallback_text,
    build_down_fallback_text,
    build_heart_fallback_text,
    build_resurgence_fallback_text,
    render_dead_card,
    render_down_card,
    render_heart_card,
    render_resurgence_card,
)
from tests.conftest import FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel

_V2_FLAG = 1 << 15
_BANNED_EMOJIS = ("🔥", "⬛", "💀", "⚡", "❤️", "⚠️")
_BANNED_TOKENS = ("SYS.LOG", "REG.00-149", "SYS.VESSEL", "[DATA]")


def _extract_payload(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = "card.webp") -> dict:
    if file_bytes is not None:
        mp = handle_message_parameters(view=view, file=discord.File(io.BytesIO(file_bytes), filename=filename))
        assert mp.multipart
        return json.loads(mp.multipart[0]["value"])
    mp = handle_message_parameters(view=view)
    assert mp.payload is not None
    return mp.payload


def _assert_section0_clean(text: str) -> None:
    for em in _BANNED_EMOJIS:
        assert em not in text, f"Forbidden emoji {em!r} in {text!r}"
    for tok in _BANNED_TOKENS:
        assert tok not in text, f"Forbidden pseudo-terminal token {tok!r} in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"


def _http_error(status: int, code: int = 50035, message: str = "legacy V1") -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="Error"), {"code": code, "message": message})


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# 1. PILLOW RENDERERS, DIMENSIONS, CACHE & SECTION 0 COMPLIANCE
# ==============================================================================


def test_vital_cards_no_local_lru_cache_and_uses_shared_plate_cache():
    src = Path(core.paths.BASE_DIR, "services", "vital_cards.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"discord", "models", "cogs", "functools"}
    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in forbidden:
                bad_imports.append(f"{node.lineno}: from {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in forbidden:
                    bad_imports.append(f"{node.lineno}: import {alias.name}")
    assert bad_imports == []
    lru_refs = [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == "lru_cache")
        or (isinstance(node, ast.Attribute) and node.attr == "lru_cache")
    ]
    assert lru_refs == []
    assert any(
        isinstance(node, ast.Name) and node.id == "get_cached_plate"
        for node in ast.walk(tree)
    )

    # Render all 4 cards and verify shared LRU cache uses at most 2 slots and stays bounded
    render_down_card("Kairos", 0, 3)
    render_resurgence_card("Kairos", 100.0, burning=True)
    render_dead_card("Kairos", confiscated=True)
    render_heart_card(10000, 10000, "Test World")
    assert len(ui_render._PLATE_CACHE) <= 2
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX

    # Verify cached plates are never mutated across renders
    snaps = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}
    render_down_card("X" * 24, 2, 3)
    render_resurgence_card("X" * 24, 250.5, burning=False)
    render_dead_card("X" * 24, confiscated=False)
    render_heart_card(0, 10000, "Long Server Name" * 3)
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snaps


def test_all_four_vital_cards_dimensions_format_and_state_diffs():
    d0 = render_down_card("Kairos", 0, 3)
    d2 = render_down_card("Kairos", 2, 3)
    assert d0 != d2
    for raw in (d0, d2):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (VITAL_CARD_W, VITAL_CARD_H))

    r_plain = render_resurgence_card("Kairos", 120.0, burning=False)
    r_burn = render_resurgence_card("Kairos", 120.0, burning=True)
    assert r_plain != r_burn
    for raw in (r_plain, r_burn):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (VITAL_CARD_W, VITAL_CARD_H))

    dead_plain = render_dead_card("Kairos", confiscated=False)
    dead_conf = render_dead_card("Kairos", confiscated=True)
    assert dead_plain != dead_conf
    for raw in (dead_plain, dead_conf):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (VITAL_CARD_W, VITAL_CARD_H))

    h_stable = render_heart_card(10000, 10000, "World One")
    h_crit = render_heart_card(2000, 10000, "World One")
    h_zero = render_heart_card(0, 10000, "World One")
    assert h_stable != h_crit and h_crit != h_zero and h_stable != h_zero
    for raw in (h_stable, h_crit, h_zero):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (HEART_CARD_W, HEART_CARD_H))


def test_section0_fallback_texts_and_button_labels():
    texts = [
        build_down_fallback_text("Kairos", 1, 3),
        build_resurgence_fallback_text("Kairos", 120.0, burning=False),
        build_resurgence_fallback_text("Kairos", 120.0, burning=True),
        build_dead_fallback_text("Kairos", confiscated=False),
        build_dead_fallback_text("Kairos", confiscated=True),
        build_heart_fallback_text(10000, 10000, "World One"),
        build_heart_fallback_text(1500, 10000, "World One"),
        build_heart_fallback_text(0, 10000),
    ]
    for t in texts:
        _assert_section0_clean(t)

    assert "DON'T GIVE UP JUST NOW." in texts[0]
    assert "1.0 / 120 HP" in texts[1]
    assert "Burning..." in texts[2]
    assert "CONNECTION SEVERED" in texts[3]
    assert "[PLAYERAGENCY] confiscated." in texts[4]
    assert "[STABLE]" in texts[5] and "10,000 / 10,000 HP" in texts[5]
    assert "[CRITICAL]" in texts[6] and "1,500 / 10,000 HP" in texts[6]
    assert "[COLLAPSED]" in texts[7] and "0 / 10,000 HP" in texts[7]


# ==============================================================================
# 2. DownStruggleV2View & send_down_prompt & custom_id PARITY
# ==============================================================================


def test_down_struggle_v2_and_legacy_custom_id_parity_and_serialization():
    uid = "123456"
    v2 = DownStruggleV2View(uid, clicks=1, req_clicks=3, description="[DOWN] Kairos")
    v1 = DownStruggleView(uid)
    assert isinstance(v2, discord.ui.LayoutView)
    assert v2.is_persistent() is True
    assert v2.btn_struggle_item.custom_id == v1.btn_struggle_item.custom_id == f"down:struggle:{uid}"
    assert v2.btn_give_up_item.custom_id == v1.btn_give_up_item.custom_id == f"down:giveup:{uid}"
    assert v2.btn_struggle_item.label == "[STRUGGLE] (1/3)"
    assert v2.btn_give_up_item.label == "[GIVE UP]"
    _assert_section0_clean(v2.btn_struggle_item.label)
    _assert_section0_clean(v2.btn_give_up_item.label)

    payload = _extract_payload(v2, file_bytes=b"fake-webp", filename=DOWN_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    assert "components" in payload and "attachments" in payload

    v2_fb = DownStruggleV2View(uid, fallback_text=build_down_fallback_text("Kairos", 0, 3))
    fb_payload = _extract_payload(v2_fb)
    assert fb_payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in fb_payload and "embeds" not in fb_payload


async def test_send_down_prompt_and_check_player_can_act(make_player, interaction, monkeypatch):
    p = await make_player("10", nickname="Kairos", hp_current=0.0, status="DOWN", struggle_clicks=1)

    # 1) check_player_can_act (undone interaction) defers BEFORE render_down_card, then sends V2 ephemeral followup
    real_render_down = down_mod.render_down_card
    done_during_render: list[bool] = []
    i_undone = interaction("10")

    def _spy_render_down(*args, **kwargs):
        done_during_render.append(i_undone.response.is_done())
        return real_render_down(*args, **kwargs)

    monkeypatch.setattr(down_mod, "render_down_card", _spy_render_down)
    assert await check_player_can_act(i_undone) is False
    assert done_during_render == [True]
    assert [m.kind for m in i_undone.sent] == ["defer", "followup"]
    assert i_undone.sent[0].ephemeral is True
    msg = i_undone.sent[1]
    assert msg.ephemeral is True
    assert msg.content is None and msg.embed is None
    assert isinstance(msg.view, DownStruggleV2View)
    assert isinstance(msg.file, discord.File) and msg.file.filename == DOWN_CARD_FILENAME
    with Image.open(io.BytesIO(msg.file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (VITAL_CARD_W, VITAL_CARD_H))

    # 2) send_down_prompt on already-deferred interaction uses followup directly (single defer)
    i_done = interaction("10")
    await i_done.response.defer(ephemeral=True)
    await send_down_prompt(i_done, p, ephemeral=True)
    fu = [m for m in i_done.sent if m.kind == "followup"]
    assert len(fu) == 1 and fu[0].ephemeral is True and isinstance(fu[0].view, DownStruggleV2View)

    # 3) send_down_prompt on channel registers view with bot and includes mention_text in TextDisplay
    ch = FakeChannel(FOREST_ID)
    bot = FakeBot(ch)
    added = []
    bot.add_view = added.append
    await send_down_prompt(ch, p, ephemeral=False, bot=bot, mention_text="<@10> collapsed.")
    assert len(added) == 1 and isinstance(added[0], DownStruggleV2View)
    assert len(ch.sent) == 1
    assert ch.sent[0].content is None and ch.sent[0].embed is None
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "<@10> collapsed." in item.content
        for item in ch.sent[0].view.walk_children()
    )

    # 4) Pillow failure fallback keeps interactive DownStruggleV2View without file
    monkeypatch.setattr(down_mod, "render_down_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    i_fb = interaction("10")
    await send_down_prompt(i_fb, p, ephemeral=True)
    assert [m.kind for m in i_fb.sent] == ["defer", "followup"]
    assert i_fb.sent[1].content is None and i_fb.sent[1].embed is None
    assert not hasattr(i_fb.sent[1], "file")
    assert isinstance(i_fb.sent[1].view, DownStruggleV2View)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "DON'T GIVE UP JUST NOW." in item.content
        for item in i_fb.sent[1].view.walk_children()
    )


# ==============================================================================
# 3. CLICK FLOWS & LEGACY V1 HTTP 400 RECOVERY
# ==============================================================================


async def test_struggle_and_give_up_v2_click_flows(make_player, interaction, monkeypatch):
    await make_player("20", nickname="Kairos", hp_max=120.0, hp_current=0.0, status="DOWN", struggle_clicks=0, agency_unlocked=1, struggle_current=0.0, peak_hp_pct_since_down=1.0)
    view = DownStruggleV2View("20")

    # Non-owner rejected
    i_other = interaction("99")
    await view.btn_struggle(i_other)
    assert "cannot struggle" in i_other.text

    # Click 1 -> progress V2 DownStruggleV2View with down.webp
    i1 = interaction("20")
    await view.btn_struggle(i1)
    assert i1.sent[0].embed is None and isinstance(i1.sent[0].view, DownStruggleV2View)
    assert i1.sent[0].view.btn_struggle_item.label == "[STRUGGLE] (1/3)"
    assert i1.sent[0].attachments[0].filename == DOWN_CARD_FILENAME

    # Click 3 -> resurgence SingleCardView with Burning...
    p = await Player.create("20")
    p.struggle_clicks = 2
    await p.save()
    i3 = interaction("20")
    await view.btn_struggle(i3)
    assert i3.sent[0].embed is None and isinstance(i3.sent[0].view, SingleCardView)
    assert i3.sent[0].attachments[0].filename == RESURGENCE_CARD_FILENAME
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "Burning..." in item.content
        for item in i3.sent[0].view.walk_children()
    )

    # Already alive guard
    i_alive = interaction("20")
    await view.btn_struggle(i_alive)
    assert isinstance(i_alive.sent[0].view, SingleCardView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "[ALIVE]" in item.content
        for item in i_alive.sent[0].view.walk_children()
    )

    # [GIVE UP] with Pillow failure fallback keeps dead status & confiscated notice
    await make_player("21", nickname="Fallen", status="DOWN", hp_current=0.0, agency_unlocked=1, struggle_current=5.0)
    monkeypatch.setattr(down_mod, "render_dead_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    v_dead = DownStruggleV2View("21")
    i_dead = interaction("21")
    i_dead.guild = None
    await v_dead.btn_give_up(i_dead)
    assert i_dead.sent[0].attachments == []
    assert isinstance(i_dead.sent[0].view, SingleCardView)
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "CONNECTION SEVERED" in item.content and "[PLAYERAGENCY] confiscated." in item.content
        for item in i_dead.sent[0].view.walk_children()
    )


async def test_component_clicks_defer_before_render_and_use_edit_original_response(make_player, interaction, monkeypatch):
    await make_player("25", nickname="DeferredUser", hp_max=100.0, hp_current=0.0, status="DOWN", struggle_clicks=0, agency_unlocked=1)
    real_down = down_mod.render_down_card
    real_dead = down_mod.render_dead_card
    defer_states: list[tuple[str, bool]] = []

    def _make_realish_inter(uid: str):
        inter = interaction(uid)
        inter.edits = []

        async def _edit_orig(**kw):
            inter.edits.append(kw)

        inter.edit_original_response = _edit_orig
        inter.guild = None
        return inter

    i_struggle = _make_realish_inter("25")
    monkeypatch.setattr(
        down_mod,
        "render_down_card",
        lambda *a, **kw: (defer_states.append(("down", i_struggle.response.is_done())), real_down(*a, **kw))[1],
    )
    view = DownStruggleV2View("25")
    await view.btn_struggle(i_struggle)
    assert defer_states == [("down", True)]
    assert [m.kind for m in i_struggle.sent] == ["defer"]
    assert len(i_struggle.edits) == 1
    assert isinstance(i_struggle.edits[0]["view"], DownStruggleV2View)
    assert i_struggle.edits[0]["attachments"][0].filename == DOWN_CARD_FILENAME

    i_giveup = _make_realish_inter("25")
    monkeypatch.setattr(
        down_mod,
        "render_dead_card",
        lambda *a, **kw: (defer_states.append(("dead", i_giveup.response.is_done())), real_dead(*a, **kw))[1],
    )
    await view.btn_give_up(i_giveup)
    assert defer_states[-1] == ("dead", True)
    assert [m.kind for m in i_giveup.sent] == ["defer"]
    assert len(i_giveup.edits) == 1
    assert isinstance(i_giveup.edits[0]["view"], SingleCardView)

    # Clicking [GIVE UP] again when already_dead replies via ephemeral followup after defer
    i_already = _make_realish_inter("25")
    await view.btn_give_up(i_already)
    assert [m.kind for m in i_already.sent] == ["defer", "followup"]
    assert i_already.sent[1].ephemeral is True
    assert "[DEAD]" in i_already.sent[1].content


async def test_legacy_v1_click_http_400_recovery_public_and_ephemeral(make_player, interaction):
    await make_player("30", nickname="LegacyUser", hp_max=100.0, hp_current=0.0, status="DOWN", struggle_clicks=2, agency_unlocked=1, peak_hp_pct_since_down=0.0)

    # Public legacy V1 message -> defer -> edit_original_response raises 400 -> v2_edit_or_replace posts fresh BytesIO & DELETES legacy
    ch = FakeChannel(FOREST_ID)
    legacy_pub_msg = SimpleNamespace(
        id=501,
        channel=ch,
        flags=SimpleNamespace(ephemeral=False),
        deleted=False,
        edit=None,
        delete=None,
    )

    async def _fail_400(**kw):
        atts = kw.get("attachments") or []
        if atts:
            atts[0].fp.read()
        raise _http_error(400)

    async def _mark_deleted():
        legacy_pub_msg.deleted = True

    legacy_pub_msg.edit = _fail_400
    legacy_pub_msg.delete = _mark_deleted
    i_pub = interaction("30")
    i_pub.message = legacy_pub_msg
    i_pub.channel = ch
    i_pub.edit_original_response = _fail_400

    await DownStruggleView("30").btn_struggle(i_pub)
    assert [m.kind for m in i_pub.sent] == ["defer"]
    assert len(ch.sent) == 1
    assert isinstance(ch.sent[0].view, SingleCardView)
    assert ch.sent[0].file.filename == RESURGENCE_CARD_FILENAME
    assert legacy_pub_msg.deleted is True
    with Image.open(io.BytesIO(ch.sent[0].file.fp.read())) as im:
        assert (im.format, im.size) == ("WEBP", (VITAL_CARD_W, VITAL_CARD_H))

    # Ephemeral legacy V1 message -> defer -> edit_original_response raises 400 -> ephemeral followup.send
    await make_player("31", nickname="EphemeralUser", hp_max=100.0, hp_current=0.0, status="DOWN", struggle_clicks=0, agency_unlocked=1)
    i_eph = interaction("31")
    i_eph.message = SimpleNamespace(id=502, channel=ch, flags=SimpleNamespace(ephemeral=True))
    i_eph.edit_original_response = _fail_400
    await DownStruggleView("31").btn_struggle(i_eph)
    assert [m.kind for m in i_eph.sent] == ["defer", "followup"]
    fu = i_eph.sent[1]
    assert fu.ephemeral is True
    assert isinstance(fu.view, DownStruggleV2View)
    assert fu.file.filename == DOWN_CARD_FILENAME


# ==============================================================================
# 4. WorldSystem #heart & _tick_wild_event [DOWN] V2 MIGRATION
# ==============================================================================


class _HeartMessage:
    def __init__(self, msg_id: int, channel, *, edit_error: Exception | None = None):
        self.id = msg_id
        self.channel = channel
        self.edit_error = edit_error
        self.edits: list[dict] = []
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error
        return self

    async def delete(self):
        self.deleted = True


class _HeartChannel:
    def __init__(self, channel_id: int, messages: dict[int, _HeartMessage] | None = None):
        self.id = channel_id
        self.messages = messages or {}
        self.sent: list[dict] = []
        self.sent_msgs: list[_HeartMessage] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        m = _HeartMessage(8000 + len(self.sent), self)
        self.sent_msgs.append(m)
        return m

    async def fetch_message(self, msg_id: int):
        if msg_id not in self.messages:
            raise _http_error(404, 10008, "Unknown Message")
        return self.messages[msg_id]


async def test_world_heart_init_refresh_legacy_replace_and_wild_event_down(make_player, make_enemy, make_cog, monkeypatch, sql):
    # 1) _ensure_world_initialized creates a new V2 #heart message (zero embed/content)
    created_channels: dict[str, _HeartChannel] = {}

    class _FakeInitGuild:
        id = 7777
        name = "New World"
        default_role = object()

        async def create_category(self, name):
            return SimpleNamespace(id=7700)

        async def create_text_channel(self, name, category=None, overwrites=None):
            ch = _HeartChannel(7701 if name == "heart" else 7702)
            created_channels[name] = ch
            return ch

        def get_channel(self, cid):
            return next((c for c in created_channels.values() if c.id == cid), None)

    monkeypatch.setattr("cogs.world.ensure_dev_anomalies_channel", lambda g: _noop_coro())
    w_cog = make_cog(WorldSystem, FakeBot())
    await w_cog._ensure_world_initialized(_FakeInitGuild())

    heart_sent = created_channels["heart"].sent
    assert len(heart_sent) == 1
    assert "embed" not in heart_sent[0] and "content" not in heart_sent[0]
    assert isinstance(heart_sent[0]["view"], SingleCardView)
    assert heart_sent[0]["file"].filename == HEART_CARD_FILENAME
    with Image.open(io.BytesIO(heart_sent[0]["file"].fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (HEART_CARD_W, HEART_CARD_H))
    row = sql("SELECT heart_message_id FROM worlds WHERE guild_id = '7777'")
    assert row == [(str(created_channels["heart"].sent_msgs[0].id),)]

    # 2) refresh_heart_message edits an existing V2 message in place
    v2_msg = _HeartMessage(900, None)
    heart_ch = _HeartChannel(500, messages={900: v2_msg})
    v2_msg.channel = heart_ch
    sql("INSERT INTO worlds (guild_id, heart_channel_id, heart_message_id, heart_hp_current, heart_hp_max) VALUES ('8888', '500', '900', 2500, 10000)")
    g_v2 = SimpleNamespace(id=8888, name="Alpha", get_channel=lambda cid: heart_ch if cid == 500 else None)
    res_inplace = await w_cog.refresh_heart_message(g_v2)
    assert res_inplace is v2_msg
    assert len(v2_msg.edits) == 1 and v2_msg.edits[0]["attachments"][0].filename == HEART_CARD_FILENAME
    assert sql("SELECT heart_message_id FROM worlds WHERE guild_id = '8888'") == [("900",)]

    # 3) refresh_heart_message migrates legacy V1 message on HTTP 400 (deletes legacy & updates DB id)
    legacy_msg = _HeartMessage(901, None, edit_error=_http_error(400))
    heart_ch_leg = _HeartChannel(501, messages={901: legacy_msg})
    legacy_msg.channel = heart_ch_leg
    sql("UPDATE worlds SET heart_channel_id = '501', heart_message_id = '901', heart_hp_current = 0 WHERE guild_id = '8888'")
    g_leg = SimpleNamespace(id=8888, name="Alpha", get_channel=lambda cid: heart_ch_leg if cid == 501 else None)
    replaced = await w_cog.refresh_heart_message(g_leg)
    assert replaced is heart_ch_leg.sent_msgs[0]
    assert legacy_msg.deleted is True
    assert sql("SELECT heart_message_id FROM worlds WHERE guild_id = '8888'") == [(str(replaced.id),)]

    # 4) Pillow failure on refresh_heart_message still sends V2 fallback TextDisplay
    monkeypatch.setattr("cogs.world.render_heart_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    res_fb = await w_cog.refresh_heart_message(g_leg)
    assert res_fb is heart_ch_leg.sent_msgs[1]
    assert isinstance(heart_ch_leg.sent[1]["view"], SingleCardView)
    assert "file" not in heart_ch_leg.sent[1]
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "[COLLAPSED]" in item.content
        for item in heart_ch_leg.sent[1]["view"].walk_children()
    )

    # 5) _tick_wild_event sends V2 DownStruggleV2View prompt when a player collapses
    ev_thread = FakeChannel("720")
    ev_guild = SimpleNamespace(id=int(GUILD_ID), get_thread=lambda tid: ev_thread if tid == 720 else None, get_channel=lambda cid: None)
    w_bot = FakeBot(ev_thread)
    w_bot.get_guild = lambda gid: ev_guild if gid == int(GUILD_ID) else None
    w_cog2 = make_cog(WorldSystem, w_bot)
    await make_player("40", nickname="Victim", hp_max=100.0, hp_current=5.0, agency_unlocked=0)
    await make_enemy("ev_m", nickname="Wild Wolf", hp_max=100.0, hp_current=100.0, atk=50.0, defense=0.0, dungeon_thread_id="720")
    ev_row = {
        "thread_id": "720",
        "guild_id": GUILD_ID,
        "channel_id": FOREST_ID,
        "zone": "forest",
        "event_id": "wolf_pack",
        "event_name": "Wolf Pack",
        "mob_name": "Wild Wolf",
        "participants_json": json.dumps(["40"]),
        "started_at": time.time() - 30,
        "expire_time": time.time() + 300,
        "announce_message_id": None,
    }
    await w_cog2._tick_wild_event(ev_row, time.time(), {}, {}, 1)
    down_msgs = [m for m in ev_thread.sent if isinstance(m.view, DownStruggleV2View)]
    assert len(down_msgs) == 1
    assert down_msgs[0].content is None and down_msgs[0].embed is None
    assert down_msgs[0].file.filename == DOWN_CARD_FILENAME
    assert any(
        isinstance(item, discord.ui.TextDisplay) and "<@40>" in item.content
        for item in down_msgs[0].view.walk_children()
    )


@pytest.mark.parametrize("status", [429, 502, 403])
async def test_refresh_heart_message_reraises_transient_http_errors_without_duplicating(status, make_cog, monkeypatch, sql):
    class _FailingHeartChannel:
        id = 600

        def __init__(self):
            self.sent = []

        async def fetch_message(self, msg_id: int):
            raise _http_error(status, 0, f"HTTP {status}")

        async def send(self, **kwargs):
            self.sent.append(kwargs)
            return _HeartMessage(9999, self)

    fail_ch = _FailingHeartChannel()
    sql(
        "INSERT INTO worlds (guild_id, heart_channel_id, heart_message_id, heart_hp_current, heart_hp_max, created_at) "
        "VALUES ('9100', '600', '4242', 10000, 10000, 100.0)"
    )
    guild = SimpleNamespace(id=9100, name="Transient World", get_channel=lambda cid: fail_ch if cid == 600 else None)
    monkeypatch.setattr("cogs.world.ensure_dev_anomalies_channel", lambda g: _noop_coro())
    w_cog = make_cog(WorldSystem, FakeBot())

    with pytest.raises(discord.HTTPException) as exc_info:
        await w_cog.refresh_heart_message(guild)
    assert exc_info.value.status == status
    assert fail_ch.sent == []
    assert sql("SELECT heart_message_id FROM worlds WHERE guild_id = '9100'") == [("4242",)]

    # On boot (_ensure_world_initialized), transient errors must be logged/swallowed without duplicating #heart
    await w_cog._ensure_world_initialized(guild)
    assert fail_ch.sent == []
    assert sql("SELECT heart_message_id FROM worlds WHERE guild_id = '9100'") == [("4242",)]


async def test_refresh_heart_message_recreates_on_404_and_updates_db(make_cog, sql):
    heart_ch = _HeartChannel(601, messages={})
    sql(
        "INSERT INTO worlds (guild_id, heart_channel_id, heart_message_id, heart_hp_current, heart_hp_max) "
        "VALUES ('9200', '601', '4040', 8000, 10000)"
    )
    guild = SimpleNamespace(id=9200, name="Missing Msg World", get_channel=lambda cid: heart_ch if cid == 601 else None)
    w_cog = make_cog(WorldSystem, FakeBot())

    recreated = await w_cog.refresh_heart_message(guild)
    assert recreated is heart_ch.sent_msgs[0]
    assert len(heart_ch.sent) == 1
    assert sql("SELECT heart_message_id FROM worlds WHERE guild_id = '9200'") == [(str(recreated.id),)]


async def _noop_coro():
    return None
