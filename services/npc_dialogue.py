"""Reusable Undertale/Deltarune-inspired NPC Dialogue Box renderer & Components V2 views.

Design reference: docs/ui/NPC_DIALOGUE_SPEC.md (v1.0) & docs/ui/STYLE_BIBLE.md (v0.6).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache

import discord
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from core.config import load_json
from core.locks import get_entity_lock
from core.paths import BOSSES_FILE, ENEMIES_FILE, ITEMS_FILE, NPC_ASSETS_DIR, NPCS_FILE, PETS_FILE, UI_FRAMES_DIR
from core.ui_render import (
    COL_MUTED,
    COL_VOID,
    load_narrator_italic_font,
    load_pixel_font,
    load_thumb_rgba,
    run_render_job,
)
from models.player import Player
from services.down import check_player_can_act

logger = logging.getLogger(__name__)

# ==============================================================================
# LAYOUT CONSTANTS & TOKENS (NPC_DIALOGUE_SPEC.md v1.0)
# ==============================================================================

DIALOGUE_W, DIALOGUE_H = 1200, 500
DIALOGUE_FILENAME = "dialogue.webp"
_PORTRAIT_SIZE = 220
_PORTRAIT_POS = (42, 38)
_L_POLY = [(36, 32), (268, 32), (268, 262), (1164, 262), (1164, 468), (36, 468)]
_INNER_POLY = [(39, 35), (265, 35), (265, 265), (1161, 265), (1161, 465), (39, 465)]
_OUTER_CORNERS = ((36, 32), (268, 32), (1164, 262), (1164, 468), (36, 468))
_NARRATOR_RECT = (36, 142, 1164, 358)

COL_BG_BLACK = (5, 7, 11, 255)          # #05070B pure deep black
COL_FRAME_OUTER = (82, 98, 128, 255)    # #526280 neutral steel-slate
COL_FRAME_INNER = (31, 39, 57, 255)     # #1F2739 subtle inner bevel
COL_SEAM = (36, 46, 66, 255)            # #242E42 subtle seam under portrait
COL_TEXT = (238, 242, 255, 255)         # #EEF2FF crisp white
COL_TEXT_TAG = (216, 228, 248, 255)     # #D8E4F8 subtle cool white for [TAGS]
COL_TEXT_NARRATOR = (196, 208, 227, 255)  # #C4D0E3 soft cool silver-white for narrator prose

_DIALOGUE_ACCENT = 0x526280
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_PROPER_ZONE_TERMS = ("Sanctuary", "Forest", "Cave", "Hub", "Heart", "Essence")

_ARIA_OPTION_PORTRAITS = {
    "opt_attack": "aria_panic",
    "opt_demand": "aria_panic",
    "demand_1": "aria_panic",
    "ask_forest": "aria_panic",
    "res_calm": "aria_smug",
    "res_stern": "aria_smug",
    "opt_ignore": "aria_sad",
    "demand_2": "aria_sad",
    "ignore_1": "aria_sad",
}


# ==============================================================================
# DATA MODEL & TEXT HELPERS
# ==============================================================================


@dataclass(frozen=True, slots=True)
class DialogueBeat:
    """Single screen inside an NPC dialogue or Narrator box."""

    speaker: str
    text: str
    portrait: str | None = None
    highlight_terms: tuple[str, ...] = ()

    @property
    def is_narrator(self) -> bool:
        return not self.speaker.strip()


def clean_dialogue_text(raw: str) -> str:
    """Strip markdown markers, outer quotes, and non-BMP emojis unsupported by VT323."""
    if not raw:
        return ""
    cleaned = raw.replace("**", "").replace("*", "").replace("\ufe0f", "")
    cleaned = "".join(ch for ch in cleaned if ord(ch) <= 0xFFFF)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) >= 2 and cleaned[0] in ('"', "\u201c") and cleaned[-1] in ('"', "\u201d"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def split_dialogue_beats(
    speaker: str,
    raw_text: str,
    *,
    portrait: str | None = None,
    max_chars: int = 165,
    highlight_terms: tuple[str, ...] = (),
) -> list[DialogueBeat]:
    """Split a paragraph at sentence boundaries into readable 2-3 line beats."""
    cleaned = clean_dialogue_text(raw_text)
    if not cleaned:
        return []

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    if not sentences:
        return []

    chunks: list[str] = []
    cur = ""
    for sent in sentences:
        candidate = f"{cur} {sent}".strip() if cur else sent
        if cur and len(candidate) > max_chars:
            chunks.append(cur)
            cur = sent
        else:
            cur = candidate
    if cur:
        chunks.append(cur)

    return [
        DialogueBeat(speaker=speaker, text=chunk, portrait=portrait, highlight_terms=highlight_terms)
        for chunk in chunks
    ]


def resolve_dialogue_backdrop_path(name: str = "npc_dialogue_backdrop") -> str | None:
    if not name:
        return None
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(UI_FRAMES_DIR, f"{name}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


def resolve_npc_portrait_path(portrait_key: str | None) -> str | None:
    if not portrait_key:
        return None
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        candidate = os.path.join(NPC_ASSETS_DIR, f"{portrait_key}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


def resolve_npc_expression(
    npc_name: str,
    option: dict | None = None,
    state: str | None = None,
) -> str | None:
    """Resolve the portrait key for an NPC reply option or dialogue state."""
    if option:
        explicit = option.get("portrait")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()

    if npc_name == "[GUIDE]":
        if option:
            return _ARIA_OPTION_PORTRAITS.get(str(option.get("value", "")), "aria_neutral")
        if state == "post_attack_resolution":
            return "aria_panic"
        return "aria_neutral"

    return None


def build_npc_reply_beats(
    npc_name: str,
    real_name: str,
    option: dict,
    nickname: str,
) -> list[DialogueBeat]:
    """Build ordered forward-only beats from an NPC JSON option (narrative then spoken line)."""
    portrait = resolve_npc_expression(npc_name, option=option)
    narrative = str(option.get("response_narrative", "") or "").replace("{nickname}", nickname)
    dialogue = str(option.get("response_dialogue", "") or "").replace("{nickname}", nickname)

    beats: list[DialogueBeat] = []
    extra = (nickname,) if nickname else ()
    # Narrative beats use the dedicated Narrator C2 box (no portrait, nickname snaps upright)
    beats.extend(split_dialogue_beats("", narrative, portrait=None, highlight_terms=extra))
    beats.extend(split_dialogue_beats(real_name.upper(), dialogue, portrait=portrait))

    if not beats:
        return [DialogueBeat(speaker=real_name.upper(), text="...", portrait=portrait)]
    return beats


@lru_cache(maxsize=1)
def _catalog_upright_terms() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Collect read-only entity names from game catalogs for automatic Narrator highlighting."""
    ci_terms: set[str] = set()
    cs_terms: set[str] = set(_PROPER_ZONE_TERMS)

    for info in load_json(NPCS_FILE).values():
        name = str(info.get("real_name", "")).strip()
        if name:
            ci_terms.add(name)

    for info in load_json(PETS_FILE).values():
        name = str(info.get("name", "")).strip()
        if name:
            ci_terms.add(name)

    for catalog_path in (ENEMIES_FILE, BOSSES_FILE):
        for key, info in load_json(catalog_path).items():
            raw_name = str(info.get("name", key)).strip()
            raw_name = re.sub(r"^\[[^\]]+\]\s*", "", raw_name).strip()
            if raw_name:
                ci_terms.add(raw_name)

    for key in load_json(ITEMS_FILE):
        clean_item = key.strip("[]").replace("_", " ").strip()
        if not clean_item:
            continue
        title = clean_item.title()
        if " " in title:
            ci_terms.add(title)
        else:
            cs_terms.add(title)

    return (
        tuple(sorted(ci_terms, key=len, reverse=True)),
        tuple(sorted(cs_terms, key=len, reverse=True)),
    )


