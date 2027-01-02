# ruff: noqa: F401, F811

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import discord
import pytest
from aiohttp import ClientResponseError

from bw.commands.mission_making import MissionMaking
from bw.discord.api import ReconciledThread
from bw.error import ResponseError
from bw.missions.response import MergeCandidate, MissionLineageResponse, MissionMergeResponse
from bw.missions.types import MissionUuid
from tests.fixtures.discord_objects import FakeBot, FakeForumChannel, FakeForumTag, FakeThread
from tests.fixtures.responses import sample_mission, sample_mission_type

FIRST, SECOND, CANONICAL = [MissionUuid(UUID(int=i)) for i in range(1, 4)]


def interaction(mocker, *, user=42, guild=42, namespace=None):
    return SimpleNamespace(
        user=SimpleNamespace(id=user, guild_permissions=SimpleNamespace(administrator=True)),
        guild_id=guild,
        namespace=SimpleNamespace(**(namespace or {})),
        response=SimpleNamespace(send_message=mocker.AsyncMock(), defer=mocker.AsyncMock(), edit_message=mocker.AsyncMock()),
        followup=SimpleNamespace(send=mocker.AsyncMock(return_value=SimpleNamespace(edit=mocker.AsyncMock()))),
    )


@pytest.fixture
def setup(mocker, sample_mission):
    channel = FakeForumChannel([FakeForumTag('Merged', 77), FakeForumTag('Needs Testing', 88)])
    env = mocker.patch('bw.commands.mission_making.ENVIRONMENT')
    env.mission_forum_id.return_value = channel.id
    mocker.patch('bw.commands.mission_making.global_event_broker')
    mocker.patch('bw.commands.mission_making.ForumChannel', FakeForumChannel)
    mocker.patch('bw.commands.mission_merge.view.State')
    mocker.patch(
        'bw.commands.mission_merge.messages.ENVIRONMENT.discord_oauth_redirect_uri', return_value='https://example.test/auth'
    )

    @asynccontextmanager
    async def servers():
        yield ['testing', 'main']

    cache = mocker.patch('bw.commands.mission_making.State').state.arma_server_cache
    type(cache).servers = mocker.PropertyMock(side_effect=servers)
    login = mocker.patch('bw.commands.mission_making.user_interface_from_interaction')
    cached = mocker.patch('bw.commands.mission_making.cached_user_interface')
    titles = [
        replace(sample_mission, uuid=FIRST, title='First title'),
        replace(sample_mission, uuid=SECOND, title='Second title', map='Malden', author_name='Different display author'),
    ]
    interface = SimpleNamespace(
        mission_merge_available=mocker.AsyncMock(return_value=True),
        mission_information=mocker.AsyncMock(side_effect=titles),
        merge_missions=mocker.AsyncMock(return_value=MissionMergeResponse('testing', CANONICAL, FIRST, [FIRST, SECOND], 0, [])),
        merge_candidates=mocker.AsyncMock(),
    )
    login.return_value = cached.return_value = interface
    cog = MissionMaking(FakeBot({channel.id: channel}))
    cog.reconcile_merge = mocker.AsyncMock(return_value=ReconciledThread(FakeThread()))
    return cog, channel, interface, login, cached


async def invoke(cog, invocation, *, server=' Testing ', first=str(FIRST), second=str(SECOND)):
    command = cog.mission_thread.get_command('merge')
    kwargs = {'server': server} if server is not None else {}
    await command.callback(cog, invocation, first, second, **kwargs)
    for call in invocation.followup.send.await_args_list:
        if 'view' in call.kwargs:
            return call.kwargs['view']
    return None


