import asyncio
from types import SimpleNamespace

import discord
import pytest

from bw.commands import authentication
from bw.error import DidNotLoginError, NoSuchSession


@pytest.mark.asyncio
async def test__internal_login_oauth__backs_off_until_code_is_available(mocker):
    state = mocker.patch.object(authentication, 'State').state
    sessions = mocker.patch.object(authentication, 'SessionApi').return_value
    sessions.start_oauth_session = mocker.AsyncMock()
    backend = mocker.patch.object(authentication, 'Interface').return_value
    backend.auth_start_discord_attempt = mocker.AsyncMock(return_value=('attempt-state', 100))
    backend.auth_get_access_code = mocker.AsyncMock(side_effect=[DidNotLoginError()] * 5 + [{'access_code': 'code'}])
    sleep = mocker.patch.object(authentication.asyncio, 'sleep', new_callable=mocker.AsyncMock)
    mocker.patch.object(authentication, 'login_with_discord')
    followup = mocker.Mock(spec=discord.Thread)
    followup.send = mocker.AsyncMock()

    user_id = authentication.DiscordSnowflake(123)
    result = await authentication.Authentication(None).internal_login_oauth(followup, user_id)

    delays = [call.args[0] for call in sleep.await_args_list]
    for actual, cap in zip(delays, [1, 2, 4, 8, 9, 9], strict=True):
        assert 0.75 * cap <= actual <= cap
    assert backend.auth_get_access_code.await_args_list == [mocker.call('attempt-state')] * 6
    sessions.start_oauth_session.assert_awaited_once_with(state, discord_id=user_id, access_code='code')
    assert result is sessions.start_oauth_session.return_value


@pytest.mark.asyncio
@pytest.mark.parametrize('stall_in_poll', [False, True])
async def test__login_oauth__timeout_notifies_user_without_starting_session(mocker, stall_in_poll):
    mocker.patch.object(authentication, 'State')
    sessions = mocker.patch.object(authentication, 'SessionApi').return_value
    sessions.get_discord_session_from_discord_id.side_effect = NoSuchSession()
    backend = mocker.patch.object(authentication, 'Interface').return_value
    backend.auth_start_discord_attempt = mocker.AsyncMock(return_value=('attempt-state', 0))

    async def wait_for_code(_state):
        await asyncio.Event().wait()

    backend.auth_get_access_code = mocker.AsyncMock(side_effect=wait_for_code)
    if stall_in_poll:
        mocker.patch.object(authentication.asyncio, 'sleep', new_callable=mocker.AsyncMock)
    link = mocker.patch.object(authentication, 'login_with_discord').return_value
    failure = mocker.patch.object(authentication, 'failed_to_login_with_discord').return_value
    interaction = mocker.Mock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=123)
    interaction.response = SimpleNamespace(defer=mocker.AsyncMock())
    interaction.followup = mocker.Mock(spec=discord.Webhook)
    interaction.followup.type = discord.WebhookType.application
    interaction.followup.send = mocker.AsyncMock()

    cog = authentication.Authentication(None)
    await authentication.Authentication.login_oauth.callback(cog, interaction)

    assert interaction.followup.send.await_args_list == [
        mocker.call(embed=link, ephemeral=True),
        mocker.call(embed=failure, ephemeral=True),
    ]
    assert backend.auth_get_access_code.await_count == int(stall_in_poll)
    sessions.start_oauth_session.assert_not_called()
