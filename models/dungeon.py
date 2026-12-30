"""Dungeons being explored."""
import json

from core.database import open_db
from core.paths import DB_FILE


class DungeonInstance:
    def __init__(self, thread_id: str):
        self.thread_id = str(thread_id)
        self.is_registered = False
        self.dungeon_type = "UNKNOWN_DUNGEON"
        self.current_floor = 1
        self.current_room_name = "ENTRANCE"
        self.path_history: list[str] = []
        self.guild_id: str | None = None
        self.allowed_players: list[str] = []
        self.room_cleared = 0
        self.expire_time = 0.0

    @classmethod
    async def create(cls, thread_id: str):
        instance = cls(str(thread_id))
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM dungeon_instances WHERE thread_id = ?", (str(thread_id),)) as cursor:
                row = await cursor.fetchone()
                if row:
                    keys = row.keys()
                    instance.dungeon_type = row["dungeon_type"]
                    instance.current_floor = int(row["current_floor"] or 1)
                    instance.current_room_name = row["current_room_name"]
                    instance.path_history = json.loads(row["path_history"]) if row["path_history"] else []
                    instance.guild_id = row["guild_id"] if "guild_id" in keys else None
                    instance.allowed_players = json.loads(row["allowed_players"]) if ("allowed_players" in keys and row["allowed_players"]) else []
                    instance.room_cleared = int(row["room_cleared"] or 0) if "room_cleared" in keys else 0
                    instance.expire_time = float(row["expire_time"] or 0.0) if "expire_time" in keys else 0.0
                    instance.is_registered = True
        return instance

    def start_dungeon(
        self,
        dungeon_type: str,
        starting_room: str,
        guild_id: str | None = None,
        allowed_players: list | None = None,
        expire_time: float = 0.0,
    ):
        self.dungeon_type = dungeon_type
        self.current_floor = 1
        self.current_room_name = starting_room
        self.path_history = [starting_room]
        self.guild_id = guild_id
        self.allowed_players = [str(u) for u in (allowed_players or [])]
        self.room_cleared = 0
        self.expire_time = float(expire_time)
        self.is_registered = True

    def move_to_room(self, next_room_name: str):
        self.current_room_name = next_room_name
        self.room_cleared = 0
        if hasattr(self, "path_history"):
            self.path_history.append(next_room_name)
        else:
            self.path_history = [next_room_name]

    async def save(self):
        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO dungeon_instances
                (thread_id, dungeon_type, current_floor, current_room_name, path_history, guild_id, allowed_players, room_cleared, expire_time)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.thread_id,
                    getattr(self, "dungeon_type", "UNKNOWN_DUNGEON"),
                    int(getattr(self, "current_floor", 1)),
                    getattr(self, "current_room_name", "ENTRANCE"),
                    json.dumps(getattr(self, "path_history", [])),
                    getattr(self, "guild_id", None),
                    json.dumps(getattr(self, "allowed_players", [])),
                    int(getattr(self, "room_cleared", 0)),
                    float(getattr(self, "expire_time", 0.0)),
                ),
            )
            await db.commit()

    async def delete(self):
        async with open_db(DB_FILE) as db:
            await db.execute("DELETE FROM dungeon_instances WHERE thread_id = ?", (self.thread_id,))
            await db.execute("DELETE FROM active_explorations WHERE thread_id = ?", (self.thread_id,))
            await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ?", (self.thread_id,))
            await db.execute("UPDATE parties SET active_dungeon_thread_id = NULL WHERE active_dungeon_thread_id = ?", (self.thread_id,))
            await db.execute("UPDATE players SET active_explore_thread_id = NULL WHERE active_explore_thread_id = ?", (self.thread_id,))
            await db.commit()
