"""Shared Hybrid Narrator C2 UI builders & views for /explore, Dungeon Crawler, and /expedition.

Design reference: docs/ui/ADVENTURE_C2_SPEC.md & docs/ui/STYLE_BIBLE.md (Section 0).
Layering invariant: imports only stdlib, discord, core.*, services.npc_dialogue.clean_dialogue_text,
and services.ui_v2. Never imports cogs.*, functools, or gameplay services.
"""
from __future__ import annotations

import io
import logging
import re
from collections.abc import Sequence

import discord

from core.config import get_config
from core.ui import render_bar
from services.npc_dialogue import clean_dialogue_text
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_DEAD,
    ACCENT_DOWN,
    ACCENT_GOLD,
    ACCENT_NEUTRAL,
    NARRATOR_CARD_FILENAME,
    ActionRowInput,
    HybridNarratorView,
    TacticalPanelView,
    _media_url,
    _normalize_action_rows,
    _OwnedLayoutView,
    format_duration_human,
    render_narrator_card_safe,
    v2_edit_or_replace,
)

logger = logging.getLogger(__name__)

_UNSET = object()

# ==============================================================================
# CONSTANTS
# ==============================================================================

NARRATOR_MAX_CHARS = 180

ACCENT_DUNGEON_SAFE = ACCENT_NEUTRAL
ACCENT_DUNGEON_COMBAT = ACCENT_DOWN
ACCENT_DUNGEON_MINIBOSS = 0xA855F7
ACCENT_DUNGEON_CHEST = ACCENT_GOLD
ACCENT_DUNGEON_EXIT = ACCENT_ALIVE
ACCENT_EXPEDITION_ACTIVE = 0xA855F7

_DISCORD_TIMESTAMP_RE = re.compile(r"<t:\d+(?::[a-zA-Z])?>")
_DISCORD_MENTION_RE = re.compile(r"<[@#&]!?\d+>")
_EVERYONE_HERE_RE = re.compile(r"@(?:everyone|here)\b")
_SENTENCE_END_RE = re.compile(r"[.!?]")
_BLOCKQUOTE_RE = re.compile(r"(?m)^\s*>+\s*")
_STAGE_PREFIX_RE = re.compile(r"^(?:FINAL\s+STAGE|STAGE\s+\d+)\s*(?://|—|-)\s*", re.IGNORECASE)

# ==============================================================================
# SANITIZER & DYNAMIC CONFIG HELPERS
# ==============================================================================


def sanitize_narrator_text(raw: str, *, max_chars: int = NARRATOR_MAX_CHARS) -> str:
    """Return 1-3 clean narrative lines <= max_chars with timestamps, mentions, markdown and emojis stripped."""
    text = str(raw or "")
    text = _DISCORD_TIMESTAMP_RE.sub("", text)
    text = _DISCORD_MENTION_RE.sub("", text)
    text = _EVERYONE_HERE_RE.sub("", text)
    text = _BLOCKQUOTE_RE.sub("", text)
    text = text.replace("`", "").replace("//", "—")
    cleaned = clean_dialogue_text(text)
    if not cleaned:
        return "Silence lingers beyond the perimeter."

    limit = max(1, int(max_chars))
    if len(cleaned) <= limit:
        return cleaned

    head = cleaned[:limit]
    last_end = -1
    for match in _SENTENCE_END_RE.finditer(head):
        last_end = match.end()
    if last_end >= min(60, limit):
        return head[:last_end].strip()

    if limit <= 3:
        return head.strip()
    cut_limit = limit - 3
    truncated = cleaned[:cut_limit]
    space_idx = truncated.rfind(" ")
    if space_idx >= cut_limit // 2:
        truncated = truncated[:space_idx]
    return truncated.rstrip(" ,;:-—") + "..."


def get_explore_config_summary(cfg: dict | None = None) -> tuple[str, int, int]:
    """Return (duration_human, day_dungeon_pct, night_dungeon_pct) read dynamically from config."""
    active_cfg = cfg if cfg is not None else get_config()
    dur_text = format_duration_human(active_cfg.get("explore_duration_sec", 7200))
    day_pct = int(round(float(active_cfg.get("explore_dungeon_chance_day", 0.30)) * 100))
    night_pct = int(round(float(active_cfg.get("explore_dungeon_chance_night", 0.50)) * 100))
    return dur_text, day_pct, night_pct


