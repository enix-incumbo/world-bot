"""Tests for Tier 2.2 hub facilities UI (/build, /craft, /quest) in Pillow & Components V2."""
import ast
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import cogs.building as building_cog
import core.paths
import core.ui_render as ui_render
import services.hub_ui as hub_ui
from cogs.building import BuildingSystem
from cogs.crafting import CraftingSystem
from core.config import load_json
from core.locks import get_entity_lock
from core.paths import BUILDINGS_FILE, CRAFTING_FILE, ITEMS_FILE, QUESTS_FILE
from core.ui_render import SECONDARY_PLATE_CACHE_MAX, clear_plate_cache
from models.player import Player
from services.down import DownStruggleV2View
from services.hub_ui import (
    BUILD_CARD_FILENAME,
    BUILD_CARD_H,
    BUILD_CARD_W,
    CRAFT_CARD_FILENAME,
    CRAFT_CARD_H,
    CRAFT_CARD_W,
    BuildingView,
    CraftingUI,
    PendingQuestView,
    QuestBoardUI,
    build_building_fallback_text,
    build_building_snapshot,
    build_crafting_fallback_text,
    build_crafting_snapshot,
    render_building_card,
    render_crafting_card,
)
from services.ui_v2 import TacticalPanelView
from tests.conftest import GUILD_ID, HUB_ID
from tests.fakes import FakeBot

_V2_FLAG = 1 << 15
_BANNED_EMOJIS = ("🔨", "🏗️", "📦", "🏛️", "📌", "🎉", "💎", "📜", "⏳", "⚔️", "📬", "💰", "🎯", "📊", "✅", "❌")
_BANNED_TOKENS = ("SYS.LOG", "REG.00-149", "[DATA]", "get_uncanny_footer", "COMMISSION ARCHIVES", "CIVIC ARCHITECTURE")


def _extract_payload(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = "card.webp") -> dict:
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
        elif isinstance(item, discord.ui.Select):
            if item.placeholder:
                chunks.append(item.placeholder)
            for opt in item.options:
                chunks.append(opt.label)
                if opt.description:
                    chunks.append(opt.description)
    return "\n".join(chunks)


def _assert_section0_clean(text: str) -> None:
    for em in _BANNED_EMOJIS:
        assert em not in text, f"Forbidden emoji {em!r} in {text!r}"
    for tok in _BANNED_TOKENS:
        assert tok not in text, f"Forbidden token {tok!r} in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"


def _http_exception(status: int = 400, code: int = 50035, message: str = "Cannot convert V1 embed to V2") -> discord.HTTPException:
    resp = SimpleNamespace(status=status, reason="Error")
    return discord.HTTPException(resp, {"code": code, "message": message})


def _make_editable_interaction(interaction_factory, user_id: str = "1", *, channel_id: str = HUB_ID, channel_name: str = "hub"):
    inter = interaction_factory(user_id, channel_id=channel_id, channel_name=channel_name)
    inter.edits = []

    async def _edit_original(**kwargs):
        inter.edits.append(kwargs)

    inter.edit_original_response = _edit_original
    return inter


class _RecordingMessage:
    def __init__(
        self,
        msg_id: int,
        channel,
        *,
        edit_error: Exception | None = None,
        _state: dict | None = None,
        _edits: list[dict] | None = None,
    ):
        self.id = msg_id
        self.channel = channel
        self.edit_error = edit_error
        self.edits = _edits if _edits is not None else []
        self._state = _state if _state is not None else {"deleted": False, "pinned": False, "unpinned": False}

    @property
    def deleted(self) -> bool:
        return self._state["deleted"]

    @deleted.setter
    def deleted(self, value: bool) -> None:
        self._state["deleted"] = value

    @property
    def pinned(self) -> bool:
        return self._state["pinned"]

    @pinned.setter
    def pinned(self, value: bool) -> None:
        self._state["pinned"] = value

    @property
    def unpinned(self) -> bool:
        return self._state["unpinned"]

    @unpinned.setter
    def unpinned(self, value: bool) -> None:
        self._state["unpinned"] = value

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        atts = kwargs.get("attachments") or []
        if atts and isinstance(atts[0], discord.File):
            atts[0].fp.read()
        if self.edit_error is not None:
            raise self.edit_error
        # Match discord.py 2.7.1: Message.edit always returns a new Message instance with the same id.
        return _RecordingMessage(self.id, self.channel, edit_error=self.edit_error, _state=self._state, _edits=self.edits)

    async def delete(self):
        self._state["deleted"] = True

    async def pin(self):
        self._state["pinned"] = True

    async def unpin(self):
        self._state["unpinned"] = True


