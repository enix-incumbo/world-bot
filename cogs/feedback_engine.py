import json
import logging
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.database import open_db
from core.locks import get_stuck_entity_locks
from core.logs import log_ignored
from core.paths import DB_FILE
from core.tasks import for_each, keep_running
from core.telemetry import get_active_playtest_session, set_active_playtest_session, sync_active_playtest_sessions_from_db
from core.ui import get_uncanny_footer
from models.player import Player
from services.anomalies import dispatch_anomaly, ensure_dev_anomalies_channel, find_lock_guild
from services.assault import finish_assault
from services.playtest_report import generate_playtest_report
from services.survivor import finish_pet_run

logger = logging.getLogger(__name__)


# ==============================================================================
# COMMENT INPUT MODAL FOR /feedback
# ==============================================================================

class FeedbackCommentModal(discord.ui.Modal):
    comment = discord.ui.TextInput(
        label="Comment / Gameplay Impression",
        style=discord.TextStyle.paragraph,
        placeholder="Describe the issue, pacing feel, or balance suggestion...",
        required=True,
        min_length=3,
        max_length=1000,
    )

    def __init__(self, category: str, rating: int):
        super().__init__(title=f"Feedback: {category[:28]} ({rating}/5)")
        self.category = category
        self.rating = int(rating)

    async def on_submit(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        player = await Player.create(user_id)
        session_id = get_active_playtest_session(interaction.guild_id) or "OUT_OF_SESSION"

        context_data = {
            "nickname": getattr(player, "nickname", interaction.user.display_name),
            "level": getattr(player, "level", 1),
            "class": getattr(player, "class_name", "NONE"),
            "hp_current": getattr(player, "hp_current", 0),
            "hp_max": getattr(player, "hp_max", 0),
            "status": getattr(player, "status", "UNKNOWN"),
            "equipped": getattr(player, "equipped", {}),
            "channel": getattr(interaction.channel, "name", str(interaction.channel_id)),
            "guild_id": str(interaction.guild_id),
        }

        now = time.time()
        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO playtest_feedbacks
                (session_id, is_dev_note, user_id, category, rating, notes, player_context_json, timestamp)
                VALUES (?, 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    user_id,
                    self.category,
                    self.rating,
                    self.comment.value.strip(),
                    json.dumps(context_data, ensure_ascii=False),
                    now,
                ),
            )
            await db.commit()

        stars = "⭐" * self.rating + "☆" * (5 - self.rating)
        embed = discord.Embed(
            title="🛰️ [FEEDBACK LOGGED IN TERMINAL]",
            description=(
                f"Thank you, **{context_data['nickname']}**! Your report was saved along with your character metadata.\n\n"
                f"• **Category:** `{self.category}`\n"
                f"• **Rating:** {stars} (`{self.rating}/5`)\n"
                f"• **Context:** `Lv.{context_data['level']} [{context_data['class']}]` • ❤️ `{context_data['hp_current']}/{context_data['hp_max']} HP` (`{context_data['status']}`)\n"
                f"• **Note:** *\"{self.comment.value.strip()}\"*"
            ),
            color=0x2ECC71,
        )
        embed.set_footer(text=get_uncanny_footer(f"SESSION: {session_id}"))
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ==============================================================================
# COG: FEEDBACK ENGINE (SELF-HEALING WATCHDOG, /playtest, /feedback, /dev_note)
# ==============================================================================