def get_expedition_duration_text(cfg: dict | None = None) -> str:
    """Return the formatted expedition duration read dynamically from config."""
    active_cfg = cfg if cfg is not None else get_config()
    return format_duration_human(active_cfg.get("expedition_duration_sec", 21600))


async def render_adventure_narrator_card(
    raw_text: str,
    *,
    highlight_terms: Sequence[str] = (),
    max_seconds: float = 8.0,
) -> bytes | None:
    """Render a sanitized Narrator C2 1200x500 WebP card off the event loop."""
    narrative = sanitize_narrator_text(raw_text, max_chars=NARRATOR_MAX_CHARS)
    return await render_narrator_card_safe(
        narrative,
        highlight_terms=highlight_terms,
        has_next=False,
        max_seconds=max_seconds,
    )


def _clean_stage_title(raw_title: str, stage_number: int) -> str:
    cleaned = str(raw_title or f"Stage {stage_number}").replace(" // ", " — ").strip()
    stripped = _STAGE_PREFIX_RE.sub("", cleaned).strip()
    return stripped or cleaned


# ==============================================================================
# BASE INTERACTIVE HYBRID NARRATOR VIEW & SEND/EDIT HELPERS
# ==============================================================================


class AdventureActionView(HybridNarratorView):
    """Interactive HybridNarratorView exposing action buttons on .children for compatibility.

    Overrides walk_children() and has_components_v2() to read self._children directly so
    ViewStore.add_view, is_dispatchable(), content_length(), and V2 serialization all see
    the full Container -> ... -> Button tree.

    When both filename and fallback_text are None (e.g. persistent views re-registered at
    startup), omits any placeholder [NARRATOR] TextDisplay and leading Separator.
    """

    def __init__(
        self,
        filename: str | None = None,
        *,
        description: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
        action_rows: Sequence[ActionRowInput] | None = None,
        owner_id: str | int | None = None,
        timeout: float | None = None,
    ):
        self._action_buttons: list[discord.ui.Button] = []
        self._media_gallery: discord.ui.MediaGallery | None = None
        self._media_separator: discord.ui.Separator | None = None
        self._fallback_display: discord.ui.TextDisplay | None = None

        _OwnedLayoutView.__init__(self, owner_id=owner_id, timeout=timeout)

        children: list[discord.ui.Item] = []
        if fallback_text is not None and fallback_text.strip():
            self._fallback_display = discord.ui.TextDisplay(fallback_text)
            self._media_separator = discord.ui.Separator()
            children.append(self._fallback_display)
            children.append(self._media_separator)
        elif filename:
            media_item = (
                discord.MediaGalleryItem(_media_url(filename), description=description)
                if description
                else discord.MediaGalleryItem(_media_url(filename))
            )
            self._media_gallery = discord.ui.MediaGallery(media_item)
            self._media_separator = discord.ui.Separator()
            children.append(self._media_gallery)
            children.append(self._media_separator)

        safe_details = details_text if (details_text and details_text.strip()) else "[READY]"
        self._details_display = discord.ui.TextDisplay(safe_details)
        children.append(self._details_display)
        children.extend(_normalize_action_rows(action_rows))

        self.container = discord.ui.Container(*children, accent_color=accent_color)
        self.add_item(self.container)
        self._action_buttons = [item for item in self.walk_children() if isinstance(item, discord.ui.Button)]

    @property
    def children(self) -> list[discord.ui.Item]:
        return list(self._action_buttons)

    def walk_children(self):
        for child in self._children:
            yield child
            if child._has_children():
                yield from child.walk_children()

    def has_components_v2(self) -> bool:
        return any(c._is_v2() for c in self._children)

    def strip_media_gallery(self) -> None:
        """Remove attachment-backed MediaGallery and its separator before attachment-less V2 send."""
        if self._media_gallery is not None:
            self.container.remove_item(self._media_gallery)
            self._media_gallery = None
            if self._media_separator is not None:
                self.container.remove_item(self._media_separator)
                self._media_separator = None

    def update_details(
        self,
        details_text: str,
        *,
        accent_color: int | None = None,
        disable_buttons: bool = False,
        fallback_text: str | None = None,
    ) -> None:
        self._details_display.content = details_text
        if fallback_text is not None and self._fallback_display is not None:
            self._fallback_display.content = fallback_text
        if accent_color is not None:
            self.container.accent_color = accent_color
        if disable_buttons:
            for btn in self._action_buttons:
                btn.disabled = True


