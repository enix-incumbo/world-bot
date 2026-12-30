"""Minimal stand-ins for the Discord objects used by commands and buttons."""
from types import SimpleNamespace


class AlreadyResponded(Exception):
    """Discord accepts a single initial response per interaction; the fake enforces the same rule."""


class FakeResponse:
    def __init__(self, sent: list):
        self._sent = sent
        self._done = False

    def is_done(self) -> bool:
        return self._done

    def _respond(self, kind: str, content=None, **kwargs):
        if self._done:
            raise AlreadyResponded(kind)
        self._done = True
        self._sent.append(SimpleNamespace(kind=kind, content=content, **{"embed": None, "view": None, **kwargs}))

    async def send_message(self, content=None, **kwargs):
        self._respond("send_message", content, **kwargs)

    async def edit_message(self, content=None, **kwargs):
        self._respond("edit_message", content, **kwargs)

    async def send_modal(self, modal):
        self._respond("send_modal", modal=modal)

    async def defer(self, **kwargs):
        self._respond("defer", **kwargs)


class FakeFollowup:
    def __init__(self, sent: list):
        self._sent = sent

    async def send(self, content=None, **kwargs):
        self._sent.append(SimpleNamespace(kind="followup", content=content, **{"embed": None, "view": None, **kwargs}))


class FakeInteraction:
    def __init__(self, user_id: str, guild_id: str, channel_id: str, channel_name: str, client=None):
        self.sent: list[SimpleNamespace] = []
        self.user = SimpleNamespace(id=int(user_id), display_name=f"User{user_id}", mention=f"<@{user_id}>")
        self.guild_id = int(guild_id)
        self.guild = SimpleNamespace(id=int(guild_id), name="Test World", text_channels=[])
        self.channel_id = int(channel_id)
        self.channel = SimpleNamespace(id=int(channel_id), name=channel_name)
        self.client = client
        self.response = FakeResponse(self.sent)
        self.followup = FakeFollowup(self.sent)

    @property
    def text(self) -> str:
        """All plain text sent so far, for simple assertions."""
        return "\n".join(m.content for m in self.sent if m.content)


class FakeMessage:
    def __init__(self, message_id: int, channel):
        self.id = message_id
        self.channel = channel
        self.embeds: list = []
        self.edits: list[dict] = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def pin(self):
        pass


class FakeChannel:
    """A text channel or thread. `on_fetch` lets a test act while the bot is waiting for Discord."""

    def __init__(self, channel_id: str, guild=None, on_fetch=None):
        self.id = int(channel_id)
        self.guild = guild
        self.on_fetch = on_fetch
        self.sent: list[SimpleNamespace] = []
        self.deleted = False

    async def send(self, content=None, **kwargs):
        self.sent.append(SimpleNamespace(content=content, **{"embed": None, "view": None, **kwargs}))
        return FakeMessage(9000 + len(self.sent), self)

    async def fetch_message(self, message_id: int):
        if self.on_fetch:
            await self.on_fetch()
        return FakeMessage(message_id, self)

    async def delete(self):
        self.deleted = True


class FakeBot:
    def __init__(self, *channels: FakeChannel):
        self.channels = {c.id: c for c in channels}
        self.guilds: list = []

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        if channel_id not in self.channels:
            raise LookupError(f"Unknown channel {channel_id}")
        return self.channels[channel_id]

    def get_guild(self, guild_id: int):
        return None

    def add_view(self, view):
        pass

    async def wait_until_ready(self):
        pass
