"""Shared Discord Components V2 (LayoutView) infrastructure & helpers.

Follows docs/ui/STYLE_BIBLE.md and AGENTS_DESIGN.md.
Must never import from cogs/.
"""
from __future__ import annotations

import io
import logging
from collections.abc import Sequence

import discord

from core.ui_render import run_render_job
from services.npc_dialogue import DialogueBeat, render_npc_dialogue_card

logger = logging.getLogger(__name__)

# ==============================================================================
# ACCENT CONSTANTS (STYLE_BIBLE.md & core/ui.py)
# ==============================================================================

ACCENT_NEUTRAL = 0x526280  # neutral-frame (#526280)
ACCENT_BORDER = 0x2B354C   # hairline-border (#2B354C)
ACCENT_ALIVE = 0x2ECC71    # status-alive (#2ECC71)
ACCENT_DOWN = 0xE74C3C     # status-down (#E74C3C)
ACCENT_DEAD = 0x94A3B8     # status-dead (#94A3B8)
ACCENT_AMBER = 0xE67E22    # amber alert (#E67E22)
ACCENT_GOLD = 0xF5B942     # tier-4 / legendary gold (#F5B942)

NARRATOR_CARD_FILENAME = "narrator.webp"

ActionRowInput = discord.ui.ActionRow | Sequence[discord.ui.Item] | discord.ui.Item

# ==============================================================================
# FORMATTERS & INTERNAL HELPERS
# ==============================================================================


def format_duration_human(seconds: int | float) -> str:
    """Format a duration in seconds as a concise human string (e.g. 7200 -> '2h', 90 -> '1m 30s')."""
    total = max(0, int(round(float(seconds))))
    if total == 0:
        return "0s"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return " ".join(parts)


def _media_url(filename: str) -> str:
    if filename.startswith(("attachment://", "http://", "https://")):
        return filename
    return f"attachment://{filename}"


def _normalize_action_rows(action_rows: Sequence[ActionRowInput] | None) -> list[discord.ui.ActionRow]:
    if not action_rows:
        return []
    rows: list[discord.ui.ActionRow] = []
    for entry in action_rows:
        if isinstance(entry, discord.ui.ActionRow):
            rows.append(entry)
        elif isinstance(entry, discord.ui.Item):
            rows.append(discord.ui.ActionRow(entry))
        else:
            items = list(entry)
            if items:
                rows.append(discord.ui.ActionRow(*items))
    return rows


# ==============================================================================
# COMPONENTS V2 ARCHETYPES (A: SINGLE CARD, B: HYBRID NARRATOR, C: TACTICAL)
# ==============================================================================


class _OwnedLayoutView(discord.ui.LayoutView):
    def __init__(self, *, owner_id: str | int | None = None, timeout: float | None = 180.0):
        super().__init__(timeout=timeout)
        self.owner_id = str(owner_id) if owner_id is not None else None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.owner_id is not None and str(interaction.user.id) != self.owner_id:
            await interaction.response.send_message("❌ This panel does not belong to you.", ephemeral=True)
            return False
        return True


