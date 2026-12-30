import io
import json
import logging
import random
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.config import get_config, load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, ENEMIES_FILE, EVENTS_FILE, ITEMS_FILE
from core.tasks import PARALLEL_TASKS, for_each, keep_running, run_in_background
from core.telemetry import record_telemetry_event
from core.ui import normalize_zone_name
from core.ui_render import fmt_num, run_render_job
from models.enemy import Enemy
from models.player import Player
from services.agency import apply_combat_defense
from services.anomalies import ensure_dev_anomalies_channel
from services.combat import send_enemy_battle_card
from services.combat_ui import (
    build_enemy_tactical_view,
    build_wild_event_announcement_payload,
    build_wild_event_concluded_view,
    build_wild_event_round_log_view,
)
from services.down import check_player_can_act, send_down_prompt
from services.social_ui import (
    LEADERBOARD_CARD_FILENAME,
    build_leaderboard_view,
    collect_leaderboard_data,
    render_leaderboard_card,
)
from services.spawning import roll_enemy_rarity_and_stats
from services.ui_v2 import (
    ACCENT_AMBER,
    ACCENT_DEAD,
    ACCENT_DOWN,
    ACCENT_NEUTRAL,
    NARRATOR_CARD_FILENAME,
    HybridNarratorView,
    SingleCardView,
    TacticalPanelView,
    v2_edit_or_replace,
)
from services.vital_cards import HEART_CARD_FILENAME, build_heart_fallback_text, render_heart_card

logger = logging.getLogger(__name__)


async def _build_heart_v2(
    hp_current: float | int,
    hp_max: float | int,
    *,
    world_name: str | None = None,
) -> tuple[SingleCardView, bytes | None]:
    hp_max_f = max(1.0, float(hp_max))
    hp_cur_f = max(0.0, float(hp_current))
    ratio = max(0.0, min(1.0, hp_cur_f / hp_max_f))
    if ratio <= 0.0:
        accent = ACCENT_DEAD
    elif ratio <= 0.30:
        accent = ACCENT_DOWN
    else:
        accent = ACCENT_NEUTRAL

    try:
        card_bytes = await run_render_job(render_heart_card, hp_cur_f, hp_max_f, world_name, max_seconds=8.0)
    except Exception:
        logger.exception("Error rendering [HEART OF THE WORLD] card")
        card_bytes = None

    view = SingleCardView(
        HEART_CARD_FILENAME,
        description="[HEART OF THE WORLD]",
        fallback_text=None if card_bytes is not None else build_heart_fallback_text(hp_cur_f, hp_max_f, world_name),
        accent_color=accent,
        timeout=None,
    )
    return view, card_bytes


class WildEventAnnouncementView(HybridNarratorView):
    """HybridNarratorView posted in a wild zone channel (#forest / #cave) to enter a public [EVENT] thread."""
    def __init__(
        self,
        thread_id: str,
        *,
        filename: str | None = None,
        description: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_AMBER,
    ):
        self.thread_id = str(thread_id)
        btn = discord.ui.Button(
            label="[JOIN EVENT]",
            style=discord.ButtonStyle.danger,
            custom_id=f"wild_ev_join_{self.thread_id}",
        )
        btn.callback = self.join_callback
        effective_fallback = (
            fallback_text
            if fallback_text is not None
            else ("**[EVENT]**" if filename is None else None)
        )
        super().__init__(
            filename,
            description=description,
            details_text=details_text,
            fallback_text=effective_fallback,
            accent_color=accent_color,
            action_rows=[btn],
            timeout=None,
        )

    async def join_callback(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        player = await Player.create(uid)
        if not await check_player_can_act(interaction, player):
            return

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT * FROM active_wild_events WHERE thread_id = ?",
                (self.thread_id,),
            ) as cur:
                row = await cur.fetchone()

            if not row or time.time() >= float(row["expire_time"]):
                return await interaction.response.send_message(
                    "❌ **This `[EVENT]` has already ended or dissolved!**",
                    ephemeral=True,
                )

            try:
                parts = json.loads(row["participants_json"] or "[]")
            except Exception:
                parts = []

            if uid not in parts:
                parts.append(uid)
                await db.execute(
                    "UPDATE active_wild_events SET participants_json = ? WHERE thread_id = ?",
                    (json.dumps(parts), self.thread_id),
                )
                await db.commit()

        try:
            thread = interaction.guild.get_thread(int(self.thread_id)) or await interaction.client.fetch_channel(int(self.thread_id))
            if thread and isinstance(thread, discord.Thread):
                await thread.add_user(interaction.user)
        except Exception:
            log_ignored(logger, "join_callback")

        await interaction.response.send_message(
            f"⚔️ **You entered the `[EVENT]`!** Head into <#{self.thread_id}> to fight the swarm!",
            ephemeral=True,
        )