async def send_hybrid_narrator_message(
    channel,
    view: HybridNarratorView,
    card_bytes: bytes | None,
    *,
    allowed_mentions: discord.AllowedMentions | None = None,
):
    """Send a Components V2 HybridNarratorView without content= or embed=."""
    kwargs: dict = {"view": view}
    if card_bytes is not None:
        kwargs["file"] = discord.File(io.BytesIO(card_bytes), filename=NARRATOR_CARD_FILENAME)
    if allowed_mentions is not None:
        kwargs["allowed_mentions"] = allowed_mentions
    return await channel.send(**kwargs)


async def edit_adventure_interaction(
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
) -> None:
    """Edit an interactive V2 message via edit_message, recovering on legacy V1 HTTP 400/404."""
    try:
        await interaction.response.edit_message(view=view)
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) not in (400, 404):
            raise
        logger.warning(
            "Adventure V2 edit_message failed (HTTP %s); falling back to replacement message",
            getattr(exc, "status", "?"),
        )
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            pass
        if isinstance(view, AdventureActionView):
            view.strip_media_gallery()
        await v2_edit_or_replace(
            getattr(interaction, "message", None),
            view,
            channel=getattr(interaction, "channel", None),
            delete_legacy_on_replace=True,
        )


async def edit_adventure_message_safe(
    message: discord.Message | None,
    view: discord.ui.LayoutView,
    *,
    channel: discord.abc.Messageable | None = None,
) -> discord.Message | None:
    """Edit an interactive V2 message after defer(), recovering cleanly on legacy V1 HTTP 400/404."""
    if message is not None:
        try:
            edited = await message.edit(view=view)
            return edited if edited is not None else message
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) not in (400, 404):
                raise
            logger.warning(
                "Adventure V2 message.edit failed (HTTP %s); falling back to replacement message",
                getattr(exc, "status", "?"),
            )
    if isinstance(view, AdventureActionView):
        view.strip_media_gallery()
    return await v2_edit_or_replace(
        message,
        view,
        channel=channel,
        delete_legacy_on_replace=True,
    )


# ==============================================================================
# /explore LOBBY & THREAD COPY BUILDERS
# ==============================================================================


def build_explore_solo_copy(zone_name: str, cfg: dict | None = None) -> tuple[str, str, str]:
    zone_up = str(zone_name).upper()
    dur_text, day_pct, night_pct = get_explore_config_summary(cfg)
    narrator_text = sanitize_narrator_text(
        f"You prepare to cross the safe perimeter of {zone_up} alone. Uncharted paths wait beneath the surface."
    )
    details_text = (
        f"## [EXPLORATION] {zone_up}\n"
        f"Mode: **[SOLO]** • Duration: `{dur_text}`\n"
        f"Day (06:00–21:59 CET): `{day_pct}%` [DUNGEON] chance\n"
        f"Night (22:00–05:59 CET): `{night_pct}%` [DUNGEON] chance\n"
        "-# Joining a [PARTY] lets you brave Dungeon encounters together."
    )
    fallback_text = f"**[EXPLORATION] {zone_up}**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