class SingleCardView(_OwnedLayoutView):
    """Archetype A: Single Pillow card (MediaGallery) + optional meta_text + fallback TextDisplay + ActionRows."""

    def __init__(
        self,
        filename: str | None = None,
        *,
        description: str | None = None,
        meta_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
        action_rows: Sequence[ActionRowInput] | None = None,
        owner_id: str | int | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(owner_id=owner_id, timeout=timeout)
        children: list[discord.ui.Item] = []
        if fallback_text is not None or not filename:
            text = fallback_text if (fallback_text and fallback_text.strip()) else "[RENDER UNAVAILABLE]"
            children.append(discord.ui.TextDisplay(text))
        else:
            media_item = (
                discord.MediaGalleryItem(_media_url(filename), description=description)
                if description
                else discord.MediaGalleryItem(_media_url(filename))
            )
            children.append(discord.ui.MediaGallery(media_item))
        if meta_text and meta_text.strip():
            children.append(discord.ui.TextDisplay(meta_text))
        children.extend(_normalize_action_rows(action_rows))
        self.container = discord.ui.Container(*children, accent_color=accent_color)
        self.add_item(self.container)


class HybridNarratorView(_OwnedLayoutView):
    """Archetype B: Narrator C2 1200x500 card + optional details_text (<t:..:R>/<@uid>/lists) + fallback + ActionRows."""

    def __init__(
        self,
        filename: str | None = NARRATOR_CARD_FILENAME,
        *,
        description: str | None = None,
        details_text: str | None = None,
        fallback_text: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
        action_rows: Sequence[ActionRowInput] | None = None,
        owner_id: str | int | None = None,
        timeout: float | None = 180.0,
    ):
        super().__init__(owner_id=owner_id, timeout=timeout)
        children: list[discord.ui.Item] = []
        if fallback_text is not None or not filename:
            text = fallback_text if (fallback_text and fallback_text.strip()) else "[NARRATOR]"
            children.append(discord.ui.TextDisplay(text))
        else:
            media_item = (
                discord.MediaGalleryItem(_media_url(filename), description=description)
                if description
                else discord.MediaGalleryItem(_media_url(filename))
            )
            children.append(discord.ui.MediaGallery(media_item))
        if details_text and details_text.strip():
            children.append(discord.ui.Separator())
            children.append(discord.ui.TextDisplay(details_text))
        children.extend(_normalize_action_rows(action_rows))
        self.container = discord.ui.Container(*children, accent_color=accent_color)
        self.add_item(self.container)


class TacticalPanelView(_OwnedLayoutView):
    """Archetype C: Zero-Pillow live Container V2 for high-frequency or text-first tactical panels."""

    def __init__(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        sections: Sequence[str | discord.ui.Item] | None = None,
        thumbnail_url: str | None = None,
        footer: str | None = None,
        accent_color: int = ACCENT_NEUTRAL,
        action_rows: Sequence[ActionRowInput] | None = None,
        owner_id: str | int | None = None,
        timeout: float | None = 180.0,
        separators: bool = True,
    ):
        super().__init__(owner_id=owner_id, timeout=timeout)
        children: list[discord.ui.Item] = []
        used_thumb = False

        if title and title.strip():
            title_md = title if title.lstrip().startswith("#") else f"## {title}"
            if thumbnail_url:
                children.append(
                    discord.ui.Section(
                        discord.ui.TextDisplay(title_md),
                        accessory=discord.ui.Thumbnail(thumbnail_url),
                    )
                )
                used_thumb = True
            else:
                children.append(discord.ui.TextDisplay(title_md))

        if body and body.strip():
            if children and separators:
                children.append(discord.ui.Separator())
            if thumbnail_url and not used_thumb:
                children.append(
                    discord.ui.Section(
                        discord.ui.TextDisplay(body),
                        accessory=discord.ui.Thumbnail(thumbnail_url),
                    )
                )
                used_thumb = True
            else:
                children.append(discord.ui.TextDisplay(body))

        if sections:
            for sec in sections:
                if isinstance(sec, discord.ui.Item):
                    children.append(sec)
                else:
                    sec_str = str(sec)
                    if sec_str.strip():
                        if children and separators and not isinstance(children[-1], discord.ui.Separator):
                            children.append(discord.ui.Separator())
                        children.append(discord.ui.TextDisplay(sec_str))

        if footer and footer.strip():
            if children and separators and not isinstance(children[-1], discord.ui.Separator):
                children.append(discord.ui.Separator())
            footer_md = footer if footer.lstrip().startswith("-#") else f"-# {footer}"
            children.append(discord.ui.TextDisplay(footer_md))

        children.extend(_normalize_action_rows(action_rows))
        if not children:
            children.append(discord.ui.TextDisplay("[EMPTY]"))

        self.container = discord.ui.Container(*children, accent_color=accent_color)
        self.add_item(self.container)


# ==============================================================================
# SAFE NARRATOR RENDER & V2 EDIT-OR-REPLACE RECOVERY
# ==============================================================================


async def render_narrator_card_safe(
    text: str,
    *,
    highlight_terms: Sequence[str] = (),
    has_next: bool = False,
    max_seconds: float = 8.0,
) -> bytes | None:
    """Render a Narrator C2 1200x500 WebP card off the event loop, isolating try/except strictly to run_render_job."""
    terms = tuple(str(t) for t in highlight_terms if t)
    beat = DialogueBeat(
        speaker="",
        text=str(text or ""),
        portrait=None,
        highlight_terms=terms,
    )
    try:
        return await run_render_job(render_npc_dialogue_card, beat, bool(has_next), max_seconds=max_seconds)
    except Exception:
        logger.exception("Error rendering Narrator C2 card")
        return None


async def v2_edit_or_replace(
    message: discord.Message | None,
    view: discord.ui.LayoutView,
    *,
    channel: discord.abc.Messageable | None = None,
    file_bytes: bytes | None = None,
    filename: str = "card.webp",
    delete_legacy_on_replace: bool = False,
    pin_on_replace: bool = False,
    clear_attachments_when_no_file: bool = True,
) -> discord.Message | None:
    """Edit a Components V2 message in place or replace it on HTTPException (e.g. legacy V1 Embed -> V2).

    Never passes content=, embed=, or embeds= alongside a LayoutView, and allocates a fresh
    io.BytesIO(file_bytes) for every upload attempt so HTTP retries never send an exhausted stream.
    """
    if not isinstance(view, discord.ui.LayoutView):
        raise TypeError("v2_edit_or_replace requires a discord.ui.LayoutView")

    if message is not None:
        edit_kwargs: dict = {"view": view}
        if file_bytes is not None:
            edit_kwargs["attachments"] = [discord.File(io.BytesIO(file_bytes), filename=filename)]
        elif clear_attachments_when_no_file:
            edit_kwargs["attachments"] = []
        try:
            edited = await message.edit(**edit_kwargs)
            return edited if edited is not None else message
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) not in (400, 404):
                raise
            logger.warning(
                "V2 in-place edit failed (HTTP %s); falling back to replacement message",
                getattr(exc, "status", "?"),
            )

    target_channel = channel if channel is not None else getattr(message, "channel", None)
    if target_channel is None:
        return None

    send_kwargs: dict = {"view": view}
    if file_bytes is not None:
        send_kwargs["file"] = discord.File(io.BytesIO(file_bytes), filename=filename)

    sent = await target_channel.send(**send_kwargs)

    if pin_on_replace and sent is not None:
        try:
            await sent.pin()
        except discord.HTTPException as exc:
            logger.warning("Failed to pin replacement V2 message (HTTP %s)", getattr(exc, "status", "?"))

    if delete_legacy_on_replace and message is not None:
        try:
            await message.delete()
        except discord.HTTPException as exc:
            logger.warning("Failed to delete legacy message on V2 replace (HTTP %s)", getattr(exc, "status", "?"))

    return sent