class _RecordingChannel:
    def __init__(self, channel_id: str = HUB_ID):
        self.id = int(channel_id)
        self.sent: list[dict] = []
        self.sent_messages: list[_RecordingMessage] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        msg = _RecordingMessage(9500 + len(self.sent), self)
        self.sent_messages.append(msg)
        return msg


@pytest.fixture(autouse=True)
def _clean_plate_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# 1. LAYERING, SHARED PLATE CACHE & STATIC SECTION 0 CHECKS
# ==============================================================================


def test_hub_ui_no_local_lru_cache_no_cog_imports_and_shared_plate():
    src = Path(core.paths.BASE_DIR, "services", "hub_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in {"cogs", "functools"}:
                bad_imports.append(f"{node.lineno}: from {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in {"cogs", "functools"}:
                    bad_imports.append(f"{node.lineno}: import {alias.name}")
    assert bad_imports == []

    lru_refs = [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == "lru_cache")
        or (isinstance(node, ast.Attribute) and node.attr == "lru_cache")
    ]
    assert lru_refs == []

    b_snap = build_building_snapshot("[STORAGE]", load_json(BUILDINGS_FILE)["[STORAGE]"], progress=2, max_amount=10, required_mat="[WOOD]")
    render_building_card(b_snap)

    p = Player("100")
    p.nickname = "CacheTester"
    p.inventory = {"[WOOD]": 5}
    c_snap = build_crafting_snapshot(p, load_json(ITEMS_FILE), load_json(CRAFTING_FILE))
    render_crafting_card(c_snap)

    assert len(ui_render._PLATE_CACHE) <= 2
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX

    snaps = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}
    render_building_card(build_building_snapshot("[STORAGE]", {}, progress=10, max_amount=10, required_mat="[WOOD]", is_completed=True))
    render_crafting_card(build_crafting_snapshot(p, load_json(ITEMS_FILE), load_json(CRAFTING_FILE), tab="MATERIAL"))
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snaps


# ==============================================================================
# 2. /build — 1200x500 WEBP, PERSISTENT CUSTOM_IDS & V1->V2 MIGRATION
# ==============================================================================


async def test_build_card_renders_under_construction_and_online():
    b_data = load_json(BUILDINGS_FILE)["[STORAGE]"]
    snap_prog = build_building_snapshot("[STORAGE]", b_data, progress=3, max_amount=10, required_mat="[WOOD]", is_completed=False)
    snap_done = build_building_snapshot(
        "[STORAGE]",
        b_data,
        progress=10,
        max_amount=10,
        required_mat="[WOOD]",
        is_completed=True,
        last_donor="Alice",
        last_donate_qty=7,
    )
    raw_prog = render_building_card(snap_prog)
    raw_done = render_building_card(snap_done)
    assert raw_prog != raw_done
    for raw in (raw_prog, raw_done):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (BUILD_CARD_W, BUILD_CARD_H))
    _assert_section0_clean(build_building_fallback_text(snap_prog))
    _assert_section0_clean(build_building_fallback_text(snap_done))


