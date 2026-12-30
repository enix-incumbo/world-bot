"""The private Sanctuary thread of a player and its dashboard."""
import io
import logging
import time

import discord

from core.config import load_json
from core.database import open_db
from core.locks import get_entity_lock
from core.logs import log_ignored
from core.paths import DB_FILE, PETS_FILE
from core.ui import get_uncanny_footer
from models.pet import PlayerPet
from models.player import Player
from services.down import check_player_can_act
from services.onboarding_ui import (
    build_starter_pact_details_text,
    build_starter_pact_fallback_text,
    build_starter_pact_narrator_text,
)
from services.purification import build_purification_block
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_NEUTRAL,
    NARRATOR_CARD_FILENAME,
    HybridNarratorView,
    render_narrator_card_safe,
)

logger = logging.getLogger(__name__)

# Debouncers to prevent button spam and HTTP 429 on Soul Dust upgrades (1.5s) / Dashboard sync (3.0s)
_LAST_UPGRADE_CLICK: dict[str, float] = {}
_LAST_DASHBOARD_SYNC: dict[str, float] = {}

TIER_WEIGHTS = [
    ("[TIER-SUPER]", 60.0, "Common", 0x3498DB),
    ("[TIER-MEGA]", 30.0, "Rare", 0x9B59B6),
    ("[TIER-GIGA]", 9.0, "Epic", 0xE67E22),
    ("[TIER-ULTRA]", 1.0, "Legendary", 0xF1C40F),
]

UPGRADE_META = {
    "hp": {"label": "Max HP Boost", "emoji": "❤️", "desc": "+18 Base HP per level"},
    "atk": {"label": "Attack Power (ATK)", "emoji": "⚔️", "desc": "+3 Base ATK per level"},
    "def": {"label": "Structural Armor (DEF)", "emoji": "🛡️", "desc": "+2% Damage Reduction per level"},
    "ticker": {"label": "Ticker Agility", "emoji": "⚡", "desc": "-0.10s Attack Interval per level"},
    "biomagnet": {"label": "Biomagnet", "emoji": "🧲", "desc": "+15% Run EXP gain per level"},
}


