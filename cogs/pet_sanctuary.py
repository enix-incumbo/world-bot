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
from core.paths import DB_FILE, PET_SKILLS_FILE, PET_STAGES_FILE, PETS_FILE
from core.tasks import PARALLEL_TASKS, for_each, keep_running, run_in_background
from core.telemetry import record_telemetry_event
from core.ui import EMOJI_ESSENCE, get_uncanny_footer
from models.pet import PlayerPet
from models.player import Player
from services.down import check_player_can_act
from services.onboarding_ui import (
    build_starter_pet_details_text,
    build_starter_pet_narrator_text,
)
from services.pet_duel import PetDuelChallengeView
from services.sanctuary import TIER_WEIGHTS, SanctuaryDashboardView, StarterPetSelectView, ensure_sanctuary_thread_and_dashboard
from services.survivor import ActiveRunControlView, compute_in_run_pet_stats, finish_pet_run, get_run_required_exp, v2_edit_kwargs
from services.ui_v2 import NARRATOR_CARD_FILENAME, render_narrator_card_safe

logger = logging.getLogger(__name__)


# ==============================================================================
# MAIN COG: PET SANCTUARY, SURVIVOR TICKER, GACHA & CHALLENGER DUEL
# ==============================================================================

class PetSanctuaryCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._recovered_on_ready = False
        self._outdated_screens: set[str] = set()
        self._refreshing_screens: set[str] = set()
        tick_sec = max(1.0, float(get_config().get("pet_run_tick_sec", 3.8)))
        self.survivor_ticker_loop.change_interval(seconds=tick_sec)
        self.survivor_ticker_loop.start()

    def cog_unload(self):
        self.survivor_ticker_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-register ActiveRunControlView for any active or paused Survivor runs across restarts."""
        if self._recovered_on_ready:
            return
        self._recovered_on_ready = True

        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT * FROM active_pet_runs") as cur:
                    rows = await cur.fetchall()
            for r in rows:
                run_row = dict(r)
                pet = await PlayerPet.create(str(run_row["user_id"]), str(run_row["pet_id"]))
                if pet.is_registered:
                    self.bot.add_view(ActiveRunControlView(run_row, pet))
        except Exception:
            logger.exception("Error re-registering active_pet_runs views on_ready")

    def _queue_screen(self, thread_id: str):
        """Update the message of a run in background, so that Discord never slows down the game."""
        self._outdated_screens.add(thread_id)
        if thread_id not in self._refreshing_screens:
            self._refreshing_screens.add(thread_id)
            run_in_background(self._refresh_screen(thread_id), f"survivor screen {thread_id}")

    async def _refresh_screen(self, thread_id: str):
        """Show the current state of a run, again if it changed while Discord was answering: the last state always appears."""
        try:
            while thread_id in self._outdated_screens:
                self._outdated_screens.discard(thread_id)
                # finish_pet_run() takes the same lock, so an update can never cover the final report
                async with get_entity_lock(f"petscreen_{thread_id}"):
                    async with open_db(DB_FILE) as db:
                        async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (thread_id,)) as cur:
                            row = await cur.fetchone()
                    if not row or not row["run_message_id"]:
                        continue
                    run_row = dict(row)
                    view = ActiveRunControlView(run_row, await PlayerPet.create(run_row["user_id"], run_row["pet_id"]))
                    try:
                        thread = self.bot.get_channel(int(thread_id)) or await self.bot.fetch_channel(int(thread_id))
                        self.bot.add_view(view)
                        partial_msg = thread.get_partial_message(int(run_row["run_message_id"]))
                        try:
                            await partial_msg.edit(view=view)
                        except discord.HTTPException:
                            msg = await thread.fetch_message(int(run_row["run_message_id"]))
                            await msg.edit(**v2_edit_kwargs(msg, view))
                    except Exception:
                        log_ignored(logger, "survivor_ticker_loop")
        finally:
            self._refreshing_screens.discard(thread_id)

    async def _tick_run(self, raw_row, now, afk_warn_sec, afk_cancel_sec, stages_db, skills_db):
        """Advance one Survivor Run by one tick."""
        run_data = dict(raw_row)
        thread_id = str(run_data["thread_id"])
        user_id = str(run_data["user_id"])

        # 1. Tactical Level-Up Pause & Anti-AFK check (2m30s warning -> 5m00s cancel)
        if int(run_data.get("is_paused", 0)) == 1:
            pause_start = float(run_data.get("pause_start_time") or now)
            elapsed_pause = now - pause_start

            if elapsed_pause >= afk_cancel_sec:
                await finish_pet_run(self.bot, thread_id, reason="AFK")
                return

            if elapsed_pause >= afk_warn_sec and int(run_data.get("afk_warned", 0)) == 0:
                warn_msg_id = None
                try:
                    thread = self.bot.get_channel(int(thread_id)) or await self.bot.fetch_channel(int(thread_id))
                    if thread:
                        warn_msg = await thread.send(
                            f"⚠️ <@{user_id}> **[INACTIVITY ALERT // 02:30 ELAPSED]:** "
                            f"Your Survivor Run is paused on a Level-Up card pick! Choose an ability within **2 minutes 30 seconds** "
                            f"or the run will auto-close for AFK (keeping 100% of your collected Soul Dust).",
                            delete_after=155.0,
                        )
                        warn_msg_id = str(warn_msg.id)
                except Exception:
                    log_ignored(logger, "survivor_ticker_loop")
                async with open_db(DB_FILE) as db:
                    await db.execute(
                        "UPDATE active_pet_runs SET afk_warned = 1, afk_warning_message_id = ? WHERE thread_id = ?",
                        (warn_msg_id, thread_id),
                    )
                    await db.commit()
            return

        # 2. Advance active ticker (release lock BEFORE finish_pet_run or Discord HTTP edits)
        end_reason_to_trigger = None
        pet = None

        async with get_entity_lock(f"petrun_{thread_id}"):
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT * FROM active_pet_runs WHERE thread_id = ?", (thread_id,)) as cur:
                    fresh = await cur.fetchone()
                if not fresh or int(fresh["is_paused"] or 0) == 1:
                    return
                run_data = dict(fresh)

            pet = await PlayerPet.create(user_id, run_data["pet_id"])
            if not pet.is_registered:
                end_reason_to_trigger = "ABORT"
            else:
                pet_info = pet.get_static_info()
                perks = json.loads(run_data.get("active_perks_json") or "[]")
                in_run = compute_in_run_pet_stats(pet, perks)
                stage_data = stages_db.get(run_data["stage_id"], {})
                duration_sec = int(stage_data.get("duration_sec", 600))

                last_tick = float(run_data.get("last_tick_time") or now)
                delta_sec = max(3, min(6, int(round(now - last_tick))))

                hp_curr = float(run_data["pet_hp_current"])
                hp_max = float(in_run["hp_max"])
                kills = int(run_data["kills_count"])
                dust = int(run_data.get("soul_dust_earned", 0))
                exp_curr = float(run_data["exp_current"])
                run_lvl = int(run_data["run_level"])
                run_sec = int(run_data["run_seconds"])
                boss_active = int(run_data.get("boss_active", 0))

                # Passive regen (innate lifesteal + [VITAL_REGEN])
                if in_run["regen_pct"] > 0:
                    hp_curr = min(hp_max, round(hp_curr + hp_max * in_run["regen_pct"], 1))

                # CASE A: Swarm Phase (00:00 -> 10:00)
                if not boss_active:
                    run_sec = min(duration_sec, run_sec + delta_sec)

                    waves = stage_data.get("waves", [])
                    current_wave = waves[-1] if waves else {"mob_name": "Silent Shades", "mob_hp": 25, "mob_atk": 6, "mob_def": 1, "swarm_size": 3}
                    for w in waves:
                        if int(w.get("min_sec", 0)) <= run_sec <= int(w.get("max_sec", 600)):
                            current_wave = w
                            break

                    mob_name = current_wave.get("mob_name", "Silent Shades")
                    mob_hp = max(1.0, float(current_wave.get("mob_hp", 25)))
                    mob_atk = float(current_wave.get("mob_atk", 6))
                    mob_def = float(current_wave.get("mob_def", 0))
                    swarm_size = int(current_wave.get("swarm_size", 3))

                    attacks_count = max(1.0, delta_sec / in_run["ticker"])
                    dmg_per_mob = max(1.0, in_run["atk"] * in_run["aoe_dmg_mult"] * ((100.0 - mob_def) / 100.0))
                    total_damage_output = attacks_count * dmg_per_mob * min(swarm_size, in_run["targets"])

                    kills_this_tick = max(1, int(round(total_damage_output / mob_hp)))
                    kills += kills_this_tick

                    base_exp = float(stage_data.get("base_exp_per_kill", 8.0))
                    exp_gained = round(kills_this_tick * base_exp * in_run["exp_mult"], 1)
                    exp_curr = round(exp_curr + exp_gained, 1)

                    dust_chance = float(stage_data.get("soul_dust_per_kill_chance", 0.35)) * in_run["dust_mult"]
                    for _ in range(kills_this_tick):
                        if random.random() <= dust_chance:
                            dust += 1

                    # Swarm incoming damage (DEF + diminishing STONE_PLATING + minimum damage floor)
                    raw_swarm_dmg = mob_atk * (1.0 + 0.15 * max(0, swarm_size - 1)) * (delta_sec / 4.0)
                    def_mult = (100.0 - in_run["def"]) / 100.0
                    stone_mult = (100.0 - in_run["stone_red_pct"]) / 100.0
                    mitigated_dmg = raw_swarm_dmg * def_mult * stone_mult - in_run["flat_dmg_red"]
                    min_dmg_floor = max(1.0, round(raw_swarm_dmg * 0.22, 1))
                    dmg_taken = round(max(min_dmg_floor, mitigated_dmg), 1)
                    hp_curr = round(max(0.0, hp_curr - dmg_taken), 1)

                    verb = random.choice(pet_info.get("combat_verbs", ["strikes"]))
                    log_line = f"{pet_info.get('name', pet.pet_id)} {verb} a swarm of {mob_name} (+{kills_this_tick} Kills | -{dmg_taken} HP)!"

                    if hp_curr <= 0.0:
                        async with open_db(DB_FILE) as db:
                            await db.execute(
                                "UPDATE active_pet_runs SET run_seconds = ?, pet_hp_current = 0, kills_count = ?, soul_dust_earned = ?, last_log = ? WHERE thread_id = ?",
                                (run_sec, kills, dust, log_line, thread_id),
                            )
                            await db.commit()
                        end_reason_to_trigger = "DEFEAT"
                    else:
                        req_exp = get_run_required_exp(run_lvl)
                        is_paused = 0
                        pause_start = 0.0
                        pending_choices = []

                        if exp_curr >= req_exp and run_sec < duration_sec:
                            exp_curr = round(max(0.0, exp_curr - req_exp), 1)
                            run_lvl += 1
                            is_paused = 1
                            pause_start = now
                            all_skill_keys = list(skills_db.keys())
                            pending_choices = random.sample(all_skill_keys, k=min(3, len(all_skill_keys)))
                            log_line = f"LEVEL UP (Lv.{run_lvl})! Timer paused: choose 1 of 3 ability cards!"

                        boss_hp_curr = 0.0
                        boss_hp_max = 0.0
                        if run_sec >= duration_sec and not is_paused:
                            boss_active = 1
                            b_cfg = stage_data.get("boss", {})
                            boss_hp_max = float(b_cfg.get("hp", 420))
                            boss_hp_curr = boss_hp_max
                            log_line = f"⚠️ MINUTE 10:00! The swarm scatters: {b_cfg.get('name', 'the Stage Boss')} appears!"

                        async with open_db(DB_FILE) as db:
                            await db.execute(
                                """
                                UPDATE active_pet_runs
                                SET run_seconds = ?, pet_hp_current = ?, pet_hp_max = ?, kills_count = ?,
                                    soul_dust_earned = ?, exp_current = ?, run_level = ?, pending_choices_json = ?,
                                    is_paused = ?, pause_start_time = ?, afk_warned = 0, boss_active = ?,
                                    boss_hp_current = ?, boss_hp_max = ?, last_log = ?, last_tick_time = ?
                                WHERE thread_id = ?
                                """,
                                (
                                    run_sec,
                                    hp_curr,
                                    hp_max,
                                    kills,
                                    dust,
                                    exp_curr,
                                    run_lvl,
                                    json.dumps(pending_choices),
                                    is_paused,
                                    pause_start,
                                    boss_active,
                                    boss_hp_curr,
                                    boss_hp_max,
                                    log_line,
                                    now,
                                    thread_id,
                                ),
                            )
                            await db.commit()

                # CASE B: Stage Boss Phase at 10:00 (Fight to the finish with Anti-Stall escalation)
                else:
                    b_cfg = stage_data.get("boss", {})
                    boss_name = b_cfg.get("name", "Stage Boss")
                    boss_atk_base = float(b_cfg.get("atk", 18))
                    boss_def = float(b_cfg.get("def", 8))
                    esc_interval = max(1, int(b_cfg.get("escalation_interval_sec", 10)))
                    esc_pct = float(b_cfg.get("escalation_atk_bonus_pct", 0.25))

                    boss_elapsed = int(run_data.get("boss_elapsed_sec", 0)) + delta_sec
                    boss_hp_curr = float(run_data.get("boss_hp_current", 100))
                    boss_hp_max = float(run_data.get("boss_hp_max", 100))

                    attacks_count = max(1.0, delta_sec / in_run["ticker"])
                    pet_dmg_to_boss = round(max(1.0, attacks_count * in_run["atk"] * ((100.0 - boss_def) / 100.0)), 1)
                    boss_hp_curr = round(max(0.0, boss_hp_curr - pet_dmg_to_boss), 1)

                    if boss_hp_curr <= 0.0:
                        async with open_db(DB_FILE) as db:
                            await db.execute(
                                "UPDATE active_pet_runs SET boss_hp_current = 0, kills_count = ?, soul_dust_earned = ? WHERE thread_id = ?",
                                (kills + 1, dust, thread_id),
                            )
                            await db.commit()
                        end_reason_to_trigger = "VICTORY"
                    else:
                        stacks = boss_elapsed // esc_interval
                        boss_mult = 1.0 + (stacks * esc_pct)
                        raw_boss_dmg = boss_atk_base * boss_mult * (delta_sec / 3.5)
                        def_mult = (100.0 - in_run["def"]) / 100.0
                        stone_mult = (100.0 - (in_run["stone_red_pct"] * 0.5)) / 100.0
                        boss_dmg_to_pet = round(max(1.5, raw_boss_dmg * def_mult * stone_mult), 1)
                        hp_curr = round(max(0.0, hp_curr - boss_dmg_to_pet), 1)

                        log_line = f"Final Clash! {pet_info.get('name')} deals -{pet_dmg_to_boss} HP to Boss | {boss_name} hits back for -{boss_dmg_to_pet} HP!"

                        if hp_curr <= 0.0:
                            async with open_db(DB_FILE) as db:
                                await db.execute(
                                    "UPDATE active_pet_runs SET pet_hp_current = 0, boss_hp_current = ?, boss_elapsed_sec = ?, soul_dust_earned = ? WHERE thread_id = ?",
                                    (boss_hp_curr, boss_elapsed, dust, thread_id),
                                )
                                await db.commit()
                            end_reason_to_trigger = "DEFEAT"
                        else:
                            async with open_db(DB_FILE) as db:
                                await db.execute(
                                    """
                                    UPDATE active_pet_runs
                                    SET pet_hp_current = ?, boss_hp_current = ?, boss_elapsed_sec = ?,
                                        last_log = ?, last_tick_time = ?
                                    WHERE thread_id = ?
                                    """,
                                    (hp_curr, boss_hp_curr, boss_elapsed, log_line, now, thread_id),
                                )
                                await db.commit()

        # OUTSIDE THE LOCK: trigger finish_pet_run or update the live message
        if end_reason_to_trigger:
            await finish_pet_run(self.bot, thread_id, reason=end_reason_to_trigger)
            return

        self._queue_screen(thread_id)

    @tasks.loop(seconds=3.8)
    @keep_running
    async def survivor_ticker_loop(self):
        """Real-time loop ticking all active Survivor Runs inside player Sanctuaries."""
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT * FROM active_pet_runs") as cur:
                active_rows = await cur.fetchall()

        if not active_rows:
            return

        cfg = get_config()
        afk_warn_sec = int(cfg.get("pet_afk_warning_sec", 150))    # 2:30 min
        afk_cancel_sec = int(cfg.get("pet_afk_cancel_sec", 300))   # 5:00 min
        stages_db = load_json(PET_STAGES_FILE)
        skills_db = load_json(PET_SKILLS_FILE)
        now = time.time()

        await for_each(active_rows, self._tick_run, now, afk_warn_sec, afk_cancel_sec, stages_db, skills_db, limit=PARALLEL_TASKS)

    @survivor_ticker_loop.before_loop
    async def before_survivor_ticker(self):
        await self.bot.wait_until_ready()

    # --------------------------------------------------------------------------
    # /sanctuary (Open/Recover Personal Sanctuary & Starter Pet Selection)
    # --------------------------------------------------------------------------
    @app_commands.command(name="sanctuary", description="Open or restore your private Pet Sanctuary in the HUB")
    async def sanctuary_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        guild_id = str(interaction.guild_id)
        player = await Player.create(user_id)

        if not await check_player_can_act(interaction, player):
            return

        pets = await PlayerPet.get_all_user_pets(user_id)
        if not pets:
            await interaction.response.defer(ephemeral=True)
            narr_text = build_starter_pet_narrator_text(player.nickname, from_sanctuary=True)
            card_bytes = await render_narrator_card_safe(narr_text, highlight_terms=(player.nickname,))
            view = StarterPetSelectView(
                user_id,
                guild_id,
                filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                details_text=build_starter_pet_details_text(
                    nickname=player.nickname,
                    show_roster=True,
                ),
                fallback_text=None if card_bytes is not None else f"**{player.nickname}**\n*{narr_text}*",
            )
            send_kwargs: dict = {"view": view, "ephemeral": True}
            if card_bytes is not None:
                send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
            return await interaction.followup.send(**send_kwargs)

        await interaction.response.defer(ephemeral=True)
        thread, err_msg = await ensure_sanctuary_thread_and_dashboard(
            interaction.guild, interaction.user, player, force_new_dashboard=False
        )
        if not thread:
            return await interaction.followup.send(err_msg or "❌ Error opening Sanctuary.", ephemeral=True)

        await interaction.followup.send(
            f"🏛️ **Your Personal Sanctuary is active and ready!**\n👉 Enter here: <#{thread.id}>",
            ephemeral=True,
        )

    # --------------------------------------------------------------------------
    # /pet_gacha (Summon Pets at the [GAMBLING_STATION])
    # --------------------------------------------------------------------------
    @app_commands.command(name="pet_gacha", description="Summon a new Pet at the [GAMBLING_STATION]")
    async def pet_gacha_slash(self, interaction: discord.Interaction):
        guild_id = str(interaction.guild_id)
        user_id = str(interaction.user.id)
        cost = int(get_config().get("pet_gacha_cost_essence", 250))

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT is_completed FROM server_buildings WHERE guild_id = ? AND building_name = ?",
                (guild_id, "[GAMBLING_STATION]"),
            ) as cur:
                b_row = await cur.fetchone()
                if not b_row or not b_row["is_completed"]:
                    return await interaction.response.send_message(
                        "❌ **MISSING STRUCTURE:** The `[GAMBLING_STATION]` has not been built in this World yet!",
                        ephemeral=True,
                    )

        pets_db = load_json(PETS_FILE)
        if not pets_db:
            return await interaction.response.send_message("❌ No Pets configured in `pets.json`.", ephemeral=True)

        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            ess_current = player.inventory.get("[ESSENCE]", 0)
            if ess_current < cost:
                return await interaction.response.send_message(
                    f"❌ You do not have enough `[ESSENCE]` for a Gacha summon! Cost: **{cost}** {EMOJI_ESSENCE} *(Balance: {ess_current})*.",
                    ephemeral=True,
                )

            player.remove_item("[ESSENCE]", cost)
            await player.save()
            record_telemetry_event("RESOURCE_FLOW", user_id, {"resource": "[ESSENCE]", "amount": cost, "direction": "SPEND", "source": "PET_GACHA"})

            # Weighted tier pull (60% SUPER, 30% MEGA, 9% GIGA, 1% ULTRA)
            tiers = [t[0] for t in TIER_WEIGHTS]
            weights = [t[1] for t in TIER_WEIGHTS]
            chosen_tier = random.choices(tiers, weights=weights, k=1)[0]
            tier_meta = next(t for t in TIER_WEIGHTS if t[0] == chosen_tier)

            pool = [pid for pid, pdata in pets_db.items() if pdata.get("tier") == chosen_tier]
            if not pool:
                pool = list(pets_db.keys())

            pulled_pet_id = random.choice(pool)
            pet_obj, is_duplicate = await PlayerPet.unlock_or_duplicate(user_id, pulled_pet_id, make_active_if_first=True)

        record_telemetry_event(
            "PET_GACHA_PULL",
            user_id,
            {
                "pet_id": pulled_pet_id,
                "tier": chosen_tier,
                "is_duplicate": bool(is_duplicate),
                "pet_level": int(pet_obj.level),
                "cost_essence": cost,
            },
            guild_id=guild_id,
        )

        p_info = pets_db.get(pulled_pet_id, {})
        st = pet_obj.get_effective_stats()
        rem_essence = player.inventory.get("[ESSENCE]", 0)

        if is_duplicate:
            dup_banner = (
                f"🔄 **[DUPLICATE ABSORBED // SOUL FUSION]**\n"
                f"You already owned **{p_info.get('name', pulled_pet_id)}**! The duplicate was fused:\n"
                f"✨ **+1 Permanent Base Level (`Lv. {pet_obj.level}`)** → **+{st['level_bonus_pct']}% to all overall statistics!**"
            )
        else:
            dup_banner = (
                f"🆕 **[NEW COMPANION UNLOCKED IN SANCTUARY!]**\n"
                f"**{p_info.get('name', pulled_pet_id)}** has joined your collection in `#sanctuary-{player.nickname.lower()}`!"
            )

        embed = discord.Embed(
            title=f"🎰 [VOID GACHA // SUMMON {chosen_tier}]",
            description=(
                f"**{player.nickname}** offered **{cost} [ESSENCE]** at the `[GAMBLING_STATION]` altar!\n\n"
                f"### {p_info.get('emoji', '🐾')} **{p_info.get('name', pulled_pet_id)}** — `{chosen_tier}` *({tier_meta[2]})*\n"
                f"> **Element:** `{p_info.get('element')}` • **Archetype:** `{p_info.get('archetype')}`\n"
                f"> **Innate Technique:** **{p_info.get('weapon_name')}** — *{p_info.get('weapon_desc')}*\n"
                f"> **Current Parameters:** ❤️ `{st['hp']} HP` • ⚔️ `{st['atk']} ATK` • 🛡️ `{st['def']}% DEF` • ⚡ `{st['ticker']}s`\n\n"
                f"{dup_banner}\n\n"
                f"{EMOJI_ESSENCE} **Remaining Balance:** `{rem_essence:,} [ESSENCE]`"
            ),
            color=tier_meta[3],
        )
        embed.set_footer(text=get_uncanny_footer(f"TIER: {chosen_tier} // PLAYER: {player.nickname.upper()}"))
        await interaction.response.send_message(embed=embed)

        try:
            await ensure_sanctuary_thread_and_dashboard(interaction.guild, interaction.user, player)
        except Exception:
            log_ignored(logger, "pet_gacha_slash")

    # --------------------------------------------------------------------------
    # /pet_duel (Solemn [CHALLENGER] Duel Protocol)
    # --------------------------------------------------------------------------
    @app_commands.command(name="pet_duel", description="Challenge another [CHALLENGER] to a solemn duel between active Pets")
    @app_commands.describe(
        opponent="The [CHALLENGER-2] you wish to challenge",
        essence_wager="Amount of [ESSENCE] wagered by each [CHALLENGER] (0 for honor duel)",
    )
    async def pet_duel_slash(self, interaction: discord.Interaction, opponent: discord.Member, essence_wager: int = 0):
        challenger1_id = str(interaction.user.id)
        challenger2_id = str(opponent.id)

        if challenger1_id == challenger2_id or opponent.bot:
            return await interaction.response.send_message("❌ You must challenge a distinct human `[CHALLENGER-2]`!", ephemeral=True)

        if essence_wager < 0 or essence_wager > 10000:
            return await interaction.response.send_message("❌ The wager must be between `0` and `10000 [ESSENCE]`.", ephemeral=True)

        p1 = await Player.create(challenger1_id)
        p2 = await Player.create(challenger2_id)

        if not getattr(p2, "is_registered", False) or str(p2.home_guild_id) != str(interaction.guild_id):
            return await interaction.response.send_message("❌ The selected target is not a registered player in this World!", ephemeral=True)
        if not p2.is_alive:
            return await interaction.response.send_message("❌ The selected `[CHALLENGER-2]` is currently `[DOWN]` or `[DEAD]`.", ephemeral=True)

        pet1 = await PlayerPet.get_active_pet(challenger1_id)
        pet2 = await PlayerPet.get_active_pet(challenger2_id)
        if not pet1:
            return await interaction.response.send_message("❌ You do not have an active Pet! Set up your `/sanctuary` first.", ephemeral=True)
        if not pet2:
            return await interaction.response.send_message(f"❌ **{p2.nickname}** has not bound a Pet in their Sanctuary yet!", ephemeral=True)

        if essence_wager > 0:
            if p1.inventory.get("[ESSENCE]", 0) < essence_wager:
                return await interaction.response.send_message(f"❌ You do not have `{essence_wager} [ESSENCE]` to cover this wager!", ephemeral=True)
            if p2.inventory.get("[ESSENCE]", 0) < essence_wager:
                return await interaction.response.send_message(f"❌ `[CHALLENGER-2]` **{p2.nickname}** does not hold `{essence_wager} [ESSENCE]`!", ephemeral=True)

        info1 = pet1.get_static_info()
        info2 = pet2.get_static_info()
        timeout_sec = int(get_config().get("pet_duel_timeout_sec", 120))

        protocol_box = (
            "```text\n"
            "⚠️ [DUEL ENGAGEMENT PROTOCOL // PROCEDURE OPEN]\n"
            f"[CHALLENGER-1] {p1.nickname} issues a formal challenge to [CHALLENGER-2] {p2.nickname}.\n"
            f"Wager at stake: {essence_wager} [ESSENCE].\n"
            f"Protocol response window: {timeout_sec} seconds.\n"
            "```"
        )

        embed = discord.Embed(
            title="⚔️ [SOLEMN PROTOCOL // CHALLENGER DUEL]",
            description=(
                f"{protocol_box}\n"
                f"🔹 **`[CHALLENGER-1]`:** <@{challenger1_id}> — {info1.get('emoji', '🐾')} **{info1.get('name', pet1.pet_id)}** `[Lv.{pet1.level}]`\n"
                f"🔸 **`[CHALLENGER-2]`:** <@{challenger2_id}> — {info2.get('emoji', '🐾')} **{info2.get('name', pet2.pet_id)}** `[Lv.{pet2.level}]`\n\n"
                f"*Awaiting formal authorization from `[CHALLENGER-2]` <@{challenger2_id}>...*"
            ),
            color=0xE67E22,
        )
        embed.set_footer(text=get_uncanny_footer("WAITING FOR CHALLENGER-2 AUTHORIZATION"))

        view = PetDuelChallengeView(challenger1_id, challenger2_id, essence_wager, str(interaction.guild_id))
        await interaction.response.send_message(content=f"<@{challenger2_id}>", embed=embed, view=view)
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot):
    bot.add_view(SanctuaryDashboardView())
    await bot.add_cog(PetSanctuaryCog(bot))
