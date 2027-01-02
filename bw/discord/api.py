import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from discord import AllowedMentions, ForumChannel, ForumTag, Thread
from sqlalchemy import select

import bw.embeds
from bw.discord.types import ForumId
from bw.error import MisconfiguredForumChannel
from bw.interface import User
from bw.missions.response import IterationInformationResponse, MissionInformationResponse, MissionLineageResponse
from bw.missions.types import MissionUuid
from bw.models.discord import MissionForum
from bw.state import State

logger = logging.getLogger('bw.discord.missions')
MAX_FORUM_TAGS = 5
MERGED_TAG_NAME = 'Merged'


def merged_tag(channel: ForumChannel) -> ForumTag | None:
    matches = [tag for tag in channel.available_tags if tag.name == MERGED_TAG_NAME]
    return matches[0] if len(matches) == 1 else None


def _mapping(state: State, server: str, uuid: MissionUuid) -> MissionForum | None:
    with state.Session.begin() as db:
        query = select(MissionForum).where(MissionForum.mission_uuid == uuid)
        row = db.scalar(query.where(MissionForum.server == server))
        if row is not None:
            db.expunge(row)
        elif db.scalar(query.where(MissionForum.server.is_(None))) is not None:
            raise MisconfiguredForumChannel(f'Unassigned legacy thread mapping for {server}/{uuid}')
        return row


def _save_mapping(state: State, server: str, uuid: MissionUuid, thread: Thread) -> MissionForum:
    with state.Session.begin() as db:
        row = MissionForum(server=server, mission_uuid=uuid, thread_id=ForumId(thread.id))
        db.add(row)
        db.flush()
        db.expunge(row)
        return row


def _verify_thread(channel: ForumChannel, thread: object) -> Thread:
    if not isinstance(thread, Thread) or thread.parent_id != channel.id:
        raise MisconfiguredForumChannel(f'Thread {getattr(thread, "id", None)} is not in forum {channel.id}')
    return thread


async def _mapped_thread(channel: ForumChannel, row: MissionForum) -> Thread:
    # The cache omits archived threads and may have stale applied tags or lock state.
    return _verify_thread(channel, await channel.guild.fetch_channel(int(row.thread_id)))


@dataclass
class ReconciledThread:
    thread: Thread | None
    pending: bool = False