async def build_sanctuary_dashboard_embed(user_id: str, guild_id: str) -> discord.Embed:
    player = await Player.create(str(user_id))
    active_pet = await PlayerPet.get_active_pet(str(user_id))
    all_pets = await PlayerPet.get_all_user_pets(str(user_id))

    if not active_pet:
        embed = discord.Embed(
            title=f"🏛️ [PET SANCTUARY] // {getattr(player, 'nickname', 'Adventurer')}",
            description=(
                "⚠️ **No Bound Companion.**\n"
                "Run `/sanctuary` to select your elemental **Starter Pet**!"
            ),
            color=0xE67E22,
        )
        return embed

    info = active_pet.get_static_info()
    stats = active_pet.get_effective_stats()
    pet_name = info.get("name", active_pet.pet_id)
    pet_emoji = info.get("emoji", "🐾")
    pet_tier = info.get("tier", "[TIER-SUPER]")
    pet_element = info.get("element", "Neutral")
    pet_arch = info.get("archetype", "Standard")
    weapon_name = info.get("weapon_name", "Basic Strike")
    weapon_desc = info.get("weapon_desc", "")

    lvl_bonus_str = f" *(+{stats['level_bonus_pct']}% Duplicate Stat Bonus)*" if stats["level_bonus_pct"] > 0 else ""

    embed = discord.Embed(
        title=f"🏛️ [PERSONAL SANCTUARY] // {player.nickname}",
        description=(
            f"Welcome to your private dimensional sanctuary. Forge your Pets with **Soul Dust** "
            f"and launch **10-minute Survivor runs** to purify the World.\n\n"
            f"### {pet_emoji} Active Pet: **{pet_name}** `{pet_tier}`\n"
            f"> **Base Level:** `Lv. {active_pet.level}`{lvl_bonus_str}\n"
            f"> **Element:** `{pet_element}` • **Archetype:** `{pet_arch}`\n"
            f"> **Innate Technique:** **{weapon_name}** — *{weapon_desc}*\n"
            f"> 💎 **Available Soul Dust (this Pet):** `{active_pet.soul_dust:,} Soul Dust`"
        ),
        color=0x9B59B6,
    )

    upg = active_pet.upgrades
    stats_field = (
        f"❤️ **[Max HP]:** `{stats['hp']}` *(Upg Lv.{upg.get('hp', 0)} • Cost: {active_pet.get_upgrade_cost('hp')} 💎)*\n"
        f"⚔️ **[ATK]:** `{stats['atk']}` *(Upg Lv.{upg.get('atk', 0)} • Cost: {active_pet.get_upgrade_cost('atk')} 💎)*\n"
        f"🛡️ **[DEF]:** `{stats['def']}%` *(Upg Lv.{upg.get('def', 0)} • Cost: {active_pet.get_upgrade_cost('def')} 💎)*\n"
        f"⚡ **[Ticker]:** `{stats['ticker']}s` *(Upg Lv.{upg.get('ticker', 0)} • Cost: {active_pet.get_upgrade_cost('ticker')} 💎)*\n"
        f"🧲 **[Biomagnet]:** `x{stats['exp_mult']} EXP` *(Upg Lv.{upg.get('biomagnet', 0)} • Cost: {active_pet.get_upgrade_cost('biomagnet')} 💎)*"
    )
    embed.add_field(name="📊 [PET STATS & METAPROGRESSION]", value=stats_field, inline=False)

    pets_db = load_json(PETS_FILE)
    roster_lines = []
    for p in all_pets[:10]:
        p_info = pets_db.get(p.pet_id, {})
        marker = "🟢" if p.is_active else "⚪"
        roster_lines.append(
            f"{marker} {p_info.get('emoji', '🐾')} **{p_info.get('name', p.pet_id)}** `{p_info.get('tier', '[TIER-SUPER]')}` — `Lv.{p.level}` (`💎 {p.soul_dust}`)"
        )
    embed.add_field(
        name=f"🐾 [PET COLLECTION // {len(all_pets)}/{len(pets_db)} UNLOCKED]",
        value="\n".join(roster_lines) if roster_lines else "*No Pets.*",
        inline=False,
    )

    purif_box, _ = await build_purification_block(guild_id)
    embed.add_field(name="🌍 [WORLD PURIFICATION STATUS]", value=purif_box, inline=False)
    embed.set_footer(text=get_uncanny_footer(f"SANCTUARY // OWNER: {player.nickname.upper()}"))
    return embed


