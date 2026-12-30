"""Course of a Survivor Run: stats, live screen, start and end."""
import json
import logging
import time

import discord
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, PET_SKILLS_FILE, PET_STAGES_FILE
from core.telemetry import record_telemetry_event
from core.ui import get_health_color, get_uncanny_footer
from models.pet import PlayerPet
from models.player import Player
from services.down import check_player_can_act
from services.purification import ensure_world_stages_initialized
from services.sanctuary import ensure_sanctuary_thread_and_dashboard

logger = logging.getLogger(__name__)


def format_mm_ss(seconds: int) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    return f"{m:02d}:{s:02d}"


def get_run_required_exp(run_level: int) -> float:
    """Compute EXP required for the next temporary in-run Survivor Level-Up."""
    return round(35.0 * (1.28 ** max(0, int(run_level) - 1)), 1)

# ==============================================================================
# 10-MINUTE SURVIVOR ENGINE: START, LIVE V2 UI, LEVEL-UP PAUSE & 10:00 BOSS
# ==============================================================================


def format_stacked_perks(active_perks: list[str], skills_db: dict) -> tuple[str, str, dict[str, int]]:
    """
    Group identical perks displaying stack counts (e.g. [SWORD_ORBIT x2]).
    Returns (compact_ascii_str, rich_embed_str, counts_dict).
    """
    counts: dict[str, int] = {}
    for p in active_perks:
        counts[p] = counts.get(p, 0) + 1

    if not counts:
        return "None", "*No active perks*", {}

    compact_parts = []
    rich_parts = []
    for p_id, cnt in counts.items():
        clean_tag = p_id.strip("[]")
        emoji = skills_db.get(p_id, {}).get("emoji", "✨")
        compact_parts.append(f"[{clean_tag} x{cnt}]")
        rich_parts.append(f"{emoji}`[{clean_tag} x{cnt}]`")

    return " ".join(compact_parts), " ".join(rich_parts), counts


def compute_in_run_pet_stats(pet: PlayerPet, active_perks: list[str]) -> dict:
    """Combine Pet base/upgraded stats with roguelite perks accumulated in the current run."""
    base = pet.get_effective_stats()
    skills_db = load_json(PET_SKILLS_FILE)
    static_info = pet.get_static_info()

    base_atk = float(base["atk"])
    base_def = float(base["def"])
    base_ticker = float(base["ticker"])

    hp_max = float(base["hp"])
    atk = base_atk
    defense = base_def
    ticker = base_ticker
    exp_mult = float(base["exp_mult"])
    dust_mult = 1.0
    aoe_dmg_mult = float(static_info.get("aoe_multiplier", 1.0))
    targets = int(static_info.get("targets_per_hit", 1))
    flat_dmg_red = 0.0
    stone_stacks = 0
    regen_pct = float(static_info.get("passive_lifesteal_max_hp_pct", 0.0))

    for perk_id in active_perks:
        s_info = skills_db.get(perk_id, {})
        eff = s_info.get("effect_type")
        if eff == "orbit_damage":
            atk += float(s_info.get("bonus_flat_atk", 6))
            targets += int(s_info.get("bonus_targets", 1))
        elif eff == "ticker_reduction":
            ticker *= float(s_info.get("ticker_multiplier", 0.85))
        elif eff == "vitality_boost":
            hp_max += float(s_info.get("bonus_max_hp", 35))
        elif eff == "vital_regen":
            regen_pct += float(s_info.get("regen_max_hp_pct", 0.018))
        elif eff == "exp_magnet":
            exp_mult += float(s_info.get("exp_multiplier_bonus", 0.50))
            dust_mult += float(s_info.get("soul_dust_multiplier_bonus", 0.25))
        elif eff == "death_explosion":
            aoe_dmg_mult += float(s_info.get("aoe_damage_multiplier_bonus", 0.25))
        elif eff == "pct_damage_reduction":
            stone_stacks += 1
        elif eff == "flat_damage_reduction":
            # Backwards compatibility: map legacy flat reduction to diminishing % stacks
            stone_stacks += 1

    # Diminishing returns for STONE_PLATING (12% multiplicative per stack, capped at 45%)
    stone_mult = 0.88 ** stone_stacks
    stone_red_pct = round(min(45.0, (1.0 - stone_mult) * 100.0), 1)

    eff_ticker = round(max(0.6, ticker), 2)
    haste_pct = int(round((1.0 - (eff_ticker / max(0.1, base_ticker))) * 100.0))
    regen_per_tick = round(hp_max * regen_pct, 1)
    est_dps = round((atk * aoe_dmg_mult * max(1, min(3, targets))) / max(0.6, eff_ticker), 1)

    return {
        "hp_max": round(hp_max, 1),
        "base_atk": round(base_atk, 1),
        "atk": round(atk, 1),
        "base_def": round(base_def, 1),
        "def": round(min(80.0, defense), 1),
        "stone_red_pct": stone_red_pct,
        "base_ticker": round(base_ticker, 2),
        "ticker": eff_ticker,
        "haste_pct": max(0, haste_pct),
        "exp_mult": round(exp_mult, 2),
        "dust_mult": round(dust_mult, 2),
        "aoe_dmg_mult": round(aoe_dmg_mult, 2),
        "targets": max(1, targets),
        "flat_dmg_red": round(flat_dmg_red, 1),
        "regen_pct": round(regen_pct, 4),
        "regen_per_tick": regen_per_tick,
        "est_dps": est_dps,
    }


