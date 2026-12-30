"""Rarity and stats of new enemies."""
import random

from core.config import load_json
from core.paths import RARITIES_FILE


def roll_enemy_rarity_and_stats(base_info: dict) -> tuple[str, int, int, int]:
    """Roll weighted enemy rarity from rarities.json and scale base HP, ATK, and DEF."""
    rarities_db = load_json(RARITIES_FILE)
    rarity_names = list(rarities_db.keys())
    weights = [r["chance"] for r in rarities_db.values()]
    rarity = random.choices(rarity_names, weights=weights, k=1)[0]
    r_data = rarities_db[rarity]

    hp_max = int(base_info.get("hp_max", 1) * r_data["hp_mod"])
    atk = int(base_info.get("atk", 1) * r_data["atk_mod"])
    defense = int(base_info.get("def", 0) * r_data["def_mod"])

    return rarity, hp_max, atk, defense