def build_explore_party_copy(
    zone_name: str,
    leader_name: str,
    joined_names: Sequence[str],
    *,
    pings: str = "",
    cfg: dict | None = None,
) -> tuple[str, str, str]:
    zone_up = str(zone_name).upper()
    dur_text, day_pct, night_pct = get_explore_config_summary(cfg)
    narrator_text = sanitize_narrator_text(
        f"{leader_name} gathers a party at the edge of {zone_up}. Only those who answer the call enter the rift."
    )
    names_list = list(joined_names)
    roster_lines = "\n".join(f"- {name}" for name in names_list) if names_list else "- None"
    ping_line = f"{pings}\n" if pings else ""
    details_text = (
        f"## [EXPLORATION] {zone_up}\n"
        f"{ping_line}"
        f"Host: **{leader_name}** • Duration: `{dur_text}`\n"
        f"Day (06:00–21:59 CET): `{day_pct}%` [DUNGEON] chance\n"
        f"Night (22:00–05:59 CET): `{night_pct}%` [DUNGEON] chance\n"
        f"**Ready Members ({len(names_list)}):**\n{roster_lines}\n"
        "-# Only members who press [JOIN] will enter the exploration."
    )
    fallback_text = f"**[EXPLORATION] {zone_up}**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


def build_explore_started_details(
    zone_name: str,
    *,
    mode: str,
    explorer_count: int = 1,
    burned: bool = False,
    cfg: dict | None = None,
) -> str:
    zone_up = str(zone_name).upper()
    dur_text, _, _ = get_explore_config_summary(cfg)
    if mode.upper() == "PARTY":
        body = f"The [PARTY] entered **{zone_up}** with **{explorer_count}** explorers. Private thread created (`{dur_text}`)."
    else:
        body = f"You ventured into **{zone_up}** solo. Private thread created (`{dur_text}`)."
    if burned:
        body += "\n*Burning...*"
    return f"## [EXPLORATION LAUNCHED] {zone_up}\n{body}"


def build_explore_cancelled_details(zone_name: str, *, is_party: bool = False) -> str:
    zone_up = str(zone_name).upper()
    who = "Party exploration was cancelled by the host." if is_party else "Exploration cancelled. Rest up before trying again."
    return f"## [EXPLORATION CANCELLED] {zone_up}\n{who}"


async def build_explore_thread_active_v2(
    zone_name: str,
    players: Sequence[str],
    end_ts: int,
    *,
    cfg: dict | None = None,
) -> tuple[HybridNarratorView, bytes | None]:
    zone_up = str(zone_name).upper()
    dur_text, _, _ = get_explore_config_summary(cfg)
    narrator_text = sanitize_narrator_text(
        f"The squad moves beyond the safe perimeter of {zone_up}. Dungeons or trail findings will emerge along the route."
    )
    card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(zone_up,))
    pings = " ".join(f"<@{uid}>" for uid in players)
    details_text = (
        f"## [EXPLORATION ACTIVE] {zone_up}\n"
        f"{pings}\n"
        f"Duration: `{dur_text}`\n"
        f"Hard Cutoff: <t:{int(end_ts)}:R> (<t:{int(end_ts)}:T>)\n"
        "-# When time expires, this thread closes immediately."
    )
    fallback_text = f"**[EXPLORATION ACTIVE] {zone_up}**\n*{narrator_text}*"
    view = HybridNarratorView(
        NARRATOR_CARD_FILENAME if card_bytes is not None else None,
        description=f"[EXPLORATION ACTIVE] {zone_up}",
        details_text=details_text,
        fallback_text=None if card_bytes is not None else fallback_text,
        accent_color=ACCENT_NEUTRAL,
        timeout=None,
    )
    return view, card_bytes


def build_dungeon_discovery_copy(
    zone_name: str,
    players: Sequence[str],
    cet_hour: int,
    is_night: bool,
    dungeon_chance: float,
    expire_ts: float,
) -> tuple[str, str, str]:
    zone_up = str(zone_name).upper()
    pct = int(round(float(dungeon_chance) * 100))
    window_label = "Night" if is_night else "Day"
    narrator_text = sanitize_narrator_text(
        f"Beneath the wilds of {zone_up}, an ancient stone gate breaks through the soil. The dark threshold waits."
    )
    pings = " ".join(f"<@{uid}>" for uid in players)
    details_text = (
        "## [DISCOVERY] [DUNGEON]\n"
        f"{pings}\n"
        f"Detected Time: `{cet_hour:02d}:00 CET` ({window_label} `{pct}%`)\n"
        f"Thread Collapse: <t:{int(expire_ts)}:R>"
    )
    fallback_text = f"**[DISCOVERY] [DUNGEON]**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