def _build_narrator_pattern(extra_terms: tuple[str, ...]) -> re.Pattern[str]:
    ci_base, cs_base = _catalog_upright_terms()
    ci_all = sorted({*ci_base, *(t.strip() for t in extra_terms if t and t.strip())}, key=len, reverse=True)

    parts = [
        r"\[[^\]]+\]",
        r"(?<!\w)/[a-zA-Z][a-zA-Z0-9_]*",
        r"\b\d+(?:\.\d+)?(?:\s*(?:%|HP|EXP|ATK|DEF|PWR|DMG|LVL)\b|%)",
    ]
    if ci_all:
        ci_alt = "|".join(re.escape(t) for t in ci_all)
        parts.append(rf"(?i:(?<!\w)(?:{ci_alt})(?!\w))")
    if cs_base:
        cs_alt = "|".join(re.escape(t) for t in cs_base)
        parts.append(rf"\b(?:{cs_alt})\b")
    return re.compile("|".join(parts))


def tokenize_narrator_runs(text: str, extra_terms: tuple[str, ...] = ()) -> list[tuple[str, bool]]:
    """Split narrator text into (chunk, is_upright) runs.

    Backtick-wrapped substrings always render upright (`VT323`); outside backticks,
    [TAGS], /commands, system values, NPC/Pet/Enemy/Boss/Item names, and extra_terms
    (e.g. player nickname) snap to upright `VT323`, while all prose stays italic.
    """
    if not text:
        return []
    pattern = _build_narrator_pattern(extra_terms)
    runs: list[tuple[str, bool]] = []

    def _emit(chunk: str, is_up: bool) -> None:
        if not chunk:
            return
        if runs and runs[-1][1] == is_up:
            runs[-1] = (runs[-1][0] + chunk, is_up)
        else:
            runs.append((chunk, is_up))

    pos = 0
    for code_match in _INLINE_CODE_RE.finditer(text):
        prose = text[pos:code_match.start()]
        if prose:
            last = 0
            for m in pattern.finditer(prose):
                _emit(prose[last:m.start()], False)
                _emit(m.group(0), True)
                last = m.end()
            _emit(prose[last:], False)
        _emit(code_match.group(1), True)
        pos = code_match.end()

    tail = text[pos:]
    if tail:
        last = 0
        for m in pattern.finditer(tail):
            _emit(tail[last:m.start()], False)
            _emit(m.group(0), True)
            last = m.end()
        _emit(tail[last:], False)

    return runs


