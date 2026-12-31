import logging
from collections import Counter

import discord
from aiohttp import ClientResponseError
from discord import ForumChannel, app_commands
from discord.ext import commands

from bw.commands.mission_merge.messages import MERGE_UNAVAILABLE, SIGN_IN_AGAIN
from bw.commands.mission_merge.view import MissionMergeView
from bw.commands.modals.mission_making import MissionUploadModal
from bw.commands.utils import arma_servers_autocomplete, cached_user_interface, user_interface_from_interaction
from bw.discord.api import DiscordApi, ReconciledThread, merged_tag, pending_reconciliations, queue_reconciliation
from bw.embeds import cannot_upload_no_servers, get_bwmf
from bw.embeds import iteration_information as iteration_information_embed
from bw.environment import ENVIRONMENT
from bw.error import ConfigurationKeyNotPresent, MisconfiguredForumChannel, NoServersToUploadTo
from bw.events.broker import global_event_broker
from bw.events.decoder import ServerSentEvent
from bw.interface import User
from bw.missions.types import IterationUuid, MissionUuid
from bw.state import State

logger = logging.getLogger('bw.potbot.command')


async def _server_name(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    async with State.state.arma_server_cache.servers as servers:
        if value in servers:
            return value
        matches = [server for server in servers if server.casefold() == value.casefold()]
        return matches[0] if len(matches) == 1 else None


class MissionMaking(commands.Cog, name='Mission Making'):
    mission_thread = app_commands.Group(name='mission_thread', description='Manage mission forum threads')

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.threads = DiscordApi()
        global_event_broker.add_handler(self.mission_event_handler, namespace='mission', event=None)

    @app_commands.command(name='bwmf', description='Download the latest Mission Framework')
    async def get_bwmf(self, interaction: discord.Interaction):
        logger.info(f'{interaction.user} requested the BWMF download link.')
        await interaction.response.send_message(embed=get_bwmf())

    @app_commands.command(name='upload', description='Upload a mission to the selected server')
    async def upload(self, interaction: discord.Interaction):
        try:
            modal = await MissionUploadModal.new()
        except NoServersToUploadTo as e:
            logger.error(f'{interaction.user} cannot upload a mission: {e}')
            await interaction.response.send_message(embed=cannot_upload_no_servers())
        else:
            await interaction.response.send_modal(modal)

    def _forum(self) -> ForumChannel:
        try:
            forum_id = ENVIRONMENT.mission_forum_id()
        except (ConfigurationKeyNotPresent, ValueError, TypeError) as err:
            raise MisconfiguredForumChannel('The mission forum ID is invalid') from err
        channel = self.bot.get_channel(forum_id)
        if not isinstance(channel, ForumChannel):
            raise MisconfiguredForumChannel(f'Channel {forum_id} is not a mission forum')
        return channel

    def _merge_unavailable(self, interaction: discord.Interaction) -> str | None:
        if not ENVIRONMENT.mission_merge_enabled():
            return 'merge command disabled'
        if interaction.guild_id is None:
            return 'requested outside a guild'
        try:
            forum = self._forum()
        except MisconfiguredForumChannel as err:
            return str(err)
        if interaction.guild_id != forum.guild.id:
            return f'wrong guild for mission forum {forum.id}'
        if merged_tag(forum) is None:
            return f'missing or invalid merge tag for forum {forum.id}'
        return None

    def _merge_ready(self, interaction: discord.Interaction) -> bool:
        return self._merge_unavailable(interaction) is None

    async def _confirm_ready(self, interaction: discord.Interaction) -> bool:
        unavailable = self._merge_unavailable(interaction)
        if unavailable is not None:
            logger.info(
                'Merge confirmation blocked: actor=%s guild=%s reason=%s', interaction.user.id, interaction.guild_id, unavailable
            )
            return False
        forum = self._forum()
        try:
            current = await forum.guild.fetch_channel(forum.id)
        except discord.HTTPException as err:
            logger.warning('Could not verify mission forum %s before merge: Discord status=%s', forum.id, err.status)
            return False
        if not isinstance(current, ForumChannel) or current.guild.id != interaction.guild_id or merged_tag(current) is None:
            logger.warning('Live channel %s is not the expected forum or no longer has the configured merge tag', forum.id)
            return False
        return True

    async def reconcile_merge(self, server: str, uuid: MissionUuid) -> ReconciledThread:
        try:
            forum = self._forum()
        except MisconfiguredForumChannel:
            # Save work even when the forum is unavailable.
            queue_reconciliation(State.state, server, uuid)
            raise
        return await self.threads.reconcile(State.state, forum, server, uuid)

    @mission_thread.command(name='merge', description='Merge two missions and archive their old discussion threads')
    async def merge(self, interaction: discord.Interaction, server: str, first: str, second: str):
        """Confirm an ordered merge before submitting it with the invoker's backend session."""
        unavailable = self._merge_unavailable(interaction)
        if unavailable is not None:
            logger.info(
                'Merge command blocked: actor=%s guild=%s reason=%s', interaction.user.id, interaction.guild_id, unavailable
            )
            await interaction.response.send_message(MERGE_UNAVAILABLE, ephemeral=True)
            return
        try:
            primary, other = MissionUuid(first.strip()), MissionUuid(second.strip())
        except ValueError:
            logger.info('Merge command input rejected: actor=%s reason=invalid mission UUID', interaction.user.id)
            await interaction.response.send_message(
                'Choose both missions from the suggestions, or paste their mission IDs.', ephemeral=True
            )
            return
        selected = await _server_name(server)
        if selected is None or primary == other:
            logger.info(
                'Merge command input rejected: actor=%s reason=%s',
                interaction.user.id,
                'unknown server' if selected is None else 'duplicate mission UUID',
            )
            await interaction.response.send_message('Choose a server and two different missions.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            interface = await user_interface_from_interaction(interaction)
        except Exception as err:
            logger.info('Could not load merge login for Discord user %s (%s)', interaction.user.id, type(err).__name__)
            await interaction.followup.send(f"I couldn't sign you in. {SIGN_IN_AGAIN}", ephemeral=True)
            return
        try:
            if not await interface.mission_merge_available():
                logger.warning('Backend did not advertise the merge POST: server=%s', selected)
                await interaction.followup.send(MERGE_UNAVAILABLE, ephemeral=True)
                return
        except Exception as err:
            logger.warning(
                'Could not check backend merge endpoint: server=%s error=%s status=%s',
                selected,
                type(err).__name__,
                getattr(err, 'status', None),
            )
            await interaction.followup.send(MERGE_UNAVAILABLE, ephemeral=True)
            return

        async def title(uuid: MissionUuid) -> str:
            try:
                info = await interface.mission_information(uuid, server=selected)
                return discord.utils.escape_markdown(info.title)[:300] or '(Untitled)'
            except ClientResponseError as err:
                logger.info('Could not read title for %s/%s: status=%s', selected, uuid, err.status)
                if err.status in (403, 404, 409):
                    return '(Title unavailable)'
                raise

        try:
            first_title, second_title = await title(primary), await title(other)
        except Exception as err:
            logger.info('Could not read mission titles for %s/%s, %s (%s)', selected, primary, other, type(err).__name__)
            await interaction.followup.send("I couldn't load the mission details. Please try again in a moment.", ephemeral=True)
            return
        view = MissionMergeView(
            interaction.user.id, interface, selected, primary, other, self._confirm_ready, self.reconcile_merge
        )
        view.message = await interaction.followup.send(
            f'Merge these missions on `{selected}`?\n'
            f'**First (keeps its mission details):** {first_title} (`{primary}`)\n'
            f'**Second:** {second_title} (`{other}`)\n\n'
            'This combines and renumbers both histories. A new thread will link to the old threads, '
            'which will be archived, locked and tagged. This cannot be undone with a command.',
            view=view,
            ephemeral=True,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @merge.autocomplete('server')
    async def _server_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await arma_servers_autocomplete(interaction, current) if self._merge_ready(interaction) else []

    @merge.autocomplete('first')
    async def _first_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._choices(interaction, current, second=False)

    @merge.autocomplete('second')
    async def _second_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._choices(interaction, current, second=True)

    async def _choices(self, interaction: discord.Interaction, query: str, *, second: bool) -> list[app_commands.Choice[str]]:
        if not self._merge_ready(interaction):
            return []
        server = getattr(interaction.namespace, 'server', None)
        first = getattr(interaction.namespace, 'first', None) if second else None
        if not isinstance(server, str) or (second and not isinstance(first, str)):
            return []
        try:
            primary = MissionUuid(first.strip()) if first is not None else None
            interface = cached_user_interface(interaction)
            selected = await _server_name(server) if interface is not None else None
            if selected is None or interface is None:
                return []
            results = (await interface.merge_candidates(selected, query, first=primary))[:25]
        except Exception as err:
            logger.debug('Could not autocomplete mission merge (%s)', type(err).__name__)
            return []
        titles = Counter(item.title for item in results)
        dates = Counter((item.title, item.creation_date.date()) for item in results)
        choices = []
        for item in results:
            suffix = ''
            if titles[item.title] > 1:
                day = item.creation_date.date()
                suffix = f' · {day}'
                if dates[item.title, day] > 1:
                    suffix += f' · {str(item.mission_uuid)[-8:]}'
            title = item.title or '(Untitled)'
            choices.append(app_commands.Choice(name=title[: 100 - len(suffix)] + suffix, value=str(item.mission_uuid)))
        return choices

    @commands.Cog.listener('on_ready')
    async def resume_mission_threads(self) -> None:
        """Retry persisted reconciliation work after startup or reconnect."""
        for server, uuid in pending_reconciliations(State.state):
            try:
                await self.reconcile_merge(server, uuid)
            except Exception as err:
                logger.warning('Pending mission thread recovery for %s/%s (%s)', server, uuid, type(err).__name__)

    async def mission_event_handler(self, event: ServerSentEvent) -> None:
        """Use the bot's read session and current lineage, not Discord actions embedded in an SSE event."""
        if event.event == 'merged':
            server, uuid = event.data['server'], MissionUuid(event.data['mission_uuid'])
            try:
                await self.reconcile_merge(server, uuid)
            except Exception as err:
                logger.warning('Mission merge thread cleanup pending for %s/%s (%s)', server, uuid, type(err).__name__)
        elif event.event in ('uploaded', 'reviewed'):
            channel = self._forum()
            iteration = await User(State.state.api_client).iteration_information(IterationUuid(event.data['iteration']))
            async with self.threads.mission_thread_for_iteration(State.state, channel, iteration) as thread:
                if event.event == 'uploaded':
                    await thread.send(embed=iteration_information_embed(iteration))
                else:
                    await thread.send(f'📝 A new test review was submitted for iteration #{iteration.iteration}.')
        elif event.event == 'cosigned':
            # This event doesn't include an iteration UUID.
            logger.debug('Skipping mission:cosigned event %s: lookup not implemented', event.id)
        else:
            logger.debug('Ignoring unhandled mission event "%s" (%s)', event.event, event.id)
