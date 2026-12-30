import asyncio
import io
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from core.config import load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, NPCS_FILE
from core.telemetry import record_telemetry_event
from core.ui import normalize_zone_name
from core.ui_render import run_render_job
from models.player import Player
from services.down import check_player_can_act
from services.npc_dialogue import (
    DIALOGUE_FILENAME,
    DialogueBeat,
    NpcDialogueBoxView,
    NpcInteractStepView,
    build_dialogue_fallback_embed,
    build_npc_reply_beats,
    edit_or_send_dialogue,
    render_npc_dialogue_card,
    resolve_npc_expression,
)

logger = logging.getLogger(__name__)


def filter_dialogue_options(guild: discord.Guild | None, raw_options: list) -> list:
    """Filter dialogue options based on which zone channels are currently unlocked in the Guild."""
    if not guild:
        return list(raw_options)
    existing_zone_names = {normalize_zone_name(ch.name) for ch in guild.text_channels}
    filtered = []
    for opt in raw_options:
        req_chan = opt.get("required_channel")
        if req_chan:
            if normalize_zone_name(req_chan) in existing_zone_names:
                filtered.append(opt)
        else:
            filtered.append(opt)
    return filtered


async def handle_aria_attack_incident(
    interaction: discord.Interaction,
    guild_id: str,
    attacker_id: str,
    attacker_nick: str,
    npc_name: str,
):
    """
    Triggered the instant a player clicks '[ATTACK] HER.' on [GUIDE]:
    1) Blacklists the attacker and sets worlds.aria_attacked_state = 1.
    2) Immediately closes and deletes ALL active private /interact threads for [GUIDE] in the World.
    3) Sends a comical public panic scene in #hub where Aria hides behind 2 random players
       and publicly calls out the attacker.
    """
    guild = interaction.guild
    now = time.time()

    async with get_entity_lock(f"npc_attack_{guild_id}_{npc_name}"):
        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT 1 FROM npc_blacklist WHERE guild_id = ? AND npc_name = ? AND user_id = ?",
                (guild_id, npc_name, attacker_id),
            ) as cur_bl:
                if await cur_bl.fetchone():
                    already_blacklisted = True
                    open_threads = []
                    w_row = None
                else:
                    already_blacklisted = False
                    await db.execute(
                        "INSERT OR REPLACE INTO npc_blacklist (guild_id, npc_name, user_id, timestamp) VALUES (?, ?, ?, ?)",
                        (guild_id, npc_name, attacker_id, now),
                    )
                    await db.execute(
                        "UPDATE worlds SET aria_attacked_state = 1 WHERE guild_id = ?",
                        (guild_id,),
                    )
                    async with db.execute(
                        "SELECT thread_id FROM npc_threads WHERE guild_id = ? AND npc_name = ?",
                        (guild_id, npc_name),
                    ) as cur_t:
                        open_threads = await cur_t.fetchall()
                    await db.execute(
                        "DELETE FROM npc_threads WHERE guild_id = ? AND npc_name = ?",
                        (guild_id, npc_name),
                    )
                    async with db.execute(
                        "SELECT hub_channel_id FROM worlds WHERE guild_id = ?",
                        (guild_id,),
                    ) as cur_w:
                        w_row = await cur_w.fetchone()
                    await db.commit()

    if already_blacklisted:
        return

    # Delete ALL active private threads for [GUIDE]
    if guild:
        deleted_ids: set[str] = set()
        for r in open_threads:
            tid_str = str(r["thread_id"] or "")
            if not tid_str or tid_str in deleted_ids:
                continue
            deleted_ids.add(tid_str)
            try:
                th = guild.get_thread(int(tid_str)) or await guild.fetch_channel(int(tid_str))
                if th:
                    await th.delete()
            except Exception:
                log_ignored(logger, "handle_aria_attack_incident")

        if isinstance(interaction.channel, discord.Thread) and str(interaction.channel.id) not in deleted_ids:
            try:
                await interaction.channel.delete()
            except Exception:
                log_ignored(logger, "handle_aria_attack_incident")

    # Broadcast the public escape & accusation in #hub using the unified NPC dialogue box
    if guild and w_row and w_row["hub_channel_id"]:
        hub_channel = guild.get_channel(int(w_row["hub_channel_id"]))
        if hub_channel:
            panic_beat = DialogueBeat(
                speaker="ARIA",
                text=(
                    f"H-HELP!! SOMEBODY STOP THEM!! {attacker_nick} literally tried to [ATTACK] me in cold blood!! "
                    "I'm not opening my private line until someone normal calms me down!!"
                ),
                portrait="aria_panic",
            )
            try:
                card_bytes = await run_render_job(render_npc_dialogue_card, panic_beat, False, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering Aria panic card for guild %s", guild_id)
                card_bytes = None
            try:
                if card_bytes is not None:
                    file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
                    await hub_channel.send(file=file, view=NpcDialogueBoxView(speaker="ARIA"))
                else:
                    await hub_channel.send(view=NpcDialogueBoxView(speaker="ARIA", fallback_beat=panic_beat))
            except Exception:
                log_ignored(logger, "handle_aria_attack_incident")


class NpcDialogueSelect(discord.ui.Select):
    def __init__(self, guild_id: str, user_id: str, npc_name: str, current_state: str, options_data: list, nickname: str):
        self.guild_id = str(guild_id)
        self.user_id = str(user_id)
        self.npc_name = npc_name
        self.current_state = current_state
        self.options_data = options_data
        self._consumed = False

        select_options = []
        for opt in options_data:
            formatted_label = opt["label"].replace("{nickname}", nickname)
            select_options.append(
                discord.SelectOption(
                    label=formatted_label[:100],
                    value=opt["value"],
                    description=opt.get("description", "")[:100],
                )
            )

        super().__init__(
            placeholder="Select your response...",
            min_values=1,
            max_values=1,
            options=select_options,
            custom_id=f"npc_sel:{self.guild_id}:{self.user_id}:{self.npc_name}"[:100],
        )

    async def callback(self, interaction: discord.Interaction):
        selected_value = self.values[0]
        chosen_option = next((opt for opt in self.options_data if opt["value"] == selected_value), None)

        if not chosen_option:
            return await interaction.response.send_message("❌ Invalid option.", ephemeral=True)

        player = await Player.create(str(interaction.user.id))
        if not await check_player_can_act(interaction, player):
            return

        async with get_entity_lock(f"npc_interact_{self.guild_id}_{self.user_id}_{self.npc_name}"):
            if self._consumed:
                duplicate = True
            else:
                self._consumed = True
                duplicate = False
        if duplicate:
            return await interaction.response.defer()

        await interaction.response.defer()
        nickname = getattr(player, "nickname", "Player")
        next_state = chosen_option.get("next_state", "start")

        npcs_db = load_json(NPCS_FILE)
        npc_data = npcs_db.get(self.npc_name, {})
        real_name = npc_data.get("real_name", self.npc_name)

        # CASE 1: Player clicked '[ATTACK] HER.' -> Close ALL private threads and trigger public #hub scene
        if next_state == "ATTACK_TRIGGER" or selected_value == "opt_attack":
            attack_beat = DialogueBeat(
                speaker=real_name.upper(),
                text="E-EEEEK!! SOMEBODY HELP ME!!",
                portrait=resolve_npc_expression(self.npc_name, option=chosen_option),
            )
            try:
                card_bytes = await run_render_job(render_npc_dialogue_card, attack_beat, False, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering attack dialogue beat for %s", self.npc_name)
                card_bytes = None
            await edit_or_send_dialogue(
                interaction,
                card_bytes,
                NpcDialogueBoxView(
                    speaker=attack_beat.speaker,
                    fallback_beat=None if card_bytes is not None else attack_beat,
                ),
                build_dialogue_fallback_embed(attack_beat),
            )
            await handle_aria_attack_incident(interaction, self.guild_id, self.user_id, nickname, self.npc_name)
            record_telemetry_event(
                "NPC_INTERACTION",
                self.user_id,
                {"npc_name": self.npc_name, "action": "ATTACK_NPC", "option": selected_value},
                guild_id=self.guild_id,
            )
            return

        # Clear aria_attacked_state once resolved by a non-attacker player
        if self.current_state == "post_attack_resolution":
            async with open_db(DB_FILE) as db:
                await db.execute("UPDATE worlds SET aria_attacked_state = 0 WHERE guild_id = ?", (self.guild_id,))
                await db.commit()

        beats = build_npc_reply_beats(self.npc_name, real_name, chosen_option, nickname)

        # CASE 2: Conversation ends and deletes the private thread
        if next_state == "DELETE_THREAD":
            record_telemetry_event(
                "NPC_INTERACTION",
                self.user_id,
                {"npc_name": self.npc_name, "action": "CLOSE_DIALOGUE", "option": selected_value},
                guild_id=self.guild_id,
            )
            async def _finish_and_close(inter: discord.Interaction, final_beat: DialogueBeat) -> None:
                try:
                    c_bytes = await run_render_job(render_npc_dialogue_card, final_beat, False, max_seconds=8.0)
                except Exception:
                    logger.exception("Error rendering final close beat for %s", self.npc_name)
                    c_bytes = None
                await edit_or_send_dialogue(
                    inter,
                    c_bytes,
                    NpcDialogueBoxView(
                        speaker=final_beat.speaker or real_name.upper(),
                        fallback_beat=None if c_bytes is not None else final_beat,
                    ),
                    build_dialogue_fallback_embed(final_beat),
                )
                async with open_db(DB_FILE) as db:
                    await db.execute(
                        "DELETE FROM npc_threads WHERE guild_id = ? AND user_id = ? AND npc_name = ?",
                        (self.guild_id, self.user_id, self.npc_name),
                    )
                    await db.commit()
                await asyncio.sleep(5)
                try:
                    await inter.channel.delete()
                except Exception:
                    log_ignored(logger, "callback")

            if len(beats) > 1:
                try:
                    first_bytes = await run_render_job(render_npc_dialogue_card, beats[0], True, max_seconds=8.0)
                except Exception:
                    logger.exception("Error rendering close dialogue beat 0 for %s", self.npc_name)
                    first_bytes = None
                step_view = NpcInteractStepView(
                    self.user_id,
                    beats,
                    0,
                    _finish_and_close,
                    fallback_beat=None if first_bytes is not None else beats[0],
                )
                await edit_or_send_dialogue(interaction, first_bytes, step_view, build_dialogue_fallback_embed(beats[0]))
            else:
                await _finish_and_close(interaction, beats[0])
            return

        # CASE 3: Standard in-place multi-beat update, ending with the next dropdown inside the same box
        async with open_db(DB_FILE) as db:
            await db.execute(
                "UPDATE npc_threads SET dialogue_state = ? WHERE guild_id = ? AND user_id = ? AND npc_name = ?",
                (next_state, self.guild_id, self.user_id, self.npc_name),
            )
            await db.commit()

        record_telemetry_event(
            "NPC_INTERACTION",
            self.user_id,
            {
                "npc_name": self.npc_name,
                "action": "DIALOGUE_CHOICE",
                "from_state": self.current_state,
                "to_state": next_state,
                "option": selected_value,
            },
            guild_id=self.guild_id,
        )

        raw_next_options = npc_data.get("dialogue_nodes", {}).get(next_state, [])
        if not raw_next_options:
            next_state = "start"
            raw_next_options = npc_data.get("dialogue_nodes", {}).get("start", [])

        next_options = filter_dialogue_options(interaction.guild, raw_next_options)

        async def _show_final_with_choices(inter: discord.Interaction, final_beat: DialogueBeat) -> None:
            try:
                c_bytes = await run_render_job(render_npc_dialogue_card, final_beat, False, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering final choice beat for %s", self.npc_name)
                c_bytes = None
            new_view = NpcInteractionView(
                self.guild_id,
                self.user_id,
                self.npc_name,
                next_state,
                next_options,
                nickname,
                speaker=final_beat.speaker or real_name.upper(),
                fallback_beat=None if c_bytes is not None else final_beat,
            )
            if inter.client is not None and hasattr(inter.client, "add_view"):
                inter.client.add_view(new_view)
            await edit_or_send_dialogue(inter, c_bytes, new_view, build_dialogue_fallback_embed(final_beat))

        if len(beats) > 1:
            try:
                first_bytes = await run_render_job(render_npc_dialogue_card, beats[0], True, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering reply beat 0 for %s", self.npc_name)
                first_bytes = None
            step_view = NpcInteractStepView(
                self.user_id,
                beats,
                0,
                _show_final_with_choices,
                fallback_beat=None if first_bytes is not None else beats[0],
            )
            await edit_or_send_dialogue(interaction, first_bytes, step_view, build_dialogue_fallback_embed(beats[0]))
        else:
            await _show_final_with_choices(interaction, beats[0])


class NpcInteractionView(NpcDialogueBoxView):
    """Components V2 LayoutView wrapping the NPC dialogue box card + persistent response dropdown."""

    def __init__(
        self,
        guild_id: str,
        user_id: str,
        npc_name: str,
        current_state: str,
        options_data: list,
        nickname: str,
        speaker: str = "NPC",
        fallback_beat: DialogueBeat | None = None,
    ):
        select = NpcDialogueSelect(guild_id, user_id, npc_name, current_state, options_data, nickname)
        super().__init__(
            speaker=speaker,
            select_item=select,
            owner_id=user_id,
            timeout=None,
            fallback_beat=fallback_beat,
        )


class NpcSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-register persistent NPC dialogue views for all open private NPC threads."""
        npcs_db = load_json(NPCS_FILE)
        try:
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT guild_id, user_id, npc_name, dialogue_state FROM npc_threads") as cur:
                    rows = await cur.fetchall()
            for row in rows:
                g_id = str(row["guild_id"])
                u_id = str(row["user_id"])
                npc_name = row["npc_name"]
                d_state = row["dialogue_state"] or "start"
                npc_data = npcs_db.get(npc_name)
                if not npc_data:
                    continue
                raw_opts = npc_data.get("dialogue_nodes", {}).get(d_state) or npc_data.get("dialogue_nodes", {}).get("start", [])
                if not raw_opts:
                    continue
                guild = self.bot.get_guild(int(g_id))
                opts = filter_dialogue_options(guild, raw_opts)
                player = await Player.create(u_id)
                nick = getattr(player, "nickname", "Player")
                speaker = str(npc_data.get("real_name", npc_name)).upper()
                self.bot.add_view(NpcInteractionView(g_id, u_id, npc_name, d_state, opts, nick, speaker=speaker))
        except Exception:
            log_ignored(logger, "on_ready")

    @app_commands.command(name="interact", description="Interact with an unlocked NPC in a private thread")
    @app_commands.describe(npc="The NPC you want to interact with")
    async def interact_slash(self, interaction: discord.Interaction, npc: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return await interaction.response.send_message("❌ You are not registered!", ephemeral=True)

        guild_id = str(interaction.guild_id)
        user_id = str(interaction.user.id)

        async with open_db(DB_FILE) as db:
            async with db.execute(
                "SELECT npc_name FROM unlocked_npcs WHERE guild_id = ? AND npc_name = ?",
                (guild_id, npc),
            ) as cursor:
                if not await cursor.fetchone():
                    return await interaction.response.send_message(f"❌ **{npc}** has not been unlocked yet.", ephemeral=True)

            # Check if this player is blacklisted by the NPC
            async with db.execute(
                "SELECT 1 FROM npc_blacklist WHERE guild_id = ? AND npc_name = ? AND user_id = ?",
                (guild_id, npc, user_id),
            ) as cur_bl:
                if await cur_bl.fetchone():
                    await interaction.response.defer(ephemeral=True)
                    refusal_beat = DialogueBeat(
                        speaker="ARIA",
                        text="Ewww, it's YOU! Did you seriously think I'd open a private line with the psycho who tried to [ATTACK] me?! Talk to the hand, brute! Bleh!!",
                        portrait="aria_smug",
                    )
                    try:
                        card_bytes = await run_render_job(render_npc_dialogue_card, refusal_beat, False, max_seconds=8.0)
                    except Exception:
                        logger.exception("Error rendering blacklist refusal card for %s", npc)
                        card_bytes = None
                    if card_bytes is not None:
                        file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
                        await interaction.followup.send(
                            view=NpcDialogueBoxView(speaker="ARIA"),
                            file=file,
                            ephemeral=True,
                        )
                    else:
                        await interaction.followup.send(
                            view=NpcDialogueBoxView(speaker="ARIA", fallback_beat=refusal_beat),
                            ephemeral=True,
                        )
                    record_telemetry_event(
                        "NPC_INTERACTION",
                        user_id,
                        {"npc_name": npc, "action": "BLACKLIST_BLOCKED"},
                        guild_id=guild_id,
                    )
                    return

            async with db.execute(
                "SELECT hub_channel_id, aria_attacked_state FROM worlds WHERE guild_id = ?",
                (guild_id,),
            ) as cur_w:
                w_row = await cur_w.fetchone()
                hub_channel_id = w_row["hub_channel_id"] if w_row else None
                aria_attacked = int(w_row["aria_attacked_state"] or 0) if w_row else 0

            async with db.execute(
                "SELECT thread_id, dialogue_state FROM npc_threads WHERE guild_id = ? AND user_id = ? AND npc_name = ?",
                (guild_id, user_id, npc),
            ) as cursor:
                thread_row = await cursor.fetchone()

        npcs_db = load_json(NPCS_FILE)
        npc_data = npcs_db.get(npc)
        if not npc_data:
            return await interaction.response.send_message(f"❌ No data found for **{npc}**.", ephemeral=True)

        dialogue_state = "post_attack_resolution" if (npc == "[GUIDE]" and aria_attacked == 1) else "start"
        existing_thread = None
        if thread_row:
            thread_id = int(thread_row["thread_id"])
            if not (npc == "[GUIDE]" and aria_attacked == 1):
                dialogue_state = thread_row["dialogue_state"] or "start"
            existing_thread = interaction.guild.get_thread(thread_id)
            if not existing_thread:
                try:
                    fetched = await interaction.guild.fetch_channel(thread_id)
                    if isinstance(fetched, discord.Thread):
                        existing_thread = fetched
                except Exception:
                    existing_thread = None

        raw_options_data = npc_data.get("dialogue_nodes", {}).get(dialogue_state, [])
        if not raw_options_data:
            dialogue_state = "start"
            raw_options_data = npc_data.get("dialogue_nodes", {}).get("start", [])

        options_data = filter_dialogue_options(interaction.guild, raw_options_data)
        real_name = str(npc_data.get("real_name", npc))
        speaker = real_name.upper()
        portrait = resolve_npc_expression(npc, state=dialogue_state)
        if dialogue_state == "post_attack_resolution":
            intro_text = "H-hey! You're not with that maniac who tried to [ATTACK] me... right? Please tell me you're normal!"
        elif npc == "[GUIDE]":
            intro_text = f"A-ahem! I'm {real_name}, your {npc}. Select what you want to talk about below!"
        else:
            intro_text = str(npc_data.get("description", "An entity stands before you."))
        intro_beat = DialogueBeat(speaker=speaker, text=intro_text, portrait=portrait)

        view = NpcInteractionView(guild_id, user_id, npc, dialogue_state, options_data, player.nickname, speaker=speaker)
        if self.bot is not None and hasattr(self.bot, "add_view"):
            self.bot.add_view(view)

        if existing_thread and not existing_thread.archived:
            if interaction.channel_id != existing_thread.id:
                # Re-bind the latest bot prompt inside the thread in case the bot restarted
                try:
                    async for msg in existing_thread.history(limit=10):
                        if msg.author.id == self.bot.user.id and (msg.embeds or msg.attachments):
                            await msg.edit(view=view)
                            break
                except Exception:
                    log_ignored(logger, "interact_slash")
                return await interaction.response.send_message(
                    f"🔒 You already have an active private dialogue with **{npc}**!\n👉 Continue here: <#{existing_thread.id}>",
                    ephemeral=True,
                )
            else:
                await interaction.response.defer()
                try:
                    card_bytes = await run_render_job(render_npc_dialogue_card, intro_beat, False, max_seconds=8.0)
                except Exception:
                    logger.exception("Error rendering /interact intro card for %s", npc)
                    card_bytes = None
                if card_bytes is not None:
                    file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
                    await interaction.followup.send(view=view, file=file)
                else:
                    fallback_view = NpcInteractionView(
                        guild_id,
                        user_id,
                        npc,
                        dialogue_state,
                        options_data,
                        player.nickname,
                        speaker=speaker,
                        fallback_beat=intro_beat,
                    )
                    await interaction.followup.send(view=fallback_view)
                record_telemetry_event(
                    "NPC_INTERACTION",
                    user_id,
                    {"npc_name": npc, "action": "OPEN_DIALOGUE", "state": dialogue_state},
                    guild_id=guild_id,
                )
                return

        # Resolve parent text channel: always nest private NPC threads under #hub (never crash inside a Thread)
        parent_channel = None
        if hub_channel_id and interaction.guild:
            parent_channel = interaction.guild.get_channel(int(hub_channel_id))
            if not parent_channel:
                try:
                    parent_channel = await interaction.guild.fetch_channel(int(hub_channel_id))
                except Exception:
                    parent_channel = None

        if not isinstance(parent_channel, discord.TextChannel):
            if isinstance(interaction.channel, discord.TextChannel):
                parent_channel = interaction.channel
            else:
                return await interaction.response.send_message(
                    "❌ **INVALID CHANNEL:** You cannot open a new NPC interaction from inside another Thread! Return to `#hub`.",
                    ephemeral=True,
                )

        try:
            thread_name = f"🔒 {npc} - {player.nickname}"[:95]
            thread = await parent_channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=60,
            )
            await thread.add_user(interaction.user)
        except Exception as e:
            return await interaction.response.send_message(f"❌ Failed to create thread: {e}", ephemeral=True)

        async with open_db(DB_FILE) as db:
            await db.execute(
                "INSERT OR REPLACE INTO npc_threads (guild_id, user_id, npc_name, thread_id, dialogue_state) VALUES (?, ?, ?, ?, ?)",
                (guild_id, user_id, npc, str(thread.id), dialogue_state),
            )
            await db.commit()

        record_telemetry_event(
            "NPC_INTERACTION",
            user_id,
            {"npc_name": npc, "action": "OPEN_DIALOGUE", "state": dialogue_state},
            guild_id=guild_id,
        )

        await interaction.response.send_message(
            f"🔒 Private dialogue channel established with **{npc}**!\n👉 Head over to <#{thread.id}> to continue.",
            ephemeral=True,
        )

        try:
            card_bytes = await run_render_job(render_npc_dialogue_card, intro_beat, False, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering /interact thread intro card for %s", npc)
            card_bytes = None
        if card_bytes is not None:
            file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
            await thread.send(file=file, view=view)
        else:
            fallback_view = NpcInteractionView(
                guild_id,
                user_id,
                npc,
                dialogue_state,
                options_data,
                player.nickname,
                speaker=speaker,
                fallback_beat=intro_beat,
            )
            await thread.send(view=fallback_view)

    @interact_slash.autocomplete("npc")
    async def interact_autocomplete(self, interaction: discord.Interaction, current: str):
        player = await Player.create(str(interaction.user.id))
        if not getattr(player, "is_registered", False):
            return []

        guild_id = str(interaction.guild_id)
        async with open_db(DB_FILE) as db:
            async with db.execute("SELECT npc_name FROM unlocked_npcs WHERE guild_id = ?", (guild_id,)) as cursor:
                rows = await cursor.fetchall()

        unlocked_list = [r["npc_name"] for r in rows]
        return [
            app_commands.Choice(name=f"💬 {npc}", value=npc)
            for npc in unlocked_list
            if current.lower() in npc.lower()
        ][:25]


async def setup(bot: commands.Bot):
    await bot.add_cog(NpcSystem(bot))