# ------------------------------------------------------------------------------
# DISCORD COMPONENTS V2 (LayoutView / Container / Section / TextDisplay)
# Native responsive Discord cards that render cleanly on desktop and mobile.
# ------------------------------------------------------------------------------

BAR_SEGMENTS = 10


def emoji_bar(current: float, max_val: float, fill: str, empty: str = "⬛", length: int = BAR_SEGMENTS) -> str:
    """Render an emoji block bar with consistent width across desktop and mobile."""
    ratio = 0.0 if max_val <= 0 else max(0.0, min(1.0, float(current) / float(max_val)))
    filled = int(round(ratio * length))
    if ratio > 0 and filled == 0:
        filled = 1
    return fill * filled + empty * (length - filled)


def thin_bar(current: float, max_val: float, length: int = 20) -> str:
    """Render a slim bar for secondary progress indicators (e.g., run timer)."""
    ratio = 0.0 if max_val <= 0 else max(0.0, min(1.0, float(current) / float(max_val)))
    filled = int(round(ratio * length))
    return "▰" * filled + "▱" * (length - filled)


def hp_fill_emoji(hp_curr: float, hp_max: float) -> str:
    """Select HP bar block color consistent with get_health_color (green / amber / red)."""
    ratio = (hp_curr / hp_max) if hp_max > 0 else 0.0
    if ratio >= 0.60:
        return "🟩"
    if ratio >= 0.25:
        return "🟧"
    return "🟥"


def get_current_wave(stage_data: dict, run_sec: int) -> dict | None:
    """Return the active swarm wave at the given elapsed second."""
    waves = stage_data.get("waves", [])
    if not waves:
        return None
    for w in waves:
        if int(w.get("min_sec", 0)) <= run_sec <= int(w.get("max_sec", 600)):
            return w
    return waves[-1]


def v2_edit_kwargs(message, view: discord.ui.LayoutView) -> dict:
    """
    Build message.edit kwargs for a Components V2 view.
    Clears legacy embed/content fields if converting an older message format.
    """
    kwargs = {"view": view}
    if message is not None and (getattr(message, "embeds", None) or getattr(message, "content", None)):
        kwargs["embed"] = None
        kwargs["content"] = None
    return kwargs


