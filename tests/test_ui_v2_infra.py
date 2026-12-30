"""Tests for shared Components V2 infrastructure (core/ui_render.py + services/ui_v2.py)."""
import ast
import io
import json
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters
from PIL import Image

import core.paths
import core.ui_render as ui_render
import services.ui_v2 as ui_v2
from core.ui_render import (
    SECONDARY_PLATE_CACHE_MAX,
    clear_plate_cache,
    fmt_num,
    get_cached_plate,
    render_webp_bytes,
    resolve_ui_backdrop_path,
)
from services.npc_dialogue import DIALOGUE_H, DIALOGUE_W
from services.ui_v2 import (
    ACCENT_ALIVE,
    ACCENT_AMBER,
    ACCENT_BORDER,
    ACCENT_DEAD,
    ACCENT_DOWN,
    ACCENT_GOLD,
    ACCENT_NEUTRAL,
    HybridNarratorView,
    SingleCardView,
    TacticalPanelView,
    format_duration_human,
    render_narrator_card_safe,
    v2_edit_or_replace,
)
from tests.fakes import FakeInteraction

_V2_FLAG = 1 << 15


def _extract_payload(view: discord.ui.LayoutView, *, file_bytes: bytes | None = None, filename: str = "card.webp") -> dict:
    if file_bytes is not None:
        mp = handle_message_parameters(view=view, file=discord.File(io.BytesIO(file_bytes), filename=filename))
        assert mp.multipart
        return json.loads(mp.multipart[0]["value"])
    mp = handle_message_parameters(view=view)
    assert mp.payload is not None
    return mp.payload


def _http_exception(status: int = 400, code: int = 50035, message: str = "Cannot convert legacy V1 embed to V2") -> discord.HTTPException:
    resp = SimpleNamespace(status=status, reason="Bad Request" if status == 400 else "Error")
    return discord.HTTPException(resp, {"code": code, "message": message})


@pytest.fixture(autouse=True)
def _clean_plate_cache():
    clear_plate_cache()
    yield
    clear_plate_cache()


# ==============================================================================
# COMPONENTS V2 SERIALIZATION & ARCHETYPES
# ==============================================================================


def test_single_card_view_serializes_v2_media_and_fallback():
    btn = discord.ui.Button(label="[ACTION]", style=discord.ButtonStyle.secondary, custom_id="t:single:act")
    v_media = SingleCardView(
        "profile.webp",
        description="Profile card",
        meta_text="-# updated <t:1700000000:R>",
        action_rows=[btn],
        accent_color=ACCENT_BORDER,
        timeout=None,
    )
    assert isinstance(v_media, discord.ui.LayoutView)
    assert v_media.is_persistent() is True
    payload = _extract_payload(v_media, file_bytes=b"webp-bytes", filename="profile.webp")
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload
    assert "embeds" not in payload
    assert "components" in payload
    assert "attachments" in payload

    v_fb = SingleCardView("profile.webp", fallback_text="**[FALLBACK]**", action_rows=[[btn]])
    assert isinstance(v_fb, discord.ui.LayoutView)
    fb_payload = _extract_payload(v_fb)
    assert fb_payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in fb_payload
    assert "embeds" not in fb_payload
    assert "components" in fb_payload
    assert any(isinstance(item, discord.ui.TextDisplay) and "[FALLBACK]" in item.content for item in v_fb.walk_children())


