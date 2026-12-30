"""Tests for Tier 2.1 Pillow cards and Components V2 UI (/inventory, /storage, /info)."""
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

import core.paths
import core.ui_render as ui_render
import services.inventory_ui as inv_ui
from cogs.inventory import Inventory
from core.config import load_json
from core.locks import get_entity_lock
from core.paths import ITEMS_FILE
from core.ui_render import (
    COL_ATK_RED,
    COL_DEF_BLUE,
    SECONDARY_PLATE_CACHE_MAX,
    clear_plate_cache,
)
from models.player import Player
from services.down import DownStruggleV2View
from services.inventory_ui import (
    INFO_CARD_FILENAME,
    INFO_CARD_H,
    INFO_CARD_W,
    INVENTORY_CARD_FILENAME,
    INVENTORY_CARD_H,
    INVENTORY_CARD_W,
    INVENTORY_TABS,
    STORAGE_CARD_FILENAME,
    STORAGE_CARD_H,
    STORAGE_CARD_W,
    STORAGE_TABS,
    InventoryCardView,
    StorageCardView,
    StorageTransferModal,
    build_inventory_fallback_text,
    build_inventory_snapshot,
    build_item_info_fallback_text,
    build_item_info_snapshot,
    build_storage_fallback_text,
    build_storage_snapshot,
    render_inventory_card,
    render_item_info_card,
    render_storage_card,
)
from services.ui_v2 import SingleCardView
from tests.conftest import GUILD_ID, HUB_ID

_V2_FLAG = 1 << 15
_BANNED_EMOJIS = ("🎒", "🛡️", "⚔️", "💎", "🪙", "📥", "📤", "🔍", "🧪", "🗑️", "🔥", "💀")
_BANNED_TOKENS = ("SYS.LOG", "STORAGE SYSTEM", "EQUIPMENT MATRIX", "CURRENCY REGISTRY", "REG.00-149", "[DATA]")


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


def _make_editable_interaction(interaction_factory, user_id: str = "1", *, channel_id: str = HUB_ID, channel_name: str = "hub"):
    inter = interaction_factory(user_id, channel_id=channel_id, channel_name=channel_name)
    inter.edits = []

    async def _edit_original(**kwargs):
        inter.edits.append(kwargs)

    inter.edit_original_response = _edit_original
    return inter


def _count_close_pixels(img: Image.Image, target_rgba: tuple[int, int, int, int], tol: int = 24) -> int:
    rgb = img.convert("RGB")
    tr, tg, tb = target_rgba[:3]
    count = 0
    for r, g, b in rgb.get_flattened_data():
        if abs(r - tr) <= tol and abs(g - tg) <= tol and abs(b - tb) <= tol:
            count += 1
    return count


def _full_standard_inventory() -> dict[str, int]:
    return {"[WOODEN_SWORD]": 12}


def _full_material_inventory() -> dict[str, int]:
    return {"[WOOD]": 18 * 9}


@pytest.fixture(autouse=True)
def _clean_plate_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# 1. LAYERING, SHARED PLATE CACHE & SECTION 0 STATIC CHECKS
# ==============================================================================


def test_inventory_ui_no_local_lru_cache_no_cog_imports_and_shared_plate():
    src = Path(core.paths.BASE_DIR, "services", "inventory_ui.py").read_text(encoding="utf-8")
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

    used_names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    for required in ("get_cached_plate", "TIER_COLORS", "clean_item_name", "draw_icon"):
        assert required in used_names

    items_db = load_json(ITEMS_FILE)
    p = Player("100")
    p.nickname = "CacheTester"
    p.inventory = {"[STONE_SWORD]": 1, "[WOOD]": 12, "[ESSENCE]": 500}
    inv_snap = build_inventory_snapshot(p, items_db)
    stg_snap = build_storage_snapshot(p, items_db)
    info_snap = build_item_info_snapshot(p, "[STONE_SWORD]", items_db)

    render_inventory_card(inv_snap, "INVENTORY")
    render_storage_card(stg_snap, "STANDARD")
    render_item_info_card(info_snap)

    assert len(ui_render._PLATE_CACHE) <= 2
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX

    snaps = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}
    for tab in INVENTORY_TABS:
        render_inventory_card(inv_snap, tab)
    for tab in STORAGE_TABS:
        render_storage_card(stg_snap, tab, status_note="Deposited +1x WOOD into [STORAGE].")
    render_item_info_card(build_item_info_snapshot(p, "[ANCIENT_ROOT_BLADE]", items_db))
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snaps


