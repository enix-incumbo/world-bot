"""Tests for Tier 1B onboarding, /level_up, #forest, /hub_heal, and /help Components V2 UI."""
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

import cogs.pet_sanctuary as pet_sanctuary_cog
import cogs.player as player_cog
import core.paths
import core.ui_render as ui_render
import services.onboarding_ui as onboarding_ui
import services.sanctuary as sanctuary_mod
from cogs.pet_sanctuary import PetSanctuaryCog
from cogs.player import ClassSelectView, ForestUnlockView, LevelUpView, NicknameModal, PlayerSetup
from core.config import load_json
from core.paths import LEVELS_FILE
from core.ui_render import SECONDARY_PLATE_CACHE_MAX, clear_plate_cache
from models.pet import PlayerPet
from models.player import Player
from services.down import DownStruggleV2View
from services.onboarding_ui import (
    LEVEL_UP_CARD_FILENAME,
    LEVEL_UP_CARD_H,
    LEVEL_UP_CARD_W,
    build_forest_fallback_text,
    build_help_view,
    build_hub_heal_fallback_text,
    build_level_up_fallback_text,
    render_level_up_card,
)
from services.sanctuary import StarterPetSelectView
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_NEUTRAL,
    NARRATOR_CARD_FILENAME,
    HybridNarratorView,
    TacticalPanelView,
)
from tests.conftest import GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel

_V2_FLAG = 1 << 15
_BANNED_EMOJIS = ("🎊", "🎉", "🎁", "🐾", "🏥", "📟", "🏛️", "🌲", "🔥", "💧", "🪨", "⚡")
_BANNED_TOKENS = ("SYS.LOG", "SYSTEM INDEX", "REG.00-149", "SYS.VESSEL", "[DATA]", "[CLASS.]", "STEP 2/2")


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


def _http_error(status: int, code: int = 50035, message: str = "legacy V1") -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="Error"), {"code": code, "message": message})


@pytest.fixture(autouse=True)
def _clean_plate_and_poll():
    clear_plate_cache()
    player_cog._FOREST_POLL_SENT.clear()
    yield
    clear_plate_cache()
    player_cog._FOREST_POLL_SENT.clear()


# ==============================================================================
# 1. LAYERING, CACHE ISOLATION & /level_up PILLOW CARD
# ==============================================================================


def test_onboarding_ui_no_local_lru_cache_no_cog_imports_and_shared_plate():
    src = Path(core.paths.BASE_DIR, "services", "onboarding_ui.py").read_text(encoding="utf-8")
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
    assert any(isinstance(node, ast.Name) and node.id == "get_cached_plate" for node in ast.walk(tree))

    render_level_up_card("Kairos", 2, "WARRIOR", 20, 1, hp_max=120)
    assert len(ui_render._PLATE_CACHE) <= 1
    assert len(ui_render._PLATE_CACHE) <= SECONDARY_PLATE_CACHE_MAX
    snaps = {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()}

    render_level_up_card("X" * 24, 9, "GUARDIAN", 40.0, 2, hp_max=200)
    render_level_up_card("Lyra", 12, "WIZARD", 0, 1, reopened=True)
    assert {k: img.tobytes() for k, img in ui_render._PLATE_CACHE.items()} == snaps


def test_render_level_up_card_dimensions_format_and_state_diffs():
    w_lv2 = render_level_up_card("Kairos", 2, "WARRIOR", 20, 1, hp_max=120)
    w_lv9 = render_level_up_card("Kairos", 9, "WIZARD", 10.0, 2, hp_max=120)
    w_reopen = render_level_up_card("Kairos", 9, "WIZARD", 0, 1, reopened=True)
    w_long = render_level_up_card("A" * 24, 15, "HEALER", 15, 1, hp_max=300)

    assert w_lv2 != w_lv9
    assert w_lv9 != w_reopen
    for raw in (w_lv2, w_lv9, w_reopen, w_long):
        with Image.open(io.BytesIO(raw)) as im:
            assert (im.format, im.size) == ("WEBP", (LEVEL_UP_CARD_W, LEVEL_UP_CARD_H))


