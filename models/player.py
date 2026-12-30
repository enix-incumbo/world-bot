"""Players and the party they belong to."""
import json
import math

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.paths import DB_FILE, ITEMS_FILE, LEVELS_FILE, QUESTS_FILE
from core.telemetry import record_telemetry_event
from core.ui import EMOJI_ESSENCE, EMOJI_EXP
from models.base import TrackedRow

DEFAULT_EQUIP_SLOTS = {
    "[HEAD]": None,
    "[BODY]": None,
    "[ARMS]": None,
    "[LEGS]": None,
    "[FEET]": None,
    "[MAIN-HAND]": None,
    "[OFF-HAND]": None,
}


class Player(TrackedRow):
    _table = "players"
    _key = "user_id"

    def __init__(self, user_id: str):
        self.user_id = str(user_id)
        self.is_registered = False
        self.nickname = "Unknown"
        self.class_name = "WARRIOR"
        self.hp_current = 100.0
        self.hp_max = 100.0
        self.inventory: dict[str, int] = {}
        self.storage: dict[str, int] = {}
        self.equipped: dict[str, str | None] = DEFAULT_EQUIP_SLOTS.copy()
        self.target: str | None = None
        self.level = 1
        self.slay_last_used = 0.0
        self.taunt_last_used = 0.0
        self.bolt_last_used = 0.0
        self.heal_last_used = 0.0
        self.party_id: str | None = None
        self.exp_current = 0.0
        self.bonus_atk = 0
        self.gather_last_used = 0.0
        self.search_last_used = 0.0
        self.explore_last_used = 0.0
        self.hub_heal_last_used = 0.0
        self.home_guild_id: str | None = None
        self.status = "ALIVE"
        self.struggle_clicks = 0
        self.active_explore_thread_id: str | None = None
        self.sanctuary_thread_id: str | None = None
        self.sanctuary_message_id: str | None = None
        self.assault_last_used = 0.0
        self.active_assault_thread_id: str | None = None
        self.pending_level_ups = 0
        self.agency_unlocked = 0
        self.agency_key = "BASE"
        self.agency_mode = "AUTO"
        self.struggle_current = 0.0
        self.struggle_burned_total = 0.0
        self.bonus_def = 0
        self.bonus_hp = 0
        self.peak_hp_pct_since_down = 1.0
        self.agency_temp_focus: dict | None = None
        self.party_payments: list[tuple[str, int, int]] = []  # (user_id, exp, essence) owed to party members

    @classmethod
    async def create(cls, user_id: str):
        instance = cls(str(user_id))
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM players WHERE user_id = ?", (str(user_id),)) as cursor:
                row = await cursor.fetchone()
                if row:
                    keys = row.keys()
                    instance.nickname = row["nickname"]
                    instance.class_name = row["class_name"]

                    instance.hp_current = float(row["hp_current"])
                    instance.hp_max = float(row["hp_max"])

                    raw_equip = row["equipped"]
                    default_equip = DEFAULT_EQUIP_SLOTS.copy()

                    if raw_equip and raw_equip.startswith("{"):
                        loaded_equip = json.loads(raw_equip)
                        if "[WEAPON]" in loaded_equip:
                            loaded_equip["[MAIN-HAND]"] = loaded_equip.pop("[WEAPON]")
                        if "[ARMOR]" in loaded_equip:
                            loaded_equip["[OFF-HAND]"] = loaded_equip.pop("[ARMOR]")
                        legacy_feet_key = "[FEE" + "TS]"
                        if legacy_feet_key in loaded_equip:
                            loaded_equip["[FEET]"] = loaded_equip.pop(legacy_feet_key)
                        for slot_key in default_equip:
                            if slot_key not in loaded_equip:
                                loaded_equip[slot_key] = None
                        instance.equipped = {k: loaded_equip.get(k) for k in default_equip}
                    else:
                        if raw_equip and isinstance(raw_equip, str) and not raw_equip.startswith("{"):
                            default_equip["[MAIN-HAND]"] = raw_equip
                        instance.equipped = default_equip

                    instance.inventory = json.loads(row["inventory"]) if row["inventory"] else {}
                    instance.storage = json.loads(row["storage"]) if ("storage" in keys and row["storage"]) else {}

                    instance.target = row["target"]
                    instance.level = int(row["level"] or 1)

                    instance.slay_last_used = float(row["slay_last_used"] or 0)
                    instance.taunt_last_used = float(row["taunt_last_used"] or 0)
                    instance.bolt_last_used = float(row["bolt_last_used"] or 0)
                    instance.heal_last_used = float(row["heal_last_used"] or 0)
                    instance.party_id = row["party_id"]

                    instance.exp_current = float(row["exp_current"] or 0) if "exp_current" in keys else 0.0
                    instance.bonus_atk = int(row["bonus_atk"] or 0) if "bonus_atk" in keys else 0
                    instance.gather_last_used = float(row["gather_last_used"] or 0) if "gather_last_used" in keys else 0.0
                    instance.search_last_used = float(row["search_last_used"] or 0) if "search_last_used" in keys else 0.0
                    instance.hub_heal_last_used = float(row["hub_heal_last_used"] or 0) if "hub_heal_last_used" in keys else 0.0
                    instance.explore_last_used = float(row["explore_last_used"] or 0) if "explore_last_used" in keys else 0.0

                    instance.home_guild_id = row["home_guild_id"] if "home_guild_id" in keys else None
                    instance.status = row["status"] if ("status" in keys and row["status"]) else "ALIVE"
                    instance.struggle_clicks = int(row["struggle_clicks"] or 0) if "struggle_clicks" in keys else 0
                    instance.active_explore_thread_id = row["active_explore_thread_id"] if "active_explore_thread_id" in keys else None
                    instance.sanctuary_thread_id = row["sanctuary_thread_id"] if "sanctuary_thread_id" in keys else None
                    instance.sanctuary_message_id = row["sanctuary_message_id"] if "sanctuary_message_id" in keys else None
                    instance.assault_last_used = float(row["assault_last_used"] or 0) if "assault_last_used" in keys else 0.0
                    instance.active_assault_thread_id = row["active_assault_thread_id"] if "active_assault_thread_id" in keys else None

                    instance.pending_level_ups = int(row["pending_level_ups"] or 0)
                    instance.agency_unlocked = int(row["agency_unlocked"] or 0) if "agency_unlocked" in keys else 0
                    instance.agency_key = (
                        str(row["agency_key"] or "BASE") if "agency_key" in keys else "BASE"
                    )
                    instance.agency_mode = (
                        str(row["agency_mode"] or "AUTO") if "agency_mode" in keys else "AUTO"
                    )
                    instance.struggle_current = (
                        float(row["struggle_current"] or 0.0) if "struggle_current" in keys else 0.0
                    )
                    instance.struggle_burned_total = (
                        float(row["struggle_burned_total"] or 0.0) if "struggle_burned_total" in keys else 0.0
                    )
                    instance.bonus_def = int(row["bonus_def"] or 0) if "bonus_def" in keys else 0
                    instance.bonus_hp = int(row["bonus_hp"] or 0) if "bonus_hp" in keys else 0
                    if "peak_hp_pct_since_down" in keys and row["peak_hp_pct_since_down"] is not None:
                        instance.peak_hp_pct_since_down = float(row["peak_hp_pct_since_down"])
                    else:
                        instance.peak_hp_pct_since_down = 1.0
                    raw_focus = row["agency_temp_focus"] if "agency_temp_focus" in keys else None
                    parsed_focus: dict | None = None
                    if raw_focus:
                        try:
                            candidate = json.loads(raw_focus) if isinstance(raw_focus, str) else raw_focus
                            if isinstance(candidate, dict):
                                parsed_focus = candidate
                        except (TypeError, ValueError):
                            parsed_focus = None
                    instance.agency_temp_focus = parsed_focus

                    if instance.hp_current <= 0.0 and instance.status == "ALIVE":
                        instance.status = "DOWN"

                    instance.is_registered = True
                    instance._mark_saved()
        return instance

    @property
    def is_alive(self) -> bool:
        return getattr(self, "status", "ALIVE") == "ALIVE" and getattr(self, "hp_current", 0.0) > 0.0

    @property
    def is_down(self) -> bool:
        return getattr(self, "status", "ALIVE") == "DOWN" or (
            getattr(self, "status", "ALIVE") != "DEAD" and getattr(self, "hp_current", 0.0) <= 0.0
        )

    @property
    def is_dead(self) -> bool:
        return getattr(self, "status", "ALIVE") == "DEAD"

    def take_damage(self, amount: float, defense: float = 0.0) -> float:
        max_def = float(get_config().get("max_player_def_mitigation_pct", 75.0))
        eff_def = min(float(defense), max_def)
        damage_mult = max(0.0, (100.0 - eff_def) / 100.0)
        effective_damage = round(float(amount) * damage_mult, 1)
        effective_damage = max(effective_damage, 0.1)

        self.hp_current = round(max(self.hp_current - effective_damage, 0.0), 1)
        if self.hp_current <= 0.0 and getattr(self, "status", "ALIVE") != "DEAD":
            self.status = "DOWN"
            self.struggle_clicks = 0
        return effective_damage

    def sync_peak_hp(self) -> float:
        ratio = float(self.hp_current) / max(1.0, float(self.hp_max))
        self.peak_hp_pct_since_down = round(
            max(float(getattr(self, "peak_hp_pct_since_down", 0.0)), ratio),
            4,
        )
        return self.peak_hp_pct_since_down

    def heal(self, amount: float):
        if self.is_dead:
            return
        self.hp_current = round(min(self.hp_current + float(amount), self.hp_max), 1)
        if self.hp_current > 0.0 and getattr(self, "status", "ALIVE") == "DOWN":
            self.status = "ALIVE"
            self.struggle_clicks = 0
        self.sync_peak_hp()

    def full_heal(self):
        if self.is_dead:
            return
        self.hp_current = round(float(self.hp_max), 1)
        if self.hp_current > 0.0 and getattr(self, "status", "ALIVE") == "DOWN":
            self.status = "ALIVE"
            self.struggle_clicks = 0
        self.sync_peak_hp()

    def add_max_hp(self, delta: float, *, heal_delta: bool = True, track_bonus: bool = False):
        if self.is_dead:
            return
        delta_val = float(delta)
        self.hp_max = round(max(10.0, float(self.hp_max) + delta_val), 1)
        if heal_delta and delta_val > 0.0:
            self.hp_current = round(min(float(self.hp_current) + delta_val, self.hp_max), 1)
            if self.hp_current > 0.0 and getattr(self, "status", "ALIVE") == "DOWN":
                self.status = "ALIVE"
                self.struggle_clicks = 0
        else:
            self.hp_current = round(min(float(self.hp_current), self.hp_max), 1)
        if track_bonus:
            self.bonus_hp = max(0, int(round(int(getattr(self, "bonus_hp", 0)) + delta_val)))
        self.sync_peak_hp()

    def get_struggle_cap(self, cfg: dict | None = None) -> float:
        conf = cfg if cfg is not None else get_config()
        base_cap = float(conf.get("struggle_base_cap", 15.0))
        max_cap = float(conf.get("struggle_max_cap", 100.0))
        scale = float(conf.get("struggle_cap_growth_scale", 3.5))
        burned = max(0.0, float(getattr(self, "struggle_burned_total", 0.0)))
        return float(min(max_cap, base_cap + math.floor(scale * math.sqrt(burned))))

    def get_required_exp(self) -> int:
        levels_db = load_json(LEVELS_FILE)
        return int(levels_db.get(str(self.level), 999999))

    def can_level_up(self) -> bool:
        return getattr(self, "exp_current", 0) >= self.get_required_exp()

    def add_exp(self, amount: float):
        self.exp_current = round(float(getattr(self, "exp_current", 0)) + float(amount), 2)

    def get_total_atk(self, items_db: dict | None = None) -> float:
        """Compute total player ATK: permanent bonus_atk + equipped items ATK."""
        db = items_db if items_db is not None else load_json(ITEMS_FILE)
        bonus = float(getattr(self, "bonus_atk", 0.0))
        equip_atk = sum(
            db.get(item_name, {}).get("stats", {}).get("ATK", 0)
            for item_name in getattr(self, "equipped", {}).values()
            if item_name
        )
        return bonus + equip_atk

    def get_total_def(self, items_db: dict | None = None) -> float:
        """Compute total player DEF: permanent bonus_def + equipped items DEF."""
        db = items_db if items_db is not None else load_json(ITEMS_FILE)
        bonus = float(getattr(self, "bonus_def", 0.0))
        equip_def = sum(
            db.get(item_name, {}).get("stats", {}).get("DEF", 0)
            for item_name in getattr(self, "equipped", {}).values()
            if item_name
        )
        return bonus + equip_def

    def get_power(self, items_db: dict | None = None) -> float:
        """Compute official player POWER index (shared by /leaderboard and /assault)."""
        db = items_db if items_db is not None else load_json(ITEMS_FILE)
        tot_atk = self.get_total_atk(db)
        tot_def = self.get_total_def(db)
        lvl = int(getattr(self, "level", 1))
        hp_m = float(getattr(self, "hp_max", 100.0))
        return round(lvl * 20 + tot_atk * 3 + tot_def * 3 + (hp_m / 10.0), 1)

    @staticmethod
    def _calculate_slots(container: dict, items_db: dict) -> tuple[int, int]:
        standard_slots = 0
        material_slots = 0
        for item_name, qty in container.items():
            if qty <= 0:
                continue
            item_type = items_db.get(item_name, {}).get("type", "[UNKNOWN]")
            if item_type == "[MATERIAL]":
                material_slots += (qty + 8) // 9
            elif item_type == "[CONSUMABLE]":
                standard_slots += (qty + 98) // 99
            elif item_type in ("[WEAPON]", "[ARMOR]"):
                standard_slots += qty
        return standard_slots, material_slots

    def add_item(self, item_name: str, item_type: str, amount: int = 1) -> bool:
        if amount <= 0:
            return False
        items_db = load_json(ITEMS_FILE)
        current_qty = self.inventory.get(item_name, 0)
        new_qty = current_qty + amount

        temp_inv = self.inventory.copy()
        temp_inv[item_name] = new_qty

        standard_slots, material_slots = self._calculate_slots(temp_inv, items_db)

        # [ESSENCES] take zero inventory weight and bypass slot limits
        if item_type != "[ESSENCES]":
            if item_type == "[MATERIAL]" and material_slots > 18:
                return False
            if item_type in ("[WEAPON]", "[ARMOR]", "[CONSUMABLE]") and standard_slots > 12:
                return False

        self.inventory[item_name] = new_qty
        return True

    def remove_item(self, item_name: str, amount: int = 1) -> bool:
        if item_name in self.inventory and self.inventory[item_name] >= amount:
            self.inventory[item_name] -= amount
            if self.inventory[item_name] <= 0:
                del self.inventory[item_name]
            return True
        return False

    def add_to_storage(self, item_name: str, item_type: str, amount: int = 1) -> bool:
        """Store items in personal [STORAGE] (12 Standard slots, 18 Material slots; no ESSENCE)."""
        if amount <= 0 or item_type == "[ESSENCES]" or item_name == "[ESSENCE]":
            return False
        items_db = load_json(ITEMS_FILE)
        current_qty = self.storage.get(item_name, 0)
        new_qty = current_qty + amount

        temp_storage = self.storage.copy()
        temp_storage[item_name] = new_qty

        standard_slots, material_slots = self._calculate_slots(temp_storage, items_db)

        if item_type == "[MATERIAL]" and material_slots > 18:
            return False
        if item_type in ("[WEAPON]", "[ARMOR]", "[CONSUMABLE]") and standard_slots > 12:
            return False

        self.storage[item_name] = new_qty
        return True

    def remove_from_storage(self, item_name: str, amount: int = 1) -> bool:
        if item_name in self.storage and self.storage[item_name] >= amount:
            self.storage[item_name] -= amount
            if self.storage[item_name] <= 0:
                del self.storage[item_name]
            return True
        return False

    def equip_item(self, item_name: str, slot_name: str):
        if slot_name in self.equipped:
            self.equipped[slot_name] = item_name

    def consume_item(self, item_name: str):
        self.remove_item(item_name, 1)

    async def progress_quest(self, req_type: str, req_target: str, amount: int = 1) -> str:
        """
        Advance matching active quests for this player.
        Call it while holding this player's lock: when a quest completes, this player is saved together with it.
        Then release the lock and call `pay_party_members()` to credit the other members.
        """
        quests_db = load_json(QUESTS_FILE)
        resolution_message = ""
        completed_quests: list[dict] = []

        async with transaction() as db:
            async with db.execute(
                "SELECT quest_name, progress FROM player_quests WHERE user_id = ? AND status = 1",
                (self.user_id,),
            ) as cursor:
                active_quests = await cursor.fetchall()

            for row in active_quests:
                q_name = row["quest_name"]
                current_progress = int(row["progress"] or 0)
                q_data = quests_db.get(q_name)

                if not q_data:
                    continue

                if q_data.get("req_type") == req_type and q_data.get("req_target") == req_target:
                    new_progress = current_progress + amount
                    req_amount = int(q_data.get("req_amount", 1))

                    await db.execute(
                        "UPDATE player_quests SET progress = ? WHERE user_id = ? AND quest_name = ?",
                        (new_progress, self.user_id, q_name),
                    )

                    if new_progress >= req_amount:
                        r_exp = int(q_data.get("reward_exp", 0))
                        r_essence = int(q_data.get("reward_essence", q_data.get("reward_gold", 0)))

                        involved_members: list[str] = []
                        leader_id = self.user_id

                        if getattr(self, "party_id", None):
                            async with db.execute(
                                """
                                SELECT p.user_id FROM players p
                                JOIN player_quests pq ON p.user_id = pq.user_id
                                WHERE p.party_id = ? AND pq.quest_name = ? AND pq.status = 1
                                """,
                                (self.party_id, q_name),
                            ) as cursor_party:
                                involved_members = [str(r["user_id"]) for r in await cursor_party.fetchall()]

                            async with db.execute(
                                "SELECT leader_id FROM parties WHERE party_id = ?",
                                (self.party_id,),
                            ) as cursor_leader:
                                l_row = await cursor_leader.fetchone()
                                if l_row and l_row["leader_id"]:
                                    leader_id = str(l_row["leader_id"])
                        else:
                            involved_members = [self.user_id]

                        if not involved_members:
                            involved_members = [self.user_id]

                        member_count = len(involved_members)
                        base_exp = r_exp // member_count
                        rem_exp = r_exp % member_count
                        base_essence = r_essence // member_count
                        rem_essence = r_essence % member_count

                        for m_id in involved_members:
                            m_exp = base_exp + (rem_exp if m_id == leader_id else 0)
                            m_essence = base_essence + (rem_essence if m_id == leader_id else 0)

                            await db.execute(
                                "UPDATE player_quests SET status = 2 WHERE user_id = ? AND quest_name = ?",
                                (m_id, q_name),
                            )

                            if m_id == self.user_id:
                                self.add_exp(m_exp)
                                if m_essence > 0:
                                    self.add_item("[ESSENCE]", "[ESSENCES]", m_essence)
                            else:
                                self.party_payments.append((m_id, m_exp, m_essence))

                        resolution_message += (
                            f"\n\n🎉 **QUEST COMPLETED:** [{q_name}]\n"
                            f"*Reward split across {member_count} member(s):* "
                            f"**{EMOJI_EXP} {base_exp} EXP** and **{EMOJI_ESSENCE} {base_essence} [ESSENCE]** each! "
                            f"*(Remainder awarded to the Leader)*"
                        )
                        completed_quests.append({
                            "quest_name": q_name,
                            "req_type": req_type,
                            "req_target": req_target,
                            "member_count": member_count,
                            "reward_exp": r_exp,
                            "reward_essence": r_essence,
                            "is_party": member_count > 1,
                        })

            if resolution_message:
                await self.save(db)

        for q_info in completed_quests:
            record_telemetry_event("QUEST_COMPLETED", self.user_id, q_info, guild_id=self.home_guild_id)

        return resolution_message

    async def pay_party_members(self):
        """Credit the party members owed a share by `progress_quest`. Call it without holding any player lock."""
        while self.party_payments:
            m_id, m_exp, m_essence = self.party_payments.pop()
            async with get_entity_lock(f"player_{m_id}"):
                member = await Player.create(m_id)
                if member.is_registered:
                    member.add_exp(m_exp)
                    member.add_item("[ESSENCE]", "[ESSENCES]", m_essence)
                    await member.save()

    def _columns(self) -> dict:
        return {
            "nickname": self.nickname,
            "class_name": self.class_name,
            "hp_current": float(self.hp_current),
            "hp_max": float(self.hp_max),
            "equipped": json.dumps(self.equipped),
            "inventory": json.dumps(self.inventory),
            "target": self.target,
            "level": int(self.level),
            "slay_last_used": float(self.slay_last_used),
            "taunt_last_used": float(self.taunt_last_used),
            "bolt_last_used": float(self.bolt_last_used),
            "heal_last_used": float(self.heal_last_used),
            "party_id": self.party_id,
            "exp_current": float(self.exp_current),
            "bonus_atk": int(self.bonus_atk),
            "gather_last_used": float(self.gather_last_used),
            "hub_heal_last_used": float(self.hub_heal_last_used),
            "search_last_used": float(self.search_last_used),
            "explore_last_used": float(self.explore_last_used),
            "home_guild_id": self.home_guild_id,
            "status": self.status,
            "struggle_clicks": int(self.struggle_clicks),
            "storage": json.dumps(self.storage),
            "active_explore_thread_id": self.active_explore_thread_id,
            "sanctuary_thread_id": self.sanctuary_thread_id,
            "sanctuary_message_id": self.sanctuary_message_id,
            "assault_last_used": float(self.assault_last_used),
            "active_assault_thread_id": self.active_assault_thread_id,
            "pending_level_ups": int(self.pending_level_ups),
            "agency_unlocked": int(bool(self.agency_unlocked)),
            "agency_key": str(self.agency_key or "BASE"),
            "agency_mode": str(self.agency_mode or "AUTO"),
            "struggle_current": float(self.struggle_current),
            "struggle_burned_total": float(self.struggle_burned_total),
            "bonus_def": int(self.bonus_def),
            "bonus_hp": int(self.bonus_hp),
            "peak_hp_pct_since_down": float(self.peak_hp_pct_since_down),
            "agency_temp_focus": json.dumps(self.agency_temp_focus) if self.agency_temp_focus else None,
        }


async def is_nickname_taken(db, nickname: str, guild_id: str) -> bool:
    """Nicknames identify players in commands such as /heal, so each World allows them once."""
    async with db.execute(
        "SELECT 1 FROM players WHERE nickname = ? COLLATE NOCASE AND (home_guild_id = ? OR home_guild_id IS NULL)",
        (nickname, guild_id),
    ) as cur:
        return await cur.fetchone() is not None


async def remove_from_party(db, user_id: str, party_id: str) -> str | None:
    """
    Update a party after `user_id` left it (their party_id must already be changed in the same transaction):
    disband it if empty, otherwise hand over leadership if the leader left. Returns the new leader's nickname.
    """
    async with db.execute("SELECT user_id, nickname FROM players WHERE party_id = ? LIMIT 1", (party_id,)) as cur:
        heir = await cur.fetchone()
    if not heir:
        await db.execute("DELETE FROM parties WHERE party_id = ?", (party_id,))
        return None
    cur = await db.execute(
        "UPDATE parties SET leader_id = ? WHERE party_id = ? AND leader_id = ?",
        (heir["user_id"], party_id, user_id),
    )
    return heir["nickname"] if cur.rowcount else None