async def build_explore_trail_loot_v2(
    zone_name: str,
    players: Sequence[str],
    cet_hour: int,
    is_night: bool,
    dungeon_chance: float,
    expire_ts: float,
    bonus_lines: Sequence[str],
) -> tuple[HybridNarratorView, bytes | None]:
    zone_up = str(zone_name).upper()
    pct = int(round(float(dungeon_chance) * 100))
    window_label = "Night" if is_night else "Day"
    narrator_text = sanitize_narrator_text(
        f"You scouted {zone_up} thoroughly, but no subterranean entrance revealed itself along the trail."
    )
    card_bytes = await render_adventure_narrator_card(narrator_text, highlight_terms=(zone_up,))
    pings = " ".join(f"<@{uid}>" for uid in players)
    loot_block = "\n".join(bonus_lines) if bonus_lines else "- None"
    details_text = (
        "## [EXPLORATION COMPLETE] NO [DUNGEON] FOUND\n"
        f"{pings}\n"
        f"Detected Time: `{cet_hour:02d}:00 CET` ({window_label} `{pct}%`)\n"
        f"**Trail Findings:**\n{loot_block}\n"
        f"-# This thread closes automatically <t:{int(expire_ts)}:R>."
    )
    fallback_text = f"**[EXPLORATION COMPLETE]**\n*{narrator_text}*"
    view = HybridNarratorView(
        NARRATOR_CARD_FILENAME if card_bytes is not None else None,
        description=f"[EXPLORATION COMPLETE] {zone_up}",
        details_text=details_text,
        fallback_text=None if card_bytes is not None else fallback_text,
        accent_color=ACCENT_GOLD,
        timeout=None,
    )
    return view, card_bytes


# ==============================================================================
# DUNGEON CRAWLER COPY BUILDERS
# ==============================================================================


def build_dungeon_entered_details(nickname: str, expire_ts: float) -> str:
    return (
        "## [DUNGEON ENTERED]\n"
        f"**{nickname}** forced the entrance open. The group descends into the dark depths.\n"
        f"Thread Collapse: <t:{int(expire_ts)}:R>"
    )


def build_dungeon_bypassed_details(nickname: str, expire_ts: float) -> str:
    return (
        "## [DUNGEON BYPASSED]\n"
        f"**{nickname}** left the ancient gate sealed and remained on the surface trail.\n"
        f"-# This thread closes automatically <t:{int(expire_ts)}:R>."
    )


def build_dungeon_room_copy(
    dungeon_type: str,
    floor: int,
    room_data: dict,
    depth: int,
    *,
    reward_lines: Sequence[str] | None = None,
    is_dead_end: bool = False,
) -> tuple[str, str, str, int]:
    room_name = str(room_data.get("room_name", "Chamber"))
    room_type = str(room_data.get("room_type", "safe")).lower()
    narrator_text = sanitize_narrator_text(room_data.get("description", "Nothing stands out in the gloom."))
    depth_bar = render_bar(depth, 8, 8)
    accent_map = {
        "safe": ACCENT_DUNGEON_SAFE,
        "combat": ACCENT_DUNGEON_COMBAT,
        "mini-boss": ACCENT_DUNGEON_MINIBOSS,
        "chest": ACCENT_DUNGEON_CHEST,
        "exit": ACCENT_DUNGEON_EXIT,
    }
    accent = accent_map.get(room_type, ACCENT_DUNGEON_SAFE)
    lines = [
        f"## [DUNGEON] FLOOR {int(floor)} — {room_name}",
        f"`{depth_bar}` Depth `#{int(depth)}` • Type `[{room_type.upper()}]` • Biome `{str(dungeon_type).upper()}`",
    ]
    if room_type == "exit":
        if reward_lines:
            lines.append("**Dungeon Clear Reward:**\n" + "\n".join(reward_lines))
        lines.append("-# The passage behind you collapses in 15s.")
    elif is_dead_end:
        lines.append("-# Dead end. Path terminated.")
    details_text = "\n".join(lines)
    fallback_text = f"**[DUNGEON] {room_name}**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text, accent