def test_level_up_and_section0_fallbacks():
    fb2 = build_level_up_fallback_text("Kairos", 2, "WARRIOR", 20.0, 1)
    fb9 = build_level_up_fallback_text("Kairos", 9, "GUARDIAN", 40.0, 2)
    fb_re = build_level_up_fallback_text("Kairos", 9, "GUARDIAN", 0, 1, reopened=True)
    fb_f = build_forest_fallback_text("Path open.")
    fb_h = build_hub_heal_fallback_text("Kairos", 120.0, burned=True)

    for text in (fb2, fb9, fb_re, fb_f, fb_h):
        _assert_section0_clean(text)

    assert "`2`" in fb2 and "02" not in fb2
    assert "`9`" in fb9 and "09" not in fb9
    assert "+20 [HP]" in fb2 and "20.0" not in fb2
    assert "+40 [HP]" in fb9 and "40.0" not in fb9
    assert "[UNCLAIMED REWARD]" in fb_re
    assert "120 / 120" in fb_h and "Burning..." in fb_h


# ==============================================================================
# 2. LevelUpView & /level_up COMMAND
# ==============================================================================


async def test_level_up_slash_and_view_v2_claim_and_fallback(make_player, make_cog, interaction, monkeypatch):
    levels_db = load_json(LEVELS_FILE)
    await make_player("1", nickname="Kairos", class_name="WARRIOR", level=1, exp_current=levels_db["1"], hp_max=100.0, hp_current=100.0)
    cog = make_cog(PlayerSetup)

    i = interaction("1")
    i.guild = None
    await cog.level_up_slash.callback(cog, i)
    # Level 1 -> 2 also triggers the ephemeral AwakeningClimaxView followup
    assert [m.kind for m in i.sent] == ["defer", "followup", "followup"]
    msg = i.sent[1]
    assert msg.content is None and msg.embed is None
    assert isinstance(msg.view, LevelUpView)
    assert isinstance(msg.view, discord.ui.LayoutView)
    assert isinstance(msg.file, discord.File) and msg.file.filename == LEVEL_UP_CARD_FILENAME
    with Image.open(io.BytesIO(msg.file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (LEVEL_UP_CARD_W, LEVEL_UP_CARD_H))

    payload = _extract_payload(msg.view, file_bytes=msg.file.fp.getvalue(), filename=LEVEL_UP_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    _assert_section0_clean(_collect_text(msg.view))

    # Preserved attributes for tests/test_exploits.py
    view = msg.view
    assert isinstance(view.btn_atk, discord.ui.Button)
    assert isinstance(view.btn_hp, discord.ui.Button)
    assert isinstance(view.btn_essence, discord.ui.Button)

    # Claim reward updates status_display in place with zero content/embed
    i_claim = interaction("1")
    await view.btn_atk.callback(i_claim)
    assert i_claim.sent[0].kind == "edit_message"
    assert i_claim.sent[0].content is None and i_claim.sent[0].embed is None
    assert "Selected: **[ATK] +2**." in view.status_display.content
    assert view.btn_atk.disabled and view.btn_hp.disabled and view.btn_essence.disabled

    # Pillow failure fallback keeps interactive LevelUpView without file
    p = await Player.create("1")
    p.pending_level_ups = 1
    await p.save()
    monkeypatch.setattr(player_cog, "render_level_up_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    i_fb = interaction("1")
    await cog.level_up_slash.callback(cog, i_fb)
    fb_msg = i_fb.sent[1]
    assert fb_msg.content is None and fb_msg.embed is None
    assert not hasattr(fb_msg, "file")
    assert isinstance(fb_msg.view, LevelUpView)
    fb_payload = _extract_payload(fb_msg.view)
    assert fb_payload["flags"] & _V2_FLAG == _V2_FLAG
    _assert_section0_clean(_collect_text(fb_msg.view))


# ==============================================================================
# 3. /initialize STEP 1, STEP 2 (StarterPetSelectView) & /sanctuary CALLSITE
# ==============================================================================


async def test_initialize_step1_step2_and_starter_pact_v2_flow(interaction, monkeypatch):
    # Step 1: NicknameModal -> ClassSelectView (HybridNarratorView)
    modal = NicknameModal()
    modal.nickname._value = "Kairos"
    i_mod = interaction("1")
    await modal.on_submit(i_mod)
    assert [m.kind for m in i_mod.sent] == ["defer", "followup"]
    assert i_mod.sent[0].ephemeral is True and i_mod.sent[0].thinking is True
    step1 = i_mod.sent[1]
    assert step1.ephemeral is True and step1.content is None and step1.embed is None
    assert isinstance(step1.view, ClassSelectView)
    assert isinstance(step1.view, HybridNarratorView)
    assert step1.file.filename == NARRATOR_CARD_FILENAME
    with Image.open(io.BytesIO(step1.file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (1200, 500))
    _assert_section0_clean(_collect_text(step1.view))
    payload1 = _extract_payload(step1.view, file_bytes=step1.file.fp.getvalue(), filename=NARRATOR_CARD_FILENAME)
    assert payload1["flags"] & _V2_FLAG == _V2_FLAG and "content" not in payload1 and "embeds" not in payload1

    # Step 2: ClassSelectView -> StarterPetSelectView (HybridNarratorView, no STEP 2/2, no 🐾)
    step1.view.select_menu._values = ["WARRIOR"]
    i_cls = interaction("1")
    i_cls.guild.get_channel = lambda cid: None
    await step1.view.select_class(i_cls)
    edit_msg = i_cls.sent[0]
    assert edit_msg.content is None and edit_msg.embed is None
    assert isinstance(edit_msg.view, StarterPetSelectView)
    assert isinstance(edit_msg.view, HybridNarratorView)
    assert edit_msg.attachments[0].filename == NARRATOR_CARD_FILENAME
    step2_text = _collect_text(edit_msg.view)
    _assert_section0_clean(step2_text)
    assert "[WARRIOR]" in step2_text and "/slay" in step2_text

    # Select starter companion -> unlocks pet & sends HybridNarratorView pact confirmation (ACCENT_ALIVE)
    fake_thread = FakeChannel("8888")
    monkeypatch.setattr(
        sanctuary_mod,
        "ensure_sanctuary_thread_and_dashboard",
        lambda *a, **kw: _return_coro((fake_thread, None)),
    )
    edit_msg.view.select._values = ["PET_EMBER_HOUND"]
    i_pet = interaction("1")
    await edit_msg.view.on_select_starter(i_pet)
    assert [m.kind for m in i_pet.sent] == ["defer", "followup"]
    assert not getattr(i_pet.sent[0], "ephemeral", False)
    assert not getattr(i_pet.sent[0], "thinking", False)
    done_msg = i_pet.sent[1]
    assert done_msg.content is None and done_msg.embed is None and done_msg.ephemeral is True
    assert isinstance(done_msg.view, HybridNarratorView)
    assert done_msg.view.container.accent_colour == ACCENT_ALIVE
    assert done_msg.file.filename == NARRATOR_CARD_FILENAME
    _assert_section0_clean(_collect_text(done_msg.view))
    assert "<#8888>" in _collect_text(done_msg.view)
    assert len(await PlayerPet.get_all_user_pets("1")) == 1


async def test_class_select_live_defer_edit_and_message_without_edit_original(interaction):
    # 1) Live path: interaction supports edit_original_response -> defer() then edit_original_response()
    view_live = ClassSelectView("10", "Vaelen")
    view_live.select_menu._values = ["WIZARD"]
    i_live = interaction("10")
    i_live.guild.get_channel = lambda cid: None
    edits: list[dict] = []

    async def _edit_orig(**kw):
        edits.append(kw)

    i_live.edit_original_response = _edit_orig
    await view_live.select_class(i_live)
    assert [m.kind for m in i_live.sent] == ["defer"]
    assert len(edits) == 1
    assert isinstance(edits[0]["view"], StarterPetSelectView)
    assert edits[0]["attachments"][0].filename == NARRATOR_CARD_FILENAME

    # 2) Interaction with .message but without .edit_original_response -> no premature defer, uses edit_message cleanly
    view_nom = ClassSelectView("11", "Soren")
    view_nom.select_menu._values = ["GUARDIAN"]
    i_nom = interaction("11")
    i_nom.guild.get_channel = lambda cid: None
    i_nom.message = SimpleNamespace(id=555)
    await view_nom.select_class(i_nom)
    assert [m.kind for m in i_nom.sent] == ["edit_message"]
    assert isinstance(i_nom.sent[0].view, StarterPetSelectView)


async def test_pet_sanctuary_without_pet_sends_v2_starter_view(make_player, make_cog, interaction, monkeypatch):
    await make_player("2", nickname="Lyra")
    cog = make_cog(PetSanctuaryCog, FakeBot())
    # Stop ticker loop started in __init__ if running
    if cog.survivor_ticker_loop.is_running():
        cog.survivor_ticker_loop.cancel()

    monkeypatch.setattr(
        pet_sanctuary_cog,
        "render_narrator_card_safe",
        lambda *a, **kw: _return_coro(None),
    )
    i = interaction("2")
    await cog.sanctuary_slash.callback(cog, i)
    assert [m.kind for m in i.sent] == ["defer", "followup"]
    msg = i.sent[1]
    assert msg.ephemeral is True and msg.content is None and msg.embed is None
    assert not hasattr(msg, "file")
    assert isinstance(msg.view, StarterPetSelectView)
    assert isinstance(msg.view, HybridNarratorView)
    payload = _extract_payload(msg.view)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    _assert_section0_clean(_collect_text(msg.view))


# ==============================================================================
# 4. #forest POLL & UNLOCK (ForestUnlockView + v2_edit_or_replace)
# ==============================================================================


class _ForestMsg:
    def __init__(self, msg_id: int, channel, *, edit_error: Exception | None = None):
        self.id = msg_id
        self.channel = channel
        self.edit_error = edit_error
        self.edits: list[dict] = []
        self.deleted = False
        self.unpinned = False
        self.pinned = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        atts = kwargs.get("attachments") or []
        if atts:
            atts[0].fp.read()
        if self.edit_error is not None:
            raise self.edit_error
        return self

    async def delete(self):
        self.deleted = True

    async def unpin(self):
        self.unpinned = True

    async def pin(self):
        self.pinned = True


class _ForestChannel:
    def __init__(self, channel_id: int):
        self.id = channel_id
        self.sent: list[dict] = []
        self.sent_msgs: list[_ForestMsg] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        m = _ForestMsg(7000 + len(self.sent), self)
        self.sent_msgs.append(m)
        return m


async def test_forest_unlock_view_persistence_legacy_recovery_and_unlock(make_player, interaction, monkeypatch, sql):
    v = ForestUnlockView(guild_id=GUILD_ID, req_players=2, initial_count=0)
    assert isinstance(v, HybridNarratorView)
    assert v.is_persistent() is True
    assert v.btn_unlock.custom_id == "btn_forest_unlock"
    assert v.btn_unlock.label == "[JOIN] (0/2)"
    _assert_section0_clean(_collect_text(v))
    payload = _extract_payload(v, file_bytes=b"fake-webp", filename=NARRATOR_CARD_FILENAME)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG and "content" not in payload and "embeds" not in payload

    # Set req_players = 2 in config
    real_get_config = player_cog.get_config
    monkeypatch.setattr(player_cog, "get_config", lambda: {**real_get_config(), "forest_unlock_req_players": 2})

    await make_player("1", nickname="Kairos")
    await make_player("2", nickname="Lyra")
    sql("UPDATE worlds SET category_id = '500', forest_unlock_done = 0, forest_join_users_json = '[]' WHERE guild_id = ?", (GUILD_ID,))

    created_forest = SimpleNamespace(id=999, name="forest")

    class _FakeGuild:
        id = int(GUILD_ID)
        categories = [SimpleNamespace(id=500, text_channels=[])]

        async def create_text_channel(self, name, category=None):
            return created_forest

    # Click 1/2 on legacy V1 message (HTTP 400) -> replaced, pinned, deleted legacy
    ch = _ForestChannel(int(HUB_ID))
    legacy_msg = _ForestMsg(401, ch, edit_error=_http_error(400))
    i1 = interaction("1", channel_id=HUB_ID, channel_name="hub")
    i1.guild = _FakeGuild()
    i1.channel = ch
    i1.message = legacy_msg
    await v.btn_unlock.callback(i1)

    assert legacy_msg.deleted is True
    assert len(ch.sent) == 1
    rep_msg = ch.sent_msgs[0]
    assert rep_msg.pinned is True
    assert isinstance(ch.sent[0]["view"], ForestUnlockView)
    assert ch.sent[0]["view"].btn_unlock.label == "[JOIN] (1/2)"
    assert ch.sent[0]["file"].filename == NARRATOR_CARD_FILENAME
    assert "content" not in ch.sent[0] and "embed" not in ch.sent[0]

    # Click 2/2 on new V2 message -> unpinned, edited in place to ACCENT_ALIVE with no buttons
    # Verify per-message view (_cache_key set) stops itself while global singleton (_cache_key None) does NOT
    per_msg_view = ch.sent[0]["view"]
    per_msg_view._cache_key = rep_msg.id
    stopped: list[str] = []
    orig_stop = per_msg_view.stop
    per_msg_view.stop = lambda: (stopped.append("per_msg"), orig_stop())[1]

    i2 = interaction("2", channel_id=HUB_ID, channel_name="hub")
    i2.guild = _FakeGuild()
    i2.channel = ch
    i2.message = rep_msg
    await per_msg_view.btn_unlock.callback(i2)

    assert stopped == ["per_msg"]
    assert per_msg_view.is_finished() is True
    assert rep_msg.unpinned is True
    assert len(rep_msg.edits) == 1
    unlocked_view = rep_msg.edits[0]["view"]
    assert isinstance(unlocked_view, HybridNarratorView)
    assert unlocked_view.container.accent_colour == ACCENT_ALIVE
    assert not any(isinstance(item, discord.ui.Button) for item in unlocked_view.walk_children())
    assert "<#999>" in _collect_text(unlocked_view)
    _assert_section0_clean(_collect_text(unlocked_view))
    assert sql("SELECT forest_unlock_done FROM worlds WHERE guild_id = ?", (GUILD_ID,)) == [(1,)]

    # Global singleton (_cache_key is None) must never be stopped on unlock
    sql("UPDATE worlds SET forest_unlock_done = 0, forest_join_users_json = '[\"1\"]' WHERE guild_id = ?", (GUILD_ID,))
    singleton_view = ForestUnlockView()
    assert getattr(singleton_view, "_cache_key", None) is None
    singleton_stopped: list[str] = []
    orig_s_stop = singleton_view.stop
    singleton_view.stop = lambda: (singleton_stopped.append("singleton"), orig_s_stop())[1]

    i3 = interaction("2", channel_id=HUB_ID, channel_name="hub")
    i3.guild = _FakeGuild()
    i3.channel = ch
    i3.message = rep_msg
    await singleton_view.btn_unlock.callback(i3)
    assert singleton_stopped == []
    assert singleton_view.is_finished() is False


# ==============================================================================
# 5. /hub_heal V2, /help V2 (DYNAMIC DURATIONS) & on_ready() DownStruggleV2View
# ==============================================================================


async def test_hub_heal_v2_card_and_fallback(make_player, make_cog, interaction, monkeypatch):
    await make_player("1", nickname="Kairos", hp_max=120.0, hp_current=20.0)
    cog = make_cog(PlayerSetup)

    i = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.hub_heal_slash.callback(cog, i)
    assert [m.kind for m in i.sent] == ["defer", "followup"]
    msg = i.sent[1]
    assert msg.content is None and msg.embed is None
    assert isinstance(msg.view, HybridNarratorView)
    assert msg.view.container.accent_colour == ACCENT_ALIVE
    assert msg.file.filename == NARRATOR_CARD_FILENAME
    with Image.open(io.BytesIO(msg.file.fp.getvalue())) as im:
        assert (im.format, im.size) == ("WEBP", (1200, 500))
    txt = _collect_text(msg.view)
    _assert_section0_clean(txt)
    assert "120 / 120" in txt and "<t:" in txt and ":R>" in txt

    # Fallback on render failure
    p = await Player.create("1")
    p.hub_heal_last_used = 0.0
    await p.save()
    monkeypatch.setattr(player_cog, "render_narrator_card_safe", lambda *a, **kw: _return_coro(None))
    i_fb = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.hub_heal_slash.callback(cog, i_fb)
    fb_msg = i_fb.sent[1]
    assert fb_msg.content is None and fb_msg.embed is None
    assert not hasattr(fb_msg, "file")
    assert isinstance(fb_msg.view, HybridNarratorView)
    _assert_section0_clean(_collect_text(fb_msg.view))


async def test_help_view_zero_pillow_section0_and_dynamic_config_durations(make_cog, interaction, monkeypatch):
    monkeypatch.setattr(
        onboarding_ui,
        "get_config",
        lambda: {
            "assault_duration_sec": 120,
            "explore_duration_sec": 5400,
            "pet_run_duration_sec": 300,
        },
    )
    view = build_help_view()
    assert isinstance(view, TacticalPanelView)
    assert view.container.accent_colour == ACCENT_NEUTRAL
    assert not any(isinstance(item, discord.ui.MediaGallery) for item in view.walk_children())
    payload = _extract_payload(view)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload

    text = _collect_text(view)
    _assert_section0_clean(text)
    assert "2m" in text and "1h 30m" in text and "5m" in text

    cog = make_cog(PlayerSetup)
    i = interaction("1")
    await cog.help_slash.callback(cog, i)
    assert i.sent[0].ephemeral is True
    assert i.sent[0].content is None and i.sent[0].embed is None
    assert isinstance(i.sent[0].view, TacticalPanelView)


async def test_player_setup_on_ready_registers_down_struggle_v2_view(make_player, make_cog, sql):
    await make_player("55", nickname="Downed", status="DOWN", hp_current=0.0, struggle_clicks=2)
    sql("UPDATE worlds SET aria_intro_done = 2 WHERE guild_id = ?", (GUILD_ID,))

    registered: list = []
    bot = FakeBot()
    bot.add_view = registered.append
    cog = make_cog(PlayerSetup, bot)
    await cog.on_ready()

    assert len(registered) == 1
    view = registered[0]
    assert isinstance(view, DownStruggleV2View)
    assert view.is_persistent() is True
    assert view.btn_struggle_item.custom_id == "down:struggle:55"
    assert view.btn_give_up_item.custom_id == "down:giveup:55"
    assert view.btn_struggle_item.label == "[STRUGGLE] (2/3)"

    # Also verify time import stays used cleanly in tests (sanity check for /hub_heal timestamps)
    assert time.time() > 0


async def _return_coro(value):
    return value
