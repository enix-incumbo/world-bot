"""Course of a World expedition, from recruitment to the cave."""
import json
import logging
import random
import time
from contextlib import AsyncExitStack
from weakref import WeakSet

import discord
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock, lock_players
from core.logs import log_ignored
from core.paths import DB_FILE, EXPEDITIONS_FILE
from core.tasks import run_in_background
from core.telemetry import record_telemetry_event
from core.ui import normalize_zone_name
from core.ui_render import fmt_num
from models.enemy import Enemy
from models.player import Player
from services.adventure_ui import (
    AdventureActionView,
    build_expedition_closed_stage_view,
    build_expedition_departed_details,
    build_expedition_finish_v2,
    build_expedition_intro_v2,
    build_expedition_recruit_copy,
    build_expedition_stage_copy,
    edit_adventure_interaction,
    render_adventure_narrator_card,
    send_hybrid_narrator_message,
)
from services.combat import send_enemy_battle_card
from services.down import check_player_can_act, send_down_prompt
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_DOWN,
    NARRATOR_CARD_FILENAME,
    HybridNarratorView,
    v2_edit_or_replace,
)

logger = logging.getLogger(__name__)

# After a restart, players get at least this long to react to the current stage
RESTART_GRACE_SEC = 300

# Worlds whose expedition is being advanced right now: the loop and the launch button must not overlap
_ADVANCING: set[str] = set()

# Live persistent expedition views per guild_id so expired stages can call .stop() and release ViewStore entries
_ACTIVE_EXPEDITION_VIEWS: dict[str, WeakSet] = {}


def _track_expedition_view(guild_id: str, view: discord.ui.LayoutView) -> None:
    _ACTIVE_EXPEDITION_VIEWS.setdefault(str(guild_id), WeakSet()).add(view)


def _stop_expedition_views(guild_id: str) -> None:
    tracked = _ACTIVE_EXPEDITION_VIEWS.pop(str(guild_id), None)
    if not tracked:
        return
    for view in list(tracked):
        view.stop()


# ==============================================================================
# SAVED STATE
# ==============================================================================

def get_stages() -> list[dict]:
    return load_json(EXPEDITIONS_FILE).get("forest", {}).get("stages", [])


def get_stage_duration() -> float:
    return max(15.0, float(get_config()["expedition_duration_sec"]) / max(1, len(get_stages())))


def scale_damage(amount: float) -> float:
    """Damage of penalties and disasters; config.playtest.json softens it so that a lone tester can see every stage."""
    return float(amount) * float(get_config()["expedition_damage_multiplier"])


def get_unit_key(player: Player) -> str:
    """A [PARTY] reacts to disasters as one unit; everybody else reacts alone."""
    return f"party_{player.party_id}" if player.party_id else f"solo_{player.user_id}"


async def load_expedition(guild_id: str) -> dict | None:
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT * FROM expedition_instances WHERE guild_id = ?", (guild_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    return {**dict(row), "participants": json.loads(row["participants"]), "stage_data": json.loads(row["stage_data"])}


async def save_expedition(db, exp: dict):
    """Save every column. Call it while holding the `expedition_<guild>` lock, with an exp loaded under it."""
    values = {**exp, "participants": json.dumps(exp["participants"]), "stage_data": json.dumps(exp["stage_data"])}
    guild_id = values.pop("guild_id")
    await db.execute(
        f"UPDATE expedition_instances SET {', '.join(f'{name} = ?' for name in values)} WHERE guild_id = ?",
        (*values.values(), guild_id),
    )