class FeedbackEngineCog(commands.Cog):
    playtest_group = app_commands.Group(name="playtest", description="Playtest session & telemetry orchestration (Admin)")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._reported_locks: set[str] = set()
        self._install_global_ui_error_hooks()
        self.watchdog_loop.start()

    def cog_unload(self):
        self.watchdog_loop.cancel()

    def _install_global_ui_error_hooks(self):
        """Centrally wrap the on_error of View, LayoutView and Modal to log UI/UX exceptions."""
        bot_ref = self.bot

        async def global_view_on_error(view_self: discord.ui.View, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
            if isinstance(item, discord.ui.Select):
                cat = "UI_SELECT_MENU_FAILURE"
                item_label = getattr(item, "placeholder", None) or getattr(item, "custom_id", "Select")
                origin = f"{view_self.__class__.__name__} -> [Select: {item_label}]"
            elif isinstance(item, discord.ui.Button):
                cat = "UI_BUTTON_FAILURE"
                item_label = getattr(item, "label", None) or getattr(item, "custom_id", "Button")
                origin = f"{view_self.__class__.__name__} -> [Button: {item_label}]"
            else:
                cat = "UI_COMPONENT_EXCEPTION"
                origin = f"{view_self.__class__.__name__} -> [{item.__class__.__name__}]"

            state_lines = []
            try:
                p = await Player.create(str(interaction.user.id))
                if p.is_registered:
                    state_lines.append(f"• Player Status: {p.status} (HP: {p.hp_current}/{p.hp_max})")
            except Exception:
                log_ignored(logger, "global_view_on_error")
            state_lines.append(f"• UI View: {view_self.__class__.__name__} (Timeout: {view_self.timeout}s)")

            tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            chan_name = getattr(interaction.channel, "name", str(interaction.channel_id))
            await dispatch_anomaly(
                bot=bot_ref,
                guild=interaction.guild,
                category=cat,
                component_origin=origin,
                user=interaction.user,
                channel_name=chan_name,
                error_message=f"{type(error).__name__}: {error}",
                traceback_short=tb_str,
                instance_state_lines=state_lines,
            )
            try:
                msg = "⚠️ A UI anomaly occurred. The event has been reported to the Watchdog."
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except Exception:
                log_ignored(logger, "global_view_on_error")

        async def global_modal_on_error(modal_self: discord.ui.Modal, interaction: discord.Interaction, error: Exception):
            origin = f"Modal: {modal_self.__class__.__name__} ({getattr(modal_self, 'title', '')})"
            tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            chan_name = getattr(interaction.channel, "name", str(interaction.channel_id))
            await dispatch_anomaly(
                bot=bot_ref,
                guild=interaction.guild,
                category="UI_MODAL_FAILURE",
                component_origin=origin,
                user=interaction.user,
                channel_name=chan_name,
                error_message=f"{type(error).__name__}: {error}",
                traceback_short=tb_str,
                instance_state_lines=[f"• UI Modal: {modal_self.__class__.__name__}"],
            )

        discord.ui.View.on_error = global_view_on_error
        discord.ui.LayoutView.on_error = global_view_on_error
        discord.ui.Modal.on_error = global_modal_on_error

    # --------------------------------------------------------------------------
    # PERIODIC WATCHDOG (EVERY 60s): REPORTS STUCK LOCKS, CLEANS UP ZOMBIE INSTANCES
    # --------------------------------------------------------------------------
    async def _heal_pet_run(self, pr, now):
        """Close a Survivor Run past its limits, keeping its Soul Dust."""
        r_sec = int(pr["run_seconds"] or 0)
        last_t = float(pr["last_tick_time"] or now)
        is_paused = int(pr["is_paused"] or 0)
        if r_sec > 720 or (not is_paused and (now - last_t) > 180):
            g_obj = self.bot.get_guild(int(pr["guild_id"])) if pr["guild_id"] else None
            try:
                await finish_pet_run(
                    self.bot,
                    str(pr["thread_id"]),
                    reason="ABORT",
                    custom_end_note="🛠️ Watchdog Auto-Heal: anomalous session recovered with 100% Soul Dust saved.",
                )
            except Exception:
                logger.exception("Could not close Survivor Run %s: removing it", pr["thread_id"])
                async with open_db(DB_FILE) as db:
                    await db.execute("DELETE FROM active_pet_runs WHERE thread_id = ?", (pr["thread_id"],))
                    await db.commit()

            await dispatch_anomaly(
                bot=self.bot,
                guild=g_obj,
                category="ZOMBIE_PET_RUN",
                component_origin=f"active_pet_runs [thread: {pr['thread_id']}]",
                user=g_obj.get_member(int(pr["user_id"])) if g_obj and pr["user_id"] else None,
                channel_name=f"sanctuary-{pr['user_id']}",
                error_message=f"Survivor Run exceeded limits (run_seconds={r_sec}s, idle={int(now - last_t)}s). Auto-Heal applied.",
                traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> finish_pet_run()",
                instance_state_lines=[
                    f"• Pet ID: {pr['pet_id']}",
                    f"• Stage: {pr['stage_id']}",
                    f"• Soul Dust Saved: {pr['soul_dust_earned']}",
                ],
            )

    async def _heal_dungeon(self, dg, now):
        """Remove a Dungeon left open past its expiry."""
        tid = str(dg["thread_id"])
        gid = str(dg["guild_id"]) if dg["guild_id"] else None
        g_obj = self.bot.get_guild(int(gid)) if gid else None

        async with open_db(DB_FILE) as db:
            await db.execute("DELETE FROM dungeon_instances WHERE thread_id = ?", (tid,))
            await db.execute("DELETE FROM active_explorations WHERE thread_id = ?", (tid,))
            await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ?", (tid,))
            await db.execute("UPDATE parties SET active_dungeon_thread_id = NULL WHERE active_dungeon_thread_id = ?", (tid,))
            await db.execute("UPDATE players SET active_explore_thread_id = NULL WHERE active_explore_thread_id = ?", (tid,))
            await db.commit()

        try:
            ch = self.bot.get_channel(int(tid)) or await self.bot.fetch_channel(int(tid))
            if ch:
                await ch.delete()
        except Exception:
            log_ignored(logger, "watchdog_loop")

        await dispatch_anomaly(
            bot=self.bot,
            guild=g_obj,
            category="ZOMBIE_DUNGEON_INSTANCE",
            component_origin=f"dungeon_instances [thread: {tid}]",
            user=None,
            channel_name=f"dungeon-{dg['dungeon_type']}",
            error_message=f"Unresolved Dungeon past expire_time (expired {int(now - float(dg['expire_time']))}s ago). Auto-Heal applied.",
            traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> cleanup_expired_dungeon",
            instance_state_lines=[f"• Dungeon Type: {dg['dungeon_type']}", f"• Room: {dg['current_room_name']}"],
        )

    async def _heal_enemy(self, en, now):
        """Remove an enemy still active long after its despawn timer."""
        nick = en["nickname"]
        overdue = now - float(en["despawn_at"])
        if overdue > 180:
            inst_id = en["instance_id"]
            gid = str(en["guild_id"]) if en["guild_id"] else None
            g_obj = self.bot.get_guild(int(gid)) if gid else None

            async with open_db(DB_FILE) as db:
                await db.execute("DELETE FROM active_enemies WHERE instance_id = ?", (inst_id,))
                await db.execute("DELETE FROM enemy_attack_logs WHERE instance_id = ?", (inst_id,))
                await db.execute("UPDATE players SET target = NULL WHERE target = ?", (inst_id,))
                await db.commit()

            if en["spawn_channel_id"] and en["spawn_message_id"]:
                try:
                    ch_en = self.bot.get_channel(int(en["spawn_channel_id"])) or await self.bot.fetch_channel(int(en["spawn_channel_id"]))
                    msg_en = await ch_en.fetch_message(int(en["spawn_message_id"]))
                    despawn_embed = discord.Embed(
                        title=f"💨 [FLED // DESPAWNED] — {nick} [{en['rarity']}]",
                        description=(
                            "🌫️ **The hostile entity slipped back into the shadows due to inactivity.**\n"
                            "*Its bio-signature has vanished from the zone radar.*"
                        ),
                        color=0x2A2B2E,
                    )
                    despawn_embed.set_footer(text=get_uncanny_footer("STATUS: DESPAWNED // WATCHDOG AUTO-CLEANUP"))
                    disabled_view = discord.ui.View()
                    disabled_view.add_item(
                        discord.ui.Button(
                            label="Fled / Despawned 💨",
                            style=discord.ButtonStyle.secondary,
                            disabled=True,
                        )
                    )
                    await msg_en.edit(embed=despawn_embed, view=disabled_view)
                except Exception:
                    log_ignored(logger, "watchdog_loop")

            await dispatch_anomaly(
                bot=self.bot,
                guild=g_obj,
                category="ZOMBIE_ENEMY_INSTANCE",
                component_origin=f"active_enemies [{nick} // {inst_id}]",
                user=None,
                channel_name=str(en["spawn_channel_id"]),
                error_message=f"Enemy '{nick}' still active {int(overdue)}s after its despawn time. Auto-Heal applied.",
                traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> despawn_stale_enemy",
                instance_state_lines=[f"• HP: {en['hp_current']}/{en['hp_max']}", f"• Rarity: {en['rarity']}"],
            )

    async def _heal_assault(self, aslt, now):
        """Close an /assault that should have ended."""
        started_at = float(aslt["started_at"] or now)
        exp_t = float(aslt["expire_time"] or (started_at + 600))
        if (now - started_at) > 720 or now > (exp_t + 120):
            tid = str(aslt["thread_id"])
            gid = str(aslt["guild_id"]) if aslt["guild_id"] else None
            g_obj = self.bot.get_guild(int(gid)) if gid else None
            try:
                await finish_assault(self.bot, tid, outcome="TIMEOUT")
            except Exception:
                logger.exception("Could not close assault %s: removing it", tid)
                async with open_db(DB_FILE) as db:
                    await db.execute("DELETE FROM active_assaults WHERE thread_id = ?", (tid,))
                    await db.execute("DELETE FROM active_enemies WHERE dungeon_thread_id = ?", (tid,))
                    await db.execute("UPDATE players SET active_assault_thread_id = NULL WHERE active_assault_thread_id = ?", (tid,))
                    await db.commit()

            await dispatch_anomaly(
                bot=self.bot,
                guild=g_obj,
                category="ANOMALY_ZOMBIE_ASSAULT",
                component_origin=f"active_assaults [thread: {tid}]",
                user=g_obj.get_member(int(aslt["leader_id"])) if g_obj and aslt["leader_id"] else None,
                channel_name=f"assault-{aslt['lair_id']}",
                error_message=f"/assault instance exceeded 12 minutes (active for {int(now - started_at)}s). Auto-Heal applied (0 Essence).",
                traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> finish_assault(TIMEOUT)",
                instance_state_lines=[f"• Lair: {aslt['lair_id']}", f"• Phase Reached: {aslt['phase']}"],
            )

    async def _heal_exploration(self, exp_row, now):
        """Remove an /explore left open past its expiry."""
        tid = str(exp_row["thread_id"])
        gid = str(exp_row["guild_id"]) if exp_row["guild_id"] else None
        g_obj = self.bot.get_guild(int(gid)) if gid else None

        async with open_db(DB_FILE) as db:
            await db.execute("DELETE FROM active_explorations WHERE thread_id = ?", (tid,))
            await db.execute("UPDATE players SET active_explore_thread_id = NULL WHERE active_explore_thread_id = ?", (tid,))
            await db.execute("UPDATE parties SET active_dungeon_thread_id = NULL WHERE active_dungeon_thread_id = ?", (tid,))
            await db.commit()

        try:
            ch = self.bot.get_channel(int(tid)) or await self.bot.fetch_channel(int(tid))
            if ch:
                await ch.delete()
        except Exception:
            log_ignored(logger, "watchdog_loop")

        await dispatch_anomaly(
            bot=self.bot,
            guild=g_obj,
            category="ZOMBIE_EXPLORATION_INSTANCE",
            component_origin=f"active_explorations [thread: {tid}]",
            user=None,
            channel_name=f"explore-{exp_row['zone']}",
            error_message=f"Expired /explore thread past expire_time ({int(now - float(exp_row['expire_time']))}s overdue). Auto-Heal applied.",
            traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> cleanup_expired_exploration",
            instance_state_lines=[f"• Zone: {exp_row['zone']}", f"• Event Triggered: {exp_row['event_triggered']}"],
        )

    async def _heal_expedition(self, m_exp, now):
        """Unlock the forest after an /expedition past its end."""
        gid = str(m_exp["guild_id"])
        g_obj = self.bot.get_guild(int(gid)) if gid else None

        async with open_db(DB_FILE) as db:
            await db.execute("DELETE FROM expedition_instances WHERE guild_id = ?", (gid,))
            await db.execute("UPDATE worlds SET expedition_active = 0 WHERE guild_id = ?", (gid,))
            await db.commit()

        await dispatch_anomaly(
            bot=self.bot,
            guild=g_obj,
            category="ZOMBIE_EXPEDITION_INSTANCE",
            component_origin=f"expedition_instances [guild: {gid}]",
            user=None,
            channel_name="forest",
            error_message=f"Expired /expedition instance past end_time ({int(now - float(m_exp['end_time']))}s overdue). Auto-Heal unlocked forest.",
            traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> cleanup_expired_expedition",
            instance_state_lines=[f"• Last Stage: {m_exp['current_stage']}", f"• Status: {m_exp['status']}"],
        )

    async def _heal_expedition_flag(self, orphan_w):
        """Reset an expedition flag with no expedition behind it."""
        gid = str(orphan_w["guild_id"])
        g_obj = self.bot.get_guild(int(gid)) if gid else None

        async with open_db(DB_FILE) as db:
            await db.execute("UPDATE worlds SET expedition_active = 0 WHERE guild_id = ?", (gid,))
            await db.commit()

        await dispatch_anomaly(
            bot=self.bot,
            guild=g_obj,
            category="ZOMBIE_EXPEDITION_LOCK",
            component_origin=f"worlds.expedition_active [guild: {gid}]",
            user=None,
            channel_name="forest",
            error_message="worlds.expedition_active was stuck at 1 with no active expedition_instances row. Auto-Heal reset lock to 0.",
            traceback_short="cogs/feedback_engine.py -> watchdog_loop() -> heal_orphaned_expedition_flag",
            instance_state_lines=[f"• Guild ID: {gid}"],
        )

    @tasks.loop(seconds=60)
    @keep_running
    async def watchdog_loop(self):
        now = time.time()

        # 1. Report entity locks held > 15s, once per hold. Never force them open: their owner is still
        #    running, and letting others in would overwrite its data.
        stuck_locks = get_stuck_entity_locks(15.0)
        already_reported, self._reported_locks = self._reported_locks, {key for key, _ in stuck_locks}
        for lock_key, held_sec in stuck_locks:
            if lock_key in already_reported:
                continue
            guild_id = await find_lock_guild(lock_key)
            await dispatch_anomaly(
                bot=self.bot,
                guild=self.bot.get_guild(int(guild_id)) if guild_id else None,
                category="LOCK_TIMEOUT",
                component_origin=f"TrackedEntityLock [{lock_key}]",
                user=None,
                channel_name="system-locks",
                error_message=f"Lock '{lock_key}' held for {held_sec}s (> 15s). Report only: the owner still holds it.",
                traceback_short="core/locks.py -> get_stuck_entity_locks()",
                instance_state_lines=[f"• Lock Key: {lock_key}", f"• Hold Duration: {held_sec}s"],
            )

        # Snapshot tables with short DB reads so no transaction stays open across Discord HTTP or dispatch_anomaly
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_pet_runs") as cur:
                pet_runs = [dict(r) for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM dungeon_instances WHERE expire_time > 0 AND expire_time < ?", (now - 90,)) as cur:
                expired_dungeons = [dict(r) for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM active_enemies WHERE despawn_at IS NOT NULL") as cur:
                live_enemies = [dict(r) for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM active_assaults") as cur:
                live_assaults = [dict(r) for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM active_explorations WHERE expire_time > 0 AND expire_time < ?", (now - 90,)) as cur:
                expired_explorations = [dict(r) for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM expedition_instances WHERE end_time > 0 AND end_time < ?", (now - 180,)) as cur:
                expired_expeditions = [dict(r) for r in await cur.fetchall()]
            async with db.execute(
                """
                SELECT w.guild_id FROM worlds w
                LEFT JOIN expedition_instances e ON w.guild_id = e.guild_id
                WHERE w.expedition_active = 1 AND e.guild_id IS NULL
                """
            ) as cur:
                orphaned_world_expeditions = [dict(r) for r in await cur.fetchall()]

        # 2. Check active_pet_runs > 12m (720s) or stale ticker > 180s
        await for_each(pet_runs, self._heal_pet_run, now)

        # 3. Check expired dungeon_instances (expire_time < now - 90s)
        await for_each(expired_dungeons, self._heal_dungeon, now)

        # 4. Check stale active_enemies past despawn_at + 180s
        await for_each(live_enemies, self._heal_enemy, now)

        # 5. Check zombie active_assaults (> 12m or expire_time + 120s)
        await for_each(live_assaults, self._heal_assault, now)

        # 6. Check expired active_explorations (expire_time < now - 90s)
        await for_each(expired_explorations, self._heal_exploration, now)

        # 7. Check expired/orphaned mass expedition_instances (end_time < now - 180s) & orphaned worlds.expedition_active = 1
        await for_each(expired_expeditions, self._heal_expedition, now)

        await for_each(orphaned_world_expeditions, self._heal_expedition_flag)

    @watchdog_loop.before_loop
    async def before_watchdog(self):
        await self.bot.wait_until_ready()
        await sync_active_playtest_sessions_from_db()
        for g in self.bot.guilds:
            try:
                await ensure_dev_anomalies_channel(g)
            except Exception:
                log_ignored(logger, "before_watchdog")

    # --------------------------------------------------------------------------
    # /playtest (start, end, status) & /export_telemetry
    # --------------------------------------------------------------------------
    @playtest_group.command(name="start", description="Start a playtest session and enable async telemetry (Admin)")
    @app_commands.describe(session_name="Identifier for this session (e.g. Forest_Balance_Test_01)")
    @app_commands.default_permissions(administrator=True)
    async def playtest_start(self, interaction: discord.Interaction, session_name: str):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Only Administrators can start a Playtest session!", ephemeral=True)

        await interaction.response.defer()
        now = time.time()
        clean_name = session_name.strip()[:60] or "Playtest_Session"
        session_id = f"PT_{int(now)}_{interaction.guild_id}_{clean_name.replace(' ', '_')[:24]}"
        guild_id_str = str(interaction.guild_id)

        async with open_db(DB_FILE) as db:
            await db.execute("UPDATE playtest_sessions SET is_active = 0, ended_at = ? WHERE is_active = 1 AND guild_id = ?", (now, guild_id_str))
            await db.execute(
                """
                INSERT INTO playtest_sessions (session_id, session_name, guild_id, started_at, ended_at, is_active)
                VALUES (?, ?, ?, ?, NULL, 1)
                """,
                (session_id, clean_name, guild_id_str, now),
            )
            await db.commit()

        set_active_playtest_session(guild_id_str, session_id)
        dev_ch = await ensure_dev_anomalies_channel(interaction.guild)
        dev_ref = f"<#{dev_ch.id}>" if dev_ch else "`#dev-anomalies`"

        embed = discord.Embed(
            title="🛰️ [FEEDBACK ENGINE // SESSION STARTED]",
            description=(
                f"Asynchronous telemetry collection is now **ACTIVE**.\n\n"
                f"• **Session:** `{clean_name}` (`{session_id}`)\n"
                f"• **Live Watchdog Channel:** {dev_ref}\n"
                f"• **Tester Commands:** `/feedback` *(Category + Rating + Comment)*\n"
                f"• **Admin Commands:** `/dev_note`, `/export_telemetry`, `/playtest end`"
            ),
            color=0x2ECC71,
        )
        embed.set_footer(text=get_uncanny_footer("TELEMETRY BUS ONLINE // ZERO-LATENCY RECORDING"))
        await interaction.followup.send(embed=embed)

        if dev_ch and dev_ch.id != interaction.channel_id:
            try:
                await dev_ch.send(embed=embed)
            except Exception:
                log_ignored(logger, "playtest_start")

    @playtest_group.command(name="end", description="End the active Playtest session and generate report JSON (Admin)")
    @app_commands.default_permissions(administrator=True)
    async def playtest_end(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Only Administrators can end a Playtest session!", ephemeral=True)

        active_sid = get_active_playtest_session(interaction.guild_id)
        if not active_sid:
            return await interaction.response.send_message(
                "⚠️ No Playtest session is currently active! Use `/playtest start` to begin one, or `/export_telemetry` to export the last session.",
                ephemeral=True,
            )

        await interaction.response.defer()
        now = time.time()

        async with open_db(DB_FILE) as db:
            await db.execute(
                "UPDATE playtest_sessions SET is_active = 0, ended_at = ? WHERE session_id = ?",
                (now, active_sid),
            )
            await db.commit()

        set_active_playtest_session(interaction.guild_id, None)
        report, latest_path, archive_path = await generate_playtest_report(str(interaction.guild_id), active_sid)

        meta = report["report_metadata"]
        alerts = report["balance_alerts"]
        proj = report["multiplayer_projections"]
        combat = report["combat_analytics"]

        alerts_lines = [f"• **[{a['severity']}] `{a['code']}`**: {a['message']}" for a in alerts[:6]]
        alerts_text = "\n".join(alerts_lines) if alerts_lines else "✅ *No critical balance warnings detected.*"

        embed = discord.Embed(
            title=f"📊 [PLAYTEST ENDED // REPORT GENERATED] — {meta['session_name']}",
            description=(
                f"Session closed and analytics compiled.\n\n"
                f"• ⏱️ **Duration:** `{meta['duration_minutes']} min` • 👥 **Active Testers:** `{meta['active_testers_count']}`\n"
                f"• 📡 **Events Captured:** `{meta['total_events_captured']}` • 🚨 **UI/Watchdog Anomalies:** `{report['anomalies_summary']['total_anomalies_count']}`\n"
                f"• ⚔️ **Battles:** `{combat['total_battles']}` *(Downs: {combat['player_downs']})* • **Skill Share:** `{combat['skill_vs_auto_attack_ratio']['class_skill_share']}%`"
            ),
            color=0xF1C40F if alerts else 0x2ECC71,
        )
        embed.add_field(name="⚠️ [KPI BALANCE WARNINGS]", value=alerts_text[:1024], inline=False)
        embed.add_field(
            name="🧮 [MULTI-PLAYER PROJECTION // 10-20 PLAYERS]",
            value=(
                f"• **Mob Contention:** `{proj['mob_contention_status']}`\n"
                f"• **Est. Group Boss TTK:** `{proj['estimated_boss_ttk_group_seconds']}s`"
            ),
            inline=False,
        )
        embed.add_field(
            name="📁 [EXPORTED JSON FILES]",
            value=f"• Primary: `{latest_path}`\n• Archive: `{archive_path}`",
            inline=False,
        )
        embed.set_footer(text=get_uncanny_footer("PLAYTEST TELEMETRY EXPORT COMPLETE"))
        await interaction.followup.send(embed=embed)

    @playtest_group.command(name="status", description="Show status of the currently running Playtest session")
    async def playtest_status(self, interaction: discord.Interaction):
        active_sid = get_active_playtest_session(interaction.guild_id)
        if not active_sid:
            return await interaction.response.send_message(
                "ℹ️ **Telemetry Status:** `OFFLINE` (No active session. Use `/playtest start` to begin recording).",
                ephemeral=True,
            )

        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM playtest_sessions WHERE session_id = ?", (active_sid,)) as cur:
                s_row = await cur.fetchone()
            async with db.execute("SELECT count(*) FROM telemetry_events WHERE session_id = ?", (active_sid,)) as cur2:
                ev_cnt = (await cur2.fetchone())[0]
            async with db.execute("SELECT count(*) FROM anomalies_log WHERE session_id = ?", (active_sid,)) as cur3:
                an_cnt = (await cur3.fetchone())[0]
            async with db.execute("SELECT count(*) FROM playtest_feedbacks WHERE session_id = ?", (active_sid,)) as cur4:
                fb_cnt = (await cur4.fetchone())[0]

        elapsed_min = round((time.time() - float(s_row["started_at"])) / 60.0, 1) if s_row else 0.0
        embed = discord.Embed(
            title=f"🟢 [PLAYTEST ACTIVE] // {s_row['session_name'] if s_row else active_sid}",
            description=(
                f"• **Session ID:** `{active_sid}`\n"
                f"• **Elapsed Time:** `{elapsed_min} minutes`\n"
                f"• **Telemetry Events:** `{ev_cnt}`\n"
                f"• **Captured Anomalies:** `{an_cnt}`\n"
                f"• **Feedback & Dev Notes:** `{fb_cnt}`"
            ),
            color=0x3498DB,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="export_telemetry", description="Export the playtest report without closing session (Admin)")
    @app_commands.default_permissions(administrator=True)
    async def export_telemetry_slash(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Administrator-only command.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        active_sid = get_active_playtest_session(interaction.guild_id)
        report, latest_path, archive_path = await generate_playtest_report(str(interaction.guild_id), active_sid)
        meta = report["report_metadata"]

        await interaction.followup.send(
            f"✅ **Telemetry Dump Exported Successfully!**\n"
            f"• **Session:** `{meta['session_name']}` (`{meta['total_events_captured']}` events)\n"
            f"• **Primary File:** `{latest_path}`\n"
            f"• **Archive Copy:** `{archive_path}`",
            ephemeral=True,
        )

    # --------------------------------------------------------------------------
    # /feedback (Open to Testers) AND /dev_note (Admin)
    # --------------------------------------------------------------------------
    @app_commands.command(name="feedback", description="Submit structured balance feedback or report an issue")
    @app_commands.describe(
        category="Gameplay area this feedback refers to",
        rating="Rating from 1 (Frustrating/Poor) to 5 (Excellent/Smooth)",
    )
    @app_commands.choices(
        category=[
            app_commands.Choice(name="[Combat]", value="Combat"),
            app_commands.Choice(name="[Assaults (/assault)]", value="Assaults (/assault)"),
            app_commands.Choice(name="[Economy & Resources]", value="Economy & Resources"),
            app_commands.Choice(name="[Pet Survivor]", value="Pet Survivor"),
            app_commands.Choice(name="[Cooldowns & Pacing]", value="Cooldowns & Pacing"),
            app_commands.Choice(name="[Bugs & Anomalies]", value="Bugs & Anomalies"),
            app_commands.Choice(name="[Other]", value="Other"),
        ],
        rating=[
            app_commands.Choice(name="1 ⭐ (Frustrating / Poor)", value=1),
            app_commands.Choice(name="2 ⭐⭐ (Rough / Unbalanced)", value=2),
            app_commands.Choice(name="3 ⭐⭐⭐ (Decent / Needs Polish)", value=3),
            app_commands.Choice(name="4 ⭐⭐⭐⭐ (Good / Fun)", value=4),
            app_commands.Choice(name="5 ⭐⭐⭐⭐⭐ (Excellent / Smooth)", value=5),
        ],
    )
    async def feedback_slash(self, interaction: discord.Interaction, category: app_commands.Choice[str], rating: app_commands.Choice[int]):
        await interaction.response.send_modal(FeedbackCommentModal(category.value, rating.value))

    @app_commands.command(name="dev_note", description="Log a live technical or balance observation into the JSON report (Admin)")
    @app_commands.describe(note="Observation to append to developer_observations in the JSON report")
    @app_commands.default_permissions(administrator=True)
    async def dev_note_slash(self, interaction: discord.Interaction, note: str):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Only Administrators can log `/dev_note` entries!", ephemeral=True)

        user_id = str(interaction.user.id)
        player = await Player.create(user_id)
        session_id = get_active_playtest_session(interaction.guild_id) or "OUT_OF_SESSION"

        context_data = {
            "nickname": getattr(player, "nickname", interaction.user.display_name),
            "level": getattr(player, "level", 1),
            "class": getattr(player, "class_name", "NONE"),
            "channel": getattr(interaction.channel, "name", str(interaction.channel_id)),
        }

        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO playtest_feedbacks
                (session_id, is_dev_note, user_id, category, rating, notes, player_context_json, timestamp)
                VALUES (?, 1, ?, 'DEV_OBSERVATION', NULL, ?, ?, ?)
                """,
                (session_id, user_id, note.strip(), json.dumps(context_data, ensure_ascii=False), time.time()),
            )
            await db.commit()

        await interaction.response.send_message(
            f"📝 **`[DEV NOTE RECORDED]`** *(Session: `{session_id}`)*:\n> *\"{note.strip()}\"*",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(FeedbackEngineCog(bot))
