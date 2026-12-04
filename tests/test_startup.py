import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import discord
import pytest

from python import bot_secrets
from python.bot import HaystackBot, database_path, recent_history_after_id
from python.persistence.pagination_store import PaginationStore
from python.search.discord_searcher import DiscordSearcher
from python.search.indexed_searcher import IndexedDiscordSearcher


def test_startup_registers_commands_with_no_metrics_or_log_directory(tmp_path, monkeypatch):
    async def run():
        instance = HaystackBot(command_prefix="fs!", intents=discord.Intents.default())
        instance.search_client = DiscordSearcher()
        instance.pagination_store = PaginationStore(database_path())
        register = AsyncMock(side_effect=lambda **kwargs: instance.tree.get_commands(**kwargs))
        monkeypatch.setattr(instance.tree, "sync", register)
        await instance.pagination_store.init()
        try:
            async with instance:
                await instance.setup_hook()
                register.assert_awaited_once_with(guild=None)
                commands = {command.name: command for command in instance.tree.get_commands()}
                assert set(commands) == {"search", "help", "export", "delete"}
                assert "exact" in [param.name for param in commands["search"].parameters]
        finally:
            await instance.pagination_store.close()

    import python.bot as bot_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HAYSTACK_DB_PATH", str(tmp_path / "state" / "pagination.sqlite3"))
    monkeypatch.delenv("HAYSTACK_SYNC_COMMANDS", raising=False)
    monkeypatch.setattr(bot_module, "DB_NAME", "production")
    asyncio.run(run())
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("index_unavailable", [False, True])
def test_startup_opens_attachment_index_or_falls_back(tmp_path, monkeypatch, index_unavailable):
    index_path = tmp_path / "state-attachments.sqlite3"
    if index_unavailable:
        index_path.mkdir()

    async def run():
        instance = HaystackBot(command_prefix="fs!", intents=discord.Intents.default())
        instance.search_client = DiscordSearcher()
        instance.pagination_store = PaginationStore(database_path())
        await instance.pagination_store.init()
        try:
            async with instance:
                await instance.setup_hook()
                if index_unavailable:
                    assert type(instance.search_client) is DiscordSearcher
                    assert instance.indexer is None
                else:
                    assert isinstance(instance.search_client, IndexedDiscordSearcher)
                    assert index_path.is_file()
                    assert instance.extra_events["on_ready"][0].__self__ is instance.indexer
            assert instance.attachment_store is None
            assert instance.index_monitor is None
            assert instance.indexer is None
        finally:
            await instance.pagination_store.close()

    monkeypatch.setenv("HAYSTACK_DB_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("HAYSTACK_SYNC_COMMANDS", "0")
    asyncio.run(run())


def test_production_token_does_not_require_testing_token(monkeypatch):
    monkeypatch.setattr(bot_secrets, "DB_NAME", "production")
    monkeypatch.setattr(bot_secrets, "DISCORD_TOKEN", "production-token")
    monkeypatch.setattr(bot_secrets, "TEST_DISCORD_TOKEN", None)
    assert bot_secrets.bot_token() == "production-token"


@pytest.mark.parametrize(("configured", "month"), [(None, 2), ("2", 6), ("invalid", 2)])
def test_recent_history_uses_configured_calendar_months(monkeypatch, configured, month):
    if configured is None:
        monkeypatch.delenv("HAYSTACK_HISTORY_MONTHS", raising=False)
    else:
        monkeypatch.setenv("HAYSTACK_HISTORY_MONTHS", configured)
    now = datetime(2026, 8, 31, tzinfo=timezone.utc)
    cutoff = discord.utils.snowflake_time(recent_history_after_id(now))
    assert cutoff == datetime(2026, month, 28 if month == 2 else 30, tzinfo=timezone.utc)