async def test_building_view_persistence_and_setup_registration():
    buildings_db = load_json(BUILDINGS_FILE)
    registered: list[BuildingView] = []

    class _RecorderBot(FakeBot):
        def add_view(self, view):
            registered.append(view)

        async def add_cog(self, cog):
            pass

    await building_cog.setup(_RecorderBot())
    assert len(registered) == len(buildings_db)

    for view, b_name in zip(registered, buildings_db.keys(), strict=True):
        assert isinstance(view, discord.ui.LayoutView)
        assert view.is_persistent() is True
        expected_ids = [f"build:{b_name}:{suffix}"[:100] for suffix in ("1", "2", "5", "ALL")]
        actual_ids = [btn.custom_id for btn in view.donation_buttons]
        assert actual_ids == expected_ids
        _assert_section0_clean(_collect_text(view))
        payload = _extract_payload(view, file_bytes=b"webp", filename=BUILD_CARD_FILENAME)
        assert payload["flags"] & _V2_FLAG == _V2_FLAG
        assert "content" not in payload and "embeds" not in payload


async def test_building_donation_replaces_legacy_embed_and_updates_db_message_id(make_player, interaction, sql):
    await make_player("1", nickname="Builder", inventory={"[WOOD]": 10})
    ch = _RecordingChannel(HUB_ID)
    legacy_msg = _RecordingMessage(4444, ch, edit_error=_http_exception(400))
    sql(
        "INSERT INTO server_buildings (guild_id, building_name, current_progress, is_completed, building_message_id) VALUES (?, '[STORAGE]', 0, 0, '4444')",
        (GUILD_ID,),
    )

    view = BuildingView(GUILD_ID, "[STORAGE]", "[WOOD]", 10)
    i = interaction("1")
    i.message = legacy_msg
    i.channel = ch
    await view._handle_donation(i, 2)

    assert legacy_msg.deleted is True
    assert len(ch.sent_messages) == 1
    replacement = ch.sent_messages[0]
    assert replacement.pinned is True
    assert sql("SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE building_name = '[STORAGE]'") == [
        (2, 0, str(replacement.id))
    ]
    assert (await Player.create("1")).inventory["[WOOD]"] == 8

    # Completing donation edits in place, disables all buttons while keeping custom_ids, and unpins
    i_done = interaction("1")
    i_done.message = replacement
    i_done.channel = ch
    await view._handle_donation(i_done, "ALL")

    assert replacement.unpinned is True
    assert sql("SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE building_name = '[STORAGE]'") == [
        (10, 1, None)
    ]
    final_view = replacement.edits[-1]["view"]
    assert isinstance(final_view, BuildingView)
    assert final_view.is_finished() is True
    assert all(btn.disabled for btn in final_view.donation_buttons)
    assert [btn.custom_id for btn in final_view.donation_buttons] == [
        f"build:[STORAGE]:{s}" for s in ("1", "2", "5", "ALL")
    ]
    # Global singleton (no _cache_key) must NOT be stopped on completion
    assert view.is_finished() is False
    done_payload = _extract_payload(final_view, file_bytes=b"webp", filename=BUILD_CARD_FILENAME)
    assert done_payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in done_payload and "embeds" not in done_payload


async def test_building_completion_stops_scoped_view_only(make_player, interaction, sql):
    await make_player("1", nickname="Builder", inventory={"[WOOD]": 5})
    ch = _RecordingChannel(HUB_ID)
    msg = _RecordingMessage(888, ch)
    sql(
        "INSERT INTO server_buildings (guild_id, building_name, current_progress, is_completed, building_message_id) VALUES (?, '[STORAGE]', 8, 0, '888')",
        (GUILD_ID,),
    )

    scoped_view = BuildingView(GUILD_ID, "[STORAGE]", "[WOOD]", 10)
    scoped_view._cache_key = 888
    i = interaction("1")
    i.message = msg
    i.channel = ch
    await scoped_view._handle_donation(i, "ALL")

    assert scoped_view.is_finished() is True
    assert msg.unpinned is True
    assert msg.edits[-1]["view"].is_finished() is True


