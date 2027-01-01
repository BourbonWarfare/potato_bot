import io
import logging
from collections.abc import Iterable
from enum import StrEnum
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from bw import embeds
from bw.commands.discord_utils import require_messageable_channel, require_rdp_channel
from bw.commands.mission_making import MissionMaking
from bw.commands.modals.staff import UpdateModView
from bw.commands.utils import (
    arma_servers_autocomplete,
    arma_servers_autocomplete_with_all,
    send_session_failure_response,
    user_interface_from_interaction,
)
from bw.environment import ENVIRONMENT
from bw.error import CannotReachBwBackend, CannotReachDiscord, MisconfiguredForumChannel, RefreshFailed, ResponseError
from bw.events.broker import global_event_broker
from bw.events.decoder import ServerSentEvent
from bw.state import State

logger = logging.getLogger('bw.potbot.command')


class ArmaCommand(StrEnum):
    START = 'Start'
    STOP = 'Stop'
    RESTART = 'Restart'


class UpdateChoices(StrEnum):
    MODS = 'Mods'
    SERVER = 'Server'


class RemoteAdminChoices(StrEnum):
    LOCK = 'Lock Server'
    UNLOCK = 'Unlock Server'
    SELECT_MISSION = 'Select Mission'
    MISSION_SELECT = 'Mission Select Screen'
    NOTIFY = 'Notify Players on Server'


def server_operation_error_embed(
    error: aiohttp.ClientResponseError | ResponseError,
    user: discord.abc.User,
    operation: str,
    server: str,
) -> discord.Embed:
    response = error.exception if isinstance(error, ResponseError) else error
    if response.status in {401, 403}:
        return embeds.not_permitted()
    if response.status == 404:
        return embeds.arma_server_not_found(user, server)
    if response.status == 409:
        detail = error.body.strip() if isinstance(error, ResponseError) else ''
        return embeds.arma_verification_failed(detail or response.message)
    if response.status >= 500:
        return embeds.server_management_failure(response.message)
    return embeds.failed_arma_server_operation(user, operation, server)


