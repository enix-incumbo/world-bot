"""Live Tactical V2 (zero-Pillow) builders & rare Narrator C2 helpers for Combat UI.

Follows docs/ui/STYLE_BIBLE.md (Section 0) and docs/ui/COMBAT_V2_SPEC.md.
Layering: imports only core.*, models.*, and services.ui_v2 (never cogs.* or services.combat).
"""
from __future__ import annotations

from collections.abc import Sequence

import discord

from core.config import load_json
from core.database import open_db
from core.paths import BOSSES_FILE, DB_FILE
from core.ui import render_bar
from core.ui_render import fmt_num
from models.enemy import Enemy, compute_entity_power
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_DEAD,
    ACCENT_DOWN,
    ACCENT_GOLD,
    NARRATOR_CARD_FILENAME,
    ActionRowInput,
    HybridNarratorView,
    TacticalPanelView,
    _normalize_action_rows,
    format_duration_human,
    render_narrator_card_safe,
)

RAIDBOSS_ACCENT = 0xA855F7  # tier-3 / epic purple for World Raid Boss


async def resolve_boss_target_name(boss_target_id: str | None) -> str:
    """Resolve the display nickname of the player currently targeted by a World Raid Boss."""
    if not boss_target_id:
        return "None (All K.O.)"
    async with open_db(DB_FILE) as db:
        async with db.execute(
            "SELECT nickname FROM players WHERE user_id = ?",
            (str(boss_target_id),),
        ) as cursor:
            row = await cursor.fetchone()
            if row and row["nickname"]:
                return str(row["nickname"])
    return "None (All K.O.)"


def _resolve_accent(
    *,
    state: str,
    is_world_raidboss: bool,
    hp_current: float,
    hp_max: float,
) -> int:
    if state in ("terminated", "fled") or hp_current <= 0:
        return ACCENT_DEAD
    ratio = (hp_current / hp_max) if hp_max > 0 else 0.0
    if is_world_raidboss:
        return ACCENT_DOWN if ratio < 0.25 else RAIDBOSS_ACCENT
    if ratio >= 0.60:
        return ACCENT_ALIVE
    if ratio >= 0.25:
        return ACCENT_AMBER
    return ACCENT_DOWN


