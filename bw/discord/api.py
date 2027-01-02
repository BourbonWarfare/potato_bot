import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from aiohttp import ClientResponseError
from discord import AllowedMentions, ForumChannel, ForumTag, Message, Thread
from sqlalchemy import delete, select

import bw.embeds
from bw.discord.types import ForumId
from bw.error import MisconfiguredForumChannel
from bw.interface import User
from bw.missions.response import IterationInformationResponse, MissionInformationResponse, MissionLineageResponse
from bw.missions.types import MissionUuid
from bw.models.discord import MissionForum, MissionThreadJob
from bw.state import State

logger = logging.getLogger('bw.discord.missions')
MAX_FORUM_TAGS = 5
MERGED_TAG_NAME = 'Merged'


def merged_tag(channel: ForumChannel) -> ForumTag | None:
    matches = [tag for tag in channel.available_tags if tag.name == MERGED_TAG_NAME]
    return matches[0] if len(matches) == 1 else None


def queue_reconciliation(state: State, server: str, mission_uuid: MissionUuid) -> None:
    with state.Session.begin() as db:
        if db.get(MissionThreadJob, (server, mission_uuid)) is None:
            db.add(MissionThreadJob(server=server, mission_uuid=mission_uuid))


def pending_reconciliations(state: State) -> list[tuple[str, MissionUuid]]:
    with state.Session.begin() as db:
        return [
            (server, MissionUuid(uuid))
            for server, uuid in db.execute(select(MissionThreadJob.server, MissionThreadJob.mission_uuid))
        ]


def _mapping(state: State, server: str | None, uuid: MissionUuid) -> MissionForum | None:
    with state.Session.begin() as db:
        row = db.scalars(
            select(MissionForum).where(MissionForum.server == server, MissionForum.mission_uuid == uuid)
        ).one_or_none()
        if row is not None:
            db.expunge(row)
        return row


def _save_mapping(state: State, server: str, uuid: MissionUuid, thread: Thread) -> MissionForum:
    with state.Session.begin() as db:
        row = MissionForum(server=server, mission_uuid=uuid, thread_id=ForumId(thread.id))
        db.add(row)
        db.flush()
        db.expunge(row)
        return row


def _is_pending(state: State, server: str, uuid: MissionUuid) -> bool:
    with state.Session.begin() as db:
        return db.get(MissionThreadJob, (server, uuid)) is not None


def _creation_started(state: State, server: str, uuid: MissionUuid) -> bool:
    with state.Session.begin() as db:
        job = db.get(MissionThreadJob, (server, uuid))
        return bool(job and job.creation_started)


def _start_creation(state: State, server: str, uuid: MissionUuid) -> None:
    with state.Session.begin() as db:
        job = db.get(MissionThreadJob, (server, uuid))
        if job is None:
            job = MissionThreadJob(server=server, mission_uuid=uuid)
            db.add(job)
        job.creation_started = True


def _complete_jobs(state: State, server: str, uuids: Iterable[MissionUuid]) -> None:
    with state.Session.begin() as db:
        db.execute(delete(MissionThreadJob).where(MissionThreadJob.server == server, MissionThreadJob.mission_uuid.in_(uuids)))


def _mark_progress(state: State, row: MissionForum, target: Thread, *, cleaned: bool = False) -> None:
    with state.Session.begin() as db:
        saved = db.get_one(MissionForum, row.id)
        if cleaned:
            saved.cleaned_for_thread_id = target.id
        else:
            saved.linked_to_thread_id = target.id


def _verify_thread(channel: ForumChannel, thread: object) -> Thread:
    if not isinstance(thread, Thread) or thread.parent_id != channel.id:
        raise MisconfiguredForumChannel(f'Thread {getattr(thread, "id", None)} is not in forum {channel.id}')
    return thread


async def _mapped_thread(channel: ForumChannel, row: MissionForum) -> Thread:
    # The cache omits archived threads and may have stale applied tags or lock state.
    return _verify_thread(channel, await channel.guild.fetch_channel(row.thread_id))


def _marker(uuid: MissionUuid) -> str:
    return f'Mission ID: {uuid}'


