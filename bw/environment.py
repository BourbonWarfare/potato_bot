import datetime
import logging
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

import discord

from bw.error import ConfigurationKeyNotPresent
from bw.settings import GLOBAL_CONFIGURATION as GC

logger = logging.getLogger('bw')


def config_fetch(entry: str, type_converter: type = str, require: bool = True) -> Callable:
    def decorator(func: Callable[[str], str]) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            try:
                if require:
                    GC.require(entry)
                return type_converter(cast(Any, func)(*args, **kwargs, key=entry))
            except ConfigurationKeyNotPresent as e:
                logger.error(f'Configuration entry "{entry}" not present in configuration.')
                raise e
            except ValueError as e:
                logger.error(f'Configuration entry "{entry}" is not of type {type_converter.__name__}.')
                raise e

        return wrapper

    return decorator


class Environment:
    @config_fetch('backend_secret')
    def backend_bot_token(self, key: str) -> str:
        return GC[key]

    @config_fetch('discord_token')
    def discord_token(self, key: str) -> str:
        return GC[key]

    @config_fetch('session_reminder_emoji', str)
    def session_reminder_emoji_name(self, key: str) -> str:
        return GC[key]

    @config_fetch('orientation_role_id', int)
    def orientor_role(self, key: str) -> int:
        return GC[key]

    @config_fetch('awaiting_orientation_role_id', int)
    def awaiting_orientation_role(self, key: str) -> int:
        return GC[key]

    @config_fetch('recruit_role_id', int)
    def recruit_role(self, key: str) -> int:
        return GC[key]

    @config_fetch('member_role_id', int)
    def member_role(self, key: str) -> int:
        return GC[key]

    @config_fetch('recruitment_channel_id', int)
    def recruitment_channel(self, key: str) -> int:
        return GC[key]

    @config_fetch('mission_forum_id', int)
    def mission_forum_id(self, key: str) -> int:
        return GC[key]

    def mission_merged_tag_id(self) -> int | None:
        value = GC.get('mission_merged_tag_id')
        return int(value) if value else None

    def mission_merge_enabled(self) -> bool:
        return (GC.get('mission_merge_enabled') or '').strip().lower() in ('true', '1')

    @config_fetch('arma_channel_id', int)
    def arma_channel_id(self, key: str) -> int:
        return GC[key]

    @config_fetch('tech_channel_id', int)
    def tech_channel_id(self, key: str) -> int:
        return GC[key]

    @config_fetch('command_channel_id', int)
    def command_channel_id(self, key: str) -> int:
        return GC[key]

    @config_fetch('rdp_channel_id', int)
    def rdp_channel_id(self, key: str) -> int:
        return GC[key]

    @config_fetch('cron_channel_id', int)
    def cron_channel_id(self, key: str) -> int:
        return GC[key]

    @config_fetch('backend_address', str, require=False)
    def backend_address(self, key: str) -> str:
        return GC.get(key, 'localhost')

    @config_fetch('backend_port', int)
    def backend_port(self, key: str) -> int:
        return GC[key]

    @config_fetch('discord_client_id', str)
    def discord_client_id(self, key: str) -> str:
        return GC[key]

    @config_fetch('discord_client_secret', str)
    def discord_client_secret(self, key: str) -> str:
        return GC[key]

    @config_fetch('discord_api_url', str)
    def discord_api_url(self, key: str) -> str:
        return GC[key].strip('/')

    def discord_oauth_redirect_uri(self) -> str:
        raise NotImplementedError()

    def db_connection(self) -> str:
        db_driver = GC.require('db_driver').get()
        assert isinstance(db_driver, str)
        if db_driver.split('+')[0] == 'sqlite':
            db_filepath = GC.require('db_filepath').get()
            return f'{db_driver}:///{db_filepath}'
        else:
            db_username, db_password, db_address = GC.require('db_username', 'db_password', 'db_address').get()
            return f'{db_driver}://{db_username}:{db_password}@{db_address}'

    def local_session_time(self) -> datetime.timedelta:
        return datetime.timedelta(hours=int(GC.get('local_session_time', 12 + 7)))

    def embed_colour_member(self) -> discord.Color:
        return discord.Color.from_str('0xdb1414')

    def embed_colour_staff(self) -> discord.Color:
        return discord.Color.blue()

    def db_echo(self) -> bool:
        raise NotImplementedError()


class Local(Environment):
    def db_echo(self) -> bool:
        return True


class Test(Environment):
    def db_echo(self) -> bool:
        return False

    def discord_oauth_redirect_uri(self):
        return 'https://staging.bourbonwarfare.com/auth/login/discord/bot'


class Production(Environment):
    def db_echo(self) -> bool:
        return False

    def discord_oauth_redirect_uri(self):
        return 'https://hub.bourbonwarfare.com/auth/login/discord/bot'


if GC.get('environment', 'local') == 'prod':
    logger.info('Using production environment')
    ENVIRONMENT = Production()
elif GC.get('environment', 'local') == 'test':
    logger.info('Using staging environment')
    ENVIRONMENT = Test()
else:
    logger.info('Using local environment')
    ENVIRONMENT = Local()