def build_enemy_tactical_components(
    enemy: Enemy | None = None,
    *,
    nickname: str | None = None,
    rarity: str | None = None,
    hp_current: float | None = None,
    hp_max: float | None = None,
    atk: float | None = None,
    defense: float | None = None,
    power: float | None = None,
    is_boss: int | None = None,
    instance_id: str | None = None,
    subtitle: str | None = None,
    action_note: str | None = None,
    target_player_summary: str | None = None,
    boss_target_name: str | None = None,
    boss_next_attack: float | None = None,
    context_tag: str | None = None,
    footer: str | None = None,
    state: str = "active",
    action_rows: Sequence[ActionRowInput] | None = None,
) -> tuple[list[discord.ui.Item], int]:
    """Build Archetype C zero-Pillow Container children and accent color for an enemy card.

    Hard invariant: when is_boss == 1, action_rows are NEVER attached (ZERO buttons).
    """
    name = str(nickname if nickname is not None else (getattr(enemy, "nickname", None) or "Enemy"))
    rar = str(rarity if rarity is not None else (getattr(enemy, "rarity", None) or "Common"))
    hp_cur = float(hp_current if hp_current is not None else (getattr(enemy, "hp_current", 0.0) or 0.0))
    hp_m = float(hp_max if hp_max is not None else (getattr(enemy, "hp_max", 0.0) or 0.0))
    atk_v: float | None = (
        float(atk)
        if atk is not None
        else (float(enemy.atk) if enemy is not None and getattr(enemy, "atk", None) is not None else None)
    )
    def_v: float | None = (
        float(defense)
        if defense is not None
        else (float(enemy.defense) if enemy is not None and getattr(enemy, "defense", None) is not None else None)
    )
    boss_flag = int(is_boss if is_boss is not None else (getattr(enemy, "is_boss", 0) or 0))
    is_world_raidboss = boss_flag == 1
    inst_id = str(instance_id if instance_id is not None else (getattr(enemy, "instance_id", "") or ""))
    next_atk = (
        boss_next_attack
        if boss_next_attack is not None
        else (getattr(enemy, "boss_next_attack", 0.0) if enemy is not None else 0.0)
    )

    pwr: float | None = None
    if power is not None:
        pwr = float(power)
    elif enemy is not None and atk_v is not None and def_v is not None:
        pwr = float(enemy.get_power())
    elif atk_v is not None and def_v is not None:
        pwr = compute_entity_power(hp_m, atk_v, def_v)

    accent = _resolve_accent(
        state=state,
        is_world_raidboss=is_world_raidboss,
        hp_current=hp_cur,
        hp_max=hp_m,
    )

    if state == "terminated":
        title = f"## [TERMINATED] {name} [{rar}]"
    elif state == "fled":
        title = f"## [FLED] {name} [{rar}]"
    elif is_world_raidboss:
        title = f"## {name} [{rar}]" if name.startswith("[RAIDBOSS]") else f"## [RAID BOSS] {name} [{rar}]"
    else:
        tag = (context_tag or "[WILD]").strip()
        title = f"## {tag} {name} [{rar}]"

    children: list[discord.ui.Item] = [discord.ui.TextDisplay(title)]

    body_parts: list[str] = []
    if subtitle and subtitle.strip():
        body_parts.append(f"*{subtitle.strip()}*")
    if action_note and action_note.strip():
        body_parts.append(action_note.strip())
    if is_world_raidboss and state == "active":
        body_parts.append("Normal strikes bounce off its shell. Use class skills, `/taunt`, and `/heal`.")

    if body_parts:
        children.append(discord.ui.Separator())
        children.append(discord.ui.TextDisplay("\n\n".join(body_parts)))

    stat_lines: list[str] = []
    if state == "terminated":
        stat_lines.append(f"**[HP]** `{render_bar(0, hp_m, 12)}` `0 / {fmt_num(hp_m)}`")
    elif state == "fled":
        stat_lines.append(f"**[HP]** `{render_bar(0, max(1.0, hp_m), 12)}` `FLED`")
    else:
        stat_lines.append(f"**[HP]** `{render_bar(hp_cur, hp_m, 12)}` `{fmt_num(hp_cur)} / {fmt_num(hp_m)}`")

    if atk_v is not None and def_v is not None:
        pwr_part = f" • **[PWR]** `{fmt_num(pwr)}`" if pwr is not None else ""
        stat_lines.append(f"**[ATK]** `{fmt_num(atk_v)}` • **[DEF]** `{fmt_num(def_v)}`{pwr_part}")
    if target_player_summary and target_player_summary.strip() and state == "active":
        stat_lines.append(target_player_summary.strip())

    children.append(discord.ui.Separator())
    children.append(discord.ui.TextDisplay("\n".join(stat_lines)))

    if is_world_raidboss and state == "active":
        next_str = f"<t:{int(next_atk)}:R>" if next_atk and float(next_atk) > 0 else "Pending"
        aggro_text = (
            "**[LOCKED AGGRO]**\n"
            f"Target: **{boss_target_name or 'None (All K.O.)'}**\n"
            f"Next Strike: {next_str}"
        )
        children.append(discord.ui.Separator())
        children.append(discord.ui.TextDisplay(aggro_text))

    short_id = inst_id[-6:] if inst_id else ""
    footer_text = (footer or "").strip() or (f"ID {short_id}" if short_id else "")
    if footer_text:
        footer_md = footer_text if footer_text.startswith("-#") else f"-# {footer_text}"
        children.append(discord.ui.Separator())
        children.append(discord.ui.TextDisplay(footer_md))

    # Hard Raid Boss invariant: NEVER attach buttons or ActionRows when is_boss == 1
    if not is_world_raidboss:
        children.extend(_normalize_action_rows(action_rows))

    return children, accent


def build_enemy_tactical_view(
    enemy: Enemy | None = None,
    *,
    nickname: str | None = None,
    rarity: str | None = None,
    hp_current: float | None = None,
    hp_max: float | None = None,
    atk: float | None = None,
    defense: float | None = None,
    power: float | None = None,
    is_boss: int | None = None,
    instance_id: str | None = None,
    subtitle: str | None = None,
    action_note: str | None = None,
    target_player_summary: str | None = None,
    boss_target_name: str | None = None,
    boss_next_attack: float | None = None,
    context_tag: str | None = None,
    footer: str | None = None,
    state: str = "active",
    action_rows: Sequence[ActionRowInput] | None = None,
    timeout: float | None = None,
) -> discord.ui.LayoutView:
    """Create a standalone zero-Pillow Archetype C LayoutView for an enemy."""
    children, accent = build_enemy_tactical_components(
        enemy,
        nickname=nickname,
        rarity=rarity,
        hp_current=hp_current,
        hp_max=hp_max,
        atk=atk,
        defense=defense,
        power=power,
        is_boss=is_boss,
        instance_id=instance_id,
        subtitle=subtitle,
        action_note=action_note,
        target_player_summary=target_player_summary,
        boss_target_name=boss_target_name,
        boss_next_attack=boss_next_attack,
        context_tag=context_tag,
        footer=footer,
        state=state,
        action_rows=action_rows,
    )
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(discord.ui.Container(*children, accent_color=accent))
    return view


async def build_raidboss_tactical_view(
    enemy: Enemy,
    *,
    subtitle: str | None = None,
    action_note: str | None = None,
    state: str = "active",
    footer: str | None = None,
) -> discord.ui.LayoutView:
    """Build the zero-Pillow V2 panel for a World Raid Boss (is_boss == 1, ZERO buttons)."""
    target_name = await resolve_boss_target_name(enemy.boss_target_id) if state == "active" else None
    sub = subtitle
    if sub is None and action_note is None and state == "active":
        bosses_db = load_json(BOSSES_FILE)
        desc = bosses_db.get(enemy.nickname, {}).get("description", "")
        if desc:
            sub = desc
    return build_enemy_tactical_view(
        enemy,
        is_boss=1,
        subtitle=sub,
        action_note=action_note,
        boss_target_name=target_name,
        boss_next_attack=enemy.boss_next_attack,
        footer=footer,
        state=state,
        timeout=None,
    )