async def ensure_sanctuary_thread_and_dashboard(
    guild: discord.Guild,
    user: discord.abc.User,
    player: Player | None = None,
    force_new_dashboard: bool = False,
) -> tuple[discord.Thread | None, str | None]:
    """
    Ensure the permanent private thread `#sanctuary-[NICKNAME]` exists inside the World's HUB,
    is accessible only to the owner (invitable=False), and has the pinned control Dashboard.
    Returns (thread, error_msg).
    """
    if not guild:
        return None, "❌ This command is only available inside a Server (World)."

    user_id = str(user.id)
    guild_id = str(guild.id)

    if player is None:
        player = await Player.create(user_id)

    async with open_db(DB_FILE) as db:
        async with db.execute("SELECT hub_channel_id FROM worlds WHERE guild_id = ?", (guild_id,)) as cur:
            w_row = await cur.fetchone()

    if not w_row or not w_row["hub_channel_id"]:
        return None, "⚠️ This World does not have a configured `#hub` channel yet."

    hub_channel = guild.get_channel(int(w_row["hub_channel_id"]))
    if not hub_channel:
        try:
            hub_channel = await guild.fetch_channel(int(w_row["hub_channel_id"]))
        except Exception:
            hub_channel = None

    if not hub_channel:
        return None, "⚠️ Unable to locate the `#hub` channel in this Server."

    thread = None
    if getattr(player, "sanctuary_thread_id", None):
        tid = int(player.sanctuary_thread_id)
        thread = guild.get_thread(tid)
        if not thread:
            try:
                thread = await guild.fetch_channel(tid)
            except Exception:
                thread = None

    if thread:
        if getattr(thread, "archived", False):
            try:
                await thread.edit(archived=False)
            except Exception:
                log_ignored(logger, "ensure_sanctuary_thread_and_dashboard")
        try:
            await thread.add_user(user)
        except Exception:
            log_ignored(logger, "ensure_sanctuary_thread_and_dashboard")
    else:
        clean_nick = "".join(c for c in getattr(player, "nickname", "player").lower() if c.isalnum() or c in "-_") or "player"
        thread_name = f"sanctuary-{clean_nick}"[:95]
        try:
            thread = await hub_channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=10080,
            )
        except Exception:
            try:
                thread = await hub_channel.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=1440,
                )
            except Exception:
                try:
                    thread = await hub_channel.create_thread(
                        name=thread_name,
                        type=discord.ChannelType.private_thread,
                        invitable=False,
                        auto_archive_duration=60,
                    )
                except Exception as e:
                    return None, f"❌ Unable to create private Sanctuary thread in HUB: {e}"

        try:
            await thread.add_user(user)
        except Exception:
            log_ignored(logger, "ensure_sanctuary_thread_and_dashboard")

        player.sanctuary_thread_id = str(thread.id)
        player.sanctuary_message_id = None
        await player.save()

    embed = await build_sanctuary_dashboard_embed(user_id, guild_id)
    view = SanctuaryDashboardView(user_id, guild_id)

    dashboard_msg = None
    if getattr(player, "sanctuary_message_id", None) and not force_new_dashboard:
        try:
            dashboard_msg = await thread.fetch_message(int(player.sanctuary_message_id))
        except discord.NotFound:
            dashboard_msg = None
        except Exception:
            # Temporary error / HTTP 429: do NOT send a duplicate dashboard!
            return thread, None

        if dashboard_msg:
            try:
                await dashboard_msg.edit(embed=embed, view=view)
            except Exception:
                log_ignored(logger, "ensure_sanctuary_thread_and_dashboard")
            return thread, None

    if not dashboard_msg:
        try:
            dashboard_msg = await thread.send(embed=embed, view=view)
            player.sanctuary_message_id = str(dashboard_msg.id)
            await player.save()
            try:
                await dashboard_msg.pin()
            except Exception:
                log_ignored(logger, "ensure_sanctuary_thread_and_dashboard")
        except Exception as e:
            return thread, f"⚠️ Thread created, but failed to post Dashboard: {e}"

    return thread, None


# ==============================================================================
# UI VIEWS: STARTER PET SELECTION, PERSISTENT SANCTUARY DASHBOARD & SOUL FORGE
# ==============================================================================

