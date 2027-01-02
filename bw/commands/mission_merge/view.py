import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import cast

import discord
from aiohttp import ClientResponseError

from bw.commands.mission_merge.messages import (
    MERGE_UNAVAILABLE,
    MERGE_UNCERTAIN,
    SIGN_IN_AGAIN,
    THREADS_PENDING,
    merge_rejection,
    mission_link,
)
from bw.discord.api import ReconciledThread
from bw.error import CannotLogin, NoSuchSession, RefreshFailed, ResponseError
from bw.interface import User
from bw.missions.types import MissionUuid
from bw.state import State

logger = logging.getLogger('bw.potbot.command')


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
            logger.exception('Could not verify merge forum before POST (%s)', type(err).__name__)
            ready = False
        if not ready:
            await interaction.followup.send(MERGE_UNAVAILABLE, ephemeral=True)
            return
        try:
            result = await self.interface.merge_missions(self.server, self.sources)
        except (ClientResponseError, ResponseError) as err:
            response = err.exception if isinstance(err, ResponseError) else err
            rejection = merge_rejection(response, err.body if isinstance(err, ResponseError) else '')
            if rejection is not None:
                message, reason = rejection
                logger.info(
                    'Mission merge rejected: status=%s reason=%s actor=%s server=%s sources=%s',
                    response.status,
                    reason,
                    self.actor_id,
                    self.server,
                    self.sources,
                )
                await interaction.followup.send(message, ephemeral=True)
                return
            await self._unknown_outcome(interaction, response)
            return
        except (CannotLogin, NoSuchSession, RefreshFailed) as err:
            logger.exception('Merge sign-in failed: actor=%s server=%s (%s)', self.actor_id, self.server, type(err).__name__)
            await interaction.followup.send(SIGN_IN_AGAIN, ephemeral=True)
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
            logger.exception(
                'Mission merge cleanup pending: server=%s canonical=%s (%s)', self.server, canonical, type(err).__name__
            )
        label = THREADS_PENDING if pending else 'Missions merged.'
        await interaction.followup.send(
            f'{label} [{canonical}]({mission_link(self.server, canonical)}) ({result.iteration_count} iterations){thread_link}',
            ephemeral=True,
        )

    async def _unknown_outcome(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.warning(
            'Unknown merge outcome: actor=%s server=%s sources=%s error=%s status=%s',
            self.actor_id,
            self.server,
            self.sources,
            type(error).__name__,
            getattr(error, 'status', None),
        )
        note = MERGE_UNCERTAIN
        try:
            reader = User(State.state.api_client)
            first, second = await asyncio.gather(*(reader.merge_lineage(self.server, uuid) for uuid in self.sources))
            if first.mission_uuid == second.mission_uuid:
                current = first.mission_uuid
                note = (
                    f'The missions are already together: [View merged mission]({mission_link(self.server, current)}). '
                    "I can't tell whether this request merged them."
                )
        except Exception as err:
            logger.exception(
                'Could not check merge lineage: server=%s sources=%s (%s)', self.server, self.sources, type(err).__name__
            )
        await interaction.followup.send(note, ephemeral=True)