def build_heal_tactical_view(
    healer_nick: str,
    target_nick: str,
    heal_amount: float,
    hp_current: float,
    hp_max: float,
    *,
    burned_cd: bool = False,
) -> TacticalPanelView:
    """Build the zero-Pillow Archetype C V2 view for /heal."""
    body = (
        f"**{healer_nick}** cast `/heal` on **{target_nick}**, "
        f"restoring **+{fmt_num(heal_amount)} [HP]** (15% Max)."
    )
    if burned_cd:
        body += "\n*Burning...*"
    hp_section = f"**[HP]** {target_nick}\n`{render_bar(hp_current, hp_max, 12)}` `{fmt_num(hp_current)} / {fmt_num(hp_max)}`"
    return TacticalPanelView(
        title="[RESTORATION]",
        body=body,
        sections=[hp_section],
        accent_color=ACCENT_ALIVE,
        timeout=None,
    )


def build_wild_event_round_log_view(
    ev_title: str,
    round_lines: Sequence[str],
    remaining_sec: int,
) -> TacticalPanelView:
    """Build the zero-Pillow Archetype C V2 round log posted inside an [EVENT] swarm thread."""
    body = "\n".join(round_lines[:12]) if round_lines else "No swarm strikes this round."
    footer = f"Dissolution in {format_duration_human(max(0, int(remaining_sec)))}"
    return TacticalPanelView(
        title=f"[SWARM] {ev_title}",
        body=body,
        footer=footer,
        accent_color=ACCENT_DOWN,
        timeout=None,
    )


def build_wild_event_concluded_view(ev_title: str) -> TacticalPanelView:
    """Build the zero-Pillow Archetype C V2 concluded panel when an [EVENT] expires."""
    return TacticalPanelView(
        title=f"[EVENT] {ev_title}",
        body="*The swarm dispersed into the mist and the anomaly sealed itself.*",
        footer="Event concluded",
        accent_color=ACCENT_DEAD,
        timeout=None,
    )


async def build_wild_event_announcement_payload(
    ev_title: str,
    ev_desc: str,
    mob_name: str,
    expire_ts: float,
) -> tuple[bytes | None, str, str]:
    """Render the Narrator C2 1200x500 card for a wild [EVENT] announcement (HybridNarratorView)."""
    narrator_text = f"{ev_title}. {ev_desc}"
    card_bytes = await render_narrator_card_safe(
        narrator_text,
        highlight_terms=(ev_title, mob_name),
        has_next=False,
    )
    details_text = (
        f"**[EVENT]** {ev_title.upper()}\n"
        f"**Swarm Target:** `{mob_name}`\n"
        f"**Ends:** <t:{int(expire_ts)}:R>\n"
        "**Rewards:** `[EXP]` and `[ESSENCE]` split by damage dealt. Material drops go to the Last-Hit."
    )
    fallback_text = f"**[EVENT] {ev_title.upper()}**\n*{ev_desc}*"
    return card_bytes, details_text, fallback_text


async def build_raidboss_kill_narrator_v2(
    enemy: Enemy,
    killer_nick: str,
    exp_earned: float,
    loot_summary: str | None = None,
    *,
    skill_name: str | None = None,
) -> tuple[HybridNarratorView, bytes | None]:
    """Build the HybridNarratorView (Narrator C2) for a World Raid Boss final kill announcement."""
    strike_phrase = f" with {skill_name}" if skill_name else ""
    narrator_text = f"{enemy.nickname} has fallen. {killer_nick} delivered the finishing blow{strike_phrase}."
    card_bytes = await render_narrator_card_safe(
        narrator_text,
        highlight_terms=(enemy.nickname, killer_nick),
        has_next=False,
    )
    details_lines = [
        f"**[TERMINATED]** {enemy.nickname} [{getattr(enemy, 'rarity', 'Common')}]",
        f"Decisive blow by **{killer_nick}**{strike_phrase}.",
        f"**+{fmt_num(exp_earned)} [EXP]**",
    ]
    if loot_summary and loot_summary.strip():
        details_lines.append(loot_summary.strip())
    details_text = "\n".join(details_lines)
    fallback_text = f"**[TERMINATED] {enemy.nickname}**\n*{narrator_text}*"

    view = HybridNarratorView(
        NARRATOR_CARD_FILENAME if card_bytes is not None else None,
        description=f"[RAID BOSS] {enemy.nickname} eliminated",
        details_text=details_text,
        fallback_text=None if card_bytes is not None else fallback_text,
        accent_color=ACCENT_GOLD,
        timeout=None,
    )
    return view, card_bytes