# ==============================================================================
# PRE-BAKED PILLOW RENDERER (1200x500 WEBP, VT323 BASELINE-ALIGNED)
# ==============================================================================


@lru_cache(maxsize=2)
def _get_dialogue_base_plate(backdrop_path: str | None) -> Image.Image:
    """Pre-bake the static 1200x500 RGBA L-box plate (~2.4 MB cached)."""
    canvas: Image.Image | None = None
    if backdrop_path and os.path.isfile(backdrop_path):
        try:
            with Image.open(backdrop_path) as bg:
                canvas = ImageOps.fit(
                    bg.convert("RGBA"),
                    (DIALOGUE_W, DIALOGUE_H),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
        except OSError:
            logger.warning("Unable to load dialogue backdrop at %s", backdrop_path)
    if canvas is None:
        canvas = Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), COL_VOID)

    canvas.alpha_composite(Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), (0, 0, 0, 38)))

    shadow = Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon([(x, y + 6) for x, y in _L_POLY], fill=(0, 0, 0, 175))
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(radius=12)))

    d = ImageDraw.Draw(canvas)
    d.polygon(_L_POLY, fill=COL_BG_BLACK)
    d.line(_INNER_POLY + [_INNER_POLY[0]], fill=COL_FRAME_INNER, width=2)
    d.line([(42, 262), (262, 262)], fill=COL_SEAM, width=2)
    d.polygon(_L_POLY, outline=COL_FRAME_OUTER, width=3)
    for cx, cy in _OUTER_CORNERS:
        d.rectangle([cx - 1, cy - 1, cx + 1, cy + 1], fill=COL_FRAME_OUTER)
    return canvas


