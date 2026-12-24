import asyncio
import logging
import random

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from bw.embeds import (
    already_logged_in,
    failed_to_login_with_discord,
    failed_to_reach_bw_backend,
    failed_to_reach_discord,
    logged_in_with_discord,
    login_with_discord,
)
from bw.error import CannotLogin, CannotReachBwBackend, CannotReachDiscord, DidNotLoginError, NoSuchSession
from bw.interface import Interface
from bw.session.api import SessionApi
from bw.session.oauth import OAuthSession
from bw.session.types import DiscordSnowflake
from bw.state import State

logger = logging.getLogger('bw.potbot.command')


class Authentication(commands.Cog, name='Authentication'):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name='login',
        description='Login to POTBOT with Discord.',
    )
    async def login_oauth(self, interaction: discord.Interaction):
        try:
            discord_session = SessionApi().get_discord_session_from_discord_id(State.state, DiscordSnowflake(interaction.user.id))
        except NoSuchSession:
            pass
        else:
            if not discord_session.is_expired():
                await interaction.response.send_message(embed=already_logged_in(), ephemeral=True)
                return

        try:
            await interaction.response.defer(ephemeral=True)
            await self.internal_login_oauth(interaction.followup, DiscordSnowflake(interaction.user.id))
        except (CannotLogin, DidNotLoginError) as e:
            logger.info(e)
            await interaction.followup.send(embed=failed_to_login_with_discord(), ephemeral=True)
        except CannotReachBwBackend as e:
            logger.error(e)
            await interaction.followup.send(embed=failed_to_reach_bw_backend(), ephemeral=True)
            return
        except CannotReachDiscord as e:
            logger.error(e)
            await interaction.followup.send(embed=failed_to_reach_discord(), ephemeral=True)
            return
        else:
            logger.info('successfully logged in')
            await interaction.followup.send(embed=logged_in_with_discord(), ephemeral=True)

    async def internal_login_oauth(self, followup: discord.Webhook | discord.Thread, user_id: DiscordSnowflake) -> OAuthSession:
        logger.info(f'Attempting new login for {user_id}')
        interface = Interface()
        try:
            state, timeout_seconds = await interface.auth_start_discord_attempt()
            async with asyncio.timeout(timeout_seconds):
                embed = login_with_discord(state)
                if isinstance(followup, discord.Webhook):
                    await followup.send(embed=embed, ephemeral=followup.type == discord.WebhookType.application)
                else:
                    await followup.send(embed=embed)

                poll_delay = 1.0
                while True:
                    # Stagger even the first poll so simultaneous logins don't bunch up.
                    await asyncio.sleep(random.uniform(0.75 * poll_delay, poll_delay))
                    try:
                        access_code = (await interface.auth_get_access_code(state))['access_code']
                    except DidNotLoginError:
                        poll_delay = min(poll_delay * 2, 9.0)
                    else:
                        break
        except TimeoutError as e:
            raise DidNotLoginError() from e
        except aiohttp.ClientResponseError as e:
            raise CannotLogin(str(e)) from e

        logger.info('Starting OAuth session with access code')
        return await SessionApi().start_oauth_session(State.state, discord_id=user_id, access_code=access_code)