# ==============================================================================
# 2. /inventory — 4 TABS, EMPTY/FULL (12/12, 18/18), SELECT & FALLBACK
# ==============================================================================


async def test_inventory_four_tabs_empty_and_full_render_and_fallback(make_player):
    items_db = load_json(ITEMS_FILE)

    p_empty = await make_player("101", nickname="EmptyVessel", inventory={}, storage={}, equipped={})
    empty_snap = build_inventory_snapshot(p_empty, items_db)
    assert len(empty_snap["standard_slots"]) == 0
    assert len(empty_snap["material_slots"]) == 0

    rendered_empty: dict[str, bytes] = {}
    for tab in INVENTORY_TABS:
        raw = render_inventory_card(empty_snap, tab)
        rendered_empty[tab] = raw
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (INVENTORY_CARD_W, INVENTORY_CARD_H))
        _assert_section0_clean(build_inventory_fallback_text(empty_snap, tab))
    assert len(set(rendered_empty.values())) == 4

    p_full = await make_player(
        "102",
        nickname="A" * 24,
        inventory={
            **_full_standard_inventory(),
            **_full_material_inventory(),
            "[ESSENCE]": 98765,
        },
        equipped={
            "[MAIN-HAND]": "[ANCIENT_ROOT_BLADE]",
            "[OFF-HAND]": "[REINFORCED_WOODEN_SHIELD]",
            "[HEAD]": "[REINFORCED_WOODEN_HELMET]",
            "[BODY]": "[REINFORCED_WOODEN_CHESTPLATE]",
            "[ARMS]": "[REINFORCED_WOODEN_GLOVES]",
            "[LEGS]": "[REINFORCED_WOODEN_LEGGINGS]",
            "[FEET]": "[REINFORCED_WOODEN_BOOTS]",
        },
        bonus_atk=4,
        bonus_def=2,
    )
    full_snap = build_inventory_snapshot(p_full, items_db)
    assert len(full_snap["standard_slots"]) == 12
    assert len(full_snap["material_slots"]) == 18
    assert all(slot["is_full"] for slot in full_snap["material_slots"])

    for tab in INVENTORY_TABS:
        raw = render_inventory_card(full_snap, tab)
        assert raw != rendered_empty[tab]
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (INVENTORY_CARD_W, INVENTORY_CARD_H))
        fb = build_inventory_fallback_text(full_snap, tab)
        _assert_section0_clean(fb)
        if tab == "INVENTORY":
            assert "12 / 12" in fb
        elif tab == "MATERIAL":
            assert "18 / 18" in fb and "[FULL]" in fb
        elif tab == "CURRENCIES":
            assert "98,765" in fb