async def resume_expeditions():
    """At startup, extend deadlines that passed (or are about to) while nobody could play."""
    now = time.time()
    async with transaction() as db:
        async with db.execute("SELECT guild_id, status, current_stage, stage_end FROM expedition_instances WHERE status != 'ENDED'") as cur:
            rows = await cur.fetchall()
        for row in rows:
            recruiting = row["status"] == "RECRUITING"
            usual_time = float(get_config()["expedition_join_window_sec"]) if recruiting else get_stage_duration()
            stage_end = max(row["stage_end"], now + min(RESTART_GRACE_SEC, usual_time))
            end_time = 0 if recruiting else stage_end + (len(get_stages()) - row["current_stage"]) * usual_time
            await db.execute(
                "UPDATE expedition_instances SET stage_end = ?, end_time = ? WHERE guild_id = ?",
                (stage_end, end_time, row["guild_id"]),
            )
        await db.execute(
            "UPDATE worlds SET expedition_active = 0 WHERE guild_id NOT IN "
            "(SELECT guild_id FROM expedition_instances WHERE status != 'RECRUITING')"
        )


# ==============================================================================
# BUTTONS (persistent: they keep working after a restart)
# ==============================================================================

async def format_expedition_roster(participants: list[str]) -> str:
    """Format the participant roster grouped by [PARTY] with ungrouped players shown as [SOLO]."""
    parties: dict[str, list[str]] = {}
    solos = []
    for uid in participants:
        p = await Player.create(uid)
        if not p.is_registered:
            continue
        state = "[ALIVE]" if p.is_alive else ("[DOWN]" if p.is_down else "[DEAD]")
        hp_str = f"{fmt_num(p.hp_current)}/{fmt_num(p.hp_max)} [HP]"
        if p.party_id:
            parties.setdefault(p.party_id, []).append(f"{p.nickname} ({state} {hp_str})")
        else:
            solos.append(f"**{p.nickname}** ({state} {hp_str})")

    lines = []
    async with open_db(DB_FILE) as db:
        for party_id, members in parties.items():
            async with db.execute("SELECT party_name FROM parties WHERE party_id = ?", (party_id,)) as cur:
                row = await cur.fetchone()
            party_label = row["party_name"] if row else "Party"
            lines.append(f"- **[PARTY]** {party_label} — " + ", ".join(members))
    if solos:
        lines.append("- **[SOLO]** " + " | ".join(solos))
    return "\n".join(lines) if lines else "- No survivors remaining."


def format_damage(player: Player, taken: float, note: str = "") -> str:
    state = " **[DOWN]**" if player.is_down else f" (`{fmt_num(player.hp_current)}/{fmt_num(player.hp_max)} [HP]`)"
    return f"- **{player.nickname}**{note}: `-{fmt_num(taken)} [HP]`{state}"