async def test_build_slash_on_conflict_preserves_concurrent_progress_and_fetch_errors(make_player, interaction, sql, monkeypatch):
    await make_player("1", nickname="Architect", inventory={"[WOOD]": 4})
    cog = BuildingSystem(bot=None)

    # 1. Concurrent donation completes building while sent_msg.pin() is in flight
    async def _send_with_concurrent_completion(*args, **kwargs):
        msg = _RecordingMessage(7001, _RecordingChannel(HUB_ID))

        async def _pin_with_race():
            sql(
                "INSERT OR REPLACE INTO server_buildings (guild_id, building_name, current_progress, is_completed, building_message_id) VALUES (?, '[STORAGE]', 10, 1, NULL)",
                (GUILD_ID,),
            )

        msg.pin = _pin_with_race
        return msg

    monkeypatch.setattr(building_cog, "send_building_site", _send_with_concurrent_completion)
    i_done = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.build_slash.callback(cog, i_done, "[STORAGE]")
    assert sql("SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE building_name = '[STORAGE]'") == [
        (10, 1, None)
    ]

    # 2. Concurrent partial donation while sent_msg.pin() is in flight keeps new progress
    sql("UPDATE server_buildings SET current_progress = 1, is_completed = 0, building_message_id = NULL WHERE building_name = '[STORAGE]'")

    async def _send_with_concurrent_donation(*args, **kwargs):
        msg = _RecordingMessage(7002, _RecordingChannel(HUB_ID))

        async def _pin_with_race():
            sql(
                "UPDATE server_buildings SET current_progress = 6 WHERE guild_id = ? AND building_name = '[STORAGE]'",
                (GUILD_ID,),
            )

        msg.pin = _pin_with_race
        return msg

    monkeypatch.setattr(building_cog, "send_building_site", _send_with_concurrent_donation)
    i_prog = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.build_slash.callback(cog, i_prog, "[STORAGE]")
    assert sql("SELECT current_progress, is_completed, building_message_id FROM server_buildings WHERE building_name = '[STORAGE]'") == [
        (6, 0, "7002")
    ]

    # 3. fetch_message transient 503/429 propagates without creating a duplicate site
    sent_calls = 0

    async def _spy_send(*args, **kwargs):
        nonlocal sent_calls
        sent_calls += 1
        return _RecordingMessage(7003 + sent_calls, _RecordingChannel(HUB_ID))

    monkeypatch.setattr(building_cog, "send_building_site", _spy_send)
    for err_status in (429, 503):
        i_err = interaction("1", channel_id=HUB_ID, channel_name="hub")

        async def _fail_fetch(_mid, _st=err_status):
            raise _http_exception(_st, 0, f"HTTP {_st}")

        i_err.channel.fetch_message = _fail_fetch
        with pytest.raises(discord.HTTPException) as exc_info:
            await cog.build_slash.callback(cog, i_err, "[STORAGE]")
        assert exc_info.value.status == err_status
    assert sent_calls == 0

    # 4. fetch_message 404 / NotFound recreates the site
    i_404 = interaction("1", channel_id=HUB_ID, channel_name="hub")

    async def _not_found(_mid):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10008, "message": "Unknown Message"})

    i_404.channel.fetch_message = _not_found
    await cog.build_slash.callback(cog, i_404, "[STORAGE]")
    assert sent_calls == 1