class StarterPetSelectView(HybridNarratorView):
    """Shown right after selecting a Class in /initialize or via /sanctuary."""
    def __init__(
        self,
        user_id: str,
        guild_id: str,
        *,
        filename: str | None = NARRATOR_CARD_FILENAME,
        description: str | None = "[SANCTUARY] Starter Companion",
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
        timeout: float | None = 300.0,
    ):
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)
        pets_db = load_json(PETS_FILE)

        options = []
        for pet_id, info in pets_db.items():
            if not info.get("is_starter", False):
                continue
            b_stats = info.get("base_stats", {})
            desc = f"{info.get('element')} | HP {b_stats.get('hp')} · ATK {b_stats.get('atk')} · DEF {b_stats.get('def')} · {b_stats.get('ticker')}s"
            options.append(
                discord.SelectOption(
                    label=f"{info.get('name', pet_id)}",
                    value=pet_id,
                    description=desc[:100],
                )
            )

        self.select = discord.ui.Select(
            placeholder="Select your starter companion...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.select.callback = self.on_select_starter
        super().__init__(
            filename=filename,
            description=description,
            details_text=details_text,
            fallback_text=fallback_text,
            accent_color=accent_color,
            action_rows=[self.select],
            owner_id=self.user_id,
            timeout=timeout,
        )

    async def on_select_starter(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ This selection does not belong to you!", ephemeral=True)

        await interaction.response.defer()
        chosen_pet_id = self.select.values[0]
        pets_db = load_json(PETS_FILE)
        pet_info = pets_db.get(chosen_pet_id, {})

        async with get_entity_lock(f"player_{self.user_id}"):
            existing_pets = await PlayerPet.get_all_user_pets(self.user_id)
            if existing_pets:
                return await interaction.followup.send("⚠️ You have already chosen your Starter Pet!", ephemeral=True)

            await PlayerPet.unlock_or_duplicate(self.user_id, chosen_pet_id, make_active_if_first=True)
            player = await Player.create(self.user_id)

        self.select.disabled = True
        if callable(getattr(interaction, "edit_original_response", None)):
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                log_ignored(logger, "on_select_starter")

        thread, err_msg = await ensure_sanctuary_thread_and_dashboard(
            interaction.guild, interaction.user, player, force_new_dashboard=True
        )

        thread_mention = f"<#{thread.id}>" if thread else f"`#sanctuary-{player.nickname.lower()}`"
        pet_name = pet_info.get("name", chosen_pet_id)
        narr_text = build_starter_pact_narrator_text(player.nickname, pet_name)
        card_bytes = await render_narrator_card_safe(
            narr_text,
            highlight_terms=(player.nickname, pet_name),
        )
        done_view = HybridNarratorView(
            NARRATOR_CARD_FILENAME if card_bytes is not None else None,
            description=f"[SANCTUARY] {pet_name}",
            details_text=build_starter_pact_details_text(pet_info, thread_mention, err_msg),
            fallback_text=None if card_bytes is not None else build_starter_pact_fallback_text(
                player.nickname,
                pet_info,
                thread_mention,
                err_msg,
            ),
            accent_color=ACCENT_ALIVE,
            timeout=None,
        )
        send_kwargs: dict = {"view": done_view, "ephemeral": True}
        if card_bytes is not None:
            send_kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
        await interaction.followup.send(**send_kwargs)


class PetUpgradeView(discord.ui.View):
    """Interactive Soul Forge panel to spend Soul Dust on the active Pet."""
    def __init__(self, user_id: str, guild_id: str):
        super().__init__(timeout=180)
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)

        for idx, (stat_key, meta) in enumerate(UPGRADE_META.items()):
            btn = discord.ui.Button(
                label=f"+1 {meta['label']}",
                emoji=meta["emoji"],
                style=discord.ButtonStyle.primary if idx < 3 else discord.ButtonStyle.success,
                row=idx // 2,
            )
            btn.callback = self.make_upgrade_callback(stat_key)
            self.add_item(btn)

    def make_upgrade_callback(self, stat_key: str):
        async def callback(interaction: discord.Interaction):
            if str(interaction.user.id) != self.user_id:
                return await interaction.response.send_message("❌ Only the Sanctuary owner can upgrade their Pets!", ephemeral=True)

            now = time.time()
            last_click = _LAST_UPGRADE_CLICK.get(self.user_id, 0.0)
            if now - last_click < 1.5:
                return await interaction.response.send_message(
                    "⏳ **Slow down!** Wait `1.5 seconds` between upgrades to stabilize the Soul Forge.",
                    ephemeral=True,
                )
            _LAST_UPGRADE_CLICK[self.user_id] = now

            if not await check_player_can_act(interaction):
                return

            async with get_entity_lock(f"player_{self.user_id}"):
                active_pet = await PlayerPet.get_active_pet(self.user_id)
                if not active_pet:
                    return await interaction.response.send_message("❌ No active Pet found.", ephemeral=True)

                if stat_key == "ticker" and active_pet.get_effective_stats()["ticker"] <= 0.8:
                    return await interaction.response.send_message("⚡ Your Pet has already reached maximum physical attack speed (`0.8s`)!", ephemeral=True)

                cost = active_pet.get_upgrade_cost(stat_key)
                if active_pet.soul_dust < cost:
                    return await interaction.response.send_message(
                        f"❌ **Insufficient Soul Dust!** Requires `{cost} 💎 Soul Dust`, but this Pet holds `{active_pet.soul_dust} 💎`.",
                        ephemeral=True,
                    )

                active_pet.soul_dust -= cost
                active_pet.upgrades[stat_key] = int(active_pet.upgrades.get(stat_key, 0)) + 1
                await active_pet.save()

            meta = UPGRADE_META[stat_key]
            new_lvl = active_pet.upgrades[stat_key]
            new_stats = active_pet.get_effective_stats()

            embed_upg = discord.Embed(
                title=f"💎 [METAPROGRESSION // {active_pet.get_static_info().get('name', active_pet.pet_id)}]",
                description=(
                    f"✅ Upgraded **{meta['emoji']} {meta['label']}** to **Level {new_lvl}** *(Spent: -{cost} 💎)*!\n"
                    f"💎 **Remaining Soul Dust:** `{active_pet.soul_dust:,} Soul Dust`\n\n"
                    f"❤️ **HP:** `{new_stats['hp']}` *(Lv.{active_pet.upgrades['hp'] + 1} Cost: {active_pet.get_upgrade_cost('hp')} 💎)*\n"
                    f"⚔️ **ATK:** `{new_stats['atk']}` *(Lv.{active_pet.upgrades['atk'] + 1} Cost: {active_pet.get_upgrade_cost('atk')} 💎)*\n"
                    f"🛡️ **DEF:** `{new_stats['def']}%` *(Lv.{active_pet.upgrades['def'] + 1} Cost: {active_pet.get_upgrade_cost('def')} 💎)*\n"
                    f"⚡ **Ticker:** `{new_stats['ticker']}s` *(Lv.{active_pet.upgrades['ticker'] + 1} Cost: {active_pet.get_upgrade_cost('ticker')} 💎)*\n"
                    f"🧲 **Biomagnet:** `x{new_stats['exp_mult']}` *(Lv.{active_pet.upgrades['biomagnet'] + 1} Cost: {active_pet.get_upgrade_cost('biomagnet')} 💎)*"
                ),
                color=0x2ECC71,
            )
            await interaction.response.edit_message(embed=embed_upg, view=self)

            # Refresh pinned Sanctuary Dashboard (throttled to 3.0s to avoid HTTP 429)
            if time.time() - _LAST_DASHBOARD_SYNC.get(self.user_id, 0.0) >= 3.0:
                _LAST_DASHBOARD_SYNC[self.user_id] = time.time()
                player = await Player.create(self.user_id)
                await ensure_sanctuary_thread_and_dashboard(interaction.guild, interaction.user, player)

        return callback


class SwitchPetSelectView(discord.ui.View):
    """Switch the active Pet among the player's unlocked collection."""
    def __init__(self, user_id: str, guild_id: str, pets: list[PlayerPet]):
        super().__init__(timeout=120)
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)
        pets_db = load_json(PETS_FILE)

        options = []
        for p in pets[:25]:
            info = pets_db.get(p.pet_id, {})
            st = p.get_effective_stats()
            options.append(
                discord.SelectOption(
                    label=f"{info.get('name', p.pet_id)} (Lv.{p.level})",
                    value=p.pet_id,
                    description=f"{info.get('tier')} | HP:{st['hp']} ATK:{st['atk']} DEF:{st['def']}% | 💎 {p.soul_dust}"[:100],
                    emoji=info.get("emoji", "🐾"),
                    default=bool(p.is_active),
                )
            )

        self.select = discord.ui.Select(
            placeholder="Select the Pet to deploy as Active...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.select.callback = self.on_switch
        self.add_item(self.select)

    async def on_switch(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ You cannot swap another player's Pet!", ephemeral=True)

        chosen_id = self.select.values[0]
        async with get_entity_lock(f"player_{self.user_id}"):
            async with open_db(DB_FILE) as db:
                async with db.execute("SELECT 1 FROM active_pet_runs WHERE user_id = ?", (self.user_id,)) as cur:
                    if await cur.fetchone():
                        return await interaction.response.send_message("❌ You cannot switch Pets while a Survivor Run is active!", ephemeral=True)

                await db.execute("UPDATE player_pets SET is_active = 0 WHERE user_id = ?", (self.user_id,))
                await db.execute("UPDATE player_pets SET is_active = 1 WHERE user_id = ? AND pet_id = ?", (self.user_id, chosen_id))
                await db.commit()

        pets_db = load_json(PETS_FILE)
        p_name = pets_db.get(chosen_id, {}).get("name", chosen_id)
        await interaction.response.edit_message(content=f"✅ Deployed **{p_name}** as your Active Pet!", embed=None, view=None)

        player = await Player.create(self.user_id)
        await ensure_sanctuary_thread_and_dashboard(interaction.guild, interaction.user, player)


class StageSelectView(discord.ui.View):
    """Stage selector to start a 10-minute Survivor Run."""
    def __init__(self, user_id: str, guild_id: str, unlocked_stages: list[tuple[str, dict, int, int, bool]]):
        super().__init__(timeout=120)
        self.user_id = str(user_id)
        self.guild_id = str(guild_id)

        options = []
        for s_id, s_data, clears, req, is_unl in unlocked_stages:
            if not is_unl:
                continue
            s_num = s_data.get("stage_number", 1)
            s_name = s_data.get("name", s_id)
            options.append(
                discord.SelectOption(
                    label=f"STAGE {s_num}: {s_name}",
                    value=s_id,
                    description=f"World Purification: {clears}/{req} | {s_data.get('description', '')}"[:100],
                    emoji=s_data.get("emoji", "🌲"),
                )
            )

        self.select = discord.ui.Select(
            placeholder="⚔️ Select a Stage to challenge (10:00)...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.select.callback = self.on_stage_chosen
        self.add_item(self.select)

    async def on_stage_chosen(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id:
            return await interaction.response.send_message("❌ You cannot launch a run for another player!", ephemeral=True)

        stage_id = self.select.values[0]
        from services.survivor import start_pet_survivor_run

        await start_pet_survivor_run(interaction, self.user_id, self.guild_id, stage_id)


class SanctuaryDashboardView(discord.ui.View):
    """
    Persistent main dashboard pinned inside `#sanctuary-[NICKNAME]`.
    Registered globally once in setup() with static custom_ids; resolves owner dynamically after restart.
    """
    def __init__(self, user_id: str | None = None, guild_id: str | None = None):
        super().__init__(timeout=None)
        self.user_id = str(user_id) if user_id else None
        self.guild_id = str(guild_id) if guild_id else None

    async def _resolve_owner(self, interaction: discord.Interaction) -> tuple[str | None, str | None]:
        owner_id = self.user_id
        guild_id = self.guild_id or (str(interaction.guild_id) if interaction.guild_id else None)
        if not owner_id:
            async with open_db(DB_FILE) as db:
                async with db.execute(
                    "SELECT user_id FROM players WHERE sanctuary_thread_id = ?",
                    (str(interaction.channel_id),),
                ) as cur:
                    row = await cur.fetchone()
            if row:
                owner_id = str(row["user_id"])
        return owner_id, guild_id

    @discord.ui.button(label="⚔️ Start Run (10:00)", style=discord.ButtonStyle.danger, row=0, custom_id="sanctuary:start_run")
    async def btn_start_run(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_id, guild_id = await self._resolve_owner(interaction)
        if not owner_id or str(interaction.user.id) != owner_id:
            return await interaction.response.send_message("❌ This is another player's private Sanctuary!", ephemeral=True)
        if not await check_player_can_act(interaction):
            return

        _, stage_tuples = await build_purification_block(guild_id)
        unlocked = [t for t in stage_tuples if t[4]]
        if not unlocked:
            return await interaction.response.send_message("❌ No unlocked Stages available.", ephemeral=True)

        if len(unlocked) == 1:
            from services.survivor import start_pet_survivor_run

            await start_pet_survivor_run(interaction, owner_id, guild_id, unlocked[0][0])
        else:
            view = StageSelectView(owner_id, guild_id, unlocked)
            await interaction.response.send_message("🧭 **Select a Stage for your 10-minute Survivor Run:**", view=view, ephemeral=True)

    @discord.ui.button(label="💎 Upgrade Pet", style=discord.ButtonStyle.success, row=0, custom_id="sanctuary:upgrade_pet")
    async def btn_upgrade_pet(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_id, guild_id = await self._resolve_owner(interaction)
        if not owner_id or str(interaction.user.id) != owner_id:
            return await interaction.response.send_message("❌ This is another player's private Sanctuary!", ephemeral=True)
        if not await check_player_can_act(interaction):
            return

        active_pet = await PlayerPet.get_active_pet(owner_id)
        if not active_pet:
            return await interaction.response.send_message("❌ You do not have an active Pet!", ephemeral=True)

        stats = active_pet.get_effective_stats()
        embed = discord.Embed(
            title=f"💎 [SOUL FORGE // {active_pet.get_static_info().get('name', active_pet.pet_id)}]",
            description=(
                f"Spend **Soul Dust** earned by this Pet to permanently upgrade its base parameters.\n"
                f"💎 **Current Pet Balance:** `{active_pet.soul_dust:,} Soul Dust`\n\n"
                f"❤️ **Max HP:** `{stats['hp']}` *(Lv.{active_pet.upgrades['hp'] + 1} Cost: {active_pet.get_upgrade_cost('hp')} 💎)*\n"
                f"⚔️ **ATK:** `{stats['atk']}` *(Lv.{active_pet.upgrades['atk'] + 1} Cost: {active_pet.get_upgrade_cost('atk')} 💎)*\n"
                f"🛡️ **DEF:** `{stats['def']}%` *(Lv.{active_pet.upgrades['def'] + 1} Cost: {active_pet.get_upgrade_cost('def')} 💎)*\n"
                f"⚡ **Ticker:** `{stats['ticker']}s` *(Lv.{active_pet.upgrades['ticker'] + 1} Cost: {active_pet.get_upgrade_cost('ticker')} 💎)*\n"
                f"🧲 **Biomagnet:** `x{stats['exp_mult']}` *(Lv.{active_pet.upgrades['biomagnet'] + 1} Cost: {active_pet.get_upgrade_cost('biomagnet')} 💎)*"
            ),
            color=0x9B59B6,
        )
        await interaction.response.send_message(embed=embed, view=PetUpgradeView(owner_id, guild_id), ephemeral=True)

    @discord.ui.button(label="🐾 Switch Pet", style=discord.ButtonStyle.primary, row=0, custom_id="sanctuary:switch_pet")
    async def btn_switch_pet(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_id, guild_id = await self._resolve_owner(interaction)
        if not owner_id or str(interaction.user.id) != owner_id:
            return await interaction.response.send_message("❌ This is another player's private Sanctuary!", ephemeral=True)
        if not await check_player_can_act(interaction):
            return

        pets = await PlayerPet.get_all_user_pets(owner_id)
        if len(pets) <= 1:
            return await interaction.response.send_message(
                "ℹ️ You currently own only one Pet! Summon new companions at the `[GAMBLING_STATION]` with `/pet_gacha`.",
                ephemeral=True,
            )
        await interaction.response.send_message(
            "🐾 **Select the Pet to set as Active:**",
            view=SwitchPetSelectView(owner_id, guild_id, pets),
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=0, custom_id="sanctuary:refresh")
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_id, guild_id = await self._resolve_owner(interaction)
        if not owner_id or str(interaction.user.id) != owner_id:
            return await interaction.response.send_message("❌ This is another player's private Sanctuary!", ephemeral=True)
        embed = await build_sanctuary_dashboard_embed(owner_id, guild_id)
        await interaction.response.edit_message(embed=embed, view=SanctuaryDashboardView(owner_id, guild_id))