@lru_cache(maxsize=2)
def _get_unknown_portrait_sprite() -> Image.Image:
    """Cached neutral geometric [???] emblem for unknown/hidden NPCs."""
    plate = Image.new("RGBA", (_PORTRAIT_SIZE, _PORTRAIT_SIZE), COL_BG_BLACK)
    d = ImageDraw.Draw(plate)
    t = 12
    col_t = (56, 70, 96, 255)
    for x0, y0, dx, dy in (
        (16, 16, t, t),
        (_PORTRAIT_SIZE - 17, 16, -t, t),
        (16, _PORTRAIT_SIZE - 17, t, -t),
        (_PORTRAIT_SIZE - 17, _PORTRAIT_SIZE - 17, -t, -t),
    ):
        d.line([(x0, y0), (x0 + dx, y0)], fill=col_t, width=2)
        d.line([(x0, y0), (x0, y0 + dy)], fill=col_t, width=2)

    cx, cy = _PORTRAIT_SIZE // 2, _PORTRAIT_SIZE // 2
    r = 62
    d.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], outline=(45, 57, 80, 255), width=2)
    d.text((cx, cy - 2), "[???]", font=load_pixel_font(48), fill=COL_MUTED, anchor="mm")
    return plate


def _draw_pixel_arrow(draw: ImageDraw.ImageDraw, cx: int, cy: int, color=COL_TEXT, px_size: int = 3) -> None:
    pattern = ("1000", "1100", "1110", "1111", "1110", "1100", "1000")
    x0 = cx - (len(pattern[0]) * px_size) // 2
    y0 = cy - (len(pattern) * px_size) // 2
    for r, row in enumerate(pattern):
        for c, ch in enumerate(row):
            if ch == "1":
                rx0, ry0 = x0 + c * px_size, y0 + r * px_size
                draw.rectangle([rx0, ry0, rx0 + px_size - 1, ry0 + px_size - 1], fill=color)


def _wrap_tokens(draw: ImageDraw.ImageDraw, speaker: str, body: str, max_width: int, font):
    tokens: list[tuple[str, tuple[int, int, int, int]]] = []
    if speaker:
        tokens.append((f"{speaker}: ", COL_TEXT))
    for word in body.split(" "):
        if not word:
            continue
        is_tag = word.startswith("[") and ("]" in word)
        tokens.append((word, COL_TEXT_TAG if is_tag else COL_TEXT))

    lines: list[list[tuple[str, tuple[int, int, int, int]]]] = []
    cur_line: list[tuple[str, tuple[int, int, int, int]]] = []
    cur_w = 0.0
    space_w = draw.textlength(" ", font=font)
    has_speaker = bool(speaker)

    for idx, (txt, col) in enumerate(tokens):
        tw = draw.textlength(txt, font=font)
        need_space = (len(cur_line) > 0) and not (has_speaker and len(cur_line) == 1 and idx == 1)
        add_w = tw + (space_w if need_space else 0.0)
        if cur_line and cur_w + add_w > max_width:
            lines.append(cur_line)
            cur_line = [(txt, col)]
            cur_w = tw
        else:
            if need_space:
                cur_line.append((" ", COL_TEXT))
            cur_line.append((txt, col))
            cur_w += add_w
    if cur_line:
        lines.append(cur_line)
    return lines


