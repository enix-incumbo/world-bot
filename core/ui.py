"""Emojis, bars, names and footers shared by every message."""
import random
import unicodedata

from core.config import load_json
from core.paths import CLASSES_FILE

# Centralized custom Discord emoji constants (single source of truth)
EMOJI_ESSENCE = "<:essences:1567454200101609573>"
EMOJI_EXP = "<:exp:1567454201410363432>"
EMOJI_HP = "<:hp:1567454210663125162>"
EMOJI_ATK = "<:atk:1567454192115777536>"
EMOJI_DEF = "<:def:1567475092651249714>"
EMOJI_STATUS_KO = "<:status_ko:1567454213515255818>"
EMOJI_HUB = "<:hub_icon:1567454212156293182>"
EMOJI_HEART = "<:heart_world:1567454208880545853>"
EMOJI_FOREST = "<:forest:1567454202546880522>"
EMOJI_GATHER_AXE = "<:gather_axe:1567454203746721832>"
EMOJI_STORAGE = "<:storage:1567454214672879696>"
EMOJI_CRAFT = "<:craft:1567454195483680828>"
EMOJI_DUNGEON = "<:dungeon:1567454198654570618>"
EMOJI_WILD_ENEMY = "<:wild_enemy:1567454217063628811>"
EMOJI_BOSS = "<:boss:1567454193235791882>"


def get_class_emoji(class_name: str) -> str:
    """Return the canonical class emoji defined in classes.json."""
    classes_db = load_json(CLASSES_FILE)
    return classes_db.get(class_name, {}).get("emoji", "")


def clean_name(text: str) -> tuple[str, str | None]:
    """
    Tidy up a name chosen by a player. Returns (name, problem): `problem` explains why it cannot be used.
    Mentions, Markdown and invisible characters would let a name ping people or imitate system messages.
    """
    name = " ".join(text.split())
    if not name:
        return name, "It cannot be empty."
    if any(char in "`*~|<>@#:\\[]()" or unicodedata.category(char).startswith("C") for char in name):
        return name, "It contains characters that are not allowed: ` * ~ | < > @ # : \\ [ ] ( ) or invisible ones."
    return name, None


def normalize_zone_name(channel_name: str) -> str:
    """Normalize a Discord channel name (e.g. '--forest--' -> 'forest', '[HUB]' -> 'hub')."""
    if not channel_name:
        return ""
    return channel_name.strip("-_[] ").lower()

# ==============================================================================
# UI ENGINE: RETRO RPG / UNCANNY ARG FORMATTERS & BLOCK PROGRESS BARS
# ==============================================================================


def render_bar(current: float, max_val: float, length: int = 10, fill: str = "█", empty: str = "░") -> str:
    """Render a solid block progress bar with exact percentage."""
    if max_val <= 0:
        return f"[{empty * length}] 0.0%"
    ratio = max(0.0, min(1.0, float(current) / float(max_val)))
    filled_blocks = int(round(ratio * length))
    empty_blocks = length - filled_blocks
    percent = round(ratio * 100.0, 1)
    return f"[{fill * filled_blocks}{empty * empty_blocks}] {percent}%"


def get_health_color(hp_current: float, hp_max: float) -> int:
    """Return a Discord hex color reflecting the current HP ratio."""
    if hp_current <= 0:
        return 0x2A2B2E  # Ash / K.O.
    if hp_max <= 0:
        return 0x5865F2
    ratio = hp_current / hp_max
    if ratio >= 0.60:
        return 0x2ECC71  # Vibrant emerald
    elif ratio >= 0.25:
        return 0xE67E22  # Amber alert
    else:
        return 0xE74C3C  # Critical crimson


UNCANNY_WHISPERS = [
    "SYS.LOG // [DATA] COLLECTED.",
    "WORLD // [DATA] COLLECTED.",
    "RECORD // [DATA] COLLECTED.",
    "OBSERVER // [DATA] COLLECTED.",
    "WHISPER // [DATA] COLLECTED.",
    "ECHO // [DATA] COLLECTED.",
    "STATUS // [DATA] COLLECTED.",
]


def get_uncanny_footer(custom_note: str | None = None) -> str:
    """Return an eerie retro-terminal system footer string for embeds."""
    base = random.choice(UNCANNY_WHISPERS)
    if custom_note:
        return f"{custom_note} • {base}"
    return base
