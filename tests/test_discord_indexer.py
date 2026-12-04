import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import discord

from python.models.query import Query
from python.persistence.attachment_store import AttachmentStore, ChannelState
from python.search.discord_indexer import DiscordIndexer


class Channel:
    def __init__(self, channel_id=42):
        self.id = channel_id
        self.guild = SimpleNamespace(id=channel_id, me=object(), unavailable=False, text_channels=[self], forums=[])
        self.messages = {}
        self.history_calls = []
        self.can_read = True
        self.pause_history = None

    def add_message(self, message_id, filename="attachment.pdf", content="original", *, file_count=1):
        attachments = [
            SimpleNamespace(
                id=message_id * 100 + index,
                filename=filename,
                content_type="application/pdf",
                url="https://example.invalid/attachment.pdf",
            )
            for index in range(file_count)
        ] if filename else []
        message = SimpleNamespace(
            id=message_id,
            guild=self.guild,
            channel=self,
            author=SimpleNamespace(id=1),
            attachments=attachments,
            content=content,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            jump_url="https://example.invalid/message",
        )
        self.messages[message_id] = message
        return message

    def permissions_for(self, _member):
        return discord.Permissions(view_channel=self.can_read, read_message_history=self.can_read)

    async def history(self, *, limit, before, after, oldest_first):
        before_id = before.id if before else None
        after_id = after.id if after else None
        self.history_calls.append((before_id, after_id, oldest_first))
        messages = [
            self.messages[message_id] for message_id in sorted(self.messages, reverse=not oldest_first)
            if (before_id is None or message_id < before_id) and (after_id is None or message_id > after_id)
        ]
        if self.pause_history is not None:
            snapshot_taken, resume = self.pause_history
            snapshot_taken.set()
            await resume.wait()
        for message in messages[:limit]:
            yield message

    async def fetch_message(self, message_id):
        return self.messages[message_id]

    def payload(self, **attributes):
        return SimpleNamespace(channel_id=self.id, guild_id=self.guild.id, **attributes)


def indexer_for(channel, store, *, recent_after_id=0, can_backfill=lambda: True, can_write=lambda: True):
    bot = SimpleNamespace(
        guilds=[channel.guild],
        user=SimpleNamespace(id=1),
        get_channel=lambda channel_id: channel if channel_id == channel.id else None,
    )
    indexer = DiscordIndexer(
        bot, store, recent_after_id=recent_after_id, can_backfill=can_backfill, can_write=can_write,
    )
    indexer.HISTORY_BATCH = 2
    return indexer


def recent_query(after_id=0):
    query = Query()
    query.after = discord.Object(id=after_id)
    return query


def test_restart_resumes_recent_index_then_reconciles_missed_edits(tmp_path):
    async def run():
        database = tmp_path / "attachments.sqlite3"
        store = AttachmentStore(database)
        await store.init()
        try:
            channel = Channel()
            for message_id in range(1, 6):
                channel.add_message(message_id)
            indexer = indexer_for(channel, store)
            await indexer.on_ready()
            await indexer._backfill_channel(channel)
            assert not indexer.is_ready(channel.id, recent_query())
            assert await store.channel_state(channel.id, full=False) == ChannelState(newest_id=2, floor_id=1)
            await indexer.close()
        finally:
            await store.close()

        del channel.messages[2]
        channel.add_message(1, content="edited offline")
        channel.add_message(6)
        channel.history_calls.clear()
        store = AttachmentStore(database)
        await store.init()
        try:
            indexer = indexer_for(channel, store)
            await indexer.on_ready()
            for _ in range(3):
                await indexer._backfill_channel(channel)
                assert not indexer.is_ready(channel.id, recent_query())
            await indexer._backfill_channel(channel)

            assert channel.history_calls == [(None, 2, True), (None, 4, True), (None, 6, True), (3, 0, True)]
            assert indexer.is_ready(channel.id, recent_query())
            files = await store.fetch_candidates(channel.id, Query())
            assert [file.message_id for file in files] == [6, 5, 4, 3, 1]
            assert files[-1].content == "edited offline"
        finally:
            await store.close()

    asyncio.run(run())


