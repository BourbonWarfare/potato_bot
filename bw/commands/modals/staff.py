import logging
from enum import StrEnum
from typing import Any, cast

import discord
from discord import ui

from bw.commands.utils import get_session
from bw.embeds import failed_to_reach_bw_backend, failed_to_reach_discord
from bw.error import CannotReachBwBackend, CannotReachDiscord, ResponseError
from bw.interface import User, UserClient

logger = logging.getLogger('bw.potbot.command')


class AutoUpdateOutcome(StrEnum):
    UPDATED = 'updated'
    DEFERRED = 'deferred'
    NOT_UPDATED = 'not_updated'
    FAILED = 'failed'


AUTO_UPDATE_MESSAGES = {
    AutoUpdateOutcome.UPDATED: 'Mod updated automatically.',
    AutoUpdateOutcome.DEFERRED: 'Automatic update deferred.',
    AutoUpdateOutcome.NOT_UPDATED: 'No update was available on recheck.',
    AutoUpdateOutcome.FAILED: 'Automatic update could not be confirmed. Check before retrying.',
}


class UpdateButton(ui.Button):
    def __init__(self, workshop_id: str, parent_view: ui.LayoutView):
        super().__init__(style=discord.ButtonStyle.green, label='Update Mod', custom_id=f'update_mod{workshop_id}')
        self.workshop_id = workshop_id
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction):
        logger.debug('Getting BW session')
        # Component interactions should defer as a message update, not as a
        # separate "thinking" response. Using thinking=True creates a new
        # followup/original response, so editing it later reposts the view
        # instead of updating the message that contained the clicked button.
        await interaction.response.defer(thinking=False)
        webhook = interaction.followup
        try:
            bw_session, oauth_session = await get_session(webhook, interaction.user)
        except CannotReachBwBackend as e:
            logger.error(e)
            await webhook.send(
                f'❌ {interaction.user.mention} the mod could not be updated.', embed=failed_to_reach_bw_backend(), ephemeral=True
            )
            return
        except CannotReachDiscord as e:
            logger.error(e)
            await webhook.send(
                f'❌ {interaction.user.mention} the mod could not be updated.', embed=failed_to_reach_discord(), ephemeral=True
            )
            return

        logger.info(f'User {interaction.user.id} is updating {self.workshop_id}')
        interface = User(UserClient(bw_session=bw_session, oauth_session=oauth_session))
        try:
            await interface.update_arma_mod_by_id(int(self.workshop_id))
        except CannotReachBwBackend as e:
            logger.error(f'Failed to update mod on server: {e}')
            await webhook.send(f'❌ {interaction.user.mention} the mod could not be updated.', embed=failed_to_reach_bw_backend())
            return
        except ResponseError as e:
            await webhook.send(f'❌ {interaction.user.mention} the mod could not be updated: {e}')
            return

        self.disabled = True
        await interaction.edit_original_response(view=self.parent_view)


class UpdateModView(ui.LayoutView):
    def __init__(self, *, mod: dict[str, Any]):
        super().__init__(timeout=60 * 60)
        self.message: discord.Message | None = None

        def bytes_to_human(bytes: int) -> str:
            byte_threshold = 500
            kilobyte_threshold = 10**3
            megabyte_threshold = 9 * kilobyte_threshold * 100
            gigabyte_threshold = megabyte_threshold * 1000
            if bytes <= byte_threshold:
                return f'{bytes} bytes'
            elif bytes < megabyte_threshold:
                return f'{bytes / 10**3:.2f} kilobytes'
            elif bytes < gigabyte_threshold:
                return f'{bytes / 10**6:.2f} megabytes'
            else:
                return f'{bytes / 10**9:.2f} gigabytes'

        name = mod['title']
        workshop_id = mod['workshop_id']
        preview_url = mod['preview_url']
        bytes = int(mod['file_size_bytes'])

        text = [
            f'## **{name}** has updated.',
            f'https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}',
            f'(**{bytes_to_human(bytes)}**)',
        ]
        if 'affected_servers' in mod:
            servers = mod['affected_servers']
            if servers is None:
                server_names = 'Unknown'
            else:
                server_names = ', '.join(discord.utils.escape_markdown(server) for server in servers) or 'None'
            text.append(f'**Affected servers:** {server_names}')

        outcome = mod.get('auto_update')
        if update_message := AUTO_UPDATE_MESSAGES.get(outcome):
            text.append(update_message)

        self.text = ui.TextDisplay('\n'.join(text))

        self.preview = discord.MediaGalleryItem(media=preview_url)
        self.gallery = ui.MediaGallery(self.preview)

        self.description = ui.Container()

        container = ui.Container(self.text, self.gallery)
        if outcome not in {AutoUpdateOutcome.UPDATED, AutoUpdateOutcome.NOT_UPDATED}:
            self.update = UpdateButton(workshop_id, self)
            self.buttons = ui.ActionRow(self.update)
            container.add_item(ui.Separator())
            container.add_item(self.buttons)
        self.add_item(container)

    async def on_timeout(self):
        for item in self.walk_children():
            if hasattr(item, 'disabled'):
                cast(Any, item).disabled = True

        if self.message is None:
            return

        try:
            await self.message.edit(view=self)
        except discord.DiscordException:
            logger.warning('Failed to disable timed-out update mod view', exc_info=True)
