# ruff: noqa: F401, F811

import asyncio
from dataclasses import replace
from uuid import UUID

import pytest
from aiohttp import ClientResponseError
from sqlalchemy import select

from bw.discord.api import DiscordApi, pending_reconciliations, queue_reconciliation
from bw.embeds import mission_information
from bw.error import MisconfiguredForumChannel
from bw.missions.response import MissionLineageResponse
from bw.missions.types import MissionUuid
from bw.models.discord import MissionForum
from tests.fixtures.discord_objects import FakeForumChannel, FakeForumTag, FakeMessage, FakeThread
from tests.fixtures.responses import sample_iteration, sample_mission, sample_mission_type
from tests.fixtures.state import in_memory_state

A, B, C, D, E = [MissionUuid(UUID(int=i)) for i in range(1, 6)]


class Backend:
    def __init__(self, mission):
        self.mission = mission
        self.lineages = {}
        self.calls = []
        self.unscoped_conflict = False

    def set_merge(self, current, primary, retired, server='main'):
        for uuid in [current, *retired]:
            self.lineages[server, uuid] = MissionLineageResponse(server, current, primary, retired)

    async def merge_lineage(self, server, uuid):
        self.calls.append((server, uuid))
        await asyncio.sleep(0)
        return self.lineages.get((server, uuid), MissionLineageResponse(server, uuid, None, []))

    async def mission_information(self, uuid, *, server=None):
        if server is None and self.unscoped_conflict:
            raise ClientResponseError(None, (), status=409)
        server = server or self.mission.server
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
        return {
            row.thread_id: (row.server, row.mission_uuid, row.linked_to_thread_id, row.cleaned_for_thread_id)
            for row in db.scalars(select(MissionForum))
        }


@pytest.mark.asyncio
async def test__normal_upload__creates_one_scoped_thread_and_applies_normal_tags(setup, sample_iteration):
    state, channel, backend = setup
    current = sample_iteration.mission.uuid
    api = DiscordApi()
    async with api.mission_thread_for_iteration(state, channel, sample_iteration) as thread:
        await thread.send('Iteration notice')
    async with api.mission_thread_for_iteration(state, channel, sample_iteration) as existing:
        assert existing == thread
    assert saved_mappings(state) == {thread.id: ('main', current, None, None)}
    assert not pending_reconciliations(state)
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
        1: ('main', A, posted.id, posted.id),
        2: ('main', B, posted.id, posted.id),
        3: ('testing', A, None, None),
        posted.id: ('main', C, None, None),
    }
    assert not pending_reconciliations(state)


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_marker', [False, True])
async def test__reconcile__resumes_after_creation_without_mapping_and_follows_later_merges(setup, monkeypatch, legacy_marker):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    old = map_thread(state, channel, A, 1)
    with monkeypatch.context() as patch:

        def crash(*args):
            raise RuntimeError('crashed before mapping commit')

        patch.setattr('bw.discord.api._save_mapping', crash)
        with pytest.raises(RuntimeError):
            await DiscordApi().reconcile(state, channel, 'main', C)
    assert len(channel.create_thread_calls) == 1
    assert pending_reconciliations(state) == [('main', C)]
    middle = channel.guild.threads[999]
    assert middle.opener.content == f'Mission ID: {C}'
    if legacy_marker:
        middle.opener.content = f'Potato mission: `main/{C}`'
    other_info = await backend.mission_information(C, server='testing')
    other = FakeThread(2000, opener=FakeMessage(content=f'Mission ID: {C}', embeds=mission_information(other_info)))
    channel.guild.threads[other.id] = other
    # The original thread auto-archived before the next merge; recover it by its starter marker.
    middle.archived = True
    backend.set_merge(E, D, [A, B, C, D])
    assert await DiscordApi().process_pending(state, channel) == (1, 0)
    assert len(channel.create_thread_calls) == 2
    current = channel.guild.threads[1000]
    assert {message.content for message in current.sent} == {
        f'Previous mission discussion: {old.jump_url}',
        f'Previous mission discussion: {middle.jump_url}',
    }
    assert middle.archived and middle.locked and not middle.sent
    assert not other.archived and not other.edits
    assert saved_mappings(state)[middle.id] == ('main', C, current.id, current.id)
    assert not pending_reconciliations(state)
    await DiscordApi().reconcile(state, channel, 'main', A)  # Out-of-order notification.
    assert len(channel.create_thread_calls) == 2 and len(current.sent) == 2
    assert not current.archived


