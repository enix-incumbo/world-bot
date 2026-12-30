"""Course of an /explore, from the event to the closing of its thread."""
import asyncio
import json
import logging
import random
import time
import zoneinfo
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, DUNGEONS_FILE, ITEMS_FILE
from core.tasks import run_in_background
from core.telemetry import record_telemetry_event
from core.ui import normalize_zone_name
from models.dungeon import DungeonInstance
from models.player import Player
from services.adventure_ui import (
    build_dungeon_discovery_copy,
    build_explore_thread_active_v2,
    build_explore_trail_loot_v2,
    render_adventure_narrator_card,
    send_hybrid_narrator_message,
)
from services.dungeon import DungeonAcceptView
from services.ui_v2 import NARRATOR_CARD_FILENAME

logger = logging.getLogger(__name__)

# Tracks active exploration/dungeon cutoff watcher thread IDs to prevent duplicate tasks
_ACTIVE_EXPLORE_TASKS: set[str] = set()

# ==============================================================================
# EXPLORATION CORE (/explore: 2 HOURS + EVENT IN 15M-90M WINDOW + HARD CUTOFF)
# ==============================================================================


async def _cleanup_exploration_thread(bot: commands.Bot, thread_id: str, party_id: str | None = None):
    """Purge DB records and delete an exploration/dungeon thread at hard cutoff."""
    tid = str(thread_id)
    instance = await DungeonInstance.create(tid)
    if instance.is_registered:
        record_telemetry_event(
            "DUNGEON_EVENT",
            instance.allowed_players[0] if instance.allowed_players else "SYSTEM",
            {
                "event": "TIMEOUT_EXPIRED",
                "thread_id": tid,
                "dungeon_type": instance.dungeon_type,
                "floor": int(instance.current_floor),
                "room": instance.current_room_name,
                "depth": len(instance.path_history),
                "party_size": len(instance.allowed_players),
            },
            guild_id=instance.guild_id,
        )
    await instance.delete()

    async with open_db(DB_FILE) as db:
        await db.execute("DELETE FROM active_explorations WHERE thread_id = ?", (tid,))
        await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ? OR spawn_channel_id = ?", (tid, tid))
        await db.execute("UPDATE players SET active_explore_thread_id = NULL WHERE active_explore_thread_id = ?", (tid,))
        if party_id:
            await db.execute("UPDATE parties SET active_dungeon_thread_id = NULL WHERE active_dungeon_thread_id = ?", (tid,))
        else:
            await db.execute("UPDATE parties SET active_dungeon_thread_id = NULL WHERE active_dungeon_thread_id = ?", (tid,))
        await db.commit()

    try:
        thread = bot.get_channel(int(tid)) or await bot.fetch_channel(int(tid))
        if thread:
            await thread.delete()
    except Exception:
        log_ignored(logger, "_cleanup_exploration_thread")


async def _hard_cutoff_watcher_by_id(bot: commands.Bot, thread_id: str, party_id: str | None, remaining_sec: float):
    """Wait until the exact hard cutoff expiration, then forcibly terminate the thread and clean DB."""
    tid = str(thread_id)
    if tid in _ACTIVE_EXPLORE_TASKS:
        return
    _ACTIVE_EXPLORE_TASKS.add(tid)
    try:
        if remaining_sec > 0:
            await asyncio.sleep(remaining_sec)
        await _cleanup_exploration_thread(bot, tid, party_id=party_id)
    finally:
        _ACTIVE_EXPLORE_TASKS.discard(tid)


