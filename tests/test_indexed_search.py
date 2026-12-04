import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from python.exceptions import QueryException
from python.models.query import Query
from python.search.attachment_urls import attachment_embed_url, refresh_page_links
from python.search.indexed_searcher import IndexedDiscordSearcher
from python.search.search_models import SearchResult


def make_message(channel, message_id, names):
    return SimpleNamespace(
        id=message_id,
        channel=channel,
        author=SimpleNamespace(id=42),
        created_at=discord.utils.snowflake_time(message_id),
        content="reference text",
        jump_url=f"https://discord.com/channels/100/{channel.id}/{message_id}",
        attachments=[
            SimpleNamespace(id=message_id + offset, filename=name, content_type=None, url="https://example.com")
            for offset, name in enumerate(names)
        ],
    )


def candidate_rows(message):
    return [SearchResult.from_discord_attachment(message, attachment) for attachment in message.attachments]


class Channel:
    def __init__(self, channel_id, messages=()):
        self.id = channel_id
        self.messages = [make_message(self, message_id, names) for message_id, names in messages]
        self.history_calls = 0

    async def history(self, *, limit, before, after, oldest_first):
        self.history_calls += 1
        after_id = discord.utils.time_snowflake(after, high=True) if after is not None else None
        for message in self.messages:
            if ((before is None or message.id < before.id)
                    and (after_id is None or message.id > after_id)):
                yield message


def test_indexed_and_live_channels_keep_page_order_across_attachment_boundaries():
    async def run():
        indexed = Channel(1, [
            (300, ["skip.bin", *[f"file-{index}.pdf" for index in range(26)]]),
            (200, ["file-older.pdf"]),
        ])
        uncached = Channel(2, [(400, ["file-live.pdf"])])
        candidates = [file for message in indexed.messages for file in candidate_rows(message)]
        calls = []

        async def fetch_candidates(channel_id, query, cursor, *, limit):
            assert channel_id == indexed.id
            calls.append(cursor)
            return [
                file for file in candidates
                if cursor is None or (-file.message_id, file.objectId) > (-cursor[0], cursor[1])
            ][:limit]

        searcher = IndexedDiscordSearcher(SimpleNamespace(fetch_candidates=fetch_candidates),
                                          lambda channel_id, query: 1 if channel_id == indexed.id else None)
        searcher.BATCH_SIZE = 5
        query = Query(custom_filetype="pdf")
        page = await searcher.search([indexed, uncached], query)
        assert [file.filename for file in page.files] == [f"file-{index}.pdf" for index in range(25)]
        assert list(page.channel_cursors) == [uncached.id, indexed.id]
        assert len(calls) > 1

        query.channel_cursors = page.channel_cursors
        page = await searcher.search([indexed, uncached], query)
        assert [file.filename for file in page.files] == ["file-live.pdf", "file-25.pdf", "file-older.pdf"]
        assert not page.channel_cursors
        assert indexed.history_calls == 0
        assert uncached.history_calls == 1

    asyncio.run(run())


def test_recent_coverage_only_serves_queries_within_its_date_window():
    async def run():
        cutoff = datetime(2026, 4, 10, tzinfo=timezone.utc)
        recent = discord.utils.time_snowflake(datetime(2026, 4, 11, tzinfo=timezone.utc))
        old = discord.utils.time_snowflake(datetime(2026, 4, 5, tzinfo=timezone.utc))
        channel = Channel(1, [(recent, ["recent.pdf"]), (old, ["old.pdf"])])
        store = SimpleNamespace(fetch_candidates=AsyncMock(return_value=candidate_rows(channel.messages[0])))

        def coverage_token(channel_id, query):
            assert channel_id == channel.id
            if query.after is not None and query.after >= cutoff:
                return 1
            return None

        searcher = IndexedDiscordSearcher(store, coverage_token)
        recent_query = Query()
        recent_query.after = cutoff
        recent_page = await searcher.search([channel], recent_query)
        assert [file.filename for file in recent_page.files] == ["recent.pdf"]
        store.fetch_candidates.assert_awaited_once_with(channel.id, recent_query, None, limit=25)
        assert channel.history_calls == 0

        broad_query = Query()
        older_query = Query()
        older_query.after = datetime(2026, 4, 1, tzinfo=timezone.utc)
        for query in (broad_query, older_query):
            page = await searcher.search([channel], query)
            assert [file.filename for file in page.files] == ["recent.pdf", "old.pdf"]
        assert channel.history_calls == 2
        assert store.fetch_candidates.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("invalidate", [True, False])
