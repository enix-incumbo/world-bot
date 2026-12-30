import asyncio
import inspect
import io
import json
import logging
import time
import traceback

import discord
from discord import app_commands
from discord.ext import commands

from core.config import get_config, load_json
from core.database import open_db, transaction
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import CLASSES_FILE, DB_FILE
from core.tasks import run_in_background
from core.telemetry import record_cooldown_friction, record_telemetry_event
from core.ui import (
    clean_name,
    normalize_zone_name,
)
from core.ui_render import fmt_num, run_render_job
from models.player import DEFAULT_EQUIP_SLOTS, Player, is_nickname_taken
from services.agency import (
    awaken_player_agency_state,
    ensure_and_assign_agency_role,
    trigger_awakening_climax,
    try_burn_cooldown,
)
from services.anomalies import dispatch_anomaly
from services.down import DownStruggleV2View, check_player_can_act
from services.npc_dialogue import (
    DIALOGUE_FILENAME,
    DialogueBeat,
    NpcCutsceneNextButton,
    NpcCutsceneView,
    register_cutscene,
    render_npc_dialogue_card,
)
from services.onboarding_ui import (
    LEVEL_UP_CARD_FILENAME,
    build_forest_fallback_text,
    build_forest_poll_details_text,
    build_forest_poll_narrator_text,
    build_forest_unlocked_details_text,
    build_forest_unlocked_narrator_text,
    build_help_view,
    build_hub_heal_details_text,
    build_hub_heal_fallback_text,
    build_hub_heal_narrator_text,
    build_init_step1_details_text,
    build_init_step1_fallback_text,
    build_init_step1_narrator_text,
    build_level_up_fallback_text,
    build_starter_pet_details_text,
    build_starter_pet_narrator_text,
    render_level_up_card,
)
from services.profile_card import (
    PROFILE_CARD_FILENAME,
    ProfileCardView,
    build_profile_fallback_embed,
    collect_profile_data,
    fetch_avatar_bytes,
    render_profile_card,
)
from services.sanctuary import StarterPetSelectView
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_NEUTRAL,
    NARRATOR_CARD_FILENAME,
    HybridNarratorView,
    render_narrator_card_safe,
    v2_edit_or_replace,
)

logger = logging.getLogger(__name__)


async def _defer_component_if_supported(interaction: discord.Interaction) -> None:
    """Defer component clicks before locks/DB/Pillow when the interaction supports response editing."""
    if interaction.response.is_done():
        return
    if callable(getattr(interaction, "edit_original_response", None)):
        await interaction.response.defer()


