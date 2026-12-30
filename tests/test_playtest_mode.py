"""Playtest mode makes the game quick and easy for one tester, without removing any content."""
import json

import pytest

import core.config
from core.config import DEFAULT_CONFIG, get_config, load_json, parse_env_bool
from core.paths import CONFIG_FILE, PLAYTEST_CONFIG_FILE
from models.enemy import Enemy
from models.player import Player
from services import expedition
from services.expedition import advance_expedition, get_stages
from tests.conftest import FOREST_ID, GUILD_ID, HUB_ID
from tests.fakes import FakeBot, FakeChannel


class ForestChannel(FakeChannel):
    async def purge(self, limit):
        pass


@pytest.fixture
def playtest_mode(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({**load_json(CONFIG_FILE), "playtest_mode": True}), encoding="utf-8")
    monkeypatch.setattr(core.config, "CONFIG_FILE", str(path))
    monkeypatch.delenv("PLAYTEST_MODE", raising=False)


@pytest.mark.repo_playtest_config
def test_playtest_mode_is_on_in_repository():
    assert DEFAULT_CONFIG["playtest_mode"] is False
    assert load_json(CONFIG_FILE)["playtest_mode"] is True
    cfg = get_config()
    assert cfg["playtest_mode"] is True
    assert cfg["expedition_min_scaling_players"] == 1
    assert cfg["expedition_damage_multiplier"] == 0.3


def test_env_var_overrides_config_json(monkeypatch, tmp_path):
    for raw in ("1", "true", "YES", " on "):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        assert parse_env_bool("PLAYTEST_MODE") is True
    for raw in ("0", "false", "NO", " off "):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        assert parse_env_bool("PLAYTEST_MODE") is False
    for raw in ("", "   ", "maybe"):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        assert parse_env_bool("PLAYTEST_MODE") is None
    monkeypatch.delenv("PLAYTEST_MODE", raising=False)
    assert parse_env_bool("PLAYTEST_MODE") is None

    base = load_json(CONFIG_FILE)
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(core.config, "CONFIG_FILE", str(cfg_path))

    cfg_path.write_text(json.dumps({**base, "playtest_mode": False}), encoding="utf-8")
    for raw in ("1", "true", "yes", "on"):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        cfg = get_config()
        assert cfg["playtest_mode"] is True
        assert cfg["expedition_min_scaling_players"] == 1
        assert cfg["expedition_damage_multiplier"] == 0.3
    for raw in ("invalid", ""):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        cfg = get_config()
        assert cfg["playtest_mode"] is False
        assert cfg["expedition_min_scaling_players"] == 5
        assert cfg["expedition_damage_multiplier"] == 1.0

    cfg_path.write_text(json.dumps({**base, "playtest_mode": True}), encoding="utf-8")
    for raw in ("0", "false", "no", "off"):
        monkeypatch.setenv("PLAYTEST_MODE", raw)
        cfg = get_config()
        assert cfg["playtest_mode"] is False
        assert cfg["expedition_min_scaling_players"] == 5
        assert cfg["expedition_damage_multiplier"] == 1.0
    monkeypatch.setenv("PLAYTEST_MODE", "invalid")
    cfg = get_config()
    assert cfg["playtest_mode"] is True
    assert cfg["expedition_min_scaling_players"] == 1
    assert cfg["expedition_damage_multiplier"] == 0.3


def test_it_only_changes_known_numbers():
    overrides = load_json(PLAYTEST_CONFIG_FILE)
    assert overrides and overrides.keys() <= DEFAULT_CONFIG.keys() - {"playtest_mode", "expedition_stage_count"}
    assert all(type(v) in (int, float) for v in overrides.values())


def test_it_overrides_the_config(playtest_mode):
    config = get_config()
    assert config["playtest_mode"] is True
    assert config["expedition_min_scaling_players"] == 1
    assert config["struggle_required_clicks"] == DEFAULT_CONFIG["struggle_required_clicks"]


async def play_expedition(make_player, sql):
    """Let a lone player go through the whole expedition without fighting; return the stages seen and the first pack's HP."""
    await make_player("1", hp_max=5000, hp_current=5000)
    sql("INSERT INTO expedition_instances (guild_id, channel_id, stage_end, participants) VALUES (?, ?, 1, '[\"1\"]')", (GUILD_ID, FOREST_ID))
    forest = ForestChannel(FOREST_ID)
    bot, seen, first_pack = FakeBot(forest, FakeChannel(HUB_ID)), [], None
    for _ in get_stages():
        await advance_expedition(bot, GUILD_ID)
        exp = await expedition.load_expedition(GUILD_ID)
        seen.append((exp["current_stage"], bool(exp["stage_data"]["enemy_id"])))
        first_pack = first_pack or (await Enemy.create(exp["stage_data"]["enemy_id"])).hp_max
        sql("UPDATE expedition_instances SET stage_end = 1")
    await advance_expedition(bot, GUILD_ID)
    return seen, first_pack, 5000 - (await Player.create("1")).hp_current


STAGES = [(1, True), (2, False), (3, True), (4, False), (5, True), (6, True)]


async def test_a_normal_expedition_is_scaled_for_a_group(make_player, sql):
    seen, first_pack, damage = await play_expedition(make_player, sql)
    assert (seen, first_pack) == (STAGES, 125)
    assert damage == 25 + 35 + 35 + 45 + 40 + 55


async def test_playtest_keeps_every_stage_but_one_player_survives(make_player, sql, playtest_mode):
    seen, first_pack, damage = await play_expedition(make_player, sql)
    assert (seen, first_pack) == (STAGES, 25)
    assert damage < 100, "a starting Warrior reaches the end even without killing anything"
    assert sql("SELECT cave_unlocked FROM worlds") == [(1,)]