async def test_building_donation_render_failure_fallback_and_network_error_propagates(make_player, interaction, sql, monkeypatch):
    await make_player("1", nickname="Builder", inventory={"[WOOD]": 5})
    ch = _RecordingChannel(HUB_ID)
    msg = _RecordingMessage(777, ch)
    view = BuildingView(GUILD_ID, "[STORAGE]", "[WOOD]", 10)

    monkeypatch.setattr(hub_ui, "render_building_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("render boom")))
    i_fb = interaction("1")
    i_fb.message = msg
    i_fb.channel = ch
    await view._handle_donation(i_fb, 1)
    assert msg.edits[-1]["attachments"] == []
    assert "[UNDER CONSTRUCTION]" in _collect_text(msg.edits[-1]["view"])

    # Network error from edit must NOT be swallowed by render try/except
    msg_net = _RecordingMessage(778, ch, edit_error=_http_exception(503, 0, "Service Unavailable"))
    i_net = interaction("1")
    i_net.message = msg_net
    i_net.channel = ch
    with pytest.raises(discord.HTTPException):
        await view._handle_donation(i_net, 1)


async def test_build_slash_sends_v2_card_and_persists_message_id(make_player, interaction, sql):
    await make_player("1", nickname="Architect", inventory={"[WOOD]": 4})
    cog = BuildingSystem(bot=None)
    i = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.build_slash.callback(cog, i, "[STORAGE]")

    assert [m.kind for m in i.sent] == ["defer", "followup"]
    sent = i.sent[1]
    assert sent.content is None and sent.embed is None
    assert isinstance(sent.view, BuildingView)
    assert sent.file.filename == BUILD_CARD_FILENAME


# ==============================================================================
# 3. /craft — 1200x675 WEBP, 1 SELECT + 1 [CRAFT] + TOGGLES
# ==============================================================================


async def test_craft_card_renders_empty_recipe_and_material_tabs(make_player):
    items_db = load_json(ITEMS_FILE)
    crafting_db = load_json(CRAFTING_FILE)

    p_empty = await make_player("201", nickname="EmptyCrafter", inventory={})
    snap_empty = build_crafting_snapshot(p_empty, items_db, crafting_db, tab="CRAFTING")
    raw_empty = render_crafting_card(snap_empty)
    with Image.open(io.BytesIO(raw_empty)) as im:
        assert (im.format, im.size) == ("WEBP", (CRAFT_CARD_W, CRAFT_CARD_H))
    _assert_section0_clean(build_crafting_fallback_text(snap_empty))

    p_ready = await make_player("202", nickname="Smith", inventory={"[WOOD]": 18 * 9, "[STONE]": 2})
    snap_ready = build_crafting_snapshot(p_ready, items_db, crafting_db, tab="CRAFTING", selected_recipe="[WOODEN_SWORD]")
    snap_miss = build_crafting_snapshot(p_ready, items_db, crafting_db, tab="CRAFTING", selected_recipe="[ALPHA_FANG_BLADE]")
    snap_mat = build_crafting_snapshot(p_ready, items_db, crafting_db, tab="MATERIAL")

    raw_ready = render_crafting_card(snap_ready)
    raw_miss = render_crafting_card(snap_miss)
    raw_mat = render_crafting_card(snap_mat)
    assert len({raw_empty, raw_ready, raw_miss, raw_mat}) == 4
    for raw in (raw_ready, raw_miss, raw_mat):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (CRAFT_CARD_W, CRAFT_CARD_H))
    _assert_section0_clean(build_crafting_fallback_text(snap_ready))
    _assert_section0_clean(build_crafting_fallback_text(snap_mat))