@lru_cache(maxsize=2)
def _get_narrator_base_plate(backdrop_path: str | None) -> Image.Image:
    """Pre-bake the static 1200x500 RGBA Narrator C2 plate (~2.4 MB cached)."""
    canvas: Image.Image | None = None
    if backdrop_path and os.path.isfile(backdrop_path):
        try:
            with Image.open(backdrop_path) as bg:
                canvas = ImageOps.fit(
                    bg.convert("RGBA"),
                    (DIALOGUE_W, DIALOGUE_H),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
        except OSError:
            logger.warning("Unable to load narrator backdrop at %s", backdrop_path)
    if canvas is None:
        canvas = Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), COL_VOID)

    canvas.alpha_composite(Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), (0, 0, 0, 48)))

    shadow = Image.new("RGBA", (DIALOGUE_W, DIALOGUE_H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle(
        [_NARRATOR_RECT[0], _NARRATOR_RECT[1] + 6, _NARRATOR_RECT[2], _NARRATOR_RECT[3] + 6],
        fill=(0, 0, 0, 175),
    )
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(radius=12)))

    d = ImageDraw.Draw(canvas)
    d.line([(540, 114), (660, 114)], fill=(43, 53, 76, 180), width=1)
    d.line([(540, 386), (660, 386)], fill=(43, 53, 76, 180), width=1)
    d.rectangle(_NARRATOR_RECT, fill=COL_BG_BLACK)
    d.rectangle(
        [_NARRATOR_RECT[0] + 3, _NARRATOR_RECT[1] + 3, _NARRATOR_RECT[2] - 3, _NARRATOR_RECT[3] - 3],
        outline=COL_FRAME_INNER,
        width=2,
    )
    d.rectangle(_NARRATOR_RECT, outline=COL_FRAME_OUTER, width=3)
    return canvas


def _wrap_narrator_runs(
    draw: ImageDraw.ImageDraw,
    runs: list[tuple[str, bool]],
    f_upright,
    f_italic,
    max_width: float,
) -> list[list[tuple[str, bool]]]:
    tokens: list[tuple[str, bool]] = []
    for txt, is_up in runs:
        parts = txt.split(" ")
        for i, part in enumerate(parts):
            if part:
                tokens.append((part, is_up))
            if i < len(parts) - 1:
                tokens.append((" ", is_up))

    units: list[list[tuple[str, bool]]] = []
    cur_unit: list[tuple[str, bool]] = []
    for txt, is_up in tokens:
        if txt == " ":
            if cur_unit:
                units.append(cur_unit)
                cur_unit = []
        else:
            cur_unit.append((txt, is_up))
    if cur_unit:
        units.append(cur_unit)

    def tok_w(t: str, up: bool) -> float:
        return draw.textlength(t, font=f_upright if up else f_italic)

    lines: list[list[tuple[str, bool]]] = []
    cur_line: list[tuple[str, bool]] = []
    cur_w = 0.0
    space_w = tok_w(" ", False)

    for unit in units:
        uw = sum(tok_w(t, up) for t, up in unit)
        need_sp = bool(cur_line)
        add_w = uw + (space_w if need_sp else 0.0)
        if cur_line and cur_w + add_w > max_width:
            lines.append(cur_line)
            cur_line = list(unit)
            cur_w = uw
        else:
            if need_sp:
                cur_line.append((" ", False))
            cur_line.extend(unit)
            cur_w += add_w
    if cur_line:
        lines.append(cur_line)
    return lines


def _render_narrator_card(beat: DialogueBeat, has_next: bool) -> bytes:
    """Render the frozen Opzione C2 Narrator Box (1200x500 WebP, no asterisk, selective VT323)."""
    canvas = _get_narrator_base_plate(resolve_dialogue_backdrop_path()).copy()
    d = ImageDraw.Draw(canvas)
    runs = tokenize_narrator_runs(beat.text, beat.highlight_terms)

    chosen_vt = load_pixel_font(34)
    chosen_it = load_narrator_italic_font(23)
    chosen_lh = 38
    lines: list[list[tuple[str, bool]]] = []
    for vt_sz, it_sz, lh in ((42, 29, 46), (38, 26, 42), (34, 23, 38)):
        f_vt = load_pixel_font(vt_sz)
        f_it = load_narrator_italic_font(it_sz)
        wrapped = _wrap_narrator_runs(d, runs, f_vt, f_it, 1020)
        chosen_vt, chosen_it, chosen_lh, lines = f_vt, f_it, lh, wrapped
        if len(wrapped) <= 3:
            break
    if len(lines) > 4:
        lines = lines[:4]

    total_h = len(lines) * chosen_lh
    ascent, _descent = chosen_vt.getmetrics() if hasattr(chosen_vt, "getmetrics") else (28, 8)
    baseline_y = int((162 + 338) / 2.0 - total_h / 2.0) + ascent

    for line in lines:
        x = 72.0
        for txt, is_up in line:
            fnt = chosen_vt if is_up else chosen_it
            col = COL_TEXT if is_up else COL_TEXT_NARRATOR
            d.text((x, baseline_y), txt, font=fnt, fill=col, anchor="ls")
            x += d.textlength(txt, font=fnt)
        baseline_y += chosen_lh

    if has_next:
        _draw_pixel_arrow(d, 1130, 328, color=COL_TEXT_NARRATOR, px_size=3)

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="WEBP", quality=92, method=0)
    return buf.getvalue()