async def _run_exploration_lifecycle(
    bot: commands.Bot,
    thread_id: str,
    zone_name: str,
    party_id: str | None,
    players: list[str],
    event_time: float,
    expire_time: float,
    event_triggered: bool = False,
):
    """
    Restart-safe lifecycle runner for an active /explore thread:
    1) Waits until event_time (if not yet triggered) and triggers Dungeon discovery or trail loot.
    2) Waits until expire_time and executes the hard cutoff cleanup.
    """
    tid = str(thread_id)
    if tid in _ACTIVE_EXPLORE_TASKS:
        return
    _ACTIVE_EXPLORE_TASKS.add(tid)
    try:
        cfg = get_config()
        clean_zone = normalize_zone_name(zone_name)

        if not event_triggered:
            wait_event = event_time - time.time()
            if wait_event > 0:
                await asyncio.sleep(wait_event)

            # Confirm exploration row still exists (wasn't cancelled or already converted)
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT event_triggered, guild_id FROM active_explorations WHERE thread_id = ?",
                    (tid,),
                ) as cur:
                    row = await cur.fetchone()
                if row and int(row["event_triggered"] or 0) == 0:
                    await db.execute(
                        "UPDATE active_explorations SET event_triggered = 1 WHERE thread_id = ?",
                        (tid,),
                    )
                    await db.commit()
                else:
                    row = None

            if row is not None and time.time() < expire_time:
                try:
                    thread = bot.get_channel(int(tid)) or await bot.fetch_channel(int(tid))
                except Exception:
                    thread = None

                if thread and not getattr(thread, "archived", False):
                    try:
                        cet_hour = datetime.now(ZoneInfo("Europe/Rome")).hour
                    except zoneinfo.ZoneInfoNotFoundError:
                        cet_hour = (datetime.now(timezone.utc) + timedelta(hours=1)).hour

                    is_night = (22 <= cet_hour or cet_hour < 6)
                    dungeon_chance = float(
                        cfg.get("explore_dungeon_chance_night", 0.50)
                        if is_night
                        else cfg.get("explore_dungeon_chance_day", 0.30)
                    )

                    # Guard: only roll Dungeon discovery if this zone actually has charted floors in dungeons.json
                    dungeons_db = load_json(DUNGEONS_FILE)
                    has_zone_dungeon = bool(dungeons_db.get(clean_zone, {}).get("floors"))

                    if has_zone_dungeon and random.random() <= dungeon_chance:
                        record_telemetry_event(
                            "EXPLORATION_END",
                            players[0] if players else "SYSTEM",
                            {
                                "outcome": "DUNGEON_FOUND",
                                "thread_id": tid,
                                "zone": clean_zone,
                                "mode": "PARTY" if party_id else "SOLO",
                                "party_size": len(players),
                                "is_night": is_night,
                            },
                            guild_id=row["guild_id"],
                        )
                        narrator_text, details_text, fallback_text = build_dungeon_discovery_copy(
                            clean_zone,
                            players,
                            cet_hour,
                            is_night,
                            dungeon_chance,
                            expire_time,
                        )
                        card_bytes = await render_adventure_narrator_card(
                            narrator_text,
                            highlight_terms=(clean_zone.upper(), "DUNGEON"),
                        )
                        view = DungeonAcceptView(
                            tid,
                            clean_zone,
                            allowed_players=players,
                            expire_time=float(expire_time),
                            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                            details_text=details_text,
                            fallback_text=None if card_bytes is not None else fallback_text,
                        )
                        await send_hybrid_narrator_message(thread, view, card_bytes)
                    else:
                        # No Dungeon discovered (or zone has no Dungeon yet): grant trail resources & Essence
                        items_db = load_json(ITEMS_FILE)
                        bonus_lines = []
                        for uid in players:
                            async with get_entity_lock(f"player_{uid}"):
                                p = await Player.create(str(uid))
                                if p.is_registered and p.is_alive:
                                    ess_found = random.randint(5, 12)
                                    p.add_item("[ESSENCE]", "[ESSENCES]", ess_found)
                                    found_str = f"+{ess_found} [ESSENCE]"
                                    if random.random() <= 0.50:
                                        mat = "[WOOD]" if clean_zone == "forest" else "[STONE]"
                                        if p.add_item(mat, items_db.get(mat, {}).get("type", "[MATERIAL]"), 2):
                                            found_str += f", +2x {mat}"
                                    await p.save()
                                    bonus_lines.append(f"- **{p.nickname}**: {found_str}")

                        resolve_view, card_bytes = await build_explore_trail_loot_v2(
                            clean_zone,
                            players,
                            cet_hour,
                            is_night,
                            dungeon_chance,
                            expire_time,
                            bonus_lines,
                        )
                        await send_hybrid_narrator_message(thread, resolve_view, card_bytes)
                        record_telemetry_event(
                            "EXPLORATION_END",
                            players[0] if players else "SYSTEM",
                            {
                                "outcome": "TRAIL_LOOT",
                                "thread_id": tid,
                                "zone": clean_zone,
                                "mode": "PARTY" if party_id else "SOLO",
                                "party_size": len(players),
                                "is_night": is_night,
                            },
                            guild_id=row["guild_id"],
                        )

        # Wait until hard cutoff expiration
        wait_expire = expire_time - time.time()
        if wait_expire > 0:
            await asyncio.sleep(wait_expire)
        await _cleanup_exploration_thread(bot, tid, party_id=party_id)
    except Exception:
        logger.exception(f"Error during exploration lifecycle ({tid})")
    finally:
        _ACTIVE_EXPLORE_TASKS.discard(tid)