class LevelUpView(discord.ui.LayoutView):
    def __init__(
        self,
        user_id: str,
        *,
        filename: str | None = LEVEL_UP_CARD_FILENAME,
        description: str | None = "[LEVEL UP]",
        fallback_text: str | None = None,
        status_text: str = "Select a reward.",
    ):
        super().__init__(timeout=300)
        self.user_id = str(user_id)

        self.btn_atk = discord.ui.Button(label="[ATK] +2", style=discord.ButtonStyle.danger)
        self.btn_hp = discord.ui.Button(label="[HP] +10", style=discord.ButtonStyle.primary)
        self.btn_essence = discord.ui.Button(label="[ESSENCE] +200", style=discord.ButtonStyle.success)
        self.btn_atk.callback = self._on_atk
        self.btn_hp.callback = self._on_hp
        self.btn_essence.callback = self._on_essence

        self.status_display = discord.ui.TextDisplay(status_text)

        children: list[discord.ui.Item] = []
        if fallback_text is not None or not filename:
            text = fallback_text if (fallback_text and fallback_text.strip()) else "[LEVEL UP]"
            children.append(discord.ui.TextDisplay(text))
        else:
            media_item = (
                discord.MediaGalleryItem(f"attachment://{filename}", description=description)
                if description
                else discord.MediaGalleryItem(f"attachment://{filename}")
            )
            children.append(discord.ui.MediaGallery(media_item))

        children.append(self.status_display)
        children.append(discord.ui.ActionRow(self.btn_atk, self.btn_hp, self.btn_essence))
        self.container = discord.ui.Container(*children, accent_color=ACCENT_NEUTRAL)
        self.add_item(self.container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("You cannot choose level-up rewards for another player.", ephemeral=True)
            return False
        return await check_player_can_act(interaction)

    async def _claim(self, interaction: discord.Interaction, label: str, apply_reward):
        """Spend one pending reward. Extra clicks find none left."""
        async with get_entity_lock(f"player_{self.user_id}"):
            player = await Player.create(self.user_id)
            claimed = player.pending_level_ups > 0
            if claimed:
                player.pending_level_ups -= 1
                apply_reward(player)
                await player.save()

        if not claimed:
            return await interaction.response.send_message("You have already claimed this level-up reward.", ephemeral=True)

        text = f"Selected: **{label}**."
        if player.pending_level_ups:
            text += f" Rewards remaining: **{player.pending_level_ups}**."
        self.status_display.content = text
        for btn in (self.btn_atk, self.btn_hp, self.btn_essence):
            btn.disabled = not player.pending_level_ups
        await interaction.response.edit_message(view=self)

    async def _on_atk(self, interaction: discord.Interaction):
        def boost(player: Player):
            player.bonus_atk += 2

        await self._claim(interaction, "[ATK] +2", boost)

    async def _on_hp(self, interaction: discord.Interaction):
        def boost(player: Player):
            player.add_max_hp(10, heal_delta=True, track_bonus=True)

        await self._claim(interaction, "[HP] +10", boost)

    async def _on_essence(self, interaction: discord.Interaction):
        await self._claim(interaction, "[ESSENCE] +200", lambda player: player.add_item("[ESSENCE]", "[ESSENCES]", 200))


class ForestUnlockView(HybridNarratorView):
    def __init__(
        self,
        guild_id: str | None = None,
        req_players: int | None = None,
        initial_count: int = 0,
        *,
        filename: str | None = NARRATOR_CARD_FILENAME,
        description: str | None = "[FOREST] Expansion",
        details_text: str | None = None,
        fallback_text: str | None = None,
    ):
        self.guild_id = guild_id
        self.req_players = req_players or int(get_config().get("forest_unlock_req_players", 1))
        self.btn_unlock = discord.ui.Button(
            label=f"[JOIN] ({initial_count}/{self.req_players})",
            style=discord.ButtonStyle.success,
            custom_id="btn_forest_unlock",
        )
        self.btn_unlock.callback = self.btn_unlock_callback
        super().__init__(
            filename=filename,
            description=description,
            details_text=details_text,
            fallback_text=fallback_text,
            accent_color=ACCENT_NEUTRAL,
            action_rows=[self.btn_unlock],
            timeout=None,
        )

    async def btn_unlock_callback(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))
        if not await check_player_can_act(interaction, player):
            return

        await interaction.response.defer()
        guild_id_str = str(self.guild_id or interaction.guild_id)
        user_id_str = str(interaction.user.id)
        req_players = int(get_config().get("forest_unlock_req_players", 1))

        unlocked_now = False
        already_done = False
        already_joined = False
        joined_users: list[str] = []
        new_channel = None
        missing_world = False

        async with get_entity_lock(f"forest_unlock_{guild_id_str}"):
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT category_id, forest_unlock_done, forest_join_users_json FROM worlds WHERE guild_id = ?",
                    (guild_id_str,),
                ) as cursor:
                    row = await cursor.fetchone()
                    if not row:
                        missing_world = True
                    elif int(row["forest_unlock_done"] or 0) == 1:
                        already_done = True
                    else:
                        try:
                            joined_users = json.loads(row["forest_join_users_json"] or "[]")
                        except Exception:
                            joined_users = []

                        if user_id_str in joined_users:
                            already_joined = True
                        else:
                            joined_users.append(user_id_str)
                            current_count = len(joined_users)

                            if current_count >= req_players:
                                category_id = int(row["category_id"])
                                category = discord.utils.get(interaction.guild.categories, id=category_id)
                                if category:
                                    existing = next((c for c in category.text_channels if normalize_zone_name(c.name) == "forest"), None)
                                    if not existing:
                                        new_channel = await interaction.guild.create_text_channel("forest", category=category)
                                    else:
                                        new_channel = existing

                                await db.execute(
                                    "UPDATE worlds SET forest_unlock_done = 1, forest_join_users_json = ? WHERE guild_id = ?",
                                    (json.dumps(joined_users), guild_id_str),
                                )
                                await db.commit()
                                unlocked_now = True
                            else:
                                await db.execute(
                                    "UPDATE worlds SET forest_join_users_json = ? WHERE guild_id = ?",
                                    (json.dumps(joined_users), guild_id_str),
                                )
                                await db.commit()

        if missing_world:
            return
        if already_done:
            return await interaction.followup.send("`[FOREST]` is already unlocked.", ephemeral=True)
        if already_joined:
            return await interaction.followup.send("You have already joined this expansion.", ephemeral=True)

        if unlocked_now:
            chan_ref = f"<#{new_channel.id}>" if new_channel else "`#forest`"
            narr_text = build_forest_unlocked_narrator_text()
            card_bytes = await render_narrator_card_safe(narr_text)
            unlocked_view = HybridNarratorView(
                NARRATOR_CARD_FILENAME if card_bytes is not None else None,
                description="[FOREST] Unlocked",
                details_text=build_forest_unlocked_details_text(joined_users, chan_ref),
                fallback_text=None if card_bytes is not None else build_forest_fallback_text(narr_text),
                accent_color=ACCENT_ALIVE,
                timeout=None,
            )
            if interaction.message is not None:
                try:
                    await interaction.message.unpin()
                except Exception:
                    log_ignored(logger, "btn_unlock")
            if getattr(self, "_cache_key", None) is not None:
                self.stop()
            await v2_edit_or_replace(
                interaction.message,
                unlocked_view,
                channel=interaction.channel,
                file_bytes=card_bytes,
                filename=NARRATOR_CARD_FILENAME,
                delete_legacy_on_replace=True,
            )
            return

        narr_text = build_forest_poll_narrator_text(req_players)
        card_bytes = await render_narrator_card_safe(narr_text)
        updated_view = ForestUnlockView(
            guild_id=guild_id_str,
            req_players=req_players,
            initial_count=len(joined_users),
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            details_text=build_forest_poll_details_text(joined_users, req_players),
            fallback_text=None if card_bytes is not None else build_forest_fallback_text(narr_text),
        )
        await v2_edit_or_replace(
            interaction.message,
            updated_view,
            channel=interaction.channel,
            file_bytes=card_bytes,
            filename=NARRATOR_CARD_FILENAME,
            delete_legacy_on_replace=True,
            pin_on_replace=True,
        )