class ExpeditionRecruitView(AdventureActionView):
    def __init__(
        self,
        guild_id: str,
        participant_count: int = 1,
        *,
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_DOWN,
    ):
        self.guild_id = str(guild_id)

        self.btn_join_exp = discord.ui.Button(
            label=f"[JOIN EXPEDITION] ({participant_count})",
            style=discord.ButtonStyle.danger,
            custom_id=f"exp:join:{self.guild_id}",
        )
        self.btn_join_exp.callback = self._on_join_exp

        self.btn_start_now = discord.ui.Button(
            label="[LAUNCH NOW]",
            style=discord.ButtonStyle.success,
            custom_id=f"exp:launch:{self.guild_id}",
        )
        self.btn_start_now.callback = self._on_start_now

        super().__init__(
            filename,
            description="[GLOBAL EXPEDITION CALL]",
            details_text=details_text or "## [GLOBAL EXPEDITION CALL]",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[[self.btn_join_exp, self.btn_start_now]],
            timeout=None,
        )
        _track_expedition_view(self.guild_id, self)

    async def _on_join_exp(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        if not await check_player_can_act(interaction, await Player.create(user_id)):
            return

        refusal = None
        async with get_entity_lock(f"expedition_{self.guild_id}"):
            exp = await load_expedition(self.guild_id)
            if not exp or exp["status"] != "RECRUITING":
                refusal = "❌ The expedition has already departed!"
            elif user_id in exp["participants"]:
                refusal = "✅ You are already enlisted in this expedition!"
            else:
                exp["participants"].append(user_id)
                async with transaction() as db:
                    await save_expedition(db, exp)
        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        count = len(exp["participants"])
        self.btn_join_exp.label = f"[JOIN EXPEDITION] ({count})"
        roster = await format_expedition_roster(exp["participants"])
        initiator = await Player.create(exp["participants"][0])
        initiator_nick = initiator.nickname if initiator.is_registered else "Expedition Leader"
        _, details_text, _ = build_expedition_recruit_copy(
            initiator_nick,
            exp["channel_id"],
            exp["stage_end"],
            roster,
            count,
            include_everyone=False,
        )
        self.update_details(details_text)
        await edit_adventure_interaction(interaction, self)

    async def _on_start_now(self, interaction: discord.Interaction):
        is_admin = interaction.user.guild_permissions.administrator if interaction.guild else False
        refusal = None
        async with get_entity_lock(f"expedition_{self.guild_id}"):
            exp = await load_expedition(self.guild_id)
            if not exp or exp["status"] != "RECRUITING" or exp["stage_end"] <= 0:
                refusal = "❌ The expedition has already departed!"
            elif str(interaction.user.id) != exp["participants"][0] and not is_admin:
                refusal = "❌ Only the `/expedition` initiator (or an Administrator) can launch early!"
            else:
                exp["stage_end"] = 0
                async with transaction() as db:
                    await save_expedition(db, exp)
        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        run_in_background(advance_expedition(interaction.client, self.guild_id), name=f"expedition-{self.guild_id}")
        roster = await format_expedition_roster(exp["participants"])
        self.update_details(
            build_expedition_departed_details(len(exp["participants"]), roster),
            accent_color=ACCENT_ALIVE,
            disable_buttons=True,
        )
        self.stop()
        await edit_adventure_interaction(interaction, self)


class ExpeditionDisasterView(AdventureActionView):
    """Allow each [PARTY] (any member answers for the group) and [SOLO] explorer to react to a disaster stage."""

    def __init__(
        self,
        guild_id: str,
        stage_number: int,
        stage: dict,
        *,
        filename: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_AMBER,
    ):
        self.guild_id = str(guild_id)
        self.stage_number = stage_number

        buttons: list[discord.ui.Button] = []
        for choice in stage.get("choices", []):
            btn = discord.ui.Button(
                label=choice["label"][:80],
                style=discord.ButtonStyle.primary,
                custom_id=f"exp:react:{self.guild_id}:{stage_number}:{choice['id']}"[:100],
            )
            btn.callback = self.make_disaster_callback(choice)
            buttons.append(btn)

        rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)] if buttons else None
        super().__init__(
            filename,
            description=f"[STAGE {stage_number}]",
            details_text=details_text or f"## [STAGE {stage_number}]",
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=rows,
            timeout=None,
        )
        _track_expedition_view(self.guild_id, self)

    def make_disaster_callback(self, choice: dict):
        async def callback(interaction: discord.Interaction):
            user_id = str(interaction.user.id)
            if not await check_player_can_act(interaction, await Player.create(user_id)):
                return
            await interaction.response.defer()

            async with get_entity_lock(f"expedition_{self.guild_id}"):
                refusal, title, lines = await self._react(user_id, choice)
            if refusal:
                return await interaction.followup.send(refusal, ephemeral=True)

            await interaction.followup.send(f"**{title}** — {choice.get('result_text', 'Maneuver executed.')}\n" + "\n".join(lines))

            # Prompt STRUGGLE / GIVE UP immediately via Wave 3A V2 card if the clicker dropped [DOWN]
            player = await Player.create(user_id)
            if player.is_down:
                await send_down_prompt(interaction, player, ephemeral=True, bot=interaction.client)

        return callback

    async def _react(self, user_id: str, choice: dict) -> tuple[str | None, str, list[str]]:
        """Apply a choice to the player's whole unit, once per stage. Returns (refusal, unit title, damage lines)."""
        exp = await load_expedition(self.guild_id)
        if not exp or exp["status"] != "ACTIVE" or exp["current_stage"] != self.stage_number or time.time() >= exp["stage_end"]:
            return "⌛ This hazard is already over!", "", []
        if user_id not in exp["participants"]:
            return "❌ You are not part of the active `/expedition`!", "", []

        async with lock_players(*exp["participants"]):
            players = [await Player.create(uid) for uid in exp["participants"]]
            player = next(p for p in players if p.user_id == user_id)
            unit_key = get_unit_key(player)
            if unit_key in exp["stage_data"]["responded"]:
                return "✅ Your unit has already reacted to this hazard!", "", []
            unit = [p for p in players if p.is_registered and p.is_alive and get_unit_key(p) == unit_key]
            if player not in unit:
                return "❌ You cannot react in your current state!", "", []

            if item := choice.get("consume_item"):
                owner = next((p for p in unit if p.inventory.get(item, 0) > 0), None)
                if owner:
                    owner.remove_item(item, 1)
                damage = choice.get("damage_if_item", 5) if owner else choice.get("damage_no_item", 20)
            elif needed_class := choice.get("bonus_class"):
                has_class = any(p.class_name == needed_class for p in unit)
                damage = choice.get("damage_with_class", 8) if has_class else choice.get("damage_without_class", 25)
            else:
                damage = random.randint(choice.get("damage_min", 10), choice.get("damage_max", 25))

            damage = scale_damage(damage)
            lines = [format_damage(p, p.take_damage(damage, p.get_total_def())) for p in unit]
            exp["stage_data"]["responded"].append(unit_key)
            async with transaction() as db:
                for p in unit:
                    await p.save(db)
                await save_expedition(db, exp)

        record_telemetry_event(
            "EXPEDITION_EVENT",
            user_id,
            {
                "event": "DISASTER_REACT",
                "stage": int(self.stage_number),
                "choice_id": choice.get("id"),
                "unit_size": len(unit),
            },
            guild_id=self.guild_id,
        )

        return None, f"🛡️ [PARTY] led by {player.nickname}" if player.party_id else f"👤 [SOLO] {player.nickname}", lines


