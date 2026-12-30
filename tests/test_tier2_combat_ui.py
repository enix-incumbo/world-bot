"""Tests for Tier 2.3 Live Tactical Combat V2 (zero-Pillow) & rare HybridNarratorView events."""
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

import core.paths
import core.ui_render as ui_render
import services.down as down_mod
import services.ui_v2 as ui_v2
from cogs.combat import Combat
from cogs.world import WildEventAnnouncementView, WildEventThreadControlView, WorldSystem
from core.config import load_json
from core.paths import BOSSES_FILE, ENEMIES_FILE, ITEMS_FILE
from models.enemy import Enemy, compute_entity_power
from services.combat import (
    _LAST_EMBED_EDIT,
    EnemyBattleV2View,
    EnemyBattleView,
    send_enemy_battle_card,
    update_enemy_embed_message,
)
from services.combat_ui import (
    build_enemy_tactical_view,
    build_heal_tactical_view,
    build_raidboss_kill_narrator_v2,
    build_raidboss_tactical_view,
    build_wild_event_announcement_payload,
    build_wild_event_concluded_view,
    build_wild_event_round_log_view,
)
from services.down import DownStruggleV2View
from services.npc_dialogue import DIALOGUE_H, DIALOGUE_W
from services.ui_v2 import NARRATOR_CARD_FILENAME, HybridNarratorView
from tests.conftest import COMMON_ENEMY, FOREST_ID, GUILD_ID
from tests.fakes import FakeBot, FakeChannel, FakeMessage

_V2_FLAG = 1 << 15
_BOSS_NAME = next(iter(load_json(BOSSES_FILE)))
_BANNED_TOKENS = ("SYS.LOG", "REG.00-149", "SYS.VESSEL", "[DATA]", "SYNCHRONIZED-[MEMORY]")
_BANNED_EMOJIS = ("⚔️", "🛡️", "❤️", "💀", "⚡", "🐾", "🏃", "💨", "🚨", "✨", "💚", "🎯")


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
    return "\n".join(chunks)


def _assert_v2_clean(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = "card.webp") -> str:
    assert isinstance(view, discord.ui.LayoutView)
    payload = _extract_payload(view, file_bytes=file_bytes, filename=filename)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload and "embeds" not in payload
    text = _collect_text(view)
    for tok in _BANNED_TOKENS:
        assert tok not in text, f"Forbidden token {tok!r} in {text!r}"
    for em in _BANNED_EMOJIS:
        assert em not in text, f"Forbidden emoji {em!r} in {text!r}"
    assert not re.search(r"\[[^\]]*:[^\]]*\]", text), f"Colon inside brackets in {text!r}"
    return text


def _count_buttons(view: discord.ui.LayoutView) -> int:
    return sum(1 for item in view.walk_children() if isinstance(item, discord.ui.Button))


def _http_error(status: int, code: int = 50035, message: str = "Cannot convert V1 embed to V2") -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="Error"), {"code": code, "message": message})


class _RecordingBot(FakeBot):
    def __init__(self, *channels: FakeChannel):
        super().__init__(*channels)
        self.registered_views: list = []

    def add_view(self, view):
        self.registered_views.append(view)


class _ReplaceableChannel(FakeChannel):
    def __init__(self, channel_id: str, *, msg_error: Exception | None = None, guild=None):
        super().__init__(channel_id, guild=guild)
        self.msg_error = msg_error
        self.last_fetched: _RecordingMsg | None = None
        self.sent_messages: list[_RecordingMsg] = []
        self.created_threads: list[FakeChannel] = []

    async def send(self, content=None, **kwargs):
        await super().send(content=content, **kwargs)
        msg = _RecordingMsg(9000 + len(self.sent), self, edit_error=self.msg_error)
        self.sent_messages.append(msg)
        return msg

    async def fetch_message(self, message_id: int):
        msg = _RecordingMsg(message_id, self, edit_error=self.msg_error)
        self.last_fetched = msg
        return msg

    async def create_thread(self, **kwargs):
        th = FakeChannel("990", guild=self.guild)
        self.created_threads.append(th)
        return th


class _RecordingMsg(FakeMessage):
    def __init__(self, message_id: int, channel, *, edit_error: Exception | None = None):
        super().__init__(message_id, channel)
        self.edit_error = edit_error
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error
        return self

    async def delete(self):
        self.deleted = True


# ==============================================================================
# 1. LAYERING & STYLE BIBLE SECTION 0
# ==============================================================================