def test_hybrid_narrator_view_serializes_v2_card_and_details():
    btn_next = discord.ui.Button(label="NEXT", style=discord.ButtonStyle.secondary, custom_id="t:narr:next")
    v = HybridNarratorView(
        "narrator.webp",
        description="Narrator beat",
        details_text="Owner: <@42>\nEnds <t:1700000000:R>\n- Item A",
        action_rows=[discord.ui.ActionRow(btn_next)],
        accent_color=ACCENT_NEUTRAL,
    )
    assert isinstance(v, discord.ui.LayoutView)
    payload = _extract_payload(v, file_bytes=b"narrator-bytes", filename="narrator.webp")
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload
    assert "embeds" not in payload
    assert "components" in payload
    assert "attachments" in payload
    assert any(isinstance(item, discord.ui.MediaGallery) for item in v.walk_children())
    assert any(isinstance(item, discord.ui.Separator) for item in v.walk_children())
    assert any(isinstance(item, discord.ui.TextDisplay) and "<t:1700000000:R>" in item.content and "<@42>" in item.content for item in v.walk_children())

    v_fb = HybridNarratorView(fallback_text="*Render fallback text*")
    fb_payload = _extract_payload(v_fb)
    assert fb_payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in fb_payload and "embeds" not in fb_payload


def test_tactical_panel_view_serializes_v2_zero_pillow():
    btn = discord.ui.Button(label="[ENGAGE]", style=discord.ButtonStyle.primary, custom_id="t:tac:go")
    v = TacticalPanelView(
        title="[ZONE] DEEP FOREST",
        body="Live encounter active.",
        sections=["[HP] 100 / 100", "Hostiles: 2"],
        thumbnail_url="https://example.com/thumb.webp",
        footer="Live status",
        action_rows=[btn],
        accent_color=ACCENT_ALIVE,
    )
    assert isinstance(v, discord.ui.LayoutView)
    payload = _extract_payload(v)
    assert payload["flags"] & _V2_FLAG == _V2_FLAG
    assert "content" not in payload
    assert "embeds" not in payload
    assert "components" in payload
    assert not any(isinstance(item, discord.ui.MediaGallery) for item in v.walk_children())
    assert any(isinstance(item, discord.ui.Section) for item in v.walk_children())


async def test_owned_view_interaction_check():
    v = TacticalPanelView(title="Private", owner_id="100")
    i_owner = FakeInteraction("100", "1", "10", "hub")
    i_other = FakeInteraction("200", "1", "10", "hub")
    assert await v.interaction_check(i_owner) is True
    assert await v.interaction_check(i_other) is False
    assert len(i_other.sent) == 1
    assert i_other.sent[0].ephemeral is True


# ==============================================================================
# v2_edit_or_replace & HTTP 400 V1 -> V2 RECOVERY
# ==============================================================================


class _RecordingMessage:
    def __init__(self, msg_id: int, channel, *, edit_error: Exception | None = None, delete_error: Exception | None = None):
        self.id = msg_id
        self.channel = channel
        self.edit_error = edit_error
        self.delete_error = delete_error
        self.edits: list[dict] = []
        self.first_fp = None
        self.deleted = False
        self.pinned = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        atts = kwargs.get("attachments") or []
        if atts and isinstance(atts[0], discord.File):
            self.first_fp = atts[0].fp
            # Simulate aiohttp consuming the BytesIO stream before HTTP failure
            atts[0].fp.read()
        if self.edit_error is not None:
            raise self.edit_error
        return self

    async def delete(self):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True

    async def pin(self):
        self.pinned = True


class _RecordingChannel:
    def __init__(self, channel_id: int = 555):
        self.id = channel_id
        self.sent: list[dict] = []
        self.sent_messages: list[_RecordingMessage] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        msg = _RecordingMessage(9000 + len(self.sent), self)
        self.sent_messages.append(msg)
        return msg


async def test_v2_edit_or_replace_in_place_success_no_content_or_embed():
    ch = _RecordingChannel()
    msg = _RecordingMessage(10, ch)
    view = SingleCardView("card.webp")

    res = await v2_edit_or_replace(msg, view, channel=ch, file_bytes=b"hello-webp", filename="card.webp")
    assert res is msg
    assert len(msg.edits) == 1
    kw = msg.edits[0]
    assert kw["view"] is view
    assert "content" not in kw and "embed" not in kw and "embeds" not in kw
    assert len(kw["attachments"]) == 1
    assert kw["attachments"][0].filename == "card.webp"
    assert ch.sent == []

    # Without file_bytes clears attachments by default
    msg2 = _RecordingMessage(11, ch)
    await v2_edit_or_replace(msg2, TacticalPanelView(title="Live"), channel=ch)
    assert msg2.edits[0]["attachments"] == []
    assert "content" not in msg2.edits[0] and "embed" not in msg2.edits[0]


