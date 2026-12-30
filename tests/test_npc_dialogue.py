"""Tests for the reusable NPC Dialogue Box (Pillow + VT323 + Components V2)."""
import io

import discord
import pytest
from PIL import Image

import cogs.npc as npc_cog
import cogs.player as player_cog
from cogs.npc import NpcInteractionView, NpcSystem
from services.npc_dialogue import (
    DIALOGUE_FILENAME,
    DIALOGUE_H,
    DIALOGUE_W,
    DialogueBeat,
    NpcCutsceneNextButton,
    NpcCutsceneView,
    NpcDialogueBoxView,
    NpcInteractStepView,
    _get_dialogue_base_plate,
    _get_narrator_base_plate,
    build_npc_reply_beats,
    clean_dialogue_text,
    clear_cutscene_progress,
    render_npc_dialogue_card,
    resolve_dialogue_backdrop_path,
    split_dialogue_beats,
    tokenize_narrator_runs,
)
from services.ui_v2 import TacticalPanelView
from tests.conftest import GUILD_ID, HUB_ID
from tests.fakes import FakeChannel, FakeMessage


@pytest.fixture(autouse=True)
def _reset_cutscene_state():
    clear_cutscene_progress()
    player_cog._FOREST_POLL_SENT.clear()
    yield
    clear_cutscene_progress()
    player_cog._FOREST_POLL_SENT.clear()


@pytest.mark.parametrize(
    "portrait",
    [None, "aria_neutral", "aria_panic", "aria_smug", "aria_sad", "does_not_exist"],
)
def test_render_npc_dialogue_card_dimensions_and_portraits(portrait):
    beat = DialogueBeat(
        speaker="???" if portrait is None else "ARIA",
        text="W-wah!! Those tags floating above your heads... you're [PLAYERS], aren't you?!",
        portrait=portrait,
    )
    webp = render_npc_dialogue_card(beat, has_next=True)
    with Image.open(io.BytesIO(webp)) as img:
        assert img.format == "WEBP"
        assert img.size == (DIALOGUE_W, DIALOGUE_H)


def test_render_npc_dialogue_card_has_next_and_long_text():
    short = DialogueBeat(speaker="ARIA", text="Hello there.", portrait="aria_neutral")
    with_arrow = render_npc_dialogue_card(short, has_next=True)
    without_arrow = render_npc_dialogue_card(short, has_next=False)
    assert with_arrow != without_arrow

    long_beat = DialogueBeat(
        speaker="ARIA",
        text=" ".join(["fragmented reality stitched around the [HEART]"] * 8),
        portrait="aria_neutral",
    )
    webp = render_npc_dialogue_card(long_beat, has_next=False)
    with Image.open(io.BytesIO(webp)) as img:
        assert img.format == "WEBP"
        assert img.size == (DIALOGUE_W, DIALOGUE_H)


def test_dialogue_base_plate_cache_is_bounded_and_isolated():
    assert _get_dialogue_base_plate.cache_info().maxsize <= 2
    path = resolve_dialogue_backdrop_path()
    plate = _get_dialogue_base_plate(path)
    assert plate.size == (DIALOGUE_W, DIALOGUE_H)
    assert plate.mode == "RGBA"
    snapshot = plate.tobytes()

    b1 = render_npc_dialogue_card(DialogueBeat("???", "First", None), has_next=True)
    b2 = render_npc_dialogue_card(DialogueBeat("ARIA", "Second", "aria_panic"), has_next=False)
    assert b1 != b2
    assert _get_dialogue_base_plate(path).tobytes() == snapshot


def test_clean_and_split_dialogue_text_strips_markdown_and_non_bmp():
    raw = "\"**Hmph! Well, OBVIOUSLY! I wasn't scared! Bleh! 😝**\""
    assert clean_dialogue_text(raw) == "Hmph! Well, OBVIOUSLY! I wasn't scared! Bleh!"

    long_text = (
        "Sentence one is moderately long and sets up the scene inside the sanctuary. "
        "Sentence two continues explaining the leylines and warning the player carefully. "
        "Sentence three wraps everything up cleanly."
    )
    beats = split_dialogue_beats("ARIA", long_text, portrait="aria_neutral", max_chars=120)
    assert len(beats) >= 2
    assert all(b.speaker == "ARIA" and b.portrait == "aria_neutral" for b in beats)