async def test_crafting_ui_controls_select_toggle_and_craft_flow(make_player, interaction, monkeypatch):
    items_db = load_json(ITEMS_FILE)
    crafting_db = load_json(CRAFTING_FILE)
    await make_player("210", nickname="ForgeUser", inventory={"[WOOD]": 5, "[STONE]": 2})
    player = await Player.create("210")

    view = CraftingUI("210", items_db, crafting_db, player=player, selected_recipe="[WOODEN_SWORD]")
    assert isinstance(view, discord.ui.LayoutView)

    selects = [item for item in view.walk_children() if isinstance(item, discord.ui.Select)]
    buttons = [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]
    assert len(selects) == 1
    assert [b.label for b in buttons] == ["[CRAFT]", "[CRAFTING]", "[MATERIAL]"]
    _assert_section0_clean(_collect_text(view))

    payload = _extract_payload(view, file_bytes=b"fake-webp", filename=CRAFT_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload

    # Select recipe switches in place
    i_sel = _make_editable_interaction(interaction, "210")
    i_sel.data = {"values": ["[STONE_SWORD]"]}
    await view.recipe_select.callback(i_sel)
    assert [m.kind for m in i_sel.sent] == ["defer"]
    assert i_sel.edits[0]["view"].selected_recipe == "[STONE_SWORD]"
    assert i_sel.edits[0]["attachments"][0].filename == CRAFT_CARD_FILENAME

    # Toggle to [MATERIAL] tab -> only toggle buttons
    i_mat = _make_editable_interaction(interaction, "210")
    await view.btn_material.callback(i_mat)
    mat_view = i_mat.edits[0]["view"]
    assert mat_view.current_tab == "MATERIAL"
    assert [item for item in mat_view.walk_children() if isinstance(item, discord.ui.Select)] == []
    assert [b.label for b in mat_view.walk_children() if isinstance(b, discord.ui.Button)] == ["[CRAFTING]", "[MATERIAL]"]

    # Non-owner rejected
    i_other = _make_editable_interaction(interaction, "999")
    await view.btn_material.callback(i_other)
    assert "does not belong to you" in i_other.text

    # Render error falls back cleanly without breaking craft
    monkeypatch.setattr(hub_ui, "render_crafting_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    i_fb = _make_editable_interaction(interaction, "210")
    await view.craft_button.callback(i_fb)
    assert i_fb.edits[0]["attachments"] == []
    assert "CRAFTED" in _collect_text(i_fb.edits[0]["view"])
    assert i_fb.sent[1].ephemeral is True and isinstance(i_fb.sent[1].view, TacticalPanelView)


async def test_crafting_down_player_releases_lock_before_check(make_player, interaction, monkeypatch):
    items_db = load_json(ITEMS_FILE)
    crafting_db = load_json(CRAFTING_FILE)
    await make_player("215", nickname="DownSmith", hp_current=0.0, status="DOWN", inventory={"[WOOD]": 5})
    player = await Player.create("215")
    view = CraftingUI("215", items_db, crafting_db, player=player, selected_recipe="[WOODEN_SWORD]")

    real_check = hub_ui.check_player_can_act
    lock_states: list[bool] = []

    async def _spy_check(inter, p=None, **kwargs):
        lock_states.append(get_entity_lock("player_215").locked())
        return await real_check(inter, p, **kwargs)

    monkeypatch.setattr(hub_ui, "check_player_can_act", _spy_check)
    i = _make_editable_interaction(interaction, "215")
    await view.craft_button.callback(i)
    assert lock_states == [False]
    assert any(isinstance(m.view, DownStruggleV2View) for m in i.sent)


async def test_craft_slash_checks_building_and_sends_v2_card(make_player, interaction, sql):
    await make_player("220", nickname="Crafter", inventory={"[WOOD]": 3})
    cog = CraftingSystem(bot=None)
    i_miss = interaction("220")
    await cog.craft_slash.callback(cog, i_miss)
    assert "MISSING STRUCTURE" in i_miss.text

    sql("INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[CRAFTING_STATION]', 1)", (GUILD_ID,))
    i_ok = interaction("220")
    await cog.craft_slash.callback(cog, i_ok)
    assert [m.kind for m in i_ok.sent] == ["defer", "followup"]
    assert i_ok.sent[1].content is None and i_ok.sent[1].embed is None
    assert isinstance(i_ok.sent[1].view, CraftingUI)
    assert i_ok.sent[1].file.filename == CRAFT_CARD_FILENAME


# ==============================================================================
# 4. /quest — TacticalPanelView, PendingQuestView & DYNAMIC RESTOCK
# ==============================================================================


@pytest.mark.parametrize(
    ("interval_sec", "expected_label"),
    [
        (10800, "3h"),
        (5400, "1h 30m"),
        (1800, "30m"),
    ],
)
def test_quest_board_reads_restock_interval_dynamically(monkeypatch, interval_sec, expected_label):
    monkeypatch.setattr(hub_ui, "get_config", lambda: {"quest_restock_interval_sec": interval_sec})
    quests_db = load_json(QUESTS_FILE)
    first_q = next(iter(quests_db))

    v_home = QuestBoardUI("1", GUILD_ID, quests_db, mode="HOME", max_stock=2)
    assert isinstance(v_home, TacticalPanelView) and isinstance(v_home, discord.ui.LayoutView)
    home_text = _collect_text(v_home)
    _assert_section0_clean(home_text)
    assert f"every **{expected_label}**" in home_text
    payload = _extract_payload(v_home)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload

    v_avail = QuestBoardUI(
        "1",
        GUILD_ID,
        quests_db,
        mode="AVAILABLE",
        max_stock=2,
        available_rows=[{"quest_name": first_q, "amount": 2}],
    )
    avail_text = _collect_text(v_avail)
    _assert_section0_clean(avail_text)
    assert f"every **{expected_label}**" in avail_text
    assert v_avail.accept_select is not None


async def test_quest_board_navigation_pending_accept_and_decline(make_player, interaction, sql):
    await make_player("301", nickname="Hero")
    quests_db = load_json(QUESTS_FILE)
    first_q = next(iter(quests_db))
    sql("INSERT INTO guild_quests (guild_id, quest_name, amount) VALUES (?, ?, 2)", (GUILD_ID, first_q))

    board = QuestBoardUI("301", GUILD_ID, quests_db, mode="HOME", max_stock=2)

    # Non-owner rejected
    i_other = interaction("999")
    await board.btn_available.callback(i_other)
    assert "does not belong to you" in i_other.text

    # Available quests view
    i_av = interaction("301")
    await board.btn_available.callback(i_av)
    assert i_av.sent[-1].embed is None and i_av.sent[-1].content is None
    assert isinstance(i_av.sent[-1].view, QuestBoardUI)
    assert first_q in _collect_text(i_av.sent[-1].view)

    # Pending quest invite -> Accept sets status = 1 and returns to V2 QuestBoardUI
    sql("INSERT INTO player_quests (user_id, quest_name, progress, status, shared_by) VALUES ('301', ?, 0, 0, 'Ally')", (first_q,))
    i_prog = interaction("301")
    await board.btn_progress.callback(i_prog)
    pend_view = i_prog.sent[-1].view
    assert isinstance(pend_view, PendingQuestView) and isinstance(pend_view, TacticalPanelView)
    _assert_section0_clean(_collect_text(pend_view))

    i_acc = interaction("301")
    await pend_view.btn_accept.callback(i_acc)
    assert sql("SELECT status FROM player_quests WHERE user_id = '301' AND quest_name = ?", (first_q,)) == [(1,)]
    assert i_acc.sent[0].embed is None and isinstance(i_acc.sent[0].view, QuestBoardUI)

    # Active quest view shows progress
    i_act = interaction("301")
    await board.btn_progress.callback(i_act)
    act_view = i_act.sent[-1].view
    assert isinstance(act_view, QuestBoardUI) and act_view.mode == "ACTIVE"
    _assert_section0_clean(_collect_text(act_view))
    assert first_q in _collect_text(act_view)

    # Decline deletes pending row
    sql("UPDATE player_quests SET status = 0 WHERE user_id = '301' AND quest_name = ?", (first_q,))
    i_dec = interaction("301")
    await PendingQuestView("301", GUILD_ID, first_q, quests_db, shared_by="Ally").btn_reject.callback(i_dec)
    assert sql("SELECT * FROM player_quests WHERE user_id = '301' AND quest_name = ?", (first_q,)) == []
    assert i_dec.sent[0].embed is None and isinstance(i_dec.sent[0].view, QuestBoardUI)