@pytest.mark.asyncio
async def test__mission_thread_merge__only_posts_once_after_confirmation(setup, mocker):
    cog, _, interface, login, _ = setup
    assert [command.name for command in cog.mission_thread.commands] == ['merge']
    assert 'merge-missions' not in [command.name for command in cog.get_app_commands()]
    request = interaction(mocker)
    view = await invoke(cog, request)
    login.assert_awaited_once_with(request)
    assert request.response.defer.await_args.kwargs['ephemeral']
    confirmation = request.followup.send.await_args.args[0]
    assert confirmation.index('First title') < confirmation.index('Second title')
    assert 'keeps its mission details' in confirmation and 'renumbers' in confirmation
    assert view.confirm.style == discord.ButtonStyle.danger
    assert request.followup.send.await_args.kwargs['ephemeral']
    interface.merge_missions.assert_not_awaited()
    wrong_user = interaction(mocker, user=43)
    await view.confirm.callback(wrong_user)
    wrong_user.response.send_message.assert_awaited_once()
    interface.merge_missions.assert_not_awaited()
    click, duplicate = interaction(mocker), interaction(mocker)

    async def post(*args):
        assert view.confirm.disabled and view.cancel.disabled
        click.response.edit_message.assert_awaited_once()
        await asyncio.sleep(0)
        return interface.merge_missions.return_value

    interface.merge_missions.side_effect = post
    await asyncio.gather(view.confirm.callback(click), view.confirm.callback(duplicate))
    interface.merge_missions.assert_awaited_once_with('testing', [FIRST, SECOND])
    cog.reconcile_merge.assert_awaited_once_with('testing', CANONICAL)
    message = click.followup.send.await_args.args[0]
    assert str(CANONICAL) in message and '0 iterations' in message and 'Discord thread' in message


@pytest.mark.asyncio
async def test__mission_thread_merge__defaults_mission_choices_and_merge_to_main(setup, mocker, sample_mission):
    cog, _, interface, _, _ = setup
    command = cog.mission_thread.get_command('merge')
    server = next(parameter for parameter in command.parameters if parameter.name == 'server')
    assert not server.required and server.default == 'main'

    interface.merge_candidates.return_value = [MergeCandidate(SECOND, 'Night Raid', sample_mission.creation_date)]
    request = interaction(mocker, namespace={'first': str(FIRST)})
    assert [choice.value for choice in await cog._first_choices(request, '')] == [str(SECOND)]
    interface.merge_candidates.assert_awaited_once_with('main', '', first=None)
    assert [choice.value for choice in await cog._second_choices(request, '')] == [str(SECOND)]
    assert interface.merge_candidates.await_args.args == ('main', '')
    assert interface.merge_candidates.await_args.kwargs == {'first': FIRST}

    interface.merge_missions.return_value = MissionMergeResponse('main', CANONICAL, FIRST, [FIRST, SECOND], 0, [])
    view = await invoke(cog, request, server=None)
    await view.confirm.callback(interaction(mocker))
    interface.merge_missions.assert_awaited_once_with('main', [FIRST, SECOND])


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['cancel', 'timeout', 'tag disappeared', 'duplicate tag'])
async def test__mission_thread_merge__never_posts_after_cancel_expiry_or_bad_tag(setup, mocker, action):
    cog, channel, interface, _, _ = setup
    view = await invoke(cog, interaction(mocker))
    if action == 'cancel':
        cancelled = interaction(mocker)
        await view.cancel.callback(cancelled)
        assert 'cancelled' in cancelled.response.edit_message.await_args.kwargs['content']
    elif action == 'timeout':
        await view.on_timeout()
        assert 'expired' in view.message.edit.await_args.kwargs['content']
    else:
        # The gateway cache still advertises one Merged tag; the live forum does not.
        tags = [] if action == 'tag disappeared' else [FakeForumTag('Merged', 77), FakeForumTag('Merged', 88)]
        channel.guild.channels[channel.id] = FakeForumChannel(tags)
    await view.confirm.callback(interaction(mocker))
    interface.merge_missions.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'failure', ['dm', 'different guild', 'missing tag', 'duplicate tag', 'wrong tag name', 'bad uuid', 'same uuid']
)
async def test__mission_thread_merge__rejects_bad_input_before_login(setup, mocker, failure):
    cog, channel, interface, login, _ = setup
    kwargs, args = {}, {}
    if failure == 'dm':
        kwargs['guild'] = None
    elif failure == 'different guild':
        kwargs['guild'] = 1234
    elif failure == 'missing tag':
        channel.available_tags = []
    elif failure == 'duplicate tag':
        channel.available_tags.append(FakeForumTag('Merged', 99))
    elif failure == 'wrong tag name':
        channel.available_tags = [FakeForumTag('merged', 77)]
    elif failure == 'bad uuid':
        args['second'] = '#thread-name'
    elif failure == 'same uuid':
        args['second'] = FIRST.hex
    invocation = interaction(mocker, **kwargs)
    assert await invoke(cog, invocation, **args) is None
    assert invocation.response.send_message.await_args.kwargs['ephemeral']
    login.assert_not_awaited()
    interface.merge_missions.assert_not_awaited()


