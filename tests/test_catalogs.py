"""Integrity rules between JSON catalogs, as listed in docs/DATA_AND_DATABASE.md."""
import json
from pathlib import Path

import pytest

import core.config
import core.paths

ROOT = Path(core.paths.BASE_DIR)
CATALOGS = sorted([*ROOT.glob("*.json"), *ROOT.glob("data/*.json")])


def load(name: str) -> dict:
    folder = ROOT if name.startswith("config") else ROOT / "data"
    return json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))


def walk(node, path=""):
    """Yield (path, key, value) for every dictionary entry, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield path, key, value
            yield from walk(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}/{index}")


@pytest.mark.parametrize("path", CATALOGS, ids=lambda p: p.name)
def test_catalog_is_valid_json_without_duplicate_keys(path):
    def reject_duplicates(pairs):
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {sorted({k for k in keys if keys.count(k) > 1})}"
        return dict(pairs)

    assert json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicates)


def test_every_catalog_constant_points_to_an_existing_file():
    constants = {name: value for name, value in vars(core.paths).items() if name.endswith("_FILE") and name != "DB_FILE"}
    assert len(constants) == len(CATALOGS) == 21
    assert [name for name, value in constants.items() if not Path(value).is_file()] == []


@pytest.mark.parametrize("name", ["search_pool", "enemies", "bosses", "assaults", "dungeons", "expeditions", "buildings"])
def test_referenced_items_exist(name):
    items = load("items")
    item_keys = ("item", "material_required", "consume_item")
    assert [(path, value) for path, key, value in walk(load(name)) if key in item_keys and value not in items] == []


def test_recipes_gathering_and_starting_weapons_exist():
    items = load("items")
    used = set(load("gathering").values()) | {c["starting_weapon"] for c in load("classes").values()}
    for result, recipe in load("crafting").items():
        used |= {result, *recipe["materials"]}
    assert used - set(items) == set()


@pytest.mark.parametrize("name", ["events", "assaults", "dungeons", "expeditions"])
def test_referenced_enemies_exist(name):
    enemies = load("enemies")
    assert [(path, value) for path, key, value in walk(load(name)) if key in ("mob_name", "enemy") and value not in enemies] == []


def test_quest_targets_exist():
    targets = {"kill": load("enemies"), "gather": load("items")}
    assert [name for name, q in load("quests").items() if q["req_target"] not in targets[q["req_type"]]] == []


def test_config_keys_match_defaults():
    assert set(load("config")) == set(core.config.DEFAULT_CONFIG)


def test_dungeon_rooms_lead_to_existing_rooms():
    broken = []
    for zone, dungeon in load("dungeons").items():
        for floor, rooms in dungeon["floors"].items():
            for room_id, room in rooms.items():
                broken += [(zone, floor, room_id, c["next_room"]) for c in room["choices"] if c["next_room"] not in rooms]
    assert broken == []


def test_npc_dialogues_lead_to_existing_nodes():
    broken = []
    for npc, data in load("npcs").items():
        nodes = data["dialogue_nodes"]
        valid = set(nodes) | {"DELETE_THREAD", "ATTACK_TRIGGER"}
        broken += [(npc, state, o["next_state"]) for state, options in nodes.items() for o in options if o["next_state"] not in valid]
    assert broken == []
