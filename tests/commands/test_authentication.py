import asyncio
from types import SimpleNamespace

import discord
import pytest

from bw.commands import authentication
from bw.error import NoSuchSession


@pytest.mark.asyncio
async def test__login_oauth__timeout_notifies_user_without_starting_session(mocker):
    mocker.patch.object(authentication, 'State')
    sessions = mocker.patch.object(authentication, 'SessionApi').return_value
    sessions.get_discord_session_from_discord_id.side_effect = NoSuchSession()
    backend = mocker.patch.object(authentication, 'Interface').return_value
    backend.auth_start_discord_attempt = mocker.AsyncMock(return_value=('attempt-state', 0))

    async def wait_for_code(_state):
        await asyncio.Event().wait()

    backend.auth_get_access_code = mocker.AsyncMock(side_effect=wait_for_code)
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
    sessions.start_oauth_session.assert_not_called()
