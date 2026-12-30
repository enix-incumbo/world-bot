"""Enemies alive in the Worlds."""
from core.database import open_db
from core.paths import DB_FILE
from models.base import TrackedRow
from models.player import Player


def compute_entity_power(hp_max: float, atk: float, defense: float) -> float:
    """Compute standardized combat power index for enemies and bosses."""
    return round(float(atk) * 6.0 + float(defense) * 4.0 + float(hp_max) * 0.45, 1)


class Enemy(TrackedRow):
    _table = "active_enemies"
    _key = "instance_id"

    def __init__(self, instance_id: str):
        self.instance_id = str(instance_id)
        self.is_registered = False
        self.nickname = "Unknown"
        self.rarity = "Common"
        self.hp_current = 0.0
        self.hp_max = 0.0
        self.atk = 1.0
        self.defense = 0.0
        self.taunted_by: str | None = None
        self.taunt_expire = 0.0
        self.is_boss = 0
        self.boss_next_attack = 0.0
        self.boss_target_id: str | None = None
        self.spawn_channel_id: str | None = None
        self.spawn_message_id: str | None = None
        self.spawn_time = 0.0
        self.despawn_at: float | None = None  # None: never leaves on its own
        self.guild_id: str | None = None
        self.dungeon_thread_id: str | None = None

    @classmethod
    async def create(cls, instance_id: str):
        instance = cls(str(instance_id))
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_enemies WHERE instance_id = ?", (str(instance_id),)) as cursor:
                row = await cursor.fetchone()
                if row:
                    keys = row.keys()
                    instance.nickname = row["nickname"]
                    instance.rarity = row["rarity"] if ("rarity" in keys and row["rarity"]) else "Common"
                    instance.hp_current = float(row["hp_current"])
                    instance.hp_max = float(row["hp_max"])
                    instance.atk = float(row["atk"])
                    instance.defense = float(row["def"])
                    instance.taunted_by = row["taunted_by"]
                    instance.taunt_expire = float(row["taunt_expire"] or 0)
                    instance.is_boss = int(row["is_boss"] or 0)
                    instance.boss_next_attack = float(row["boss_next_attack"] or 0)
                    instance.boss_target_id = row["boss_target_id"]
                    instance.spawn_channel_id = row["spawn_channel_id"]
                    instance.spawn_message_id = row["spawn_message_id"]
                    instance.spawn_time = float(row["spawn_time"] or 0) if "spawn_time" in keys else 0.0
                    instance.despawn_at = row["despawn_at"]
                    instance.guild_id = row["guild_id"] if "guild_id" in keys else None
                    instance.dungeon_thread_id = row["dungeon_thread_id"] if "dungeon_thread_id" in keys else None
                    instance.is_registered = True
                    instance._mark_saved()
        return instance

    @property
    def is_alive(self) -> bool:
        return getattr(self, "hp_current", 0.0) > 0.0

    def get_power(self) -> float:
        """Return this enemy instance's combat power index."""
        return compute_entity_power(self.hp_max, self.atk, self.defense)

    def take_damage(self, amount: float) -> float:
        defense_val = float(getattr(self, "defense", 0.0))
        damage_mult = max(0.0, (100.0 - defense_val) / 100.0)

        effective_damage = round(float(amount) * damage_mult, 1)
        effective_damage = max(effective_damage, 0.1)

        self.hp_current = round(max(self.hp_current - effective_damage, 0.0), 1)
        return effective_damage

    def take_true_damage(self, amount: float) -> float:
        """Lose HP ignoring defense."""
        damage = round(float(amount), 1)
        self.hp_current = round(max(self.hp_current - damage, 0.0), 1)
        return damage

    async def get_active_taunter(self, now: float) -> str | None:
        """Return the Guardian this enemy must strike, clearing a taunt that expired or whose Guardian has fallen."""
        if self.taunted_by and now < self.taunt_expire and (await Player.create(self.taunted_by)).is_alive:
            return self.taunted_by
        self.taunted_by = None
        self.taunt_expire = 0.0
        return None

    def apply_taunt(self, user_id: str, expire_time: float):
        self.taunted_by = str(user_id)
        self.taunt_expire = float(expire_time)

    async def get_attacks_used(self, user_id: str) -> int:
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT attacks_used FROM enemy_attack_logs WHERE instance_id = ? AND user_id = ?",
                (self.instance_id, str(user_id)),
            ) as cursor:
                row = await cursor.fetchone()
                return int(row["attacks_used"]) if row else 0

    async def add_attack_used(self, user_id: str):
        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO enemy_attack_logs (instance_id, user_id, attacks_used)
                VALUES (?, ?, 1)
                ON CONFLICT(instance_id, user_id) DO UPDATE SET attacks_used = attacks_used + 1
                """,
                (self.instance_id, str(user_id)),
            )
            await db.commit()

    def _columns(self) -> dict:
        return {
            "nickname": self.nickname,
            "hp_current": float(self.hp_current),
            "hp_max": float(self.hp_max),
            "atk": float(self.atk),
            "def": float(self.defense),
            "taunted_by": self.taunted_by,
            "taunt_expire": float(self.taunt_expire),
            "is_boss": int(self.is_boss),
            "boss_next_attack": float(self.boss_next_attack),
            "boss_target_id": self.boss_target_id,
            "spawn_channel_id": self.spawn_channel_id,
            "spawn_message_id": self.spawn_message_id,
            "spawn_time": float(self.spawn_time),
            "despawn_at": self.despawn_at,
            "rarity": self.rarity,
            "guild_id": self.guild_id,
            "dungeon_thread_id": self.dungeon_thread_id,
        }

    async def _write(self, db):
        if self.is_alive:
            await super()._write(db)
        else:
            await db.execute("DELETE FROM active_enemies WHERE instance_id = ?", (self.instance_id,))
            await db.execute("DELETE FROM enemy_attack_logs WHERE instance_id = ?", (self.instance_id,))
