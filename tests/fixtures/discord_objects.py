"""Minimal stand-ins for discord.py objects. They are not subclasses — tests check
that our code calls them with the right shape, not that discord.py renders things
correctly."""

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest


@dataclass
class FakeForumTag:
    name: str
    id: int = 0


@dataclass
class FakeMessage:
    content: str | None = None
    embed: Any = None
    embeds: list = field(default_factory=list)
    author: Any = field(default_factory=lambda: SimpleNamespace(id=77))


class FakeThread:
    def __init__(self, id: int = 999, *, parent_id: int = 12345, archived=False, locked=False, tags=None, opener=None):
        self.id = id
        self.parent_id = parent_id
        self.owner_id = 77
        self.archived, self.locked = archived, locked
        self.applied_tags = list(tags or [])
        self.opener = opener or FakeMessage()
        self.sent: list[FakeMessage] = []
        self.edits: list[dict] = []
        self.edit_error: Exception | None = None

    @property
    def jump_url(self):
        return f'https://discord.com/channels/42/{self.id}'

    async def fetch_message(self, message_id):
        assert message_id == self.id
        return self.opener

    async def history(self, **kwargs):
        for message in reversed(self.sent):
            yield message
        yield self.opener

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error
        self.archived = kwargs['archived']
        self.locked = kwargs['locked']
        self.applied_tags = list(kwargs['applied_tags'])
        return self

    async def send(self, content: str | None = None, *, embed=None, embeds=None, **_: Any) -> FakeMessage:
        assert not self.archived and not self.locked
        message = FakeMessage(content=content, embed=embed, embeds=embeds or [])
        self.sent.append(message)
        return message


class FakeGuild:
    id = 42
    me = SimpleNamespace(id=77)

    def __init__(self):
        self.threads = {}
        self.channels = {}

    async def fetch_channel(self, channel_id):
        return self.channels[channel_id] if channel_id in self.channels else self.threads[channel_id]

    async def active_threads(self):
        return [thread for thread in self.threads.values() if not thread.archived]


class FakeForumChannel:
    """Stand-in for discord.ForumChannel. Records create_thread calls and returns a FakeThread."""

    def __init__(self, available_tags: list[FakeForumTag] | None = None, new_thread_id: int = 999, id=12345):
        self.id = id
        self.guild = FakeGuild()
        self.guild.channels[self.id] = self
        self.available_tags: list[FakeForumTag] = available_tags or []
        self.create_thread_calls: list[dict[str, Any]] = []
        self._new_thread_id = new_thread_id

    async def archived_threads(self, **kwargs):
        for thread in self.guild.threads.values():
            if thread.archived and thread.parent_id == self.id:
                yield thread

    async def create_thread(self, *, name: str, embeds=None, reason: str | None = None, applied_tags=None, **kwargs):
        call = {'name': name, 'embeds': embeds, 'reason': reason, 'applied_tags': applied_tags or [], **kwargs}
        self.create_thread_calls.append(call)
        thread = FakeThread(
            id=self._new_thread_id,
            parent_id=self.id,
            tags=applied_tags,
            opener=FakeMessage(content=kwargs.get('content'), embeds=embeds or []),
        )
        self._new_thread_id += 1
        self.guild.threads[thread.id] = thread
        return thread, thread.opener


class FakeBot:
    """Stand-in for discord.ext.commands.Bot. Channels are pre-registered by id."""

    def __init__(self, channels: dict[int, Any] | None = None):
        self.channels = channels or {}

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)


@pytest.fixture
def fake_thread():
    return FakeThread()


@pytest.fixture
def fake_forum_channel():
    return FakeForumChannel(
        available_tags=[FakeForumTag(name='Co-Op', id=1), FakeForumTag(name='TVT', id=2)],
        new_thread_id=999,
    )


@pytest.fixture
def fake_bot(fake_forum_channel):
    return FakeBot(channels={12345: fake_forum_channel})