def _opener_matches_server(opener: Message, server: str) -> bool:
    server_lines = [
        line
        for embed in opener.embeds
        if embed.title == '🪖 Mission Information'
        for line in (embed.description or '').splitlines()
        if line.startswith('🖥️ Server: ')
    ]
    return server_lines == [f'🖥️ Server: {server}']


async def _find_created_thread(channel: ForumChannel, server: str, uuid: MissionUuid) -> Thread | None:
    """Find a bot-authored starter after an interrupted create, including archived posts."""

    async def possible_threads() -> AsyncIterator[Thread]:
        for thread in await channel.guild.active_threads():
            if thread.parent_id == channel.id:
                yield thread
        async for thread in channel.archived_threads(limit=None):
            yield _verify_thread(channel, thread)

    found = None
    async for thread in possible_threads():
        if thread.owner_id != channel.guild.me.id or (found is not None and thread.id == found.id):
            continue
        message = await thread.fetch_message(thread.id)
        if message.author.id != channel.guild.me.id:
            continue
        if message.content == f'Potato mission: `{server}/{uuid}`' or (
            message.content == _marker(uuid) and _opener_matches_server(message, server)
        ):
            if found is not None:
                raise MisconfiguredForumChannel(f'Multiple mission threads have the marker for {server}/{uuid}')
            found = thread
    return found


async def _legacy_mapping(
    state: State, channel: ForumChannel, reads: User, server: str, uuid: MissionUuid
) -> tuple[MissionForum | None, bool]:
    """Adopt only when a trusted old opener and an unambiguous backend read agree on the server."""
    row = _mapping(state, None, uuid)
    if row is None:
        return None, False
    try:
        mission = await reads.mission_information(uuid)
    except ClientResponseError as err:
        if err.status in (404, 409):
            return None, True
        raise
    if mission.server != server:
        return None, True
    thread = await _mapped_thread(channel, row)
    if thread.owner_id != channel.guild.me.id:
        return None, True
    opener = await thread.fetch_message(thread.id)
    if opener.author.id != channel.guild.me.id or not _opener_matches_server(opener, server):
        return None, True
    with state.Session.begin() as db:
        verified = db.get_one(MissionForum, row.id)
        verified.server = server
        db.flush()
        db.expunge(verified)
        return verified, False


