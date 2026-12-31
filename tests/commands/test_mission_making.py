# ruff: noqa: F401, F811

from contextlib import asynccontextmanager

import pytest

from bw.commands.mission_making import MissionMaking
from bw.discord.api import ReconciledThread
from bw.error import MisconfiguredForumChannel
from bw.missions.types import MissionUuid
from tests.fixtures.discord_objects import FakeBot, FakeForumChannel, FakeThread
from tests.fixtures.events import cosigned_event, make_event, reviewed_event, unknown_event, uploaded_event
from tests.fixtures.responses import sample_iteration, sample_mission, sample_mission_type

FORUM_CHANNEL_ID = 12345
THREAD_ID = 999


@pytest.fixture
def setup_events(mocker, sample_iteration):
    mocker.patch('bw.commands.mission_making.ENVIRONMENT.mission_forum_id', return_value=FORUM_CHANNEL_ID)
    mocker.patch('bw.commands.mission_making.global_event_broker')
    mocker.patch('bw.commands.mission_making.State')
    mocker.patch('bw.commands.mission_making.ForumChannel', FakeForumChannel)
    mocker.patch('bw.commands.mission_making.queue_reconciliation')
    user = mocker.patch('bw.commands.mission_making.User').return_value
    user.iteration_information = mocker.AsyncMock(return_value=sample_iteration)
    thread = FakeThread(id=THREAD_ID)
    calls = []

    @asynccontextmanager
    async def mission_thread_for_iteration(state, channel, iteration):
        calls.append((channel, iteration))
        yield thread

    cog = MissionMaking(FakeBot({FORUM_CHANNEL_ID: FakeForumChannel()}))
    cog.threads.mission_thread_for_iteration = mission_thread_for_iteration
    cog.threads.reconcile = mocker.AsyncMock(return_value=ReconciledThread(thread))
    return cog, thread, user, calls


@pytest.mark.asyncio
@pytest.mark.parametrize('channel', [None, 'not a forum'])
async def test__mission_event_handler__requires_a_forum(setup_events, uploaded_event, channel):
    cog, thread, _, _ = setup_events
    cog.bot.channels[FORUM_CHANNEL_ID] = channel
    with pytest.raises(MisconfiguredForumChannel):
        await cog.mission_event_handler(uploaded_event)
    assert not thread.sent


@pytest.mark.asyncio
async def test__mission_event_handler__upload_and_review_use_iteration_read(
    setup_events, uploaded_event, reviewed_event, sample_iteration
):
    cog, thread, user, calls = setup_events
    await cog.mission_event_handler(uploaded_event)
    await cog.mission_event_handler(reviewed_event)
    assert len(thread.sent) == 2
    assert thread.sent[0].embed is not None
    assert str(sample_iteration.iteration) in thread.sent[1].content
    assert all(iteration is sample_iteration for _, iteration in calls)
    assert [str(call.args[0]) for call in user.iteration_information.await_args_list] == [uploaded_event.data['iteration']] * 2


@pytest.mark.asyncio
async def test__mission_event_handler__merge_uses_shared_reconciliation(setup_events, sample_mission):
    cog, thread, user, calls = setup_events
    event = make_event(
        'mission', 'merged', {'server': 'main', 'mission_uuid': str(sample_mission.uuid), 'source_mission_uuids': []}
    )
    await cog.mission_event_handler(event)
    assert cog.threads.reconcile.await_args.args[-2:] == ('main', MissionUuid(sample_mission.uuid))
    user.iteration_information.assert_not_awaited()
    assert not calls and not thread.sent


@pytest.mark.asyncio
async def test__mission_event_handler__ignores_unhandled_events(setup_events, cosigned_event, unknown_event):
    cog, thread, user, calls = setup_events
    await cog.mission_event_handler(cosigned_event)
    await cog.mission_event_handler(unknown_event)
    user.iteration_information.assert_not_awaited()
    assert not calls and not thread.sent
