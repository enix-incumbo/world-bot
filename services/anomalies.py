"""Error alerts in the private #dev-anomalies channel of each World."""
import logging
import time

import discord
from discord.ext import commands

from core.database import open_db
from core.logs import log_ignored
from core.paths import DB_FILE
from core.telemetry import get_active_playtest_session
from core.ui import get_uncanny_footer
from models.player import Player

logger = logging.getLogger(__name__)

# The same alert is shown at most once in this time; every occurrence is still logged and stored
ALERT_REPEAT_SEC = 600
_RECENT_ALERTS: dict[tuple, list] = {}  # (guild, category, origin, error type) -> [last shown, hidden since then]


async def ensure_dev_anomalies_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """
    Find or automatically create the private #dev-anomalies channel in the server,
    visible only to Administrators and the Bot, positioned inside '--WORLD 1--' right above '#heart'.
    """
    if not guild:
        return None

    target_category = None
    heart_ch = None
    try:
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT category_id, heart_channel_id FROM worlds WHERE guild_id = ?",
                (str(guild.id),),
            ) as cur:
                w_row = await cur.fetchone()
                if w_row:
                    if w_row["category_id"]:
                        ch_cat = guild.get_channel(int(w_row["category_id"]))
                        if isinstance(ch_cat, discord.CategoryChannel):
                            target_category = ch_cat
                    if w_row["heart_channel_id"]:
                        ch_h = guild.get_channel(int(w_row["heart_channel_id"]))
                        if isinstance(ch_h, discord.TextChannel):
                            heart_ch = ch_h
    except Exception:
        log_ignored(logger, "ensure_dev_anomalies_channel")

    if not target_category:
        target_category = discord.utils.find(
            lambda c: "WORLD 1" in c.name.upper() or "WORLD" in c.name.upper(),
            guild.categories,
        )
    if not heart_ch and target_category:
        heart_ch = discord.utils.find(lambda c: "heart" in c.name.lower(), target_category.text_channels)

    existing = discord.utils.get(guild.text_channels, name="dev-anomalies")
    if existing:
        try:
            needs_move = False
            if target_category and existing.category_id != target_category.id:
                needs_move = True
            elif heart_ch and existing.position > heart_ch.position:
                needs_move = True
            if needs_move:
                target_pos = max(0, heart_ch.position) if heart_ch else 0
                await existing.edit(category=target_category, position=target_pos)
        except Exception:
            log_ignored(logger, "ensure_dev_anomalies_channel")
        return existing

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False, read_messages=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, read_message_history=True),
    }
    for role in guild.roles:
        if role.permissions.administrator:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

    try:
        create_kwargs = {
            "name": "dev-anomalies",
            "overwrites": overwrites,
            "topic": "🚨 Live Watchdog Alerts & Telemetry Engine (Admin Only)",
            "position": 0,
        }
        if target_category:
            create_kwargs["category"] = target_category
        channel = await guild.create_text_channel(**create_kwargs)
        try:
            if heart_ch and channel.position > heart_ch.position:
                await channel.edit(position=max(0, heart_ch.position))
        except Exception:
            log_ignored(logger, "ensure_dev_anomalies_channel")
        return channel
    except Exception:
        return None


def _count_hidden_alerts(key: tuple) -> int | None:
    """Return how many equal alerts were hidden since the last one shown, or None if this one must be hidden too."""
    now = time.time()
    for old_key in [k for k, (shown_at, _) in _RECENT_ALERTS.items() if now - shown_at > 86400]:
        del _RECENT_ALERTS[old_key]
    shown_at, hidden = _RECENT_ALERTS.get(key, (0, 0))
    if now - shown_at < ALERT_REPEAT_SEC:
        _RECENT_ALERTS[key][1] += 1
        return None
    _RECENT_ALERTS[key] = [now, 0]
    return hidden


