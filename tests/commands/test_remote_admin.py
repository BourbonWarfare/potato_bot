from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from bw.commands.staff import RemoteAdminChoices, Staff


@pytest.fixture
def interaction():
    return SimpleNamespace(
        user='staff member',
        response=AsyncMock(),
        followup=AsyncMock(),
    )


@pytest.fixture
def user_interface(mocker):
    return mocker.patch('bw.commands.staff.user_interface_from_interaction')


def test__remote_admin__registers_required_command_and_optional_argument():
    command, argument = Staff.remote_admin.parameters
    assert command.name == 'command'
    assert command.required
    assert {choice.value for choice in command.choices} == {action.value for action in RemoteAdminChoices}
    assert argument.name == 'argument'
    assert not argument.required


@pytest.mark.parametrize(
    ('action', 'argument', 'event', 'arguments'),
    [
        (RemoteAdminChoices.LOCK, None, 'lock', {}),
        (RemoteAdminChoices.UNLOCK, None, 'unlock', {}),
        (RemoteAdminChoices.MISSION_SELECT, None, 'mission_browser', {}),
        (RemoteAdminChoices.SELECT_MISSION, ' MyMission ', 'select_mission', {'mission': 'MyMission'}),
        (RemoteAdminChoices.NOTIFY, 'Hello players!', 'notify', {'message': 'Hello players!'}),
    ],
)
@pytest.mark.asyncio
async def test__remote_admin__queues_event(action, argument, event, arguments, interaction, user_interface):
    async def get_interface(_interaction):
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        return user_interface.return_value

    user_interface.side_effect = get_interface
    await Staff.remote_admin.callback(None, interaction, action.value, argument)

    user_interface.return_value.publish_realtime_event.assert_awaited_once_with(f'remote_admin:{event}', arguments)
    interaction.followup.send.assert_awaited_once()
    assert 'embed' not in interaction.followup.send.await_args.kwargs


@pytest.mark.parametrize(
    ('action', 'argument'),
    [(RemoteAdminChoices.SELECT_MISSION, None), (RemoteAdminChoices.NOTIFY, '  '), (RemoteAdminChoices.LOCK, 'unexpected')],
)
@pytest.mark.asyncio
async def test__remote_admin__rejects_invalid_arguments(action, argument, interaction, user_interface):
    await Staff.remote_admin.callback(None, interaction, action.value, argument)

    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.await_args.kwargs['ephemeral'] is True
    user_interface.assert_not_awaited()


@pytest.mark.asyncio
async def test__remote_admin__reports_backend_denial(interaction, user_interface):
    user_interface.return_value.publish_realtime_event.side_effect = aiohttp.ClientResponseError(
        SimpleNamespace(real_url='http://backend.test/api/v1/realtime/'),
        (),
        status=403,
    )

    await Staff.remote_admin.callback(None, interaction, RemoteAdminChoices.LOCK.value)

    interaction.followup.send.assert_awaited_once()
    assert 'embed' in interaction.followup.send.await_args.kwargs
    assert interaction.followup.send.await_args.kwargs['ephemeral'] is True