# ==============================================================================
# PROGRESS
# ==============================================================================

async def _get_channel(bot: commands.Bot, channel_id) -> discord.TextChannel | None:
    try:
        return bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
    except Exception:
        log_ignored(logger, "_get_channel")
        return None


async def _send_report(channel, title: str, lines: list[str]):
    """Send a list of any length, split to respect Discord's 2000-character limit."""
    text = title
    for line in lines:
        if len(text) + len(line) > 1900:
            await channel.send(text)
            text = line
        else:
            text += "\n" + line
    await channel.send(text)


def _build_stage_enemy(exp: dict, stage: dict, explorer_count: int) -> Enemy:
    enemy = Enemy(f"exp_{exp['channel_id']}_{int(time.time())}_{random.randint(1000, 9999)}")
    enemy.nickname = stage.get("enemy", "Wild Wolf")
    enemy.rarity = "Epic" if stage["type"] == "final_boss" else "Rare"
    # DESIGN NOTE: the expedition is the final challenge that expands a World, meant for a real group. Scaling for at least
    # 5 players is a low starting point: raise `expedition_min_scaling_players` when balancing. Lower it only in
    # config.playtest.json, and never remove stages to make it easier.
    enemy.hp_max = enemy.hp_current = int(stage.get("base_hp_per_player", 30)) * max(int(get_config()["expedition_min_scaling_players"]), explorer_count)
    enemy.atk = int(stage.get("atk", 10))
    enemy.defense = int(stage.get("def", 3))
    enemy.spawn_channel_id = exp["channel_id"]
    enemy.spawn_time = time.time()
    enemy.guild_id = exp["guild_id"]
    return enemy


