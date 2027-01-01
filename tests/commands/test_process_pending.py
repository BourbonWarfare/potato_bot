from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bw.commands.mission_making import MissionMaking
from bw.commands.staff import Staff


class Member:
    id = 123


@pytest.fixture
def staff_command(mocker):
    mocker.patch('bw.commands.staff.discord.Member', Member)
    mocker.patch('bw.commands.staff.global_event_broker')
    forum = SimpleNamespace(
        guild=SimpleNamespace(id=42), permissions_for=MagicMock(return_value=SimpleNamespace(manage_threads=True))
    )
    missions = MagicMock(spec=MissionMaking)
    missions.mission_forum.return_value = forum
    missions.process_pending_mission_threads = AsyncMock(return_value=(0, 0))
    bot = SimpleNamespace(get_cog=MagicMock(return_value=missions))
    interaction = SimpleNamespace(user=Member(), guild_id=42, response=AsyncMock(), followup=AsyncMock())
    return Staff(bot), interaction, missions, forum


@pytest.mark.asyncio
@pytest.mark.parametrize('guild, permitted', [(None, True), (100, True), (42, False)])
async def test__process_pending__requires_forum_staff(staff_command, guild, permitted):
    cog, interaction, missions, forum = staff_command
    interaction.guild_id = guild
    forum.permissions_for.return_value.manage_threads = permitted
    await Staff.process_pending.callback(cog, interaction)
    missions.process_pending_mission_threads.assert_not_awaited()
    interaction.response.defer.assert_not_awaited()
    assert 'staff' in interaction.response.send_message.await_args.args[0]
    assert interaction.response.send_message.await_args.kwargs['ephemeral']


@pytest.mark.asyncio
@pytest.mark.parametrize('result, message', [((0, 0), 'No pending'), ((2, 1), '2 finished, 1 still pending')])
async def test__process_pending__reports_mission_thread_progress(staff_command, result, message):
    cog, interaction, missions, forum = staff_command
    missions.process_pending_mission_threads.return_value = result
    await Staff.process_pending.callback(cog, interaction)
    assert Staff.process_pending.name == 'process_pending'
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    missions.process_pending_mission_threads.assert_awaited_once_with(forum)
    assert message in interaction.followup.send.await_args.args[0]
    assert interaction.followup.send.await_args.kwargs['ephemeral']