def render_npc_dialogue_card(beat: DialogueBeat, has_next: bool = True) -> bytes:
    """Render a reusable 1200x500 WebP NPC dialogue or Narrator C2 card."""
    if beat.is_narrator:
        return _render_narrator_card(beat, has_next)
    canvas = _get_dialogue_base_plate(resolve_dialogue_backdrop_path()).copy()

    portrait_path = resolve_npc_portrait_path(beat.portrait)
    portrait_img = load_thumb_rgba(portrait_path, _PORTRAIT_SIZE, _PORTRAIT_SIZE, centering=(0.5, 0.5)) if portrait_path else None
    if portrait_img is not None:
        canvas.alpha_composite(portrait_img, dest=_PORTRAIT_POS)
    else:
        canvas.alpha_composite(_get_unknown_portrait_sprite(), dest=_PORTRAIT_POS)

    d = ImageDraw.Draw(canvas)
    chosen_font = load_pixel_font(34)
    chosen_lh = 36
    lines = []
    for sz, lh in ((42, 44), (38, 40), (34, 36)):
        font = load_pixel_font(sz)
        wrapped = _wrap_tokens(d, beat.speaker, beat.text, 1020, font)
        chosen_font, chosen_lh, lines = font, lh, wrapped
        if len(wrapped) <= 3:
            break
    if len(lines) > 4:
        lines = lines[:4]

    total_h = len(lines) * chosen_lh
    ascent, _descent = chosen_font.getmetrics() if hasattr(chosen_font, "getmetrics") else (28, 8)
    y = int((284 + 448) / 2.0 - total_h / 2.0) + ascent

    for line in lines:
        x = 72.0
        for txt, col in line:
            d.text((x, y), txt, font=chosen_font, fill=col, anchor="ls")
            x += d.textlength(txt, font=chosen_font)
        y += chosen_lh

    if has_next:
        _draw_pixel_arrow(d, 1130, 438, color=COL_TEXT, px_size=3)

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="WEBP", quality=92, method=0)
    return buf.getvalue()


def build_dialogue_fallback_embed(beat: DialogueBeat) -> discord.Embed:
    """Text fallback used only if Pillow rendering fails unexpectedly."""
    title = f"[{beat.speaker}]" if beat.speaker else "[DIALOGUE]"
    return discord.Embed(title=title, description=beat.text, color=_DIALOGUE_ACCENT)


# ==============================================================================
# COMPONENTS V2 VIEWS (FORWARD-ONLY, IN-PLACE EDIT, ZERO SPAM)
# ==============================================================================

CutsceneCompleteFn = Callable[[object, str], Awaitable[None]]

_CUTSCENE_REGISTRY: dict[str, tuple[list[DialogueBeat], CutsceneCompleteFn | None]] = {}
_CUTSCENE_PROGRESS: dict[tuple[str, str, int], int] = {}


def register_cutscene(
    scene_id: str,
    beats: list[DialogueBeat],
    on_complete: CutsceneCompleteFn | None = None,
) -> None:
    """Register a restart-safe shared cutscene sequence by alphanumeric_underscore scene_id."""
    _CUTSCENE_REGISTRY[scene_id] = (list(beats), on_complete)


def clear_cutscene_progress() -> None:
    """Clear in-memory cutscene progress (primarily for tests)."""
    _CUTSCENE_PROGRESS.clear()