def test_build_npc_reply_beats_maps_aria_expressions():
    opt = {
        "value": "res_calm",
        "response_narrative": "*Aria sniffs once and smirks at {nickname}.*",
        "response_dialogue": "\"**Hmph! I was just testing your reflexes! Bleh! 😝**\"",
    }
    beats = build_npc_reply_beats("[GUIDE]", "Aria", opt, "KAIROS")
    assert len(beats) == 2
    assert beats[0].is_narrator is True and beats[0].portrait is None
    assert "KAIROS" in beats[0].text and "KAIROS" in beats[0].highlight_terms
    assert beats[1].speaker == "ARIA" and "😝" not in beats[1].text
    assert beats[1].portrait == "aria_smug"


def test_narrator_card_renders_1200x500_webp_and_caches_plate():
    assert _get_narrator_base_plate.cache_info().maxsize <= 2
    path = resolve_dialogue_backdrop_path()
    plate = _get_narrator_base_plate(path)
    assert plate.size == (DIALOGUE_W, DIALOGUE_H)
    assert plate.mode == "RGBA"
    snapshot = plate.tobytes()

    beat = DialogueBeat(
        speaker="",
        text="Aria glances at KAIROS in the [HUB], holding 100% HP beside Ember Hound.",
        highlight_terms=("KAIROS",),
    )
    w_next = render_npc_dialogue_card(beat, has_next=True)
    w_end = render_npc_dialogue_card(beat, has_next=False)
    assert w_next != w_end
    with Image.open(io.BytesIO(w_next)) as img:
        assert img.format == "WEBP"
        assert img.size == (DIALOGUE_W, DIALOGUE_H)
    assert _get_narrator_base_plate(path).tobytes() == snapshot


def test_tokenize_narrator_runs_highlights_entities_and_keeps_common_words_italic():
    sample = (
        "Aria relaxes slightly beside KAIROS in the [HUB] on the stone floor, "
        "holding a Stone Sword and Ember Hound with 0.0 HP via /interact and `Custom`."
    )
    runs = tokenize_narrator_runs(sample, extra_terms=("KAIROS",))
    upright_chunks = [txt for txt, up in runs if up]
    italic_text = "".join(txt for txt, up in runs if not up)

    for expected in ("Aria", "KAIROS", "[HUB]", "Stone Sword", "Ember Hound", "0.0 HP", "/interact", "Custom"):
        assert any(expected in chunk for chunk in upright_chunks), f"Missing upright token: {expected}"
    assert "relaxes slightly" in italic_text
    assert "stone floor" in italic_text


async def test_aria_hub_cutscene_advances_forward_in_place_and_spawns_poll_once(make_player, interaction, sql):
    await make_player("1", nickname="KAIROS")
    await make_player("2", nickname="LYRA")
    hub = FakeChannel(HUB_ID)
    msg = FakeMessage(777, hub)

    v0 = NpcCutsceneView("aria_intro", GUILD_ID, next_step=1, speaker="???")
    assert isinstance(v0, discord.ui.LayoutView)
    assert v0.is_persistent()
    buttons = [
        item.item if isinstance(item, discord.ui.DynamicItem) else item
        for item in v0.walk_children()
        if isinstance(item, (discord.ui.Button, discord.ui.DynamicItem))
    ]
    assert len(buttons) == 1 and "NEXT" in buttons[0].label

    total_steps = len(player_cog.ARIA_INTRO_BEATS) - 1
    # Advance through all beats (alternating two registered players on the shared scene)
    for step in range(1, total_steps + 1):
        uid = "1" if step % 2 == 1 else "2"
        btn = NpcCutsceneNextButton("aria_intro", GUILD_ID, step)
        inter = interaction(uid, channel_id=HUB_ID, channel_name="hub")
        inter.channel = hub
        inter.message = msg
        await btn.callback(inter)

    assert len(msg.edits) == total_steps
    for edit in msg.edits:
        assert edit["attachments"][0].filename == DIALOGUE_FILENAME
        assert isinstance(edit["view"], NpcCutsceneView)
    # Final beat has no NEXT button left
    final_buttons = [
        item for item in msg.edits[-1]["view"].walk_children()
        if isinstance(item, (discord.ui.Button, discord.ui.DynamicItem))
    ]
    assert final_buttons == []
    # Help V2 TacticalPanelView + ForestUnlockView posted once (zero embed/content)
    assert len(hub.sent) == 2
    assert all(m.embed is None and m.content is None for m in hub.sent)
    assert sum(1 for m in hub.sent if isinstance(m.view, player_cog.ForestUnlockView)) == 1
    assert sum(1 for m in hub.sent if isinstance(m.view, TacticalPanelView)) == 1

    # Duplicate click on an already-passed step is ignored cleanly
    dup = interaction("2", channel_id=HUB_ID, channel_name="hub")
    dup.channel = hub
    dup.message = msg
    await NpcCutsceneNextButton("aria_intro", GUILD_ID, 2).callback(dup)
    assert len(msg.edits) == total_steps
    assert len(hub.sent) == 2