async def test_v2_edit_or_replace_recovers_http_400_v1_to_v2_with_fresh_bytesio():
    ch = _RecordingChannel()
    legacy_msg = _RecordingMessage(42, ch, edit_error=_http_exception(400, 50035, "Cannot convert V1 embed to V2"))
    view = HybridNarratorView("narrator.webp", details_text="<t:1700000000:R>")
    raw = b"RIFF-fake-webp-payload"

    sent = await v2_edit_or_replace(
        legacy_msg,
        view,
        channel=ch,
        file_bytes=raw,
        filename="narrator.webp",
        delete_legacy_on_replace=True,
        pin_on_replace=True,
    )
    assert sent is ch.sent_messages[0]
    assert len(legacy_msg.edits) == 1
    assert len(ch.sent) == 1
    send_kw = ch.sent[0]
    assert send_kw["view"] is view
    assert "content" not in send_kw and "embed" not in send_kw and "embeds" not in send_kw

    sent_file = send_kw["file"]
    assert isinstance(sent_file, discord.File)
    assert sent_file.filename == "narrator.webp"
    assert sent_file.fp is not legacy_msg.first_fp
    assert sent_file.fp.read() == raw

    assert legacy_msg.deleted is True
    assert sent.pinned is True


async def test_v2_edit_or_replace_delete_flag_and_delete_error_resilience():
    ch = _RecordingChannel()
    legacy_keep = _RecordingMessage(50, ch, edit_error=_http_exception(400))
    await v2_edit_or_replace(legacy_keep, TacticalPanelView(title="New"), channel=ch, delete_legacy_on_replace=False)
    assert legacy_keep.deleted is False

    legacy_locked = _RecordingMessage(
        51,
        ch,
        edit_error=_http_exception(400),
        delete_error=_http_exception(403, 50013, "Missing Permissions"),
    )
    replacement = await v2_edit_or_replace(legacy_locked, TacticalPanelView(title="New"), channel=ch, delete_legacy_on_replace=True)
    assert replacement is ch.sent_messages[1]
    assert legacy_locked.deleted is False


async def test_v2_edit_or_replace_message_none_and_type_validation():
    ch = _RecordingChannel()
    sent = await v2_edit_or_replace(None, TacticalPanelView(title="Fresh"), channel=ch, file_bytes=b"abc", filename="a.webp")
    assert sent is ch.sent_messages[0]
    assert ch.sent[0]["file"].fp.read() == b"abc"

    with pytest.raises(TypeError):
        await v2_edit_or_replace(None, discord.ui.View(), channel=ch)


@pytest.mark.parametrize("status", [429, 502, 403])
async def test_v2_edit_or_replace_reraises_transient_and_forbidden_http_errors(status):
    ch = _RecordingChannel()
    msg = _RecordingMessage(60, ch, edit_error=_http_exception(status, 0, f"HTTP {status}"))
    view = TacticalPanelView(title="Live")

    with pytest.raises(discord.HTTPException) as exc_info:
        await v2_edit_or_replace(
            msg,
            view,
            channel=ch,
            file_bytes=b"abc",
            filename="card.webp",
            delete_legacy_on_replace=True,
            pin_on_replace=True,
        )
    assert exc_info.value.status == status
    assert ch.sent == []
    assert msg.deleted is False


