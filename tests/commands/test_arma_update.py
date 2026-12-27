# ruff: noqa: F401, F811

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bw.commands.staff import Staff, UpdateChoices
from bw.environment import ENVIRONMENT
from bw.interface import User
from tests.fixtures.aiohttp_responses import FakeResponse, fake_aiohttp_session


@pytest.fixture
def user(mocker):
    mocker.patch.object(ENVIRONMENT, 'backend_port', return_value=8080)
    interface = User(SimpleNamespace(ensure_session=AsyncMock(), auth_header={}))
    mocker.patch('bw.commands.staff.user_interface_from_interaction', return_value=interface)
    return interface


@pytest.mark.asyncio
@pytest.mark.parametrize('choice', [UpdateChoices.MODS, UpdateChoices.SERVER])
async def test__update_server__shows_backend_validation_detail(user, fake_aiohttp_session, choice):
    detail = '"Example mod" failed file hash verification: addons/example.pbo (SHA-256 mismatch)'
    fake_aiohttp_session(FakeResponse(detail, status=409))
    interaction = SimpleNamespace(user='staff member', response=AsyncMock(), followup=AsyncMock())

    await Staff.update_server.callback(None, interaction, choice.value, 'main')

    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs['embed']
    assert embed.title == 'Failed to verify Arma server'
    assert detail in embed.description


@pytest.mark.asyncio
async def test__update_arma_server_mods__still_reads_successful_update_stream(user, fake_aiohttp_session):
    async def lines():
        yield b'{"affected_servers": {}}\n'
        yield b'{"title": "Example mod"}\n'

    response = FakeResponse()
    response.content = lines()
    response.text = AsyncMock(side_effect=AssertionError('A successful stream must not be read as an error body'))
    fake_aiohttp_session(response)

    result = await user.update_arma_server_mods('main')

    assert result['updated_mods'] == [{'title': 'Example mod'}]
