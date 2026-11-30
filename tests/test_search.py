import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from python.cogs.haystack_cog import Haystackfs
from python.messages import ERROR_SUPPORT_MESSAGE, NO_FILES_FOUND, SEARCHING_MESSAGE
from python.models.query import Query
from python.persistence.pagination_store import PaginationStore
from python.search.discord_searcher import DiscordSearcher
from python.search.search_models import SearchResult
from python.views.pagination_callbacks import handle_next_click


class HistoryChannel:
    def __init__(self, channel_id, messages):
        self.id = channel_id
        self.name = "files"
        self.messages = []
        for message_id, filenames in messages:
            self.messages.append(SimpleNamespace(
                id=message_id,
                channel=self,
                author=SimpleNamespace(id=42),
                created_at=discord.utils.snowflake_time(message_id),
                attachments=[
                    SimpleNamespace(id=message_id + index, filename=name, content_type=None, url="https://example.com")
                    for index, name in enumerate(filenames)
                ],
                content="We should liquidate the inventory.",
                jump_url="https://example.com/message",
            ))
        self.read_count = 0

    def permissions_for(self, _member):
        return discord.Permissions(view_channel=True, read_message_history=True)

    async def history(self, *, limit, before, after, oldest_first):
        assert not oldest_first
        if isinstance(before, datetime):
            before = discord.Object(id=discord.utils.time_snowflake(before))
        matches = [
            message for message in self.messages
            if (before is None or message.id < before.id)
            and (after is None or message.created_at > after.replace(tzinfo=timezone.utc))
        ]
        for message in matches[:limit]:
            self.read_count += 1
            yield message


def snowflake(day):
    return discord.utils.time_snowflake(datetime(2026, 4, day, 12, tzinfo=timezone.utc))


def test_exact_filename_and_literal_text_and_sto():
    channel = HistoryChannel(1, [(snowflake(5), ["Archive.STO"])])
    message = channel.messages[0]
    attachment = SearchResult.from_discord_attachment(message, message.attachments[0])

    assert attachment.match_query(Query(filename="archive"), 85)
    assert not attachment.match_query(Query(filename="archive", exact=True), 85)
    assert attachment.match_query(Query(filename="archive.sto", exact=True), 85)
    assert attachment.match_query(Query(content="LIQUIDATE THE INVENTORY", exact=True), 85)
    assert not attachment.match_query(Query(content="liquidation", exact=True), 85)
    assert attachment.match_query(Query(custom_filetype=".sto"), 85)
    assert not attachment.match_query(Query(custom_filetype=".st"), 85)


def test_search_scans_past_the_old_limit_within_the_date_range():
    async def run():
        recent = snowflake(6)
        channel = HistoryChannel(1, [
            (snowflake(7), ["too-new.sto"]),
            *((recent - index, []) for index in range(1_100)),
            (snowflake(5), ["eric.sto"]),
            (snowflake(4), ["too-old.sto"]),
        ])
        query = Query(filename="eric", after="2026-04-05", before="2026-04-06")
        page = await DiscordSearcher().search([channel], query)
        assert [file.filename for file in page.files] == ["eric.sto"]
        assert not page.channel_cursors
        assert channel.read_count == 1_101

    asyncio.run(run())


def test_search_posts_progress_then_edits_it_after_scanning():
    async def run():
        channel = HistoryChannel(1, [])
        progress = SimpleNamespace(edit=AsyncMock())
        channel.send = AsyncMock(return_value=progress)
        started = asyncio.Event()
        finish = asyncio.Event()

        class WaitingSearcher(DiscordSearcher):
            async def search(self, channels, query):
                started.set()
                await finish.wait()
                return await super().search(channels, query)

        interaction = SimpleNamespace(
            response=AsyncMock(), guild=None, channel=channel, extras={},
            delete_original_response=AsyncMock(), edit_original_response=AsyncMock(),
        )
        cog = Haystackfs(SimpleNamespace(get_channel=Mock(return_value=None)), WaitingSearcher())
        task = asyncio.create_task(Haystackfs.slash_search.callback(cog, interaction))
        await asyncio.wait_for(started.wait(), timeout=1)
        channel.send.assert_awaited_once_with(SEARCHING_MESSAGE)
        interaction.response.defer.assert_awaited_once()
        interaction.delete_original_response.assert_awaited_once()
        progress.edit.assert_not_awaited()

        finish.set()
        await task
        progress.edit.assert_awaited_once_with(content=NO_FILES_FOUND)
        interaction.edit_original_response.assert_not_awaited()

    asyncio.run(run())