async def test_interact_opens_v2_and_steps_in_place_to_next_dropdown(make_player, interaction, sql, monkeypatch):
    await make_player("1", nickname="KAIROS")
    sql("INSERT INTO unlocked_npcs (guild_id, npc_name) VALUES (?, '[GUIDE]')", (GUILD_ID,))

    thread = FakeChannel("55555")
    thread.archived = False
    thread.add_user = lambda user: _noop_coro()

    hub = FakeChannel(HUB_ID)
    hub.create_thread = lambda **kwargs: _return_coro(thread)
    monkeypatch.setattr(npc_cog.discord, "TextChannel", FakeChannel)

    cog = NpcSystem(bot=None)
    i = interaction("1", channel_id=HUB_ID, channel_name="hub")
    i.guild.get_channel = lambda cid: hub if str(cid) == HUB_ID else None

    await cog.interact_slash.callback(cog, i, "[GUIDE]")
    assert len(thread.sent) == 1
    first_msg = thread.sent[0]
    assert isinstance(first_msg.view, NpcInteractionView)
    assert isinstance(first_msg.view, discord.ui.LayoutView)
    assert first_msg.embed is None and first_msg.content is None
    assert first_msg.file.filename == DIALOGUE_FILENAME

    select = next(item for item in first_msg.view.walk_children() if isinstance(item, discord.ui.Select))
    assert select.custom_id.startswith(f"npc_sel:{GUILD_ID}:1:[GUIDE]")

    # Choose opt_intro -> narrative beat with forward-only NEXT ▸ button
    msg_obj = FakeMessage(888, thread)
    select._values = ["opt_intro"]
    i_sel = interaction("1", channel_id="55555", channel_name="guide-kairos", client=None)
    i_sel.channel = thread
    i_sel.message = msg_obj
    await select.callback(i_sel)

    assert len(msg_obj.edits) == 1
    step_view = msg_obj.edits[0]["view"]
    assert isinstance(step_view, NpcInteractStepView)
    assert isinstance(step_view, discord.ui.LayoutView)
    step_btns = [item for item in step_view.walk_children() if isinstance(item, discord.ui.Button)]
    assert len(step_btns) == 1 and "NEXT" in step_btns[0].label

    # Click NEXT ▸ -> final spoken beat + next dropdown on the SAME message
    i_next = interaction("1", channel_id="55555", channel_name="guide-kairos", client=None)
    i_next.channel = thread
    i_next.message = msg_obj
    await step_view.btn_next.callback(i_next)

    assert len(msg_obj.edits) == 2
    final_view = msg_obj.edits[1]["view"]
    assert isinstance(final_view, NpcInteractionView)
    assert len(thread.sent) == 1  # zero extra messages spammed


async def test_blacklisted_player_receives_v2_dialogue_refusal(make_player, interaction, sql):
    await make_player("1", nickname="BRUTE")
    sql("INSERT INTO unlocked_npcs (guild_id, npc_name) VALUES (?, '[GUIDE]')", (GUILD_ID,))
    sql("INSERT INTO npc_blacklist (guild_id, npc_name, user_id, timestamp) VALUES (?, '[GUIDE]', '1', 0)", (GUILD_ID,))

    cog = NpcSystem(bot=None)
    i = interaction("1", channel_id=HUB_ID, channel_name="hub")
    await cog.interact_slash.callback(cog, i, "[GUIDE]")

    assert [m.kind for m in i.sent] == ["defer", "followup"]
    followup = i.sent[1]
    assert isinstance(followup.view, NpcDialogueBoxView)
    assert isinstance(followup.view, discord.ui.LayoutView)
    assert followup.embed is None and followup.content is None
    assert followup.file.filename == DIALOGUE_FILENAME


