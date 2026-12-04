"""Keep the attachment index synchronized with readable Discord history."""

import asyncio
import errno
import logging
import sqlite3
from collections import Counter, deque
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from itertools import count
from time import monotonic

import discord

from ..models.query import Query
from ..persistence.attachment_store import AttachmentStore, ChannelState
from .search_models import SearchResult


logger = logging.getLogger(__name__)


@dataclass
class _ChannelWork:
    state: ChannelState
    full: bool
    refresh_bound: int | None
    refresh_cursor: int | None = None


class _MutationKind(Enum):
    CREATE = auto()
    EDIT = auto()
    DELETE = auto()
    DROP_CHANNEL = auto()


@dataclass
class _Mutation:
    kind: _MutationKind
    channel_id: int
    message_ids: tuple[int, ...]
    results: tuple[SearchResult, ...] = ()


class DiscordIndexer:
    HISTORY_BATCH = 100
    HISTORY_INTERVAL = 1.0
    STARTUP_ATTACHMENT_LIMIT = 500
    DISCOVERY_INTERVAL = 15.0
    RETRY_INTERVAL = 60.0
    EVENT_LIMIT = 256
    EVENT_BURST = 16

    def __init__(
        self,
        bot,
        store: AttachmentStore,
        *,
        recent_after_id: int,
        can_backfill: Callable[[], bool],
        can_write: Callable[[], bool],
    ):
        self._bot = bot
        self._store = store
        self._recent_after_id = recent_after_id
        self._can_backfill = can_backfill
        self._can_write = can_write
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._connected = False
        self._session = 0
        self._tokens = count(1)
        self._ready: dict[int, int] = {}
        self._full_ready: set[int] = set()
        self._full_guilds: set[int] = set()
        self._saved_full_requests: dict[int, bool] = {}
        self._saving_full_requests: set[int] = set()
        self._read_request_after: dict[int, float] = {}
        self._startup_remaining: dict[int, int] = {}
        self._work: dict[int, _ChannelWork] = {}
        self._events: deque[_Mutation] = deque()
        self._pending: Counter[int] = Counter()
        self._retry_after: dict[int, float] = {}
        self._disk_retry_after = 0.0
        self._candidates = iter(())
        self._discovered_work = False
        self._discover_after = 0.0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="discord-attachment-indexer")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._connected = False
        self._ready.clear()
        self._full_ready.clear()
        self._full_guilds.clear()
        self._saved_full_requests.clear()
        self._saving_full_requests.clear()
        self._read_request_after.clear()
        self._startup_remaining.clear()
        self._work.clear()
        self._events.clear()
        self._pending.clear()

    async def request_full_history(self, guild_id: int) -> bool:
        scheduled = guild_id not in self._full_guilds
        if scheduled:
            self._full_guilds.add(guild_id)
            self._discover_after = 0.0
            self._wake.set()
            logger.info("Full attachment history requested for guild %s", guild_id)

        if (self._saved_full_requests.get(guild_id) or guild_id in self._saving_full_requests
                or not self._disk_retry_elapsed() or not self._can_write()):
            return scheduled

        self._saving_full_requests.add(guild_id)
        try:
            await self._store.request_full_history(guild_id)
        except (sqlite3.Error, OSError) as error:
            self._pause_after_full(error)
            logger.warning("Could not save the full history request for guild %s", guild_id, exc_info=True)
        else:
            if guild_id in self._full_guilds:
                self._saved_full_requests[guild_id] = True
                self._read_request_after.pop(guild_id, None)
        finally:
            self._saving_full_requests.discard(guild_id)
        return scheduled

    def coverage_token(self, channel_id: int, query: Query | None = None) -> int | None:
        token = self._ready.get(channel_id)
        if token is None or not self._connected or self._pending[channel_id]:
            return None
        if not self._can_read(self._bot.get_channel(channel_id)):
            self._invalidate(channel_id)
            return None
        if channel_id in self._full_ready:
            return token
        if query is not None and query.after is not None:
            after_id = (
                discord.utils.time_snowflake(query.after, high=True)
                if isinstance(query.after, datetime) else query.after.id
            )
            if after_id >= self._recent_after_id:
                return token
        return None

    def is_ready(self, channel_id: int, query: Query | None = None) -> bool:
        return self.coverage_token(channel_id, query) is not None

    async def on_ready(self) -> None:
        # A fresh Gateway session cannot replay edits and deletes missed offline.
        self._session += 1
        self._ready.clear()
        self._full_ready.clear()
        self._work.clear()
        self._events.clear()
        self._pending.clear()
        self._retry_after.clear()
        self._candidates = self._available_channels()
        self._discovered_work = False
        self._discover_after = 0.0
        self._connected = True
        self._wake.set()

    async def on_resumed(self) -> None:
        self._connected = True
        self._wake.set()

    async def on_disconnect(self) -> None:
        self._connected = False
        token = next(self._tokens)
        for channel_id in self._ready:
            self._ready[channel_id] = token
        self._wake.set()

    async def on_message(self, message) -> None:
        channel_id = message.channel.id
        if (message.guild is not None and message.attachments and self._observed(channel_id)
                and self._should_index_message(message.guild.id, message.id)):
            results = self._results(message)
            self._queue(_Mutation(_MutationKind.CREATE, channel_id, (message.id,), results))

    async def on_raw_message_edit(self, payload) -> None:
        if (payload.guild_id is not None and {"content", "attachments"}.intersection(payload.data)
                and self._should_index_message(payload.guild_id, payload.message_id)):
            self._queue(_Mutation(_MutationKind.EDIT, payload.channel_id, (payload.message_id,)))

    async def on_raw_message_delete(self, payload) -> None:
        if payload.guild_id is not None:
            self._queue(_Mutation(_MutationKind.DELETE, payload.channel_id, (payload.message_id,)))

    async def on_raw_bulk_message_delete(self, payload) -> None:
        if payload.guild_id is not None:
            self._queue(_Mutation(_MutationKind.DELETE, payload.channel_id, tuple(payload.message_ids)))

    async def on_guild_channel_delete(self, channel) -> None:
        self._drop_channel(channel.id)
        for thread in getattr(channel, "threads", ()):
            self._drop_channel(thread.id)

    async def on_raw_thread_delete(self, payload) -> None:
        self._drop_channel(payload.thread_id)

    async def on_guild_remove(self, guild) -> None:
        guild_id = guild.id
        may_have_request = (
            self._saved_full_requests.pop(guild_id, None) is not False or guild_id in self._full_guilds
        )
        self._full_guilds.discard(guild_id)
        self._read_request_after.pop(guild_id, None)
        for channel in self._guild_channels(guild):
            self._drop_channel(channel.id)
        if may_have_request and self._disk_retry_elapsed() and self._can_write():
            try:
                await self._store.remove_full_history_request(guild_id)
            except (sqlite3.Error, OSError) as error:
                self._pause_after_full(error)
                logger.warning("Could not remove the full history request for guild %s", guild_id, exc_info=True)

    async def on_guild_unavailable(self, guild) -> None:
        for channel in self._guild_channels(guild):
            self._invalidate(channel.id)

    async def on_guild_channel_update(self, before, after) -> None:
        if (before.overwrites != after.overwrites
                or getattr(before, "category_id", None) != getattr(after, "category_id", None)):
            self._invalidate(after.id)
            for thread in getattr(after, "threads", ()):
                self._invalidate(thread.id)
            for channel in getattr(after, "channels", ()):
                self._invalidate(channel.id)
                for thread in getattr(channel, "threads", ()):
                    self._invalidate(thread.id)

    async def on_guild_role_update(self, before, after) -> None:
        member = after.guild.me
        if member is not None and after in member.roles:
            flags = ("view_channel", "read_message_history", "administrator")
            if any(getattr(before.permissions, flag) != getattr(after.permissions, flag) for flag in flags):
                for channel in self._guild_channels(after.guild):
                    self._invalidate(channel.id)

    async def on_member_update(self, before, after) -> None:
        if self._bot.user is not None and after.id == self._bot.user.id and before.roles != after.roles:
            for channel in self._guild_channels(after.guild):
                self._invalidate(channel.id)

    async def on_thread_update(self, before, after) -> None:
        if before.archived != after.archived:
            self._invalidate(after.id)

    async def on_thread_remove(self, thread) -> None:
        self._invalidate(thread.id)

    @staticmethod
    def _results(message) -> tuple[SearchResult, ...]:
        return tuple(
            SearchResult.from_discord_attachment(message, attachment)
            for attachment in message.attachments
        )

    def _observed(self, channel_id: int) -> bool:
        return channel_id in self._ready or channel_id in self._work

    def _should_index_message(self, guild_id: int, message_id: int) -> bool:
        return message_id > self._recent_after_id or guild_id in self._full_guilds

    def _drop_channel(self, channel_id: int) -> None:
        self._invalidate(channel_id)
        self._retry_after.pop(channel_id, None)
        self._queue(_Mutation(_MutationKind.DROP_CHANNEL, channel_id, ()))

    def _queue(self, mutation: _Mutation) -> None:
        channel_id = mutation.channel_id
        if mutation.kind is not _MutationKind.DROP_CHANNEL and not self._observed(channel_id):
            return
        if len(self._events) >= self.EVENT_LIMIT:
            self._invalidate(channel_id)
            self._wake.set()
            return
        if channel_id in self._ready:
            self._ready[channel_id] = next(self._tokens)
        self._events.append(mutation)
        self._pending[channel_id] += 1
        self._wake.set()

    def _invalidate(self, channel_id: int, *, retry: bool = False) -> None:
        self._ready.pop(channel_id, None)
        self._full_ready.discard(channel_id)
        self._work.pop(channel_id, None)
        if retry:
            self._retry_after[channel_id] = monotonic() + self.RETRY_INTERVAL

    @staticmethod
    def _guild_channels(guild):
        yield from guild.text_channels
        for forum in guild.forums:
            yield from forum.threads

    def _available_channels(self):
        for guild in self._bot.guilds:
            if not guild.unavailable:
                yield from self._guild_channels(guild)

    @staticmethod
    def _can_read(channel) -> bool:
        if channel is None or channel.guild.unavailable or channel.guild.me is None:
            return False
        try:
            permissions = channel.permissions_for(channel.guild.me)
        except discord.ClientException:
            # A cached forum thread may have lost its parent.
            return False
        return permissions.view_channel and permissions.read_message_history

    def _disk_retry_elapsed(self) -> bool:
        return monotonic() >= self._disk_retry_after

    def _pause_after_full(self, error: Exception) -> None:
        sqlite_full = isinstance(error, sqlite3.Error) and (
            getattr(error, "sqlite_errorname", None) == "SQLITE_FULL" or str(error) == "database or disk is full"
        )
        if sqlite_full or (isinstance(error, OSError) and error.errno == errno.ENOSPC):
            self._disk_retry_after = monotonic() + self.RETRY_INTERVAL

    def _next_channel(self):
        now = monotonic()
        if now < self._discover_after:
            return None
        while True:
            for candidate in self._candidates:
                channel = self._bot.get_channel(candidate.id)
                if not self._can_read(channel):
                    self._invalidate(candidate.id)
                elif (self._needs_history(channel) and not self._pending[channel.id]
                        and now >= self._retry_after.get(channel.id, 0.0)):
                    self._retry_after.pop(channel.id, None)
                    self._discovered_work = True
                    return channel
            self._candidates = self._available_channels()
            if not self._discovered_work:
                self._discover_after = now + self.DISCOVERY_INTERVAL
                return None
            self._discovered_work = False

    def _needs_history(self, channel) -> bool:
        guild_id = channel.guild.id
        if guild_id in self._full_guilds:
            return channel.id not in self._full_ready
        return self._should_load_request(guild_id) or (
            channel.id not in self._ready and self._remaining_startup_budget(guild_id) > 0
        )

    def _should_load_request(self, guild_id: int) -> bool:
        return (
            guild_id not in self._saved_full_requests and guild_id not in self._full_guilds
            and monotonic() >= self._read_request_after.get(guild_id, 0.0)
        )

    async def _load_full_history_request(self, channel) -> None:
        guild_id = channel.guild.id
        if not self._should_load_request(guild_id):
            return
        try:
            requested = await self._store.is_full_history_requested(guild_id)
        except (sqlite3.Error, OSError):
            self._read_request_after[guild_id] = monotonic() + self.RETRY_INTERVAL
            logger.warning("Could not load the full history request for guild %s", guild_id, exc_info=True)
            return
        if self._bot.get_channel(channel.id) is None:
            return
        self._read_request_after.pop(guild_id, None)
        self._saved_full_requests.setdefault(guild_id, requested)
        if requested and guild_id not in self._full_guilds:
            self._full_guilds.add(guild_id)
            logger.info("Resuming requested full attachment history for guild %s", guild_id)

    def _remaining_startup_budget(self, guild_id: int) -> int:
        return self._startup_remaining.get(guild_id, self.STARTUP_ATTACHMENT_LIMIT)

    def _record_startup_batch(self, guild_id: int, count: int, *, deferred: bool) -> None:
        remaining = self._remaining_startup_budget(guild_id) - count
        self._startup_remaining[guild_id] = 0 if deferred else remaining
        if deferred or not remaining:
            logger.info(
                "Startup attachment limit reached for guild %s (%s of %s files processed). "
                "A server search can queue the remaining history.",
                guild_id, self.STARTUP_ATTACHMENT_LIMIT - remaining, self.STARTUP_ATTACHMENT_LIMIT,
            )

    async def _apply_next_event(self) -> None:
        mutation = self._events[0]
        session = self._session
        channel_id = mutation.channel_id
        channel = self._bot.get_channel(channel_id)
        dropping = mutation.kind is _MutationKind.DROP_CHANNEL
        if (dropping or self._can_read(channel)) and self._disk_retry_elapsed() and self._can_write():
            try:
                if dropping:
                    await self._store.drop_channel(channel_id)
                elif mutation.kind is _MutationKind.DELETE:
                    await self._store.delete_messages(channel_id, mutation.message_ids)
                else:
                    await self._apply_message(channel, mutation, session)
            except (discord.HTTPException, sqlite3.Error, OSError) as error:
                self._pause_after_full(error)
                if session == self._session:
                    logger.warning("Could not update the attachment index for channel %s", channel_id, exc_info=True)
                    self._invalidate(channel_id, retry=True)
        else:
            self._invalidate(channel_id)
        if session == self._session:
            self._events.popleft()
            self._pending[channel_id] -= 1
            if not self._pending[channel_id]:
                del self._pending[channel_id]

    async def _apply_message(self, channel, mutation: _Mutation, session: int) -> None:
        message_id = mutation.message_ids[0]
        results = mutation.results
        if mutation.kind is _MutationKind.EDIT:
            try:
                message = await channel.fetch_message(message_id)
            except discord.NotFound:
                results = ()
            else:
                results = self._results(message)
        if session == self._session and self._disk_retry_elapsed() and self._can_write():
            await self._store.apply_message(channel.id, message_id, results)
        elif session == self._session:
            self._invalidate(channel.id)

    async def _backfill_channel(self, channel) -> None:
        channel_id = channel.id
        if not self._needs_history(channel):
            return
        session = self._session
        await self._load_full_history_request(channel)
        if (session != self._session or not self._connected or not self._needs_history(channel)
                or not self._can_read(self._bot.get_channel(channel_id))):
            return
        try:
            work = self._work.get(channel_id)
            if work is None:
                full = channel_id in self._ready
                stored = await self._store.channel_state(channel_id, full=full)
                if session != self._session or not self._connected:
                    return
                if full and channel_id not in self._ready:
                    return
                work = self._work[channel_id] = self._new_work(stored, full=full)
            if work.full:
                await self._read_full_batch(channel, work, session)
            else:
                await self._read_recent_batch(channel, work, session)
        except (discord.HTTPException, sqlite3.Error, OSError) as error:
            self._pause_after_full(error)
            if session == self._session:
                logger.warning("Could not backfill the attachment index for channel %s", channel_id, exc_info=True)
                self._invalidate(channel_id, retry=True)

    def _new_work(self, stored: ChannelState | None, *, full: bool) -> _ChannelWork:
        # Resume the unscanned interval, then verify the previously scanned
        # portion for edits and deletes missed while disconnected.
        floor = self._recent_after_id + 1
        if full:
            if stored is not None and stored.complete:
                return _ChannelWork(stored, full=True, refresh_bound=None, refresh_cursor=floor)
            before = stored.before_id if stored is not None else None
            if before is not None and before < floor:
                return _ChannelWork(stored, full=True, refresh_bound=before, refresh_cursor=floor)
            state = ChannelState(before_id=floor)
            return _ChannelWork(state, full=True, refresh_bound=None)

        newest = stored.newest_id if stored is not None and not stored.complete else None
        if newest is not None and newest < floor:
            newest = None
        state = ChannelState(newest_id=newest, floor_id=floor)
        return _ChannelWork(state, full=False, refresh_bound=newest)

    async def _read_recent_batch(self, channel, work: _ChannelWork, session: int) -> None:
        refreshing = work.state.complete
        after_id = work.refresh_cursor if refreshing else work.state.newest_id
        if after_id is None:
            after_id = self._recent_after_id
        ceiling = work.refresh_bound if refreshing else None

        # discord.py sends `after` to Discord only for ascending history.
        history = self._history(
            channel, before_id=ceiling + 1 if ceiling is not None else None,
            after_id=after_id, oldest_first=True,
        )
        guild_id = channel.guild.id
        startup = guild_id not in self._full_guilds
        remaining = self._remaining_startup_budget(guild_id)
        messages = {}
        count = 0
        deferred = False
        async with aclosing(history):
            async for message in history:
                if startup and count + len(message.attachments) > remaining:
                    # The checkpoint stays before this message so a later crawl sees all its files.
                    deferred = True
                    break
                results = self._results(message)
                messages[message.id] = results
                count += len(results)
        newest = max(messages, default=after_id)
        finished = not deferred and (len(messages) < self.HISTORY_BATCH or newest == ceiling)
        last_id = ceiling if finished else newest
        upper_id = last_id + 1 if last_id is not None else None
        state = None if refreshing else ChannelState(
            newest_id=max(messages, default=work.state.newest_id),
            complete=finished,
            floor_id=self._recent_after_id + 1,
        )
        if not await self._store_history(
            channel, work, session, messages, upper_id=upper_id, lower_id=after_id + 1, state=state,
        ):
            return
        if startup:
            self._record_startup_batch(guild_id, count, deferred=deferred)
        if not self._is_current_work(channel.id, work, session):
            return

        if state is not None:
            work.state = state
        if refreshing:
            work.refresh_cursor = newest
        if finished and (refreshing or work.refresh_bound is None):
            self._finish_history(channel.id, full=False)

    async def _read_full_batch(self, channel, work: _ChannelWork, session: int) -> None:
        refreshing = work.state.complete
        before_id = work.refresh_cursor if refreshing else work.state.before_id
        floor = work.refresh_bound if refreshing else None
        messages = {
            message.id: self._results(message)
            async for message in self._history(
                channel, before_id=before_id, after_id=floor - 1 if floor is not None else None,
                oldest_first=False,
            )
        }
        oldest_id = min(messages, default=None)
        finished = len(messages) < self.HISTORY_BATCH or oldest_id == floor
        lower_id = floor if finished else oldest_id
        state = None
        if not refreshing:
            state = ChannelState(
                before_id=None if finished else oldest_id,
                newest_id=work.state.newest_id or max(messages, default=None),
                complete=finished,
            )
        if not await self._store_history(
            channel, work, session, messages, upper_id=before_id, lower_id=lower_id, state=state,
        ):
            return
        if not self._is_current_work(channel.id, work, session):
            return

        if state is not None:
            work.state = state
        if refreshing:
            work.refresh_cursor = oldest_id
        if finished and (refreshing or work.refresh_bound is None):
            self._finish_history(channel.id, full=True)

    def _history(self, channel, *, before_id, after_id, oldest_first):
        return channel.history(
            limit=self.HISTORY_BATCH,
            before=discord.Object(id=before_id) if before_id is not None else None,
            after=discord.Object(id=after_id) if after_id is not None else None,
            oldest_first=oldest_first,
        )

    def _is_current_work(self, channel_id, work, session):
        return session == self._session and self._work.get(channel_id) is work

    async def _store_history(self, channel, work, session, messages, *, upper_id, lower_id, state):
        if (not self._is_current_work(channel.id, work, session)
                or not self._connected or not self._can_read(self._bot.get_channel(channel.id))
                or not self._disk_retry_elapsed() or not self._can_backfill()):
            return False
        await self._store.write_history(
            channel.id, messages, upper_id=upper_id, lower_id=lower_id, state=state, full=work.full,
        )
        return True

    def _finish_history(self, channel_id: int, *, full: bool) -> None:
        del self._work[channel_id]
        if full:
            self._full_ready.add(channel_id)
        else:
            self._ready[channel_id] = next(self._tokens)
        logger.info("Attachment index ready for channel %s (%s history)", channel_id, "full" if full else "recent")

    async def _run(self) -> None:
        next_history = 0.0
        try:
            while True:
                self._wake.clear()
                if self._connected:
                    for _ in range(self.EVENT_BURST):
                        if not self._events or not self._connected:
                            break
                        await self._apply_next_event()
                    now = monotonic()
                    if (now >= next_history and self._connected and self._disk_retry_elapsed()
                            and self._can_backfill()):
                        channel = self._next_channel()
                        if channel is not None:
                            await self._backfill_channel(channel)
                            next_history = monotonic() + self.HISTORY_INTERVAL
                    if self._events and self._connected:
                        await asyncio.sleep(0)
                        continue
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.HISTORY_INTERVAL)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._connected = False
            self._ready.clear()
            self._full_ready.clear()