class RunReportView(discord.ui.LayoutView):
    """End-of-run summary (Components V2) with a dismiss button."""
    def __init__(self, user_id: str, title: str, description: str, color: int, footer: str):
        super().__init__(timeout=300)
        self.user_id = str(user_id)

        self.btn_dismiss = discord.ui.Button(label="Dismiss Report", emoji="🗑️", style=discord.ButtonStyle.secondary)
        self.btn_dismiss.callback = self.on_dismiss

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(f"## {title}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(description),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"-# {footer}"),
                discord.ui.ActionRow(self.btn_dismiss),
                accent_color=color,
            )
        )

    async def on_dismiss(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ Only the Sanctuary owner can dismiss this report.", ephemeral=True)
        try:
            await interaction.message.delete()
        except Exception:
            self.btn_dismiss.disabled = True
            await interaction.response.edit_message(view=self)


class ActiveRunControlView(discord.ui.LayoutView):
    """
    Live Survivor Run dashboard (Components V2): header, HP/EXP bars, Boss bar, tick log,
    combat metrics, active perks, Level-Up choice cards (during tactical pause), and retreat button.
    """
    def __init__(self, run_row: dict, pet: PlayerPet):
        super().__init__(timeout=None)
        self.thread_id = str(run_row["thread_id"])
        self.user_id = str(run_row["user_id"])
        self.add_item(self._build_container(run_row, pet))

    def _build_container(self, run_row: dict, pet: PlayerPet) -> discord.ui.Container:
        pet_info = pet.get_static_info()
        stages_db = load_json(PET_STAGES_FILE)
        skills_db = load_json(PET_SKILLS_FILE)

        stage_data = stages_db.get(run_row["stage_id"], {})
        stage_name = str(stage_data.get("name", run_row["stage_id"])).strip("[]")
        stage_emoji = stage_data.get("emoji", "⚔️")
        duration_sec = int(stage_data.get("duration_sec", 600))

        run_sec = int(run_row["run_seconds"])
        kills = int(run_row["kills_count"])
        dust = int(run_row.get("soul_dust_earned", 0))
        hp_curr = round(float(run_row["pet_hp_current"]), 1)
        hp_max = round(float(run_row["pet_hp_max"]), 1)
        run_lvl = int(run_row["run_level"])
        exp_curr = round(float(run_row["exp_current"]), 1)
        req_exp = get_run_required_exp(run_lvl)
        last_log = run_row.get("last_log") or "Your Pet patrols the zone scanning for hostiles..."

        perks_list = json.loads(run_row.get("active_perks_json") or "[]")
        _, _, perk_counts = format_stacked_perks(perks_list, skills_db)
        in_run = compute_in_run_pet_stats(pet, perks_list)

        is_paused = bool(run_row.get("is_paused", 0))
        boss_active = bool(run_row.get("boss_active", 0))

        accent = 0xF1C40F if is_paused else (0xE74C3C if boss_active else get_health_color(hp_curr, hp_max))
        container = discord.ui.Container(accent_color=accent)

        # --- 1. HEADER: Stage, status, timer ---------------------------------
        if is_paused:
            status = "⏸️ **TACTICAL PAUSE** · Level-Up!"
        elif boss_active:
            status = "👹 **FINAL CLASH** · Stage Boss"
        else:
            wave = get_current_wave(stage_data, run_sec)
            status = "🟢 **LIVE**" + (f" · Wave: *{wave.get('mob_name')}*" if wave else "")

        top_line = (
            f"⏱️ `{format_mm_ss(run_sec)} / {format_mm_ss(duration_sec)}`  ·  "
            f"💀 **{kills}** kills  ·  💎 **{dust}** Soul Dust"
        )
        if boss_active:
            time_line = "-# ⚠️ The swarm has dispersed: defeat the Stage Boss!"
        else:
            time_pct = int(round(min(1.0, run_sec / max(1, duration_sec)) * 100))
            time_line = f"-# {thin_bar(run_sec, duration_sec)}  {time_pct}% toward Stage Boss"

        header_items = [
            discord.ui.TextDisplay(f"## {stage_emoji} {stage_name}\n{status}"),
            discord.ui.TextDisplay(f"{top_line}\n{time_line}"),
        ]
        image_url = pet_info.get("image_url") or stage_data.get("image_url")
        if image_url:
            container.add_item(discord.ui.Section(*header_items, accessory=discord.ui.Thumbnail(image_url)))
        else:
            for item in header_items:
                container.add_item(item)

        container.add_item(discord.ui.Separator())

        # --- 2. PET: HP / EXP bars -------------------------------------------
        exp_pct = int(round(min(1.0, exp_curr / max(0.1, req_exp)) * 100))
        hp_line = f"❤️ {emoji_bar(hp_curr, hp_max, hp_fill_emoji(hp_curr, hp_max))}  **{hp_curr}** / {hp_max} HP"
        if in_run["regen_per_tick"] > 0:
            hp_line += f"  ·  `+{in_run['regen_per_tick']}/tick`"
        container.add_item(
            discord.ui.TextDisplay(
                f"### {pet_info.get('emoji', '🐾')} {pet_info.get('name', pet.pet_id)} · Lv. {pet.level}\n"
                f"{hp_line}\n"
                f"✨ {emoji_bar(exp_curr, req_exp, '🟦')}  **Lv. {run_lvl}** · {exp_pct}% EXP"
            )
        )

        # --- 3. BOSS (10:00 mark only) ---------------------------------------
        if boss_active:
            b_info = stage_data.get("boss", {})
            b_hp = round(float(run_row.get("boss_hp_current", 0)), 1)
            b_max = round(float(run_row.get("boss_hp_max", 1)), 1)
            b_elapsed = int(run_row.get("boss_elapsed_sec", 0))
            stacks = b_elapsed // max(1, int(b_info.get("escalation_interval_sec", 10)))
            bonus_pct = int(stacks * float(b_info.get("escalation_atk_bonus_pct", 0.25)) * 100)
            boss_name = str(b_info.get("name", "STAGE BOSS")).replace("[STAGE-BOSS]", "").strip()
            container.add_item(
                discord.ui.TextDisplay(
                    f"### {b_info.get('emoji', '👹')} {boss_name}\n"
                    f"🩸 {emoji_bar(b_hp, b_max, '🟥')}  **{b_hp}** / {b_max} HP\n"
                    f"-# ⚠️ Anti-Stall: Boss gains ATK over time (**+{bonus_pct}%**)"
                )
            )

        # --- 4. LAST TICK LOG ------------------------------------------------
        container.add_item(discord.ui.TextDisplay(f"> {last_log}"))
        container.add_item(discord.ui.Separator())

        # --- 5. COMBAT METRICS -----------------------------------------------
        def_txt = f"🛡️ **DEF** {in_run['def']}%"
        if in_run["stone_red_pct"] > 0:
            def_txt += f" (+{in_run['stone_red_pct']}% Shale)"
        tick_txt = f"⚡ **Ticker** {in_run['ticker']}s"
        if in_run["haste_pct"] > 0:
            tick_txt += f" (−{in_run['haste_pct']}%)"
        stats_lines = [
            "-# 📊 COMBAT METRICS",
            f"⚔️ **ATK** {in_run['base_atk']} ➔ **{in_run['atk']}**  ·  {def_txt}",
            f"{tick_txt}  ·  🎯 **Hits** {in_run['targets']} targets · AoE x{in_run['aoe_dmg_mult']}",
            f"🧲 **Magnet** x{in_run['exp_mult']} EXP · x{in_run['dust_mult']} Dust  ·  🔥 **DPS** ~{in_run['est_dps']}",
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(stats_lines)))

        # --- 6. ACTIVE PERKS -------------------------------------------------
        if perk_counts:
            perk_parts = []
            for p_id, cnt in perk_counts.items():
                s_info = skills_db.get(p_id, {})
                perk_parts.append(f"{s_info.get('emoji', '✨')} {s_info.get('name', p_id.strip('[]'))} **×{cnt}**")
            perks_txt = "  ·  ".join(perk_parts)
        else:
            perks_txt = "*No active perks yet: level up to choose one!*"
        container.add_item(discord.ui.TextDisplay(f"-# 🃏 ACTIVE PERKS\n{perks_txt}"))

        # --- 7. LEVEL-UP CARDS (Tactical Pause) ------------------------------
        if is_paused:
            choices = json.loads(run_row.get("pending_choices_json") or "[]")[:3]
            afk_cancel_sec = int(get_config().get("pet_afk_cancel_sec", 300))
            deadline = int(float(run_row.get("pause_start_time") or time.time()) + afk_cancel_sec)

            container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))
            container.add_item(
                discord.ui.TextDisplay(
                    f"## 🎉 LEVEL UP! · Lv. {run_lvl}\n"
                    f"Pick **1 card** to resume the ticker.\n"
                    f"-# ⏳ Without a pick the run closes for AFK <t:{deadline}:R> (all Soul Dust is kept)."
                )
            )
            for idx, perk_id in enumerate(choices):
                s_info = skills_db.get(perk_id, {})
                curr_stack = perk_counts.get(perk_id, 0)
                stack_txt = f"`x{curr_stack} ➔ x{curr_stack + 1}`" if curr_stack > 0 else "`NEW`"
                btn = discord.ui.Button(
                    label="Choose",
                    emoji=s_info.get("emoji", "✨"),
                    style=discord.ButtonStyle.success,
                    custom_id=f"petrun:perk:{self.thread_id}:{idx}:{perk_id}"[:100],
                )
                btn.callback = self.make_perk_callback(perk_id)
                container.add_item(
                    discord.ui.Section(
                        discord.ui.TextDisplay(
                            f"**{s_info.get('emoji', '✨')} {s_info.get('name', perk_id)}** {stack_txt}\n"
                            f"-# {s_info.get('description', '')}"
                        ),
                        accessory=btn,
                    )
                )

        # --- 8. FOOTER + CONTROLS --------------------------------------------
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"-# {get_uncanny_footer(f'SURVIVOR RUN // PET: {pet.pet_id}')}"))

        btn_abort = discord.ui.Button(
            label="Retreat (Keep Soul Dust)",
            emoji="🏳️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"petrun:retreat:{self.thread_id}"[:100],
        )
        btn_abort.callback = self.on_abort
        container.add_item(discord.ui.ActionRow(btn_abort))
        return container

    def make_perk_callback(self, perk_id: str):
        async def callback(interaction: discord.Interaction):
            if str(interaction.user.id) != self.user_id:
                return await interaction.response.send_message("❌ This Survivor Run does not belong to you!", ephemeral=True)
            if not await check_player_can_act(interaction):
                return

            skills_db = load_json(PET_SKILLS_FILE)
            s_info = skills_db.get(perk_id, {})
            afk_msg_id_to_delete = None

            # Release entity lock BEFORE any Discord HTTP calls
            async with get_entity_lock(f"petrun_{self.thread_id}"):
                async with open_db(DB_FILE) as db:
                    async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (self.thread_id,)) as cur:
                        row = await cur.fetchone()
                    if not row:
                        return await interaction.response.send_message("❌ This session has already ended.", ephemeral=True)

                    run_data = dict(row)
                    if not int(run_data.get("is_paused", 0)):
                        return await interaction.response.send_message("ℹ️ The run has already resumed!", ephemeral=True)

                    afk_msg_id_to_delete = run_data.get("afk_warning_message_id")
                    perks = json.loads(run_data.get("active_perks_json") or "[]")
                    perks.append(perk_id)
                    record_telemetry_event("SURVIVOR_PERK_PICK", self.user_id, {"perk_id": perk_id, "stage_id": run_data.get("stage_id")})

                    pet = await PlayerPet.create(self.user_id, run_data["pet_id"])
                    new_in_run = compute_in_run_pet_stats(pet, perks)
                    hp_curr = float(run_data["pet_hp_current"])
                    hp_max = float(new_in_run["hp_max"])

                    if s_info.get("effect_type") == "vitality_boost":
                        bonus_hp = float(s_info.get("bonus_max_hp", 35))
                        heal_pct = float(s_info.get("instant_heal_pct", 0.30))
                        hp_curr = min(hp_max, hp_curr + bonus_hp + (hp_curr * heal_pct))

                    stack_cnt = perks.count(perk_id)
                    log_line = f"Card activated: {s_info.get('name', perk_id)} (x{stack_cnt})! Ticker resumed!"
                    now = time.time()

                    await db.execute(
                        """
                        UPDATE active_pet_runs
                        SET active_perks_json = ?, pending_choices_json = '[]', is_paused = 0,
                            pause_start_time = 0, afk_warned = 0, afk_warning_message_id = NULL,
                            pet_hp_current = ?, pet_hp_max = ?, last_log = ?, last_tick_time = ?
                        WHERE thread_id = ?
                        """,
                        (json.dumps(perks), round(hp_curr, 1), round(hp_max, 1), log_line, now, self.thread_id),
                    )
                    await db.commit()

                    async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (self.thread_id,)) as cur2:
                        updated_row = dict(await cur2.fetchone())

            view = ActiveRunControlView(updated_row, pet)
            interaction.client.add_view(view)
            try:
                await interaction.response.edit_message(**v2_edit_kwargs(interaction.message, view))
            except Exception:
                try:
                    await interaction.message.edit(**v2_edit_kwargs(interaction.message, view))
                except Exception:
                    log_ignored(logger, "callback")

            # Auto-delete any pending 02:30 AFK warning message
            if afk_msg_id_to_delete and interaction.channel:
                try:
                    warn_msg = await interaction.channel.fetch_message(int(afk_msg_id_to_delete))
                    await warn_msg.delete()
                except Exception:
                    log_ignored(logger, "callback")

        return callback

    async def on_abort(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This Survivor Run does not belong to you!", ephemeral=True)

        await interaction.response.defer()
        await finish_pet_run(
            interaction.client,
            self.thread_id,
            reason="ABORT",
            custom_end_note="🏳️ Voluntary tactical retreat. You kept 100% of your collected Soul Dust!",
        )


async def start_pet_survivor_run(interaction: discord.Interaction, user_id: str, guild_id: str, stage_id: str):
    """Initialize and launch a new 10-minute Survivor session in `#sanctuary-[NICKNAME]`."""
    player = await Player.create(user_id)
    active_pet = await PlayerPet.get_active_pet(user_id)
    if not active_pet:
        msg = "❌ You do not have an active Pet yet! Run `/sanctuary` to pick your Starter."
        if interaction.response.is_done():
            return await interaction.followup.send(msg, ephemeral=True)
        return await interaction.response.send_message(msg, ephemeral=True)

    thread, err = await ensure_sanctuary_thread_and_dashboard(interaction.guild, interaction.user, player)
    if not thread:
        if interaction.response.is_done():
            return await interaction.followup.send(err or "❌ Error opening Sanctuary.", ephemeral=True)
        return await interaction.response.send_message(err or "❌ Error opening Sanctuary.", ephemeral=True)

    thread_id = str(thread.id)

    async with get_entity_lock(f"petrun_{thread_id}"):
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT 1 FROM active_pet_runs WHERE user_id = ?", (user_id,)) as cur:
                if await cur.fetchone():
                    msg = f"⚠️ You already have an active Survivor Run in <#{thread_id}>!"
                    if interaction.response.is_done():
                        return await interaction.followup.send(msg, ephemeral=True)
                    return await interaction.response.send_message(msg, ephemeral=True)

            in_run_stats = compute_in_run_pet_stats(active_pet, [])
            hp_max = in_run_stats["hp_max"]
            now = time.time()
            init_log = f"{active_pet.get_static_info().get('name', active_pet.pet_id)} enters the hostile zone!"

            await db.execute(
                """
                INSERT OR REPLACE INTO active_pet_runs
                (thread_id, user_id, guild_id, pet_id, stage_id, run_seconds, pet_hp_current, pet_hp_max,
                 kills_count, soul_dust_earned, exp_current, run_level, active_perks_json, pending_choices_json,
                 is_paused, pause_start_time, afk_warned, boss_active, boss_hp_current, boss_hp_max,
                 boss_elapsed_sec, run_message_id, last_log, last_tick_time)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, 0, 0, 0.0, 1, '[]', '[]', 0, 0, 0, 0, 0, 0, 0, NULL, ?, ?)
                """,
                (thread_id, user_id, guild_id, active_pet.pet_id, stage_id, hp_max, hp_max, init_log, now),
            )
            await db.commit()

            async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (thread_id,)) as cur2:
                run_row = dict(await cur2.fetchone())

    record_telemetry_event("SURVIVOR_START", user_id, {"pet_id": active_pet.pet_id, "stage_id": stage_id})

    view = ActiveRunControlView(run_row, active_pet)
    interaction.client.add_view(view)

    if interaction.channel_id == thread.id and not interaction.response.is_done():
        await interaction.response.send_message(view=view)
        sent_msg = await interaction.original_response()
    else:
        if not interaction.response.is_done():
            await interaction.response.send_message(f"⚔️ **Survivor Run started!** Watch the live clash in <#{thread.id}>!", ephemeral=True)
        else:
            await interaction.followup.send(f"⚔️ **Survivor Run started!** Watch the live clash in <#{thread.id}>!", ephemeral=True)
        sent_msg = await thread.send(view=view)

    async with open_db(DB_FILE) as db:
        await db.execute("UPDATE active_pet_runs SET run_message_id = ? WHERE thread_id = ?", (str(sent_msg.id), thread_id))
        await db.commit()


