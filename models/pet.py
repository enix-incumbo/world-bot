"""Pets owned by the players."""
import json

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.paths import DB_FILE, PETS_FILE


class PlayerPet:
    """Represents a Pet owned by a player and its Sanctuary meta-progression stats."""
    DEFAULT_UPGRADES = {
        "hp": 0,
        "atk": 0,
        "def": 0,
        "ticker": 0,
        "biomagnet": 0,
    }

    def __init__(self, user_id: str, pet_id: str):
        self.user_id = str(user_id)
        self.pet_id = str(pet_id)
        self.level = 1
        self.upgrades = self.DEFAULT_UPGRADES.copy()
        self.is_active = 0
        self.soul_dust = 0
        self.is_registered = False

    @classmethod
    async def create(cls, user_id: str, pet_id: str):
        inst = cls(user_id, pet_id)
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT * FROM player_pets WHERE user_id = ? AND pet_id = ?",
                (str(user_id), str(pet_id)),
            ) as cur:
                row = await cur.fetchone()
                if row:
                    inst.level = int(row["level"] or 1)
                    raw_upg = row["upgrades_json"]
                    loaded_upg = json.loads(raw_upg) if raw_upg else {}
                    for k in cls.DEFAULT_UPGRADES:
                        inst.upgrades[k] = int(loaded_upg.get(k, 0))
                    inst.is_active = int(row["is_active"] or 0)
                    inst.soul_dust = int(row["soul_dust"] or 0)
                    inst.is_registered = True
        return inst

    @classmethod
    async def get_active_pet(cls, user_id: str):
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT pet_id FROM player_pets WHERE user_id = ? AND is_active = 1 LIMIT 1",
                (str(user_id),),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                async with db.execute(
                    "SELECT pet_id FROM player_pets WHERE user_id = ? LIMIT 1",
                    (str(user_id),),
                ) as cur2:
                    row = await cur2.fetchone()
                    if row:
                        await db.execute(
                            "UPDATE player_pets SET is_active = 1 WHERE user_id = ? AND pet_id = ?",
                            (str(user_id), row["pet_id"]),
                        )
                        await db.commit()
        if row:
            return await cls.create(user_id, row["pet_id"])
        return None

    @classmethod
    async def get_all_user_pets(cls, user_id: str) -> list:
        pets = []
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT pet_id FROM player_pets WHERE user_id = ? ORDER BY is_active DESC, level DESC",
                (str(user_id),),
            ) as cur:
                rows = await cur.fetchall()
        for r in rows:
            p = await cls.create(user_id, r["pet_id"])
            if p.is_registered:
                pets.append(p)
        return pets

    @classmethod
    async def unlock_or_duplicate(cls, user_id: str, pet_id: str, make_active_if_first: bool = True):
        """
        Unlock a Pet for the player. If already owned, absorb the duplicate:
        +1 Permanent Base Level (+5% to all overall statistics).
        Returns (PlayerPet, is_duplicate: bool).
        """
        existing = await cls.create(user_id, pet_id)
        if existing.is_registered:
            existing.level += 1
            await existing.save()
            return existing, True

        all_pets = await cls.get_all_user_pets(user_id)
        existing.level = 1
        existing.upgrades = cls.DEFAULT_UPGRADES.copy()
        existing.is_active = 1 if (make_active_if_first and len(all_pets) == 0) else 0
        existing.soul_dust = 0
        existing.is_registered = True
        await existing.save()
        return existing, False

    def get_static_info(self) -> dict:
        pets_db = load_json(PETS_FILE)
        return pets_db.get(self.pet_id, {})

    def get_upgrade_cost(self, stat_key: str) -> int:
        """Official cost curve: cost = base * (next_upgrade_level ^ exponent)."""
        cfg = get_config()
        base = float(cfg.get("pet_upgrade_base_cost", 15))
        exp = float(cfg.get("pet_upgrade_cost_exponent", 1.4))
        next_lvl = int(self.upgrades.get(stat_key, 0)) + 1
        return max(1, int(round(base * (next_lvl ** exp))))

    def get_effective_stats(self) -> dict:
        """
        Compute effective Pet stats combining:
        1) Base stats from pets.json
        2) Individual Soul Dust upgrades (HP, ATK, DEF, Ticker, Biomagnet)
        3) Base Level duplicate multiplier (+5% per level above 1)
        """
        info = self.get_static_info()
        base = info.get("base_stats", {"hp": 100, "atk": 10, "def": 2, "ticker": 3.0})

        lvl_mult = 1.0 + 0.05 * max(0, self.level - 1)

        raw_hp = (float(base.get("hp", 100)) + self.upgrades.get("hp", 0) * 18.0) * lvl_mult
        raw_atk = (float(base.get("atk", 10)) + self.upgrades.get("atk", 0) * 3.0) * lvl_mult
        raw_def = min(75.0, (float(base.get("def", 2)) + self.upgrades.get("def", 0) * 2.0) * lvl_mult)

        # Lower ticker interval means faster attack cadence
        base_ticker = float(base.get("ticker", 3.0))
        reduced_ticker = base_ticker - (self.upgrades.get("ticker", 0) * 0.10)
        reduced_ticker = reduced_ticker / (1.0 + 0.02 * max(0, self.level - 1))
        effective_ticker = round(max(0.8, reduced_ticker), 2)

        exp_bonus_mult = round(1.0 + (self.upgrades.get("biomagnet", 0) * 0.15), 2)

        return {
            "hp": round(raw_hp, 1),
            "atk": round(raw_atk, 1),
            "def": round(raw_def, 1),
            "ticker": effective_ticker,
            "exp_mult": exp_bonus_mult,
            "level_bonus_pct": int(max(0, self.level - 1) * 5),
        }

    async def save(self, db=None):
        """Save the pet; pass the connection of an open transaction() to make it part of it."""
        if db is None:
            async with transaction() as own_db:
                return await self.save(own_db)
        await db.execute(
            """
            INSERT OR REPLACE INTO player_pets
            (user_id, pet_id, level, upgrades_json, is_active, soul_dust)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                self.user_id,
                self.pet_id,
                int(self.level),
                json.dumps(self.upgrades),
                int(self.is_active),
                int(self.soul_dust),
            ),
        )