async def find_lock_guild(lock_key: str) -> str | None:
    """Return the ID of the World an entity lock belongs to, if it can be told from its key."""
    for prefix in ("quest_", "expedition_", "forest_unlock_", "aria_intro_", "agency_role_"):
        if lock_key.startswith(prefix):
            return lock_key.removeprefix(prefix)
    prefix, _, entity_id = lock_key.partition("_")
    query = {
        "player": "SELECT home_guild_id FROM players WHERE user_id = ?",
        "enemy": "SELECT guild_id FROM active_enemies WHERE instance_id = ?",
        "dungeon": "SELECT guild_id FROM dungeon_instances WHERE thread_id = ?",
        "petrun": "SELECT guild_id FROM active_pet_runs WHERE thread_id = ?",
        "petscreen": "SELECT guild_id FROM active_pet_runs WHERE thread_id = ?",
    }.get(prefix)
    if not query:
        return None
    async with open_db(DB_FILE) as db:
        async with db.execute(query, (entity_id,)) as cur:
            row = await cur.fetchone()
    return row[0] if row else None


async def dispatch_anomaly(
    bot: commands.Bot,
    guild: discord.Guild | None,
    category: str,
    component_origin: str,
    user: discord.abc.User | None,
    channel_name: str,
    error_message: str,
    traceback_short: str = "",
    instance_state_lines: list[str] | None = None,
):
    """
    Record an anomaly in the console and in SQLite (anomalies_log), then post a formatted alert embed to the private
    #dev-anomalies channel of the affected guild only. Without a guild (unknown, or the bot has left it) nobody is alerted.
    """
    session_id = (get_active_playtest_session(guild.id) if guild else None) or "NO_ACTIVE_SESSION"
    user_id_str = str(user.id) if user else "SYSTEM"
    user_display = f"{user.display_name} (ID: {user.id})" if user else "SYSTEM // WATCHDOG"
    guild_label = f"{guild.name}" if guild else "Global"
    chan_display = f"#{channel_name} (World: {guild_label})" if channel_name else f"World: {guild_label}"

    clean_err = (error_message or "Unknown Error").strip()[:300]
    clean_tb = (traceback_short or "No traceback available.").strip()[:600]
    logger.error("[%s] %s | %s | user %s | %s\n%s", category, component_origin, chan_display, user_id_str, clean_err, traceback_short or "")

    try:
        async with open_db(DB_FILE) as db:
            await db.execute(
                """
                INSERT INTO anomalies_log
                (session_id, category, component_origin, user_id, error_message, traceback_short, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, category, component_origin, user_id_str, clean_err, clean_tb, time.time()),
            )
            await db.commit()
    except Exception:
        log_ignored(logger, "dispatch_anomaly")

    if not guild:
        return
    hidden = _count_hidden_alerts((guild.id, category, component_origin, clean_err.partition(":")[0]))
    if hidden is None:
        return

    state_lines = list(instance_state_lines) if instance_state_lines else []
    if not state_lines and user:
        try:
            p = await Player.create(user_id_str)
            if p.is_registered:
                state_lines.append(f"• Player Status: {p.status} (HP: {p.hp_current}/{p.hp_max})")
            else:
                state_lines.append("• Player Status: UNREGISTERED")
        except Exception:
            state_lines.append("• Player Status: UNKNOWN")

    state_block = "\n".join(f"  {line}" for line in state_lines) if state_lines else "  • No additional instance metadata."
    tb_indented = "\n".join(f"  {line}" for line in clean_tb.splitlines()[-4:])

    box_text = (
        "```text\n"
        "╔══════════════ 🚨 [ANOMALY DETECTED // ENGINE WATCHDOG] ══════════════╗\n"
        f"  Category: {category}\n"
        f"  Command / Origin: {component_origin}\n"
        f"  Involved User: {user_display}\n"
        f"  Channel: {chan_display}\n"
        "  \n"
        "  Anomaly Detail:\n"
        f"  > {clean_err}\n"
        "  \n"
        "  Instance State at Failure:\n"
        f"{state_block}\n"
        "  \n"
        "  Short Traceback:\n"
        f"{tb_indented}\n"
        "╚═══════════════════════════════════════════════════════════════════════╝\n"
        "```"
    )

    dev_ch = await ensure_dev_anomalies_channel(guild)
    if dev_ch:
        embed = discord.Embed(
            title=f"🚨 [WATCHDOG ALERT] // {category}",
            description=box_text,
            color=0xE74C3C,
        )
        repeated = f" // REPEATED {hidden} MORE TIMES SINCE THE LAST ALERT" if hidden else ""
        embed.set_footer(text=get_uncanny_footer(f"SESSION: {session_id}{repeated}"))
        try:
            await dev_ch.send(embed=embed)
        except Exception:
            log_ignored(logger, "dispatch_anomaly")
