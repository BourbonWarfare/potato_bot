import datetime
import logging
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager

import discord
from discord import app_commands

from bw.commands.authentication import Authentication
from bw.embeds import failed_to_login, failed_to_reach_bw_backend, failed_to_reach_discord
from bw.error import (
    BwSessionExpired,
    CannotLogin,
    CannotReachBwBackend,
    CannotReachDiscord,
    DidNotLoginError,
    DiscordSessionExpired,
    LoginGuardFailed,
    NoSuchSession,
    RefreshFailed,
)
from bw.interface import User, UserClient
from bw.session.api import SessionApi
from bw.session.oauth import BwSession, OAuthSession
from bw.session.types import DiscordSnowflake
from bw.state import State
from bw.utils import levenshtein_distance

logger = logging.getLogger('bw.potbot.command')

AUTOCOMPLETE_MAX = 5


async def get_session(
    followup: discord.Webhook | discord.Thread, user: discord.User | discord.Member
) -> tuple[BwSession, OAuthSession]:
    user_id = DiscordSnowflake(user.id)

    async def show_login() -> tuple[BwSession, OAuthSession]:
        oauth_session = await Authentication(None).internal_login_oauth(followup, user_id)
        bw_session = SessionApi().get_bw_session_from_discord_id(State.state, user_id)
        return bw_session, oauth_session

    try:
        logger.info(f'Loading session for {user}')
        oauth_session = SessionApi().get_discord_session_from_discord_id(State.state, user_id)
        if oauth_session.is_expired():
            raise DiscordSessionExpired()

        bw_session = SessionApi().get_bw_session_from_discord_id(State.state, user_id)
        if bw_session.is_expired():
            raise BwSessionExpired()
    except NoSuchSession:
        logger.info(f'Session invalid for {user}, creating new one')
        bw_session, oauth_session = await show_login()
    except DiscordSessionExpired:
        logger.info(f'Discord Session expired for {user}, attempting to refresh')
        try:
            oauth_session = await SessionApi().refresh_oauth_session(State.state, oauth_session)
            bw_session = await SessionApi().login_to_backend(State.state, oauth_session)
        except (RefreshFailed, CannotLogin, NoSuchSession) as e:
            logger.info(f'Could not refresh session: {e}. Re-logging in')
            SessionApi().revoke_user_session(State.state, user_id)
            bw_session, oauth_session = await show_login()
    except BwSessionExpired:
        logger.info(f'BW Session expired for {user}, attemptign to re-login')
        oauth_session = SessionApi().get_discord_session_from_discord_id(State.state, user_id)
        try:
            bw_session = await SessionApi().login_to_backend(State.state, oauth_session)
        except (CannotLogin, NoSuchSession):
            logger.warning('Cannot login, retrying login')
            SessionApi().revoke_user_session(State.state, user_id)
            bw_session, oauth_session = await show_login()

    return bw_session, oauth_session


async def user_interface_from_interaction(interaction: discord.Interaction) -> User:
    bw_session, oauth_session = await get_session(interaction.followup, interaction.user)
    return User(UserClient(oauth_session=oauth_session, bw_session=bw_session))


async def cached_user_interface(interaction: discord.Interaction) -> User | None:
    """Use only a valid cached invoker session; autocomplete must never prompt for login."""
    user_id = DiscordSnowflake(interaction.user.id)
    api = SessionApi()
    try:
        oauth = api.get_discord_session_from_discord_id(State.state, user_id)
        backend = api.get_bw_session_from_discord_id(State.state, user_id)
    except NoSuchSession:
        logger.debug('Cannot retrive cached interface: no session')
        return None

    if oauth.is_expired():
        logger.debug('Cannot retrive cached interface: OAuth is expired')
        return None

    if backend.is_expired():
        backend = await api.login_to_backend(State.state, oauth)

    if backend.is_expired():
        logger.debug('Cannot retrive cached interface: backend is expired')
        return None
    return User(UserClient(bw_session=backend, oauth_session=oauth))