async def finish_pet_run(
    bot: commands.Bot,
    thread_id: str,
    reason: str,
    custom_end_note: str | None = None,
):
    """
    Conclude a Survivor Run (BOSS VICTORY, K.O. DEFEAT, ABORT, or AFK),
    credit Soul Dust to the Pet, update World Purification if victorious,
    and refresh the Sanctuary Dashboard.
    """
    async with get_entity_lock(f"petrun_{thread_id}"):
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (str(thread_id),)) as cur:
                row = await cur.fetchone()
        if not row:
            return
        run_data = dict(row)

        user_id = str(run_data["user_id"])
        guild_id = str(run_data["guild_id"])
        pet_id = str(run_data["pet_id"])
        stage_id = str(run_data["stage_id"])
        kills = int(run_data.get("kills_count", 0))
        dust_earned = int(run_data.get("soul_dust_earned", 0))
        run_sec = int(run_data.get("run_seconds", 0))
        boss_was_active = bool(int(run_data.get("boss_active", 0)))

        stages_db = load_json(PET_STAGES_FILE)
        stage_data = stages_db.get(stage_id, {})
        boss_data = stage_data.get("boss", {})

        boss_bonus_dust = 0
        purif_milestone_reached = False
        unlocked_next_stage_name = None
        new_clears = 0
        req_clears = int(stage_data.get("purification", {}).get("required_clears", 10))

        if reason == "VICTORY":
            boss_bonus_dust = int(boss_data.get("soul_dust_reward", 50))
            dust_earned += boss_bonus_dust
            await ensure_world_stages_initialized(guild_id)

        # Close the run, credit the Soul Dust and count the clear together: a crash must not lose the reward
        async with get_entity_lock(f"player_{user_id}"):
            pet = await PlayerPet.create(user_id, pet_id)
            async with transaction() as db:
                await db.execute("DELETE FROM active_pet_runs WHERE thread_id = ?", (str(thread_id),))
                if pet.is_registered:
                    pet.soul_dust += dust_earned
                    await pet.save(db)

                if reason == "VICTORY":
                    async with db.execute(
                        "SELECT clears_count FROM world_purifications WHERE guild_id = ? AND stage_id = ?",
                        (guild_id, stage_id),
                    ) as cur:
                        p_row = await cur.fetchone()
                    prev_clears = int(p_row["clears_count"]) if p_row else 0
                    new_clears = prev_clears + 1

                    await db.execute(
                        """
                        INSERT INTO world_purifications (guild_id, stage_id, clears_count, is_unlocked)
                        VALUES (?, ?, ?, 1)
                        ON CONFLICT(guild_id, stage_id) DO UPDATE SET clears_count = ?
                        """,
                        (guild_id, stage_id, new_clears, new_clears),
                    )

                    if prev_clears < req_clears and new_clears >= req_clears:
                        purif_milestone_reached = True
                        next_stage_id = stage_data.get("purification", {}).get("unlocks_stage")
                        if next_stage_id and next_stage_id in stages_db:
                            unlocked_next_stage_name = stages_db[next_stage_id].get("name", next_stage_id)
                            await db.execute(
                                """
                                INSERT INTO world_purifications (guild_id, stage_id, clears_count, is_unlocked)
                                VALUES (?, ?, 0, 1)
                                ON CONFLICT(guild_id, stage_id) DO UPDATE SET is_unlocked = 1
                                """,
                                (guild_id, next_stage_id),
                            )

    record_telemetry_event(
        "SURVIVOR_END",
        user_id,
        {
            "pet_id": pet_id,
            "stage_id": stage_id,
            "run_seconds": run_sec,
            "kills": kills,
            "boss_reached": boss_was_active or (reason == "VICTORY"),
            "reason": reason,
        },
    )

    pet_name = pet.get_static_info().get("name", pet_id)
    stage_name = stage_data.get("name", stage_id)

    if reason == "VICTORY":
        title = f"🏆 [STAGE PURIFIED // VICTORY] — {stage_name}"
        color = 0x2ECC71
        desc = (
            f"💥 **{pet_name}** defeated **{boss_data.get('name', 'the Stage Boss')}** at the 10-minute climax!\n\n"
            f"• ⏱️ **Time Survived:** `{format_mm_ss(run_sec)}` • 💀 **Enemies Slain:** `{kills}`\n"
            f"• 💎 **Soul Dust Earned:** `+{dust_earned} Soul Dust` *(includes Boss Bonus +{boss_bonus_dust} 💎)*\n"
            f"• 🌍 **World Purification Contribution:** `+1 Collective Clear` (`{new_clears}/{req_clears}` on `{stage_name}`)"
        )
        if purif_milestone_reached:
            desc += f"\n\n🌟 **COMMUNITY MILESTONE REACHED!** Permanent global bonuses from `{stage_name}` are now active for the entire Server!"
            if unlocked_next_stage_name:
                desc += f"\n🔓 **New Stage Unlocked:** `{unlocked_next_stage_name}`!"
    elif reason == "AFK":
        title = f"💤 [SESSION ENDED // AFK TIMEOUT 5:00] — {stage_name}"
        color = 0x95A5A6
        desc = (
            f"The Level-Up card selection remained pending for over **5 minutes**. "
            f"To prevent idle locks, the run closed automatically **with zero penalty**.\n\n"
            f"• ⏱️ **Time Reached:** `{format_mm_ss(run_sec)}` • 💀 **Enemies Slain:** `{kills}`\n"
            f"• 💎 **Soul Dust Preserved (100%):** `+{dust_earned} Soul Dust`"
        )
    elif reason == "ABORT":
        title = f"🏳️ [TACTICAL RETREAT] — {stage_name}"
        color = 0x3498DB
        desc = (
            f"{custom_end_note or 'Session ended voluntarily.'}\n\n"
            f"• ⏱️ **Time Reached:** `{format_mm_ss(run_sec)}` • 💀 **Enemies Slain:** `{kills}`\n"
            f"• 💎 **Soul Dust Preserved (100%):** `+{dust_earned} Soul Dust`"
        )
    else:
        title = f"💀 [PET K.O. // SESSION ENDED] — {stage_name}"
        color = 0xE67E22
        desc = (
            f"**{pet_name}** was overwhelmed by the swarm, yet the spiritual link preserved every shard collected. "
            f"**No penalty to the player.**\n\n"
            f"• ⏱️ **Time Survived:** `{format_mm_ss(run_sec)}` • 💀 **Enemies Slain:** `{kills}`\n"
            f"• 💎 **Soul Dust Credited (100%):** `+{dust_earned} Soul Dust`"
        )

    report_view = RunReportView(user_id, title, desc, color, get_uncanny_footer(f"PET TOTAL SOUL DUST: {pet.soul_dust}"))
    auto_delete_sec = 75.0 if reason != "VICTORY" else None

    try:
        thread = bot.get_channel(int(thread_id))
        if not thread:
            thread = await bot.fetch_channel(int(thread_id))

        if thread and run_data.get("afk_warning_message_id"):
            try:
                warn_msg = await thread.fetch_message(int(run_data["afk_warning_message_id"]))
                await warn_msg.delete()
            except Exception:
                log_ignored(logger, "finish_pet_run")

        if thread and run_data.get("run_message_id"):
            try:
                async with get_entity_lock(f"petscreen_{thread_id}"):
                    msg = await thread.fetch_message(int(run_data["run_message_id"]))
                    await msg.edit(**v2_edit_kwargs(msg, report_view))
                if auto_delete_sec:
                    await msg.delete(delay=auto_delete_sec)
            except Exception:
                await thread.send(view=report_view, delete_after=auto_delete_sec)
        elif thread:
            await thread.send(view=report_view, delete_after=auto_delete_sec)
    except Exception:
        log_ignored(logger, "finish_pet_run")

    # Announce World Purification milestone in #hub
    if purif_milestone_reached:
        try:
            guild = bot.get_guild(int(guild_id))
            if guild:
                async with open_db(DB_FILE) as db:
                    async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (guild_id,)) as cur:
                        w_row = await cur.fetchone()
                if w_row and w_row["hub_channel_id"]:
                    hub_ch = guild.get_channel(int(w_row["hub_channel_id"]))
                    if hub_ch:
                        rewards_list = "\n".join(f"• {r}" for r in stage_data.get("purification", {}).get("reward_descriptions", []))
                        hub_embed = discord.Embed(
                            title=f"🌍 [WORLD PURIFICATION COMPLETED] // {stage_name}",
                            description=(
                                f"Thanks to the decisive victory by <@{user_id}> and **{pet_name}**, the Server reached "
                                f"**{req_clears}/{req_clears} Collective Clears** in Stage **{stage_name}**!\n\n"
                                f"### 🔓 Permanent Global Bonuses Active Across the ENTIRE World:\n{rewards_list}"
                            ),
                            color=0xF1C40F,
                        )
                        hub_embed.set_footer(text=get_uncanny_footer("WORLD PURIFICATION MILESTONE UNLOCKED"))
                        await hub_ch.send(embed=hub_embed)
        except Exception:
            log_ignored(logger, "finish_pet_run")

    # Refresh the pinned Sanctuary Dashboard
    try:
        guild = bot.get_guild(int(guild_id))
        member = guild.get_member(int(user_id)) if guild else None
        if guild and member:
            player = await Player.create(user_id)
            await ensure_sanctuary_thread_and_dashboard(guild, member, player)
    except Exception:
        log_ignored(logger, "finish_pet_run")