async def process_exploration(
    bot: commands.Bot,
    channel: discord.TextChannel,
    players: list[str],
    zone_name: str,
    party_id: str | None = None,
):
    """Create a persistent 2-hour private exploration thread and start its restart-safe lifecycle."""
    clean_zone = normalize_zone_name(zone_name)
    cfg = get_config()
    total_duration = float(cfg.get("explore_duration_sec", 7200))
    min_event_sec = float(cfg.get("explore_event_min_sec", 900))
    max_event_sec = float(cfg.get("explore_event_max_sec", 5400))

    # Proportional safeguard when shortened timers are configured in config.json
    if max_event_sec >= total_duration or min_event_sec >= max_event_sec:
        min_event_sec = max(5.0, total_duration * 0.125)
        max_event_sec = max(min_event_sec + 1.0, total_duration * 0.75)

    event_delay = random.uniform(min_event_sec, max_event_sec)
    start_ts = time.time()
    event_ts = start_ts + event_delay
    end_ts = start_ts + total_duration
    end_time = int(end_ts)

    try:
        thread_name = f"🧭 Explore: {clean_zone.upper()}"
        thread = await channel.create_thread(
            name=thread_name,
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=1440,
        )
        thread_id_str = str(thread.id)

        # Explicitly invite every authorized explorer to the private thread
        if channel.guild:
            for uid in players:
                member = channel.guild.get_member(int(uid))
                if member:
                    try:
                        await thread.add_user(member)
                    except Exception:
                        log_ignored(logger, "process_exploration")

        # Persist exploration session in SQLite for full restart recovery
        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO active_explorations
                (thread_id, guild_id, channel_id, zone, party_id, participants_json, started_at, event_time, expire_time, event_triggered)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    thread_id_str,
                    str(channel.guild.id) if channel.guild else None,
                    str(channel.id),
                    clean_zone,
                    party_id,
                    json.dumps([str(u) for u in players]),
                    start_ts,
                    event_ts,
                    end_ts,
                ),
            )
            for uid in players:
                await db.execute("UPDATE players SET active_explore_thread_id = ? WHERE user_id = ?", (thread_id_str, str(uid)))
            if party_id:
                await db.execute("UPDATE parties SET active_dungeon_thread_id = ? WHERE party_id = ?", (thread_id_str, party_id))
            await db.commit()

        active_view, card_bytes = await build_explore_thread_active_v2(
            clean_zone,
            players,
            end_time,
            cfg=cfg,
        )
        timer_msg = await send_hybrid_narrator_message(thread, active_view, card_bytes)
        try:
            await timer_msg.pin()
        except discord.Forbidden:
            pass

        run_in_background(
            _run_exploration_lifecycle(
                bot=bot,
                thread_id=thread_id_str,
                zone_name=clean_zone,
                party_id=party_id,
                players=[str(u) for u in players],
                event_time=event_ts,
                expire_time=end_ts,
                event_triggered=False,
            ),
            name="exploration-lifecycle",
        )

    except Exception:
        logger.exception("Error launching exploration")