def test_startup_indexes_recent_only_and_full_history_is_requested_per_guild(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel, other_channel = Channel(10), Channel(20)
            for target in (channel, other_channel):
                target.add_message(4, filename="older.pdf")
                target.add_message(5, filename="recent.pdf")
            indexer = indexer_for(channel, store, recent_after_id=4)
            indexer._bot.guilds.append(other_channel.guild)
            indexer._bot.get_channel = {channel.id: channel, other_channel.id: other_channel}.get
            await indexer.on_ready()
            for target in (channel, other_channel):
                await indexer._backfill_channel(target)
                await indexer._backfill_channel(target)
                assert target.history_calls == [(None, 4, True)]
                assert indexer.coverage_token(target.id, recent_query(4)) is not None
                assert indexer.coverage_token(target.id, recent_query(3)) is None
                assert indexer.coverage_token(target.id, Query()) is None
                files = await store.fetch_candidates(target.id, Query())
                assert [file.filename for file in files] == ["recent.pdf"]

            await indexer.on_raw_message_edit(channel.payload(message_id=4, data={"content": "updated"}))
            assert not indexer._events

            assert await indexer.request_full_history(channel.guild.id)
            assert not await indexer.request_full_history(channel.guild.id)
            await indexer._backfill_channel(channel)
            await indexer._backfill_channel(other_channel)
            assert channel.history_calls == [(None, 4, True), (5, None, False)]
            assert other_channel.history_calls == [(None, 4, True)]
            assert indexer.coverage_token(channel.id, Query()) is not None
            assert indexer.coverage_token(other_channel.id, Query()) is None
            files = await store.fetch_candidates(channel.id, Query())
            assert [file.filename for file in files] == ["recent.pdf", "older.pdf"]
        finally:
            await store.close()

    asyncio.run(run())


def test_restart_resumes_requested_full_checkpoint_without_another_search(tmp_path):
    async def run():
        database = tmp_path / "attachments.sqlite3"
        store = AttachmentStore(database)
        await store.init()
        channel = Channel()
        try:
            for message_id in range(1, 9):
                channel.add_message(message_id)
            indexer = indexer_for(channel, store, recent_after_id=4)
            await indexer.on_ready()
            for _ in range(3):
                await indexer._backfill_channel(channel)
            await indexer.request_full_history(channel.guild.id)
            await indexer._backfill_channel(channel)
            assert await store.channel_state(channel.id, full=True) == ChannelState(before_id=3, newest_id=4)
            assert indexer.coverage_token(channel.id, Query()) is None
            await indexer.close()
        finally:
            await store.close()

        del channel.messages[3]
        channel.add_message(4, content="edited while offline")
        channel.add_message(9)
        channel.history_calls.clear()
        store = AttachmentStore(database)
        await store.init()
        try:
            indexer = indexer_for(channel, store, recent_after_id=4)
            await indexer.on_ready()
            for _ in range(3):
                await indexer._backfill_channel(channel)
            assert channel.history_calls == [(None, 4, True), (None, 6, True), (None, 8, True)]
            assert await store.channel_state(channel.id, full=True) == ChannelState(before_id=3, newest_id=4)
            assert indexer.coverage_token(channel.id, Query()) is None
            assert indexer.coverage_token(channel.id, recent_query(4)) is not None

            for _ in range(3):
                await indexer._backfill_channel(channel)
            assert channel.history_calls[3:] == [(3, None, False), (1, None, False), (5, 2, False)]
            assert indexer.coverage_token(channel.id, Query()) is not None
            files = await store.fetch_candidates(channel.id, Query())
            assert [file.message_id for file in files] == [9, 8, 7, 6, 5, 4, 2, 1]
            assert files[-3].content == "edited while offline"
        finally:
            await store.close()

    asyncio.run(run())


def test_worker_resumes_saved_guild_and_keeps_default_limit_for_other_guild(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            requested, untouched = Channel(10), Channel(20)
            for channel in (requested, untouched):
                channel.add_message(1)
                channel.add_message(2)
            await store.request_full_history(requested.guild.id)

            indexer = indexer_for(requested, store, recent_after_id=1)
            indexer._bot.guilds.append(untouched.guild)
            indexer._bot.get_channel = {requested.id: requested, untouched.id: untouched}.get
            indexer.HISTORY_INTERVAL = 0.01
            indexer.start()
            await indexer.on_ready()
            try:
                async def wait_for_coverage():
                    while not (indexer.is_ready(requested.id) and indexer.is_ready(untouched.id, recent_query(1))):
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_coverage(), timeout=1)
                assert requested.history_calls == [(None, 1, True), (2, None, False)]
                assert untouched.history_calls == [(None, 1, True)]
                assert not indexer.is_ready(untouched.id)
                assert not await store.is_full_history_requested(untouched.guild.id)
            finally:
                await indexer.close()
        finally:
            await store.close()

    asyncio.run(run())


def test_concurrent_request_keeps_durable_intent_after_stale_lookup(tmp_path, monkeypatch):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel = Channel()
            channel.add_message(1)
            channel.add_message(2)
            indexer = indexer_for(channel, store, recent_after_id=1)
            await indexer.on_ready()

            reading, finish_read = asyncio.Event(), asyncio.Event()
            saving, finish_save = asyncio.Event(), asyncio.Event()
            write = store.request_full_history
            attempts = []

            async def stale_lookup(_guild_id):
                reading.set()
                await finish_read.wait()
                return False

            async def slow_save(guild_id):
                attempts.append(guild_id)
                saving.set()
                await finish_save.wait()
                return await write(guild_id)

            monkeypatch.setattr(store, "is_full_history_requested", stale_lookup)
            monkeypatch.setattr(store, "request_full_history", slow_save)

            crawl = asyncio.create_task(indexer._backfill_channel(channel))
            await asyncio.wait_for(reading.wait(), timeout=1)
            request = asyncio.create_task(indexer.request_full_history(channel.guild.id))
            await asyncio.wait_for(saving.wait(), timeout=1)
            assert not await indexer.request_full_history(channel.guild.id)
            finish_save.set()
            assert await request
            finish_read.set()
            await crawl

            await indexer._backfill_channel(channel)
            assert indexer.is_ready(channel.id)
            assert not await indexer.request_full_history(channel.guild.id)
            assert attempts == [channel.guild.id]
        finally:
            await store.close()

    asyncio.run(run())


def test_request_remains_active_when_write_fails_and_can_be_retried(tmp_path, monkeypatch):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel = Channel()
            channel.add_message(1)
            channel.add_message(2)
            indexer = indexer_for(channel, store, recent_after_id=1)
            await indexer.on_ready()
            guild_id = channel.guild.id

            async def failed_write(_guild_id):
                raise sqlite3.OperationalError("simulated attachment index write failure")

            with monkeypatch.context() as patch:
                patch.setattr(store, "request_full_history", failed_write)
                assert await indexer.request_full_history(guild_id)
            assert not await store.is_full_history_requested(guild_id)
            await indexer._backfill_channel(channel)
            await indexer._backfill_channel(channel)
            assert indexer.is_ready(channel.id)
            assert not await indexer.request_full_history(guild_id)
            assert await store.is_full_history_requested(guild_id)

            indexer._bot.get_channel = lambda _channel_id: None
            await indexer.on_guild_remove(channel.guild)
            assert not await store.is_full_history_requested(guild_id)
        finally:
            await store.close()

    asyncio.run(run())


def test_startup_cap_is_shared_by_channels_and_defers_the_whole_message(tmp_path, caplog):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            first, second, separate = Channel(10), Channel(20), Channel(30)
            second.guild = first.guild
            first.guild.text_channels.append(second)
            for message_id in range(101, 150):
                first.add_message(message_id, file_count=10)
            first.add_message(150, file_count=9)
            second.add_message(201, file_count=2)
            separate.add_message(301, file_count=2)
            indexer = indexer_for(first, store, recent_after_id=100)
            indexer.HISTORY_BATCH = 100
            indexer._bot.guilds.append(separate.guild)
            indexer._bot.get_channel = {channel.id: channel for channel in (first, second, separate)}.get
            assert indexer.STARTUP_ATTACHMENT_LIMIT == 500

            await indexer.on_ready()
            for channel in (first, second, second, separate):
                await indexer._backfill_channel(channel)
            assert indexer.is_ready(first.id, recent_query(100))
            assert not indexer.is_ready(second.id, recent_query(100))
            assert indexer.is_ready(separate.id, recent_query(100))
            assert second.history_calls == [(None, 100, True)]
            assert "499 of 500 files processed" in caplog.text
            assert len(await store.fetch_candidates(first.id, Query(), limit=500)) == 499
            assert await store.fetch_candidates(second.id, Query()) == []

            assert await indexer.request_full_history(first.guild.id)
            await indexer._backfill_channel(second)
            assert indexer.is_ready(second.id, recent_query(100))
            assert not indexer.is_ready(second.id, Query())
            assert len(await store.fetch_candidates(second.id, Query())) == 2
            await indexer._backfill_channel(second)
            assert indexer.is_ready(second.id, Query())
        finally:
            await store.close()

    with caplog.at_level("INFO", logger="python.search.discord_indexer"):
        asyncio.run(run())


def test_capped_channel_keeps_checkpoint_and_waits_across_gateway_sessions(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel = Channel()
            for message_id in range(101, 151):
                channel.add_message(message_id, file_count=10)
            channel.add_message(151)
            indexer = indexer_for(channel, store, recent_after_id=100)
            indexer.HISTORY_BATCH = 100
            await indexer.on_ready()
            await indexer._backfill_channel(channel)
            assert channel.history_calls == [(None, 100, True)]
            assert len(await store.fetch_candidates(channel.id, Query(), limit=501)) == 500
            assert await store.channel_state(channel.id, full=False) == ChannelState(newest_id=150, floor_id=101)
            assert not indexer.is_ready(channel.id, recent_query(100))

            await indexer.on_disconnect()
            await indexer.on_ready()
            await indexer._backfill_channel(channel)
            assert channel.history_calls == [(None, 100, True)]

            assert await indexer.request_full_history(channel.guild.id)
            await indexer._backfill_channel(channel)
            await indexer._backfill_channel(channel)
            assert channel.history_calls[1:] == [(None, 150, True), (151, 100, True)]
            assert indexer.is_ready(channel.id, recent_query(100))
            assert len(await store.fetch_candidates(channel.id, Query(), limit=501)) == 501
        finally:
            await store.close()

    asyncio.run(run())


def test_pending_live_mutations_override_history_and_gate_coverage(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel = Channel()
            channel.add_message(1)
            channel.add_message(2)
            indexer = indexer_for(channel, store)
            indexer.HISTORY_BATCH = 10
            await indexer.on_ready()

            snapshot, resume = asyncio.Event(), asyncio.Event()
            channel.pause_history = snapshot, resume
            backfill = asyncio.create_task(indexer._backfill_channel(channel))
            await asyncio.wait_for(snapshot.wait(), timeout=1)
            channel.add_message(1, content="edited during backfill")
            del channel.messages[2]
            await indexer.on_raw_message_edit(channel.payload(message_id=1, data={"content": "updated"}))
            await indexer.on_raw_bulk_message_delete(channel.payload(message_ids={2}))
            await indexer.on_message(channel.add_message(3))
            resume.set()
            await backfill

            for _ in range(3):
                assert not indexer.is_ready(channel.id, recent_query())
                await indexer._apply_next_event()
            token = indexer.coverage_token(channel.id, recent_query())
            assert token is not None
            files = await store.fetch_candidates(channel.id, Query())
            assert [file.message_id for file in files] == [3, 1]
            assert files[1].content == "edited during backfill"

            await indexer.on_message(channel.add_message(4, filename=None))
            await indexer.on_raw_message_edit(channel.payload(message_id=3, data={"embeds": []}))
            assert indexer.coverage_token(channel.id, recent_query()) == token
            await indexer.on_disconnect()
            assert not indexer.is_ready(channel.id, recent_query())
            await indexer.on_resumed()
            assert indexer.coverage_token(channel.id, recent_query()) not in (None, token)
            channel.can_read = False
            assert not indexer.is_ready(channel.id, recent_query())
            channel.can_read = True
            assert not indexer.is_ready(channel.id, recent_query())
        finally:
            await store.close()

    asyncio.run(run())


def test_dropped_mutations_and_blocked_writes_require_reconciliation(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel = Channel()
            channel.add_message(1)
            channel.add_message(2)
            can_write = True
            indexer = indexer_for(channel, store, can_write=lambda: can_write)
            indexer.HISTORY_BATCH = 10
            indexer.EVENT_LIMIT = 1
            await indexer.on_ready()
            await indexer._backfill_channel(channel)
            assert indexer.is_ready(channel.id, recent_query())

            del channel.messages[1]
            del channel.messages[2]
            await indexer.on_raw_message_delete(channel.payload(message_id=1))
            await indexer.on_raw_message_delete(channel.payload(message_id=2))
            assert len(indexer._events) == 1
            can_write = False
            await indexer._apply_next_event()
            assert not indexer.is_ready(channel.id, recent_query())
            assert len(await store.fetch_candidates(channel.id, Query())) == 2

            can_write = True
            await indexer._backfill_channel(channel)
            assert indexer.is_ready(channel.id, recent_query())
            assert await store.fetch_candidates(channel.id, Query()) == []
        finally:
            await store.close()

    asyncio.run(run())


def test_worker_paces_batches_and_stops_after_covering_text_and_forum_channels(tmp_path):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            text, thread = Channel(10), Channel(20)
            thread.guild = text.guild
            text.guild.forums = [SimpleNamespace(threads=[thread])]
            for message_id in range(1, 5):
                text.add_message(message_id)
            thread.add_message(5)
            indexer = indexer_for(text, store)
            indexer._bot.get_channel = {text.id: text, thread.id: thread}.get
            indexer.HISTORY_INTERVAL = 0.01
            indexer.DISCOVERY_INTERVAL = 1.0
            indexer.start()
            await indexer.on_ready()
            try:
                async def wait_for_coverage():
                    while not (indexer.is_ready(text.id, recent_query()) and indexer.is_ready(thread.id, recent_query())):
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_coverage(), timeout=0.5)
                assert len(text.history_calls) == 3
                assert len(thread.history_calls) == 1
                text.guild.forums[0].threads.clear()
                indexer._bot.get_channel = {text.id: text}.get
                await indexer.on_raw_thread_delete(SimpleNamespace(thread_id=thread.id))
                await asyncio.wait_for(wait_for_removal(indexer, thread.id), timeout=0.5)
                assert await store.fetch_candidates(thread.id, Query()) == []
            finally:
                await indexer.close()
        finally:
            await store.close()

    async def wait_for_removal(indexer, channel_id):
        while indexer._pending[channel_id]:
            await asyncio.sleep(0.01)

    asyncio.run(run())


def test_sqlite_full_pauses_index_writes_across_channels(tmp_path, monkeypatch):
    async def run():
        store = AttachmentStore(tmp_path / "attachments.sqlite3")
        await store.init()
        try:
            channel, other_channel = Channel(10), Channel(20)
            channel.add_message(1)
            other_channel.add_message(3)
            indexer = indexer_for(channel, store)
            indexer._bot.get_channel = {channel.id: channel, other_channel.id: other_channel}.get
            await indexer.on_ready()
            await indexer._backfill_channel(channel)
            await indexer._backfill_channel(other_channel)

            attempted_writes = []

            async def disk_full(channel_id, *_):
                attempted_writes.append(channel_id)
                raise sqlite3.OperationalError("database or disk is full")

            monkeypatch.setattr(store, "apply_message", disk_full)
            await indexer.on_message(channel.add_message(2))
            await indexer._apply_next_event()
            await indexer.on_message(other_channel.add_message(4))
            await indexer._apply_next_event()

            assert not indexer.is_ready(channel.id, recent_query())
            assert not indexer.is_ready(other_channel.id, recent_query())
            assert attempted_writes == [channel.id]
            assert [file.message_id for file in await store.fetch_candidates(channel.id, Query())] == [1]
            assert [file.message_id for file in await store.fetch_candidates(other_channel.id, Query())] == [3]
        finally:
            await store.close()

    asyncio.run(run())