@pytest.mark.asyncio
async def test__process_pending__retries_missing_tag_tag_limit_and_failed_edit(setup, sample_iteration, mocker):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    old_a = map_thread(state, channel, A, 1, tags=[FakeForumTag(f'Tag {i}', i) for i in range(5)])
    old_b = map_thread(state, channel, B, 2)
    merge_tag = channel.available_tags.pop()
    unavailable = await DiscordApi().reconcile(state, channel, 'main', A)
    assert unavailable.pending and not old_a.edits and not old_b.edits
    assert len(unavailable.thread.sent) == 2
    channel.available_tags.append(merge_tag)
    old_b.edit_error = PermissionError()
    partial = await DiscordApi().reconcile(state, channel, 'main', C)  # Repeat SSE does not retry, even via another UUID.
    assert partial.pending and partial.thread is unavailable.thread and not old_b.edits
    async with DiscordApi().mission_thread_for_iteration(
        state, channel, replace(sample_iteration, mission=replace(sample_iteration.mission, uuid=C))
    ) as thread:
        assert thread is unavailable.thread
    assert not old_b.edits  # An upload/review can post without retrying the failed job.
    assert await DiscordApi().process_pending(state, channel) == (0, 2)
    assert not old_a.edits and len(old_b.edits) == 1  # One attempt, even with two saved UUIDs.
    assert len(old_b.sent) == 1 and not old_b.archived
    assert saved_mappings(state)[old_b.id][2:] == (partial.thread.id, None)
    assert pending_reconciliations(state)
    old_a.applied_tags.pop()  # Staff made room; the bot did not drop any tags.
    old_b.edit_error = None
    assert await DiscordApi().process_pending(state, channel) == (2, 0)
    assert len(unavailable.thread.sent) == 2 and len(old_b.sent) == 1
    assert old_a.archived and old_b.archived and old_a.locked and old_b.locked
    assert [tag.id for tag in old_a.applied_tags] == [0, 1, 2, 3, 27]
    assert not pending_reconciliations(state)
    fetch = mocker.spy(channel.guild, 'fetch_channel')
    async with DiscordApi().mission_thread_for_iteration(
        state, channel, replace(sample_iteration, mission=replace(sample_iteration.mission, uuid=C))
    ) as thread:
        assert thread is unavailable.thread
    fetch.assert_awaited_once_with(unavailable.thread.id)


@pytest.mark.asyncio
async def test__reconcile__recovers_links_sent_before_progress_commit(setup, monkeypatch):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    old = map_thread(state, channel, A, 1)
    with monkeypatch.context() as patch:

        def crash(*args, **kwargs):
            raise RuntimeError('progress commit failed')

        patch.setattr('bw.discord.api._mark_progress', crash)
        partial = await DiscordApi().reconcile(state, channel, 'main', C)
    assert partial.pending and len(partial.thread.sent) == 1 and not old.edits
    assert pending_reconciliations(state) == [('main', C)]
    assert await DiscordApi().process_pending(state, channel) == (1, 0)
    assert len(partial.thread.sent) == 1 and old.archived and old.locked
    assert saved_mappings(state)[old.id][2:] == (partial.thread.id, partial.thread.id)


@pytest.mark.asyncio
async def test__process_pending__keeps_failed_work_and_finishes_other_jobs(setup, mocker):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B], server='testing')
    queue_reconciliation(state, 'main', C)
    queue_reconciliation(state, 'testing', C)
    read_lineage = backend.merge_lineage

    async def fail_main(server, uuid):
        if server == 'main':
            raise ConnectionError
        return await read_lineage(server, uuid)

    mocker.patch.object(backend, 'merge_lineage', side_effect=fail_main)
    assert await DiscordApi().process_pending(state, channel) == (1, 1)
    assert pending_reconciliations(state) == [('main', C)]
    assert len(channel.create_thread_calls) == 1


@pytest.mark.asyncio
async def test__reconcile__does_not_archive_ambiguous_legacy_or_wrong_forum(setup):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    backend.unscoped_conflict = True
    legacy = map_thread(state, channel, A, 1, server=None)
    foreign = map_thread(state, channel, B, 2, parent_id=54321)
    result = await DiscordApi().reconcile(state, channel, 'main', A)
    assert result.pending and not result.thread.sent
    assert not legacy.sent and not legacy.edits and not foreign.sent and not foreign.edits
    assert saved_mappings(state)[legacy.id][0] is None
    assert pending_reconciliations(state)


@pytest.mark.asyncio
async def test__reconcile__adopts_only_verified_legacy_thread(setup, sample_mission):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    legacy = map_thread(state, channel, A, 1, server=None, opener=FakeMessage(embeds=mission_information(sample_mission)))
    unverified = map_thread(state, channel, B, 2, server=None)
    result = await DiscordApi().reconcile(state, channel, 'main', C)
    assert result.pending
    assert len(channel.create_thread_calls) == 1
    assert legacy.archived and not unverified.archived
    assert saved_mappings(state)[legacy.id][0] == 'main'
    assert saved_mappings(state)[unverified.id][0] is None


@pytest.mark.asyncio
async def test__reconcile__empty_discord_history_creates_a_canonical_thread(setup):
    state, channel, backend = setup
    backend.set_merge(C, A, [A, B])
    result = await DiscordApi().reconcile(state, channel, 'main', C)
    assert not result.pending and result.thread is not None
    assert not result.thread.sent and not result.thread.archived
    assert len(channel.create_thread_calls) == 1
    assert not pending_reconciliations(state)


@pytest.mark.asyncio
async def test__normal_upload__does_not_guess_when_lineage_or_legacy_resolution_fails(setup, sample_iteration, mocker):
    state, channel, backend = setup
    map_thread(state, channel, sample_iteration.mission.uuid, 1, server=None)
    backend.unscoped_conflict = True
    api = DiscordApi()
    with pytest.raises(MisconfiguredForumChannel):
        async with api.mission_thread_for_iteration(state, channel, sample_iteration):
            pytest.fail('An ambiguous mapping should not be used')
    mocker.patch.object(backend, 'merge_lineage', side_effect=ClientResponseError(None, (), status=404))
    with pytest.raises(ClientResponseError):
        async with api.mission_thread_for_iteration(state, channel, sample_iteration):
            pytest.fail('A failed lineage read should not create a thread')
    assert not channel.create_thread_calls