def _dialogue_media_or_text(beat_speaker: str, fallback_beat: DialogueBeat | None) -> discord.ui.Item:
    """Return MediaGallery normally, or TextDisplay when Pillow rendering failed so buttons stay alive."""
    if fallback_beat is not None:
        content = (
            f"**{fallback_beat.speaker}:** {fallback_beat.text}"
            if fallback_beat.speaker
            else f"*{fallback_beat.text}*"
        )
        return discord.ui.TextDisplay(content)
    return discord.ui.MediaGallery(
        discord.MediaGalleryItem(f"attachment://{DIALOGUE_FILENAME}", description=f"Dialogue: {beat_speaker}")
    )


async def edit_or_send_dialogue(
    interaction: discord.Interaction,
    card_bytes: bytes | None,
    view: discord.ui.LayoutView,
    fallback_embed: discord.Embed | None = None,
) -> None:
    """Edit the existing dialogue message in-place while preserving interactive V2 views even on fallback."""
    message = getattr(interaction, "message", None)
    channel = getattr(interaction, "channel", None)
    if card_bytes is not None:
        file = discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME)
        if message is not None:
            try:
                await message.edit(attachments=[file], view=view)
                return
            except discord.HTTPException:
                logger.warning("In-place edit failed (legacy V1->V2?), posting fresh dialogue message")
        if channel is not None:
            await channel.send(file=discord.File(io.BytesIO(card_bytes), filename=DIALOGUE_FILENAME), view=view)
        return

    # Pillow render failed: keep the interactive V2 view (built with TextDisplay + buttons/select)
    if message is not None:
        try:
            await message.edit(attachments=[], view=view)
            return
        except discord.HTTPException:
            logger.warning("Interactive fallback edit failed, posting fresh fallback message")
    if channel is not None:
        try:
            await channel.send(view=view)
            return
        except discord.HTTPException:
            if fallback_embed is not None:
                await channel.send(embed=fallback_embed)
            else:
                raise


class NpcCutsceneNextButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"npcdlg:next:(?P<scene>[a-z0-9_]+):(?P<gid>[0-9]+):(?P<step>[0-9]+)",
):
    """Restart-safe forward-only NEXT button for shared public cutscenes (e.g. Aria in #hub)."""

    def __init__(self, scene: str, gid: str, step: int):
        super().__init__(
            discord.ui.Button(
                label="NEXT ▸",
                style=discord.ButtonStyle.secondary,
                custom_id=f"npcdlg:next:{scene}:{gid}:{step}",
            )
        )
        self.scene = scene
        self.gid = str(gid)
        self.step = int(step)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match.group("scene"), match.group("gid"), int(match.group("step")))

    async def callback(self, interaction: discord.Interaction) -> None:
        player = await Player.create(str(interaction.user.id))
        if not await check_player_can_act(interaction, player):
            return

        entry = _CUTSCENE_REGISTRY.get(self.scene)
        if not entry:
            return await interaction.response.send_message("⚠️ This dialogue sequence is no longer active.", ephemeral=True)
        beats, on_complete = entry
        if self.step >= len(beats):
            return await interaction.response.defer()

        msg_id = int(getattr(interaction.message, "id", 0) or 0)
        prog_key = (self.scene, self.gid, msg_id)
        async with get_entity_lock(f"npc_cutscene_{self.scene}_{self.gid}"):
            if self.step <= _CUTSCENE_PROGRESS.get(prog_key, 0):
                already_advanced = True
            else:
                _CUTSCENE_PROGRESS[prog_key] = self.step
                already_advanced = False

        if already_advanced:
            return await interaction.response.defer()

        await interaction.response.defer()
        beat = beats[self.step]
        has_next = self.step < len(beats) - 1

        try:
            card_bytes = await run_render_job(render_npc_dialogue_card, beat, has_next, max_seconds=8.0)
        except Exception:
            logger.exception("Error rendering cutscene beat %s[%s]", self.scene, self.step)
            card_bytes = None

        next_view = NpcCutsceneView(
            self.scene,
            self.gid,
            next_step=self.step + 1 if has_next else None,
            speaker=beat.speaker or "Narrator",
            fallback_beat=None if card_bytes is not None else beat,
        )
        await edit_or_send_dialogue(interaction, card_bytes, next_view, build_dialogue_fallback_embed(beat))

        if not has_next and on_complete is not None:
            await on_complete(interaction.channel, self.gid)