async def test_v2_edit_or_replace_recovers_on_http_404():
    ch = _RecordingChannel()
    msg = _RecordingMessage(
        61,
        ch,
        edit_error=_http_exception(404, 10008, "Unknown Message"),
        delete_error=_http_exception(404, 10008, "Unknown Message"),
    )
    view = SingleCardView("card.webp")
    raw = b"webp-404-recovery"

    sent = await v2_edit_or_replace(
        msg,
        view,
        channel=ch,
        file_bytes=raw,
        filename="card.webp",
        delete_legacy_on_replace=True,
        pin_on_replace=True,
    )
    assert sent is ch.sent_messages[0]
    assert len(ch.sent) == 1
    sent_file = ch.sent[0]["file"]
    assert sent_file.fp is not msg.first_fp
    assert sent_file.fp.read() == raw
    assert sent.pinned is True


def test_v2_views_guard_empty_or_whitespace_text_displays():
    views_and_files = [
        (SingleCardView("card.webp", meta_text="   "), b"card-bytes"),
        (SingleCardView(fallback_text="   "), None),
        (HybridNarratorView("narrator.webp", details_text="   "), b"narrator-bytes"),
        (HybridNarratorView(fallback_text=""), None),
        (TacticalPanelView(title="  ", body="", sections=["   "], footer="  "), None),
    ]
    for view, file_bytes in views_and_files:
        for item in view.walk_children():
            if isinstance(item, discord.ui.TextDisplay):
                assert item.content.strip() != ""
        payload = _extract_payload(view, file_bytes=file_bytes)
        assert payload["flags"] & _V2_FLAG == _V2_FLAG
        assert "content" not in payload and "embeds" not in payload

    # No spurious separator added when HybridNarratorView details_text is whitespace-only
    narr = views_and_files[2][0]
    assert not any(isinstance(item, discord.ui.Separator) for item in narr.walk_children())


# ==============================================================================
# LRU PLATE CACHE, HELPERS & LAYERING
# ==============================================================================


def test_get_cached_plate_lru_bounded_to_4_and_returns_isolated_copy():
    assert SECONDARY_PLATE_CACHE_MAX == 4
    calls: dict[str, int] = {}
    originals: dict[str, Image.Image] = {}

    def make_builder(key: str, color: tuple[int, int, int, int]):
        def _build() -> Image.Image:
            calls[key] = calls.get(key, 0) + 1
            img = Image.new("RGBA", (8, 8), color)
            originals[key] = img
            return img

        return _build

    # Fill 4 entries: k1, k2, k3, k4
    for i in range(1, 5):
        img = get_cached_plate(f"k{i}", make_builder(f"k{i}", (i * 20, 10, 10, 255)))
        assert img.getpixel((0, 0)) == (i * 20, 10, 10, 255)
    assert calls == {"k1": 1, "k2": 1, "k3": 1, "k4": 1}

    # Touch k1 (cache hit + refresh recency; k2 becomes LRU)
    hit_k1 = get_cached_plate("k1", make_builder("k1", (250, 250, 250, 255)))
    assert calls["k1"] == 1
    assert hit_k1.getpixel((0, 0)) == (20, 10, 10, 255)

    # Mutate BOTH the returned copy and the builder's original image
    hit_k1.putpixel((0, 0), (255, 0, 0, 255))
    originals["k1"].putpixel((0, 0), (0, 255, 0, 255))
    assert get_cached_plate("k1", make_builder("k1", (250, 250, 250, 255))).getpixel((0, 0)) == (20, 10, 10, 255)

    # Insert k5 -> evicts k2 (LRU), keeps k1
    get_cached_plate("k5", make_builder("k5", (100, 10, 10, 255)))
    assert len(ui_render._PLATE_CACHE) == 4
    get_cached_plate("k1", make_builder("k1", (20, 10, 10, 255)))
    assert calls["k1"] == 1
    get_cached_plate("k2", make_builder("k2", (40, 10, 10, 255)))
    assert calls["k2"] == 2

    # clear_plate_cache forces rebuild
    clear_plate_cache()
    assert len(ui_render._PLATE_CACHE) == 0
    get_cached_plate("k1", make_builder("k1", (20, 10, 10, 255)))
    assert calls["k1"] == 2


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (0.0, "0"),
        (-0.01, "0"),
        (18, "18"),
        (18.0, "18"),
        (18.5, "18.5"),
        (18.99, "19"),
        (-4.0, "-4"),
        (-4.5, "-4.5"),
        (1000000.5, "1000000.5"),
    ],
)
def test_fmt_num(value, expected):
    assert fmt_num(value) == expected