async def _next_stage(exp: dict) -> tuple[str, list[str]]:
    """
    Close the current stage (or the recruitment) and enter the next one. The damage and the new stage are saved
    together, so nobody is punished twice. Returns (title, lines) of the damage report.
    """
    now = time.time()
    stages = get_stages()
    recruiting = exp["status"] == "RECRUITING"
    old_enemy_id = exp["stage_data"].get("enemy_id")
    title, lines = "", []

    async with AsyncExitStack() as stack:
        if old_enemy_id:
            await stack.enter_async_context(get_entity_lock(f"enemy_{old_enemy_id}"))
        await stack.enter_async_context(lock_players(*exp["participants"]))
        players = [p for p in [await Player.create(uid) for uid in exp["participants"]] if p.is_registered]

        old_enemy = await Enemy.create(old_enemy_id) if old_enemy_id else None
        if old_enemy and old_enemy.is_registered and old_enemy.is_alive:
            damage = scale_damage(stages[exp["current_stage"] - 1].get("penalty_damage", 30))
            title = f"💥 **The {old_enemy.nickname} horde was not eliminated in time and overwhelms the expedition!**"
            lines = [format_damage(p, p.take_damage(damage, p.get_total_def())) for p in players if p.is_alive]
            lines = lines or ["*No targets left standing.*"]
            old_enemy.hp_current = 0
        elif not recruiting and stages[exp["current_stage"] - 1]["type"] == "disaster":
            damage = scale_damage(stages[exp["current_stage"] - 1].get("unanswered_damage", 35))
            responded = exp["stage_data"]["responded"]
            idle = [p for p in players if p.is_alive and get_unit_key(p) not in responded]
            lines = [format_damage(p, p.take_damage(damage, p.get_total_def()), " *(No reaction)*") for p in idle]
            title = "⚠️ **Those who failed to react in time suffer the full disaster impact:**" if lines else ""

        explorers = [p for p in players if not p.is_dead]
        new_enemy = None
        if explorers and exp["current_stage"] < len(stages):
            stage = stages[exp["current_stage"]]
            if stage["type"] != "disaster":
                new_enemy = _build_stage_enemy(exp, stage, len(explorers))
            exp["status"] = "ACTIVE"
            exp["current_stage"] += 1
            exp["stage_end"] = now + get_stage_duration()
            exp["end_time"] = exp["stage_end"] + (len(stages) - exp["current_stage"]) * get_stage_duration()
            exp["stage_data"] = {"enemy_id": new_enemy and new_enemy.instance_id, "responded": [], "shown": []}
        else:
            exp["status"] = "ENDED"
            exp["stage_end"] = exp["end_time"] = now
            exp["stage_data"] = {"survivors": [p.nickname for p in players if p.is_alive]}

        async with transaction() as db:
            if recruiting:
                exp["start_time"] = now
                await db.execute("UPDATE worlds SET expedition_active = 1 WHERE guild_id = ?", (exp["guild_id"],))
                await db.execute("DELETE FROM active_enemies WHERE spawn_channel_id = ?", (exp["channel_id"],))
            for p in players:
                await p.save(db)
            if old_enemy and old_enemy.is_registered:
                await old_enemy.save(db)
            if new_enemy:
                await new_enemy.save(db)
            await save_expedition(db, exp)

    if recruiting and exp["status"] == "ACTIVE":
        record_telemetry_event(
            "EXPEDITION_EVENT",
            exp["participants"][0] if exp["participants"] else "SYSTEM",
            {
                "event": "START",
                "stage": int(exp["current_stage"]),
                "participants_count": len(exp["participants"]),
            },
            guild_id=str(exp["guild_id"]),
        )
    elif not recruiting and exp["status"] == "ACTIVE":
        record_telemetry_event(
            "EXPEDITION_EVENT",
            exp["participants"][0] if exp["participants"] else "SYSTEM",
            {
                "event": "STAGE_ADVANCE",
                "stage": int(exp["current_stage"]),
                "participants_count": len(exp["participants"]),
                "alive_count": sum(1 for p in players if p.is_alive),
            },
            guild_id=str(exp["guild_id"]),
        )
    return title, lines