class Staff(commands.Cog, name='Staff Commands'):
    def __init__(self, bot):
        self.bot = bot
        global_event_broker.add_handler(self.arma_server_event_handler, namespace='arma_server', event=None)
        global_event_broker.add_handler(self.cron_event_handler, namespace='cron', event=None)
        global_event_broker.add_handler(self.monitor_event_handler, namespace='monitor', event=None)

    @app_commands.command(name='process_pending', description='Retry pending bot work. Currently retries mission thread updates.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_threads=True)
    async def process_pending(self, interaction: discord.Interaction):
        """Run saved bot work without submitting any new mission merges."""
        missions = self.bot.get_cog('Mission Making')
        try:
            if not isinstance(missions, MissionMaking):
                raise MisconfiguredForumChannel('Mission Making cog unavailable')
            forum = missions.mission_forum()
        except MisconfiguredForumChannel as err:
            logger.warning('Cannot process pending work: %s', err)
            await interaction.response.send_message('Pending work is not available right now.', ephemeral=True)
            return
        member = interaction.user
        if (
            interaction.guild_id != forum.guild.id
            or not isinstance(member, discord.Member)
            or not forum.permissions_for(member).manage_threads
        ):
            logger.info('Pending work denied: actor=%s guild=%s', member.id, interaction.guild_id)
            await interaction.response.send_message('Only staff can process pending work here.', ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            completed, remaining = await missions.process_pending_mission_threads(forum)
        except Exception as err:
            logger.warning('Could not process pending work: actor=%s error=%s', member.id, type(err).__name__)
            await interaction.followup.send("I couldn't check pending work. Please try again in a moment.", ephemeral=True)
            return
        logger.info('Processed pending mission threads: actor=%s completed=%s remaining=%s', member.id, completed, remaining)
        if not completed and not remaining:
            message = 'No pending mission thread updates.'
        else:
            message = f'Mission thread updates: {completed} finished, {remaining} still pending.'
        await interaction.followup.send(message, ephemeral=True)

    @app_commands.command(
        name='arma',
        description='Manage an ARMA server.',
    )
    @app_commands.autocomplete(server=arma_servers_autocomplete)
    @app_commands.choices(
        option=[app_commands.Choice(name=choice.value, value=choice.value) for choice in ArmaCommand],
    )
    @app_commands.describe(
        server='The server which to perform the operation on.', option='The operation you wish to perform on the server.'
    )
    async def server_management(self, interaction: discord.Interaction, server: str, option: str):
        option = ArmaCommand(option)
        logger.info(f'{interaction.user} is performing "{option}" on "{server}"')

        await interaction.response.defer()
        try:
            interface = await user_interface_from_interaction(interaction)
        except (CannotReachBwBackend, CannotReachDiscord) as e:
            await send_session_failure_response(interaction, e)
            return

        async def perform(option: str, server: str) -> dict:
            if option == ArmaCommand.START:
                return await interface.start_arma_server(server)
            elif option == ArmaCommand.STOP:
                return await interface.stop_arma_server(server)
            elif option == ArmaCommand.RESTART:
                return await interface.restart_arma_server(server)
            return {}

        try:
            response = await perform(option=option, server=server)
        except aiohttp.ClientResponseError as e:
            logger.warning(f'User {interaction.user} failed to operate on server: {e}')
            embed = server_operation_error_embed(e, interaction.user, option, server)
        except RefreshFailed as e:
            logger.error(str(e))
            raise
        except CannotReachBwBackend as e:
            logger.error(f'Failed to operate on server: {e}')
            embed = embeds.failed_to_reach_bw_backend()
        except Exception as e:
            logger.warning(f'Failed to operate on server: {e}')
            embed = embeds.failed_arma_server_operation(interaction.user, option, server)
        else:
            embed = embeds.successful_arma_server_operation(
                interaction.user,
                option,
                server,
                server_running=response.get('running', False),
                hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
            )
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name='serverstatus',
        description='Show the status of an ARMA server.',
    )
    @app_commands.autocomplete(server=arma_servers_autocomplete_with_all)
    @app_commands.describe(server='The server which to view the status of.')
    async def get_server_status(self, interaction: discord.Interaction, server: str):
        logger.info(f'{interaction.user} is checking the status of "{server}"')

        await interaction.response.defer()
        try:
            interface = await user_interface_from_interaction(interaction)
        except (CannotReachBwBackend, CannotReachDiscord) as e:
            await send_session_failure_response(interaction, e)
            return

        if server == 'all':
            servers = [server for server in await State.state.arma_server_cache.refresh()]
        else:
            servers = [server]

        embeds_to_send: list[discord.Embed] = []
        for check_server in servers:
            try:
                response = await interface.get_arma_server_status(check_server)
            except aiohttp.ClientResponseError as e:
                logger.warning(f'User {interaction.user} failed to check server status: {e}')
                if e.status == 401 or e.status == 403:
                    embeds_to_send.append(embeds.not_permitted())
                elif e.status == 404:
                    embeds_to_send.append(embeds.arma_server_not_found(interaction.user, check_server))
                elif e.status >= 500:
                    embeds_to_send.append(embeds.server_management_failure(e.message))
                else:
                    embeds_to_send.append(
                        embeds.couldnt_get_arma_server_status(
                            interaction.user,
                            check_server,
                            server_running=response.get('running', False),
                            hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
                        )
                    )
            except CannotReachBwBackend as e:
                logger.error(f'Failed to operate on server: {e}')
                embeds_to_send.append(embeds.failed_to_reach_bw_backend())
            except RefreshFailed as e:
                logger.error(str(e))
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f'Failed to operate on server: {e}')
                embeds_to_send.append(
                    embeds.couldnt_get_arma_server_status(
                        interaction.user,
                        check_server,
                        server_running=response.get('running', False),
                        hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
                    )
                )
            else:
                result = response.get('result', 'failure')
                if result == 'success':
                    embeds_to_send.append(
                        embeds.arma_server_status(
                            check_server,
                            mission=response.get('mission', 'None Selected'),
                            state=response.get('state', 'Unknown'),
                            map=response.get('map', 'None'),
                            players=response.get('players', -1),
                            max_players=response.get('max_players', -1),
                        )
                    )
                elif result == 'failure':
                    embeds_to_send.append(
                        embeds.couldnt_get_arma_server_status(
                            interaction.user,
                            check_server,
                            server_running=response.get('running', False),
                            hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
                        )
                    )
                elif result == 'unresponsive':
                    embeds_to_send.append(embeds.arma_server_unresponsive(interaction.user, server=check_server))

        await interaction.followup.send(embeds=embeds_to_send)

    @app_commands.command(
        name='update',
        description='Update an ARMA server.',
    )
    @app_commands.autocomplete(server=arma_servers_autocomplete)
    @app_commands.choices(
        update_option=[app_commands.Choice(name=choice.value, value=choice.value) for choice in UpdateChoices],
    )
    @app_commands.describe(
        server='The server which to perform the operation on.', update_option='The operation you wish to perform on the server.'
    )
    async def update_server(self, interaction: discord.Interaction, update_option: str, server: str):
        update_option = UpdateChoices(update_option)
        logger.info(f'{interaction.user} is trying to update {update_option} on "{server}"')

        await interaction.response.defer()
        try:
            interface = await user_interface_from_interaction(interaction)
        except (CannotReachBwBackend, CannotReachDiscord) as e:
            await send_session_failure_response(interaction, e)
            return

        async def perform(option: UpdateChoices, server: str) -> dict:
            if option == UpdateChoices.MODS:
                return await interface.update_arma_server_mods(server)
            elif option == UpdateChoices.SERVER:
                return await interface.update_arma_server(server)
            return {}

        embed = None
        try:
            response = await perform(option=update_option, server=server)
        except (aiohttp.ClientResponseError, ResponseError) as e:
            logger.warning(f'User {interaction.user} failed to update server: {e}')
            embed = server_operation_error_embed(e, interaction.user, update_option, server)
        except RefreshFailed as e:
            logger.warning(f'{e}. Reattempting whole method...')
            raise
        except CannotReachBwBackend as e:
            logger.error(f'Failed to operate on server: {e}')
            embed = embeds.failed_to_reach_bw_backend()
        except Exception as e:
            logger.warning(f'Failed to operate on server: {e}')
            embed = embeds.failed_arma_server_operation(interaction.user, update_option, server)
        else:
            if update_option == UpdateChoices.MODS:
                servers: dict[str, dict] = response['affected_servers']
                mods: list[dict] = response['updated_mods']
                embed_list = []
                for server_name, server_status in servers.items():
                    embed_list.append(
                        embeds.arma_server_state(
                            server_name,
                            server_running=response.get('running', False),
                            hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
                        )
                    )
                mod_update_log = []
                for mod in mods:
                    mod_update_log.append(f'{mod.get("title", "Unknown")}({mod.get("workshop_id", "No Workshop ID")})')
                mod_update_log_text = '\n'.join(mod_update_log)
                if len(mod_update_log_text) > 1900:
                    update_file = io.BytesIO(mod_update_log_text.encode('utf-8'))
                    await interaction.followup.send(
                        f'💬 {len(mods)} mods updated',
                        embeds=embed_list,
                        file=discord.File(update_file, filename='mods_updated.txt'),
                    )
                else:
                    if mod_update_log_text:
                        await interaction.followup.send(
                            f'💬 {len(mods)} mods updated\n```{mod_update_log_text}```',
                            embeds=embed_list,
                        )
                    else:
                        await interaction.followup.send(
                            '💬 No mods updated!',
                            embeds=embed_list,
                        )
            else:
                embed = embeds.successful_server_update(
                    server,
                    server_running=response.get('running', False),
                    hcs_running=[hc['running'] for hc in response.get('headless_clients', [])],
                )
        finally:
            if embed is not None:
                await interaction.followup.send(embed=embed)

    @app_commands.command(
        name='serverrpt',
        description='Retrieve RPT file for a server.',
    )
    @app_commands.autocomplete(server=arma_servers_autocomplete)
    @app_commands.describe(server='The server which to retrieve the RPT for.')
    async def get_server_rpt(self, interaction: discord.Interaction, server: str):
        logger.info(f'{interaction.user} is trying to get RPT for "{server}"')

        await interaction.response.defer()
        try:
            interface = await user_interface_from_interaction(interaction)
        except (CannotReachBwBackend, CannotReachDiscord) as e:
            await send_session_failure_response(interaction, e)
            return

        embed = None
        try:
            response, filename = await interface.get_arma_server_rpt(server)
        except aiohttp.ClientResponseError as e:
            logger.warning(f'User {interaction.user} failed to update server: {e}')
            if e.status == 401 or e.status == 403:
                embed = embeds.not_permitted()
            elif e.status == 404:
                embed = embeds.arma_server_not_found(interaction.user, server)
            else:
                embed = embeds.failed_to_get_rpt(server, e.message)
        except RefreshFailed as e:
            logger.warning(f'{e}. Reattempting whole method...')
            raise
        except CannotReachBwBackend as e:
            logger.error(f'Failed to operate on server: {e}')
            embed = embeds.failed_to_reach_bw_backend()
        except Exception as e:
            logger.warning(f'Failed to operate on server: {e}')
            embed = embeds.failed_to_get_rpt(server, str(e))
        else:
            rpt_file = io.BytesIO(response.encode('utf-8'))
            if not filename:
                filename = f'{server}_latest.rpt'
            await interaction.followup.send(f'💬 Latest RPT for {server}', file=discord.File(rpt_file, filename=filename))
        finally:
            if embed is not None:
                await interaction.followup.send(embed=embed)

    @app_commands.command(
        name='remote_admin',
        description='Control the main ARMA server remotely.',
    )
    @app_commands.choices(
        command=[app_commands.Choice(name=choice.value, value=choice.value) for choice in RemoteAdminChoices],
    )
    @app_commands.describe(
        command='The command to run on the ARMA server', argument='Message for Notify, or mission name for Select Mission'
    )
    async def remote_admin(self, interaction: discord.Interaction, command: str, argument: str | None = None):
        action = RemoteAdminChoices(command)
        event, field = {
            RemoteAdminChoices.LOCK: ('lock', None),
            RemoteAdminChoices.UNLOCK: ('unlock', None),
            RemoteAdminChoices.SELECT_MISSION: ('select_mission', 'mission'),
            RemoteAdminChoices.MISSION_SELECT: ('mission_browser', None),
            RemoteAdminChoices.NOTIFY: ('notify', 'message'),
        }[action]
        argument = argument.strip() if argument is not None else ''
        arguments: dict[str, str] = {}
        if field is not None:
            if not argument:
                label = 'a message' if field == 'message' else 'a mission name'
                await interaction.response.send_message(f'{action.value} requires {label}.', ephemeral=True)
                return
            arguments[field] = argument
        elif argument:
            await interaction.response.send_message(f'{action.value} does not take an argument.', ephemeral=True)
            return

        logger.info(f'{interaction.user} is requesting "{action}" via remote admin')
        await interaction.response.defer(ephemeral=True)
        try:
            interface = await user_interface_from_interaction(interaction)
        except (CannotReachBwBackend, CannotReachDiscord) as e:
            await send_session_failure_response(interaction, e)
            return

        try:
            await interface.publish_realtime_event(f'remote_admin:{event}', arguments)
        except aiohttp.ClientResponseError as e:
            logger.warning(f'Remote admin request "{action}" failed for {interaction.user}: {e}')
            if e.status in {401, 403}:
                embed = embeds.not_permitted()
            else:
                embed = embeds.server_management_failure(f'The backend rejected the request (HTTP {e.status}).')
        except CannotReachBwBackend:
            embed = embeds.failed_to_reach_bw_backend()
        else:
            await interaction.followup.send(f'Queued: {action.value}.', ephemeral=True)
            return

        await interaction.followup.send(embed=embed, ephemeral=True)

    async def arma_server_event_handler(self, event: ServerSentEvent):
        channels_to_post = [
            require_messageable_channel(self.bot, ENVIRONMENT.command_channel_id(), 'command_channel_id'),
        ]
        if event.event == 'started':
            result: dict[str, Any] = event.data.get('result', {})
            server_running: bool = result.get('running', False)
            hcs_running: Iterable[bool] = (hc['running'] for hc in result.get('headless_clients', []))
            for channel in channels_to_post:
                await channel.send(
                    embed=embeds.server_event_with_status('started', event.data['server'], server_running, hcs_running)
                )
        elif event.event == 'stopped':
            result: dict[str, Any] = event.data.get('result', {})
            server_running: bool = result.get('running', False)
            hcs_running: Iterable[bool] = (hc['running'] for hc in result.get('headless_clients', []))
            for channel in channels_to_post:
                await channel.send(
                    embed=embeds.server_event_with_status('stopped', event.data['server'], server_running, hcs_running)
                )
        elif event.event == 'restarted':
            result: dict[str, Any] = event.data.get('result', {})
            server_running: bool = result.get('running', False)
            hcs_running: Iterable[bool] = (hc['running'] for hc in result.get('headless_clients', []))
            for channel in channels_to_post:
                await channel.send(
                    embed=embeds.server_event_with_status('restarted', event.data['server'], server_running, hcs_running)
                )
        elif event.event == 'updated':
            for channel in channels_to_post:
                await channel.send(embed=embeds.server_event('updated', event.data['server']))
        elif event.event == 'deployed_mods':
            mods: list[str] = event.data.get('mods', [])
            for channel in channels_to_post:
                await channel.send(embed=embeds.server_event_with_mods('deploy mods', event.data['server'], mods))
        elif event.event == 'deployed_keys':
            for channel in channels_to_post:
                await channel.send(embed=embeds.server_event('deploy keys', event.data['server']))
        elif event.event == 'found out of date mods':
            mod_channel = require_messageable_channel(self.bot, ENVIRONMENT.tech_channel_id(), 'tech_channel_id')
            to_send = [UpdateModView(mod=mod) for mod in event.data['mods']]
            for view in to_send:
                view.message = await mod_channel.send(view=view)

    async def cron_event_handler(self, event: ServerSentEvent):
        if event.event == 'run':
            channels_to_post = [
                require_messageable_channel(self.bot, ENVIRONMENT.cron_channel_id(), 'cron_channel_id'),
            ]
            logger.info(f'Posting cron run for {event.data["cron"]}')
            for channel in channels_to_post:
                await channel.send(embed=embeds.cron_run(event.data['cron']))

    async def monitor_event_handler(self, event: ServerSentEvent):
        if event.event == 'connection':
            rdp_channel = require_rdp_channel(self.bot, ENVIRONMENT.rdp_channel_id(), 'rdp_channel_id')

            action = event.data['action']
            ip = event.data['source_ip']
            if action == 'disconnect':
                await rdp_channel.send('Remote Desktop is free')
                await rdp_channel.edit(name='rdc-🟢', reason='Automatic through RDP disconnect')
            elif action == 'authentication_success':
                await rdp_channel.send(f'Remote Desktop is in use by {ip}')
                await rdp_channel.edit(name='rdc-🔴', reason='Automatic through RDP connect')