def build_dungeon_wip_v2(room_key: str) -> TacticalPanelView:
    return TacticalPanelView(
        title="[END OF TRAIL]",
        body=f"You reached `{room_key}`, where the map abruptly ends.\n*This route has not been charted in `dungeons.json` yet.*",
        accent_color=ACCENT_DEAD,
        timeout=None,
    )


def build_dungeon_room_cleared_copy(room_name: str) -> tuple[str, str, str]:
    narrator_text = sanitize_narrator_text(
        f"The threat in {room_name} has been neutralized. The onward passages are now unsealed."
    )
    details_text = f"## [ROOM CLEARED] {room_name}\nSelect your next route."
    fallback_text = f"**[ROOM CLEARED] {room_name}**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


def build_dungeon_chest_loot_copy(report_lines: Sequence[str]) -> tuple[str, str, str]:
    narrator_text = sanitize_narrator_text(
        "The lock yields and the coffer creaks open, revealing relics left undisturbed for centuries."
    )
    loot_block = "\n".join(report_lines) if report_lines else "- No survivors left to claim the treasure."
    details_text = f"## [CHEST UNLOCKED]\n{loot_block}"
    fallback_text = f"**[CHEST UNLOCKED]**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


# ==============================================================================
# /expedition COPY BUILDERS
# ==============================================================================


def build_expedition_recruit_copy(
    initiator_nick: str,
    forest_channel_id: str | int,
    deadline: float,
    roster: str,
    participant_count: int,
    *,
    cfg: dict | None = None,
    include_everyone: bool = True,
) -> tuple[str, str, str]:
    dur_text = get_expedition_duration_text(cfg)
    narrator_text = sanitize_narrator_text(
        f"{initiator_nick} calls a Mass Expedition into FOREST. Rally your party or enlist solo before departure."
    )
    mention_line = "@everyone **WORLD CALL TO ARMS**\n" if include_everyone else ""
    details_text = (
        "## [GLOBAL EXPEDITION CALL] MARCH INTO THE UNKNOWN\n"
        f"{mention_line}"
        f"Initiator: **{initiator_nick}**\n"
        f"Duration: `{dur_text}` (staged in <#{forest_channel_id}>)\n"
        "Objective: If at least **1 explorer** survives to the final stage in `forest`, **`cave`** unlocks permanently.\n"
        f"Automatic Departure: <t:{int(deadline)}:R>\n"
        f"**Current Roster ({int(participant_count)}):**\n{roster[:1024]}"
    )
    fallback_text = f"**[GLOBAL EXPEDITION CALL]**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text


def build_expedition_departed_details(participant_count: int, roster: str) -> str:
    return (
        "## [EXPEDITION DEPARTED]\n"
        f"The contingent ({int(participant_count)}) has marched into `forest`.\n"
        f"**Roster:**\n{roster[:1024]}"
    )


async def build_expedition_intro_v2(
    expedition_name: str,
    intro_narrative: str,
    end_ts: int,
    stage_count: int,
    participant_count: int,
    roster: str,
    pings: str,
) -> tuple[HybridNarratorView, bytes | None]:
    narrator_text = sanitize_narrator_text(intro_narrative)
    card_bytes = await render_adventure_narrator_card(
        narrator_text,
        highlight_terms=("FOREST", "CAVE", expedition_name),
    )
    details_text = (
        f"## [MASS EXPEDITION ACTIVE] {expedition_name}\n"
        f"{pings}\n"
        f"Expedition Ends: <t:{int(end_ts)}:R> (<t:{int(end_ts)}:T>)\n"
        f"Victory Condition: At least **1 player** `[ALIVE]` after Stage `{int(stage_count)}` unlocks `cave`.\n"
        f"**Initial Force ({int(participant_count)}):**\n{roster[:1024]}"
    )
    fallback_text = f"**[MASS EXPEDITION ACTIVE] {expedition_name}**\n*{narrator_text}*"
    view = HybridNarratorView(
        NARRATOR_CARD_FILENAME if card_bytes is not None else None,
        description=f"[MASS EXPEDITION ACTIVE] {expedition_name}",
        details_text=details_text,
        fallback_text=None if card_bytes is not None else fallback_text,
        accent_color=ACCENT_EXPEDITION_ACTIVE,
        timeout=None,
    )
    return view, card_bytes