async def test_inventory_card_view_single_select_switch_owner_and_error_isolation(make_player, interaction, monkeypatch):
    await make_player("110", nickname="TabsUser", inventory={"[STONE_SWORD]": 1, "[WOOD]": 9, "[ESSENCE]": 250})
    view = InventoryCardView("110", "INVENTORY")
    assert isinstance(view, discord.ui.LayoutView)

    selects = [item for item in view.walk_children() if isinstance(item, discord.ui.Select)]
    assert len(selects) == 1
    assert [opt.value for opt in selects[0].options] == list(INVENTORY_TABS)
    assert [opt.label for opt in selects[0].options] == [f"[{t}]" for t in INVENTORY_TABS]
    _assert_section0_clean(_collect_text(view))

    payload = _extract_payload(view, file_bytes=b"fake-webp", filename=INVENTORY_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload

    # Non-owner rejected
    i_other = interaction("999")
    i_other.data = {"values": ["EQUIPMENT"]}
    await selects[0].callback(i_other)
    assert "does not belong to you" in i_other.text

    # Owner switches tab -> defer happens BEFORE render -> edit_original_response in place
    real_render = inv_ui.render_inventory_card
    defer_during_render: list[bool] = []
    i_ok = _make_editable_interaction(interaction, "110")
    i_ok.data = {"values": ["MATERIAL"]}
    monkeypatch.setattr(
        inv_ui,
        "render_inventory_card",
        lambda *a, **kw: (defer_during_render.append(i_ok.response.is_done()), real_render(*a, **kw))[1],
    )
    await selects[0].callback(i_ok)
    assert defer_during_render == [True]
    assert [m.kind for m in i_ok.sent] == ["defer"]
    assert len(i_ok.edits) == 1
    assert isinstance(i_ok.edits[0]["view"], InventoryCardView)
    assert i_ok.edits[0]["view"].current_tab == "MATERIAL"
    assert i_ok.edits[0]["attachments"][0].filename == INVENTORY_CARD_FILENAME

    # Render failure -> V2 TextDisplay fallback with zero attachments
    monkeypatch.setattr(inv_ui, "render_inventory_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("render boom")))
    i_fb = _make_editable_interaction(interaction, "110")
    i_fb.data = {"values": ["CURRENCIES"]}
    await selects[0].callback(i_fb)
    assert i_fb.edits[0]["attachments"] == []
    assert "[CURRENCIES]" in _collect_text(i_fb.edits[0]["view"])

    # Network error on edit_original_response MUST NOT be swallowed by the render try/except
    monkeypatch.setattr(inv_ui, "render_inventory_card", real_render)
    i_net = _make_editable_interaction(interaction, "110")
    i_net.data = {"values": ["EQUIPMENT"]}

    async def _fail_edit(**_kw):
        raise discord.HTTPException(SimpleNamespace(status=503, reason="Service Unavailable"), {"code": 0, "message": "down"})

    i_net.edit_original_response = _fail_edit
    with pytest.raises(discord.HTTPException):
        await selects[0].callback(i_net)


# ==============================================================================
# 3. /storage — 2 TABS, EMPTY/FULL, DEPOSIT/WITHDRAW MODAL & GUARDS
# ==============================================================================


async def test_storage_two_tabs_empty_and_full_render_and_view_serialization(make_player):
    items_db = load_json(ITEMS_FILE)

    p_empty = await make_player("201", nickname="VaultEmpty", inventory={"[ESSENCE]": 500}, storage={})
    empty_snap = build_storage_snapshot(p_empty, items_db)
    raw_std_e = render_storage_card(empty_snap, "STANDARD")
    raw_mat_e = render_storage_card(empty_snap, "MATERIAL")
    assert raw_std_e != raw_mat_e
    for raw in (raw_std_e, raw_mat_e):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (STORAGE_CARD_W, STORAGE_CARD_H))
    _assert_section0_clean(build_storage_fallback_text(empty_snap, "STANDARD"))
    _assert_section0_clean(build_storage_fallback_text(empty_snap, "MATERIAL"))

    # Empty storage + only [ESSENCE] in inventory -> ONLY tab Select (ESSENCE excluded from DEPOSIT)
    v_only_tab = StorageCardView(p_empty, items_db, current_tab="STANDARD")
    assert isinstance(v_only_tab, discord.ui.LayoutView)
    assert v_only_tab.deposit_select is None
    assert v_only_tab.withdraw_select is None
    assert [opt.value for opt in v_only_tab.tab_select.options] == list(STORAGE_TABS)
    _assert_section0_clean(_collect_text(v_only_tab))

    p_full = await make_player(
        "202",
        nickname="VaultFull",
        inventory={"[STONE_SWORD]": 1, "[WOOD]": 9, "[ESSENCE]": 100},
        storage={**_full_standard_inventory(), **_full_material_inventory()},
    )
    full_snap = build_storage_snapshot(p_full, items_db)
    assert len(full_snap["standard_slots"]) == 12
    assert len(full_snap["material_slots"]) == 18

    raw_std_f = render_storage_card(full_snap, "STANDARD", status_note="Deposited +1x STONE SWORD into [STORAGE].")
    raw_mat_f = render_storage_card(full_snap, "MATERIAL")
    assert raw_std_f != raw_std_e and raw_mat_f != raw_mat_e
    for raw in (raw_std_f, raw_mat_f):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (STORAGE_CARD_W, STORAGE_CARD_H))
    assert "12 / 12" in build_storage_fallback_text(full_snap, "STANDARD")
    assert "18 / 18" in build_storage_fallback_text(full_snap, "MATERIAL")

    # Full storage view with 3 ActionRows (tab + deposit + withdraw) must serialize cleanly as V2
    v_full = StorageCardView(p_full, items_db, current_tab="STANDARD", status_note="OK")
    assert v_full.deposit_select is not None and v_full.withdraw_select is not None
    assert all(opt.value != "[ESSENCE]" for opt in v_full.deposit_select.options)
    payload = _extract_payload(v_full, file_bytes=raw_std_f, filename=STORAGE_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload


async def test_storage_modal_deposit_withdraw_and_guards(make_player, interaction, sql, monkeypatch):
    sql(
        "INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[STORAGE]', 1)",
        (GUILD_ID,),
    )
    await make_player(
        "210",
        nickname="Mover",
        inventory={"[WOOD]": 5, "[STONE_SWORD]": 1, "[ESSENCE]": 50},
        storage={"[PEBBLE]": 2},
    )
    items_db = load_json(ITEMS_FILE)
    p = await Player.create("210")

    # Select DEPOSIT in MATERIAL tab opens StorageTransferModal
    view_mat = StorageCardView(p, items_db, current_tab="MATERIAL")
    assert view_mat.deposit_select is not None and view_mat.withdraw_select is not None
    i_open = _make_editable_interaction(interaction, "210")
    i_open.data = {"values": ["[WOOD]"]}
    await view_mat.deposit_select.callback(i_open)
    assert len(i_open.sent) == 1 and i_open.sent[0].kind == "send_modal"
    modal = i_open.sent[0].modal
    assert isinstance(modal, StorageTransferModal)
    assert modal.mode == "DEPOSIT" and modal.item_name == "[WOOD]" and modal.current_tab == "MATERIAL"

    # Submit valid DEPOSIT -> DB updated, defer -> edit_original_response in place with storage.webp
    modal.qty_input._value = "3"
    i_dep = _make_editable_interaction(interaction, "210")
    await modal.on_submit(i_dep)
    assert [m.kind for m in i_dep.sent] == ["defer"]
    assert len(i_dep.edits) == 1
    assert i_dep.edits[0]["attachments"][0].filename == STORAGE_CARD_FILENAME
    p_after = await Player.create("210")
    assert p_after.inventory["[WOOD]"] == 2
    assert p_after.storage["[WOOD]"] == 3

    # Submit WITHDRAW -> DB updated and card refreshed in place
    wd_modal = StorageTransferModal("210", "[WOOD]", "WITHDRAW", 3, current_tab="MATERIAL")
    wd_modal.qty_input._value = "2"
    i_wd = _make_editable_interaction(interaction, "210")
    await wd_modal.on_submit(i_wd)
    p_after2 = await Player.create("210")
    assert p_after2.inventory["[WOOD]"] == 4
    assert p_after2.storage["[WOOD]"] == 1

    # Invalid qty & ESSENCE deposit & wrong zone rejected
    bad_qty = StorageTransferModal("210", "[WOOD]", "DEPOSIT", 4, current_tab="MATERIAL")
    bad_qty.qty_input._value = "abc"
    i_bad = _make_editable_interaction(interaction, "210")
    await bad_qty.on_submit(i_bad)
    assert "valid whole number" in i_bad.text

    ess_modal = StorageTransferModal("210", "[ESSENCE]", "DEPOSIT", 50, current_tab="STANDARD")
    ess_modal.qty_input._value = "1"
    i_ess = _make_editable_interaction(interaction, "210")
    await ess_modal.on_submit(i_ess)
    assert "soul-bound" in i_ess.text

    i_zone = _make_editable_interaction(interaction, "210", channel_id="999999", channel_name="forest")
    bad_zone = StorageTransferModal("210", "[WOOD]", "DEPOSIT", 1, current_tab="MATERIAL")
    bad_zone.qty_input._value = "1"
    await bad_zone.on_submit(i_zone)
    assert "WRONG ZONE" in i_zone.text

    # Render failure on modal submit keeps DB change and falls back to V2 TextDisplay
    monkeypatch.setattr(inv_ui, "render_storage_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    fb_modal = StorageTransferModal("210", "[WOOD]", "DEPOSIT", 4, current_tab="MATERIAL")
    fb_modal.qty_input._value = "1"
    i_fb = _make_editable_interaction(interaction, "210")
    await fb_modal.on_submit(i_fb)
    assert i_fb.edits[0]["attachments"] == []
    assert "Deposited +1x WOOD into [STORAGE]." in _collect_text(i_fb.edits[0]["view"])


async def test_storage_modal_down_player_releases_lock_before_check_player_can_act(
    make_player,
    interaction,
    sql,
    monkeypatch,
):
    sql(
        "INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[STORAGE]', 1)",
        (GUILD_ID,),
    )
    await make_player(
        "215",
        nickname="CollapsedMover",
        hp_current=0.0,
        status="DOWN",
        inventory={"[WOOD]": 5},
        storage={"[PEBBLE]": 2},
    )

    real_check = inv_ui.check_player_can_act
    lock_states: list[bool] = []

    async def _spy_check(inter, player=None, **kwargs):
        lock_states.append(get_entity_lock("player_215").locked())
        return await real_check(inter, player, **kwargs)

    monkeypatch.setattr(inv_ui, "check_player_can_act", _spy_check)

    modal = StorageTransferModal("215", "[WOOD]", "DEPOSIT", 5, current_tab="MATERIAL")
    modal.qty_input._value = "2"
    inter = _make_editable_interaction(interaction, "215")
    await modal.on_submit(inter)

    assert lock_states == [False]
    assert any(isinstance(m.view, DownStruggleV2View) for m in inter.sent)
    p_after = await Player.create("215")
    assert p_after.inventory == {"[WOOD]": 5}
    assert p_after.storage == {"[PEBBLE]": 2}


# ==============================================================================
# 4. /info — MULTI-TYPE, SEMANTIC COLORS (ATK RED, DEF BLUE) & FALLBACK
# ==============================================================================


async def test_item_info_multi_type_dimensions_and_semantic_colors(make_player):
    items_db = load_json(ITEMS_FILE)
    p = await make_player(
        "301",
        nickname="Inspector",
        inventory={
            "[WOODEN_SWORD]": 1,
            "[ANCIENT_ROOT_BLADE]": 1,
            "[REINFORCED_WOODEN_CHESTPLATE]": 1,
            "[HEALTH_POTION]": 3,
            "[ROOT_CORE]": 2,
            "[ESSENCE]": 750,
        },
        storage={"[WOODEN_SWORD]": 1},
        equipped={"[MAIN-HAND]": "[ANCIENT_ROOT_BLADE]"},
    )

    test_items = (
        "[WOODEN_SWORD]",
        "[ANCIENT_ROOT_BLADE]",
        "[REINFORCED_WOODEN_CHESTPLATE]",
        "[HEALTH_POTION]",
        "[ROOT_CORE]",
        "[ESSENCE]",
        "[MYSTERY_RELIC]",
    )
    rendered: dict[str, bytes] = {}
    for item_name in test_items:
        snap = build_item_info_snapshot(p, item_name, items_db)
        raw = render_item_info_card(snap)
        rendered[item_name] = raw
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (INFO_CARD_W, INFO_CARD_H))
        _assert_section0_clean(build_item_info_fallback_text(snap))

    # Distinct tiers produce distinct images
    assert rendered["[WOODEN_SWORD]"] != rendered["[ANCIENT_ROOT_BLADE]"]

    # Weapon card must contain clear ATK red (#F05252) and DEF blue (#4B8EFF) accents
    with Image.open(io.BytesIO(rendered["[ANCIENT_ROOT_BLADE]"])) as weapon_img:
        assert _count_close_pixels(weapon_img, COL_ATK_RED) > 250
        assert _count_close_pixels(weapon_img, COL_DEF_BLUE) > 150


# ==============================================================================
# 5. END-TO-END COG COMMANDS (/inventory, /storage, /info, /discard)
# ==============================================================================


async def test_cog_slash_commands_defer_v2_and_fallback(make_player, interaction, sql, monkeypatch):
    sql(
        "INSERT INTO server_buildings (guild_id, building_name, is_completed) VALUES (?, '[STORAGE]', 1)",
        (GUILD_ID,),
    )
    await make_player(
        "401",
        nickname="CogTester",
        inventory={"[STONE_SWORD]": 1, "[WOOD]": 3, "[ESSENCE]": 100},
        storage={"[PEBBLE]": 2},
    )
    cog = Inventory(bot=None)

    # /inventory
    i_inv = interaction("401")
    await cog.inventory_slash.callback(cog, i_inv)
    assert [m.kind for m in i_inv.sent] == ["defer", "followup"]
    assert i_inv.sent[0].ephemeral is True
    assert i_inv.sent[1].content is None and i_inv.sent[1].embed is None
    assert isinstance(i_inv.sent[1].view, InventoryCardView)
    assert i_inv.sent[1].file.filename == INVENTORY_CARD_FILENAME

    # /storage
    i_stg = interaction("401", channel_id=HUB_ID, channel_name="hub")
    await cog.storage_slash.callback(cog, i_stg)
    assert [m.kind for m in i_stg.sent] == ["defer", "followup"]
    assert isinstance(i_stg.sent[1].view, StorageCardView)
    assert i_stg.sent[1].file.filename == STORAGE_CARD_FILENAME

    # /info
    i_info = interaction("401")
    await cog.info_slash.callback(cog, i_info, "[STONE_SWORD]")
    assert [m.kind for m in i_info.sent] == ["defer", "followup"]
    assert isinstance(i_info.sent[1].view, SingleCardView)
    assert i_info.sent[1].file.filename == INFO_CARD_FILENAME

    # /info fallback V2 when Pillow fails
    monkeypatch.setattr(inv_ui, "render_item_info_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    i_info_fb = interaction("401")
    await cog.info_slash.callback(cog, i_info_fb, "[STONE_SWORD]")
    assert isinstance(i_info_fb.sent[1].view, SingleCardView)
    assert not hasattr(i_info_fb.sent[1], "file")
    assert "STONE SWORD" in _collect_text(i_info_fb.sent[1].view)

    # /info unowned refused before defer
    i_miss = interaction("401")
    await cog.info_slash.callback(cog, i_miss, "[IRON_SWORD]")
    assert "do not own" in i_miss.text

    # /discard regression check (lock preserved)
    i_disc = interaction("401")
    await cog.discard_slash.callback(cog, i_disc, "[WOOD]", 2)
    assert (await Player.create("401")).inventory["[WOOD]"] == 1