class DiscordApi:
    """Use one instance in the bot's single active worker for the mission forum."""

    def __init__(self):
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @asynccontextmanager
    async def mission_thread_for_iteration(
        self, state: State, channel: ForumChannel, iteration: IterationInformationResponse
    ) -> AsyncIterator[Thread]:
        server = iteration.mission.server
        async with self._locks[server]:
            result = await self._reconcile_locked(state, channel, server, iteration.mission.uuid, iteration)
            if result.thread is None:
                raise MisconfiguredForumChannel(f'No verified mission thread for {server}/{iteration.mission.uuid}')
            yield result.thread

    async def reconcile(self, state: State, channel: ForumChannel, server: str, uuid: MissionUuid) -> ReconciledThread:
        """Create and update threads for a new merge without scheduling retries."""
        async with self._locks[server]:
            return await self._reconcile_locked(state, channel, server, uuid)

    async def _reconcile_locked(
        self,
        state: State,
        channel: ForumChannel,
        server: str,
        uuid: MissionUuid,
        iteration: IterationInformationResponse | None = None,
    ) -> ReconciledThread:
        reads = User(state.api_client)
        while True:
            lineage = await reads.merge_lineage(server, uuid)
            current = lineage.mission_uuid
            retired = lineage.retired_mission_uuids
            if not retired and iteration is None:
                return ReconciledThread(None)
            row = _mapping(state, server, current)
            if row is not None:
                thread = await _mapped_thread(channel, row)
                if (await reads.merge_lineage(server, current)).mission_uuid != current:
                    continue
                return ReconciledThread(thread)

            info = await reads.mission_information(current, server=server)
            if info.uuid != current:
                continue  # Merged again during the read; do not open a retired thread.
            if info.server != server:
                raise MisconfiguredForumChannel(f'Backend returned the wrong server for {server}/{current}')
            if (await reads.merge_lineage(server, current)).mission_uuid != current:
                continue
            name = info.title
            if not retired and iteration is not None:
                name = re.sub('_[vV][0-9]+', '', iteration.filename)
            row = await self._create_thread(state, channel, info, name, merged=bool(retired))
            thread = await _mapped_thread(channel, row)
            pending = await self._cleanup(state, channel, lineage, thread) if retired else False
            if (await reads.merge_lineage(server, current)).mission_uuid != current:
                continue
            return ReconciledThread(thread, pending)

    async def _create_thread(
        self, state: State, channel: ForumChannel, info: MissionInformationResponse, name: str, *, merged: bool
    ) -> MissionForum:
        tag = merged_tag(channel)
        default_tags = (
            [
                entry
                for entry in channel.available_tags
                if entry.name != MERGED_TAG_NAME and entry.name in (info.mission_type.name, 'Needs Testing')
            ][:MAX_FORUM_TAGS]
            if tag is not None or not merged
            else []
        )
        thread, _ = await channel.create_thread(
            name=name.strip()[:100] or str(info.uuid),
            content=f'Mission ID: {info.uuid}',
            embeds=bw.embeds.mission_information(info),
            reason='Automated mission thread creation',
            applied_tags=default_tags,
            allowed_mentions=AllowedMentions.none(),
        )
        try:
            return _save_mapping(state, info.server, info.uuid, _verify_thread(channel, thread))
        except Exception:
            logger.error('Could not save Discord thread %s for %s/%s', thread.id, info.server, info.uuid)
            raise

    async def _cleanup(self, state: State, channel: ForumChannel, lineage: MissionLineageResponse, target: Thread) -> bool:
        pending = False
        old_threads = []
        for uuid in lineage.retired_mission_uuids:
            try:
                row = _mapping(state, lineage.server, uuid)
                if row is not None:
                    old = await _mapped_thread(channel, row)
                    if old.id == target.id:
                        raise MisconfiguredForumChannel('Retired and current mission share a thread')
                    old_threads.append(old)
            except Exception as err:
                pending = True
                logger.exception('Could not verify retired thread for %s/%s (%s)', lineage.server, uuid, type(err).__name__)
        # Do not archive anything until all verified links to this target are in place.
        for old in old_threads:
            try:
                await target.send(f'Previous mission discussion: {old.jump_url}', allowed_mentions=AllowedMentions.none())
            except Exception as err:
                logger.warning('Could not link Discord thread %s to %s (%s)', old.id, target.id, type(err).__name__)
                return True
        tag = merged_tag(channel)
        if tag is None:
            logger.warning(
                'Expected exactly one Merged tag in forum %s; leaving cleanup pending for %s/%s',
                channel.id,
                lineage.server,
                lineage.mission_uuid,
            )
            return True
        for old in old_threads:
            try:
                await self._archive(channel, old, target, tag)
            except Exception as err:
                pending = True
                reason = str(err) if isinstance(err, MisconfiguredForumChannel) else type(err).__name__
                logger.warning('Could not finish cleanup for Discord thread %s -> %s (%s)', old.id, target.id, reason)
        return pending

    @staticmethod
    async def _archive(channel: ForumChannel, old: Thread, target: Thread, tag: ForumTag) -> None:
        tags = list(old.applied_tags)
        tagged = any(entry.id == tag.id for entry in tags)
        if old.archived and old.locked and tagged:
            return
        if not tagged:
            if len(tags) >= MAX_FORUM_TAGS:
                raise MisconfiguredForumChannel('Cannot add the merge tag without dropping an existing tag')
            tags.append(tag)
        if not old.archived and not old.locked:
            await old.send(
                f'Merged into {target.jump_url}. Earlier iteration numbers may have changed.',
                allowed_mentions=AllowedMentions.none(),
            )
        old = _verify_thread(channel, await old.edit(archived=True, locked=True, applied_tags=tags, reason='Mission merged'))
        if not (old.archived and old.locked and any(entry.id == tag.id for entry in old.applied_tags)):
            raise MisconfiguredForumChannel('Discord did not apply all merge changes')