# Worlds where the introduction is being told right now
_ARIA_RUNNING: set[str] = set()
_FOREST_POLL_SENT: set[str] = set()

ARIA_INTRO_BEATS: list[DialogueBeat] = [
    DialogueBeat(
        speaker="",
        text="A sudden rift tears open above the [HUB]. A flailing silhouette plummets from the sky and crashes onto the stone floor - 0.0 HP taken.",
        portrait=None,
    ),
    DialogueBeat(
        speaker="???",
        text="O-owww! My head, my back, my everything! W-wait, huh? Why does my health bar still say 100%?!",
        portrait=None,
    ),
    DialogueBeat(
        speaker="ARIA",
        text="W-wah!! You're already here?! Those tags floating above your heads... you're [PLAYERS], aren't you?!",
        portrait="aria_panic",
    ),
    DialogueBeat(
        speaker="ARIA",
        text="A-ahem! Welcome! I am Aria, your official [GUIDE]! I'll drop /help for you - and use /interact on [GUIDE] anytime!",
        portrait="aria_neutral",
    ),
    DialogueBeat(
        speaker="ARIA",
        text="Ooh, what's this shiny green button... [EXPAND_ZONE: FOREST]? Looks super fun! Let's click it!",
        portrait="aria_smug",
    ),
]


