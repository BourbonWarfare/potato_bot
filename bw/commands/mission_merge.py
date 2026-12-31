import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import cast
from urllib.parse import urlencode, urljoin

import discord
from aiohttp import ClientResponseError

from bw.discord.api import ReconciledThread
from bw.environment import ENVIRONMENT
from bw.error import CannotLogin, NoSuchSession, RefreshFailed
from bw.interface import User, server_url
from bw.missions.types import MissionUuid
from bw.state import State

logger = logging.getLogger('bw.potbot.command')


def _mission_link(server: str, uuid: MissionUuid) -> str:
    path = f'/missions/{uuid}?{urlencode({"server": server})}'
    try:
        return urljoin(ENVIRONMENT.discord_oauth_redirect_uri(), path)
    except NotImplementedError:
        return server_url(path)


def _rejection(error: ClientResponseError) -> str | None:
    if error.status == 404 and error.headers and 'text/html' in error.headers.get('Content-Type', ''):
        return 'The backend merge endpoint is not available yet. Ask an operator to check the deployment.'
    return {
        400: 'The backend rejected the request. Check the server and select two distinct mission UUIDs.',
        401: 'Your login expired. Run the command again to sign in.',
        403: 'The backend denied the merge. You must own both missions or have its mission-merge role grant.',
        404: 'A source mission is unavailable on that server. Check both UUIDs and the selected server.',
        405: 'The backend merge endpoint is not available yet. Ask an operator to check the deployment.',
        409: (
            'The backend found a conflict. Both missions must still be active and have the same recorded uploader '
            'and mission type.'
        ),
    }.get(error.status)


class MissionMergeView(discord.ui.View):
    """Only the invoker can spend this confirmation, and it sends at most one POST."""

    def __init__(
        self,
        actor_id: int,
        interface: User,
        server: str,
        first: MissionUuid,
        second: MissionUuid,
        ready: Callable[[discord.Interaction], Awaitable[bool]],
        reconcile: Callable[[str, MissionUuid], Awaitable[ReconciledThread]],
    ):
        super().__init__(timeout=90)
        self.actor_id = actor_id
        self.interface = interface
        self.server = server
        self.sources = [first, second]
        self.ready = ready
        self.reconcile = reconcile
        self.message: discord.WebhookMessage | None = None
        self._claimed = False
        self._deadline = monotonic() + 90

    def _close(self) -> None:
        self._claimed = True
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                cast(discord.ui.Button, child).disabled = True
        self.stop()

    async def _claim(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor_id:
            await interaction.response.send_message(
                'Only the person who requested this merge can confirm or cancel.', ephemeral=True
            )
            return False
        if self._claimed or monotonic() >= self._deadline:
            await interaction.response.send_message('This confirmation has expired or has already been used.', ephemeral=True)
            return False
        self._close()  # Claim the click before the first await that can yield to another click.
        return True

    async def on_timeout(self) -> None:
        if self._claimed:
            return
        self._close()
        if self.message is not None:
            try:
                await self.message.edit(content='Merge confirmation expired. No merge was requested.', view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label='Cancel', style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._claim(interaction):
            await interaction.response.edit_message(content='Merge cancelled. No merge was requested.', view=self)

    @discord.ui.button(label='Confirm merge', style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        await interaction.response.edit_message(view=self)
        try:
            ready = await self.ready(interaction)
        except Exception as err:
            logger.warning('Could not verify merge forum before POST (%s)', type(err).__name__)
            ready = False
        if not ready:
            await interaction.followup.send(
                'Mission merging is disabled or the forum tag is no longer configured.', ephemeral=True
            )
            return
        try:
            result = await self.interface.merge_missions(self.server, self.sources)
        except ClientResponseError as err:
            reason = _rejection(err)
            if reason is not None:
                logger.info(
                    'Mission merge rejected (%s): actor=%s server=%s sources=%s',
                    err.status,
                    self.actor_id,
                    self.server,
                    self.sources,
                )
                await interaction.followup.send(reason, ephemeral=True)
                return
            await self._unknown_outcome(interaction, err)
            return
        except (CannotLogin, NoSuchSession, RefreshFailed):
            await interaction.followup.send('Could not refresh your login. Run the command again to sign in.', ephemeral=True)
            return
        except Exception as err:
            await self._unknown_outcome(interaction, err)
            return

        logger.info(
            'Missions merged: actor=%s server=%s sources=%s canonical=%s',
            self.actor_id,
            self.server,
            self.sources,
            result.mission_uuid,
        )
        canonical = result.mission_uuid
        thread_link = ''
        pending = True
        try:
            reconciled = await self.reconcile(self.server, canonical)
            pending = reconciled.pending or reconciled.thread is None
            if reconciled.thread is not None:
                thread_link = f' · [Discord thread]({reconciled.thread.jump_url})'
        except Exception as err:
            logger.warning(
                'Mission merge cleanup pending: server=%s canonical=%s (%s)', self.server, canonical, type(err).__name__
            )
        label = 'Missions merged; Discord thread cleanup pending.' if pending else 'Missions merged.'
        await interaction.followup.send(
            f'{label} [{canonical}]({_mission_link(self.server, canonical)}) ({result.iteration_count} iterations){thread_link}',
            ephemeral=True,
        )

    async def _unknown_outcome(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.warning(
            'Unknown merge outcome: actor=%s server=%s sources=%s (%s)',
            self.actor_id,
            self.server,
            self.sources,
            type(error).__name__,
        )
        note = (
            'The merge outcome is unknown. I did not retry. '
            'Ask an operator to check lineage for both source UUIDs before trying again.'
        )
        try:
            reader = User(State.state.api_client)
            first, second = await asyncio.gather(*(reader.merge_lineage(self.server, uuid) for uuid in self.sources))
            if first.mission_uuid == second.mission_uuid:
                current = first.mission_uuid
                note = (
                    f'Both sources now resolve to [{current}]({_mission_link(self.server, current)}). '
                    'They were merged, but I cannot confirm which request did it. I did not retry.'
                )
        except Exception:
            pass  # A read failure is not evidence that the merge failed.
        await interaction.followup.send(note, ephemeral=True)