@pytest.mark.asyncio
async def test__mission_thread_merge__does_not_offer_confirmation_without_backend_endpoint(setup, mocker):
    cog, _, interface, _, _ = setup
    interface.mission_merge_available.return_value = False
    request = interaction(mocker)
    assert await invoke(cog, request) is None
    assert 'not available' in request.followup.send.await_args.args[0]
    interface.merge_missions.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'status, explanation',
    [
        (400, 'two different missions'),
        (401, 'sign-in expired'),
        (403, 'permission'),
        (404, "couldn't find"),
        (405, 'not available'),
        (409, "can't be merged"),
    ],
)
async def test__mission_thread_merge__shows_authoritative_rejections(setup, mocker, status, explanation):
    cog, _, interface, _, _ = setup
    view = await invoke(cog, interaction(mocker))
    interface.merge_missions.side_effect = ClientResponseError(None, (), status=status)
    click = interaction(mocker)
    await view.confirm.callback(click)
    assert explanation in click.followup.send.await_args.args[0]
    assert click.followup.send.await_args.kwargs['ephemeral']
    cog.reconcile_merge.assert_not_awaited()
    interface.merge_missions.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('converged', [False, True])
async def test__mission_thread_merge__lost_response_reads_lineage_without_retry(setup, mocker, converged):
    cog, _, interface, _, _ = setup
    view = await invoke(cog, interaction(mocker))
    interface.merge_missions.side_effect = TimeoutError
    bot_read = mocker.patch('bw.commands.mission_merge.view.User').return_value
    bot_read.merge_lineage = mocker.AsyncMock(
        side_effect=[
            MissionLineageResponse('testing', CANONICAL if converged else FIRST, None, []),
            MissionLineageResponse('testing', CANONICAL if converged else SECOND, None, []),
        ]
    )
    click = interaction(mocker)
    await view.confirm.callback(click)
    interface.merge_missions.assert_awaited_once()
    assert [call.args for call in bot_read.merge_lineage.await_args_list] == [('testing', FIRST), ('testing', SECOND)]
    note = click.followup.send.await_args.args[0]
    assert ("can't tell whether this request" if converged else 'ask staff to check') in note.lower()
    assert 'lineage' not in note and 'UUID' not in note


@pytest.mark.asyncio
async def test__mission_thread_merge__post_success_with_discord_failure_is_pending(setup, mocker):
    cog, _, interface, _, _ = setup
    view = await invoke(cog, interaction(mocker))
    cog.reconcile_merge.side_effect = ConnectionError
    click = interaction(mocker)
    await view.confirm.callback(click)
    interface.merge_missions.assert_awaited_once()
    assert (
        "The missions were merged, but I couldn't finish updating the Discord threads." in click.followup.send.await_args.args[0]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'body, reason',
    [
        ('Conflict: Missions must have the same mission type', 'different mission types'),
        ('Unrecognized response with sensitive content', 'unspecified conflict'),
    ],
)
async def test__mission_thread_merge__keeps_backend_details_out_of_discord(setup, mocker, caplog, body, reason):
    cog, _, interface, _, _ = setup
    view = await invoke(cog, interaction(mocker))
    interface.merge_missions.side_effect = ResponseError(body, ClientResponseError(None, (), status=409))
    click = interaction(mocker)
    with caplog.at_level(logging.INFO):
        await view.confirm.callback(click)
    reply = click.followup.send.await_args.args[0]
    assert "These missions can't be merged" in reply
    assert body not in reply and reason not in reply
    assert f'status=409 reason={reason}' in caplog.text
    assert body not in caplog.text


@pytest.mark.asyncio
async def test__mission_autocomplete__uses_ordered_user_results_and_first_uuid(setup, mocker, sample_mission):
    cog, _, interface, login, cached = setup
    interface.merge_candidates.return_value = [
        MergeCandidate(SECOND, 'Night Raid', sample_mission.creation_date),
        MergeCandidate(CANONICAL, 'Night Raid', sample_mission.creation_date),
    ]
    request = interaction(mocker, namespace={'server': 'Testing', 'first': str(FIRST)})
    choices = await cog._second_choices(request, 'nigt raid')
    interface.merge_candidates.assert_awaited_once_with('testing', 'nigt raid', first=FIRST)
    assert [choice.value for choice in choices] == [str(SECOND), str(CANONICAL)]
    assert choices[0].name.startswith('Night Raid') and choices[0].name != choices[1].name
    login.assert_not_awaited()
    cached.return_value = None
    assert await cog._first_choices(request, '') == []
    assert await cog._second_choices(interaction(mocker, namespace={'server': 'testing'}), '') == []
    interface.merge_candidates.assert_awaited_once()