def build_expedition_stage_copy(
    stage_number: int,
    total_stages: int,
    stage: dict,
    stage_end: float,
    roster: str,
    pings: str,
) -> tuple[str, str, str, int]:
    is_disaster = str(stage.get("type", "")).lower() == "disaster"
    stage_title = _clean_stage_title(stage.get("title", f"Stage {stage_number}"), stage_number)
    narrator_text = sanitize_narrator_text(stage.get("description", ""))
    accent = ACCENT_AMBER if is_disaster else ACCENT_DOWN
    details_text = (
        f"## [STAGE {int(stage_number)}/{int(total_stages)}] {stage_title}\n"
        f"{pings}\n"
        f"Stage Resolution: <t:{int(stage_end)}:R>\n"
        f"**Contingent Status:**\n{roster[:1024]}"
    )
    fallback_text = f"**[STAGE {int(stage_number)}/{int(total_stages)}] {stage_title}**\n*{narrator_text}*"
    return narrator_text, details_text, fallback_text, accent


async def build_expedition_finish_v2(
    survivors: Sequence[str],
    *,
    cave_channel_id: str | int | None = None,
    pings: str = "",
    card_bytes: bytes | None | object = _UNSET,
) -> tuple[HybridNarratorView, bytes | None]:
    has_survivors = bool(survivors)
    ping_line = f"{pings}\n" if pings else ""
    if has_survivors:
        narrator_text = sanitize_narrator_text(
            "Against every assault and disaster, the survivors breached the forest border. The path into CAVE stands open."
        )
        cave_ref = f"<#{cave_channel_id}>" if cave_channel_id is not None else "`#cave`"
        cave_note = (
            ""
            if cave_channel_id is not None
            else "Channel could not be created: an Administrator must add a text channel named `cave`.\n"
        )
        survivor_str = ", ".join(f"**{name}**" for name in survivors)
        details_text = (
            "## [NEW ZONE UNLOCKED] CAVE DISCOVERED\n"
            f"{ping_line}"
            f"Survivors: {survivor_str}\n"
            f"Opened Path: {cave_ref}\n"
            f"{cave_note}"
            "-# Channel `forest` returns to normal wild zone activity."
        )
        fallback_text = f"**[NEW ZONE UNLOCKED] CAVE DISCOVERED**\n*{narrator_text}*"
        accent = ACCENT_ALIVE
        desc = "[NEW ZONE UNLOCKED] CAVE DISCOVERED"
    else:
        narrator_text = sanitize_narrator_text(
            "Not a single member remained standing at the end of the march. The path to CAVE remains shrouded in darkness."
        )
        details_text = (
            "## [EXPEDITION FAILED] CONTINGENT ANNIHILATED\n"
            f"{ping_line}"
            "No survivors reached the final border.\n"
            "-# Channel `forest` returns to normal wild zone activity."
        )
        fallback_text = f"**[EXPEDITION FAILED] CONTINGENT ANNIHILATED**\n*{narrator_text}*"
        accent = ACCENT_DEAD
        desc = "[EXPEDITION FAILED] CONTINGENT ANNIHILATED"

    rendered: bytes | None = (
        await render_adventure_narrator_card(narrator_text, highlight_terms=("CAVE", "FOREST"))
        if card_bytes is _UNSET
        else card_bytes  # type: ignore[assignment]
    )
    view = HybridNarratorView(
        NARRATOR_CARD_FILENAME if rendered is not None else None,
        description=desc,
        details_text=details_text,
        fallback_text=None if rendered is not None else fallback_text,
        accent_color=accent,
        timeout=None,
    )
    return view, rendered


def build_expedition_closed_stage_view(label: str) -> TacticalPanelView:
    return TacticalPanelView(
        title="[STAGE CLOSED]",
        body=label,
        accent_color=ACCENT_DEAD,
        timeout=None,
    )
