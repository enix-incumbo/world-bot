"""Tests for the Pillow (.webp) + Components V2 /profile card pipeline."""
import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from PIL import Image

import cogs.player as player_cog
from cogs.player import PlayerSetup
from core.ui_render import clear_avatar_cache, load_backdrop_rgba, load_thumb_rgba
from models.pet import PlayerPet
from models.player import Player
from services.profile_card import (
    CARD_H,
    CARD_W,
    PROFILE_CARD_FILENAME,
    ProfileCardView,
    _fmt_num,
    _get_profile_base_plate,
    build_profile_fallback_embed,
    collect_profile_data,
    fetch_avatar_bytes,
    render_profile_card,
    resolve_backdrop_path,
)
from tests.conftest import COMMON_ENEMY, GUILD_ID


def _make_png_bytes(color=(90, 120, 200, 255), size=(128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeAvatar:
    def __init__(self, url: str, data: bytes | None = None, fail: Exception | None = None, calls: list | None = None):
        self.url = url
        self._data = data if data is not None else _make_png_bytes()
        self._fail = fail
        self.calls = calls if calls is not None else []

    def replace(self, *, static_format="png", size=512):
        return _FakeAvatar(f"{self.url}?format={static_format}&size={size}", self._data, self._fail, self.calls)

    async def read(self) -> bytes:
        self.calls.append(self.url)
        if self._fail:
            raise self._fail
        return self._data


@pytest.fixture(autouse=True)
def _reset_avatar_cache():
    clear_avatar_cache()
    yield
    clear_avatar_cache()


async def test_render_profile_card_standard_webp_dimensions(make_player, make_enemy):
    await make_player(
        "1",
        nickname="KAIROS",
        class_name="WARRIOR",
        level=5,
        hp_current=140.0,
        hp_max=160.0,
        exp_current=68.0,
        bonus_atk=4,
        inventory={"[ESSENCE]": 1240},
        equipped={
            "[MAIN-HAND]": "[STONE_SWORD]",
            "[OFF-HAND]": "[WOODEN_SHIELD]",
            "[HEAD]": "[WOODEN_HELMET]",
            "[BODY]": "[REINFORCED_WOODEN_CHESTPLATE]",
            "[ARMS]": "[WOODEN_GLOVES]",
            "[LEGS]": "[WOODEN_LEGGINGS]",
            "[FEET]": "[WOODEN_BOOTS]",
        },
        target="wild_1",
    )
    await make_enemy("wild_1", nickname=COMMON_ENEMY, rarity="Rare")
    await PlayerPet.unlock_or_duplicate("1", "PET_EMBER_HOUND", make_active_if_first=True)
    player = await Player.create("1")

    data = await collect_profile_data(player, GUILD_ID)
    webp = render_profile_card(data, _make_png_bytes())

    with Image.open(io.BytesIO(webp)) as img:
        assert img.format == "WEBP"
        assert img.size == (CARD_W, CARD_H)


@pytest.mark.parametrize(
    ("status", "avatar_bytes", "pet_id", "pending"),
    [
        ("ALIVE", None, None, 2),
        ("DOWN", b"not-an-image", "PET_TIDE_TURTLE", 0),
        ("DEAD", _make_png_bytes(), "PET_EMBER_HOUND", 1),
    ],
    ids=["no-avatar-no-pet", "down-corrupt-avatar-missing-pet-art", "dead-with-pet"],
)
async def test_render_profile_card_edge_cases(make_player, status, avatar_bytes, pet_id, pending):
    await make_player(
        "2",
        nickname="A" * 24,
        class_name="WIZARD",
        status=status,
        hp_current=0.0 if status != "ALIVE" else 11.0,
        hp_max=50.0,
        level=9,
        pending_level_ups=pending,
        equipped={
            "[MAIN-HAND]": "[ANCIENT_ROOT_BLADE]",
            "[OFF-HAND]": None,
            "[HEAD]": None,
            "[BODY]": "[REINFORCED_WOODEN_CHESTPLATE]",
            "[ARMS]": None,
            "[LEGS]": None,
            "[FEET]": None,
        },
    )
    if pet_id:
        await PlayerPet.unlock_or_duplicate("2", pet_id, make_active_if_first=True)
    player = await Player.create("2")
    data = await collect_profile_data(player, GUILD_ID)
    webp = render_profile_card(data, avatar_bytes)
    with Image.open(io.BytesIO(webp)) as img:
        assert img.format == "WEBP"
        assert img.size == (CARD_W, CARD_H)


def test_fmt_num_and_fallback_embed_strip_trailing_zero():
    assert _fmt_num(18.0) == "18"
    assert _fmt_num(18.5) == "18.5"
    embed = build_profile_fallback_embed(
        {
            "nickname": "TEST",
            "status": "ALIVE",
            "level": 5,
            "power": 184.0,
            "essence": 1240,
            "class_name": "WARRIOR",
            "party_name": None,
            "hp_current": 100.0,
            "hp_max": 100.0,
            "exp_current": 50.0,
            "exp_required": 100.0,
            "total_atk": 18.0,
            "bonus_atk": 4,
            "total_def": 12.0,
            "target": None,
            "active_pet": None,
        }
    )
    assert "[PWR] 184`" in embed.description
    atk_field = next(f.value for f in embed.fields if f.name == "[ATK] / [DEF]")
    assert atk_field == "`18` (+4) / `12`"


def test_asset_caches_are_separate_bounded_and_preserve_aspect_ratio(tmp_path: Path):
    assert load_backdrop_rgba.cache_info().maxsize <= 6
    assert load_thumb_rgba.cache_info().maxsize <= 64

    wide = tmp_path / "wide.png"
    Image.new("RGBA", (200, 100), (20, 140, 220, 255)).save(wide, format="PNG")
    thumb = load_thumb_rgba(str(wide), 128, 128)
    assert thumb is not None and thumb.size == (128, 128)


async def test_fetch_avatar_caches_by_url_and_refreshes_on_pfp_change():
    calls: list[str] = []
    u1 = SimpleNamespace(id=1, display_avatar=_FakeAvatar("https://cdn.discordapp.com/avatars/1/hashA.png", b"IMG_A", calls=calls))
    assert await fetch_avatar_bytes(u1) == b"IMG_A"
    assert await fetch_avatar_bytes(u1) == b"IMG_A"
    assert len(calls) == 1

    u1_new = SimpleNamespace(id=1, display_avatar=_FakeAvatar("https://cdn.discordapp.com/avatars/1/hashB.png", b"IMG_B", calls=calls))
    assert await fetch_avatar_bytes(u1_new) == b"IMG_B"
    assert len(calls) == 2

    u_err = SimpleNamespace(id=2, display_avatar=_FakeAvatar("https://cdn.discordapp.com/avatars/2/fail.png", fail=RuntimeError("boom")))
    assert await fetch_avatar_bytes(u_err) is None


async def test_collect_profile_data_isolates_target_by_guild(make_player, make_enemy):
    await make_player("1", target="foreign_enemy")
    await make_enemy("foreign_enemy", nickname="Foreign Wolf", rarity="Legendary", guild_id="9999")
    data = await collect_profile_data(await Player.create("1"), GUILD_ID)
    assert data["target"] == {"name": "foreign_enemy", "rarity": None}


async def test_profile_command_sends_v2_layout_and_handles_unregistered(make_player, interaction):
    cog = PlayerSetup(bot=None)

    i_unreg = interaction("404")
    await cog.profile_slash.callback(cog, i_unreg)
    assert "not registered" in i_unreg.text
    assert i_unreg.sent[0].kind == "send_message"

    await make_player("1", nickname="KAIROS")
    i_ok = interaction("1")
    i_ok.user.display_avatar = _FakeAvatar("https://cdn.discordapp.com/avatars/1/k.png", _make_png_bytes())
    await cog.profile_slash.callback(cog, i_ok)
    assert [m.kind for m in i_ok.sent] == ["defer", "followup"]
    followup = i_ok.sent[1]
    assert isinstance(followup.view, ProfileCardView)
    assert isinstance(followup.view, discord.ui.LayoutView)
    assert followup.content is None and followup.embed is None
    assert isinstance(followup.file, discord.File) and followup.file.filename == PROFILE_CARD_FILENAME


async def test_profile_command_dispatches_anomaly_and_falls_back_on_render_error(make_player, interaction, monkeypatch):
    await make_player("1", nickname="KAIROS")
    anomalies: list[dict] = []

    async def fake_anomaly(bot, guild, category, component_origin, user, channel_name, error_message, traceback_short=""):
        anomalies.append({"category": category, "origin": component_origin, "error": error_message})

    monkeypatch.setattr(player_cog, "render_profile_card", lambda data, av: (_ for _ in ()).throw(RuntimeError("render fail")))
    monkeypatch.setattr(player_cog, "dispatch_anomaly", fake_anomaly)

    cog = PlayerSetup(bot=None)
    i = interaction("1")
    await cog.profile_slash.callback(cog, i)
    assert [m.kind for m in i.sent] == ["defer", "followup"]
    assert isinstance(i.sent[1].embed, discord.Embed)
    assert "KAIROS" in i.sent[1].embed.title
    assert len(anomalies) == 1 and anomalies[0]["category"] == "UI_RENDER_ERROR"


async def test_profile_command_does_not_swallow_discord_send_error(make_player, interaction, monkeypatch):
    await make_player("1", nickname="KAIROS")
    anomalies: list[dict] = []
    send_calls = 0

    async def fake_anomaly(*args, **kwargs):
        anomalies.append(kwargs)

    async def failing_send(*args, **kwargs):
        nonlocal send_calls
        send_calls += 1
        raise RuntimeError("discord network error")

    monkeypatch.setattr(player_cog, "dispatch_anomaly", fake_anomaly)
    cog = PlayerSetup(bot=None)
    i = interaction("1")
    i.user.display_avatar = _FakeAvatar("https://cdn.discordapp.com/avatars/1/k.png", _make_png_bytes())
    i.followup.send = failing_send

    with pytest.raises(RuntimeError, match="discord network error"):
        await cog.profile_slash.callback(cog, i)
    assert send_calls == 1
    assert anomalies == []


async def test_profile_base_plate_cache_is_bounded_1x_and_isolated(make_player):
    assert _get_profile_base_plate.cache_info().maxsize <= 2
    backdrop_path = resolve_backdrop_path("profile_backdrop")
    plate = _get_profile_base_plate(backdrop_path)
    assert plate.size == (CARD_W, CARD_H)
    assert plate.mode == "RGBA"
    snapshot = plate.tobytes()

    await make_player("10", nickname="ALPHA", status="ALIVE", hp_current=100.0, hp_max=100.0)
    await make_player("11", nickname="OMEGA", status="DEAD", hp_current=0.0, hp_max=100.0)
    w1 = render_profile_card(await collect_profile_data(await Player.create("10"), GUILD_ID), _make_png_bytes((40, 200, 120, 255)))
    w2 = render_profile_card(await collect_profile_data(await Player.create("11"), GUILD_ID), _make_png_bytes((200, 40, 40, 255)))

    assert w1 != w2
    assert _get_profile_base_plate(backdrop_path).tobytes() == snapshot


async def test_profile_command_runs_data_and_avatar_fetch_in_parallel(make_player, interaction, monkeypatch):
    await make_player("1", nickname="KAIROS")
    data_started = asyncio.Event()
    avatar_started = asyncio.Event()
    orig_collect = player_cog.collect_profile_data

    async def fake_collect(player, guild_id):
        data_started.set()
        await asyncio.wait_for(avatar_started.wait(), timeout=2.0)
        return await orig_collect(player, guild_id)

    async def fake_fetch(user, timeout_sec=4.0):
        avatar_started.set()
        await asyncio.wait_for(data_started.wait(), timeout=2.0)
        return _make_png_bytes()

    monkeypatch.setattr(player_cog, "collect_profile_data", fake_collect)
    monkeypatch.setattr(player_cog, "fetch_avatar_bytes", fake_fetch)

    cog = PlayerSetup(bot=None)
    i = interaction("1")
    await cog.profile_slash.callback(cog, i)
    assert data_started.is_set() and avatar_started.is_set()
    assert [m.kind for m in i.sent] == ["defer", "followup"]
    assert isinstance(i.sent[1].view, ProfileCardView)