def test_search_error_replaces_the_progress_message():
    async def run():
        progress = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(send=AsyncMock(return_value=progress))
        interaction = SimpleNamespace(
            response=AsyncMock(), guild=None, channel=channel, extras={},
            delete_original_response=AsyncMock(), edit_original_response=AsyncMock(),
        )
        searcher = SimpleNamespace(search=AsyncMock(side_effect=RuntimeError("Search failed")))
        cog = Haystackfs(SimpleNamespace(get_channel=Mock(return_value=None)), searcher)

        await Haystackfs.slash_search.callback(cog, interaction)
        progress.edit.assert_awaited_once_with(content=ERROR_SUPPORT_MESSAGE, embed=None, view=None)
        interaction.edit_original_response.assert_not_awaited()

    asyncio.run(run())


def test_paginating_after_restart_preserves_multi_attachment_boundary_and_guild_for_dm(tmp_path):
    async def run():
        channel = HistoryChannel(1, [
            (snowflake(7), [f"file-{index}.sto" for index in range(24)]),
            (snowflake(6), ["boundary-a.sto", "boundary-b.sto"]),
            (snowflake(5), ["older.sto"]),
        ])
        guild = SimpleNamespace(id=5, text_channels=[channel], forums=[], me=object(),
                                get_member=Mock(return_value=object()))
        progress = SimpleNamespace(id=99, edit=AsyncMock())
        user = SimpleNamespace(id=42, send=AsyncMock(return_value=progress))
        original = SimpleNamespace(
            response=AsyncMock(), edit_original_response=AsyncMock(), guild=guild, guild_id=guild.id,
            channel=channel, channel_id=channel.id, user=user, extras={},
        )
        db_path = str(tmp_path / "pagination.sqlite3")
        bot = SimpleNamespace(
            user=SimpleNamespace(name="Haystack", display_avatar=SimpleNamespace(url="https://example.com")),
            get_channel=Mock(return_value=None),
            get_guild=Mock(return_value=guild),
            search_client=DiscordSearcher(),
            add_view=Mock(),
            pagination_store=PaginationStore(db_path),
        )
        await bot.pagination_store.init()
        try:
            await Haystackfs.slash_search.callback(Haystackfs(bot, bot.search_client), original, dm=True)
            user.send.assert_awaited_once_with(SEARCHING_MESSAGE)
            dm_message = progress.edit.await_args.kwargs
            assert len(dm_message["view"].children[0].options) == 25
            row = (await bot.pagination_store.iter_active(3600))[0]
        finally:
            await bot.pagination_store.close()

        bot.pagination_store = PaginationStore(db_path)
        await bot.pagination_store.init()
        try:
            from python.bot import _rehydrate_views

            await _rehydrate_views(bot, bot.pagination_store)
            assert bot.add_view.call_args.kwargs["message_id"] == 99
            message = SimpleNamespace(id=99, embeds=[dm_message["embed"]], edit=AsyncMock())
            click = SimpleNamespace(client=bot, user=user, message=message, guild=None, channel=object(),
                                    response=AsyncMock(), followup=AsyncMock())
            await handle_next_click(click, row["row_id"])
            click.followup.send.assert_not_awaited()
            view = message.edit.await_args.kwargs["view"]
            assert [child.label for child in view.children if child.url] == ["boundary-b.sto", "older.sto"]
            assert message.edit.await_args.kwargs["embed"].title == "Found 2 files"
            assert guild.get_member.call_args.args == (42,)
            assert (await bot.pagination_store.load(row["row_id"]))["last_page"] == 2
        finally:
            await bot.pagination_store.close()

    asyncio.run(run())


def test_legacy_timestamp_cursor_resumes_at_first_unprocessed_message():
    async def run():
        channel = HistoryChannel(1, [
            (snowflake(6), ["already-shown.sto"]), (snowflake(5), ["next.sto"]),
        ])
        query = Query()
        query.channel_date_map = {channel.id: discord.utils.snowflake_time(snowflake(5))}
        query = Query.from_json(query.to_json(), bot=None)
        page = await DiscordSearcher().search([channel], query)
        assert [file.filename for file in page.files] == ["next.sto"]

    asyncio.run(run())


def test_malformed_date_completes_deferred_response():
    async def run():
        interaction = SimpleNamespace(response=AsyncMock(), edit_original_response=AsyncMock(), extras={})
        cog = Haystackfs(SimpleNamespace(), DiscordSearcher())
        await Haystackfs.slash_search.callback(cog, interaction, before="not a date")
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_awaited_once()
        assert "couldn't understand the date" in interaction.edit_original_response.await_args.kwargs["content"]

    asyncio.run(run())