async def _mark_shown(exp: dict, step: str, **details):
    """Remember that a part of the current stage is on Discord."""
    async with get_entity_lock(f"expedition_{exp['guild_id']}"):
        fresh = await load_expedition(exp["guild_id"])
        if fresh and fresh["status"] == "ACTIVE" and fresh["current_stage"] == exp["current_stage"]:
            fresh["stage_data"]["shown"].append(step)
            fresh["stage_data"].update(details)
            async with transaction() as db:
                await save_expedition(db, fresh)


async def _show_stage(bot: commands.Bot, exp: dict, channel: discord.TextChannel):
    """Send the parts of the current stage that are not on Discord yet."""
    stages = get_stages()
    number, stage, shown = exp["current_stage"], stages[exp["current_stage"] - 1], exp["stage_data"]["shown"]
    is_disaster = stage["type"] == "disaster"
    needed = {"stage"} | ({"intro"} if number == 1 else set()) | (set() if is_disaster else {"enemy"})
    if needed <= set(shown):
        return
    pings = " ".join(f"<@{uid}>" for uid in exp["participants"][:80])
    roster = await format_expedition_roster(exp["participants"])

    if "intro" in needed and "intro" not in shown:
        try:
            await channel.purge(limit=100)
        except Exception:
            log_ignored(logger, "_show_stage")
        info = load_json(EXPEDITIONS_FILE)["forest"]
        end_ts = int(exp["end_time"])
        intro_view, card_bytes = await build_expedition_intro_v2(
            info.get("expedition_name", "FOREST EXPEDITION"),
            info.get("intro_narrative", ""),
            end_ts,
            len(stages),
            len(exp["participants"]),
            roster,
            pings,
        )
        msg = await send_hybrid_narrator_message(channel, intro_view, card_bytes)
        await _mark_shown(exp, "intro")
        try:
            await msg.pin()
        except Exception:
            log_ignored(logger, "_show_stage")

    if "stage" not in shown:
        narrator_text, details_text, fallback_text, accent = build_expedition_stage_copy(
            number,
            len(stages),
            stage,
            exp["stage_end"],
            roster,
            pings,
        )
        card_bytes = await render_adventure_narrator_card(
            narrator_text,
            highlight_terms=("FOREST", "CAVE", f"STAGE {number}"),
        )
        if is_disaster:
            view = ExpeditionDisasterView(
                exp["guild_id"],
                number,
                stage,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=accent,
            )
        else:
            view = HybridNarratorView(
                NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                description=f"[STAGE {number}/{len(stages)}]",
                details_text=details_text,
                fallback_text=None if card_bytes is not None else fallback_text,
                accent_color=accent,
                timeout=None,
            )
        msg = await send_hybrid_narrator_message(channel, view, card_bytes)
        await _mark_shown(exp, "stage", **({"message_id": msg.id} if is_disaster else {}))

    if "enemy" in needed and "enemy" not in shown:
        enemy = await Enemy.create(exp["stage_data"]["enemy_id"])
        if enemy.is_registered:
            msg = await send_enemy_battle_card(
                channel,
                enemy,
                bot=bot,
                subtitle="Eliminate this threat before the stage expires, or it will overrun the expedition.",
                context_tag="[FINAL BOSS]" if stage["type"] == "final_boss" else "[EXPEDITION]",
                footer=f"Stage {number}/{len(stages)}",
            )
            if msg is not None and getattr(msg, "id", None) is not None:
                enemy.spawn_message_id = str(msg.id)
                await enemy.save()
        await _mark_shown(exp, "enemy")


async def _open_cave(bot: commands.Bot, world) -> discord.TextChannel | None:
    """Return the #cave channel of a World, creating it if needed."""
    guild = bot.get_guild(int(world["guild_id"]))
    category = discord.utils.get(guild.categories, id=int(world["category_id"])) if guild and world["category_id"] else None
    if not category:
        return None
    existing = next((c for c in category.text_channels if normalize_zone_name(c.name) == "cave"), None)
    return existing or await guild.create_text_channel("cave", category=category)