def test_local_failure_restarts_channel_at_original_cursor(invalidate):
    async def run():
        channel = Channel(1, [(300, ["shown.pdf", "current.pdf"]), (200, ["older.pdf"])])
        staged = candidate_rows(make_message(channel, 298, ["stale.pdf"]))
        token = 1

        async def fetch_candidates(channel_id, query, cursor, *, limit):
            nonlocal token
            if cursor == (300, 300):
                return staged
            if invalidate:
                token = None
                return []
            raise sqlite3.OperationalError("index read failed")

        searcher = IndexedDiscordSearcher(SimpleNamespace(fetch_candidates=fetch_candidates),
                                          lambda channel_id, query: token)
        searcher.BATCH_SIZE = 1
        page = await searcher.search([channel], Query(channel_cursors={channel.id: (300, 300)}))
        assert [file.filename for file in page.files] == ["current.pdf", "older.pdf"]
        assert not page.channel_cursors
        assert channel.history_calls == 1

    asyncio.run(run())


def test_search_rejects_overload_then_admits_work_after_cancellation():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def fetch_candidates(channel_id, query, cursor, *, limit):
            started.set()
            await release.wait()
            return []

        class SingleSearch(IndexedDiscordSearcher):
            MAX_CONCURRENT_SEARCHES = 1
            MAX_WAITING_SEARCHES = 0

        searcher = SingleSearch(SimpleNamespace(fetch_candidates=fetch_candidates), lambda channel_id, query: 1)
        channels = [Channel(1)]
        task = asyncio.create_task(searcher.search(channels, Query()))
        await asyncio.wait_for(started.wait(), timeout=1)
        with pytest.raises(QueryException, match="busy"):
            await searcher.search(channels, Query())

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert not (await searcher.search(channels, Query())).files

    asyncio.run(run())


def test_embed_url_is_stable_and_export_refreshes_per_message():
    async def run():
        channel = Channel(1, [(300, ["live.png", "removed.png"]), (200, ["fresh.png"])])
        inaccessible = Channel(2, [(400, ["inaccessible.png"])])
        stale, valid = channel.messages
        attachment_url = "https://cdn.discordapp.com/attachments/1/300/live.png"
        for attachment in stale.attachments:
            attachment.url = f"{attachment_url}?ex=1&is=0&hm=dead"
        valid.attachments[0].url = f"{attachment_url}?ex=ffffffff&is=1&hm=fresh"
        refreshed_message = make_message(channel, stale.id, ["live.png"])
        refreshed_message.attachments[0].url = f"{attachment_url}?ex=ffffffff&is=1&hm=renewed"
        channel.fetch_message = AsyncMock(return_value=refreshed_message)

        assert attachment_embed_url(stale.attachments[0].url) == attachment_url
        assert attachment_embed_url("https://example.com/path?key=value") == "https://example.com/path?key=value"

        files = candidate_rows(stale) + candidate_rows(valid) + candidate_rows(inaccessible.messages[0])
        refreshed = await refresh_page_links(files, [channel])
        assert [file.filename for file in refreshed] == ["live.png", "fresh.png"]
        assert refreshed[0].url.endswith("hm=renewed")
        assert refreshed[1].url.endswith("hm=fresh")
        channel.fetch_message.assert_awaited_once_with(stale.id)

    asyncio.run(run())