async def _finish_aria_intro_hub(hub_channel, guild_id_str: str) -> None:
    """Post /help orientation and the Forest unlock poll once Aria's #hub cutscene finishes."""
    if hub_channel is None:
        return
    await hub_channel.send(view=build_help_view())

    req_players = int(get_config().get("forest_unlock_req_players", 1))
    joined_users: list[str] = []
    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT forest_unlock_done, forest_join_users_json FROM worlds WHERE guild_id = ?",
            (guild_id_str,),
        ) as cur_f:
            f_row = await cur_f.fetchone()
            already_done = int(f_row["forest_unlock_done"] or 0) if f_row else 0
            if f_row:
                try:
                    joined_users = json.loads(f_row["forest_join_users_json"] or "[]")
                except Exception:
                    joined_users = []

    if not already_done and guild_id_str not in _FOREST_POLL_SENT:
        _FOREST_POLL_SENT.add(guild_id_str)
        narr_text = build_forest_poll_narrator_text(req_players)
        card_bytes = await render_narrator_card_safe(narr_text)
        view_forest = ForestUnlockView(
            guild_id=guild_id_str,
            req_players=req_players,
            initial_count=len(joined_users),
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            details_text=build_forest_poll_details_text(joined_users, req_players),
            fallback_text=None if card_bytes is not None else build_forest_fallback_text(narr_text),
        )
        send_kwargs: dict = {"view": view_forest}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
        poll_message = await hub_channel.send(**send_kwargs)
        try:
            await poll_message.pin()
        except Exception:
            log_ignored(logger, "_finish_aria_intro_hub")


register_cutscene("aria_intro", ARIA_INTRO_BEATS, on_complete=_finish_aria_intro_hub)