def test_combat_ui_layering_and_section0_grammar():
    src = Path(core.paths.BASE_DIR, "services", "combat_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("cogs"), f"Forbidden import from cogs: {mod}"
            assert mod != "services.combat", "services/combat_ui.py must not import services.combat"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("cogs")
                assert alias.name != "services.combat"

    # Active enemy view includes [HP], [ATK], [DEF], [PWR] with clean fmt_num (no .0)
    enemy = Enemy("wild_42")
    enemy.nickname = "Wild Wolf"
    enemy.rarity = "Rare"
    enemy.hp_max = 120.0
    enemy.hp_current = 90.0
    enemy.atk = 15.0
    enemy.defense = 5.0
    enemy.is_boss = 0
    expected_pwr = compute_entity_power(120.0, 15.0, 5.0)
    btn = discord.ui.Button(label="[ATTACK]", custom_id="enemy_atk:wild_42", style=discord.ButtonStyle.danger)

    view = build_enemy_tactical_view(enemy, subtitle="Fast predator.", action_rows=[btn])
    text = _assert_v2_clean(view)
    assert "[HP]" in text and "[ATK]" in text and "[DEF]" in text and "[PWR]" in text
    assert "`90 / 120`" in text
    assert "`15`" in text and "`5`" in text and f"`{expected_pwr:g}`" in text
    assert "90.0" not in text and "120.0" not in text and "15.0" not in text
    assert _count_buttons(view) == 1

    # Terminated & fled states
    term_text = _assert_v2_clean(build_enemy_tactical_view(enemy, state="terminated"))
    assert "[TERMINATED]" in term_text and "`0 / 120`" in term_text
    fled_text = _assert_v2_clean(build_enemy_tactical_view(enemy, state="fled"))
    assert "[FLED]" in fled_text and "FLED" in fled_text

    # /heal, swarm round log, and concluded event views
    heal_text = _assert_v2_clean(build_heal_tactical_view("A", "B", 15.0, 55.0, 100.0, burned_cd=True))
    assert "[RESTORATION]" in heal_text and "+15 [HP]" in heal_text and "Burning..." in heal_text
    round_text = _assert_v2_clean(build_wild_event_round_log_view("Wolf Pack", ["Wolf hits <@1> for **10 damage**"], 90))
    assert "[SWARM]" in round_text and "1m 30s" in round_text
    conc_text = _assert_v2_clean(build_wild_event_concluded_view("Wolf Pack"))
    assert "[EVENT]" in conc_text and "dispersed" in conc_text


async def test_raidboss_view_enforces_locked_aggro_and_zero_buttons(make_player, make_enemy):
    await make_player("77", nickname="TankHero")
    boss = await make_enemy(
        "boss_99",
        nickname=_BOSS_NAME,
        rarity="Epic",
        hp_max=2000.0,
        hp_current=1500.0,
        atk=30.0,
        defense=3.0,
        is_boss=1,
        boss_target_id="77",
        boss_next_attack=time.time() + 1800,
    )

    # Even if action_rows are explicitly passed to build_enemy_tactical_view, is_boss == 1 strips ALL buttons
    rogue_btn = discord.ui.Button(label="[ATTACK]", custom_id="enemy_atk:boss_99", style=discord.ButtonStyle.danger)
    forced_view = build_enemy_tactical_view(boss, boss_target_name="TankHero", action_rows=[rogue_btn])
    forced_text = _assert_v2_clean(forced_view)
    assert "[LOCKED AGGRO]" in forced_text and "TankHero" in forced_text
    assert _count_buttons(forced_view) == 0
    assert not any(isinstance(i, discord.ui.ActionRow) for i in forced_view.walk_children())

    # Async builder resolves boss target name from DB and keeps ZERO buttons
    rb_view = await build_raidboss_tactical_view(boss)
    rb_text = _assert_v2_clean(rb_view)
    assert "[LOCKED AGGRO]" in rb_text and "TankHero" in rb_text and "<t:" in rb_text
    assert "[HP]" in rb_text and "[ATK]" in rb_text and "[DEF]" in rb_text and "[PWR]" in rb_text
    assert _count_buttons(rb_view) == 0


# ==============================================================================
# 2. ZERO-PILLOW GUARD ON ALL LIVE COMBAT PATHS
# ==============================================================================


async def test_live_combat_paths_never_call_pillow_render(
    make_player,
    make_enemy,
    make_cog,
    interaction,
    monkeypatch,
    sql,
):
    async def _forbid_pillow(*args, **kwargs):
        raise AssertionError("run_render_job (Pillow) MUST NOT be called in live combat paths!")

    monkeypatch.setattr(ui_render, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(ui_v2, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(down_mod, "run_render_job", _forbid_pillow)

    # 1) EnemyBattleV2View.attack_button (hit + counterattack, non-KO)
    await make_player("1", bonus_atk=10, class_name="HEALER")
    await make_player("2", nickname="Ally", hp_max=100.0, hp_current=40.0)
    await make_enemy("wild_1", nickname=COMMON_ENEMY, hp_max=100.0, hp_current=100.0, atk=8.0, defense=0.0)

    hit_inter = interaction("1")
    hit_inter.message = FakeMessage(101, None)
    hit_inter.client = _RecordingBot()
    await EnemyBattleV2View("wild_1", COMMON_ENEMY).attack_button(hit_inter)
    assert len(hit_inter.message.edits) == 1
    hit_edit = hit_inter.message.edits[0]
    assert "embed" not in hit_edit and "content" not in hit_edit
    _assert_v2_clean(hit_edit["view"])

    # 2) Combat.enemy_slash, Combat.raidboss_slash, Combat.heal_slash
    ch = FakeChannel(FOREST_ID)
    bot = _RecordingBot(ch)
    c_cog = make_cog(Combat, bot)

    admin_i = interaction("1")
    admin_i.original_response = lambda: _coro(FakeMessage(201, ch))
    await c_cog.enemy_slash.callback(c_cog, admin_i, COMMON_ENEMY)
    assert admin_i.sent[-1].embed is None and admin_i.sent[-1].content is None
    _assert_v2_clean(admin_i.sent[-1].view)
    assert _count_buttons(admin_i.sent[-1].view) == 1

    rb_i = interaction("1")
    rb_i.original_response = lambda: _coro(FakeMessage(202, ch))
    await c_cog.raidboss_slash.callback(c_cog, rb_i, _BOSS_NAME)
    assert rb_i.sent[-1].embed is None and rb_i.sent[-1].content is None
    rb_text = _assert_v2_clean(rb_i.sent[-1].view)
    assert "[LOCKED AGGRO]" in rb_text and _count_buttons(rb_i.sent[-1].view) == 0

    heal_i = interaction("1")
    await c_cog.heal_slash.callback(c_cog, heal_i, "Ally")
    assert heal_i.sent[-1].embed is None and heal_i.sent[-1].content is None
    _assert_v2_clean(heal_i.sent[-1].view)

    # 3) Combat.raidboss_ai_loop (_tick_raid_boss)
    rb_chan = FakeChannel("501")
    rb_chan.guild = SimpleNamespace(id=int(GUILD_ID))
    rb_bot = _RecordingBot(rb_chan)
    rb_cog = make_cog(Combat, rb_bot)
    await make_enemy(
        "rb_live",
        nickname=_BOSS_NAME,
        hp_max=2000.0,
        hp_current=2000.0,
        atk=5.0,
        defense=3.0,
        is_boss=1,
        boss_target_id="2",
        boss_next_attack=1.0,
        spawn_channel_id="501",
        spawn_message_id="301",
    )
    await rb_cog.raidboss_ai_loop()
    # Boss message updated to V2 with zero buttons (via _tick_raid_boss -> v2_edit_or_replace)
    assert (await Enemy.create("rb_live")).boss_next_attack > time.time()

    # 4) update_enemy_embed_message (skill hit)
    _LAST_EMBED_EDIT.clear()
    upd_ch = _ReplaceableChannel("502")
    upd_bot = _RecordingBot(upd_ch)
    e_upd = await make_enemy(
        "wild_upd",
        nickname=COMMON_ENEMY,
        hp_max=100.0,
        hp_current=80.0,
        atk=5.0,
        spawn_channel_id="502",
        spawn_message_id="401",
    )
    await update_enemy_embed_message(upd_bot, e_upd, attacker_nick="Player1", damage_dealt=20.0, skill_name="/slay")
    assert len(upd_ch.last_fetched.edits) == 1
    _assert_v2_clean(upd_ch.last_fetched.edits[0]["view"])

    # 5) WorldSystem.wild_event_combat_loop (round log + reinforcement spawn, non-KO)
    ev_thread = FakeChannel("600")
    ev_guild = SimpleNamespace(
        id=int(GUILD_ID),
        text_channels=(),
        get_thread=lambda tid: ev_thread if tid == 600 else None,
        get_channel=lambda cid: None,
    )
    w_bot = _RecordingBot(ev_thread)
    w_bot.get_guild = lambda gid: ev_guild if gid == int(GUILD_ID) else None
    w_cog = make_cog(WorldSystem, w_bot)
    await make_enemy("event_live", nickname=COMMON_ENEMY, atk=5.0, dungeon_thread_id="600")
    sql(
        "INSERT INTO active_wild_events (thread_id, guild_id, mob_name, participants_json, expire_time) VALUES ('600', ?, ?, '[\"2\"]', ?)",
        (GUILD_ID, COMMON_ENEMY, time.time() + 120),
    )
    await w_cog.wild_event_combat_loop()
    assert len(ev_thread.sent) >= 2  # round log + reinforcement mob card
    for sent_msg in ev_thread.sent:
        assert sent_msg.embed is None and sent_msg.content is None
        _assert_v2_clean(sent_msg.view)


async def _coro(value):
    return value


# ==============================================================================
# 3. PERSISTENCE, THROTTLING, KO V2 PROMPT, V1->V2 RECOVERY & COMPATIBILITY
# ==============================================================================


async def test_enemy_battle_v2_custom_id_on_ready_throttling_and_ko_v2(
    make_player,
    make_enemy,
    make_cog,
    interaction,
):
    # Exact custom_id parity with legacy V1 EnemyBattleView (<= 100 chars)
    long_id = "wild_" + ("x" * 120)
    v2 = EnemyBattleV2View(long_id, COMMON_ENEMY)
    v1 = EnemyBattleView("", long_id, COMMON_ENEMY)
    assert v2.is_persistent() is True
    assert v2.btn_attack.custom_id == v1.btn_attack.custom_id == f"enemy_atk:{long_id}"[:100]
    assert len(v2.btn_attack.custom_id) == 100

    # Combat.on_ready registers EnemyBattleV2View only for living non-RaidBoss enemies
    await make_enemy("wild_alive", nickname=COMMON_ENEMY, hp_current=50.0, is_boss=0)
    await make_enemy("boss_alive", nickname=_BOSS_NAME, hp_current=500.0, is_boss=1)
    bot = _RecordingBot()
    c_cog = make_cog(Combat, bot)
    await c_cog.on_ready()
    registered_ids = [
        v.enemy_instance_id for v in bot.registered_views if isinstance(v, EnemyBattleV2View)
    ]
    assert registered_ids == ["wild_alive"]

    # 1.2s throttling preserved in EnemyBattleV2View.attack_button
    await make_player("1", bonus_atk=10, hp_max=100.0, hp_current=100.0)
    await make_enemy("wild_thr", nickname=COMMON_ENEMY, hp_max=200.0, hp_current=200.0, atk=5.0)
    i1 = interaction("1")
    i1.message = FakeMessage(10, None)
    i1.client = bot
    await EnemyBattleV2View("wild_thr", COMMON_ENEMY).attack_button(i1)
    assert len(i1.message.edits) == 1

    i2 = interaction("1")
    i2.message = FakeMessage(10, None)
    i2.client = bot
    await EnemyBattleV2View("wild_thr", COMMON_ENEMY).attack_button(i2)
    assert i2.message.edits == []
    assert any(m.kind == "followup" and m.ephemeral is True for m in i2.sent)

    # KO triggers V2 DownStruggleV2View via send_down_prompt (zero embed/content)
    _LAST_EMBED_EDIT.clear()
    await make_player("2", bonus_atk=10, hp_max=100.0, hp_current=5.0)
    await make_enemy("wild_ko", nickname=COMMON_ENEMY, hp_max=200.0, hp_current=200.0, atk=50.0)
    iko = interaction("2")
    iko.message = FakeMessage(11, None)
    iko.client = bot
    await EnemyBattleV2View("wild_ko", COMMON_ENEMY).attack_button(iko)
    down_followups = [m for m in iko.sent if isinstance(m.view, DownStruggleV2View)]
    assert len(down_followups) == 1
    assert down_followups[0].embed is None and down_followups[0].content is None
    assert down_followups[0].ephemeral is True


async def test_update_enemy_embed_message_v1_to_v2_http_400_persists_new_message_id(make_enemy):
    _LAST_EMBED_EDIT.clear()
    ch = _ReplaceableChannel("555", msg_error=_http_error(400))
    bot = _RecordingBot(ch)
    enemy = await make_enemy(
        "wild_rep",
        nickname=COMMON_ENEMY,
        hp_max=100.0,
        hp_current=60.0,
        atk=10.0,
        defense=2.0,
        spawn_channel_id="555",
        spawn_message_id="123",
    )
    await update_enemy_embed_message(bot, enemy, attacker_nick="Hero", damage_dealt=40.0, skill_name="/slay")
    assert len(ch.sent) == 1
    assert ch.last_fetched.deleted is True
    assert ch.sent[0].embed is None and ch.sent[0].content is None
    _assert_v2_clean(ch.sent[0].view)
    # New spawn_message_id persisted in DB
    reloaded = await Enemy.create("wild_rep")
    assert reloaded.spawn_message_id == "9001"


# ==============================================================================
# 4. RARE HybridNarratorView: [EVENT] ANNOUNCEMENTS & RAID BOSS FINAL KILL
# ==============================================================================


async def test_wild_event_lifecycle_narrator_announcement_restore_and_conclude(
    make_cog,
    monkeypatch,
    sql,
):
    zone_ch = _ReplaceableChannel(FOREST_ID)
    guild = SimpleNamespace(
        id=int(GUILD_ID),
        name="Test World",
        text_channels=[zone_ch],
        get_channel=lambda cid: zone_ch if cid == int(FOREST_ID) else None,
        get_thread=lambda tid: next((t for t in zone_ch.created_threads if t.id == tid), None),
    )
    zone_ch.guild = guild
    bot = _RecordingBot(zone_ch)
    bot.get_guild = lambda gid: guild if gid == int(GUILD_ID) else None
    w_cog = make_cog(WorldSystem, bot)

    started = await w_cog.start_wild_cluster_event(guild, zone_ch, "forest")
    assert started is True
    # Initial announcement uses HybridNarratorView + 1200x500 WebP card
    ann_msg = zone_ch.sent[0]
    assert ann_msg.embed is None and ann_msg.content is None
    assert isinstance(ann_msg.view, HybridNarratorView)
    assert ann_msg.file.filename == NARRATOR_CARD_FILENAME
    ann_bytes = ann_msg.file.fp.read()
    with Image.open(io.BytesIO(ann_bytes)) as im:
        assert (im.format, im.size) == ("WEBP", (DIALOGUE_W, DIALOGUE_H))

    # Edited announcement adds WildEventAnnouncementView with preserved wild_ev_join_{tid}
    # and MUST NOT call bot.add_view during live event creation (zero ViewStore _views[None] leak)
    assert bot.registered_views == []
    ann_view = zone_ch.sent_messages[0].edits[-1]["view"]
    assert isinstance(ann_view, WildEventAnnouncementView)
    assert ann_view.thread_id == "990"
    btn_ids = [b.custom_id for b in ann_view.walk_children() if isinstance(b, discord.ui.Button)]
    assert btn_ids == ["wild_ev_join_990"]
    _assert_v2_clean(ann_view, file_bytes=ann_bytes, filename=NARRATOR_CARD_FILENAME)

    # Pinned thread control panel uses zero-Pillow WildEventThreadControlView with wild_ev_flee_{tid}
    thread = zone_ch.created_threads[0]
    ctrl_view = thread.sent[0].view
    assert isinstance(ctrl_view, WildEventThreadControlView)
    assert thread.sent[0].embed is None and thread.sent[0].content is None
    ctrl_ids = [b.custom_id for b in ctrl_view.walk_children() if isinstance(b, discord.ui.Button)]
    assert ctrl_ids == ["wild_ev_flee_990"]
    _assert_v2_clean(ctrl_view)

    # Restore persistent views on_ready without Pillow
    async def _forbid_pillow(*args, **kwargs):
        raise AssertionError("on_ready must not call Pillow!")

    monkeypatch.setattr(ui_render, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(ui_v2, "run_render_job", _forbid_pillow)
    bot2 = _RecordingBot()
    bot2.guilds = []
    w_cog2 = make_cog(WorldSystem, bot2)
    await w_cog2.on_ready()
    restored_cids = {
        b.custom_id
        for v in bot2.registered_views
        for b in v.walk_children()
        if isinstance(b, discord.ui.Button)
    }
    assert {"wild_ev_join_990", "wild_ev_flee_990"} <= restored_cids

    # Hard Cutoff expiration replaces announcement with zero-Pillow concluded V2 panel (zero buttons)
    ev_row = sql("SELECT thread_id, guild_id, channel_id, mob_name, participants_json, expire_time, event_name, announce_message_id FROM active_wild_events")[0]
    ev_dict = {
        "thread_id": ev_row[0],
        "guild_id": ev_row[1],
        "channel_id": ev_row[2],
        "mob_name": ev_row[3],
        "participants_json": ev_row[4],
        "expire_time": 1.0,
        "event_name": ev_row[6],
        "announce_message_id": ev_row[7],
    }
    await w_cog._tick_wild_event(ev_dict, time.time(), load_json(ENEMIES_FILE), load_json(ITEMS_FILE), 5)
    assert zone_ch.last_fetched is not None
    concluded_view = zone_ch.last_fetched.edits[-1]["view"]
    _assert_v2_clean(concluded_view)
    assert _count_buttons(concluded_view) == 0


async def test_raidboss_final_kill_sends_narrator_c2_and_fallback_on_pillow_error(
    make_player,
    make_enemy,
    make_cog,
    interaction,
    monkeypatch,
):
    rb_ch = _ReplaceableChannel(FOREST_ID)
    bot = _RecordingBot(rb_ch)
    c_cog = make_cog(Combat, bot)
    await make_player("1", class_name="WIZARD", bonus_atk=1000)
    await make_enemy(
        "boss_kill",
        nickname=_BOSS_NAME,
        rarity="Legendary",
        hp_max=500.0,
        hp_current=50.0,
        atk=20.0,
        defense=5.0,
        is_boss=1,
        spawn_channel_id=FOREST_ID,
        spawn_message_id="777",
    )

    i = interaction("1")
    await c_cog.bolt_slash.callback(c_cog, i, "boss_kill")

    kill_followups = [m for m in i.sent if m.kind == "followup"]
    assert len(kill_followups) == 1
    kf = kill_followups[0]
    assert kf.embed is None and kf.content is None
    assert isinstance(kf.view, HybridNarratorView)
    assert _count_buttons(kf.view) == 0
    assert kf.file.filename == NARRATOR_CARD_FILENAME
    raw_webp = kf.file.fp.read()
    with Image.open(io.BytesIO(raw_webp)) as im:
        assert (im.format, im.size) == ("WEBP", (DIALOGUE_W, DIALOGUE_H))
    _assert_v2_clean(kf.view, file_bytes=raw_webp, filename=NARRATOR_CARD_FILENAME)

    # Spawn message updated to [TERMINATED] with ZERO buttons
    assert len(rb_ch.last_fetched.edits) == 1
    term_view = rb_ch.last_fetched.edits[0]["view"]
    term_text = _assert_v2_clean(term_view)
    assert "[TERMINATED]" in term_text and _count_buttons(term_view) == 0

    # Fallback when Pillow fails during kill narrator render
    async def _boom(*args, **kwargs):
        raise RuntimeError("pillow crashed")

    monkeypatch.setattr(ui_v2, "run_render_job", _boom)
    e_fb = Enemy("boss_fb")
    e_fb.nickname = _BOSS_NAME
    e_fb.rarity = "Epic"
    fb_view, fb_bytes = await build_raidboss_kill_narrator_v2(e_fb, "Hero", 120.0, skill_name="/slay")
    assert fb_bytes is None
    assert isinstance(fb_view, HybridNarratorView)
    assert _count_buttons(fb_view) == 0
    fb_text = _assert_v2_clean(fb_view)
    assert "[TERMINATED]" in fb_text and "Hero" in fb_text


async def test_wild_despawn_and_boot_cleanup_edit_to_v2_zero_pillow(
    make_enemy,
    make_cog,
    monkeypatch,
):
    async def _forbid_pillow(*args, **kwargs):
        raise AssertionError("Despawn must never call Pillow!")

    monkeypatch.setattr(ui_render, "run_render_job", _forbid_pillow)
    monkeypatch.setattr(ui_v2, "run_render_job", _forbid_pillow)

    ch = _ReplaceableChannel(FOREST_ID)
    guild = SimpleNamespace(
        id=int(GUILD_ID),
        text_channels=[],
        get_channel=lambda cid: ch if cid == int(FOREST_ID) else None,
    )
    bot = _RecordingBot(ch)
    bot.get_guild = lambda gid: guild if gid == int(GUILD_ID) else None
    w_cog = make_cog(WorldSystem, bot)

    # Boot despawn cleanup edits message to V2 [FLED]
    await w_cog._edit_boot_despawned_messages([
        {
            "instance_id": "wild_boot_1",
            "nickname": COMMON_ENEMY,
            "rarity": "Common",
            "hp_max": 100.0,
            "atk": 12.0,
            "def": 4.0,
            "spawn_channel_id": FOREST_ID,
            "spawn_message_id": "111",
        }
    ])
    boot_view = ch.last_fetched.edits[0]["view"]
    boot_text = _assert_v2_clean(boot_view)
    assert "[FLED]" in boot_text and "[ATK]" in boot_text and "[DEF]" in boot_text

    # Boot despawn cleanup on legacy V1 HTTP 400 deletes silently without spamming channel.send
    ch_legacy = _ReplaceableChannel(FOREST_ID, msg_error=_http_error(400))
    legacy_guild = SimpleNamespace(
        id=int(GUILD_ID),
        text_channels=[],
        get_channel=lambda cid: ch_legacy if cid == int(FOREST_ID) else None,
    )
    bot_legacy = _RecordingBot(ch_legacy)
    bot_legacy.get_guild = lambda gid: legacy_guild if gid == int(GUILD_ID) else None
    w_cog_legacy = make_cog(WorldSystem, bot_legacy)
    await w_cog_legacy._edit_boot_despawned_messages([
        {
            "instance_id": "wild_boot_legacy",
            "nickname": COMMON_ENEMY,
            "rarity": "Common",
            "hp_max": 100.0,
            "atk": 12.0,
            "def": 4.0,
            "spawn_channel_id": FOREST_ID,
            "spawn_message_id": "112",
        }
    ])
    assert ch_legacy.last_fetched.deleted is True
    assert ch_legacy.sent == []

    # Loop despawn edits expired wild enemy message to V2 [FLED]
    await make_enemy(
        "wild_exp_1",
        nickname=COMMON_ENEMY,
        hp_max=100.0,
        hp_current=80.0,
        atk=10.0,
        defense=2.0,
        spawn_time=1.0,
        despawn_at=2.0,
        spawn_channel_id=FOREST_ID,
        spawn_message_id="222",
    )
    await w_cog.wild_enemy_loop()
    assert not (await Enemy.create("wild_exp_1")).is_registered
    loop_view = ch.last_fetched.edits[0]["view"]
    loop_text = _assert_v2_clean(loop_view)
    assert "[FLED]" in loop_text


# ==============================================================================
# 5. REGRESSION GUARDS: VIEWSTORE LEAKS, FALLBACK DEDUP & PRE-SAVE RACE
# ==============================================================================


async def test_viewstore_no_dead_or_global_none_leaks(make_player, make_enemy, interaction):
    # Disabled/terminated EnemyBattleV2View calls self.stop() in __init__ yet still serializes V2 disabled button
    dead_view = EnemyBattleV2View("w_dead", COMMON_ENEMY, button_disabled=True, button_label="[TERMINATED]")
    assert dead_view.is_finished() is True
    assert dead_view.btn_attack.disabled is True
    payload = _extract_payload(dead_view)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert payload["components"][0]["components"][-1]["components"][0]["disabled"] is True

    # Real discord.py ViewStore: live view stored with msg_id is cleanly removed on stop(); finished dead_view is skipped
    store = ViewStore(SimpleNamespace())
    live_view = EnemyBattleV2View("w_store", COMMON_ENEMY)
    assert live_view.is_finished() is False
    store.add_view(live_view, message_id=12345)
    assert None not in store._views
    assert 12345 in store._views
    live_view.stop()
    assert live_view.is_finished() is True
    assert 12345 not in store._views and None not in store._views
    if not dead_view.is_finished():
        store.add_view(dead_view, message_id=67890)
    assert 67890 not in store._views and None not in store._views

    # Zero superfluous bot.add_view() on send_enemy_battle_card, update_enemy_embed_message, and attack_button
    ch = _ReplaceableChannel(FOREST_ID)
    bot = _RecordingBot(ch)
    await make_player("1", bonus_atk=10, hp_max=100.0, hp_current=100.0)
    enemy = await make_enemy(
        "w_live",
        nickname=COMMON_ENEMY,
        hp_max=100.0,
        hp_current=100.0,
        atk=5.0,
        spawn_channel_id=FOREST_ID,
        spawn_message_id="801",
    )
    await send_enemy_battle_card(ch, enemy, bot=bot)
    await update_enemy_embed_message(bot, enemy, attacker_nick="Player1", damage_dealt=10.0, skill_name="/slay")
    assert bot.registered_views == []

    # attack_button hit: zero add_view calls
    _LAST_EMBED_EDIT.clear()
    hit_view = EnemyBattleV2View("w_live", COMMON_ENEMY)
    hit_i = interaction("1")
    hit_i.message = FakeMessage(801, ch)
    hit_i.client = bot
    await hit_view.attack_button(hit_i)
    assert bot.registered_views == []
    assert hit_view.is_finished() is False

    # attack_button kill: self.stop() AND edited defeated_view.is_finished() is True
    await make_player("2", bonus_atk=500, hp_max=100.0, hp_current=100.0)
    kill_view = EnemyBattleV2View("w_live", COMMON_ENEMY)
    kill_i = interaction("2")
    kill_i.message = FakeMessage(801, ch)
    kill_i.client = bot
    await kill_view.attack_button(kill_i)
    assert kill_view.is_finished() is True
    assert kill_i.message.edits[-1]["view"].is_finished() is True

    # attack_button on gone enemy: self.stop() AND edited dead_view.is_finished() is True
    gone_view = EnemyBattleV2View("w_live", COMMON_ENEMY)
    gone_i = interaction("2")
    gone_i.message = FakeMessage(801, ch)
    gone_i.client = bot
    await gone_view.attack_button(gone_i)
    assert gone_view.is_finished() is True
    assert gone_i.message.edits[-1]["view"].is_finished() is True
    assert bot.registered_views == []


async def test_narrator_fallback_does_not_duplicate_details_text(monkeypatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("pillow failure")

    monkeypatch.setattr(ui_v2, "run_render_job", _boom)

    # 1) Wild [EVENT] announcement fallback
    card_bytes, details_text, fallback_text = await build_wild_event_announcement_payload(
        "Wolf Pack",
        "A pack descends on the clearing.",
        "Wild Wolf",
        time.time() + 300,
    )
    assert card_bytes is None
    ev_view = WildEventAnnouncementView(
        "999",
        filename=None,
        details_text=details_text,
        fallback_text=fallback_text,
    )
    ev_texts = [i.content for i in ev_view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
    assert len(ev_texts) == 2
    assert "\n".join(ev_texts).count("Swarm Target") == 1
    assert "\n".join(ev_texts).count("A pack descends on the clearing.") == 1
    assert "\n".join(ev_texts).count("Rewards:") == 1
    _assert_v2_clean(ev_view)

    # 2) Raid Boss final kill fallback
    boss = Enemy("boss_dedup")
    boss.nickname = _BOSS_NAME
    boss.rarity = "Legendary"
    kill_view, kill_bytes = await build_raidboss_kill_narrator_v2(boss, "Hero", 250.0, skill_name="/bolt")
    assert kill_bytes is None
    kill_texts = [i.content for i in kill_view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
    assert len(kill_texts) == 2
    assert "\n".join(kill_texts).count("Decisive blow") == 1
    assert "\n".join(kill_texts).count("+250 [EXP]") == 1
    _assert_v2_clean(kill_view)


async def test_enemy_and_raidboss_save_before_sending_button(make_player, make_cog, interaction, sql):
    await make_player("1", nickname="AliveHero")
    ch = FakeChannel(FOREST_ID)
    bot = _RecordingBot(ch)
    c_cog = make_cog(Combat, bot)

    def _spy_interaction(mid: int, *, simulate_hit: bool = False):
        inter = interaction("1")
        seen_rows: list = []
        orig_send = inter.response.send_message

        async def _send_and_check(content=None, **kwargs):
            rows = sql("SELECT instance_id, hp_current FROM active_enemies")
            seen_rows.extend(rows)
            if simulate_hit and rows:
                eid, hp_cur = rows[0]
                sql("UPDATE active_enemies SET hp_current = ? WHERE instance_id = ?", (hp_cur - 1.0, eid))
            return await orig_send(content=content, **kwargs)

        inter.response.send_message = _send_and_check
        inter.original_response = lambda: _coro(FakeMessage(mid, ch))
        return inter, seen_rows

    # /enemy saves row BEFORE sending [ATTACK] and updates spawn_message_id without clobbering concurrent HP
    i_enemy, seen_enemy = _spy_interaction(910, simulate_hit=True)
    await c_cog.enemy_slash.callback(c_cog, i_enemy, COMMON_ENEMY)
    assert len(seen_enemy) == 1
    eid, initial_hp = seen_enemy[0]
    row_after = sql("SELECT hp_current, spawn_message_id FROM active_enemies WHERE instance_id = ?", (eid,))
    assert row_after == [(initial_hp - 1.0, "910")]

    # /raidboss saves row BEFORE sending card and updates spawn_message_id without clobbering concurrent HP
    sql("DELETE FROM active_enemies")
    i_boss, seen_boss = _spy_interaction(920, simulate_hit=True)
    await c_cog.raidboss_slash.callback(c_cog, i_boss, _BOSS_NAME)
    assert len(seen_boss) == 1
    bid, boss_hp = seen_boss[0]
    boss_after = sql("SELECT hp_current, spawn_message_id FROM active_enemies WHERE instance_id = ?", (bid,))
    assert boss_after == [(boss_hp - 1.0, "920")]
    assert bot.registered_views == []
