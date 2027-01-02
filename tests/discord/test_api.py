# ruff: noqa: F401, F811

import asyncio
from dataclasses import replace
from uuid import UUID

import pytest
from aiohttp import ClientResponseError
from sqlalchemy import select

from bw.discord.api import DiscordApi
from bw.error import MisconfiguredForumChannel
from bw.missions.response import MissionLineageResponse
from bw.missions.types import MissionUuid
from bw.models.discord import MissionForum
from tests.fixtures.discord_objects import FakeForumChannel, FakeForumTag, FakeThread
from tests.fixtures.responses import sample_iteration, sample_mission, sample_mission_type
from tests.fixtures.state import in_memory_state

A, B, C, D, E = [MissionUuid(UUID(int=i)) for i in range(1, 6)]


class Backend:
    def __init__(self, mission):
        self.mission = mission
        self.lineages = {}
        self.calls = []

    def set_merge(self, current, primary, retired, server='main'):
        for uuid in [current, *retired]:
            self.lineages[server, uuid] = MissionLineageResponse(server, current, primary, retired)

    async def merge_lineage(self, server, uuid):
        self.calls.append((server, uuid))
        await asyncio.sleep(0)
        return self.lineages.get((server, uuid), MissionLineageResponse(server, uuid, None, []))

    async def mission_information(self, uuid, *, server):
        lineage = await self.merge_lineage(server, uuid)
        return replace(self.mission, server=server, uuid=lineage.mission_uuid, title=f'Mission {lineage.mission_uuid.int}')


@pytest.fixture
def setup(mocker, in_memory_state, sample_mission):
    backend = Backend(sample_mission)
    channel = FakeForumChannel([FakeForumTag('Co-Op', 1), FakeForumTag('Merged Earlier', 2), FakeForumTag('Merged', 27)])
    mocker.patch('bw.discord.api.User', return_value=backend)
    mocker.patch('bw.discord.api.Thread', FakeThread)
    return in_memory_state, channel, backend


def map_thread(state, channel, uuid, thread_id, *, server='main', **kwargs):
    thread = FakeThread(thread_id, **kwargs)
    channel.guild.threads[thread.id] = thread
    with state.Session.begin() as db:
        db.add(MissionForum(mission_uuid=uuid, thread_id=thread.id, server=server))
    return thread


def saved_mappings(state):
    with state.Session.begin() as db:
        return {row.thread_id: (row.server, row.mission_uuid) for row in db.scalars(select(MissionForum))}


@pytest.mark.asyncio
async def test__normal_upload__creates_one_scoped_thread_and_applies_normal_tags(setup, sample_iteration):
    state, channel, backend = setup
    current = sample_iteration.mission.uuid
    api = DiscordApi()
    async with api.mission_thread_for_iteration(state, channel, sample_iteration) as thread:
        await thread.send('Iteration notice')
    async with api.mission_thread_for_iteration(state, channel, sample_iteration) as existing:
        assert existing == thread
    assert saved_mappings(state) == {thread.id: ('main', current)}
    (created,) = channel.create_thread_calls
    assert created['name'] == sample_iteration.mission.title + '.' + sample_iteration.mission.map
    assert [tag.id for tag in created['applied_tags']] == [1]
    assert len(created['embeds']) == 2
    assert backend.calls


@pytest.mark.asyncio
async def test__reconcile__serializes_normal_events_and_duplicate_merge_requests(setup, sample_iteration):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    old_a = map_thread(state, channel, A, 1, tags=[channel.available_tags[0]])
    old_b = map_thread(state, channel, B, 2, archived=True, locked=True)
    other = map_thread(state, channel, A, 3, server='testing')
    api = DiscordApi()

    async def upload():
        # Delayed iteration information includes an already retired UUID.
        iteration = replace(sample_iteration, mission=replace(sample_iteration.mission, uuid=A))
        async with api.mission_thread_for_iteration(state, channel, iteration) as thread:
            await thread.send('Iteration notice')
        return thread

    first, second, posted = await asyncio.gather(
        api.reconcile(state, channel, 'main', A), api.reconcile(state, channel, 'main', C), upload()
    )
    assert first.thread == second.thread == posted
    assert not first.pending and not second.pending
    (created,) = channel.create_thread_calls
    assert created['name'] == 'Mission 3'
    assert {entry.content for entry in posted.sent} == {
        'Iteration notice',
        f'Previous mission discussion: {old_a.jump_url}',
        f'Previous mission discussion: {old_b.jump_url}',
    }
    assert len(posted.sent) == 3
    assert not posted.archived and not posted.locked and [tag.id for tag in posted.applied_tags] == [1]
    assert old_a.archived and old_a.locked and [tag.id for tag in old_a.applied_tags] == [1, 27]
    assert len(old_a.sent) == 1 and posted.jump_url in old_a.sent[0].content
    assert old_b.archived and old_b.locked and not old_b.sent and [tag.id for tag in old_b.applied_tags] == [27]
    assert not other.edits
    assert saved_mappings(state) == {
        1: ('main', A),
        2: ('main', B),
        3: ('testing', A),
        posted.id: ('main', C),
    }