async def send_session_failure_response(
    interaction: discord.Interaction, error: CannotReachBwBackend | CannotReachDiscord
) -> None:
    logger.error(error)
    if isinstance(error, CannotReachBwBackend):
        await interaction.followup.send(embed=failed_to_reach_bw_backend(), ephemeral=True)
    else:
        await interaction.followup.send(embed=failed_to_reach_discord(), ephemeral=True)


async def arma_servers_autocomplete(_, current: str) -> list[app_commands.Choice[str]]:
    async with State.state.arma_server_cache.servers as servers:
        logger.debug('Starting autocomplete')
        start_time = time.time()
        if len(servers) == 0:
            logger.error('Could not find any configured servers')
            return []

        servers_with_distances = sorted(
            [(server, levenshtein_distance(current, server)) for server in servers], key=lambda a: a[1]
        )
        logger.debug(f'{servers_with_distances}')
        logger.debug(f'Autocomplete took {(time.time() - start_time):.4f} seconds')
        return [app_commands.Choice(name=server, value=server) for server, _ in servers_with_distances][:AUTOCOMPLETE_MAX]


async def arma_servers_autocomplete_with_all(interaction, current: str) -> list[app_commands.Choice[str]]:
    return [app_commands.Choice(name='all', value='all')] + await arma_servers_autocomplete(interaction, current)


async def groups_autocomplete(_, current: str) -> list[app_commands.Choice[str]]:
    async with State.state.group_cache.groups as groups:
        logger.debug('Starting autocomplete')
        start_time = time.time()
        if len(groups) == 0:
            logger.error('Could not find any configured groups')
            return []

        groups_with_distances = sorted([(group, levenshtein_distance(current, group)) for group in groups], key=lambda a: a[1])
        logger.debug(f'{groups_with_distances}')
        logger.debug(f'Autocomplete took {(time.time() - start_time):.4f} seconds')
        return [app_commands.Choice(name=group, value=group) for group, _ in groups_with_distances][:AUTOCOMPLETE_MAX]


def date_to_human_string(date: datetime.datetime) -> str:
    month_mapping = {
        1: 'January',
        2: 'February',
        3: 'March',
        4: 'April',
        5: 'May',
        6: 'June',
        7: 'July',
        8: 'August',
        9: 'September',
        10: 'October',
        11: 'November',
        12: 'December',
    }

    return f'{month_mapping[date.month]} {date.day} {date.year}'


@asynccontextmanager
async def login_guard(
    interaction: discord.Interaction,
    preamble: str = '',
    *,
    post_in: Sequence[discord.Thread | discord.Webhook] = [],
    post_followup: bool = True,
    post_ephemeral: bool = False,
):
    async def send_plain_failure(reason: str) -> None:
        message = f'❌ {preamble + ": " if preamble else ""}{reason}'
        for place in post_in:
            if post_ephemeral and isinstance(place, discord.Webhook):
                await place.send(message, ephemeral=True)
            else:
                await place.send(message)

    try:
        yield await get_session(interaction.followup, interaction.user)
    except CannotReachBwBackend as e:
        logger.error(e)
        await send_plain_failure('the BW server is not responding')
        if post_followup:
            await interaction.followup.send(embed=failed_to_reach_bw_backend(), ephemeral=True)
        raise LoginGuardFailed from e
    except CannotReachDiscord as e:
        logger.error(e)
        await send_plain_failure('we cannot reach Discord for OAuth')
        if post_followup:
            await interaction.followup.send(embed=failed_to_reach_discord(), ephemeral=True)
        raise LoginGuardFailed from e
    except DidNotLoginError as e:
        logger.error(e)
        await send_plain_failure('user did not login')
        if post_followup:
            await interaction.followup.send(embed=failed_to_login(), ephemeral=True)
        raise LoginGuardFailed from e
    except:
        logger.exception('Login guard failed')
        raise