class WildEventThreadControlView(TacticalPanelView):
    """Zero-Pillow V2 panel pinned inside a public [EVENT] thread allowing players to flee the swarm."""
    def __init__(
        self,
        thread_id: str,
        *,
        title: str | None = "[EVENT]",
        body: str | None = None,
        footer: str | None = None,
        accent_color: int = ACCENT_DOWN,
    ):
        self.thread_id = str(thread_id)
        btn = discord.ui.Button(
            label="[FLEE EVENT]",
            style=discord.ButtonStyle.secondary,
            custom_id=f"wild_ev_flee_{self.thread_id}",
        )
        btn.callback = self.flee_callback
        super().__init__(
            title=title,
            body=body,
            footer=footer,
            accent_color=accent_color,
            action_rows=[btn],
            timeout=None,
        )

    async def flee_callback(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT participants_json FROM active_wild_events WHERE thread_id = ?",
                (self.thread_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return await interaction.response.send_message(
                    "❌ **This `[EVENT]` is no longer active.**",
                    ephemeral=True,
                )
            try:
                parts = json.loads(row["participants_json"] or "[]")
            except Exception:
                parts = []

            if uid in parts:
                parts.remove(uid)
                await db.execute(
                    "UPDATE active_wild_events SET participants_json = ? WHERE thread_id = ?",
                    (json.dumps(parts), self.thread_id),
                )
                await db.commit()

        try:
            if isinstance(interaction.channel, discord.Thread):
                await interaction.channel.remove_user(interaction.user)
        except Exception:
            log_ignored(logger, "flee_callback")

        await interaction.response.send_message(
            "🏃 **You fled the `[EVENT]`!** Swarm entities will no longer target you unless you rejoin.",
            ephemeral=True,
        )


class WorldSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.last_spawns: dict[str, float] = {}
        self.last_event_spawns: dict[str, float] = {}
        self.bot_start_time = time.time()
        self._boot_cleanup_done = False

        tick_sec = max(5.0, float(get_config().get("wild_event_tick_sec", 15)))
        self.wild_event_combat_loop.change_interval(seconds=tick_sec)
        self.wild_enemy_loop.start()
        self.wild_event_combat_loop.start()

    def cog_unload(self):
        self.wild_enemy_loop.cancel()
        self.wild_event_combat_loop.cancel()

    async def _ensure_world_initialized(self, guild: discord.Guild):
        guild_id_str = str(guild.id)
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM worlds WHERE guild_id = ?", (guild_id_str,)) as cursor:
                row = await cursor.fetchone()

        if not row:
            logger.info(f"Generating World for server: {guild.name}...")
            category = await guild.create_category("--WORLD 1--")

            locked_overwrites = {
                guild.default_role: discord.PermissionOverwrite(send_messages=False)
            }

            heart_channel = await guild.create_text_channel(
                "heart",
                category=category,
                overwrites=locked_overwrites,
            )

            heart_view, heart_bytes = await _build_heart_v2(10000, 10000, world_name=guild.name)
            heart_kwargs: dict = {"view": heart_view}
            if heart_bytes is not None:
                heart_kwargs["file"] = discord.File(io.BytesIO(heart_bytes), filename=HEART_CARD_FILENAME)
            heart_message = await heart_channel.send(**heart_kwargs)

            hub_channel = await guild.create_text_channel("hub", category=category)

            async with open_db(DB_FILE) as db:
                await db.execute(
                    """
                    INSERT INTO worlds
                    (guild_id, category_id, heart_channel_id, heart_message_id, hub_channel_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guild_id_str,
                        str(category.id),
                        str(heart_channel.id),
                        str(heart_message.id),
                        str(hub_channel.id),
                        time.time(),
                    ),
                )
                await db.commit()
            logger.info(f"World generated successfully on {guild.name}!")
            try:
                await ensure_dev_anomalies_channel(guild)
            except Exception:
                log_ignored(logger, "_ensure_world_initialized")
        else:
            if not row["created_at"] or float(row["created_at"]) <= 0:
                async with open_db(DB_FILE) as db:
                    await db.execute("UPDATE worlds SET created_at = ? WHERE guild_id = ?", (time.time(), guild_id_str))
                    await db.commit()
            try:
                await ensure_dev_anomalies_channel(guild)
            except Exception:
                log_ignored(logger, "_ensure_world_initialized")
            try:
                await self.refresh_heart_message(guild)
            except Exception:
                log_ignored(logger, "_ensure_world_initialized")

    async def refresh_heart_message(self, guild_or_id: discord.Guild | str | int) -> discord.Message | None:
        """Refresh the #heart V2 banner message, migrating legacy V1 embeds in place via replacement."""
        if isinstance(guild_or_id, (str, int)):
            guild_id_str = str(guild_or_id)
            guild = self.bot.get_guild(int(guild_id_str)) if self.bot else None
        else:
            guild = guild_or_id
            guild_id_str = str(guild.id)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT heart_channel_id, heart_message_id, heart_hp_current, heart_hp_max FROM worlds WHERE guild_id = ?",
                (guild_id_str,),
            ) as cur:
                row = await cur.fetchone()

        if not row or not row["heart_channel_id"]:
            return None

        heart_chan_id = int(row["heart_channel_id"])
        heart_channel = guild.get_channel(heart_chan_id) if guild is not None else None
        if heart_channel is None and self.bot is not None:
            heart_channel = self.bot.get_channel(heart_chan_id)
        if heart_channel is None and self.bot is not None:
            try:
                heart_channel = await self.bot.fetch_channel(heart_chan_id)
            except Exception:
                log_ignored(logger, "refresh_heart_message")
                return None
        if heart_channel is None:
            return None

        heart_msg: discord.Message | None = None
        old_msg_id = str(row["heart_message_id"] or "")
        if old_msg_id:
            try:
                heart_msg = await heart_channel.fetch_message(int(old_msg_id))
            except discord.HTTPException as exc:
                if getattr(exc, "status", None) != 404:
                    raise
                heart_msg = None

        hp_cur = float(row["heart_hp_current"] if row["heart_hp_current"] is not None else 10000)
        hp_max = float(row["heart_hp_max"] if row["heart_hp_max"] is not None else 10000)
        view, card_bytes = await _build_heart_v2(
            hp_cur,
            hp_max,
            world_name=getattr(guild, "name", None),
        )
        updated_msg = await v2_edit_or_replace(
            heart_msg,
            view,
            channel=heart_channel,
            file_bytes=card_bytes,
            filename=HEART_CARD_FILENAME,
            delete_legacy_on_replace=True,
        )
        if updated_msg is not None and str(updated_msg.id) != old_msg_id:
            async with open_db(DB_FILE) as db:
                await db.execute(
                    "UPDATE worlds SET heart_message_id = ? WHERE guild_id = ?",
                    (str(updated_msg.id), guild_id_str),
                )
                await db.commit()
        return updated_msg

    async def _edit_boot_despawned_messages(self, expired_mobs: list[dict]):
        """Silently mark old wild enemy Discord messages as fled/despawned after boot DB cleanup."""
        for mob in expired_mobs:
            chan_id = mob.get("spawn_channel_id")
            msg_id = mob.get("spawn_message_id")
            if not chan_id or not msg_id:
                continue
            try:
                channel = self.bot.get_channel(int(chan_id)) or await self.bot.fetch_channel(int(chan_id))
                if not channel:
                    continue
                msg = await channel.fetch_message(int(msg_id))
                if not msg:
                    continue
                mob_name = mob.get("nickname") or "Enemy"
                rar_str = mob.get("rarity") or "Common"
                fled_view = build_enemy_tactical_view(
                    nickname=mob_name,
                    rarity=rar_str,
                    hp_current=0.0,
                    hp_max=float(mob.get("hp_max") or 1),
                    atk=mob.get("atk"),
                    defense=mob.get("def"),
                    instance_id=mob.get("instance_id"),
                    action_note=f"The **{mob_name}** lost interest and vanished into the mist.",
                    state="fled",
                    footer="Despawned",
                )
                try:
                    await msg.edit(view=fled_view, attachments=[])
                except discord.HTTPException as exc:
                    if getattr(exc, "status", None) == 400:
                        await msg.delete()
                    else:
                        raise
            except Exception:
                log_ignored(logger, "_edit_boot_despawned_messages")

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            try:
                await self._ensure_world_initialized(guild)
            except Exception:
                logger.exception(f"World initialization error on {guild.name}")

        if not self._boot_cleanup_done:
            self._boot_cleanup_done = True
            boot_expired = list(getattr(self.bot, "_boot_despawned_enemies", None) or [])
            if boot_expired:
                if hasattr(self.bot, "_boot_despawned_enemies"):
                    self.bot._boot_despawned_enemies = []
                run_in_background(self._edit_boot_despawned_messages(boot_expired), name="boot-zombie-cleanup")

        # Restore persistent views for active [EVENT] threads
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT thread_id FROM active_wild_events") as cur:
                    rows = await cur.fetchall()
            for r in rows:
                tid = str(r["thread_id"])
                self.bot.add_view(WildEventAnnouncementView(tid))
                self.bot.add_view(WildEventThreadControlView(tid))
        except Exception:
            log_ignored(logger, "on_ready")

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        try:
            await self._ensure_world_initialized(guild)
        except Exception:
            logger.exception(f"New World initialization error on {guild.name}")

    async def spawn_wild_event_mob(self, guild_id_str: str, thread: discord.Thread, mob_name: str, mob_data: dict):
        """Spawn a single swarm mob inside a public [EVENT] thread."""
        rarity, hp_max, atk, defense = roll_enemy_rarity_and_stats(mob_data)
        now = time.time()
        salt = random.randint(1000, 9999)
        instance_id = f"event_{thread.id}_{int(now)}_{salt}"

        enemy = await Enemy.create(instance_id)
        enemy.nickname = mob_name
        enemy.rarity = rarity
        enemy.hp_max = hp_max
        enemy.hp_current = hp_max
        enemy.atk = atk
        enemy.defense = defense
        enemy.is_boss = 0
        enemy.spawn_channel_id = str(thread.id)
        enemy.dungeon_thread_id = str(thread.id)
        enemy.spawn_time = now
        enemy.guild_id = guild_id_str
        await enemy.save()

        tick_sec = int(get_config().get("wild_event_tick_sec", 15))
        desc = f"{mob_data.get('description', '')}\nStrikes active participants every {tick_sec}s.".strip()
        try:
            msg = await send_enemy_battle_card(
                thread,
                enemy,
                bot=self.bot,
                subtitle=desc,
                context_tag="[SWARM]",
                footer=f"Event Swarm • ID {instance_id[-6:]}",
            )
            if msg is not None and getattr(msg, "id", None) is not None:
                enemy.spawn_message_id = str(msg.id)
                await enemy.save()
            record_telemetry_event("MOB_SPAWN", "SYSTEM", {"mob_name": mob_name, "rarity": rarity, "zone": f"event_{thread.id}", "count": 1}, guild_id_str)
        except Exception:
            log_ignored(logger, "spawn_wild_event_mob")

    async def start_wild_cluster_event(self, guild: discord.Guild, zone_channel: discord.TextChannel, zone_key: str) -> bool:
        """Open a public [EVENT] thread in a wild zone if none is currently active in that zone."""
        guild_id_str = str(guild.id)
        zone_chan_str = str(zone_channel.id)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT thread_id FROM active_wild_events WHERE guild_id = ? AND channel_id = ?",
                (guild_id_str, zone_chan_str),
            ) as cur:
                if await cur.fetchone():
                    return False

        events_db = load_json(EVENTS_FILE)
        enemies_db = load_json(ENEMIES_FILE)

        valid_events = []
        raw_cluster = events_db.get("wild_cluster_events", {})
        if isinstance(raw_cluster, dict) and zone_key in raw_cluster:
            for ev_item in raw_cluster[zone_key]:
                if ev_item.get("mob_name") in enemies_db:
                    valid_events.append((ev_item.get("event_id", "wild_event"), ev_item))

        if not valid_events:
            return False

        ev_id, ev_data = random.choice(valid_events)
        mob_name = ev_data["mob_name"]
        mob_data = enemies_db[mob_name]
        ev_title = ev_data.get("title", f"Horde of {mob_name}")
        ev_desc = ev_data.get("description", "A hostile swarm has gathered in the zone!")

        cfg = get_config()
        duration_sec = int(cfg.get("wild_event_duration_sec", 300))
        initial_mobs = int(ev_data.get("initial_mobs", cfg.get("wild_event_initial_mobs", 3)))
        tick_sec = int(cfg.get("wild_event_tick_sec", 15))
        now = time.time()
        expire_ts = now + duration_sec

        card_bytes, details_text, fallback_text = await build_wild_event_announcement_payload(
            ev_title,
            ev_desc,
            mob_name,
            expire_ts,
        )
        initial_ann_view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[EVENT] {ev_title}",
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=ACCENT_AMBER,
            timeout=None,
        )
        ann_send_kwargs: dict = {"view": initial_ann_view}
        if card_bytes is not None:
            ann_send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)

        try:
            ann_msg = await zone_channel.send(**ann_send_kwargs)
            thread = await zone_channel.create_thread(
                name=f"[EVENT] {ev_title}"[:95],
                message=ann_msg,
                auto_archive_duration=60,
            )
        except Exception:
            try:
                thread = await zone_channel.create_thread(
                    name=f"[EVENT] {ev_title}"[:95],
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=60,
                )
                fallback_kwargs: dict = {"view": initial_ann_view}
                if card_bytes is not None:
                    fallback_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
                ann_msg = await zone_channel.send(**fallback_kwargs)
            except Exception:
                logger.exception(f"Failed to create public [EVENT] thread in {zone_channel.name}")
                return False

        thread_id_str = str(thread.id)
        ann_view = WildEventAnnouncementView(
            thread_id_str,
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[EVENT] {ev_title}",
            details_text=details_text,
            fallback_text=None if card_bytes is not None else fallback_text,
            accent_color=ACCENT_AMBER,
        )
        ann_msg_id = str(ann_msg.id)
        try:
            updated_ann = await v2_edit_or_replace(
                ann_msg,
                ann_view,
                channel=zone_channel,
                file_bytes=card_bytes,
                filename=NARRATOR_CARD_FILENAME,
                delete_legacy_on_replace=True,
            )
            if updated_ann is not None and getattr(updated_ann, "id", None) is not None:
                ann_msg_id = str(updated_ann.id)
        except Exception:
            log_ignored(logger, "start_wild_cluster_event")

        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO active_wild_events
                (thread_id, guild_id, channel_id, zone, event_id, event_name, mob_name, participants_json, started_at, expire_time, announce_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id_str,
                    guild_id_str,
                    zone_chan_str,
                    zone_key,
                    ev_id,
                    ev_title,
                    mob_name,
                    "[]",
                    now,
                    expire_ts,
                    ann_msg_id,
                ),
            )
            await db.commit()

        ctrl_body = (
            f"{ev_desc}\n\n"
            f"- Every **{tick_sec}s**, living swarm entities strike a random active participant.\n"
            "- **Guardians** can use `/taunt` to intercept individual targets.\n"
            f"- Reinforcements arrive until <t:{int(expire_ts)}:R>.\n"
            "- Press **[FLEE EVENT]** below to leave the swarm."
        )
        ctrl_view = WildEventThreadControlView(
            thread_id_str,
            title=f"[EVENT] {ev_title.upper()}",
            body=ctrl_body,
            footer="Co-op Swarm",
            accent_color=ACCENT_DOWN,
        )
        try:
            ctrl_msg = await thread.send(view=ctrl_view)
            await ctrl_msg.pin()
        except Exception:
            log_ignored(logger, "start_wild_cluster_event")

        for _ in range(initial_mobs):
            await self.spawn_wild_event_mob(guild_id_str, thread, mob_name, mob_data)

        return True

    async def _tick_world(self, world, now, enemies_db, event_interval):
        """Despawn, spawn and start events in one World."""
        guild_id_str = str(world["guild_id"])
        expedition_active = int(world["expedition_active"] or 0)
        guild = self.bot.get_guild(int(guild_id_str))
        if not guild:
            return

        # --- PHASE 1: DESPAWN (only enemies with a despawn_at: dungeon, raid, event and expedition mobs stay) ---
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT * FROM active_enemies WHERE despawn_at <= ? AND (guild_id = ? OR guild_id IS NULL)",
                (now, guild_id_str),
            ) as cursor:
                expired_mobs = await cursor.fetchall()

        for mob in expired_mobs:
            mob_name = mob["nickname"]
            async with get_entity_lock(f"enemy_{mob['instance_id']}"):
                enemy = await Enemy.create(mob["instance_id"])
                if not enemy.is_registered:
                    continue  # Killed in the meantime
                enemy.hp_current = 0
                await enemy.save()
                async with open_db(DB_FILE) as db:
                    await db.execute("UPDATE players SET target = NULL WHERE target = ?", (mob["instance_id"],))
                    await db.commit()

            if mob["spawn_channel_id"]:
                channel = guild.get_channel(int(mob["spawn_channel_id"]))
                if channel:
                    edited_msg = False
                    if mob["spawn_message_id"]:
                        try:
                            msg = await channel.fetch_message(int(mob["spawn_message_id"]))
                            rar_str = mob["rarity"] or "Common"
                            fled_view = build_enemy_tactical_view(
                                nickname=mob_name,
                                rarity=rar_str,
                                hp_current=0.0,
                                hp_max=float(mob["hp_max"] or 1),
                                atk=mob["atk"],
                                defense=mob["def"],
                                instance_id=mob["instance_id"],
                                action_note=f"The **{mob_name}** lost interest and vanished into the mist.",
                                state="fled",
                                footer="Despawned",
                            )
                            await v2_edit_or_replace(
                                msg,
                                fled_view,
                                channel=channel,
                                delete_legacy_on_replace=True,
                            )
                            edited_msg = True
                        except Exception:
                            log_ignored(logger, "wild_enemy_loop")
                    if not edited_msg:
                        try:
                            await channel.send(f"💨 *The **{mob_name}** lost interest and vanished into the mist...*")
                        except discord.Forbidden:
                            pass

        # --- PHASE 2: AUTOMATIC ZONE SPAWNS ---
        for mob_name, mob_data in enemies_db.items():
            if mob_data.get("dungeon_only", False) or mob_data.get("assault_only", False):
                continue

            spawn_rate = float(mob_data.get("spawn_rate_seconds", 300))
            despawn_timer = float(mob_data.get("despawn_timer_seconds", 1200))
            allowed_zones = [normalize_zone_name(z) for z in mob_data.get("allowed_zones", [])]

            if not allowed_zones:
                continue

            if expedition_active and "forest" in allowed_zones:
                allowed_zones = [z for z in allowed_zones if z != "forest"]
                if not allowed_zones:
                    continue

            key = f"{guild.id}_{mob_name}"
            last_spawn = self.last_spawns.get(key, self.bot_start_time)

            if now - last_spawn >= spawn_rate:
                valid_channels = [c for c in guild.text_channels if normalize_zone_name(c.name) in allowed_zones]

                if valid_channels:
                    channel = random.choice(valid_channels)
                    rarity, hp_max, atk, defense = roll_enemy_rarity_and_stats(mob_data)

                    salt = random.randint(1000, 9999)
                    instance_id = f"wild_{channel.id}_{int(now)}_{salt}"

                    enemy = await Enemy.create(instance_id)
                    enemy.nickname = mob_name
                    enemy.rarity = rarity
                    enemy.hp_max = hp_max
                    enemy.hp_current = hp_max
                    enemy.atk = atk
                    enemy.defense = defense
                    enemy.is_boss = 0
                    enemy.spawn_channel_id = str(channel.id)
                    enemy.spawn_time = now
                    enemy.despawn_at = now + despawn_timer
                    enemy.guild_id = guild_id_str
                    await enemy.save()

                    self.last_spawns[key] = now
                    record_telemetry_event("MOB_SPAWN", "SYSTEM", {"mob_name": mob_name, "rarity": rarity, "zone": normalize_zone_name(channel.name), "count": 1}, guild_id_str)

                    subtitle = f"{mob_data.get('description', '')}\nPhysical auto-attacks are capped.".strip()
                    try:
                        msg = await send_enemy_battle_card(
                            channel,
                            enemy,
                            bot=self.bot,
                            subtitle=subtitle,
                            context_tag="[WILD]",
                            footer=f"Zone #{normalize_zone_name(channel.name)} • Despawns <t:{int(enemy.despawn_at)}:R>",
                        )
                        if msg is not None and getattr(msg, "id", None) is not None:
                            enemy.spawn_message_id = str(msg.id)
                            await enemy.save()
                    except discord.Forbidden:
                        pass

        # --- PHASE 3: PERIODIC PUBLIC [EVENTS] THREAD GENERATION ---
        for z_chan in guild.text_channels:
            z_key = normalize_zone_name(z_chan.name)
            if z_key not in ("forest", "cave"):
                continue
            if z_key == "forest" and expedition_active:
                continue

            ev_timer_key = f"event_{guild.id}_{z_key}"
            last_ev_time = self.last_event_spawns.get(ev_timer_key, self.bot_start_time)
            if now - last_ev_time >= event_interval:
                started = await self.start_wild_cluster_event(guild, z_chan, z_key)
                if started:
                    self.last_event_spawns[ev_timer_key] = now

    @tasks.loop(seconds=60)
    @keep_running
    async def wild_enemy_loop(self):
        await self.bot.wait_until_ready()
        now = time.time()
        enemies_db = load_json(ENEMIES_FILE)
        cfg = get_config()
        event_interval = int(cfg.get("wild_event_interval_sec", 600))

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT guild_id, expedition_active FROM worlds") as cursor:
                worlds = await cursor.fetchall()

        await for_each(worlds, self._tick_world, now, enemies_db, event_interval, limit=PARALLEL_TASKS)

    async def _tick_wild_event(self, ev, now, enemies_db, items_db, max_mobs):
        """Run one combat round of a public [EVENT] thread, or close it when its time is over."""
        thread_id_str = str(ev["thread_id"])
        guild_id_str = str(ev["guild_id"])
        zone_chan_id = str(ev["channel_id"] or "")
        mob_name = ev["mob_name"]
        expire_time = float(ev["expire_time"])
        ev_title = str(ev["event_name"] or "Wild Event")

        guild = self.bot.get_guild(int(guild_id_str))
        if not guild:
            return

        # 1. Hard Cutoff check (5-minute timeout)
        if now >= expire_time:
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT instance_id FROM active_enemies WHERE dungeon_thread_id = ?",
                    (thread_id_str,),
                ) as cur_m:
                    mob_ids = [r["instance_id"] for r in await cur_m.fetchall()]
                for mid in mob_ids:
                    await db.execute("DELETE FROM enemy_damage_logs WHERE instance_id = ?", (mid,))
                await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ?", (thread_id_str,))
                await db.execute("DELETE FROM active_wild_events WHERE thread_id = ?", (thread_id_str,))
                await db.commit()

            try:
                z_chan = guild.get_channel(int(zone_chan_id)) or await self.bot.fetch_channel(int(zone_chan_id))
                if z_chan and ev["announce_message_id"]:
                    ann_msg = await z_chan.fetch_message(int(ev["announce_message_id"]))
                    await v2_edit_or_replace(
                        ann_msg,
                        build_wild_event_concluded_view(ev_title),
                        channel=z_chan,
                        delete_legacy_on_replace=True,
                    )
            except Exception:
                log_ignored(logger, "wild_event_combat_loop")

            try:
                thread = guild.get_thread(int(thread_id_str)) or await self.bot.fetch_channel(int(thread_id_str))
                if thread:
                    await thread.delete()
            except Exception:
                log_ignored(logger, "wild_event_combat_loop")
            return

        # 2. Resolve active thread
        try:
            thread = guild.get_thread(int(thread_id_str)) or await self.bot.fetch_channel(int(thread_id_str))
        except Exception:
            thread = None

        if not thread:
            async with open_db(DB_FILE) as db:
                await db.execute("DELETE FROM active_wild_events WHERE thread_id = ?", (thread_id_str,))
                await db.commit()
            return

        # 3. Fetch living mobs in thread
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT instance_id FROM active_enemies WHERE dungeon_thread_id = ? AND hp_current > 0",
                (thread_id_str,),
            ) as cur_m:
                living_mob_ids = [r["instance_id"] for r in await cur_m.fetchall()]

        # 4. Active swarm attacks against ALIVE participants
        try:
            participants = json.loads(ev["participants_json"] or "[]")
        except Exception:
            participants = []

        alive_participants = []
        for uid in participants:
            p_check = await Player.create(str(uid))
            if p_check.is_registered and p_check.is_alive:
                alive_participants.append(str(uid))

        if living_mob_ids and alive_participants:
            round_lines = []
            downed_players = []

            for mid in living_mob_ids:
                enemy = await Enemy.create(mid)
                if not enemy.is_registered or not enemy.is_alive:
                    continue

                target_uid = None
                is_taunted = False
                if enemy.taunted_by and now < float(enemy.taunt_expire or 0):
                    if str(enemy.taunted_by) in alive_participants:
                        target_uid = str(enemy.taunted_by)
                        is_taunted = True

                if not target_uid:
                    if not alive_participants:
                        break
                    target_uid = random.choice(alive_participants)

                async with get_entity_lock(f"player_{target_uid}"):
                    target_p = await Player.create(target_uid)
                    if not target_p.is_alive:
                        if target_uid in alive_participants:
                            alive_participants.remove(target_uid)
                        continue

                    hp_before = target_p.hp_current
                    def_val = target_p.get_total_def(items_db)
                    eff_atk, def_burned = apply_combat_defense(target_p, enemy.atk, def_val)
                    dmg = target_p.take_damage(eff_atk, def_val)
                    await target_p.save()

                    prefix = "**[TAUNT]** " if is_taunted else ""
                    burning_cue = " *(Burning...)*" if def_burned else ""
                    status_sfx = " — **[DOWN]**" if target_p.is_down else f" (`[HP]` `{fmt_num(target_p.hp_current)} / {fmt_num(target_p.hp_max)}`)"
                    round_lines.append(
                        f"{prefix}**{enemy.nickname} [{enemy.rarity}]** (`#{mid[-4:]}`) strikes <@{target_uid}> for **{fmt_num(dmg)} damage**{burning_cue}{status_sfx}"
                    )

                    if target_p.is_down and hp_before > 0:
                        if target_uid in alive_participants:
                            alive_participants.remove(target_uid)
                        downed_players.append(target_p)
                        record_telemetry_event(
                            "PLAYER_DOWN",
                            target_uid,
                            {
                                "mob_name": enemy.nickname,
                                "rarity": getattr(enemy, "rarity", "Common"),
                                "damage_taken": dmg,
                                "was_oneshot": dmg >= target_p.hp_max,
                            },
                        )

            if round_lines:
                round_view = build_wild_event_round_log_view(
                    ev_title,
                    round_lines,
                    max(0, int(expire_time - now)),
                )
                try:
                    await thread.send(view=round_view)
                except Exception:
                    log_ignored(logger, "wild_event_combat_loop")

            for dp in downed_players:
                try:
                    await send_down_prompt(
                        thread,
                        dp,
                        ephemeral=False,
                        bot=self.bot,
                        mention_text=f"<@{dp.user_id}> collapsed in the swarm.",
                    )
                except Exception:
                    log_ignored(logger, "wild_event_combat_loop")

        # 5. Continuous swarm reinforcements (up to max_mobs concurrent)
        mob_data = enemies_db.get(mob_name)
        if mob_data and len(living_mob_ids) < max_mobs:
            to_spawn = 2 if len(living_mob_ids) == 0 else 1
            to_spawn = min(to_spawn, max_mobs - len(living_mob_ids))
            for _ in range(to_spawn):
                await self.spawn_wild_event_mob(guild_id_str, thread, mob_name, mob_data)

    @tasks.loop(seconds=15)
    @keep_running
    async def wild_event_combat_loop(self):
        """Manage active swarm attacks, continuous reinforcements, and Hard Cutoff for public [EVENT] threads."""
        await self.bot.wait_until_ready()
        now = time.time()
        enemies_db = load_json(ENEMIES_FILE)
        items_db = load_json(ITEMS_FILE)
        cfg = get_config()
        max_mobs = int(cfg.get("wild_event_max_mobs", 5))

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_wild_events") as cur:
                events = await cur.fetchall()

        await for_each(events, self._tick_wild_event, now, enemies_db, items_db, max_mobs, limit=PARALLEL_TASKS)

    @app_commands.command(name="leaderboard", description="View the top players of this World and compare active Worlds")
    async def leaderboard_slash(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id_str = str(interaction.guild_id)
        guild_name = getattr(getattr(interaction, "guild", None), "name", None)
        items_db = load_json(ITEMS_FILE)

        data = await collect_leaderboard_data(
            guild_id_str,
            guild_name=guild_name,
            bot=self.bot,
            items_db=items_db,
        )

        try:
            card_bytes = await run_render_job(render_leaderboard_card, data, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering [LEADERBOARD] card for guild %s", guild_id_str)
            card_bytes = None

        view = build_leaderboard_view(data, card_bytes)
        send_kwargs: dict = {"view": view, "ephemeral": True}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=LEADERBOARD_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)


async def setup(bot: commands.Bot):
    await bot.add_cog(WorldSystem(bot))