async def _send_once(thread: Thread, content: str, bot_id: int) -> None:
    async for message in thread.history(limit=None):
        if message.author.id == bot_id and message.content == content:
            return
    await thread.send(content, allowed_mentions=AllowedMentions.none())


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
        """Attempt cleanup for a new merge; leave previously interrupted work for staff."""
        async with self._locks[server]:
            return await self._reconcile_locked(state, channel, server, uuid)

    async def process_pending(self, state: State, channel: ForumChannel) -> tuple[int, int]:
        """Try each saved job once, using the bot's read session and current lineage."""
        jobs = set(pending_reconciliations(state))
        attempted: set[tuple[str, MissionUuid]] = set()
        for server, uuid in sorted(jobs):
            async with self._locks[server]:
                if not _is_pending(state, server, uuid):
                    continue  # Another job in the same lineage already finished this one.
                try:
                    await self._reconcile_locked(state, channel, server, uuid, attempted=attempted)
                except Exception as err:
                    logger.warning('Mission thread retry failed: server=%s mission=%s (%s)', server, uuid, type(err).__name__)
        remaining = set(pending_reconciliations(state))
        return len(jobs - remaining), len(remaining)

    async def _reconcile_locked(
        self,
        state: State,
        channel: ForumChannel,
        server: str,
        uuid: MissionUuid,
        iteration: IterationInformationResponse | None = None,
        *,
        attempted: set[tuple[str, MissionUuid]] | None = None,
    ) -> ReconciledThread:
        reads = User(state.api_client)
        request_pending = _is_pending(state, server, uuid)
        if iteration is None and not request_pending:
            queue_reconciliation(state, server, uuid)
        while True:
            lineage = await reads.merge_lineage(server, uuid)
            current = lineage.mission_uuid
            retired = lineage.retired_mission_uuids
            if not retired and iteration is None and not _creation_started(state, server, current):
                # Manually queuing an unrelated mission is not a request to create its thread.
                _complete_jobs(state, server, [uuid])
                return ReconciledThread(None)
            if attempted is not None:
                key = (server, current)
                if key in attempted:
                    return ReconciledThread(None, pending=True)
                attempted.add(key)
            pending = request_pending or (current != uuid and _is_pending(state, server, current))
            row = _mapping(state, server, current)
            if attempted is None and (pending or row is not None):
                thread = await _mapped_thread(channel, row) if row is not None else None
                if (await reads.merge_lineage(server, current)).mission_uuid != current:
                    continue
                if not pending and iteration is None:
                    _complete_jobs(state, server, [uuid])
                return ReconciledThread(thread, pending)

            if retired:
                queue_reconciliation(state, server, current)
            if row is None:
                row, blocked = await self._resolve_mapping(state, channel, reads, server, current)
                if blocked:
                    raise MisconfiguredForumChannel(f'Unverified legacy mapping for {server}/{current}')
            if row is None:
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
            pending = await self._cleanup(state, channel, reads, lineage, thread) if retired else False
            if (await reads.merge_lineage(server, current)).mission_uuid != current:
                continue
            if not pending:
                _complete_jobs(state, server, [current, *retired])
            return ReconciledThread(thread, pending)

    async def _resolve_mapping(
        self, state: State, channel: ForumChannel, reads: User, server: str, uuid: MissionUuid
    ) -> tuple[MissionForum | None, bool]:
        row = _mapping(state, server, uuid)
        if row is not None:
            return row, False
        if _creation_started(state, server, uuid):
            thread = await _find_created_thread(channel, server, uuid)
            if thread is not None:
                return _save_mapping(state, server, uuid, thread), False
        return await _legacy_mapping(state, channel, reads, server, uuid)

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
        _start_creation(state, info.server, info.uuid)
        thread, _ = await channel.create_thread(
            name=name.strip()[:100] or str(info.uuid),
            content=_marker(info.uuid),
            embeds=bw.embeds.mission_information(info),
            reason='Automated mission thread creation',
            applied_tags=default_tags,
            allowed_mentions=AllowedMentions.none(),
        )
        return _save_mapping(state, info.server, info.uuid, _verify_thread(channel, thread))

    async def _cleanup(
        self, state: State, channel: ForumChannel, reads: User, lineage: MissionLineageResponse, target: Thread
    ) -> bool:
        pending = False
        old_threads = []
        for uuid in lineage.retired_mission_uuids:
            try:
                row, blocked = await self._resolve_mapping(state, channel, reads, lineage.server, uuid)
                if blocked:
                    raise MisconfiguredForumChannel('Unverified legacy mapping')
                if row is not None:
                    old = await _mapped_thread(channel, row)
                    if old.id == target.id:
                        raise MisconfiguredForumChannel('Retired and current mission share a thread')
                    old_threads.append((row, old))
            except Exception as err:
                pending = True
                logger.warning('Could not verify retired thread for %s/%s (%s)', lineage.server, uuid, type(err).__name__)
        # Do not archive anything until all verified links to this target are in place.
        for row, old in old_threads:
            if row.linked_to_thread_id != target.id:
                try:
                    await _send_once(target, f'Previous mission discussion: {old.jump_url}', channel.guild.me.id)
                    _mark_progress(state, row, target)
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
        for row, old in old_threads:
            try:
                await self._archive(channel, old, target, tag)
                if row.cleaned_for_thread_id != target.id:
                    _mark_progress(state, row, target, cleaned=True)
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
            await _send_once(
                old, f'Merged into {target.jump_url}. Earlier iteration numbers may have changed.', channel.guild.me.id
            )
        old = _verify_thread(channel, await old.edit(archived=True, locked=True, applied_tags=tags, reason='Mission merged'))
        if not (old.archived and old.locked and any(entry.id == tag.id for entry in old.applied_tags)):
            raise MisconfiguredForumChannel('Discord did not apply all merge changes')