async def _finish(bot: commands.Bot, exp: dict, channel: discord.TextChannel | None):
    """Announce the outcome, unlock #cave if somebody survived and give #forest back to normal activity."""
    survivors = exp["stage_data"]["survivors"]
    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT * FROM worlds WHERE guild_id = ?", (exp["guild_id"],)) as cur:
            world = await cur.fetchone()

    cave = None
    if survivors and world:
        try:
            cave = await _open_cave(bot, world)
        except Exception:
            log_ignored(logger, "_finish")

    async with transaction() as db:
        await db.execute("DELETE FROM expedition_instances WHERE guild_id = ?", (exp["guild_id"],))
        await db.execute(
            "UPDATE worlds SET expedition_active = 0, cave_unlocked = max(cave_unlocked, ?) WHERE guild_id = ?",
            (int(bool(survivors)), exp["guild_id"]),
        )

    record_telemetry_event(
        "EXPEDITION_EVENT",
        exp["participants"][0] if exp.get("participants") else "SYSTEM",
        {
            "event": "VICTORY" if survivors else "DEFEAT",
            "participants_count": len(exp.get("participants", [])),
            "survivors_count": len(survivors),
            "cave_unlocked": bool(survivors),
        },
        guild_id=str(exp["guild_id"]),
    )

    hub = await _get_channel(bot, world["hub_channel_id"]) if world and world["hub_channel_id"] else None
    pings = " ".join(f"<@{uid}>" for uid in exp["participants"][:80])
    cave_cid = cave.id if cave else None
    _stop_expedition_views(exp["guild_id"])
    forest_view, card_bytes = await build_expedition_finish_v2(
        survivors,
        cave_channel_id=cave_cid,
        pings=pings,
    )
    hub_view = None
    if hub and not (channel and hub.id == channel.id):
        hub_view, _ = await build_expedition_finish_v2(
            survivors,
            cave_channel_id=cave_cid,
            pings="",
            card_bytes=card_bytes,
        )
    for target, view in ((channel, forest_view), (hub, hub_view)):
        if target and view is not None:
            try:
                await send_hybrid_narrator_message(target, view, card_bytes)
            except Exception:
                log_ignored(logger, "_finish")


async def advance_expedition(bot: commands.Bot, guild_id: str):
    """Move an expedition on if its deadline has passed, then show on Discord what is not there yet."""
    if guild_id in _ADVANCING:
        return
    _ADVANCING.add(guild_id)
    try:
        report, old_message = None, None
        async with get_entity_lock(f"expedition_{guild_id}"):
            exp = await load_expedition(guild_id)
            if not exp:
                return
            if exp["status"] != "ENDED" and time.time() >= exp["stage_end"]:
                old_data = exp["stage_data"]
                old_message = (old_data.get("channel_id", exp["channel_id"]), old_data.get("message_id"))
                report = await _next_stage(exp)

        channel = await _get_channel(bot, exp["channel_id"])
        if report:
            _stop_expedition_views(guild_id)
            try:
                # Replace the buttons of the recruitment or disaster that has just ended with a buttonless V2 panel
                if old_message[1] and (old_channel := await _get_channel(bot, old_message[0])):
                    message = await old_channel.fetch_message(int(old_message[1]))
                    await v2_edit_or_replace(
                        message,
                        build_expedition_closed_stage_view("Stage concluded."),
                        channel=old_channel,
                        delete_legacy_on_replace=True,
                    )
            except Exception:
                log_ignored(logger, "advance_expedition")
            try:
                if report[0] and channel:
                    await _send_report(channel, *report)
            except Exception:
                log_ignored(logger, "advance_expedition")

        if exp["status"] == "ENDED":
            await _finish(bot, exp, channel)
        elif exp["status"] == "ACTIVE" and channel:
            try:
                await _show_stage(bot, exp, channel)
            except Exception:
                log_ignored(logger, "advance_expedition")
    finally:
        _ADVANCING.discard(guild_id)