async def trigger_aria_hub_sequence(bot: commands.Bot, hub_channel: discord.TextChannel, guild_id_str: str):
    """
    20 seconds after the first /initialize in the World:
    1) Unlocks /help and [GUIDE] and marks aria_intro_done = 2.
    2) Posts Beat 0 of Aria's Undertale-style #hub dialogue box (updated in-place via NEXT ▸).
    3) Finishing the final beat posts /help and the Forest unlock poll.
    """
    if guild_id_str in _ARIA_RUNNING:
        return
    _ARIA_RUNNING.add(guild_id_str)
    try:
        delay_sec = max(1, int(get_config().get("aria_fall_delay_sec", 20)))
        await asyncio.sleep(delay_sec)

        async with open_db(DB_FILE) as db:
            await db.execute("UPDATE worlds SET help_unlocked = 1 WHERE guild_id = ?", (guild_id_str,))
            await db.execute("INSERT OR IGNORE INTO unlocked_npcs (guild_id, npc_name) VALUES (?, '[GUIDE]')", (guild_id_str,))
            await db.commit()

        first_beat = ARIA_INTRO_BEATS[0]
        try:
            card_bytes = await run_render_job(render_npc_dialogue_card, first_beat, True, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering Aria intro beat 0 for guild %s", guild_id_str)
            card_bytes = None

        if card_bytes is not None:
            file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
            view = NpcCutsceneView("aria_intro", guild_id_str, next_step=1, speaker=first_beat.speaker or "Narrator")
            await hub_channel.send(file=file, view=view)
        else:
            # Keep NEXT ▸ interactive with V2 TextDisplay so #forest can never soft-lock
            view = NpcCutsceneView(
                "aria_intro",
                guild_id_str,
                next_step=1,
                speaker=first_beat.speaker or "Narrator",
                fallback_beat=first_beat,
            )
            await hub_channel.send(view=view)

        # Mark completed only after Beat 0 is actually posted so restarts retry on send failure
        async with open_db(DB_FILE) as db:
            await db.execute("UPDATE worlds SET aria_intro_done = 2 WHERE guild_id = ?", (guild_id_str,))
            await db.commit()
    except Exception:
        logger.exception("Error in trigger_aria_hub_sequence")
    finally:
        _ARIA_RUNNING.discard(guild_id_str)


class ClassSelectView(HybridNarratorView):
    def __init__(
        self,
        user_id: str,
        nickname: str,
        *,
        filename: str | None = NARRATOR_CARD_FILENAME,
        description: str | None = "[INITIALIZE] Class Selection",
        details_text: str | None = None,
        fallback_text: str | None = None,
    ):
        self.user_id = str(user_id)
        self.nickname = nickname
        self.classes_db = load_json(CLASSES_FILE)

        options = []
        for class_name, info in self.classes_db.items():
            options.append(
                discord.SelectOption(
                    label=class_name,
                    description=info.get("description", ""),
                )
            )

        self.select_menu = discord.ui.Select(
            placeholder="Select your class...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.select_menu.callback = self.select_class
        super().__init__(
            filename=filename,
            description=description,
            details_text=details_text if details_text is not None else build_init_step1_details_text(nickname),
            fallback_text=fallback_text,
            accent_color=ACCENT_NEUTRAL,
            action_rows=[self.select_menu],
            owner_id=self.user_id,
            timeout=180,
        )

    async def select_class(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This selection does not belong to you!", ephemeral=True)

        await _defer_component_if_supported(interaction)
        guild_id_str = str(interaction.guild_id)
        chosen_class = self.select_menu.values[0]

        async with get_entity_lock(f"player_{self.user_id}"):
            player = await Player.create(self.user_id)
            if getattr(player, "is_registered", False):
                msg = "You are already registered."
                if interaction.response.is_done():
                    return await interaction.followup.send(msg, ephemeral=True)
                return await interaction.response.send_message(msg, ephemeral=True)

            class_info = self.classes_db.get(chosen_class, {})
            hp_val = class_info.get("hp_max", 100)
            starting_weapon = class_info.get("starting_weapon", "[WOODEN_SWORD]")

            player.nickname = self.nickname
            player.class_name = chosen_class
            player.hp_current = hp_val
            player.hp_max = hp_val
            player.equipped = DEFAULT_EQUIP_SLOTS.copy()
            player.equipped["[MAIN-HAND]"] = starting_weapon
            player.inventory = {"[HEALTH_POTION]": 1, "[BREAD]": 2}
            player.storage = {}
            player.target = None
            player.level = 1
            player.exp_current = 0
            player.bonus_atk = 0
            player.home_guild_id = guild_id_str
            player.status = "ALIVE"
            player.struggle_clicks = 0
            # Another player may have chosen the same nickname in the meantime
            async with transaction() as db:
                nickname_taken = await is_nickname_taken(db, self.nickname, guild_id_str)
                if not nickname_taken:
                    await player.save(db)

        if nickname_taken:
            taken_msg = f"**{self.nickname}** has just been taken in this World. Run `/initialize` again to choose another nickname."
            if interaction.response.is_done():
                return await interaction.followup.send(taken_msg, ephemeral=True)
            return await interaction.response.send_message(taken_msg, ephemeral=True)

        narr_text = build_starter_pet_narrator_text(self.nickname, class_name=chosen_class)
        card_bytes = await render_narrator_card_safe(narr_text, highlight_terms=(self.nickname,))
        starter_view = StarterPetSelectView(
            self.user_id,
            guild_id_str,
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            details_text=build_starter_pet_details_text(
                nickname=self.nickname,
                class_name=chosen_class,
                hp_max=hp_val,
                starting_weapon=starting_weapon,
            ),
            fallback_text=None if card_bytes is not None else f"**{self.nickname}**\n*{narr_text}*",
        )
        attachments = [discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)] if card_bytes is not None else []
        if interaction.response.is_done() and callable(getattr(interaction, "edit_original_response", None)):
            await interaction.edit_original_response(view=starter_view, attachments=attachments)
        else:
            await interaction.response.edit_message(view=starter_view, attachments=attachments)

        # Trigger Aria's automatic arrival sequence in #hub (20s after the very first /initialize in this World)
        should_trigger_aria = False
        hub_channel = None
        async with get_entity_lock(f"aria_intro_{guild_id_str}"):
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT hub_channel_id, aria_intro_done FROM worlds WHERE guild_id = ?",
                    (guild_id_str,),
                ) as cursor_world:
                    world_row = await cursor_world.fetchone()
                    if world_row and world_row["hub_channel_id"] and int(world_row["aria_intro_done"] or 0) == 0:
                        await db.execute("UPDATE worlds SET aria_intro_done = 1 WHERE guild_id = ?", (guild_id_str,))
                        await db.commit()
                        hub_channel = interaction.guild.get_channel(int(world_row["hub_channel_id"]))
                        if hub_channel:
                            should_trigger_aria = True

        if should_trigger_aria and hub_channel:
            run_in_background(trigger_aria_hub_sequence(interaction.client, hub_channel, guild_id_str), name=f"aria-{guild_id_str}")


class NicknameModal(discord.ui.Modal, title="INITIALIZE PLAYER"):
    nickname = discord.ui.TextInput(label="NICKNAME", placeholder="[NONE]", min_length=1, max_length=24)

    async def on_submit(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        nickname, problem = clean_name(self.nickname.value)
        if not problem:
            async with open_db(DB_FILE) as db:
                if await is_nickname_taken(db, nickname, str(interaction.guild_id)):
                    problem = f"**{nickname}** is already taken in this World."
        if problem:
            return await interaction.response.send_message(f"❌ You cannot use this nickname. {problem}\nRun `/initialize` again to choose another one.", ephemeral=True)

        await interaction.response.defer(ephemeral=True, thinking=True)
        narr_text = build_init_step1_narrator_text(nickname)
        card_bytes = await render_narrator_card_safe(narr_text, highlight_terms=(nickname,))
        view = ClassSelectView(
            user_id,
            nickname,
            filename=NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            fallback_text=None if card_bytes is not None else build_init_step1_fallback_text(nickname),
        )
        send_kwargs: dict = {"view": view, "ephemeral": True}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)


class PlayerSetup(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-register persistent DownStruggleV2View instances for any players currently [DOWN]."""
        try:
            req_clicks = int(get_config().get("struggle_required_clicks", 3))
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT user_id, struggle_clicks FROM players WHERE status = 'DOWN' OR (status != 'DEAD' AND hp_current <= 0)"
                ) as cur:
                    rows = await cur.fetchall()
            for r in rows:
                self.bot.add_view(
                    DownStruggleV2View(
                        str(r["user_id"]),
                        clicks=int(r["struggle_clicks"] or 0),
                        req_clicks=req_clicks,
                    )
                )
        except Exception:
            log_ignored(logger, "on_ready")

        # Tell Aria's introduction again where a restart interrupted it
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT guild_id, hub_channel_id FROM worlds WHERE aria_intro_done = 1") as cur:
                    interrupted = await cur.fetchall()
            for world in interrupted:
                guild = self.bot.get_guild(int(world["guild_id"]))
                hub_channel = guild.get_channel(int(world["hub_channel_id"])) if guild and world["hub_channel_id"] else None
                if hub_channel:
                    run_in_background(trigger_aria_hub_sequence(self.bot, hub_channel, world["guild_id"]), name=f"aria-{world['guild_id']}")
        except Exception:
            log_ignored(logger, "on_ready")

    @app_commands.command(name="initialize", description="INITIALIZE YOURSELF AS A PLAYER.")
    async def initialize_slash(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))
        if getattr(player, "is_registered", False):
            if player.home_guild_id and str(interaction.guild_id) != str(player.home_guild_id):
                return await interaction.response.send_message(
                    "❌ **[WORLD LOCK]:** You are already registered in another World! You cannot create a second vessel on another server.",
                    ephemeral=True,
                )
            await interaction.response.send_message(
                f"⚠️ You are already registered as **{player.nickname}**! If you have not chosen a Pet yet or want to open your Sanctuary, use `/sanctuary`.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_modal(NicknameModal())

    @app_commands.command(name="profile", description="Inspect your player profile card")
    async def profile_slash(self, interaction: discord.Interaction):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        data, avatar_bytes = await asyncio.gather(
            collect_profile_data(player, guild_id),
            fetch_avatar_bytes(interaction.user),
        )

        try:
            card_bytes = await run_render_job(render_profile_card, data, avatar_bytes, max_seconds=8.0)
        except Exception as exc:
            logger.exception("Error rendering /profile card for user %s", player.user_id)
            try:
                await dispatch_anomaly(
                    self.bot,
                    interaction.guild,
                    category="UI_RENDER_ERROR",
                    component_origin="/profile",
                    user=interaction.user,
                    channel_name=getattr(interaction.channel, "name", "unknown"),
                    error_message=f"{type(exc).__name__}: {exc}",
                    traceback_short=traceback.format_exc(),
                )
            except Exception:
                log_ignored(logger, "profile_slash")
            card_bytes = None

        if card_bytes is not None:
            file = discord.File(io.BytesIO(card_bytes), filename=PROFILE_CARD_FILENAME)
            params = inspect.signature(ProfileCardView.__init__).parameters
            if "user_id" in params and "agency_unlocked" in params:
                view = ProfileCardView(
                    data["nickname"],
                    filename=PROFILE_CARD_FILENAME,
                    user_id=str(data.get("user_id", player.user_id)),
                    agency_unlocked=bool(data.get("agency_unlocked", player.agency_unlocked)),
                )
            else:
                view = ProfileCardView(data["nickname"], filename=PROFILE_CARD_FILENAME)
            await interaction.followup.send(view=view, file=file, ephemeral=True)
        else:
            await interaction.followup.send(embed=build_profile_fallback_embed(data), ephemeral=True)

    @app_commands.command(name="hub_heal", description="Rest inside the [HUB] hearth to restore 100% HP")
    async def hub_heal_slash(self, interaction: discord.Interaction):
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (str(interaction.guild_id),)) as cursor:
                row = await cursor.fetchone()
                if not row or str(interaction.channel_id) != str(row["hub_channel_id"]):
                    return await interaction.response.send_message(
                        "❌ You can only rest inside the **[HUB]** channel!",
                        ephemeral=True,
                    )

        user_id = str(interaction.user.id)
        cooldown_sec = int(get_config().get("hub_heal_cooldown_sec", 3600))
        now = time.time()

        refusal = None
        burned = False
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            if not getattr(player, "is_registered", False):
                refusal = "❌ You are not registered!"
            else:
                last_used = float(getattr(player, "hub_heal_last_used", 0) or 0)
                rem_sec = (last_used + cooldown_sec) - now
                if rem_sec > 0:
                    burned = try_burn_cooldown(player, rem_sec, "hub_heal")
                    if not burned:
                        record_cooldown_friction("hub_heal", user_id, rem_sec)
                        refusal = f"You rested recently. You can rest again <t:{int(last_used + cooldown_sec)}:R>."

                if not refusal:
                    player.full_heal()
                    player.hub_heal_last_used = now
                    await player.save()

        if refusal:
            return await interaction.response.send_message(refusal, ephemeral=True)

        await interaction.response.defer()
        narr_text = build_hub_heal_narrator_text(player.nickname, player.hp_max)
        card_bytes = await render_narrator_card_safe(narr_text, highlight_terms=(player.nickname,))
        view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[HUB] Hearth — {player.nickname}",
            details_text=build_hub_heal_details_text(player.hp_max, int(now + cooldown_sec), burned=burned),
            fallback_text=None if card_bytes is not None else build_hub_heal_fallback_text(
                player.nickname,
                player.hp_max,
                burned=burned,
            ),
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
        send_kwargs: dict = {"view": view}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)

    @app_commands.command(name="level_up", description="Advance to the next level and claim [REWARDS]")
    async def level_up_slash(self, interaction: discord.Interaction):
        user_id = str(interaction.user.id)
        awakened = False
        hp_bonus = 0
        async with get_entity_lock(f"player_{user_id}"):
            player = await Player.create(user_id)
            leveled_up = player.is_registered and player.can_level_up()
            if leveled_up:
                player.exp_current = round(float(player.exp_current - player.get_required_exp()), 1)
                player.level += 1
                player.pending_level_ups += 1

                hp_bonus = int(load_json(CLASSES_FILE).get(player.class_name, {}).get("hp_per_level", 0))
                player.add_max_hp(hp_bonus, heal_delta=True, track_bonus=False)
                if player.level >= 2 and not player.agency_unlocked:
                    awakened = awaken_player_agency_state(player, trigger="level_2")
                await player.save()

        if not player.is_registered:
            return await interaction.response.send_message("❌ You are not registered yet!", ephemeral=True)

        if not leveled_up and not player.pending_level_ups:
            return await interaction.response.send_message(
                f"Current progress: **[EXP]** {fmt_num(player.exp_current)} / {player.get_required_exp()}\n"
                "*Defeat more enemies to earn the remaining experience.*",
                ephemeral=True,
            )

        if leveled_up:
            record_telemetry_event(
                "PLAYER_LEVEL_UP",
                user_id,
                {
                    "new_level": int(player.level),
                    "class_name": str(player.class_name),
                    "hp_bonus": int(hp_bonus),
                    "agency_awakened": bool(awakened),
                },
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
            )

        await interaction.response.defer()
        reopened = not leveled_up
        try:
            card_bytes = await run_render_job(
                lambda n, lv, cn, hpb, pend, hm, reop: render_level_up_card(
                    n,
                    lv,
                    cn,
                    hpb,
                    pend,
                    hp_max=hm,
                    reopened=reop,
                ),
                player.nickname,
                player.level,
                player.class_name,
                hp_bonus if leveled_up else 0,
                player.pending_level_ups,
                player.hp_max,
                reopened,
                max_seconds=8.0,
            )
        except Exception:
            logger.exception("Error rendering /level_up card for user %s", user_id)
            card_bytes = None

        status_text = (
            f"Select a reward ({player.pending_level_ups} pending)."
            if player.pending_level_ups > 1
            else "Select a reward."
        )
        view = LevelUpView(
            user_id,
            filename=LEVEL_UP_CARD_FILENAME if card_bytes is not None else None,
            description=f"[LEVEL UP] {player.nickname}",
            fallback_text=None if card_bytes is not None else build_level_up_fallback_text(
                player.nickname,
                player.level,
                player.class_name,
                hp_bonus if leveled_up else 0,
                player.pending_level_ups,
                reopened=reopened,
            ),
            status_text=status_text,
        )
        send_kwargs: dict = {"view": view}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=LEVEL_UP_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)

        if awakened:
            await ensure_and_assign_agency_role(interaction.guild, user_id)
            await trigger_awakening_climax(
                interaction.followup,
                "level_2",
                player.nickname,
                ephemeral=True,
            )

    @app_commands.command(name="help", description="[HELP] Open the command index for [PLAYERS]")
    async def help_slash(self, interaction: discord.Interaction):
        await interaction.response.send_message(view=build_help_view(), ephemeral=True)


async def setup(bot: commands.Bot):
    bot.add_view(ForestUnlockView())
    bot.add_dynamic_items(NpcCutsceneNextButton)
    await bot.add_cog(PlayerSetup(bot))