class NpcCutsceneView(discord.ui.LayoutView):
    """Components V2 wrapper for shared forward-only NPC cutscenes."""

    def __init__(
        self,
        scene: str,
        guild_id: str,
        next_step: int | None,
        speaker: str = "NPC",
        fallback_beat: DialogueBeat | None = None,
    ):
        super().__init__(timeout=None)
        children: list[discord.ui.Item] = [_dialogue_media_or_text(speaker, fallback_beat)]
        if next_step is not None:
            children.append(discord.ui.ActionRow(NpcCutsceneNextButton(scene, str(guild_id), next_step)))
        self.add_item(discord.ui.Container(*children, accent_color=_DIALOGUE_ACCENT))


class NpcDialogueBoxView(discord.ui.LayoutView):
    """Generic Components V2 wrapper for a single NPC dialogue card + optional action item."""

    def __init__(
        self,
        speaker: str = "NPC",
        select_item: discord.ui.Item | None = None,
        owner_id: str | None = None,
        timeout: float | None = None,
        fallback_beat: DialogueBeat | None = None,
    ):
        super().__init__(timeout=timeout)
        self.owner_id = str(owner_id) if owner_id is not None else None
        children: list[discord.ui.Item] = [_dialogue_media_or_text(speaker, fallback_beat)]
        if select_item is not None:
            children.append(discord.ui.ActionRow(select_item))
        self.add_item(discord.ui.Container(*children, accent_color=_DIALOGUE_ACCENT))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.owner_id is not None and str(interaction.user.id) != self.owner_id:
            await interaction.response.send_message("❌ This private dialogue is not for you.", ephemeral=True)
            return False
        return True


StepFinalFn = Callable[[discord.Interaction, DialogueBeat], Awaitable[None]]


class NpcInteractStepView(discord.ui.LayoutView):
    """Private forward-only multi-beat dialogue view for /interact threads."""

    def __init__(
        self,
        owner_id: str,
        beats: list[DialogueBeat],
        index: int,
        on_final: StepFinalFn,
        fallback_beat: DialogueBeat | None = None,
    ):
        super().__init__(timeout=600)
        self.owner_id = str(owner_id)
        self.beats = list(beats)
        self.index = int(index)
        self.on_final = on_final
        self._lock = asyncio.Lock()
        self._advanced = False

        beat = self.beats[self.index]
        self.btn_next = discord.ui.Button(label="NEXT ▸", style=discord.ButtonStyle.secondary)
        self.btn_next.callback = self._on_next

        self.add_item(
            discord.ui.Container(
                _dialogue_media_or_text(beat.speaker or "NPC", fallback_beat),
                discord.ui.ActionRow(self.btn_next),
                accent_color=_DIALOGUE_ACCENT,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.owner_id:
            await interaction.response.send_message("❌ This private dialogue is not for you.", ephemeral=True)
            return False
        return await check_player_can_act(interaction)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        async with self._lock:
            if self._advanced:
                skip = True
            else:
                self._advanced = True
                skip = False
        if skip:
            return await interaction.response.defer()

        await interaction.response.defer()
        next_idx = self.index + 1
        if next_idx < len(self.beats) - 1:
            next_beat = self.beats[next_idx]
            try:
                card_bytes = await run_render_job(render_npc_dialogue_card, next_beat, True, max_seconds=8.0)
            except Exception:
                logger.exception("Error rendering /interact beat %s", next_idx)
                card_bytes = None
            next_view = NpcInteractStepView(
                self.owner_id,
                self.beats,
                next_idx,
                self.on_final,
                fallback_beat=None if card_bytes is not None else next_beat,
            )
            await edit_or_send_dialogue(interaction, card_bytes, next_view, build_dialogue_fallback_embed(next_beat))
        else:
            await self.on_final(interaction, self.beats[-1])