def test_resolve_ui_backdrop_path_and_render_webp_bytes():
    resolved = resolve_ui_backdrop_path("profile_backdrop")
    assert resolved is not None
    assert Path(resolved).is_file()
    assert resolve_ui_backdrop_path("") is None
    assert resolve_ui_backdrop_path("does_not_exist_xyz_999") is None

    for mode in ("RGBA", "RGB"):
        canvas = Image.new(mode, (32, 16), (15, 25, 45, 255) if mode == "RGBA" else (15, 25, 45))
        data = render_webp_bytes(canvas, quality=85)
        with Image.open(io.BytesIO(data)) as decoded:
            assert decoded.format == "WEBP"
            assert decoded.size == (32, 16)


def test_core_ui_render_has_zero_forbidden_imports():
    src = Path(core.paths.BASE_DIR, "core", "ui_render.py").read_text(encoding="utf-8")
    forbidden = {"discord", "models", "services", "cogs"}
    bad = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in forbidden:
                bad.append(f"{node.lineno}: from {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in forbidden:
                    bad.append(f"{node.lineno}: import {alias.name}")
    assert bad == []


# ==============================================================================
# DURATION FORMATTER, SAFE NARRATOR RENDER & ACCENT CONSTANTS
# ==============================================================================


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (7200, "2h"),
        (2400, "40m"),
        (600, "10m"),
        (90, "1m 30s"),
        (0, "0s"),
        (-5, "0s"),
        (45, "45s"),
        (60, "1m"),
        (3600, "1h"),
        (5400, "1h 30m"),
        (3665, "1h 1m 5s"),
        (86400, "1d"),
        (90000, "1d 1h"),
    ],
)
def test_format_duration_human(seconds, expected):
    assert format_duration_human(seconds) == expected


async def test_render_narrator_card_safe_success_and_isolated_errors(monkeypatch):
    webp = await render_narrator_card_safe(
        "KAIROS steps into the [HUB] with 100% HP.",
        highlight_terms=("KAIROS",),
        has_next=True,
    )
    assert webp is not None
    with Image.open(io.BytesIO(webp)) as img:
        assert img.format == "WEBP"
        assert img.size == (DIALOGUE_W, DIALOGUE_H)

    async def boom(*args, **kwargs):
        raise RuntimeError("pillow failure")

    async def timed_out(*args, **kwargs):
        raise TimeoutError("render timeout")

    monkeypatch.setattr(ui_v2, "run_render_job", boom)
    assert await render_narrator_card_safe("Test") is None

    monkeypatch.setattr(ui_v2, "run_render_job", timed_out)
    assert await render_narrator_card_safe("Test") is None


def test_accent_constants_match_style_bible():
    expected = {
        "ACCENT_NEUTRAL": (ACCENT_NEUTRAL, 0x526280),
        "ACCENT_BORDER": (ACCENT_BORDER, 0x2B354C),
        "ACCENT_ALIVE": (ACCENT_ALIVE, 0x2ECC71),
        "ACCENT_DOWN": (ACCENT_DOWN, 0xE74C3C),
        "ACCENT_DEAD": (ACCENT_DEAD, 0x94A3B8),
        "ACCENT_AMBER": (ACCENT_AMBER, 0xE67E22),
        "ACCENT_GOLD": (ACCENT_GOLD, 0xF5B942),
    }
    for name, (actual, value) in expected.items():
        assert isinstance(actual, int), f"{name} must be int"
        assert actual == value, f"{name} mismatch: {hex(actual)} != {hex(value)}"