async def test_aria_hub_beat0_render_failure_keeps_next_button_and_unlocks_forest(
    make_player, interaction, sql, monkeypatch
):
    import services.npc_dialogue as dlg_mod

    await make_player("1", nickname="KAIROS")
    hub = FakeChannel(HUB_ID)
    orig_sleep = player_cog.asyncio.sleep

    async def no_sleep(seconds):
        await orig_sleep(0)

    monkeypatch.setattr(player_cog.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(player_cog, "render_npc_dialogue_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(dlg_mod, "render_npc_dialogue_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))

    await player_cog.trigger_aria_hub_sequence(None, hub, GUILD_ID)
    assert len(hub.sent) == 1
    assert sql("SELECT aria_intro_done FROM worlds") == [(2,)]
    v0 = hub.sent[0].view
    assert isinstance(v0, NpcCutsceneView)
    assert any(isinstance(item, discord.ui.TextDisplay) for item in v0.walk_children())
    assert any(isinstance(item, discord.ui.DynamicItem) for item in v0.walk_children())

    msg = FakeMessage(901, hub)
    total_steps = len(player_cog.ARIA_INTRO_BEATS) - 1
    for step in range(1, total_steps + 1):
        inter = interaction("1", channel_id=HUB_ID, channel_name="hub")
        inter.channel = hub
        inter.message = msg
        await NpcCutsceneNextButton("aria_intro", GUILD_ID, step).callback(inter)

    # Even with Pillow failing on every beat, NEXT ▸ stays interactive and unlocks Forest once
    assert len(msg.edits) == total_steps
    for edit in msg.edits:
        assert isinstance(edit["view"], NpcCutsceneView)
        assert any(isinstance(item, discord.ui.TextDisplay) for item in edit["view"].walk_children())
    non_cutscene = [m for m in hub.sent if not isinstance(m.view, NpcCutsceneView)]
    assert len(non_cutscene) == 2
    assert all(m.embed is None and m.content is None for m in non_cutscene)
    assert sum(1 for m in non_cutscene if isinstance(m.view, player_cog.ForestUnlockView)) == 1
    assert sum(1 for m in non_cutscene if isinstance(m.view, TacticalPanelView)) == 1


async def test_aria_hub_send_failure_keeps_aria_intro_retryable(sql, monkeypatch):
    sql("UPDATE worlds SET aria_intro_done = 1")
    hub = FakeChannel(HUB_ID)
    orig_sleep = player_cog.asyncio.sleep

    async def no_sleep(seconds):
        await orig_sleep(0)

    async def failing_send(*args, **kwargs):
        raise RuntimeError("discord 500")

    monkeypatch.setattr(player_cog.asyncio, "sleep", no_sleep)
    hub.send = failing_send

    await player_cog.trigger_aria_hub_sequence(None, hub, GUILD_ID)
    assert sql("SELECT aria_intro_done FROM worlds") == [(1,)]


async def test_npc_dialogue_select_blocks_rapid_double_click(make_player, interaction, sql):
    await make_player("1", nickname="KAIROS")
    sql("INSERT INTO unlocked_npcs (guild_id, npc_name) VALUES (?, '[GUIDE]')", (GUILD_ID,))

    thread = FakeChannel("55555")
    msg = FakeMessage(889, thread)
    view = NpcInteractionView(
        GUILD_ID,
        "1",
        "[GUIDE]",
        "start",
        [
            {
                "value": "opt_intro",
                "label": "Hi",
                "response_narrative": "*Aria waves.*",
                "response_dialogue": "\"Hello!\"",
                "next_state": "node_intro",
            }
        ],
        "KAIROS",
        speaker="ARIA",
    )
    select = next(item for item in view.walk_children() if isinstance(item, discord.ui.Select))
    select._values = ["opt_intro"]

    i1 = interaction("1", channel_id="55555", channel_name="guide-kairos", client=None)
    i1.channel = thread
    i1.message = msg
    i2 = interaction("1", channel_id="55555", channel_name="guide-kairos", client=None)
    i2.channel = thread
    i2.message = msg

    await select.callback(i1)
    await select.callback(i2)
    assert len(msg.edits) == 1


async def test_aria_attack_incident_is_idempotent_under_duplicate_calls(make_player, interaction, sql):
    await make_player("1", nickname="BRUTE")
    hub = FakeChannel(HUB_ID)
    inter = interaction("1", channel_id="55555", channel_name="guide-brute")
    inter.guild.get_channel = lambda cid: hub if str(cid) == HUB_ID else None

    await npc_cog.handle_aria_attack_incident(inter, GUILD_ID, "1", "BRUTE", "[GUIDE]")
    await npc_cog.handle_aria_attack_incident(inter, GUILD_ID, "1", "BRUTE", "[GUIDE]")
    assert len(hub.sent) == 1
    assert isinstance(hub.sent[0].view, NpcDialogueBoxView)


async def _noop_coro():
    return None


async def _return_coro(value):
    return value