@pytest.mark.asyncio
async def test__reconcile__follows_later_merges_without_touching_the_current_thread(setup):
    state, channel, backend = setup
    api = DiscordApi()
    old = map_thread(state, channel, A, 1)
    backend.set_merge(C, A, [A, B])
    first = await api.reconcile(state, channel, 'main', A)
    assert first.thread.opener.content == f'Mission ID: {C}'
    backend.set_merge(E, D, [A, B, C, D])
    current = (await api.reconcile(state, channel, 'main', C)).thread
    assert first.thread.archived and first.thread.locked and old.archived
    assert {message.content for message in current.sent} == {
        f'Previous mission discussion: {old.jump_url}',
        f'Previous mission discussion: {first.thread.jump_url}',
    }
    assert (await api.reconcile(state, channel, 'main', A)).thread is current
    assert not current.archived and len(channel.create_thread_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['missing tag', 'tag limit', 'edit failed'])
async def test__reconcile__reports_cleanup_failure_without_retrying_existing_threads(setup, sample_iteration, failure):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    old = map_thread(state, channel, A, 1)
    if failure == 'missing tag':
        channel.available_tags.pop()
    elif failure == 'tag limit':
        old.applied_tags = [FakeForumTag(f'Tag {i}', i) for i in range(5)]
    else:
        old.edit_error = PermissionError()
    api = DiscordApi()
    result = await api.reconcile(state, channel, 'main', A)
    assert result.pending and not old.archived
    assert len(old.applied_tags) == (5 if failure == 'tag limit' else 0)
    edits = list(old.edits)
    assert (await api.reconcile(state, channel, 'main', C)).thread is result.thread
    async with api.mission_thread_for_iteration(
        state, channel, replace(sample_iteration, mission=replace(sample_iteration.mission, uuid=C))
    ) as thread:
        assert thread is result.thread
    assert len(result.thread.sent) == 1 and old.edits == edits


@pytest.mark.asyncio
async def test__reconcile__does_not_archive_ambiguous_legacy_or_wrong_forum(setup):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    legacy = map_thread(state, channel, A, 1, server=None)
    foreign = map_thread(state, channel, B, 2, parent_id=54321)
    result = await DiscordApi().reconcile(state, channel, 'main', A)
    assert result.pending and not result.thread.sent
    assert not legacy.sent and not legacy.edits and not foreign.sent and not foreign.edits
    assert saved_mappings(state)[legacy.id][0] is None


@pytest.mark.asyncio
async def test__reconcile__empty_discord_history_creates_a_canonical_thread(setup):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    result = await DiscordApi().reconcile(state, channel, 'main', C)
    assert not result.pending and result.thread is not None
    assert not result.thread.sent and not result.thread.archived
    assert len(channel.create_thread_calls) == 1


@pytest.mark.asyncio
async def test__normal_upload__does_not_guess_when_lineage_or_legacy_resolution_fails(setup, sample_iteration, mocker):
    state, channel, backend = setup
    map_thread(state, channel, sample_iteration.mission.uuid, 1, server=None)
    api = DiscordApi()
    with pytest.raises(MisconfiguredForumChannel):
        async with api.mission_thread_for_iteration(state, channel, sample_iteration):
            pytest.fail('An ambiguous mapping should not be used')
    mocker.patch.object(backend, 'merge_lineage', side_effect=ClientResponseError(None, (), status=404))
    with pytest.raises(ClientResponseError):
        async with api.mission_thread_for_iteration(state, channel, sample_iteration):
            pytest.fail('A failed lineage read should not create a thread')
    assert not channel.create_thread_calls
